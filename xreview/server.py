"""HTTP server, REST endpoints, and Server-Sent Events (SSE) push stream for Cross-Review."""

from __future__ import annotations

import argparse
from dataclasses import dataclass
import hashlib
from http.cookies import SimpleCookie
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
import logging
import os
from pathlib import Path
import re
import select
import signal
import socket
import threading
from typing import Any, Callable, Iterator, Mapping
from urllib.parse import parse_qs, urlparse

from .store import AuthError, ConflictError, NotFoundError, ReviewStore, ValidationError
from .ui import DASHBOARD_HTML, FAVICON_ICO_BYTES, FAVICON_SVG

try:
    from . import telegram_notify as _telegram_notify
except ImportError:  # pragma: no cover - standalone client skill bundle omits server-only notifier
    _telegram_notify = None  # type: ignore[assignment]

LOGGER = logging.getLogger("xreview.server")

ROOM_API_RE = re.compile(r"^/api/rooms/([A-Za-z0-9._-]{2,64})(?:/([a-z-]+))?$")
ROOM_PAGE_RE = re.compile(r"^/r/([A-Za-z0-9._-]{2,64})/?$")
PROJECT_API_RE = re.compile(r"^/api/projects/([A-Za-z0-9._-]{2,64})(?:/([a-z-]+))?$")
PROJECT_PAGE_RE = re.compile(r"^/p/([A-Za-z0-9._-]{2,64})/?$")
MAX_BODY_BYTES = 2 * 1024 * 1024
AUTH_COOKIE_NAME = "xreview_auth"
SERVER_CAPABILITIES = (
    "goal_spec,artifacts,project_pause,site_skill,room_findings,version_binding,"
    "operator_webhooks,project_roadmap,telegram_live_status"
)
SKILL_BUNDLE_REL_PATHS = (
    "SKILL.md",
    "SKILL.ru.md",
    "README.md",
    "README.ru.md",
    "agents/openai.yaml",
    "bin/xreview",
    "scripts/update.py",
    "xreview/__init__.py",
    "xreview/cli.py",
    "xreview/client.py",
    "xreview/store.py",
    "xreview/server.py",
    "xreview/ui.py",
)
REQUIRED_SKILL_BUNDLE_REL_PATHS = (
    "SKILL.md",
    "SKILL.ru.md",
    "bin/xreview",
    "scripts/update.py",
    "xreview/__init__.py",
    "xreview/cli.py",
    "xreview/client.py",
    "xreview/store.py",
    "xreview/server.py",
    "xreview/ui.py",
)
SKILL_EXECUTABLE_REL_PATHS = ("bin/xreview", "scripts/update.py")


def build_skill_bundle(skill_root: Path) -> dict[str, Any]:
    files_meta: dict[str, dict[str, Any]] = {}
    contents: dict[str, str] = {}
    overall = hashlib.sha256()
    for rel_path in SKILL_BUNDLE_REL_PATHS:
        full_path = skill_root / rel_path
        if not full_path.is_file():
            continue
        raw = full_path.read_bytes()
        f_hash = hashlib.sha256(raw).hexdigest()
        overall.update(f"{rel_path}:{f_hash}\n".encode("utf-8"))
        files_meta[rel_path] = {"sha256": f_hash, "size": len(raw)}
        contents[rel_path] = raw.decode("utf-8")
    missing_required = [p for p in REQUIRED_SKILL_BUNDLE_REL_PATHS if p not in files_meta]
    return {
        "skill_hash": overall.hexdigest(),
        "files": files_meta,
        "contents": contents,
        "executable": [p for p in SKILL_EXECUTABLE_REL_PATHS if p in files_meta],
        "missing_required": missing_required,
    }


@dataclass(frozen=True)
class HttpResponse:
    status: int
    headers: dict[str, str]
    body: bytes


@dataclass(frozen=True)
class SseStreamResponse:
    headers: dict[str, str]
    chunks: Iterator[bytes]
    close: Callable[[], None] = lambda: None


def _json_response(
    status: int,
    payload: dict[str, Any],
    extra_headers: Mapping[str, str] | None = None,
) -> HttpResponse:
    body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
    headers = {
        "Content-Type": "application/json; charset=utf-8",
        "Cache-Control": "no-store",
        "X-Content-Type-Options": "nosniff",
    }
    if extra_headers:
        headers.update(extra_headers)
    return HttpResponse(status=status, headers=headers, body=body)


def _get_header(headers: Mapping[str, str], target: str) -> str | None:
    target_low = target.lower()
    for key, value in headers.items():
        if key.lower() == target_low:
            return value
    return None


def _extract_bearer_token(headers: Mapping[str, str]) -> str | None:
    auth_val = _get_header(headers, "Authorization")
    if auth_val:
        parts = auth_val.strip().split(" ", 1)
        if len(parts) == 2 and parts[0].lower() == "bearer" and parts[1].strip():
            return parts[1].strip()
    return None


def _extract_read_token(headers: Mapping[str, str]) -> str | None:
    bearer = _extract_bearer_token(headers)
    if bearer is not None:
        return bearer
    cookie_raw = _get_header(headers, "Cookie")
    if cookie_raw:
        jar = SimpleCookie()
        try:
            jar.load(cookie_raw)
        except Exception:
            return None
        morsel = jar.get(AUTH_COOKIE_NAME)
        if morsel is not None and morsel.value.strip():
            return morsel.value.strip()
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


