"""Client for communicating with the cross-review HTTP service."""

from __future__ import annotations

import http.client
import json
import socket
import threading
from typing import Any, Callable
from urllib.error import HTTPError, URLError
from urllib.parse import urlencode
from urllib.request import Request, urlopen
import uuid

from .server import ReviewHTTPApp, make_handler_class


class RemoteAPIError(Exception):
    """Raised when the review server returns a non-2xx HTTP status."""

    def __init__(self, status: int, code: str, message: str) -> None:
        super().__init__(f"HTTP {status} ({code}): {message}")
        self.status = status
        self.code = code
        self.message = message


class NetworkTransportError(Exception):
    """Raised when a transport/connection failure prevents receiving a response."""


TransportCallable = Callable[
    [str, str, dict[str, str], bytes | None, float],
    tuple[int, bytes],
]


def urllib_transport(
    base_url: str,
) -> TransportCallable:
    clean_base = base_url.rstrip("/")

    def _send(
        method: str,
        path: str,
        headers: dict[str, str],
        body: bytes | None,
        timeout: float,
    ) -> tuple[int, bytes]:
        req = Request(clean_base + path, data=body, headers=headers, method=method)
        try:
            with urlopen(req, timeout=timeout) as resp:
                return resp.status, resp.read()
        except HTTPError as exc:
            return exc.code, exc.read()
        except (URLError, TimeoutError, OSError) as exc:
            raise NetworkTransportError(str(exc)) from exc

    return _send


def socketpair_http_transport(app_getter: Callable[[], ReviewHTTPApp]) -> TransportCallable:
    """Real HTTP/1.1 wire transport over socket.socketpair() for sandboxed tests."""

    class _DummyServer:
        server_name = "127.0.0.1"
        server_port = 8765

    def _send(
        method: str,
        path: str,
        headers: dict[str, str],
        body: bytes | None,
        timeout: float,
    ) -> tuple[int, bytes]:
        client_sock, server_sock = socket.socketpair()
        handler_cls = make_handler_class(app_getter())

        def _serve_once() -> None:
            try:
                handler_cls(server_sock, ("127.0.0.1", 0), _DummyServer())  # type: ignore[arg-type]
            finally:
                server_sock.close()

        worker = threading.Thread(target=_serve_once, daemon=True)
        worker.start()

        conn = http.client.HTTPConnection("127.0.0.1", 8765, timeout=timeout)
        conn.sock = client_sock
        try:
            req_headers = dict(headers)
            req_headers.setdefault("Host", "127.0.0.1:8765")
            conn.request(method, path, body=body, headers=req_headers)
            resp = conn.getresponse()
            raw = resp.read()
            return resp.status, raw
        except (OSError, http.client.HTTPException) as exc:
            raise NetworkTransportError(str(exc)) from exc
        finally:
            conn.close()
            worker.join(timeout=2.0)

    return _send


