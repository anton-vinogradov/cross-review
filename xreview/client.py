"""HTTP and Server-Sent Events (SSE) client for the Cross-Review service."""

from __future__ import annotations

from contextlib import contextmanager
from dataclasses import dataclass
import http.client
import json
import socket
import ssl
import threading
import time
from typing import Any, Callable, Iterator
from urllib.error import HTTPError, URLError
from urllib.parse import urlencode, urlparse
from urllib.request import Request, urlopen
import uuid

from .server import MAX_BODY_BYTES, ReviewHTTPApp, make_handler_class
from .store import actionable_balls_for_role, normalize_role, own_pause_ball


def is_room_ready_for_role(room: dict[str, Any], canonical_role: str) -> bool:
    """Return True when `room` has an actionable turn, closure, or answered operator pause for `canonical_role`."""
    ball = room.get("ball")
    if ball == canonical_role or ball == "done":
        return True
    if ball == own_pause_ball(canonical_role):
        return bool(room.get("operator_answered", True))
    return False


def is_project_external_wait_holding(project: dict[str, Any]) -> bool:
    """Return True when author explicitly parked between reviews (`waiting_external`) and no answer arrived yet."""
    return bool(
        project.get("status") != "completed"
        and project.get("active_room") is None
        and not project.get("operator_paused")
        and project.get("dev_work_state") == "waiting_external"
        and not project.get("external_wait_answered")
    )


class RemoteAPIError(Exception):
    """Raised when the review server returns a non-2xx HTTP status."""

    def __init__(self, status: int, code: str, message: str) -> None:
        super().__init__(f"HTTP {status} ({code}): {message}")
        self.status = status
        self.code = code
        self.message = message


class NetworkTransportError(Exception):
    """Raised when a connection failure prevents receiving a response."""


class ListenTimeoutError(Exception):
    """Raised when `listen_for_ball` or `listen_for_project` reaches `overall_timeout_sec`."""

    def __init__(
        self,
        message: str,
        room: dict[str, Any] | None = None,
        project: dict[str, Any] | None = None,
    ) -> None:
        super().__init__(message)
        self.room = room
        self.project = project


class OpponentTimeoutError(Exception):
    """Raised when the server reports that the opponent has been silent beyond timeout."""

    def __init__(
        self,
        message: str,
        room: dict[str, Any],
        timeout_message_id: int,
        timeout_kind: str | None = None,
        project: dict[str, Any] | None = None,
    ) -> None:
        super().__init__(message)
        self.message = message
        self.room = room
        self.timeout_message_id = int(timeout_message_id)
        self.timeout_kind = str(timeout_kind or room.get("timeout_kind") or "opponent_timeout")
        self.project = project


def _extract_opponent_timeout_for_role(
    room: dict[str, Any],
    canonical_role: str,
    ignore_timeout_msg_id: int = 0,
) -> tuple[int, str] | None:
    expected_waiting = "author" if canonical_role == "developer" else "reviewer"
    if not room.get("opponent_timed_out") or room.get("timeout_waiting_role") != expected_waiting:
        return None
    raw_msg_id = room.get("timeout_message_id")
    msg_id = int(raw_msg_id) if isinstance(raw_msg_id, int) and not isinstance(raw_msg_id, bool) else 0
    if msg_id <= 0:
        latest_op = room.get("latest_operator_message")
        if isinstance(latest_op, dict) and latest_op.get("kind") == "opponent_timeout":
            msg_id = int(latest_op.get("id") or 0)
    if msg_id <= ignore_timeout_msg_id:
        return None

    msg_text = str(room.get("timeout_message") or "")
    if not msg_text:
        for item in room.get("operator_messages") or []:
            if isinstance(item, dict) and int(item.get("id") or 0) == msg_id:
                msg_text = str(item.get("text") or "")
                break
    if not msg_text:
        latest_op = room.get("latest_operator_message")
        if isinstance(latest_op, dict) and int(latest_op.get("id") or 0) == msg_id:
            msg_text = str(latest_op.get("text") or "")
    if not msg_text:
        msg_text = "Тайм-аут ожидания ответа от оппонента. Проверьте, жив ли чат второй модели."
    return msg_id, msg_text


@dataclass(frozen=True)
class SseEvent:
    event: str
    event_id: int | None
    data: dict[str, Any]


TransportCallable = Callable[
    [str, str, dict[str, str], bytes | None, float],
    tuple[int, bytes],
]

SseOpenerCallable = Callable[
    [str, dict[str, str], float, float | None],
    Any,  # context manager yielding Iterator[bytes] (raw lines)
]


def _unwrap_permission_error(exc: BaseException) -> PermissionError | None:
    if isinstance(exc, PermissionError):
        return exc
    if isinstance(exc, URLError) and isinstance(exc.reason, PermissionError):
        return exc.reason
    return None


def _extract_response_socket(resp: Any) -> socket.socket | None:
    if resp is None:
        return None
    for holder in (resp, getattr(resp, "fp", None)):
        if holder is None:
            continue
        fp = getattr(holder, "fp", holder)
        raw = getattr(fp, "raw", None)
        sock = getattr(raw, "_sock", None) if raw is not None else None
        if sock is not None:
            return sock
    return None


def _remaining_content_length(stream: Any) -> int | None:
    for holder in (stream, getattr(stream, "fp", None)):
        if holder is None:
            continue
        rem = getattr(holder, "length", None)
        if not isinstance(rem, bool) and isinstance(rem, int):
            return rem
    return None


def _read_body_until_deadline(
    stream: Any,
    raw_sock: socket.socket | None,
    deadline: float | None,
) -> bytes:
    if deadline is None:
        raw = stream.read()
        rem_len = _remaining_content_length(stream)
        if rem_len is not None and rem_len > 0:
            raise http.client.IncompleteRead(raw, rem_len)
        return raw
    chunks: list[bytes] = []
    read_once = getattr(stream, "read1", None)
    while True:
        rem = deadline - time.monotonic()
        if rem <= 0:
            raise TimeoutError("HTTP response body read timed out")
        if raw_sock is not None:
            try:
                raw_sock.settimeout(max(0.005, rem))
            except OSError:
                pass
        piece = read_once(4096) if callable(read_once) else stream.read(1024)
        if not piece:
            rem_len = _remaining_content_length(stream)
            if rem_len is not None and rem_len > 0:
                raise http.client.IncompleteRead(b"".join(chunks), rem_len)
            break
        chunks.append(piece)
        if time.monotonic() >= deadline:
            raise TimeoutError("HTTP response body read timed out")
    return b"".join(chunks)


def urllib_transport(
    base_url: str,
    on_response_headers: Callable[[Any], None] | None = None,
) -> TransportCallable:
    clean_base = base_url.rstrip("/")

    def _send(
        method: str,
        path: str,
        headers: dict[str, str],
        body: bytes | None,
        timeout: float,
    ) -> tuple[int, bytes]:
        req_deadline = time.monotonic() + timeout
        req = Request(clean_base + path, data=body, headers=headers, method=method)
        resp: Any = None
        try:
            init_rem = req_deadline - time.monotonic()
            if init_rem <= 0:
                raise TimeoutError("HTTP request timed out before send")
            resp = urlopen(req, timeout=max(0.005, init_rem))
            if on_response_headers is not None and getattr(resp, "headers", None) is not None:
                on_response_headers(resp.headers)
            sock = _extract_response_socket(resp)
            raw = _read_body_until_deadline(resp, sock, req_deadline)
            return resp.status, raw
        except HTTPError as exc:
            if on_response_headers is not None and getattr(exc, "headers", None) is not None:
                on_response_headers(exc.headers)
            err_resp = getattr(exc, "fp", None) or exc
            err_sock = _extract_response_socket(err_resp)
            try:
                err_raw = _read_body_until_deadline(err_resp, err_sock, req_deadline)
            except (TimeoutError, OSError, http.client.HTTPException) as read_exc:
                raise NetworkTransportError(str(read_exc)) from read_exc
            finally:
                _close_http_response_immediately(getattr(exc, "fp", None))
                try:
                    exc.close()
                except OSError:
                    pass
            return exc.code, err_raw
        except (URLError, TimeoutError, OSError, http.client.HTTPException) as exc:
            perm = _unwrap_permission_error(exc)
            if perm is not None:
                raise PermissionError(
                    "sandbox blocked outbound HTTP connection; run xreview.cli outside the sandbox"
                ) from perm
            raise NetworkTransportError(str(exc)) from exc
        finally:
            _close_http_response_immediately(resp)

    return _send


def _raise_for_non_200_response(
    resp: http.client.HTTPResponse,
    raw_sock: socket.socket | None = None,
    deadline: float | None = None,
) -> None:
    try:
        raw = _read_body_until_deadline(resp, raw_sock, deadline)
    except TimeoutError as exc:
        if deadline is not None and time.monotonic() >= deadline:
            raise ListenTimeoutError("listen timeout elapsed") from exc
        raise NetworkTransportError(str(exc)) from exc
    try:
        decoded = json.loads(raw.decode("utf-8")) if raw else {}
    except Exception:
        decoded = {}
    raise RemoteAPIError(
        resp.status,
        str(decoded.get("code", "api_error")),
        str(decoded.get("error", f"HTTP {resp.status}")),
    )


def _close_http_response_immediately(resp: Any) -> None:
    if resp is None:
        return
    sock = _extract_response_socket(resp)
    if sock is not None:
        try:
            sock.shutdown(socket.SHUT_RDWR)
        except OSError:
            pass
    close_fn = getattr(resp, "close", None)
    if callable(close_fn):
        try:
            close_fn()
        except OSError:
            pass