def _format_sse_frame(event: str, data: dict[str, Any], event_id: int | None = None) -> bytes:
    lines: list[str] = [f"event: {event}"]
    if event_id is not None:
        lines.append(f"id: {event_id}")
    encoded = json.dumps(data, ensure_ascii=False, separators=(",", ":"))
    lines.append(f"data: {encoded}")
    return ("\n".join(lines) + "\n\n").encode("utf-8")


def _is_peer_disconnected(sock: Any) -> bool:
    if sock is None:
        return False
    try:
        readable, _, _ = select.select([sock], [], [], 0.0)
        if not readable:
            return False
        peeked = sock.recv(1, socket.MSG_PEEK)
        return len(peeked) == 0
    except BlockingIOError:
        return False
    except OSError:
        return True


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
    """Transport-independent HTTP and SSE application wrapping ReviewStore."""

    def __init__(
        self,
        store: ReviewStore,
        require_write_auth: bool = False,
        require_read_auth: bool = False,
        allowed_origins: set[str] | None = None,
        version: str | None = None,
        sse_keepalive_sec: float = 15.0,
        stop_event: threading.Event | None = None,
        skill_root: Path | None = None,
    ) -> None:
        self.store = store
        self.require_write_auth = require_write_auth
        self.require_read_auth = require_read_auth
        self.allowed_origins = allowed_origins
        self.version = version or resolve_app_version()
        self.sse_keepalive_sec = sse_keepalive_sec
        self.stop_event = stop_event or threading.Event()
        self.skill_root = skill_root or Path(__file__).resolve().parent.parent
        self._skill_bundle = build_skill_bundle(self.skill_root)
        self.skill_hash: str = str(self._skill_bundle["skill_hash"])
        self.telegram_config_path: Path | None = None
        self.on_telegram_bound: Callable[[], None] | None = None

    def _read_telegram_admin_view(self) -> dict[str, Any]:
        if _telegram_notify is None or self.telegram_config_path is None or not self.telegram_config_path.is_file():
            return {"enabled": False}
        try:
            meta = _telegram_notify.parse_telegram_config_file(self.telegram_config_path)
        except ValueError as exc:
            return {"enabled": True, "configured": False, "error": str(exc)}
        st = self.store.get_or_init_telegram_bot_state(
            meta.bot_id,
            configured_chat_id=meta.configured_chat_id,
            configured_owner_user_id=meta.configured_owner_user_id,
        )
        candidates = (
            []
            if (st["chat_locked"] and st["owner_user_id"])
            else self.store.list_telegram_pending_candidates(meta.bot_id)
        )
        return {
            "enabled": True,
            "configured": True,
            "bot_id": meta.bot_id,
            "chat_id": st["chat_id"],
            "chat_locked": bool(st["chat_locked"]),
            "owner_user_id": st["owner_user_id"],
            "has_config_chat": bool(meta.configured_chat_id),
            "has_config_owner": bool(meta.configured_owner_user_id),
            "pair_code": st["pair_code"],
            "pending_candidates": candidates,
        }

    def dispatch(
        self,
        method: str,
        raw_path: str,
        headers: Mapping[str, str],
        body: bytes = b"",
        abort_check: Callable[[], bool] | None = None,
    ) -> HttpResponse | SseStreamResponse:
        res = self._dispatch_inner(method, raw_path, headers, body, abort_check=abort_check)
        res.headers["X-XReview-Version"] = self.version
        res.headers["X-XReview-Skill-Hash"] = self.skill_hash
        res.headers["X-XReview-Capabilities"] = SERVER_CAPABILITIES
        return res

    def _dispatch_inner(
        self,
        method: str,
        raw_path: str,
        headers: Mapping[str, str],
        body: bytes = b"",
        abort_check: Callable[[], bool] | None = None,
    ) -> HttpResponse | SseStreamResponse:
        parsed = urlparse(raw_path)
        path = parsed.path
        query = parse_qs(parsed.query)
        write_token = _extract_bearer_token(headers)
        read_token = _extract_read_token(headers)

        try:
            if method == "GET" and path == "/api/health":
                return _json_response(200, {"status": "ok", "version": self.version})

            if method == "GET" and path in ("/SKILL.md", "/SKILL.ru.md"):
                rel_doc = path.lstrip("/")
                doc_text = self._skill_bundle["contents"].get(rel_doc)
                if doc_text is None:
                    return _json_response(404, {"code": "not_found", "error": f"{rel_doc} not found"})
                return HttpResponse(
                    status=200,
                    headers={
                        "Content-Type": "text/markdown; charset=utf-8",
                        "Cache-Control": "no-store",
                        "X-Content-Type-Options": "nosniff",
                    },
                    body=doc_text.encode("utf-8"),
                )

            if path == "/api/skill":
                if method != "GET":
                    return _json_response(405, {"code": "method_not_allowed", "error": "Method not allowed"})
                missing_req = self._skill_bundle.get("missing_required") or []
                if missing_req:
                    return _json_response(
                        503,
                        {
                            "code": "incomplete_skill_bundle",
                            "error": f"server skill bundle is missing required files: {', '.join(missing_req)}",
                        },
                    )
                inc_raw = (query.get("include_files") or ["0"])[0].strip().lower()
                include_files = inc_raw in ("1", "true", "yes")
                skill_payload: dict[str, Any] = {
                    "version": self.version,
                    "skill_hash": self.skill_hash,
                    "files": self._skill_bundle["files"],
                    "executable": self._skill_bundle["executable"],
                }
                if include_files:
                    skill_payload["contents"] = self._skill_bundle["contents"]
                return _json_response(200, skill_payload)

            if method == "GET" and path == "/favicon.svg":
                return HttpResponse(
                    status=200,
                    headers={
                        "Content-Type": "image/svg+xml; charset=utf-8",
                        "Cache-Control": "public, max-age=86400",
                        "X-Content-Type-Options": "nosniff",
                    },
                    body=FAVICON_SVG.encode("utf-8"),
                )

            if method == "GET" and path == "/favicon.ico":
                return HttpResponse(
                    status=200,
                    headers={
                        "Content-Type": "image/x-icon",
                        "Cache-Control": "public, max-age=86400",
                        "X-Content-Type-Options": "nosniff",
                    },
                    body=FAVICON_ICO_BYTES,
                )

            if method == "GET" and path in (
                "/",
                "/index.html",
                "/projects",
                "/projects/",
                "/sessions",
                "/sessions/",
            ):
                return self._html_shell_response()

            page_match = ROOM_PAGE_RE.match(path)
            if page_match and method == "GET":
                room_id = page_match.group(1)
                accept = (_get_header(headers, "Accept") or "").lower()
                if "application/json" in accept and "text/html" not in accept:
                    room = self.store.get_room(
                        room_id, token=read_token, require_auth=self.require_read_auth
                    )
                    return _json_response(200, {"room": room})
                return self._html_shell_response()

            proj_page_match = PROJECT_PAGE_RE.match(path)
            if proj_page_match and method == "GET":
                project_id = proj_page_match.group(1)
                accept = (_get_header(headers, "Accept") or "").lower()
                if "application/json" in accept and "text/html" not in accept:
                    project = self.store.get_project(
                        project_id, token=read_token, require_auth=self.require_read_auth
                    )
                    return _json_response(200, {"project": project})
                return self._html_shell_response()

            if path == "/api/auth":
                if method == "GET":
                    authed = True
                    if self.require_read_auth:
                        try:
                            self.store.verify_read_token(read_token)
                        except AuthError:
                            authed = False
                    can_post_messages = True
                    if self.require_write_auth or self.require_read_auth:
                        try:
                            self.store.verify_read_token(read_token)
                        except AuthError:
                            can_post_messages = False
                    return _json_response(
                        200,
                        {
                            "require_read_auth": self.require_read_auth,
                            "require_write_auth": self.require_write_auth,
                            "authenticated": authed,
                            "can_post_messages": can_post_messages,
                        },
                    )
                if method == "POST":
                    self._verify_browser_origin(headers)
                    payload = self._parse_json_body(headers, body)
                    submitted_tok = str(payload.get("token") or "").strip()
                    self.store.verify_token(submitted_tok)
                    cookie = (
                        f"{AUTH_COOKIE_NAME}={self.store.browser_read_token}; "
                        "HttpOnly; SameSite=Strict; Path=/; Max-Age=31536000"
                    )
                    return _json_response(
                        200,
                        {"authenticated": True},
                        extra_headers={"Set-Cookie": cookie},
                    )
                return _json_response(405, {"code": "method_not_allowed", "error": "Method not allowed"})

            if path in ("/api/telegram", "/api/telegram/bind"):
                if self.require_write_auth or self.require_read_auth:
                    self.store.verify_read_token(read_token)
                if path == "/api/telegram":
                    if method != "GET":
                        return _json_response(405, {"code": "method_not_allowed", "error": "Method not allowed"})
                    return _json_response(200, {"telegram": self._read_telegram_admin_view()})
                if method != "POST":
                    return _json_response(405, {"code": "method_not_allowed", "error": "Method not allowed"})
                self._verify_browser_origin(headers)
                if _telegram_notify is None or self.telegram_config_path is None or not self.telegram_config_path.is_file():
                    raise ValidationError("Telegram bot config is not active on this server")
                meta_b = _telegram_notify.parse_telegram_config_file(self.telegram_config_path)
                payload_b = self._parse_json_body(headers, body)
                self.store.bind_telegram_owner_and_chat(
                    meta_b.bot_id,
                    chat_id=str(payload_b.get("chat_id") or ""),
                    owner_user_id=str(payload_b.get("owner_user_id") or ""),
                    configured_chat_id=meta_b.configured_chat_id,
                    configured_owner_user_id=meta_b.configured_owner_user_id,
                )
                if self.on_telegram_bound is not None:
                    self.on_telegram_bound()
                return _json_response(200, {"telegram": self._read_telegram_admin_view()})

            if path == "/api/events":
                if method != "GET":
                    return _json_response(405, {"code": "method_not_allowed", "error": "Method not allowed"})
                return self._open_sse_stream(
                    headers=headers,
                    query=query,
                    token=read_token,
                    room_id=None,
                    abort_check=abort_check,
                )

            if path == "/api/projects":
                if method == "GET":
                    projects = self.store.list_projects(
                        token=read_token, require_auth=self.require_read_auth
                    )
                    return _json_response(200, {"projects": projects})
                if method == "POST":
                    self._verify_browser_origin(headers)
                    payload = self._parse_json_body(headers, body)
                    is_op_shell = (
                        payload.get("created_by") == "operator"
                        and payload.get("initial_turn") is None
                    )
                    if is_op_shell and (self.require_write_auth or self.require_read_auth):
                        self.store.verify_read_token(read_token)
                    project = self.store.create_project(
                        payload,
                        token=write_token,
                        require_auth=(self.require_write_auth and not is_op_shell),
                    )
                    return _json_response(201, {"project": project})
                return _json_response(405, {"code": "method_not_allowed", "error": "Method not allowed"})

            proj_api_match = PROJECT_API_RE.match(path)
            if proj_api_match:
                project_id, proj_action = proj_api_match.group(1), proj_api_match.group(2)
                if proj_action is None:
                    if method != "GET":
                        return _json_response(405, {"code": "method_not_allowed", "error": "Method not allowed"})
                    project = self.store.get_project(
                        project_id, token=read_token, require_auth=self.require_read_auth
                    )
                    return _json_response(200, {"project": project})

                if proj_action == "events":
                    if method != "GET":
                        return _json_response(405, {"code": "method_not_allowed", "error": "Method not allowed"})
                    return self._open_sse_stream(
                        headers=headers,
                        query=query,
                        token=read_token,
                        room_id=None,
                        project_id=project_id,
                        abort_check=abort_check,
                    )

                if method != "POST":
                    return _json_response(405, {"code": "method_not_allowed", "error": "Method not allowed"})

                if proj_action in ("pause", "resume"):
                    self._verify_browser_origin(headers)
                    pause_payload = (
                        self._parse_json_body(headers, body)
                        if body.strip()
                        else {}
                    )
                    patched_pause = dict(pause_payload)
                    if proj_action == "resume":
                        patched_pause["paused"] = False
                    elif "paused" not in patched_pause:
                        patched_pause["paused"] = True
                    return _json_response(
                        200,
                        self.store.set_project_paused(
                            project_id,
                            patched_pause,
                            token=read_token,
                            require_auth=(self.require_write_auth or self.require_read_auth),
                        ),
                    )

                payload = self._parse_json_body(headers, body)
                if proj_action == "join":
                    return _json_response(
                        200,
                        self.store.join_project(
                            project_id,
                            payload,
                            token=write_token,
                            require_auth=self.require_write_auth,
                        ),
                    )
                if proj_action == "reviews":
                    rev_res = self.store.start_project_review(
                        project_id,
                        payload,
                        token=write_token,
                        require_auth=self.require_write_auth,
                    )
                    return _json_response(200 if rev_res.get("replayed") else 201, rev_res)
                if proj_action == "turns":
                    raw_rid = payload.get("room_id")
                    if not isinstance(raw_rid, str) or not raw_rid.strip():
                        raise ValidationError("room_id is required when sending a turn on a project")
                    patched_turn = dict(payload)
                    patched_turn["project_id"] = project_id
                    return _json_response(
                        200,
                        self.store.add_turn(
                            raw_rid.strip(),
                            patched_turn,
                            token=write_token,
                            require_auth=self.require_write_auth,
                        ),
                    )
                if proj_action in ("progress", "claim"):
                    return _json_response(
                        200,
                        self.store.update_project_progress(
                            project_id,
                            payload,
                            token=write_token,
                            require_auth=self.require_write_auth,
                        ),
                    )
                if proj_action == "complete":
                    return _json_response(
                        200,
                        self.store.complete_project(
                            project_id,
                            payload,
                            token=write_token,
                            require_auth=self.require_write_auth,
                        ),
                    )
                if proj_action == "messages":
                    self._verify_browser_origin(headers)
                    return _json_response(
                        200,
                        self.store.add_project_operator_message(
                            project_id,
                            payload,
                            token=read_token,
                            require_auth=(self.require_write_auth or self.require_read_auth),
                        ),
                    )
                return _json_response(404, {"code": "not_found", "error": "Unknown project action"})

            if path == "/api/rooms":
                if method == "GET":
                    rooms = self.store.list_rooms(
                        token=read_token, require_auth=self.require_read_auth
                    )
                    return _json_response(200, {"rooms": rooms})
                if method == "POST":
                    self._verify_browser_origin(headers)
                    payload = self._parse_json_body(headers, body)
                    is_op_shell = (
                        payload.get("created_by") == "operator"
                        and payload.get("initial_turn") is None
                    )
                    if is_op_shell and (self.require_write_auth or self.require_read_auth):
                        self.store.verify_read_token(read_token)
                    room = self.store.create_room(
                        payload,
                        token=write_token,
                        require_auth=(self.require_write_auth and not is_op_shell),
                    )
                    return _json_response(201, {"room": room})
                return _json_response(405, {"code": "method_not_allowed", "error": "Method not allowed"})

            api_match = ROOM_API_RE.match(path)
            if not api_match:
                return _json_response(404, {"code": "not_found", "error": "Route not found"})

            room_id, action = api_match.group(1), api_match.group(2)

            if action is None:
                if method != "GET":
                    return _json_response(405, {"code": "method_not_allowed", "error": "Method not allowed"})
                room = self.store.get_room(
                    room_id, token=read_token, require_auth=self.require_read_auth
                )
                return _json_response(200, {"room": room})

            if action == "events":
                if method != "GET":
                    return _json_response(405, {"code": "method_not_allowed", "error": "Method not allowed"})
                return self._open_sse_stream(
                    headers=headers,
                    query=query,
                    token=read_token,
                    room_id=room_id,
                    abort_check=abort_check,
                )

            if method != "POST":
                return _json_response(405, {"code": "method_not_allowed", "error": "Method not allowed"})

            payload = self._parse_json_body(headers, body)
            if action == "join":
                return _json_response(
                    200,
                    self.store.join_room(
                        room_id,
                        payload,
                        token=write_token,
                        require_auth=self.require_write_auth,
                    ),
                )
            if action == "turns":
                return _json_response(
                    200,
                    self.store.add_turn(
                        room_id,
                        payload,
                        token=write_token,
                        require_auth=self.require_write_auth,
                    ),
                )
            if action in ("progress", "claim"):
                return _json_response(
                    200,
                    self.store.update_progress(
                        room_id,
                        payload,
                        token=write_token,
                        require_auth=self.require_write_auth,
                    ),
                )
            if action == "messages":
                self._verify_browser_origin(headers)
                return _json_response(
                    200,
                    self.store.add_operator_message(
                        room_id,
                        payload,
                        token=read_token,
                        require_auth=(self.require_write_auth or self.require_read_auth),
                    ),
                )

            return _json_response(404, {"code": "not_found", "error": "Unknown room action"})

        except ValidationError as exc:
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

    @staticmethod
    def _html_shell_response() -> HttpResponse:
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

    def _open_sse_stream(
        self,
        headers: Mapping[str, str],
        query: dict[str, list[str]],
        token: str | None,
        room_id: str | None,
        project_id: str | None = None,
        abort_check: Callable[[], bool] | None = None,
    ) -> SseStreamResponse:
        if self.require_read_auth:
            self.store.verify_read_token(token)

        initial_room: dict[str, Any] | None = None
        initial_project: dict[str, Any] | None = None
        initial_rooms: list[dict[str, Any]] | None = None
        initial_projects: list[dict[str, Any]] | None = None

        raw_ck = _get_header(headers, "X-XReview-Client-Kind") or query.get("client_kind", [""])[0]
        raw_role = _get_header(headers, "X-XReview-Role") or query.get("role", [""])[0]
        is_cli = raw_ck.strip().lower() == "cli"
        cli_role = raw_role.strip() if is_cli else ""
        if is_cli and cli_role and abort_check and abort_check():
            is_cli = False
        unregister_cli = (
            self.store.register_cli_listener(
                project_id=project_id,
                room_id=room_id,
                role=cli_role,
            )
            if (is_cli and cli_role)
            else (lambda: None)
        )

        try:
            self.store.check_expired_opponent_timeouts()
            if project_id is not None:
                snapshot_seq, initial_project = self.store.get_project_snapshot(project_id)
            elif room_id is not None:
                snapshot_seq, initial_room = self.store.get_room_snapshot(room_id)
            else:
                snapshot_seq, initial_rooms, initial_projects = self.store.list_dashboard_snapshot()

            raw_after = _get_header(headers, "Last-Event-ID")
            if raw_after is None and "after_seq" in query:
                raw_after = query["after_seq"][0]

            resume_after: int | None = None
            if raw_after is not None and raw_after.strip() != "":
                resume_after = max(0, int(raw_after.strip()))

            max_events: int | None = None
            if "max_events" in query and query["max_events"][0].strip():
                max_events = max(1, int(query["max_events"][0].strip()))
        except Exception:
            unregister_cli()
            raise

        include_turns = (room_id is not None) or (project_id is not None)

        def _generate() -> Iterator[bytes]:
            try:
                emitted = 0
                yield b"retry: 2000\n\n"

                if resume_after is None:
                    if project_id is not None:
                        assert initial_project is not None
                        yield _format_sse_frame(
                            "snapshot",
                            {
                                "event_seq": snapshot_seq,
                                "project": initial_project,
                                "room": initial_project.get("active_room"),
                            },
                            event_id=snapshot_seq,
                        )
                    elif room_id is not None:
                        assert initial_room is not None
                        yield _format_sse_frame(
                            "snapshot",
                            {"event_seq": snapshot_seq, "room": initial_room},
                            event_id=snapshot_seq,
                        )
                    else:
                        assert initial_rooms is not None and initial_projects is not None
                        yield _format_sse_frame(
                            "snapshot",
                            {
                                "event_seq": snapshot_seq,
                                "rooms": initial_rooms,
                                "projects": initial_projects,
                            },
                            event_id=snapshot_seq,
                        )
                    cursor = snapshot_seq
                    emitted += 1
                    if max_events is not None and emitted >= max_events:
                        return
                else:
                    need_reset, reset_seq, reset_snap, initial_replay = self.store.events_since_or_reset(
                        after_seq=resume_after,
                        room_id=room_id,
                        project_id=project_id,
                        include_turns=include_turns,
                    )
                    if need_reset:
                        if project_id is not None:
                            assert isinstance(reset_snap, dict)
                            yield _format_sse_frame(
                                "snapshot",
                                {
                                    "event_seq": reset_seq,
                                    "project": reset_snap,
                                    "room": reset_snap.get("active_room"),
                                    "history_reset": True,
                                },
                                event_id=reset_seq,
                            )
                        elif room_id is not None:
                            assert isinstance(reset_snap, dict)
                            yield _format_sse_frame(
                                "snapshot",
                                {"event_seq": reset_seq, "room": reset_snap, "history_reset": True},
                                event_id=reset_seq,
                            )
                        else:
                            r_seq, r_rooms, r_projects = self.store.list_dashboard_snapshot()
                            reset_seq = r_seq
                            yield _format_sse_frame(
                                "snapshot",
                                {
                                    "event_seq": reset_seq,
                                    "rooms": r_rooms,
                                    "projects": r_projects,
                                    "history_reset": True,
                                },
                                event_id=reset_seq,
                            )
                        cursor = reset_seq
                        emitted += 1
                        if max_events is not None and emitted >= max_events:
                            return
                    else:
                        cursor = resume_after
                        for ev in initial_replay:
                            cursor = int(ev["event_seq"])
                            yield _format_sse_frame("room_update", ev, event_id=cursor)
                            emitted += 1
                            if max_events is not None and emitted >= max_events:
                                return
                        sync_payload: dict[str, Any] = {"server_now": self.store._clock()}
                        if project_id is not None:
                            sync_payload["projects"] = self.store.list_live_project_presence(
                                project_id=project_id
                            )
                        elif room_id is not None:
                            sync_payload["rooms"] = self.store.list_live_room_presence(
                                room_id=room_id
                            )
                        else:
                            sync_payload["projects"] = self.store.list_live_project_presence()
                            sync_payload["rooms"] = self.store.list_live_room_presence()
                        yield _format_sse_frame("presence_sync", sync_payload)

                while not self.stop_event.is_set() and not (abort_check and abort_check()):
                    events = self.store.wait_for_events(
                        after_seq=cursor,
                        timeout_sec=self.sse_keepalive_sec,
                        room_id=room_id,
                        project_id=project_id,
                        include_turns=include_turns,
                        stop_event=self.stop_event,
                        abort_check=abort_check,
                    )
                    if self.stop_event.is_set() or (abort_check and abort_check()):
                        return
                    if not events:
                        yield b": keepalive\n\n"
                        continue
                    for ev in events:
                        cursor = int(ev["event_seq"])
                        yield _format_sse_frame("room_update", ev, event_id=cursor)
                        emitted += 1
                        if max_events is not None and emitted >= max_events:
                            return
            finally:
                unregister_cli()

        return SseStreamResponse(
            headers={
                "Content-Type": "text/event-stream; charset=utf-8",
                "Cache-Control": "no-cache, no-store",
                "X-Content-Type-Options": "nosniff",
                "X-Accel-Buffering": "no",
            },
            chunks=_generate(),
            close=unregister_cli,
        )

    def _parse_json_body(self, headers: Mapping[str, str], body: bytes) -> dict[str, Any]:
        if len(body) > MAX_BODY_BYTES:
            raise ValidationError(
                f"request body ({len(body)} bytes) exceeds {MAX_BODY_BYTES} byte limit; "
                "omit unchanged artifact 'content' fields when updating by key"
            )
        ctype = _get_header(headers, "Content-Type") or ""
        if not ctype.lower().startswith("application/json"):
            raise ValidationError("Content-Type must be application/json")
        if not body:
            raise ValidationError("empty JSON body")
        try:
            parsed = json.loads(body.decode("utf-8"))
        except (UnicodeDecodeError, json.JSONDecodeError) as exc:
            raise ValidationError(f"invalid JSON: {exc}") from exc
        if not isinstance(parsed, dict):
            raise ValidationError("JSON body must be an object")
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


