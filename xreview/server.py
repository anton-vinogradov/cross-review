"""HTTP routing and local 127.0.0.1 server for the cross-review service."""

from __future__ import annotations

import argparse
from dataclasses import dataclass
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
import logging
import os
from pathlib import Path
import re
from typing import Any, Mapping
from urllib.parse import parse_qs, urlparse

from .store import AuthError, ConflictError, NotFoundError, ReviewStore
from .ui import DASHBOARD_HTML
from .validation import ProtocolValidationError

LOGGER = logging.getLogger("xreview.server")

SESSION_ROUTE_RE = re.compile(r"^/api/sessions/([A-Za-z0-9._:-]+)(?:/([a-z-]+))?$")
MAX_BODY_BYTES = 1_048_576


@dataclass(frozen=True)
class HttpResponse:
    status: int
    headers: dict[str, str]
    body: bytes


def _json_response(status: int, payload: dict[str, Any]) -> HttpResponse:
    body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
    return HttpResponse(
        status=status,
        headers={
            "Content-Type": "application/json; charset=utf-8",
            "Cache-Control": "no-store",
            "X-Content-Type-Options": "nosniff",
        },
        body=body,
    )


def _extract_bearer_token(headers: Mapping[str, str]) -> str | None:
    for key, value in headers.items():
        if key.lower() == "authorization":
            parts = value.strip().split(" ", 1)
            if len(parts) == 2 and parts[0].lower() == "bearer":
                return parts[1].strip()
    return None


def _get_header(headers: Mapping[str, str], target: str) -> str | None:
    target_low = target.lower()
    for key, value in headers.items():
        if key.lower() == target_low:
            return value
    return None


def _is_loopback_host(host_value: str) -> bool:
    parsed = urlparse(f"http://{host_value}")
    return parsed.hostname in ("127.0.0.1", "localhost", "::1")


def _is_loopback_origin(origin: str) -> bool:
    parsed = urlparse(origin)
    return parsed.scheme in ("http", "https") and parsed.hostname in (
        "127.0.0.1",
        "localhost",
        "::1",
    )


def resolve_app_version() -> str:
    env_ver = os.environ.get("XREVIEW_VERSION", "").strip()
    if env_ver:
        return env_ver
    commit_file = Path(__file__).resolve().parent.parent / "BUILD_COMMIT"
    if commit_file.exists():
        text = commit_file.read_text(encoding="utf-8").strip()
        if text:
            return text
    return "dev"