def _iter_response_lines(
    resp: http.client.HTTPResponse,
    raw_sock: socket.socket | None,
    read_timeout: float,
    deadline: float | None,
) -> Iterator[bytes]:
    buf = bytearray()
    while True:
        nl_idx = buf.find(b"\n")
        while nl_idx != -1:
            if deadline is not None and time.monotonic() >= deadline:
                raise ListenTimeoutError("listen timeout elapsed")
            line = bytes(buf[: nl_idx + 1])
            del buf[: nl_idx + 1]
            yield line
            nl_idx = buf.find(b"\n")

        if deadline is not None:
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                raise ListenTimeoutError("listen timeout elapsed")
            if raw_sock is not None:
                try:
                    raw_sock.settimeout(min(read_timeout, max(0.005, remaining)))
                except OSError:
                    pass
        try:
            read_once = getattr(resp, "read1", None)
            chunk = read_once(4096) if callable(read_once) else resp.read(512)
        except TimeoutError as exc:
            if deadline is not None and time.monotonic() >= deadline:
                raise ListenTimeoutError("listen timeout elapsed") from exc
            raise NetworkTransportError(str(exc)) from exc
        except (OSError, http.client.HTTPException) as exc:
            if deadline is not None and time.monotonic() >= deadline:
                raise ListenTimeoutError("listen timeout elapsed") from exc
            raise NetworkTransportError(str(exc)) from exc

        if not chunk:
            if buf:
                if deadline is not None and time.monotonic() >= deadline:
                    raise ListenTimeoutError("listen timeout elapsed")
                yield bytes(buf)
            return

        if deadline is not None and time.monotonic() >= deadline:
            raise ListenTimeoutError("listen timeout elapsed")
        buf.extend(chunk)


def http_sse_opener(
    base_url: str,
    on_response_headers: Callable[[Any], None] | None = None,
) -> SseOpenerCallable:
    parsed = urlparse(base_url.rstrip("/"))
    use_tls = parsed.scheme == "https"
    host = parsed.hostname or "127.0.0.1"
    port = parsed.port or (443 if use_tls else 80)
    base_prefix = parsed.path.rstrip("/")

    @contextmanager
    def _open(
        path: str,
        headers: dict[str, str],
        read_timeout: float,
        deadline: float | None = None,
    ) -> Iterator[Iterator[bytes]]:
        eff_connect_timeout = read_timeout
        if deadline is not None:
            rem = deadline - time.monotonic()
            if rem <= 0:
                raise ListenTimeoutError("listen timeout elapsed")
            eff_connect_timeout = min(read_timeout, max(0.01, rem))

        conn: http.client.HTTPConnection
        if use_tls:
            conn = http.client.HTTPSConnection(
                host, port, timeout=eff_connect_timeout, context=ssl.create_default_context()
            )
        else:
            conn = http.client.HTTPConnection(host, port, timeout=eff_connect_timeout)
        resp: http.client.HTTPResponse | None = None
        raw_sock: socket.socket | None = None
        try:
            req_headers = dict(headers)
            req_headers.setdefault("Accept", "text/event-stream")
            conn.request("GET", base_prefix + path, headers=req_headers)
            raw_sock = conn.sock
            resp = conn.getresponse()
            if on_response_headers is not None and getattr(resp, "headers", None) is not None:
                on_response_headers(resp.headers)
            if resp.status != 200:
                _raise_for_non_200_response(resp, raw_sock, deadline)
            yield _iter_response_lines(resp, raw_sock, read_timeout, deadline)
        except (RemoteAPIError, ListenTimeoutError):
            raise
        except PermissionError as exc:
            raise PermissionError(
                "sandbox blocked outbound HTTP connection; run xreview.cli outside the sandbox"
            ) from exc
        except (OSError, http.client.HTTPException) as exc:
            if deadline is not None and time.monotonic() >= deadline:
                raise ListenTimeoutError("listen timeout elapsed") from exc
            raise NetworkTransportError(str(exc)) from exc
        finally:
            _close_http_response_immediately(resp)
            if raw_sock is not None:
                try:
                    raw_sock.close()
                except OSError:
                    pass
            conn.close()

    return _open


def socketpair_http_transport(
    app_getter: Callable[[], ReviewHTTPApp],
    on_response_headers: Callable[[Any], None] | None = None,
) -> TransportCallable:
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
        req_deadline = time.monotonic() + timeout
        init_rem = req_deadline - time.monotonic()
        if init_rem <= 0:
            raise NetworkTransportError("HTTP request timed out before send")

        client_sock, server_sock = socket.socketpair()
        handler_cls = make_handler_class(app_getter())

        def _serve_once() -> None:
            try:
                handler_cls(server_sock, ("127.0.0.1", 0), _DummyServer())  # type: ignore[arg-type]
            finally:
                server_sock.close()

        worker = threading.Thread(target=_serve_once, daemon=True)
        worker.start()

        init_timeout = max(0.005, init_rem)
        client_sock.settimeout(init_timeout)
        conn = http.client.HTTPConnection("127.0.0.1", 8765, timeout=init_timeout)
        conn.sock = client_sock
        resp: http.client.HTTPResponse | None = None
        try:
            req_headers = dict(headers)
            req_headers.setdefault("Host", "127.0.0.1:8765")
            conn.request(method, path, body=body, headers=req_headers)
            rem_headers = req_deadline - time.monotonic()
            if rem_headers <= 0:
                raise TimeoutError("HTTP response header read timed out")
            client_sock.settimeout(max(0.005, rem_headers))
            resp = conn.getresponse()
            if on_response_headers is not None and getattr(resp, "headers", None) is not None:
                on_response_headers(resp.headers)
            raw = _read_body_until_deadline(resp, client_sock, req_deadline)
            return resp.status, raw
        except (OSError, http.client.HTTPException) as exc:
            raise NetworkTransportError(str(exc)) from exc
        finally:
            _close_http_response_immediately(resp)
            conn.close()
            worker.join(timeout=2.0)

    return _send


def socketpair_sse_opener(
    app_getter: Callable[[], ReviewHTTPApp],
    on_response_headers: Callable[[Any], None] | None = None,
) -> SseOpenerCallable:
    """Real HTTP/1.1 SSE stream over socket.socketpair() for sandboxed tests."""

    class _DummyServer:
        server_name = "127.0.0.1"
        server_port = 8765

    @contextmanager
    def _open(
        path: str,
        headers: dict[str, str],
        read_timeout: float,
        deadline: float | None = None,
    ) -> Iterator[Iterator[bytes]]:
        if deadline is not None and (deadline - time.monotonic()) <= 0:
            raise ListenTimeoutError("listen timeout elapsed")

        client_sock, server_sock = socket.socketpair()
        client_sock.settimeout(read_timeout)
        handler_cls = make_handler_class(app_getter())

        def _serve_stream() -> None:
            try:
                handler_cls(server_sock, ("127.0.0.1", 0), _DummyServer())  # type: ignore[arg-type]
            finally:
                try:
                    server_sock.close()
                except OSError:
                    pass

        worker = threading.Thread(target=_serve_stream, daemon=True)
        worker.start()

        conn = http.client.HTTPConnection("127.0.0.1", 8765, timeout=read_timeout)
        conn.sock = client_sock
        resp: http.client.HTTPResponse | None = None
        try:
            req_headers = dict(headers)
            req_headers.setdefault("Host", "127.0.0.1:8765")
            req_headers.setdefault("Accept", "text/event-stream")
            conn.request("GET", path, headers=req_headers)
            resp = conn.getresponse()
            if on_response_headers is not None and getattr(resp, "headers", None) is not None:
                on_response_headers(resp.headers)
            if resp.status != 200:
                _raise_for_non_200_response(resp, client_sock, deadline)
            yield _iter_response_lines(resp, client_sock, read_timeout, deadline)
        except (RemoteAPIError, ListenTimeoutError):
            raise
        except (OSError, http.client.HTTPException) as exc:
            if deadline is not None and time.monotonic() >= deadline:
                raise ListenTimeoutError("listen timeout elapsed") from exc
            raise NetworkTransportError(str(exc)) from exc
        finally:
            _close_http_response_immediately(resp)
            try:
                client_sock.shutdown(socket.SHUT_RDWR)
            except OSError:
                pass
            conn.close()
            app_getter().store.notify_all()
            worker.join(timeout=2.0)

    return _open


def parse_sse_frames(raw_lines: Iterator[bytes]) -> Iterator[SseEvent]:
    """Parse an SSE byte-line iterator into structured SseEvent items."""
    event_name = "message"
    event_id: int | None = None
    data_lines: list[str] = []

    for raw in raw_lines:
        line = raw.decode("utf-8", errors="replace").rstrip("\r\n")
        if not line:
            if data_lines:
                joined = "\n".join(data_lines)
                payload = json.loads(joined)
                yield SseEvent(event=event_name, event_id=event_id, data=payload)
            event_name = "message"
            event_id = None
            data_lines = []
            continue
        if line.startswith(":"):
            continue
        if ":" in line:
            field, val = line.split(":", 1)
            if val.startswith(" "):
                val = val[1:]
        else:
            field, val = line, ""

        if field == "event":
            event_name = val.strip() or "message"
        elif field == "id":
            try:
                event_id = int(val.strip())
            except ValueError:
                event_id = None
        elif field == "data":
            data_lines.append(val)