class DaemonThreadingHTTPServer(ThreadingHTTPServer):
    """Multi-threaded HTTP server that shuts down SSE threads cleanly."""

    daemon_threads = True
    allow_reuse_address = True

    def __init__(
        self,
        server_address: tuple[str, int],
        handler_cls: type[BaseHTTPRequestHandler],
        app: ReviewHTTPApp,
    ) -> None:
        super().__init__(server_address, handler_cls)
        self.app = app
        self._watchdog_thread: threading.Thread | None = None
        pos_timeouts = [
            t for t in (app.store.opponent_timeout_sec, app.store.pickup_timeout_sec) if t > 0
        ]
        if pos_timeouts:
            interval = min(15.0, max(0.05, min(pos_timeouts) / 4.0))

            def _watchdog() -> None:
                while not app.stop_event.wait(interval):
                    try:
                        app.store.check_expired_opponent_timeouts()
                    except Exception:
                        LOGGER.exception("opponent_timeout_watchdog_error")

            self._watchdog_thread = threading.Thread(
                target=_watchdog,
                name="xreview-opponent-timeout-watchdog",
                daemon=True,
            )
            self._watchdog_thread.start()

    def server_close(self) -> None:
        self.app.stop_event.set()
        self.app.store.notify_all()
        if self._watchdog_thread is not None:
            self._watchdog_thread.join(timeout=1.0)
        super().server_close()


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
                result: HttpResponse | SseStreamResponse = _json_response(
                    413 if length > MAX_BODY_BYTES else 400,
                    {
                        "code": "payload_too_large" if length > MAX_BODY_BYTES else "bad_request",
                        "error": (
                            f"request body ({length} bytes) exceeds {MAX_BODY_BYTES} byte limit; "
                            "omit unchanged artifact 'content' fields when updating by key"
                            if length > MAX_BODY_BYTES
                            else "invalid Content-Length"
                        ),
                    },
                    extra_headers={
                        "X-XReview-Version": app.version,
                        "X-XReview-Skill-Hash": app.skill_hash,
                        "X-XReview-Capabilities": SERVER_CAPABILITIES,
                    },
                )
            else:
                body = self.rfile.read(length) if length > 0 else b""
                conn_sock = getattr(self, "connection", None)
                result = app.dispatch(
                    method,
                    self.path,
                    dict(self.headers.items()),
                    body,
                    abort_check=lambda: _is_peer_disconnected(conn_sock),
                )

            if isinstance(result, SseStreamResponse):
                try:
                    self.send_response(200)
                    self.send_header("Connection", "close")
                    for key, value in result.headers.items():
                        self.send_header(key, value)
                    self.end_headers()
                    self.wfile.flush()
                    for chunk in result.chunks:
                        self.wfile.write(chunk)
                        self.wfile.flush()
                except (BrokenPipeError, ConnectionResetError, OSError):
                    pass
                finally:
                    result.close()
                    self.close_connection = True
                return

            self.send_response(result.status)
            self.send_header("Content-Length", str(len(result.body)))
            self.send_header("Connection", "close")
            for key, value in result.headers.items():
                self.send_header(key, value)
            self.end_headers()
            self.wfile.write(result.body)
            self.close_connection = True

        def log_message(self, fmt: str, *args: Any) -> None:
            LOGGER.debug("http " + fmt, *args)

    return _ReviewRequestHandler