class ReviewHTTPApp:
    """Transport-independent HTTP application wrapping ReviewStore."""

    def __init__(
        self,
        store: ReviewStore,
        require_read_auth: bool = False,
        allowed_origins: set[str] | None = None,
        version: str | None = None,
    ) -> None:
        self.store = store
        self.require_read_auth = require_read_auth
        self.allowed_origins = allowed_origins
        self.version = version or resolve_app_version()

    def dispatch(
        self,
        method: str,
        raw_path: str,
        headers: Mapping[str, str],
        body: bytes = b"",
    ) -> HttpResponse:
        parsed = urlparse(raw_path)
        path = parsed.path
        query = parse_qs(parsed.query)
        token = _extract_bearer_token(headers)

        try:
            if method == "GET" and path == "/api/health":
                return _json_response(
                    200,
                    {"status": "ok", "version": self.version},
                )

            if method == "GET" and path in ("/", "/index.html"):
                return HttpResponse(
                    status=200,
                    headers={
                        "Content-Type": "text/html; charset=utf-8",
                        "Cache-Control": "no-store",
                        "X-Content-Type-Options": "nosniff",
                        "Content-Security-Policy": (
                            "default-src 'self'; script-src 'unsafe-inline'; "
                            "style-src 'unsafe-inline'; connect-src 'self'"
                        ),
                    },
                    body=DASHBOARD_HTML.encode("utf-8"),
                )

            if path == "/api/sessions":
                if method == "GET":
                    sessions = self.store.list_sessions(
                        token=token,
                        require_auth=self.require_read_auth,
                    )
                    return _json_response(200, {"sessions": sessions})
                if method == "POST":
                    payload = self._parse_json_body(headers, body)
                    created = self.store.create_session(payload, admin_token=token)
                    return _json_response(201, created)
                return _json_response(405, {"code": "method_not_allowed", "error": "Method not allowed"})

            match = SESSION_ROUTE_RE.match(path)
            if not match:
                return _json_response(404, {"code": "not_found", "error": "Route not found"})

            session_id, action = match.group(1), match.group(2)

            if action is None:
                if method != "GET":
                    return _json_response(405, {"code": "method_not_allowed", "error": "Method not allowed"})
                if self.require_read_auth and token is None:
                    raise AuthError("authorization token required")
                auth_token = token if (self.require_read_auth or token is not None) else None
                view = self.store.get_session(session_id, token=auth_token)
                return _json_response(200, {"session": view})

            if action == "wait":
                if method != "GET":
                    return _json_response(405, {"code": "method_not_allowed", "error": "Method not allowed"})
                after_version = int(query.get("after_version", ["0"])[0])
                timeout_sec = float(query.get("timeout", ["25"])[0])
                view = self.store.wait_for_change(
                    session_id,
                    token=token,
                    after_version=after_version,
                    timeout_sec=timeout_sec,
                )
                return _json_response(200, {"session": view})

            if method != "POST":
                return _json_response(405, {"code": "method_not_allowed", "error": "Method not allowed"})

            payload = self._parse_json_body(headers, body)

            if action == "claim":
                return _json_response(200, self.store.claim_turn(session_id, token, payload))
            if action == "heartbeat":
                return _json_response(200, self.store.heartbeat(session_id, token, payload))
            if action == "submit":
                return _json_response(200, self.store.submit_turn(session_id, token, payload))
            if action == "ack-stop":
                return _json_response(200, self.store.ack_stop(session_id, token, payload))
            if action == "control":
                self._verify_browser_origin(headers)
                return _json_response(200, self.store.control_session(session_id, token, payload))

            return _json_response(404, {"code": "not_found", "error": "Unknown session action"})

        except ProtocolValidationError as exc:
            return _json_response(400, {"code": "bad_request", "error": str(exc)})
        except ValueError as exc:
            return _json_response(400, {"code": "bad_request", "error": str(exc)})
        except AuthError as exc:
            return _json_response(401, {"code": "unauthorized", "error": str(exc)})
        except NotFoundError as exc:
            return _json_response(404, {"code": "not_found", "error": str(exc)})
        except ConflictError as exc:
            return _json_response(409, {"code": exc.code, "error": exc.message})
        except Exception as exc:
            LOGGER.exception("unhandled_server_error method=%s path=%s", method, path)
            return _json_response(500, {"code": "internal_error", "error": str(exc)})

    def _parse_json_body(self, headers: Mapping[str, str], body: bytes) -> dict[str, Any]:
        if len(body) > MAX_BODY_BYTES:
            raise ProtocolValidationError("request body exceeds 1 MiB limit")
        ctype = _get_header(headers, "Content-Type") or ""
        if not ctype.lower().startswith("application/json"):
            raise ProtocolValidationError("Content-Type must be application/json")
        if not body:
            raise ProtocolValidationError("empty JSON body")
        try:
            parsed = json.loads(body.decode("utf-8"))
        except (UnicodeDecodeError, json.JSONDecodeError) as exc:
            raise ProtocolValidationError(f"invalid JSON: {exc}") from exc
        if not isinstance(parsed, dict):
            raise ProtocolValidationError("JSON body must be an object")
        return parsed

    def _verify_browser_origin(self, headers: Mapping[str, str]) -> None:
        origin = _get_header(headers, "Origin")
        if origin is None:
            return
        if self.allowed_origins is not None:
            if origin not in self.allowed_origins:
                raise AuthError(f"disallowed Origin: {origin}")
            return
        parsed = urlparse(origin)
        if parsed.scheme not in ("http", "https") or not parsed.netloc:
            raise AuthError(f"invalid Origin: {origin}")
        host_header = (_get_header(headers, "Host") or "").strip()
        if host_header and parsed.netloc.lower() == host_header.lower():
            return
        if _is_loopback_origin(origin) and (not host_header or _is_loopback_host(host_header)):
            return
        raise AuthError(f"Origin {origin} does not match Host {host_header!r}")