class ReviewClient:
    """Client for creating rooms, joining, sending turns, and listening via SSE push."""

    def __init__(
        self,
        base_url: str = "http://127.0.0.1:8765",
        token: str | None = None,
        transport: TransportCallable | None = None,
        sse_opener: SseOpenerCallable | None = None,
    ) -> None:
        self.base_url = base_url.rstrip("/")
        self.token = token
        self.last_server_version: str | None = None
        self.last_server_skill_hash: str | None = None
        self.last_server_capabilities: set[str] = set()
        self._saw_response_headers: bool = False
        self._verified_project_by_room_id: dict[str, dict[str, Any]] = {}
        self._transport = transport or urllib_transport(
            self.base_url,
            on_response_headers=self._capture_response_headers,
        )
        self._sse_opener = sse_opener or http_sse_opener(
            self.base_url,
            on_response_headers=self._capture_response_headers,
        )

    def _capture_response_headers(self, resp_headers: Any) -> None:
        if resp_headers is None:
            return
        getter = getattr(resp_headers, "get", None)
        if not callable(getter):
            return
        self._saw_response_headers = True
        ver = getter("X-XReview-Version") or getter("x-xreview-version")
        self.last_server_version = ver.strip() if isinstance(ver, str) and ver.strip() else None
        sk_hash = getter("X-XReview-Skill-Hash") or getter("x-xreview-skill-hash")
        self.last_server_skill_hash = (
            sk_hash.strip() if isinstance(sk_hash, str) and sk_hash.strip() else None
        )
        caps = getter("X-XReview-Capabilities") or getter("x-xreview-capabilities")
        if isinstance(caps, str):
            self.last_server_capabilities = {
                item.strip() for item in caps.split(",") if item.strip()
            }
        else:
            self.last_server_capabilities = set()

    def pop_verified_project_for_room(self, room_id: str) -> dict[str, Any] | None:
        return self._verified_project_by_room_id.pop(room_id, None)

    def ensure_server_supports_features(
        self,
        required_features: set[str],
        timeout: float = 10.0,
    ) -> bool:
        """Verify server capabilities before mutating calls so old servers never silently strip fields."""
        if not required_features:
            return False
        if not self._saw_response_headers:
            try:
                self.health(timeout=timeout)
            except RemoteAPIError as exc:
                exc.before_mutation = True  # type: ignore[attr-defined]
                raise
        if self._saw_response_headers:
            missing = sorted(required_features - self.last_server_capabilities)
            if missing:
                err = RemoteAPIError(
                    501,
                    "feature_not_supported",
                    (
                        f"server {self.base_url} does not support {', '.join(missing)}; "
                        "upgrade/deploy the Cross-Review server before using these fields"
                    ),
                )
                err.before_mutation = True  # type: ignore[attr-defined]
                raise err
            return True
        return False

    def _verify_post_response_features(
        self,
        required_features: set[str],
        project_obj: dict[str, Any] | None,
        room_obj: dict[str, Any] | None = None,
    ) -> None:
        if not required_features:
            return
        missing: list[str] = []
        if self._saw_response_headers:
            for feat in sorted(required_features - self.last_server_capabilities):
                if feat not in missing:
                    missing.append(feat)
        pdict = project_obj if isinstance(project_obj, dict) else {}
        rdict = room_obj if isinstance(room_obj, dict) else {}
        cand_r = rdict
        if not cand_r and isinstance(pdict.get("active_room"), dict):
            cand_r = pdict["active_room"]
        if not cand_r and isinstance(pdict.get("latest_room"), dict):
            cand_r = pdict["latest_room"]
        if "goal_spec" in required_features and "goal_spec" not in pdict and "goal_spec" not in missing:
            missing.append("goal_spec")
        if "artifacts" in required_features and "artifacts" not in pdict and "artifacts" not in missing:
            missing.append("artifacts")
        if "project_pause" in required_features and "operator_paused" not in pdict and "project_pause" not in missing:
            missing.append("project_pause")
        if (
            "project_roadmap" in required_features
            and ("outcomes" not in pdict or "steps" not in pdict or "roadmap_summary" not in pdict)
            and "project_roadmap" not in missing
        ):
            missing.append("project_roadmap")
        if "room_findings" in required_features and cand_r and "findings" not in cand_r and "room_findings" not in missing:
            missing.append("room_findings")
        if "version_binding" in required_features and cand_r and "version_binding" not in cand_r and "version_binding" not in missing:
            missing.append("version_binding")
        if "telegram_live_status" in required_features:
            if (pdict and "activity_state" not in pdict) or (cand_r and "activity_state" not in cand_r):
                if "telegram_live_status" not in missing:
                    missing.append("telegram_live_status")
        if missing:
            pid = pdict.get("project_id") or rdict.get("project_id")
            rid = (
                (pdict.get("active_room") or {}).get("room_id")
                if isinstance(pdict.get("active_room"), dict)
                else rdict.get("room_id")
            )
            ref_hint = ""
            if isinstance(pid, str) and pid:
                proj_url = f"{self.base_url}/p/{pid}"
                room_part = f" (room_id={rid})" if isinstance(rid, str) and rid else ""
                ref_hint = (
                    f" after writing project_id={pid}{room_part}; "
                    f"check 'status {proj_url}' instead of retrying creation to avoid duplicates"
                )
            elif isinstance(rid, str) and rid:
                room_url = f"{self.base_url}/r/{rid}"
                ref_hint = (
                    f" after writing room_id={rid}; "
                    f"check 'status {room_url}' instead of retrying to avoid duplicates"
                )
            err = RemoteAPIError(
                501,
                "feature_not_supported",
                f"server {self.base_url} does not support {', '.join(missing)}{ref_hint}",
            )
            err.after_mutation = True  # type: ignore[attr-defined]
            err.created_project_id = pid  # type: ignore[attr-defined]
            err.created_room_id = rid  # type: ignore[attr-defined]
            raise err

    def _request(
        self,
        method: str,
        path: str,
        payload: dict[str, Any] | None = None,
        token: str | None = None,
        timeout: float = 30.0,
    ) -> dict[str, Any]:
        headers: dict[str, str] = {"Accept": "application/json"}
        eff_token = token if token is not None else self.token
        if eff_token:
            headers["Authorization"] = f"Bearer {eff_token}"
        body: bytes | None = None
        if payload is not None:
            headers["Content-Type"] = "application/json"
            body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
            if len(body) > MAX_BODY_BYTES:
                raise RemoteAPIError(
                    413,
                    "payload_too_large",
                    (
                        f"request body ({len(body)} bytes) exceeds {MAX_BODY_BYTES} byte limit; "
                        "omit unchanged artifact 'content' fields when updating by key"
                    ),
                )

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

    def health(self, timeout: float = 30.0) -> dict[str, Any]:
        res = self._request("GET", "/api/health", timeout=timeout)
        ver = res.get("version")
        if isinstance(ver, str) and ver.strip():
            self.last_server_version = ver.strip()
        return res

    def get_skill_bundle(self, include_files: bool = False, timeout: float = 30.0) -> dict[str, Any]:
        suffix = "?include_files=1" if include_files else ""
        return self._request("GET", f"/api/skill{suffix}", timeout=timeout)

    def list_rooms(self, timeout: float = 30.0) -> list[dict[str, Any]]:
        return self._request("GET", "/api/rooms", timeout=timeout)["rooms"]

    def get_room(self, room_id: str, timeout: float = 30.0) -> dict[str, Any]:
        return self._request("GET", f"/api/rooms/{room_id}", timeout=timeout)["room"]

    def create_room(
        self,
        title: str,
        developer_client: str = "Antigravity",
        reviewer_client: str = "",
        room_id: str | None = None,
        subtask: str | None = None,
        initial_turn: dict[str, Any] | None = None,
        request_id: str | None = None,
        *,
        findings: list[dict[str, Any]] | None = None,
        base_commit: str | None = None,
        head_commit: str | None = None,
        verification: str | None = None,
        options: list[str] | None = None,
        recommendation: str | None = None,
    ) -> dict[str, Any]:
        req_caps: set[str] = set()
        init_is_dict = isinstance(initial_turn, dict)
        if findings is not None or (init_is_dict and initial_turn.get("findings") is not None):
            req_caps.add("room_findings")
        if any(
            val is not None
            for val in (
                base_commit,
                head_commit,
                verification,
                initial_turn.get("base_commit") if init_is_dict else None,
                initial_turn.get("head_commit") if init_is_dict else None,
                initial_turn.get("reviewed_commit") if init_is_dict else None,
                initial_turn.get("verification") if init_is_dict else None,
            )
        ):
            req_caps.add("version_binding")
        if any(
            val is not None
            for val in (
                options,
                recommendation,
                initial_turn.get("options") if init_is_dict else None,
                initial_turn.get("question_options") if init_is_dict else None,
                initial_turn.get("recommendation") if init_is_dict else None,
            )
        ):
            req_caps.add("telegram_live_status")
        self.ensure_server_supports_features(req_caps)

        payload: dict[str, Any] = {
            "title": title,
            "developer_client": developer_client,
        }
        if subtask is not None:
            payload["subtask"] = subtask
        if reviewer_client:
            payload["reviewer_client"] = reviewer_client
        if room_id is not None:
            payload["room_id"] = room_id
        if initial_turn is not None:
            payload["initial_turn"] = initial_turn
        if findings is not None:
            payload["findings"] = findings
        if base_commit is not None:
            payload["base_commit"] = base_commit
        if head_commit is not None:
            payload["head_commit"] = head_commit
        if verification is not None:
            payload["verification"] = verification
        if options is not None:
            payload["options"] = options
        if recommendation is not None:
            payload["recommendation"] = recommendation
        if request_id is not None:
            payload["request_id"] = request_id
        room = self._request("POST", "/api/rooms", payload=payload)["room"]
        self._verify_post_response_features(req_caps, None, room)
        return room

    def join_room(
        self,
        room_id: str,
        client_name: str,
        role: str = "reviewer",
        claim: bool = True,
        subtask: str | None = None,
    ) -> dict[str, Any]:
        payload: dict[str, Any] = {
            "client_name": client_name,
            "role": role,
            "claim": claim,
        }
        if subtask is not None:
            payload["subtask"] = subtask
        return self._request(
            "POST",
            f"/api/rooms/{room_id}/join",
            payload=payload,
        )

    def update_progress(
        self,
        room_id: str,
        actor: str,
        expected_turn_seq: int,
        subtask: str | None = None,
        claim: bool = True,
        client_name: str | None = None,
        timeout: float = 30.0,
        *,
        expected_state_version: int | None = None,
        goal: str | None = None,
        goal_spec: str | None = None,
        artifacts: list[dict[str, Any]] | None = None,
        outcomes: list[dict[str, Any]] | None = None,
        steps: list[dict[str, Any]] | None = None,
        step_updates: list[dict[str, Any]] | None = None,
        empty_roadmap: bool = False,
        done_items: list[str] | None = None,
        remaining_items: list[str] | None = None,
        deferred_items: list[dict[str, str]] | None = None,
        current_stage: str | None = None,
        final_review: bool | None = None,
        findings: list[dict[str, Any]] | None = None,
        request_id: str | None = None,
    ) -> dict[str, Any]:
        req_caps: set[str] = set()
        if goal is not None or goal_spec is not None:
            req_caps.add("goal_spec")
        if artifacts is not None:
            req_caps.add("artifacts")
        if (
            outcomes is not None
            or steps is not None
            or step_updates is not None
            or bool(empty_roadmap)
        ):
            req_caps.add("project_roadmap")
        if findings is not None:
            req_caps.add("room_findings")
        self.ensure_server_supports_features(req_caps, timeout=min(10.0, timeout))

        payload: dict[str, Any] = {
            "actor": actor,
            "expected_turn_seq": expected_turn_seq,
            "claim": claim,
        }
        if subtask is not None:
            payload["subtask"] = subtask
        if client_name is not None:
            payload["client_name"] = client_name
        if expected_state_version is not None:
            payload["expected_state_version"] = expected_state_version
        if goal is not None:
            payload["goal"] = goal
        if goal_spec is not None:
            payload["goal_spec"] = goal_spec
        if artifacts is not None:
            payload["artifacts"] = artifacts
        if outcomes is not None:
            payload["outcomes"] = outcomes
        if steps is not None:
            payload["steps"] = steps
        if step_updates is not None:
            payload["step_updates"] = step_updates
        if empty_roadmap:
            payload["empty_roadmap"] = True
        if findings is not None:
            payload["findings"] = findings
        if done_items is not None:
            payload["done_items"] = done_items
        if remaining_items is not None:
            payload["remaining_items"] = remaining_items
        if deferred_items is not None:
            payload["deferred_items"] = deferred_items
        if current_stage is not None:
            payload["current_stage"] = current_stage
        if final_review is not None:
            payload["final_review"] = final_review
        if request_id is not None:
            payload["request_id"] = request_id
        res = self._request(
            "POST",
            f"/api/rooms/{room_id}/progress",
            payload=payload,
            timeout=timeout,
        )
        self._verify_post_response_features(req_caps, res.get("project"), res.get("room"))
        return res

    def send_turn(
        self,
        room_id: str,
        actor: str,
        expected_turn_seq: int,
        summary_primary: str,
        summary_next: str,
        details: str = "",
        action: str | None = None,
        client_name: str | None = None,
        subtask: str | None = None,
        seen_operator_msg_id: int | None = None,
        request_id: str | None = None,
        *,
        expected_state_version: int | None = None,
        goal: str | None = None,
        goal_spec: str | None = None,
        artifacts: list[dict[str, Any]] | None = None,
        verified_artifact_keys: list[str] | None = None,
        outcomes: list[dict[str, Any]] | None = None,
        steps: list[dict[str, Any]] | None = None,
        step_updates: list[dict[str, Any]] | None = None,
        empty_roadmap: bool = False,
        done_items: list[str] | None = None,
        remaining_items: list[str] | None = None,
        deferred_items: list[dict[str, str]] | None = None,
        current_stage: str | None = None,
        final_review: bool | None = None,
        findings: list[dict[str, Any]] | None = None,
        base_commit: str | None = None,
        head_commit: str | None = None,
        reviewed_commit: str | None = None,
        verification: str | None = None,
        options: list[str] | None = None,
        recommendation: str | None = None,
    ) -> dict[str, Any]:
        req_caps: set[str] = set()
        if goal is not None or goal_spec is not None:
            req_caps.add("goal_spec")
        if artifacts is not None or verified_artifact_keys is not None:
            req_caps.add("artifacts")
        if (
            outcomes is not None
            or steps is not None
            or step_updates is not None
            or bool(empty_roadmap)
        ):
            req_caps.add("project_roadmap")
        if findings is not None:
            req_caps.add("room_findings")
        if any(
            val is not None
            for val in (base_commit, head_commit, reviewed_commit, verification)
        ):
            req_caps.add("version_binding")
        if options is not None or recommendation is not None:
            req_caps.add("telegram_live_status")
        self.ensure_server_supports_features(req_caps)

        payload: dict[str, Any] = {
            "actor": actor,
            "expected_turn_seq": expected_turn_seq,
            "summary_primary": summary_primary,
            "summary_next": summary_next,
            "details": details,
            "request_id": request_id or f"turn-{uuid.uuid4().hex}",
        }
        if action is not None:
            payload["action"] = action
        if client_name is not None:
            payload["client_name"] = client_name
        if subtask is not None:
            payload["subtask"] = subtask
        if seen_operator_msg_id is not None:
            payload["seen_operator_msg_id"] = seen_operator_msg_id
        if expected_state_version is not None:
            payload["expected_state_version"] = expected_state_version
        if goal is not None:
            payload["goal"] = goal
        if goal_spec is not None:
            payload["goal_spec"] = goal_spec
        if artifacts is not None:
            payload["artifacts"] = artifacts
        if verified_artifact_keys is not None:
            payload["verified_artifact_keys"] = verified_artifact_keys
        if outcomes is not None:
            payload["outcomes"] = outcomes
        if steps is not None:
            payload["steps"] = steps
        if step_updates is not None:
            payload["step_updates"] = step_updates
        if empty_roadmap:
            payload["empty_roadmap"] = True
        if findings is not None:
            payload["findings"] = findings
        if base_commit is not None:
            payload["base_commit"] = base_commit
        if head_commit is not None:
            payload["head_commit"] = head_commit
        if reviewed_commit is not None:
            payload["reviewed_commit"] = reviewed_commit
        if verification is not None:
            payload["verification"] = verification
        if options is not None:
            payload["options"] = options
        if recommendation is not None:
            payload["recommendation"] = recommendation
        if done_items is not None:
            payload["done_items"] = done_items
        if remaining_items is not None:
            payload["remaining_items"] = remaining_items
        if deferred_items is not None:
            payload["deferred_items"] = deferred_items
        if current_stage is not None:
            payload["current_stage"] = current_stage
        if final_review is not None:
            payload["final_review"] = final_review
        res = self._request("POST", f"/api/rooms/{room_id}/turns", payload=payload)
        self._verify_post_response_features(req_caps, res.get("project"), res.get("room"))
        return res

    def send_operator_message(
        self,
        room_id: str,
        text: str,
        author_name: str = "Оператор",
        target_role: str | None = None,
        request_id: str | None = None,
    ) -> dict[str, Any]:
        payload: dict[str, Any] = {
            "text": text,
            "author_name": author_name,
            "request_id": request_id or f"op-{uuid.uuid4().hex}",
        }
        if target_role is not None:
            payload["target_role"] = target_role
        return self._request("POST", f"/api/rooms/{room_id}/messages", payload=payload)

    def list_projects(self, timeout: float = 30.0) -> list[dict[str, Any]]:
        return self._request("GET", "/api/projects", timeout=timeout)["projects"]

    def get_project(self, project_id: str, timeout: float = 30.0) -> dict[str, Any]:
        return self._request("GET", f"/api/projects/{project_id}", timeout=timeout)["project"]

    def create_project(
        self,
        title: str,
        goal: str,
        remaining_items: list[str] | None = None,
        done_items: list[str] | None = None,
        deferred_items: list[dict[str, str]] | None = None,
        current_stage: str | None = None,
        subtask: str | None = None,
        developer_client: str = "Antigravity",
        reviewer_client: str = "",
        project_id: str | None = None,
        room_id: str | None = None,
        review_title: str | None = None,
        final_review: bool = False,
        initial_turn: dict[str, Any] | None = None,
        request_id: str | None = None,
        *,
        goal_spec: str | None = None,
        artifacts: list[dict[str, Any]] | None = None,
        outcomes: list[dict[str, Any]] | None = None,
        steps: list[dict[str, Any]] | None = None,
        findings: list[dict[str, Any]] | None = None,
        base_commit: str | None = None,
        head_commit: str | None = None,
        verification: str | None = None,
        options: list[str] | None = None,
        recommendation: str | None = None,
    ) -> dict[str, Any]:
        req_caps: set[str] = set()
        init_p_is_dict = isinstance(initial_turn, dict)
        if goal_spec is not None:
            req_caps.add("goal_spec")
        if artifacts is not None:
            req_caps.add("artifacts")
        if outcomes is not None or steps is not None:
            req_caps.add("project_roadmap")
        if findings is not None or (init_p_is_dict and initial_turn.get("findings") is not None):
            req_caps.add("room_findings")
        if any(
            val is not None
            for val in (
                base_commit,
                head_commit,
                verification,
                initial_turn.get("base_commit") if init_p_is_dict else None,
                initial_turn.get("head_commit") if init_p_is_dict else None,
                initial_turn.get("reviewed_commit") if init_p_is_dict else None,
                initial_turn.get("verification") if init_p_is_dict else None,
            )
        ):
            req_caps.add("version_binding")
        if any(
            val is not None
            for val in (
                options,
                recommendation,
                initial_turn.get("options") if init_p_is_dict else None,
                initial_turn.get("question_options") if init_p_is_dict else None,
                initial_turn.get("recommendation") if init_p_is_dict else None,
            )
        ):
            req_caps.add("telegram_live_status")
        self.ensure_server_supports_features(req_caps)

        payload: dict[str, Any] = {
            "title": title,
            "goal": goal,
            "developer_client": developer_client,
            "final_review": final_review,
        }
        if remaining_items is not None:
            payload["remaining_items"] = remaining_items
        if goal_spec is not None:
            payload["goal_spec"] = goal_spec
        if artifacts is not None:
            payload["artifacts"] = artifacts
        if outcomes is not None:
            payload["outcomes"] = outcomes
        if steps is not None:
            payload["steps"] = steps
        if done_items is not None:
            payload["done_items"] = done_items
        if deferred_items is not None:
            payload["deferred_items"] = deferred_items
        if current_stage is not None:
            payload["current_stage"] = current_stage
        if subtask is not None:
            payload["subtask"] = subtask
        if reviewer_client:
            payload["reviewer_client"] = reviewer_client
        if project_id is not None:
            payload["project_id"] = project_id
        if room_id is not None:
            payload["room_id"] = room_id
        if review_title is not None:
            payload["review_title"] = review_title
        if initial_turn is not None:
            payload["initial_turn"] = initial_turn
        if findings is not None:
            payload["findings"] = findings
        if base_commit is not None:
            payload["base_commit"] = base_commit
        if head_commit is not None:
            payload["head_commit"] = head_commit
        if verification is not None:
            payload["verification"] = verification
        if options is not None:
            payload["options"] = options
        if recommendation is not None:
            payload["recommendation"] = recommendation
        if request_id is not None:
            payload["request_id"] = request_id
        proj = self._request("POST", "/api/projects", payload=payload)["project"]
        self._verify_post_response_features(req_caps, proj)
        return proj

    def join_project(
        self,
        project_id: str,
        client_name: str,
        role: str = "reviewer",
        claim: bool = True,
        subtask: str | None = None,
    ) -> dict[str, Any]:
        payload: dict[str, Any] = {
            "client_name": client_name,
            "role": role,
            "claim": claim,
        }
        if subtask is not None:
            payload["subtask"] = subtask
        return self._request("POST", f"/api/projects/{project_id}/join", payload=payload)

    def start_project_review(
        self,
        project_id: str,
        expected_state_version: int,
        done_items: list[str] | None = None,
        remaining_items: list[str] | None = None,
        summary_primary: str = "",
        summary_next: str = "",
        details: str = "",
        action: str = "review",
        deferred_items: list[dict[str, str]] | None = None,
        current_stage: str | None = None,
        subtask: str | None = None,
        title: str | None = None,
        final_review: bool = False,
        client_name: str | None = None,
        room_id: str | None = None,
        request_id: str | None = None,
        *,
        goal: str | None = None,
        goal_spec: str | None = None,
        artifacts: list[dict[str, Any]] | None = None,
        outcomes: list[dict[str, Any]] | None = None,
        steps: list[dict[str, Any]] | None = None,
        step_updates: list[dict[str, Any]] | None = None,
        empty_roadmap: bool = False,
        findings: list[dict[str, Any]] | None = None,
        base_commit: str | None = None,
        head_commit: str | None = None,
        verification: str | None = None,
        options: list[str] | None = None,
        recommendation: str | None = None,
    ) -> dict[str, Any]:
        req_caps: set[str] = set()
        if goal is not None or goal_spec is not None:
            req_caps.add("goal_spec")
        if artifacts is not None:
            req_caps.add("artifacts")
        if (
            outcomes is not None
            or steps is not None
            or step_updates is not None
            or bool(empty_roadmap)
        ):
            req_caps.add("project_roadmap")
        if findings is not None:
            req_caps.add("room_findings")
        if any(val is not None for val in (base_commit, head_commit, verification)):
            req_caps.add("version_binding")
        if options is not None or recommendation is not None:
            req_caps.add("telegram_live_status")
        self.ensure_server_supports_features(req_caps)

        req_id = request_id or f"rev-{uuid.uuid4().hex}"
        init_turn_dict: dict[str, Any] = {
            "action": action,
            "summary_primary": summary_primary,
            "summary_next": summary_next,
            "details": details,
            "request_id": req_id,
        }
        if base_commit is not None:
            init_turn_dict["base_commit"] = base_commit
        if head_commit is not None:
            init_turn_dict["head_commit"] = head_commit
        if verification is not None:
            init_turn_dict["verification"] = verification
        if options is not None:
            init_turn_dict["options"] = options
        if recommendation is not None:
            init_turn_dict["recommendation"] = recommendation
        if findings is not None:
            init_turn_dict["findings"] = findings
        payload: dict[str, Any] = {
            "expected_state_version": expected_state_version,
            "final_review": final_review,
            "request_id": req_id,
            "initial_turn": init_turn_dict,
        }
        if done_items is not None:
            payload["done_items"] = done_items
        if remaining_items is not None:
            payload["remaining_items"] = remaining_items
        if goal is not None:
            payload["goal"] = goal
        if goal_spec is not None:
            payload["goal_spec"] = goal_spec
        if artifacts is not None:
            payload["artifacts"] = artifacts
        if outcomes is not None:
            payload["outcomes"] = outcomes
        if steps is not None:
            payload["steps"] = steps
        if step_updates is not None:
            payload["step_updates"] = step_updates
        if empty_roadmap:
            payload["empty_roadmap"] = True
        if deferred_items is not None:
            payload["deferred_items"] = deferred_items
        if current_stage is not None:
            payload["current_stage"] = current_stage
        if subtask is not None:
            payload["subtask"] = subtask
        if title is not None:
            payload["title"] = title
        if client_name is not None:
            payload["developer_client"] = client_name
        if room_id is not None:
            payload["room_id"] = room_id
        res = self._request("POST", f"/api/projects/{project_id}/reviews", payload=payload)
        self._verify_post_response_features(req_caps, res.get("project"), res.get("room"))
        return res

    def update_project_progress(
        self,
        project_id: str,
        actor: str,
        expected_state_version: int | None = None,
        room_id: str | None = None,
        expected_turn_seq: int | None = None,
        subtask: str | None = None,
        current_stage: str | None = None,
        done_items: list[str] | None = None,
        remaining_items: list[str] | None = None,
        deferred_items: list[dict[str, str]] | None = None,
        final_review: bool | None = None,
        claim: bool = True,
        client_name: str | None = None,
        timeout: float = 30.0,
        *,
        goal: str | None = None,
        goal_spec: str | None = None,
        artifacts: list[dict[str, Any]] | None = None,
        outcomes: list[dict[str, Any]] | None = None,
        steps: list[dict[str, Any]] | None = None,
        step_updates: list[dict[str, Any]] | None = None,
        empty_roadmap: bool = False,
        findings: list[dict[str, Any]] | None = None,
        wait_external: bool | None = None,
        request_id: str | None = None,
    ) -> dict[str, Any]:
        req_caps: set[str] = set()
        if goal is not None or goal_spec is not None:
            req_caps.add("goal_spec")
        if artifacts is not None:
            req_caps.add("artifacts")
        if (
            outcomes is not None
            or steps is not None
            or step_updates is not None
            or bool(empty_roadmap)
        ):
            req_caps.add("project_roadmap")
        if findings is not None:
            req_caps.add("room_findings")
        if wait_external is not None:
            req_caps.add("telegram_live_status")
        self.ensure_server_supports_features(req_caps, timeout=min(10.0, timeout))

        payload: dict[str, Any] = {
            "actor": actor,
            "claim": claim,
        }
        if expected_state_version is not None:
            payload["expected_state_version"] = expected_state_version
        if room_id is not None:
            payload["room_id"] = room_id
        if expected_turn_seq is not None:
            payload["expected_turn_seq"] = expected_turn_seq
        if subtask is not None:
            payload["subtask"] = subtask
        if current_stage is not None:
            payload["current_stage"] = current_stage
        if goal is not None:
            payload["goal"] = goal
        if goal_spec is not None:
            payload["goal_spec"] = goal_spec
        if artifacts is not None:
            payload["artifacts"] = artifacts
        if outcomes is not None:
            payload["outcomes"] = outcomes
        if steps is not None:
            payload["steps"] = steps
        if step_updates is not None:
            payload["step_updates"] = step_updates
        if empty_roadmap:
            payload["empty_roadmap"] = True
        if findings is not None:
            payload["findings"] = findings
        if done_items is not None:
            payload["done_items"] = done_items
        if remaining_items is not None:
            payload["remaining_items"] = remaining_items
        if deferred_items is not None:
            payload["deferred_items"] = deferred_items
        if final_review is not None:
            payload["final_review"] = final_review
        if wait_external is not None:
            payload["wait_external"] = wait_external
        if client_name is not None:
            payload["client_name"] = client_name
        if request_id is not None:
            payload["request_id"] = request_id
        res = self._request(
            "POST",
            f"/api/projects/{project_id}/progress",
            payload=payload,
            timeout=timeout,
        )
        self._verify_post_response_features(req_caps, res.get("project"), res.get("room"))
        return res

    def send_project_turn(
        self,
        project_id: str,
        room_id: str,
        actor: str,
        expected_turn_seq: int,
        summary_primary: str,
        summary_next: str,
        details: str = "",
        action: str | None = None,
        client_name: str | None = None,
        subtask: str | None = None,
        seen_operator_msg_id: int | None = None,
        expected_state_version: int | None = None,
        done_items: list[str] | None = None,
        remaining_items: list[str] | None = None,
        deferred_items: list[dict[str, str]] | None = None,
        current_stage: str | None = None,
        final_review: bool | None = None,
        request_id: str | None = None,
        *,
        goal: str | None = None,
        goal_spec: str | None = None,
        artifacts: list[dict[str, Any]] | None = None,
        verified_artifact_keys: list[str] | None = None,
        outcomes: list[dict[str, Any]] | None = None,
        steps: list[dict[str, Any]] | None = None,
        step_updates: list[dict[str, Any]] | None = None,
        empty_roadmap: bool = False,
        findings: list[dict[str, Any]] | None = None,
        base_commit: str | None = None,
        head_commit: str | None = None,
        reviewed_commit: str | None = None,
        verification: str | None = None,
        options: list[str] | None = None,
        recommendation: str | None = None,
    ) -> dict[str, Any]:
        req_caps: set[str] = set()
        if goal is not None or goal_spec is not None:
            req_caps.add("goal_spec")
        if artifacts is not None or verified_artifact_keys is not None:
            req_caps.add("artifacts")
        if (
            outcomes is not None
            or steps is not None
            or step_updates is not None
            or bool(empty_roadmap)
        ):
            req_caps.add("project_roadmap")
        if findings is not None:
            req_caps.add("room_findings")
        if any(
            val is not None
            for val in (base_commit, head_commit, reviewed_commit, verification)
        ):
            req_caps.add("version_binding")
        if options is not None or recommendation is not None:
            req_caps.add("telegram_live_status")
        self.ensure_server_supports_features(req_caps)

        payload: dict[str, Any] = {
            "room_id": room_id,
            "actor": actor,
            "expected_turn_seq": expected_turn_seq,
            "summary_primary": summary_primary,
            "summary_next": summary_next,
            "details": details,
            "request_id": request_id or f"turn-{uuid.uuid4().hex}",
        }
        if action is not None:
            payload["action"] = action
        if client_name is not None:
            payload["client_name"] = client_name
        if subtask is not None:
            payload["subtask"] = subtask
        if seen_operator_msg_id is not None:
            payload["seen_operator_msg_id"] = seen_operator_msg_id
        if expected_state_version is not None:
            payload["expected_state_version"] = expected_state_version
        if goal is not None:
            payload["goal"] = goal
        if goal_spec is not None:
            payload["goal_spec"] = goal_spec
        if artifacts is not None:
            payload["artifacts"] = artifacts
        if verified_artifact_keys is not None:
            payload["verified_artifact_keys"] = verified_artifact_keys
        if outcomes is not None:
            payload["outcomes"] = outcomes
        if steps is not None:
            payload["steps"] = steps
        if step_updates is not None:
            payload["step_updates"] = step_updates
        if empty_roadmap:
            payload["empty_roadmap"] = True
        if findings is not None:
            payload["findings"] = findings
        if base_commit is not None:
            payload["base_commit"] = base_commit
        if head_commit is not None:
            payload["head_commit"] = head_commit
        if reviewed_commit is not None:
            payload["reviewed_commit"] = reviewed_commit
        if verification is not None:
            payload["verification"] = verification
        if options is not None:
            payload["options"] = options
        if recommendation is not None:
            payload["recommendation"] = recommendation
        if done_items is not None:
            payload["done_items"] = done_items
        if remaining_items is not None:
            payload["remaining_items"] = remaining_items
        if deferred_items is not None:
            payload["deferred_items"] = deferred_items
        if current_stage is not None:
            payload["current_stage"] = current_stage
        if final_review is not None:
            payload["final_review"] = final_review
        res = self._request("POST", f"/api/projects/{project_id}/turns", payload=payload)
        self._verify_post_response_features(req_caps, res.get("project"), res.get("room"))
        return res

    def complete_project(
        self,
        project_id: str,
        actor: str,
        expected_state_version: int,
        summary_primary: str,
        summary_next: str = "",
        seen_operator_msg_id: int | None = None,
        done_items: list[str] | None = None,
        remaining_items: list[str] | None = None,
        deferred_items: list[dict[str, str]] | None = None,
        request_id: str | None = None,
    ) -> dict[str, Any]:
        payload: dict[str, Any] = {
            "actor": actor,
            "expected_state_version": expected_state_version,
            "summary_primary": summary_primary,
            "summary_next": summary_next,
            "request_id": request_id or f"comp-{uuid.uuid4().hex}",
        }
        if seen_operator_msg_id is not None:
            payload["seen_operator_msg_id"] = seen_operator_msg_id
        if done_items is not None:
            payload["done_items"] = done_items
        if remaining_items is not None:
            payload["remaining_items"] = remaining_items
        if deferred_items is not None:
            payload["deferred_items"] = deferred_items
        return self._request("POST", f"/api/projects/{project_id}/complete", payload=payload)

    def send_project_operator_message(
        self,
        project_id: str,
        text: str,
        author_name: str = "Оператор",
        target_role: str | None = None,
        request_id: str | None = None,
    ) -> dict[str, Any]:
        payload: dict[str, Any] = {
            "text": text,
            "author_name": author_name,
            "request_id": request_id or f"op-{uuid.uuid4().hex}",
        }
        if target_role is not None:
            payload["target_role"] = target_role
        return self._request("POST", f"/api/projects/{project_id}/messages", payload=payload)

    def pause_project(
        self,
        project_id: str,
        reason: str | None = None,
        timeout: float = 30.0,
    ) -> dict[str, Any]:
        self.ensure_server_supports_features({"project_pause"}, timeout=min(10.0, timeout))
        payload: dict[str, Any] = {"paused": True}
        if reason is not None:
            payload["reason"] = reason
        res = self._request("POST", f"/api/projects/{project_id}/pause", payload=payload, timeout=timeout)
        self._verify_post_response_features({"project_pause"}, res.get("project"))
        return res

    def resume_project(
        self,
        project_id: str,
        timeout: float = 30.0,
    ) -> dict[str, Any]:
        self.ensure_server_supports_features({"project_pause"}, timeout=min(10.0, timeout))
        res = self._request(
            "POST",
            f"/api/projects/{project_id}/resume",
            payload={"paused": False},
            timeout=timeout,
        )
        self._verify_post_response_features({"project_pause"}, res.get("project"))
        return res

    @contextmanager
    def stream_events(
        self,
        room_id: str | None = None,
        after_seq: int | None = None,
        max_events: int | None = None,
        read_timeout: float = 45.0,
        deadline: float | None = None,
        *,
        project_id: str | None = None,
        role: str | None = None,
        client_kind: str | None = None,
    ) -> Iterator[Iterator[SseEvent]]:
        if project_id:
            path = f"/api/projects/{project_id}/events"
        elif room_id:
            path = f"/api/rooms/{room_id}/events"
        else:
            path = "/api/events"
        params: dict[str, Any] = {}
        if max_events is not None:
            params["max_events"] = max_events
        if params:
            path = f"{path}?{urlencode(params)}"

        headers: dict[str, str] = {}
        if self.token:
            headers["Authorization"] = f"Bearer {self.token}"
        if after_seq is not None:
            headers["Last-Event-ID"] = str(after_seq)
        if client_kind:
            headers["X-XReview-Client-Kind"] = client_kind
        if role:
            headers["X-XReview-Role"] = role

        with self._sse_opener(path, headers, read_timeout, deadline) as raw_lines:
            yield parse_sse_frames(raw_lines)

    @staticmethod
    def _remaining_request_timeout(
        deadline: float | None,
        default_timeout: float = 30.0,
        last_seen_room: dict[str, Any] | None = None,
    ) -> float:
        if deadline is None:
            return default_timeout
        rem = deadline - time.monotonic()
        if rem <= 0:
            raise ListenTimeoutError("listen timeout elapsed", room=last_seen_room)
        return min(default_timeout, rem)

    def verify_and_claim_ready_room(
        self,
        room_id: str,
        canonical_role: str,
        claim_on_ready: bool = True,
        deadline: float | None = None,
        last_seen_room: dict[str, Any] | None = None,
    ) -> tuple[bool, dict[str, Any]]:
        """Fetch authoritative room state under deadline and retry claim if turn_count advanced concurrently."""
        seen = last_seen_room
        for _ in range(4):
            req_timeout = self._remaining_request_timeout(deadline, last_seen_room=seen)
            try:
                fresh = self.get_room(room_id, timeout=req_timeout)
            except NetworkTransportError as exc:
                if deadline is not None and time.monotonic() >= deadline:
                    raise ListenTimeoutError("listen timeout elapsed", room=seen) from exc
                raise
            seen = fresh
            if deadline is not None and time.monotonic() >= deadline:
                raise ListenTimeoutError("listen timeout elapsed", room=seen)
            if not is_room_ready_for_role(fresh, canonical_role):
                return False, fresh
            if not (
                claim_on_ready
                and fresh.get("ball") == canonical_role
                and fresh.get("work_state") != "in_progress"
            ):
                return True, fresh

            claim_timeout = self._remaining_request_timeout(deadline, last_seen_room=seen)
            try:
                claimed = self.update_progress(
                    room_id=room_id,
                    actor=canonical_role,
                    expected_turn_seq=int(fresh["turn_count"]),
                    claim=True,
                    timeout=claim_timeout,
                )
            except NetworkTransportError as exc:
                if deadline is not None and time.monotonic() >= deadline:
                    raise ListenTimeoutError("listen timeout elapsed", room=seen) from exc
                raise
            except RemoteAPIError as exc:
                if exc.status in (401, 403):
                    return True, fresh
                if exc.status == 409:
                    # Another transition occurred between GET and POST /progress; re-check and claim the new turn!
                    continue
                raise
            if deadline is not None and time.monotonic() >= deadline:
                raise ListenTimeoutError("listen timeout elapsed", room=claimed["room"])
            return True, claimed["room"]

        final_timeout = self._remaining_request_timeout(deadline, last_seen_room=seen)
        try:
            final_room = self.get_room(room_id, timeout=final_timeout)
        except NetworkTransportError as exc:
            if deadline is not None and time.monotonic() >= deadline:
                raise ListenTimeoutError("listen timeout elapsed", room=seen) from exc
            raise
        if deadline is not None and time.monotonic() >= deadline:
            raise ListenTimeoutError("listen timeout elapsed", room=final_room)
        return is_room_ready_for_role(final_room, canonical_role), final_room

    def _await_project_resume_if_linked_room_paused(
        self,
        verified_room: dict[str, Any],
        canonical_role: str,
        *,
        deadline: float | None,
        zero_timeout_probe: bool,
        read_timeout_sec: float,
        reconnect_delay_sec: float,
        claim_on_ready: bool,
        stop_on_opponent_timeout: bool,
        ignore_timeout_msg_id: int,
    ) -> dict[str, Any]:
        if (
            canonical_role != "developer"
            or not verified_room.get("project_id")
            or verified_room.get("ball") != "done"
        ):
            return verified_room
        proj_id = str(verified_room["project_id"])
        rem_tmo: float | None = None
        if zero_timeout_probe:
            rem_tmo = 0.0
        elif deadline is not None:
            rem_tmo = deadline - time.monotonic()
            if rem_tmo <= 0:
                raise ListenTimeoutError("listen timeout elapsed", room=verified_room)
        outcome = self.listen_for_project(
            proj_id,
            role="developer",
            watched_room_id=str(verified_room["room_id"]),
            overall_timeout_sec=rem_tmo,
            read_timeout_sec=read_timeout_sec,
            reconnect_delay_sec=reconnect_delay_sec,
            claim_on_ready=claim_on_ready,
            stop_on_opponent_timeout=stop_on_opponent_timeout,
            ignore_timeout_msg_id=ignore_timeout_msg_id,
        )
        ready_room = outcome.get("room") if isinstance(outcome.get("room"), dict) else verified_room
        if isinstance(outcome.get("project"), dict):
            self._verified_project_by_room_id[str(ready_room["room_id"])] = outcome["project"]
        return ready_room

    def listen_for_ball(
        self,
        room_id: str,
        role: str,
        overall_timeout_sec: float | None = None,
        read_timeout_sec: float = 45.0,
        reconnect_delay_sec: float = 1.0,
        claim_on_ready: bool = True,
        after_seq: int | None = None,
        stop_on_opponent_timeout: bool = True,
        ignore_timeout_msg_id: int = 0,
    ) -> dict[str, Any]:
        """Listen on SSE push stream until ball currently belongs to `role`, own operator pause, or `done`."""
        canonical_role = normalize_role(role, "role")
        last_seq: int | None = after_seq
        last_seen_room: dict[str, Any] | None = None
        need_fresh_probe = False

        if overall_timeout_sec is not None and overall_timeout_sec <= 0:
            ok, snap = self.verify_and_claim_ready_room(
                room_id,
                canonical_role,
                claim_on_ready=claim_on_ready,
                deadline=None,
            )
            if ok:
                return self._await_project_resume_if_linked_room_paused(
                    snap,
                    canonical_role,
                    deadline=None,
                    zero_timeout_probe=True,
                    read_timeout_sec=read_timeout_sec,
                    reconnect_delay_sec=reconnect_delay_sec,
                    claim_on_ready=claim_on_ready,
                    stop_on_opponent_timeout=stop_on_opponent_timeout,
                    ignore_timeout_msg_id=ignore_timeout_msg_id,
                )
            if stop_on_opponent_timeout:
                tmo = _extract_opponent_timeout_for_role(snap, canonical_role, ignore_timeout_msg_id)
                if tmo is not None:
                    raise OpponentTimeoutError(tmo[1], room=snap, timeout_message_id=tmo[0])
            raise ListenTimeoutError(
                f"ball is {snap.get('ball')!r}, not actionable for {canonical_role}",
                room=snap,
            )

        deadline = (
            (time.monotonic() + overall_timeout_sec)
            if overall_timeout_sec is not None
            else None
        )

        while True:
            eff_read_timeout = read_timeout_sec
            if deadline is not None:
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    raise ListenTimeoutError(
                        f"timed out waiting for ball ({canonical_role})",
                        room=last_seen_room,
                    )
                eff_read_timeout = min(read_timeout_sec, max(0.01, remaining))

            try:
                if need_fresh_probe:
                    ok, probed = self.verify_and_claim_ready_room(
                        room_id,
                        canonical_role,
                        claim_on_ready=claim_on_ready,
                        deadline=deadline,
                        last_seen_room=last_seen_room,
                    )
                    last_seen_room = probed
                    need_fresh_probe = False
                    if ok:
                        return self._await_project_resume_if_linked_room_paused(
                            probed,
                            canonical_role,
                            deadline=deadline,
                            zero_timeout_probe=False,
                            read_timeout_sec=read_timeout_sec,
                            reconnect_delay_sec=reconnect_delay_sec,
                            claim_on_ready=claim_on_ready,
                            stop_on_opponent_timeout=stop_on_opponent_timeout,
                            ignore_timeout_msg_id=ignore_timeout_msg_id,
                        )
                    if stop_on_opponent_timeout:
                        tmo = _extract_opponent_timeout_for_role(
                            probed, canonical_role, ignore_timeout_msg_id
                        )
                        if tmo is not None:
                            raise OpponentTimeoutError(
                                tmo[1], room=probed, timeout_message_id=tmo[0]
                            )
                    probed_seq = int(probed.get("event_seq", 0))
                    if last_seq is None or probed_seq > last_seq:
                        last_seq = probed_seq

                with self.stream_events(
                    room_id=room_id,
                    after_seq=last_seq,
                    read_timeout=eff_read_timeout,
                    deadline=deadline,
                    role=canonical_role,
                    client_kind="cli",
                ) as events:
                    for ev in events:
                        candidate_seq = ev.event_id
                        room = ev.data.get("room")
                        if isinstance(room, dict):
                            last_seen_room = room
                            should_verify_ball = is_room_ready_for_role(room, canonical_role)
                            should_verify_timeout = stop_on_opponent_timeout and (
                                _extract_opponent_timeout_for_role(
                                    room, canonical_role, ignore_timeout_msg_id
                                )
                                is not None
                            )
                            if should_verify_ball or should_verify_timeout:
                                # Do NOT advance last_seq until verify_and_claim_ready_room completes!
                                need_fresh_probe = True
                                ok, verified = self.verify_and_claim_ready_room(
                                    room_id,
                                    canonical_role,
                                    claim_on_ready=claim_on_ready,
                                    deadline=deadline,
                                    last_seen_room=last_seen_room,
                                )
                                need_fresh_probe = False
                                last_seen_room = verified
                                if ok:
                                    return self._await_project_resume_if_linked_room_paused(
                                        verified,
                                        canonical_role,
                                        deadline=deadline,
                                        zero_timeout_probe=False,
                                        read_timeout_sec=read_timeout_sec,
                                        reconnect_delay_sec=reconnect_delay_sec,
                                        claim_on_ready=claim_on_ready,
                                        stop_on_opponent_timeout=stop_on_opponent_timeout,
                                        ignore_timeout_msg_id=ignore_timeout_msg_id,
                                    )
                                if stop_on_opponent_timeout:
                                    tmo = _extract_opponent_timeout_for_role(
                                        verified, canonical_role, ignore_timeout_msg_id
                                    )
                                    if tmo is not None:
                                        raise OpponentTimeoutError(
                                            tmo[1], room=verified, timeout_message_id=tmo[0]
                                        )
                                ver_seq = int(verified.get("event_seq", 0))
                                if candidate_seq is not None and candidate_seq > ver_seq:
                                    ver_seq = candidate_seq
                                if last_seq is None or ver_seq > last_seq:
                                    last_seq = ver_seq
                                break
                        if candidate_seq is not None:
                            last_seq = candidate_seq
            except ListenTimeoutError as exc:
                if exc.room is None and last_seen_room is not None:
                    raise ListenTimeoutError(str(exc), room=last_seen_room) from exc
                raise
            except NetworkTransportError:
                if deadline is not None:
                    remaining = deadline - time.monotonic()
                    if remaining <= 0:
                        raise ListenTimeoutError(
                            f"timed out waiting for ball ({canonical_role})",
                            room=last_seen_room,
                        )
                    time.sleep(min(reconnect_delay_sec, remaining))
                else:
                    time.sleep(reconnect_delay_sec)

    @staticmethod
    def _find_project_room_view(project: dict[str, Any], room_id: str) -> dict[str, Any] | None:
        active = project.get("active_room")
        if isinstance(active, dict) and active.get("room_id") == room_id:
            return active
        latest = project.get("latest_room")
        if isinstance(latest, dict) and latest.get("room_id") == room_id:
            return latest
        for item in project.get("reviews") or []:
            if isinstance(item, dict) and item.get("room_id") == room_id:
                return item
        return None

    @staticmethod
    def _project_event_may_wake(
        project: dict[str, Any],
        canonical_role: str,
        watched_room_id: str | None,
        stop_on_opponent_timeout: bool,
        ignore_timeout_msg_id: int,
    ) -> bool:
        if project.get("status") == "completed":
            return True
        if canonical_role == "reviewer":
            active = project.get("active_room")
            if not isinstance(active, dict):
                return False
            if is_room_ready_for_role(active, "reviewer"):
                return True
            if stop_on_opponent_timeout and (
                _extract_opponent_timeout_for_role(active, "reviewer", ignore_timeout_msg_id)
                is not None
            ):
                return True
            return False

        # Author (`developer`):
        if project.get("operator_paused") and project.get("active_room") is None:
            return False
        if watched_room_id is None:
            active = project.get("active_room")
            if active is None:
                return not is_project_external_wait_holding(project)
            watched_room = active
        else:
            watched_room = ReviewClient._find_project_room_view(project, watched_room_id)
            if watched_room is None:
                return True
        if is_room_ready_for_role(watched_room, "developer"):
            return True
        if stop_on_opponent_timeout and (
            _extract_opponent_timeout_for_role(watched_room, "developer", ignore_timeout_msg_id)
            is not None
        ):
            return True
        return False

    def verify_and_claim_ready_project(
        self,
        project_id: str,
        canonical_role: str,
        watched_room_id: str | None = None,
        claim_on_ready: bool = True,
        deadline: float | None = None,
        last_seen_project: dict[str, Any] | None = None,
        last_seen_room: dict[str, Any] | None = None,
        stop_on_opponent_timeout: bool = True,
        ignore_timeout_msg_id: int = 0,
    ) -> tuple[dict[str, Any] | None, dict[str, Any], str | None]:
        """Authoritatively check role-specific wakeup conditions on `/p/<project_id>` and optionally claim."""
        seen_proj = last_seen_project
        seen_room = last_seen_room
        eff_watched_rid = watched_room_id

        for _ in range(4):
            req_timeout = self._remaining_request_timeout(deadline, last_seen_room=seen_room)
            try:
                fresh_proj = self.get_project(project_id, timeout=req_timeout)
            except NetworkTransportError as exc:
                if deadline is not None and time.monotonic() >= deadline:
                    raise ListenTimeoutError(
                        "listen timeout elapsed", room=seen_room, project=seen_proj
                    ) from exc
                raise
            seen_proj = fresh_proj
            if deadline is not None and time.monotonic() >= deadline:
                raise ListenTimeoutError(
                    "listen timeout elapsed", room=seen_room, project=seen_proj
                )

            if canonical_role == "reviewer":
                active = fresh_proj.get("active_room")
                if isinstance(active, dict):
                    seen_room = active
                if fresh_proj.get("status") == "completed":
                    return (
                        {
                            "event": "project_completed",
                            "project": fresh_proj,
                            "room": fresh_proj.get("latest_room"),
                        },
                        fresh_proj,
                        None,
                    )
                if not isinstance(active, dict):
                    return None, fresh_proj, None
                if is_room_ready_for_role(active, "reviewer"):
                    if (
                        claim_on_ready
                        and active.get("ball") == "reviewer"
                        and active.get("work_state") != "in_progress"
                    ):
                        claim_tmo = self._remaining_request_timeout(deadline, last_seen_room=active)
                        try:
                            claimed = self.update_project_progress(
                                project_id=project_id,
                                actor="reviewer",
                                room_id=str(active["room_id"]),
                                expected_turn_seq=int(active["turn_count"]),
                                claim=True,
                                timeout=claim_tmo,
                            )
                        except NetworkTransportError as exc:
                            if deadline is not None and time.monotonic() >= deadline:
                                raise ListenTimeoutError(
                                    "listen timeout elapsed", room=active, project=fresh_proj
                                ) from exc
                            raise
                        except RemoteAPIError as exc:
                            if exc.status in (401, 403):
                                return (
                                    {"event": "ball_ready", "project": fresh_proj, "room": active},
                                    fresh_proj,
                                    None,
                                )
                            if exc.status == 409:
                                continue
                            raise
                        c_proj = claimed["project"]
                        c_room = claimed["room"]
                        if deadline is not None and time.monotonic() >= deadline:
                            raise ListenTimeoutError(
                                "listen timeout elapsed", room=c_room, project=c_proj
                            )
                        return (
                            {"event": "ball_ready", "project": c_proj, "room": c_room},
                            c_proj,
                            None,
                        )
                    return (
                        {"event": "ball_ready", "project": fresh_proj, "room": active},
                        fresh_proj,
                        None,
                    )
                if stop_on_opponent_timeout:
                    tmo = _extract_opponent_timeout_for_role(
                        active, "reviewer", ignore_timeout_msg_id
                    )
                    if tmo is not None:
                        raise OpponentTimeoutError(
                            tmo[1],
                            room=active,
                            timeout_message_id=tmo[0],
                            timeout_kind=str(active.get("timeout_kind") or "opponent_timeout"),
                            project=fresh_proj,
                        )
                return None, fresh_proj, None

            # Author (`developer`):
            watched: dict[str, Any] | None = None
            if eff_watched_rid is not None:
                watched = self._find_project_room_view(fresh_proj, eff_watched_rid)
                if watched is None:
                    r_timeout = self._remaining_request_timeout(deadline, last_seen_room=seen_room)
                    watched = self.get_room(eff_watched_rid, timeout=r_timeout)
                    if watched.get("project_id") != project_id:
                        raise RemoteAPIError(
                            409,
                            "room_project_mismatch",
                            f"room {eff_watched_rid!r} does not belong to project {project_id!r}",
                        )
                seen_room = watched

            if (
                fresh_proj.get("status") != "completed"
                and fresh_proj.get("operator_paused")
                and fresh_proj.get("active_room") is None
            ):
                return None, fresh_proj, eff_watched_rid

            if eff_watched_rid is None:
                if fresh_proj.get("status") == "completed":
                    return (
                        {
                            "event": "project_completed",
                            "project": fresh_proj,
                            "room": fresh_proj.get("latest_room"),
                        },
                        fresh_proj,
                        None,
                    )
                active = fresh_proj.get("active_room")
                if not isinstance(active, dict):
                    if is_project_external_wait_holding(fresh_proj):
                        return None, fresh_proj, None
                    return (
                        {
                            "event": "ball_ready",
                            "project": fresh_proj,
                            "room": fresh_proj.get("latest_room"),
                        },
                        fresh_proj,
                        None,
                    )
                eff_watched_rid = str(active["room_id"])
                watched = active
                seen_room = watched

            assert watched is not None

            if is_room_ready_for_role(watched, "developer"):
                if (
                    claim_on_ready
                    and watched.get("ball") == "developer"
                    and watched.get("work_state") != "in_progress"
                ):
                    claim_tmo = self._remaining_request_timeout(deadline, last_seen_room=watched)
                    try:
                        claimed = self.update_project_progress(
                            project_id=project_id,
                            actor="developer",
                            room_id=eff_watched_rid,
                            expected_turn_seq=int(watched["turn_count"]),
                            claim=True,
                            timeout=claim_tmo,
                        )
                    except NetworkTransportError as exc:
                        if deadline is not None and time.monotonic() >= deadline:
                            raise ListenTimeoutError(
                                "listen timeout elapsed", room=watched, project=fresh_proj
                            ) from exc
                        raise
                    except RemoteAPIError as exc:
                        if exc.status in (401, 403):
                            return (
                                {"event": "ball_ready", "project": fresh_proj, "room": watched},
                                fresh_proj,
                                eff_watched_rid,
                            )
                        if exc.status == 409:
                            continue
                        raise
                    c_proj = claimed["project"]
                    c_room = claimed["room"]
                    if deadline is not None and time.monotonic() >= deadline:
                        raise ListenTimeoutError(
                            "listen timeout elapsed", room=c_room, project=c_proj
                        )
                    return (
                        {"event": "ball_ready", "project": c_proj, "room": c_room},
                        c_proj,
                        eff_watched_rid,
                    )
                return (
                    {"event": "ball_ready", "project": fresh_proj, "room": watched},
                    fresh_proj,
                    eff_watched_rid,
                )

            if fresh_proj.get("status") == "completed":
                return (
                    {
                        "event": "project_completed",
                        "project": fresh_proj,
                        "room": watched,
                    },
                    fresh_proj,
                    eff_watched_rid,
                )

            if stop_on_opponent_timeout:
                tmo = _extract_opponent_timeout_for_role(
                    watched, "developer", ignore_timeout_msg_id
                )
                if tmo is not None:
                    raise OpponentTimeoutError(
                        tmo[1],
                        room=watched,
                        timeout_message_id=tmo[0],
                        timeout_kind=str(watched.get("timeout_kind") or "opponent_timeout"),
                        project=fresh_proj,
                    )
            return None, fresh_proj, eff_watched_rid

        assert seen_proj is not None
        return None, seen_proj, eff_watched_rid

    @classmethod
    def _pick_project_tracked_room(
        cls,
        project: dict[str, Any],
        watched_room_id: str | None,
    ) -> dict[str, Any] | None:
        if isinstance(project.get("active_room"), dict):
            return project["active_room"]
        if watched_room_id:
            found = cls._find_project_room_view(project, watched_room_id)
            if isinstance(found, dict):
                return found
        if isinstance(project.get("latest_room"), dict):
            return project["latest_room"]
        return None

    def listen_for_project(
        self,
        project_id: str,
        role: str,
        watched_room_id: str | None = None,
        overall_timeout_sec: float | None = None,
        read_timeout_sec: float = 45.0,
        reconnect_delay_sec: float = 1.0,
        claim_on_ready: bool = True,
        after_seq: int | None = None,
        stop_on_opponent_timeout: bool = True,
        ignore_timeout_msg_id: int = 0,
    ) -> dict[str, Any]:
        """Listen on `/api/projects/<id>/events` with role-specific wakeup predicates across reviews."""
        canonical_role = normalize_role(role, "role")
        last_seq: int | None = after_seq
        last_seen_proj: dict[str, Any] | None = None
        last_seen_room: dict[str, Any] | None = None
        bound_watched_rid: str | None = watched_room_id
        need_fresh_probe = True

        if overall_timeout_sec is not None and overall_timeout_sec <= 0:
            outcome, snap_proj, _ = self.verify_and_claim_ready_project(
                project_id,
                canonical_role,
                watched_room_id=bound_watched_rid,
                claim_on_ready=claim_on_ready,
                deadline=None,
                stop_on_opponent_timeout=stop_on_opponent_timeout,
                ignore_timeout_msg_id=ignore_timeout_msg_id,
            )
            if outcome is not None:
                return outcome
            raise ListenTimeoutError(
                f"project {project_id!r} phase={snap_proj.get('phase')!r} is not actionable for {canonical_role}",
                room=self._pick_project_tracked_room(snap_proj, bound_watched_rid),
                project=snap_proj,
            )

        deadline = (
            (time.monotonic() + overall_timeout_sec)
            if overall_timeout_sec is not None
            else None
        )

        while True:
            eff_read_timeout = read_timeout_sec
            if deadline is not None:
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    raise ListenTimeoutError(
                        f"timed out waiting on project ({canonical_role})",
                        room=last_seen_room,
                        project=last_seen_proj,
                    )
                eff_read_timeout = min(read_timeout_sec, max(0.01, remaining))

            try:
                if need_fresh_probe:
                    outcome, probed_proj, bound_watched_rid = self.verify_and_claim_ready_project(
                        project_id,
                        canonical_role,
                        watched_room_id=bound_watched_rid,
                        claim_on_ready=claim_on_ready,
                        deadline=deadline,
                        last_seen_project=last_seen_proj,
                        last_seen_room=last_seen_room,
                        stop_on_opponent_timeout=stop_on_opponent_timeout,
                        ignore_timeout_msg_id=ignore_timeout_msg_id,
                    )
                    last_seen_proj = probed_proj
                    tracked_probed = self._pick_project_tracked_room(probed_proj, bound_watched_rid)
                    if tracked_probed is not None:
                        last_seen_room = tracked_probed
                    need_fresh_probe = False
                    if outcome is not None:
                        return outcome
                    probed_seq = int(probed_proj.get("event_seq", 0))
                    if last_seq is None or probed_seq > last_seq:
                        last_seq = probed_seq

                with self.stream_events(
                    project_id=project_id,
                    after_seq=last_seq,
                    read_timeout=eff_read_timeout,
                    deadline=deadline,
                    role=canonical_role,
                    client_kind="cli",
                ) as events:
                    for ev in events:
                        candidate_seq = ev.event_id
                        proj = ev.data.get("project")
                        if isinstance(proj, dict):
                            last_seen_proj = proj
                            if (
                                canonical_role == "developer"
                                and bound_watched_rid is None
                                and isinstance(proj.get("active_room"), dict)
                            ):
                                bound_watched_rid = str(proj["active_room"]["room_id"])
                            tracked_ev = self._pick_project_tracked_room(proj, bound_watched_rid)
                            if tracked_ev is not None:
                                last_seen_room = tracked_ev

                            if self._project_event_may_wake(
                                proj,
                                canonical_role,
                                bound_watched_rid,
                                stop_on_opponent_timeout,
                                ignore_timeout_msg_id,
                            ):
                                need_fresh_probe = True
                                outcome, ver_proj, bound_watched_rid = self.verify_and_claim_ready_project(
                                    project_id,
                                    canonical_role,
                                    watched_room_id=bound_watched_rid,
                                    claim_on_ready=claim_on_ready,
                                    deadline=deadline,
                                    last_seen_project=last_seen_proj,
                                    last_seen_room=last_seen_room,
                                    stop_on_opponent_timeout=stop_on_opponent_timeout,
                                    ignore_timeout_msg_id=ignore_timeout_msg_id,
                                )
                                need_fresh_probe = False
                                last_seen_proj = ver_proj
                                tracked_ver = self._pick_project_tracked_room(ver_proj, bound_watched_rid)
                                if tracked_ver is not None:
                                    last_seen_room = tracked_ver
                                if outcome is not None:
                                    return outcome
                                ver_seq = int(ver_proj.get("event_seq", 0))
                                if candidate_seq is not None and candidate_seq > ver_seq:
                                    ver_seq = candidate_seq
                                if last_seq is None or ver_seq > last_seq:
                                    last_seq = ver_seq
                                break
                        if candidate_seq is not None:
                            last_seq = candidate_seq
            except ListenTimeoutError as exc:
                if (exc.room is None and last_seen_room is not None) or (
                    exc.project is None and last_seen_proj is not None
                ):
                    raise ListenTimeoutError(
                        str(exc),
                        room=exc.room or last_seen_room,
                        project=exc.project or last_seen_proj,
                    ) from exc
                raise
            except NetworkTransportError:
                need_fresh_probe = True
                if deadline is not None:
                    remaining = deadline - time.monotonic()
                    if remaining <= 0:
                        raise ListenTimeoutError(
                            f"timed out waiting on project ({canonical_role})",
                            room=last_seen_room,
                            project=last_seen_proj,
                        )
                    time.sleep(min(reconnect_delay_sec, remaining))
                else:
                    time.sleep(reconnect_delay_sec)