def create_http_server(
    store: ReviewStore,
    host: str = "127.0.0.1",
    port: int = 8765,
    require_write_auth: bool = False,
    require_read_auth: bool = False,
    allowed_origins: set[str] | None = None,
    version: str | None = None,
    sse_keepalive_sec: float = 15.0,
) -> DaemonThreadingHTTPServer:
    stop_event = threading.Event()
    app = ReviewHTTPApp(
        store,
        require_write_auth=require_write_auth,
        require_read_auth=require_read_auth,
        allowed_origins=allowed_origins,
        version=version,
        sse_keepalive_sec=sse_keepalive_sec,
        stop_event=stop_event,
    )
    handler_cls = make_handler_class(app)
    return DaemonThreadingHTTPServer((host, port), handler_cls, app=app)


def _env_bool(name: str, default: bool = False) -> bool:
    raw = os.environ.get(name)
    if raw is None:
        return default
    return raw.strip().lower() in ("1", "true", "yes", "on")


def _env_nonempty(name: str, default: str) -> str:
    raw = os.environ.get(name)
    if raw is None:
        return default
    trimmed = raw.strip()
    return trimmed if trimmed else default


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Start cross-review HTTP and SSE server")
    try:
        def_port = int(_env_nonempty("XREVIEW_PORT", "8765"))
        def_opp_tmo = float(_env_nonempty("XREVIEW_OPPONENT_TIMEOUT_SEC", "14400"))
        def_pick_tmo = float(_env_nonempty("XREVIEW_PICKUP_TIMEOUT_SEC", "900"))
        def_stall_sec = float(_env_nonempty("XREVIEW_STALL_THRESHOLD_SEC", "1800"))
        def_wh_tmo = float(_env_nonempty("XREVIEW_NOTIFY_WEBHOOK_TIMEOUT", "5.0"))
        def_wh_att = int(_env_nonempty("XREVIEW_NOTIFY_WEBHOOK_MAX_ATTEMPTS", "3"))
    except ValueError as exc:
        parser.error(f"invalid numeric environment variable: {exc}")

    parser.add_argument(
        "--db",
        default=os.environ.get("XREVIEW_DB"),
        help="Path to SQLite database file (or XREVIEW_DB)",
    )
    parser.add_argument(
        "--host",
        default=_env_nonempty("XREVIEW_HOST", "127.0.0.1"),
        help="Bind address (default 127.0.0.1 or XREVIEW_HOST)",
    )
    parser.add_argument(
        "--port",
        type=int,
        default=def_port,
        help="Bind port (default 8765 or XREVIEW_PORT)",
    )
    parser.add_argument(
        "--admin-token-file",
        default=os.environ.get("XREVIEW_ADMIN_TOKEN_FILE"),
        help="Optional file where admin token is read from or written to (0600)",
    )
    parser.add_argument(
        "--require-auth",
        action="store_true",
        default=_env_bool("XREVIEW_REQUIRE_AUTH", False),
        help="Require Bearer token to create rooms or send turns",
    )
    parser.add_argument(
        "--require-read-auth",
        action="store_true",
        default=_env_bool("XREVIEW_REQUIRE_READ_AUTH", False),
        help="Require valid token or session cookie to list or view rooms",
    )
    parser.add_argument(
        "--allowed-origin",
        action="append",
        default=None,
        help="Explicitly allowed browser Origin (repeatable)",
    )
    parser.add_argument(
        "--opponent-timeout-sec",
        type=float,
        default=def_opp_tmo,
        help="Seconds of opponent silence before emitting an automatic timeout alert (default 14400 = 4h)",
    )
    parser.add_argument(
        "--pickup-timeout-sec",
        type=float,
        default=def_pick_tmo,
        help="Seconds before emitting an unclaimed review pickup alert in projects (default 900 = 15m)",
    )
    parser.add_argument(
        "--stall-threshold-sec",
        type=float,
        default=def_stall_sec,
        help="Seconds without progress before marking an active task as stalled (default 1800 = 30m)",
    )
    parser.add_argument(
        "--notify-webhook-url",
        default=os.environ.get("XREVIEW_NOTIFY_WEBHOOK_URL"),
        help="Optional HTTP/HTTPS URL receiving post-commit JSON operator alerts (or XREVIEW_NOTIFY_WEBHOOK_URL)",
    )
    parser.add_argument(
        "--notify-webhook-timeout",
        type=float,
        default=def_wh_tmo,
        help="HTTP timeout in seconds per outbound webhook attempt (default 5.0 or XREVIEW_NOTIFY_WEBHOOK_TIMEOUT)",
    )
    parser.add_argument(
        "--notify-webhook-max-attempts",
        type=int,
        default=def_wh_att,
        help="Maximum delivery attempts per notification event before marking failed (default 3 or XREVIEW_NOTIFY_WEBHOOK_MAX_ATTEMPTS)",
    )
    parser.add_argument(
        "--public-base-url",
        default=os.environ.get("XREVIEW_PUBLIC_BASE_URL"),
        help="Optional external base URL (e.g. http://host:8765) included in outbound webhook payloads (or XREVIEW_PUBLIC_BASE_URL)",
    )
    parser.add_argument(
        "--telegram-config",
        default=os.environ.get("XREVIEW_TELEGRAM_CONFIG"),
        help="Optional isolated telegram.sh config file (defaults to /etc/cross-review/telegram.conf if present)",
    )
    parser.add_argument(
        "--telegram-bin",
        default=_env_nonempty("XREVIEW_TELEGRAM_BIN", "/usr/local/bin/telegram"),
        help="Path to telegram.sh CLI executable (default /usr/local/bin/telegram or XREVIEW_TELEGRAM_BIN)",
    )
    parser.add_argument(
        "--disable-telegram",
        action="store_true",
        default=not _env_bool("XREVIEW_TELEGRAM_ENABLED", True),
        help="Disable Telegram live status worker even if /etc/cross-review/telegram.conf exists",
    )
    args = parser.parse_args(argv)
    if not args.db:
        parser.error("--db (or XREVIEW_DB) is required")
    if (args.require_auth or args.require_read_auth) and not args.admin_token_file:
        parser.error("--admin-token-file is required when --require-auth or --require-read-auth is enabled")

    logging.basicConfig(
        level=logging.INFO,
        format="%(asctime)s %(levelname)s %(name)s %(message)s",
    )
    admin_token: str | None = None
    token_path: Path | None = Path(args.admin_token_file) if args.admin_token_file else None
    if token_path is not None and token_path.exists():
        admin_token = token_path.read_text(encoding="utf-8").strip() or None

    try:
        store = ReviewStore(
            args.db,
            admin_token=admin_token,
            opponent_timeout_sec=args.opponent_timeout_sec,
            pickup_timeout_sec=args.pickup_timeout_sec,
            stall_threshold_sec=args.stall_threshold_sec,
            notify_webhook_url=args.notify_webhook_url,
            notify_webhook_timeout_sec=args.notify_webhook_timeout,
            notify_webhook_max_attempts=args.notify_webhook_max_attempts,
            public_base_url=args.public_base_url,
            start_webhook_worker=False,
        )
    except ValueError as exc:
        parser.error(str(exc))

    httpd: DaemonThreadingHTTPServer | None = None
    tg_worker: Any = None
    try:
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
            require_write_auth=args.require_auth,
            require_read_auth=args.require_read_auth,
            allowed_origins=origins,
        )
        if token_path is not None and not token_path.exists():
            token_path.parent.mkdir(parents=True, exist_ok=True)
            fd = os.open(str(token_path), os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
            try:
                os.write(fd, (store.admin_token + "\n").encode("utf-8"))
            finally:
                os.close(fd)
            token_path.chmod(0o600)
        store.start_webhook_worker()

        actual_host, actual_port = httpd.server_address[:2]
        explicit_tg_cfg = (args.telegram_config or "").strip()
        eff_tg_cfg: Path | None = None
        if not args.disable_telegram and _telegram_notify is not None:
            if explicit_tg_cfg:
                eff_tg_cfg = Path(explicit_tg_cfg)
            else:
                def_cfg = Path(_telegram_notify.DEFAULT_TELEGRAM_CONFIG_PATH)
                if def_cfg.is_file():
                    eff_tg_cfg = def_cfg
        if eff_tg_cfg is not None and _telegram_notify is not None:
            repo_root = Path(__file__).resolve().parent.parent
            def_avatar = repo_root / "docs" / "assets" / "telegram-avatar.jpg"
            assert httpd is not None
            trusted_base = _telegram_notify.resolve_trusted_base_url(
                store.public_base_url,
                args.host,
                actual_port,
            )
            tg_worker = _telegram_notify.TelegramStatusWorker(
                store,
                config_path=eff_tg_cfg,
                telegram_bin=args.telegram_bin,
                avatar_path=def_avatar if def_avatar.is_file() else None,
                base_url_provider=lambda: trusted_base,
            )
            httpd.app.telegram_config_path = eff_tg_cfg
            httpd.app.on_telegram_bound = tg_worker.request_fresh_board
            tg_worker.start()
            LOGGER.info("telegram_worker_started config=%s bin=%s", eff_tg_cfg, args.telegram_bin)
    except Exception:
        if tg_worker is not None:
            tg_worker.stop()
        if httpd is not None:
            httpd.server_close()
        store.close()
        raise

    def _handle_sigterm(signum: int, frame: Any) -> None:
        threading.Thread(target=httpd.shutdown, daemon=True).start()

    signal.signal(signal.SIGTERM, _handle_sigterm)

    actual_host, actual_port = httpd.server_address[:2]
    LOGGER.info(
        "server_started url=http://%s:%s db=%s require_auth=%s require_read_auth=%s version=%s",
        actual_host,
        actual_port,
        args.db,
        args.require_auth,
        args.require_read_auth,
        resolve_app_version(),
    )
    try:
        httpd.serve_forever()
    except KeyboardInterrupt:
        LOGGER.info("server_stopping reason=keyboard_interrupt")
    finally:
        if tg_worker is not None:
            tg_worker.stop()
        httpd.server_close()
        store.close()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