def make_handler_class(app: ReviewHTTPApp) -> type[BaseHTTPRequestHandler]:
    class _ReviewRequestHandler(BaseHTTPRequestHandler):
        protocol_version = "HTTP/1.1"

        def do_GET(self) -> None:
            self._handle("GET")

        def do_POST(self) -> None:
            self._handle("POST")

        def _handle(self, method: str) -> None:
            length_str = self.headers.get("Content-Length", "0")
            try:
                length = int(length_str)
            except ValueError:
                length = -1
            if length < 0 or length > MAX_BODY_BYTES:
                resp = _json_response(
                    413 if length > MAX_BODY_BYTES else 400,
                    {
                        "code": "payload_too_large" if length > MAX_BODY_BYTES else "bad_request",
                        "error": "invalid or oversized Content-Length",
                    },
                )
            else:
                body = self.rfile.read(length) if length > 0 else b""
                resp = app.dispatch(method, self.path, dict(self.headers.items()), body)
            self.send_response(resp.status)
            self.send_header("Content-Length", str(len(resp.body)))
            self.send_header("Connection", "close")
            for key, value in resp.headers.items():
                self.send_header(key, value)
            self.end_headers()
            self.wfile.write(resp.body)

        def log_message(self, fmt: str, *args: Any) -> None:
            LOGGER.debug("http " + fmt, *args)

    return _ReviewRequestHandler


def create_http_server(
    store: ReviewStore,
    host: str = "127.0.0.1",
    port: int = 8765,
    require_read_auth: bool = False,
    allowed_origins: set[str] | None = None,
    version: str | None = None,
) -> ThreadingHTTPServer:
    app = ReviewHTTPApp(
        store,
        require_read_auth=require_read_auth,
        allowed_origins=allowed_origins,
        version=version,
    )
    handler_cls = make_handler_class(app)
    return ThreadingHTTPServer((host, port), handler_cls)


def _env_bool(name: str, default: bool = False) -> bool:
    raw = os.environ.get(name)
    if raw is None:
        return default
    return raw.strip().lower() in ("1", "true", "yes", "on")


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Start cross-review HTTP server")
    parser.add_argument(
        "--db",
        default=os.environ.get("XREVIEW_DB"),
        help="Path to SQLite database file (or XREVIEW_DB)",
    )
    parser.add_argument(
        "--host",
        default=os.environ.get("XREVIEW_HOST", "127.0.0.1"),
        help="Bind address (default 127.0.0.1 or XREVIEW_HOST)",
    )
    parser.add_argument(
        "--port",
        type=int,
        default=int(os.environ.get("XREVIEW_PORT", "8765")),
        help="Bind port (default 8765 or XREVIEW_PORT)",
    )
    parser.add_argument(
        "--admin-token-file",
        default=os.environ.get("XREVIEW_ADMIN_TOKEN_FILE"),
        help="File where admin token is read from or written to (0600)",
    )
    parser.add_argument(
        "--require-read-auth",
        action="store_true",
        default=_env_bool("XREVIEW_REQUIRE_READ_AUTH", False),
        help="Require valid token to list or view sessions",
    )
    parser.add_argument(
        "--allowed-origin",
        action="append",
        default=None,
        help="Explicitly allowed browser Origin (repeatable)",
    )
    args = parser.parse_args(argv)
    if not args.db:
        parser.error("--db (or XREVIEW_DB) is required")
    if not args.admin_token_file:
        parser.error("--admin-token-file (or XREVIEW_ADMIN_TOKEN_FILE) is required")

    logging.basicConfig(
        level=logging.INFO,
        format="%(asctime)s %(levelname)s %(name)s %(message)s",
    )
    token_path = Path(args.admin_token_file)
    if token_path.exists():
        admin_token = token_path.read_text(encoding="utf-8").strip()
    else:
        token_path.parent.mkdir(parents=True, exist_ok=True)
        admin_token = None

    store = ReviewStore(args.db, admin_token=admin_token)
    if not token_path.exists():
        token_path.write_text(store.admin_token + "\n", encoding="utf-8")
        token_path.chmod(0o600)

    origins: set[str] | None = set(args.allowed_origin) if args.allowed_origin else None
    env_origins = os.environ.get("XREVIEW_ALLOWED_ORIGINS", "").strip()
    if env_origins:
        origins = (origins or set()) | {
            item.strip() for item in env_origins.split(",") if item.strip()
        }

    httpd = create_http_server(
        store,
        host=args.host,
        port=args.port,
        require_read_auth=args.require_read_auth,
        allowed_origins=origins,
    )
    actual_host, actual_port = httpd.server_address[:2]
    LOGGER.info(
        "server_started url=http://%s:%s db=%s require_read_auth=%s version=%s",
        actual_host,
        actual_port,
        args.db,
        args.require_read_auth,
        resolve_app_version(),
    )
    try:
        httpd.serve_forever()
    except KeyboardInterrupt:
        LOGGER.info("server_stopping reason=keyboard_interrupt")
    finally:
        httpd.server_close()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