class ReviewClient:
    """Typed client for session creation, waiting, claiming, submitting, and human controls."""

    def __init__(
        self,
        base_url: str = "http://127.0.0.1:8765",
        token: str | None = None,
        transport: TransportCallable | None = None,
    ) -> None:
        self.base_url = base_url.rstrip("/")
        self.token = token
        self._transport = transport or urllib_transport(self.base_url)

    def with_token(self, token: str) -> ReviewClient:
        return ReviewClient(
            base_url=self.base_url,
            token=token,
            transport=self._transport,
        )

    def _request(
        self,
        method: str,
        path: str,
        payload: dict[str, Any] | None = None,
        token: str | None = None,
        timeout: float = 30.0,
        extra_headers: dict[str, str] | None = None,
    ) -> dict[str, Any]:
        headers: dict[str, str] = {"Accept": "application/json"}
        eff_token = token if token is not None else self.token
        if eff_token:
            headers["Authorization"] = f"Bearer {eff_token}"
        if extra_headers:
            headers.update(extra_headers)
        body: bytes | None = None
        if payload is not None:
            headers["Content-Type"] = "application/json"
            body = json.dumps(payload, ensure_ascii=False).encode("utf-8")

        status, raw = self._transport(method, path, headers, body, timeout)
        try:
            decoded = json.loads(raw.decode("utf-8")) if raw else {}
        except (UnicodeDecodeError, json.JSONDecodeError) as exc:
            raise RemoteAPIError(status, "invalid_json_response", str(exc)) from exc

        if 200 <= status < 300:
            return decoded
        raise RemoteAPIError(
            status,
            str(decoded.get("code", "api_error")),
            str(decoded.get("error", f"HTTP {status}")),
        )

    def create_session(self, payload: dict[str, Any], admin_token: str | None = None) -> dict[str, Any]:
        return self._request("POST", "/api/sessions", payload=payload, token=admin_token)

    def get_session(self, session_id: str) -> dict[str, Any]:
        return self._request("GET", f"/api/sessions/{session_id}")["session"]

    def wait(
        self,
        session_id: str,
        after_version: int = 0,
        timeout_sec: float = 25.0,
    ) -> dict[str, Any]:
        qs = urlencode({"after_version": after_version, "timeout": timeout_sec})
        return self._request(
            "GET",
            f"/api/sessions/{session_id}/wait?{qs}",
            timeout=timeout_sec + 10.0,
        )["session"]

    def claim(
        self,
        session_id: str,
        turn_number: int,
        request_id: str | None = None,
    ) -> dict[str, Any]:
        rid = request_id or f"claim-{uuid.uuid4().hex}"
        return self._request(
            "POST",
            f"/api/sessions/{session_id}/claim",
            payload={"request_id": rid, "turn_number": turn_number},
        )

    def heartbeat(self, session_id: str, attempt_id: str) -> dict[str, Any]:
        return self._request(
            "POST",
            f"/api/sessions/{session_id}/heartbeat",
            payload={"attempt_id": attempt_id},
        )

    def submit(
        self,
        session_id: str,
        turn_number: int,
        attempt_id: str,
        result: dict[str, Any],
        start_sha: str | None = None,
        head_sha: str | None = None,
        check_outcomes: list[dict[str, Any]] | None = None,
        request_id: str | None = None,
    ) -> dict[str, Any]:
        rid = request_id or f"sub-{uuid.uuid4().hex}"
        body: dict[str, Any] = {
            "request_id": rid,
            "turn_number": turn_number,
            "attempt_id": attempt_id,
            "result": result,
        }
        if start_sha is not None:
            body["start_sha"] = start_sha
        if head_sha is not None:
            body["head_sha"] = head_sha
        if check_outcomes is not None:
            body["check_outcomes"] = check_outcomes
        return self._request("POST", f"/api/sessions/{session_id}/submit", payload=body)

    def ack_stop(
        self,
        session_id: str,
        attempt_id: str,
        request_id: str | None = None,
    ) -> dict[str, Any]:
        rid = request_id or f"ack-{uuid.uuid4().hex}"
        return self._request(
            "POST",
            f"/api/sessions/{session_id}/ack-stop",
            payload={"request_id": rid, "attempt_id": attempt_id},
        )

    def control(
        self,
        session_id: str,
        action: str,
        expected_state_version: int,
        request_id: str | None = None,
        note: str = "",
        next_role: str | None = None,
        add_rounds: int = 0,
        expected_head_sha: str | None = None,
        origin: str | None = None,
    ) -> dict[str, Any]:
        rid = request_id or f"ctl-{uuid.uuid4().hex}"
        payload: dict[str, Any] = {
            "request_id": rid,
            "action": action,
            "expected_state_version": expected_state_version,
            "note": note,
            "add_rounds": add_rounds,
        }
        if next_role is not None:
            payload["next_role"] = next_role
        if expected_head_sha is not None:
            payload["expected_head_sha"] = expected_head_sha
        extra = {"Origin": origin} if origin is not None else None
        return self._request(
            "POST",
            f"/api/sessions/{session_id}/control",
            payload=payload,
            extra_headers=extra,
        )
