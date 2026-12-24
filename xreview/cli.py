"""CLI helper for creating Cross-Review rooms, joining by link, updating subtask progress, sending turns, and listening via SSE."""

from __future__ import annotations

import argparse
import hashlib
import json
import os
from pathlib import Path
import re
import sys
import tempfile
import time
from typing import Any
from urllib.parse import urlparse
import uuid

from .client import ListenTimeoutError, OpponentTimeoutError, RemoteAPIError, ReviewClient
from .store import ROLE_CHOICES, actionable_balls_for_role, normalize_role

ROOM_URL_PATH_RE = re.compile(r"^/(?:r|api/rooms)/([A-Za-z0-9._-]{2,64})/?$")

START_PAYLOAD_KEYS = frozenset(
    {
        "server",
        "token_file",
        "session",
        "title",
        "subtask",
        "client",
        "reviewer",
        "room_id",
        "summary",
        "summary_primary",
        "next",
        "summary_next",
        "action",
        "details",
        "details_file",
        "request_id",
        "claim",
        "listen",
        "timeout",
    }
)
JOIN_PAYLOAD_KEYS = frozenset(
    {
        "server",
        "token_file",
        "session",
        "room",
        "client",
        "role",
        "subtask",
        "claim",
        "listen",
        "timeout",
    }
)
PROGRESS_PAYLOAD_KEYS = frozenset(
    {
        "server",
        "token_file",
        "session",
        "room",
        "role",
        "expected_seq",
        "expected_turn_seq",
        "subtask",
        "claim",
        "client",
    }
)
SEND_PAYLOAD_KEYS = frozenset(
    {
        "server",
        "token_file",
        "session",
        "room",
        "role",
        "expected_seq",
        "expected_turn_seq",
        "seen_operator_msg",
        "seen_operator_msg_id",
        "subtask",
        "summary",
        "summary_primary",
        "next",
        "summary_next",
        "action",
        "client",
        "details",
        "details_file",
        "request_id",
        "claim",
        "listen",
        "timeout",
    }
)
LISTEN_PAYLOAD_KEYS = frozenset(
    {"server", "token_file", "session", "room", "role", "claim", "timeout", "after_timeout_id"}
)
STATUS_PAYLOAD_KEYS = frozenset({"server", "token_file", "session", "room", "role"})
MESSAGE_PAYLOAD_KEYS = frozenset(
    {"server", "token_file", "room", "text", "author", "author_name", "to", "target_role", "request_id"}
)


def default_config_dir() -> Path:
    raw = os.environ.get("XREVIEW_CONFIG_DIR", "~/.config/xreview")
    return Path(raw).expanduser().resolve()


def _resolve_state_dir(config_dir: Path | None = None) -> Path:
    explicit = os.environ.get("XREVIEW_STATE_DIR", "").strip()
    if explicit:
        path = Path(explicit).expanduser().resolve()
        path.mkdir(parents=True, exist_ok=True)
        os.chmod(path, 0o700)
        return path

    candidate = (config_dir or default_config_dir()) / "state"
    try:
        candidate.mkdir(parents=True, exist_ok=True)
        os.chmod(candidate, 0o700)
        return candidate
    except PermissionError:
        uid = getattr(os, "getuid", lambda: 0)()
        fallback = Path(tempfile.gettempdir()) / f"xreview-state-{uid}"
        fallback.mkdir(parents=True, exist_ok=True)
        os.chmod(fallback, 0o700)
        return fallback


def load_saved_server_url(config_dir: Path | None = None) -> str | None:
    cfg_file = (config_dir or default_config_dir()) / "config.json"
    try:
        raw_text = cfg_file.read_text(encoding="utf-8")
    except FileNotFoundError:
        return None
    except PermissionError as exc:
        raise PermissionError(
            f"sandbox blocked reading {cfg_file}; run bin/xreview outside the sandbox or pass --server <url>"
        ) from exc
    except OSError:
        return None
    try:
        data = json.loads(raw_text)
    except json.JSONDecodeError:
        return None
    server = data.get("server") if isinstance(data, dict) else None
    return server.strip() if isinstance(server, str) and server.strip() else None


def resolve_server_url(explicit_server: str | None, config_dir: Path | None = None) -> str:
    if explicit_server and explicit_server.strip():
        return explicit_server.strip().rstrip("/")
    env_server = os.environ.get("XREVIEW_SERVER", "").strip()
    if env_server:
        return env_server.rstrip("/")
    saved = load_saved_server_url(config_dir)
    if saved:
        return saved.rstrip("/")
    return "http://127.0.0.1:8765"


def parse_room_target(
    target: str,
    explicit_server: str | None = None,
    config_dir: Path | None = None,
) -> tuple[str, str]:
    """Accept either a bare room_id or a full room URL (`http://host:8765/r/<id>`)."""
    raw = target.strip()
    if raw.startswith(("http://", "https://")):
        parsed = urlparse(raw)
        if not parsed.netloc:
            raise ValueError(f"invalid room URL: {target!r}")
        match = ROOM_URL_PATH_RE.match(parsed.path)
        if not match:
            raise ValueError(f"expected room URL ending with /r/<room_id>: {target!r}")
        url_server = f"{parsed.scheme}://{parsed.netloc}"
        server_url = (
            explicit_server.strip().rstrip("/")
            if (explicit_server and explicit_server.strip())
            else url_server
        )
        return server_url, match.group(1)
    return resolve_server_url(explicit_server, config_dir), raw


def load_auth_token(
    explicit_token_file: str | None = None,
    config_dir: Path | None = None,
) -> str | None:
    if explicit_token_file:
        return Path(explicit_token_file).expanduser().resolve().read_text(encoding="utf-8").strip()
    default_tok = (config_dir or default_config_dir()) / "admin.token"
    try:
        return default_tok.read_text(encoding="utf-8").strip() or None
    except (FileNotFoundError, PermissionError, OSError):
        return None


def _write_private_json(path: Path, payload: dict[str, Any]) -> None:
    resolved = path.resolve()
    resolved.parent.mkdir(parents=True, exist_ok=True)
    tmp_path = resolved.parent / f".{resolved.name}.tmp.{os.getpid()}"
    tmp_path.write_text(
        json.dumps(payload, ensure_ascii=False, indent=2) + "\n",
        encoding="utf-8",
    )
    os.chmod(tmp_path, 0o600)
    tmp_path.replace(resolved)


def _read_private_json(path: Path) -> dict[str, Any]:
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
        return data if isinstance(data, dict) else {}
    except (OSError, json.JSONDecodeError):
        return {}


def _resolve_session_id(args: argparse.Namespace, payload: dict[str, Any]) -> str | None:
    explicit = _pick_opt_str(getattr(args, "session", None), payload, ("session",))
    if explicit is not None and explicit.strip():
        return explicit.strip()
    env_sess = os.environ.get("XREVIEW_SESSION", "").strip()
    return env_sess or None


def _room_state_key(server_url: str, room_id: str, canonical_role: str, session_id: str) -> str:
    raw = f"{server_url.rstrip('/')}|{room_id}|{canonical_role}|{session_id}"
    return hashlib.sha256(raw.encode("utf-8")).hexdigest()[:24]


def record_observed_turn_seq(
    server_url: str,
    room_id: str,
    canonical_role: str,
    turn_count: int,
    config_dir: Path | None = None,
    last_operator_msg_id: int | None = None,
    session_id: str | None = None,
) -> None:
    """Persist observed turn/message cursors ONLY when an explicit per-chat session key is bound."""
    if not session_id:
        return
    state_dir = _resolve_state_dir(config_dir)
    key = _room_state_key(server_url, room_id, canonical_role, session_id)
    cursor_path = state_dir / f"cursor-{key}.json"
    existing = _read_private_json(cursor_path)
    prev_op_id = existing.get("observed_operator_msg_id")
    eff_op_id = (
        int(last_operator_msg_id)
        if last_operator_msg_id is not None
        else (
            int(prev_op_id)
            if isinstance(prev_op_id, int) and not isinstance(prev_op_id, bool) and prev_op_id >= 0
            else 0
        )
    )
    _write_private_json(
        cursor_path,
        {
            "server": server_url.rstrip("/"),
            "room_id": room_id,
            "role": canonical_role,
            "session": session_id,
            "observed_turn_seq": int(turn_count),
            "observed_operator_msg_id": eff_op_id,
        },
    )


def load_observed_turn_seq(
    server_url: str,
    room_id: str,
    canonical_role: str,
    config_dir: Path | None = None,
    session_id: str | None = None,
) -> int | None:
    if not session_id:
        return None
    state_dir = _resolve_state_dir(config_dir)
    key = _room_state_key(server_url, room_id, canonical_role, session_id)
    data = _read_private_json(state_dir / f"cursor-{key}.json")
    seq = data.get("observed_turn_seq")
    return int(seq) if isinstance(seq, int) and not isinstance(seq, bool) and seq >= 0 else None


def load_observed_operator_msg_id(
    server_url: str,
    room_id: str,
    canonical_role: str,
    config_dir: Path | None = None,
    session_id: str | None = None,
) -> int:
    if not session_id:
        return 0
    state_dir = _resolve_state_dir(config_dir)
    key = _room_state_key(server_url, room_id, canonical_role, session_id)
    data = _read_private_json(state_dir / f"cursor-{key}.json")
    op_id = data.get("observed_operator_msg_id")
    return int(op_id) if isinstance(op_id, int) and not isinstance(op_id, bool) and op_id >= 0 else 0


class AmbiguousPendingRequestError(ValueError):
    """Raised when a pre-upgrade sessionless pending journal cannot be safely tied to one chat session."""


def _intent_digest(intent: dict[str, Any]) -> str:
    canonical = json.dumps(intent, sort_keys=True, separators=(",", ":"), ensure_ascii=False)
    return hashlib.sha256(canonical.encode("utf-8")).hexdigest()


def _list_room_role_cursor_sessions(
    state_dir: Path,
    server_url: str,
    room_id: str,
    canonical_role: str,
) -> set[str]:
    norm_server = server_url.rstrip("/")
    sessions: set[str] = set()
    try:
        paths = sorted(state_dir.glob("cursor-*.json"))
    except OSError:
        return sessions
    for cursor_path in paths:
        data = _read_private_json(cursor_path)
        if (
            data.get("server") == norm_server
            and data.get("room_id") == room_id
            and data.get("role") == canonical_role
        ):
            sess = data.get("session")
            if isinstance(sess, str) and sess.strip():
                sessions.add(sess.strip())
    return sessions


def _is_legacy_pending_unambiguous(
    state_dir: Path,
    op: str,
    session_id: str | None,
    server_url: str,
    room_id: str | None,
    canonical_role: str | None,
) -> bool:
    if op == "message":
        return True
    if op == "start":
        return session_id is None
    if op == "send":
        assert room_id is not None and canonical_role is not None
        if session_id is not None:
            # A pre-upgrade sessionless journal never proves which `--session` chat sent it;
            # another chat's lone cursor must not steal the receipt. Require explicit `--request-id`.
            return False
        cursor_sessions = _list_room_role_cursor_sessions(
            state_dir, server_url, room_id, canonical_role
        )
        return len(cursor_sessions) == 0
    return False


def _raise_ambiguous_legacy_pending(
    op: str,
    legacy_path: Path,
    saved_request_id: str,
    server_url: str,
    room_id: str | None,
) -> None:
    status_target = f"{server_url.rstrip('/')}/r/{room_id}" if room_id else ""
    status_cmd = f"bin/xreview status {status_target}".strip()
    raise AmbiguousPendingRequestError(
        f"ambiguous pre-upgrade pending '{op}' journal at {legacy_path} has no session binding "
        f"(saved request_id={saved_request_id!r}). To avoid attributing another chat's response or "
        f"creating a duplicate: (1) check server state with `{status_cmd}`; (2) if this chat sent "
        f"that interrupted request, rerun with `--request-id {saved_request_id}` to replay its receipt "
        f"and clear the legacy journal; (3) if this is a different chat, rerun with a fresh "
        f"`--request-id <new-id>` or delete {legacy_path} if obsolete."
    )


def acquire_durable_request_id(
    intent: dict[str, Any],
    explicit_request_id: str | None,
    prefix: str,
    config_dir: Path | None = None,
    legacy_f83_intent: dict[str, Any] | None = None,
    legacy_1cf_intent: dict[str, Any] | None = None,
    legacy_2f6_slot_and_intent: tuple[str, dict[str, Any]] | None = None,
    session_id: str | None = None,
    server_url: str = "",
    room_id: str | None = None,
    canonical_role: str | None = None,
) -> tuple[str, Path | None]:
    """Persist content-addressed request_id BEFORE network I/O, preserving 2f650c5/f83eb51 upgrades."""
    state_dir = _resolve_state_dir(config_dir)
    digest = _intent_digest(intent)
    journal_path = state_dir / f"pending-{digest[:32]}.json"

    candidate_records: list[tuple[str, Path, str]] = []
    existing = _read_private_json(journal_path)
    if existing.get("intent_digest") == digest and isinstance(existing.get("request_id"), str):
        candidate_records.append(("current", journal_path, existing["request_id"]))

    if legacy_1cf_intent is not None:
        d_1cf = _intent_digest(legacy_1cf_intent)
        p_1cf = state_dir / f"pending-{d_1cf[:32]}.json"
        if p_1cf != journal_path:
            ex_1cf = _read_private_json(p_1cf)
            if (
                ex_1cf.get("intent_digest") == d_1cf
                and isinstance(ex_1cf.get("request_id"), str)
                and "session" not in (ex_1cf.get("intent") or {})
            ):
                candidate_records.append(("1cf5cb1", p_1cf, ex_1cf["request_id"]))

    if legacy_f83_intent is not None:
        d_f83 = _intent_digest(legacy_f83_intent)
        p_f83 = state_dir / f"pending-{d_f83[:32]}.json"
        if all(p_f83 != prev_p for _, prev_p, _ in candidate_records) and p_f83 != journal_path:
            ex_f83 = _read_private_json(p_f83)
            if (
                ex_f83.get("intent_digest") == d_f83
                and isinstance(ex_f83.get("request_id"), str)
                and "session" not in (ex_f83.get("intent") or {})
            ):
                candidate_records.append(("f83eb51", p_f83, ex_f83["request_id"]))

    if legacy_2f6_slot_and_intent is not None:
        slot_name, intent_2f6 = legacy_2f6_slot_and_intent
        d_2f6 = _intent_digest(intent_2f6)
        slot_hash = hashlib.sha256(slot_name.encode("utf-8")).hexdigest()[:24]
        p_2f6 = state_dir / f"pending-{slot_hash}.json"
        ex_2f6 = _read_private_json(p_2f6)
        if ex_2f6.get("intent_digest") == d_2f6 and isinstance(ex_2f6.get("request_id"), str):
            candidate_records.append(("2f650c5", p_2f6, ex_2f6["request_id"]))

    if explicit_request_id:
        for _, cand_path, cand_req_id in candidate_records:
            if cand_req_id == explicit_request_id:
                return explicit_request_id, cand_path
        return explicit_request_id, None

    op = str(intent.get("op", ""))
    for kind, cand_path, cand_req_id in candidate_records:
        if kind == "current":
            return cand_req_id, cand_path
        if _is_legacy_pending_unambiguous(
            state_dir=state_dir,
            op=op,
            session_id=session_id,
            server_url=server_url,
            room_id=room_id,
            canonical_role=canonical_role,
        ):
            return cand_req_id, cand_path
        _raise_ambiguous_legacy_pending(
            op=op,
            legacy_path=cand_path,
            saved_request_id=cand_req_id,
            server_url=server_url,
            room_id=room_id,
        )

    req_id = f"{prefix}-{uuid.uuid4().hex}"
    _write_private_json(
        journal_path,
        {"intent_digest": digest, "request_id": req_id, "intent": intent},
    )
    return req_id, journal_path


def clear_durable_request_id(journal_path: Path | None) -> None:
    if journal_path is None:
        return
    try:
        journal_path.unlink()
    except OSError:
        pass


def _load_payload_file(
    path_str: str | None,
    cmd_name: str,
    allowed_keys: frozenset[str],
) -> dict[str, Any]:
    if not path_str:
        return {}
    raw = Path(path_str).expanduser().read_text(encoding="utf-8")
    try:
        parsed = json.loads(raw)
    except json.JSONDecodeError as exc:
        raise ValueError(f"invalid JSON in --payload-file {path_str!r}: {exc}") from exc
    if not isinstance(parsed, dict):
        raise ValueError("--payload-file must contain a JSON object")
    unknown = sorted(set(parsed.keys()) - allowed_keys)
    if unknown:
        raise ValueError(f"unknown keys in --payload-file for '{cmd_name}': {unknown}")
    return parsed


def _pick_opt_str(
    cli_val: str | None,
    payload: dict[str, Any],
    keys: tuple[str, ...],
    default: str | None = None,
) -> str | None:
    if cli_val is not None:
        return cli_val
    for key in keys:
        if key in payload and payload[key] is not None:
            val = payload[key]
            if not isinstance(val, str):
                raise ValueError(f"payload field {key!r} must be a string")
            return val
    return default


def _pick_req_str(
    cli_val: str | None,
    payload: dict[str, Any],
    keys: tuple[str, ...],
    flag_label: str,
) -> str:
    chosen = _pick_opt_str(cli_val, payload, keys)
    if chosen is None or not chosen.strip():
        raise ValueError(f"{flag_label} is required (via CLI flag or --payload-file)")
    return chosen


def _pick_opt_int(
    cli_val: int | None,
    payload: dict[str, Any],
    keys: tuple[str, ...],
) -> int | None:
    if cli_val is not None:
        return cli_val
    for key in keys:
        if key in payload and payload[key] is not None:
            val = payload[key]
            if isinstance(val, bool) or not isinstance(val, int) or val < 0:
                raise ValueError(f"payload field {key!r} must be a non-negative integer")
            return val
    return None


def _pick_bool(
    cli_val: bool | None,
    payload: dict[str, Any],
    key: str,
    default: bool = False,
) -> bool:
    if cli_val is not None:
        return bool(cli_val)
    if key in payload and payload[key] is not None:
        val = payload[key]
        if not isinstance(val, bool):
            raise ValueError(f"payload field {key!r} must be a boolean")
        return val
    return default


def _pick_opt_float(
    cli_val: float | None,
    payload: dict[str, Any],
    key: str,
) -> float | None:
    if cli_val is not None:
        return float(cli_val)
    if key in payload and payload[key] is not None:
        val = payload[key]
        if isinstance(val, bool) or not isinstance(val, (int, float)):
            raise ValueError(f"payload field {key!r} must be a number")
        return float(val)
    return None


def _read_details(args: argparse.Namespace, payload: dict[str, Any], used_payload_file: bool) -> str:
    details_val = _pick_opt_str(getattr(args, "details", None), payload, ("details",))
    if details_val is not None:
        return details_val
    details_file_val = _pick_opt_str(getattr(args, "details_file", None), payload, ("details_file",))
    if details_file_val:
        return Path(details_file_val).expanduser().read_text(encoding="utf-8")
    read_stdin = bool(getattr(args, "read_stdin", False))
    if read_stdin or (not used_payload_file and not sys.stdin.isatty()):
        return sys.stdin.read()
    return ""


def _print_listen_timeout(room_url: str, role: str, exc: ListenTimeoutError) -> int:
    payload: dict[str, Any] = {
        "event": "listen_timeout",
        "role": role,
        "room_url": room_url,
    }
    if exc.room is not None:
        payload["ball"] = exc.room.get("ball")
        payload["turn_count"] = exc.room.get("turn_count")
    print(json.dumps(payload, ensure_ascii=False, indent=2), flush=True)
    return 2


def _print_opponent_timeout(
    room_url: str,
    role: str,
    exc: OpponentTimeoutError,
    claim: bool = True,
) -> int:
    role_flag = "author" if normalize_role(role, "role") == "developer" else "reviewer"
    no_claim_part = "" if claim else " --no-claim"
    payload: dict[str, Any] = {
        "event": "opponent_timeout",
        "role": role_flag,
        "room_url": room_url,
        "timeout_message_id": exc.timeout_message_id,
        "message": exc.message,
        "resume_listen_hint": (
            f"bin/xreview listen --room {room_url} --role {role_flag}"
            f"{no_claim_part} --after-timeout-id {exc.timeout_message_id}"
        ),
        "room": exc.room,
    }
    print(json.dumps(payload, ensure_ascii=False, indent=2), flush=True)
    return 0


def cmd_configure(args: argparse.Namespace) -> int:
    parsed = urlparse(args.server.strip())
    if parsed.scheme not in ("http", "https") or not parsed.netloc:
        raise ValueError(f"server URL must include http:// or https:// and host: {args.server!r}")
    cfg_dir = default_config_dir()
    cfg_dir.mkdir(parents=True, exist_ok=True)
    os.chmod(cfg_dir, 0o700)
    clean_url = args.server.strip().rstrip("/")
    _write_private_json(cfg_dir / "config.json", {"server": clean_url})
    return cmd_show_config(args)


def cmd_show_config(args: argparse.Namespace) -> int:
    cfg_dir = default_config_dir()
    admin_tok = (
        Path(args.token_file).expanduser().resolve()
        if getattr(args, "token_file", None)
        else (cfg_dir / "admin.token")
    )
    tok_present = False
    try:
        os.stat(admin_tok)
        tok_present = True
    except (FileNotFoundError, PermissionError, OSError):
        tok_present = False

    info = {
        "server": resolve_server_url(getattr(args, "server", None), cfg_dir),
        "config_dir": str(cfg_dir),
        "config_file": str(cfg_dir / "config.json"),
        "token_optional": True,
        "admin_token_present": tok_present,
    }
    print(json.dumps(info, ensure_ascii=False, indent=2), flush=True)
    return 0


def cmd_start(args: argparse.Namespace) -> int:
    used_pf = bool(args.payload_file)
    payload = _load_payload_file(args.payload_file, "start", START_PAYLOAD_KEYS)
    cfg_dir = default_config_dir()
    session_id = _resolve_session_id(args, payload)

    explicit_server = _pick_opt_str(args.server, payload, ("server",))
    token_file = _pick_opt_str(args.token_file, payload, ("token_file",))
    title = _pick_req_str(args.title, payload, ("title",), "--title")
    subtask = _pick_opt_str(args.subtask, payload, ("subtask",))
    client_name = _pick_opt_str(args.client, payload, ("client",), default="Antigravity") or "Antigravity"
    reviewer_name = _pick_opt_str(args.reviewer, payload, ("reviewer",), default="") or ""
    room_id = _pick_opt_str(args.room_id, payload, ("room_id",))
    summary = _pick_opt_str(args.summary, payload, ("summary", "summary_primary"))
    next_step = _pick_opt_str(args.next, payload, ("next", "summary_next"))
    action = _pick_opt_str(args.action, payload, ("action",))
    if action is not None and action not in ("review", "ask_operator", "done"):
        raise ValueError(f"invalid start action: {action!r}")
    explicit_req_id = _pick_opt_str(args.request_id, payload, ("request_id",))
    claim = _pick_bool(args.claim, payload, "claim", default=True)
    listen = _pick_bool(args.listen, payload, "listen", default=False)
    timeout = _pick_opt_float(args.timeout, payload, "timeout")

    server_url = resolve_server_url(explicit_server, cfg_dir)
    token = load_auth_token(token_file, cfg_dir)
    client = ReviewClient(base_url=server_url, token=token)

    details_text = _read_details(args, payload, used_pf) if (summary or next_step) else ""
    initial_turn: dict[str, Any] | None = None
    if summary or next_step:
        if not (summary and next_step):
            raise ValueError("--summary and --next must be provided together for an initial turn")
        initial_turn = {
            "action": action or "review",
            "summary_primary": summary,
            "summary_next": next_step,
            "details": details_text,
        }

    base_start_intent: dict[str, Any] = {
        "op": "start",
        "server": server_url,
        "title": title,
        "client": client_name,
        "reviewer": reviewer_name,
        "room_id": room_id,
        "initial_turn": initial_turn,
    }
    intent = dict(base_start_intent)
    if subtask:
        intent["subtask"] = subtask
    intent["session"] = session_id

    legacy_1cf_start = dict(base_start_intent)
    if subtask:
        legacy_1cf_start["subtask"] = subtask

    legacy_f83_start = dict(base_start_intent)
    legacy_f83_start["subtask"] = subtask or ""

    legacy_2f6_start: tuple[str, dict[str, Any]] | None = None
    if not subtask:
        legacy_2f6_start = (
            f"start|{server_url}|{title}|{room_id or ''}",
            dict(base_start_intent),
        )

    req_id, journal_path = acquire_durable_request_id(
        intent=intent,
        explicit_request_id=explicit_req_id,
        prefix="start",
        config_dir=cfg_dir,
        legacy_f83_intent=legacy_f83_start,
        legacy_1cf_intent=legacy_1cf_start,
        legacy_2f6_slot_and_intent=legacy_2f6_start,
        session_id=session_id,
        server_url=server_url,
        room_id=room_id,
        canonical_role="developer",
    )
    if initial_turn is not None:
        initial_turn["request_id"] = req_id

    room = client.create_room(
        title=title,
        developer_client=client_name,
        reviewer_client=reviewer_name,
        room_id=room_id,
        subtask=subtask,
        initial_turn=initial_turn,
        request_id=req_id,
    )

    room_url = f"{server_url}/r/{room['room_id']}"
    print(
        json.dumps(
            {
                "event": "room_created",
                "room_id": room["room_id"],
                "room_url": room_url,
                "ball": room["ball"],
                "work_state": room.get("work_state"),
                "subtask": room.get("subtask", ""),
                "request_id": req_id,
                "room": room,
            },
            ensure_ascii=False,
            indent=2,
        ),
        flush=True,
    )
    record_observed_turn_seq(
        server_url,
        room["room_id"],
        "developer",
        room["turn_count"],
        cfg_dir,
        last_operator_msg_id=int(room.get("last_operator_msg_id", 0)),
        session_id=session_id,
    )
    clear_durable_request_id(journal_path)

    if not listen:
        return 0

    actionable = actionable_balls_for_role("developer")
    if room["ball"] in actionable:
        return 0

    try:
        ready_room = client.listen_for_ball(
            room["room_id"],
            role="developer",
            overall_timeout_sec=timeout,
            claim_on_ready=claim,
        )
    except OpponentTimeoutError as exc:
        return _print_opponent_timeout(room_url, "author", exc, claim=claim)
    except ListenTimeoutError as exc:
        return _print_listen_timeout(room_url, "author", exc)

    print(
        json.dumps(
            {"event": "ball_ready", "room_url": room_url, "room": ready_room},
            ensure_ascii=False,
            indent=2,
        ),
        flush=True,
    )
    record_observed_turn_seq(
        server_url,
        room["room_id"],
        "developer",
        ready_room["turn_count"],
        cfg_dir,
        last_operator_msg_id=int(ready_room.get("last_operator_msg_id", 0)),
        session_id=session_id,
    )
    return 0


def cmd_join(args: argparse.Namespace) -> int:
    payload = _load_payload_file(args.payload_file, "join", JOIN_PAYLOAD_KEYS)
    cfg_dir = default_config_dir()
    session_id = _resolve_session_id(args, payload)

    explicit_server = _pick_opt_str(args.server, payload, ("server",))
    token_file = _pick_opt_str(args.token_file, payload, ("token_file",))
    room_target = _pick_req_str(args.room or args.room_opt, payload, ("room",), "room")
    client_name = _pick_opt_str(args.client, payload, ("client",), default="Codex") or "Codex"
    role_raw = _pick_opt_str(args.role, payload, ("role",), default="reviewer") or "reviewer"
    subtask = _pick_opt_str(args.subtask, payload, ("subtask",))
    claim = _pick_bool(args.claim, payload, "claim", default=True)
    listen = _pick_bool(args.listen, payload, "listen", default=False)
    timeout = _pick_opt_float(args.timeout, payload, "timeout")

    server_url, room_id = parse_room_target(room_target, explicit_server, cfg_dir)
    token = load_auth_token(token_file, cfg_dir)
    client = ReviewClient(base_url=server_url, token=token)

    canonical_role = normalize_role(role_raw, "role")
    joined = client.join_room(
        room_id,
        client_name=client_name,
        role=canonical_role,
        claim=claim,
        subtask=subtask,
    )
    room = joined["room"]
    role = joined["role"]
    room_url = f"{server_url}/r/{room_id}"
    actionable = actionable_balls_for_role(canonical_role)

    if not listen or room["ball"] in actionable:
        print(
            json.dumps(
                {
                    "event": "joined",
                    "role": role,
                    "room_id": room_id,
                    "room_url": room_url,
                    "ball": room["ball"],
                    "work_state": room.get("work_state"),
                    "subtask": room.get("subtask", ""),
                    "room": room,
                },
                ensure_ascii=False,
                indent=2,
            ),
            flush=True,
        )
        if room["ball"] in actionable:
            record_observed_turn_seq(
                server_url,
                room_id,
                canonical_role,
                room["turn_count"],
                cfg_dir,
                last_operator_msg_id=int(room.get("last_operator_msg_id", 0)),
                session_id=session_id,
            )
        return 0

    print(
        json.dumps(
            {
                "event": "joined_waiting_sse",
                "role": role,
                "room_id": room_id,
                "room_url": room_url,
                "ball": room["ball"],
            },
            ensure_ascii=False,
        ),
        flush=True,
    )
    try:
        ready_room = client.listen_for_ball(
            room_id,
            role=canonical_role,
            overall_timeout_sec=timeout,
            claim_on_ready=claim,
        )
    except OpponentTimeoutError as exc:
        return _print_opponent_timeout(room_url, role_raw, exc, claim=claim)
    except ListenTimeoutError as exc:
        return _print_listen_timeout(room_url, role_raw, exc)

    print(
        json.dumps(
            {"event": "ball_ready", "role": role, "room_url": room_url, "room": ready_room},
            ensure_ascii=False,
            indent=2,
        ),
        flush=True,
    )
    record_observed_turn_seq(
        server_url,
        room_id,
        canonical_role,
        ready_room["turn_count"],
        cfg_dir,
        last_operator_msg_id=int(ready_room.get("last_operator_msg_id", 0)),
        session_id=session_id,
    )
    return 0


def cmd_progress(args: argparse.Namespace) -> int:
    payload = _load_payload_file(args.payload_file, "progress", PROGRESS_PAYLOAD_KEYS)
    cfg_dir = default_config_dir()
    session_id = _resolve_session_id(args, payload)

    explicit_server = _pick_opt_str(args.server, payload, ("server",))
    token_file = _pick_opt_str(args.token_file, payload, ("token_file",))
    room_target = _pick_req_str(args.room, payload, ("room",), "--room")
    role_raw = _pick_req_str(args.role, payload, ("role",), "--role")
    subtask = _pick_opt_str(args.subtask, payload, ("subtask",))
    claim = _pick_bool(args.claim, payload, "claim", default=True)
    client_name = _pick_opt_str(args.client, payload, ("client",))

    server_url, room_id = parse_room_target(room_target, explicit_server, cfg_dir)
    token = load_auth_token(token_file, cfg_dir)
    client = ReviewClient(base_url=server_url, token=token)
    canonical_role = normalize_role(role_raw, "role")

    expected_seq = _pick_opt_int(args.expected_seq, payload, ("expected_seq", "expected_turn_seq"))
    if expected_seq is None:
        expected_seq = load_observed_turn_seq(
            server_url, room_id, canonical_role, cfg_dir, session_id=session_id
        )
    if expected_seq is None:
        raise ValueError(
            "--expected-seq is required (via CLI flag, --payload-file, or a bound per-chat --session)"
        )

    res = client.update_progress(
        room_id=room_id,
        actor=canonical_role,
        expected_turn_seq=expected_seq,
        subtask=subtask,
        claim=claim,
        client_name=client_name,
    )
    room = res["room"]
    room_url = f"{server_url}/r/{room_id}"
    print(
        json.dumps(
            {
                "event": "progress_updated",
                "room_id": room_id,
                "room_url": room_url,
                "turn_count": room["turn_count"],
                "ball": room["ball"],
                "work_state": room["work_state"],
                "subtask": room["subtask"],
                "changed": bool(res.get("changed", False)),
                "room": room,
            },
            ensure_ascii=False,
            indent=2,
        ),
        flush=True,
    )
    record_observed_turn_seq(
        server_url,
        room_id,
        canonical_role,
        room["turn_count"],
        cfg_dir,
        last_operator_msg_id=int(room.get("last_operator_msg_id", 0)),
        session_id=session_id,
    )
    return 0


def cmd_send(args: argparse.Namespace) -> int:
    used_pf = bool(args.payload_file)
    payload = _load_payload_file(args.payload_file, "send", SEND_PAYLOAD_KEYS)
    cfg_dir = default_config_dir()
    session_id = _resolve_session_id(args, payload)

    explicit_server = _pick_opt_str(args.server, payload, ("server",))
    token_file = _pick_opt_str(args.token_file, payload, ("token_file",))
    room_target = _pick_req_str(args.room, payload, ("room",), "--room")
    role_raw = _pick_req_str(args.role, payload, ("role",), "--role")
    summary = _pick_req_str(args.summary, payload, ("summary", "summary_primary"), "--summary")
    next_step = _pick_req_str(args.next, payload, ("next", "summary_next"), "--next")
    subtask = _pick_opt_str(args.subtask, payload, ("subtask",))
    action = _pick_opt_str(args.action, payload, ("action",))
    if action is not None and action not in ("review", "return", "ask_operator", "done"):
        raise ValueError(f"invalid send action: {action!r}")
    client_name = _pick_opt_str(args.client, payload, ("client",))
    explicit_req_id = _pick_opt_str(args.request_id, payload, ("request_id",))
    claim = _pick_bool(args.claim, payload, "claim", default=True)
    listen = _pick_bool(args.listen, payload, "listen", default=False)
    timeout = _pick_opt_float(args.timeout, payload, "timeout")

    server_url, room_id = parse_room_target(room_target, explicit_server, cfg_dir)
    token = load_auth_token(token_file, cfg_dir)
    client = ReviewClient(base_url=server_url, token=token)

    canonical_role = normalize_role(role_raw, "role")
    details = _read_details(args, payload, used_pf)

    expected_seq = _pick_opt_int(args.expected_seq, payload, ("expected_seq", "expected_turn_seq"))
    if expected_seq is None:
        expected_seq = load_observed_turn_seq(
            server_url, room_id, canonical_role, cfg_dir, session_id=session_id
        )
    if expected_seq is None:
        raise ValueError(
            "--expected-seq is required (pass `expected_seq` from the turn you read, or bind a per-chat `--session`)"
        )

    seen_op_id = _pick_opt_int(
        args.seen_operator_msg,
        payload,
        ("seen_operator_msg", "seen_operator_msg_id"),
    )
    if seen_op_id is None:
        seen_op_id = load_observed_operator_msg_id(
            server_url, room_id, canonical_role, cfg_dir, session_id=session_id
        )

    base_send_intent: dict[str, Any] = {
        "op": "send",
        "server": server_url,
        "room_id": room_id,
        "role": canonical_role,
        "expected_turn_seq": expected_seq,
        "action": action or ("review" if canonical_role == "developer" else "return"),
        "summary": summary,
        "next": next_step,
        "details": details,
    }
    legacy_f83_send = dict(base_send_intent)
    if subtask is not None:
        legacy_f83_send["subtask"] = subtask

    intent = dict(legacy_f83_send)
    intent["session"] = session_id

    legacy_2f6_send: tuple[str, dict[str, Any]] | None = None
    if subtask is None:
        legacy_2f6_send = (
            f"send|{server_url}|{room_id}|{canonical_role}",
            dict(base_send_intent),
        )

    req_id, journal_path = acquire_durable_request_id(
        intent=intent,
        explicit_request_id=explicit_req_id,
        prefix="cli",
        config_dir=cfg_dir,
        legacy_f83_intent=legacy_f83_send,
        legacy_2f6_slot_and_intent=legacy_2f6_send,
        session_id=session_id,
        server_url=server_url,
        room_id=room_id,
        canonical_role=canonical_role,
    )

    try:
        res = client.send_turn(
            room_id=room_id,
            actor=canonical_role,
            expected_turn_seq=expected_seq,
            summary_primary=summary,
            summary_next=next_step,
            details=details,
            action=action,
            client_name=client_name,
            subtask=subtask,
            seen_operator_msg_id=seen_op_id,
            request_id=req_id,
        )
    except RemoteAPIError as exc:
        if 400 <= exc.status < 500:
            clear_durable_request_id(journal_path)
        raise

    room = res["room"]
    turn = res["turn"]
    replayed = bool(res.get("replayed", False))
    room_url = f"{server_url}/r/{room_id}"
    actionable = actionable_balls_for_role(canonical_role)

    last_op_id = int(room.get("last_operator_msg_id", 0))
    sent_receipt: dict[str, Any] = {
        "event": "turn_sent",
        "room_id": room_id,
        "room_url": room_url,
        "seq": turn["seq"],
        "action": turn["action"],
        "ball": room["ball"],
        "work_state": room.get("work_state"),
        "subtask": room.get("subtask", ""),
        "replayed": replayed,
        "request_id": req_id,
        "last_operator_msg_id": last_op_id,
    }
    if last_op_id > seen_op_id:
        sent_receipt["unread_operator_messages"] = [
            m
            for m in room.get("operator_messages", [])
            if int(m.get("id", 0)) > seen_op_id and m.get("kind", "operator") == "operator"
        ]

    print(json.dumps(sent_receipt, ensure_ascii=False), flush=True)
    # Receipt confirms at most `turn["seq"]` (never an unread newer `room["turn_count"]` on replay).
    if room["ball"] in actionable and int(room["turn_count"]) == int(turn["seq"]):
        record_observed_turn_seq(
            server_url,
            room_id,
            canonical_role,
            int(turn["seq"]),
            cfg_dir,
            last_operator_msg_id=None,
            session_id=session_id,
        )
    clear_durable_request_id(journal_path)

    if not listen:
        return 0

    # If this send paused for own operator or closed the room, do not wait for partner.
    if turn["action"] in ("ask_operator", "done") and not replayed:
        return 0

    # On an idempotent replay where the partner already replied (or closed), verify/claim and emit ball_ready!
    if room["ball"] in actionable:
        ready_deadline = (time.monotonic() + timeout) if timeout is not None else None
        try:
            ok, verified_room = client.verify_and_claim_ready_room(
                room_id=room_id,
                canonical_role=canonical_role,
                claim_on_ready=claim,
                deadline=ready_deadline,
                last_seen_room=room,
            )
        except ListenTimeoutError as exc:
            return _print_listen_timeout(room_url, role_raw, exc)
        if ok:
            print(
                json.dumps(
                    {"event": "ball_ready", "room_url": room_url, "room": verified_room},
                    ensure_ascii=False,
                    indent=2,
                ),
                flush=True,
            )
            record_observed_turn_seq(
                server_url,
                room_id,
                canonical_role,
                verified_room["turn_count"],
                cfg_dir,
                last_operator_msg_id=int(verified_room.get("last_operator_msg_id", 0)),
                session_id=session_id,
            )
            return 0

    try:
        ready_room = client.listen_for_ball(
            room_id,
            role=canonical_role,
            overall_timeout_sec=timeout,
            claim_on_ready=claim,
        )
    except OpponentTimeoutError as exc:
        return _print_opponent_timeout(room_url, role_raw, exc, claim=claim)
    except ListenTimeoutError as exc:
        return _print_listen_timeout(room_url, role_raw, exc)

    print(
        json.dumps(
            {"event": "ball_ready", "room_url": room_url, "room": ready_room},
            ensure_ascii=False,
            indent=2,
        ),
        flush=True,
    )
    record_observed_turn_seq(
        server_url,
        room_id,
        canonical_role,
        ready_room["turn_count"],
        cfg_dir,
        last_operator_msg_id=int(ready_room.get("last_operator_msg_id", 0)),
        session_id=session_id,
    )
    return 0


def cmd_listen(args: argparse.Namespace) -> int:
    payload = _load_payload_file(args.payload_file, "listen", LISTEN_PAYLOAD_KEYS)
    cfg_dir = default_config_dir()
    session_id = _resolve_session_id(args, payload)

    explicit_server = _pick_opt_str(args.server, payload, ("server",))
    token_file = _pick_opt_str(args.token_file, payload, ("token_file",))
    room_target = _pick_req_str(args.room, payload, ("room",), "--room")
    role_raw = _pick_req_str(args.role, payload, ("role",), "--role")
    claim = _pick_bool(args.claim, payload, "claim", default=True)
    timeout = _pick_opt_float(args.timeout, payload, "timeout")
    after_timeout_id = _pick_opt_int(
        args.after_timeout_id,
        payload,
        ("after_timeout_id",),
    )

    server_url, room_id = parse_room_target(room_target, explicit_server, cfg_dir)
    token = load_auth_token(token_file, cfg_dir)
    client = ReviewClient(base_url=server_url, token=token)
    room_url = f"{server_url}/r/{room_id}"
    canonical_role = normalize_role(role_raw, "role")

    try:
        ready_room = client.listen_for_ball(
            room_id,
            role=canonical_role,
            overall_timeout_sec=timeout,
            claim_on_ready=claim,
            ignore_timeout_msg_id=int(after_timeout_id or 0),
        )
    except OpponentTimeoutError as exc:
        return _print_opponent_timeout(room_url, role_raw, exc, claim=claim)
    except ListenTimeoutError as exc:
        return _print_listen_timeout(room_url, role_raw, exc)

    print(
        json.dumps(
            {"event": "ball_ready", "room_url": room_url, "room": ready_room},
            ensure_ascii=False,
            indent=2,
        ),
        flush=True,
    )
    record_observed_turn_seq(
        server_url,
        room_id,
        canonical_role,
        ready_room["turn_count"],
        cfg_dir,
        last_operator_msg_id=int(ready_room.get("last_operator_msg_id", 0)),
        session_id=session_id,
    )
    return 0


def cmd_status(args: argparse.Namespace) -> int:
    payload = _load_payload_file(args.payload_file, "status", STATUS_PAYLOAD_KEYS)
    cfg_dir = default_config_dir()
    session_id = _resolve_session_id(args, payload)

    explicit_server = _pick_opt_str(args.server, payload, ("server",))
    token_file = _pick_opt_str(args.token_file, payload, ("token_file",))
    target = _pick_opt_str(args.room_arg or args.room_opt, payload, ("room",))
    role_raw = _pick_opt_str(args.role, payload, ("role",))
    token = load_auth_token(token_file, cfg_dir)

    if target:
        server_url, room_id = parse_room_target(target, explicit_server, cfg_dir)
        client = ReviewClient(base_url=server_url, token=token)
        room = client.get_room(room_id)
        print(
            json.dumps(
                {"room_url": f"{server_url}/r/{room_id}", "room": room},
                ensure_ascii=False,
                indent=2,
            ),
            flush=True,
        )
        if role_raw is not None and session_id:
            canonical_role = normalize_role(role_raw, "role")
            record_observed_turn_seq(
                server_url,
                room_id,
                canonical_role,
                room["turn_count"],
                cfg_dir,
                last_operator_msg_id=int(room.get("last_operator_msg_id", 0)),
                session_id=session_id,
            )
        return 0

    server_url = resolve_server_url(explicit_server, cfg_dir)
    client = ReviewClient(base_url=server_url, token=token)
    rooms = client.list_rooms()
    print(json.dumps({"server": server_url, "rooms": rooms}, ensure_ascii=False, indent=2), flush=True)
    return 0


def cmd_message(args: argparse.Namespace) -> int:
    payload = _load_payload_file(args.payload_file, "message", MESSAGE_PAYLOAD_KEYS)
    cfg_dir = default_config_dir()

    explicit_server = _pick_opt_str(args.server, payload, ("server",))
    token_file = _pick_opt_str(args.token_file, payload, ("token_file",))
    room_target = _pick_req_str(args.room, payload, ("room",), "--room")
    text = _pick_req_str(args.text, payload, ("text",), "--text")
    author_name = _pick_opt_str(args.author, payload, ("author", "author_name"), default="Оператор") or "Оператор"
    target_role = _pick_opt_str(args.to, payload, ("to", "target_role"))
    explicit_req_id = _pick_opt_str(args.request_id, payload, ("request_id",))

    server_url, room_id = parse_room_target(room_target, explicit_server, cfg_dir)
    token = load_auth_token(token_file, cfg_dir)
    client = ReviewClient(base_url=server_url, token=token)

    base_msg_intent: dict[str, Any] = {
        "op": "message",
        "server": server_url,
        "room_id": room_id,
        "author_name": author_name,
        "text": text,
    }
    intent = dict(base_msg_intent)
    if target_role:
        intent["target_role"] = target_role

    legacy_f83_msg = dict(base_msg_intent)
    legacy_f83_msg["target_role"] = target_role or ""

    legacy_2f6_msg: tuple[str, dict[str, Any]] | None = None
    if not target_role:
        legacy_2f6_msg = (
            f"message|{server_url}|{room_id}",
            dict(base_msg_intent),
        )

    req_id, journal_path = acquire_durable_request_id(
        intent=intent,
        explicit_request_id=explicit_req_id,
        prefix="op",
        config_dir=cfg_dir,
        legacy_f83_intent=legacy_f83_msg,
        legacy_2f6_slot_and_intent=legacy_2f6_msg,
        server_url=server_url,
        room_id=room_id,
    )
    try:
        res = client.send_operator_message(
            room_id=room_id,
            text=text,
            author_name=author_name,
            target_role=target_role,
            request_id=req_id,
        )
    except RemoteAPIError as exc:
        if 400 <= exc.status < 500:
            clear_durable_request_id(journal_path)
        raise

    print(
        json.dumps(
            {
                "event": "operator_message_sent",
                "room_id": room_id,
                "room_url": f"{server_url}/r/{room_id}",
                "message": res["message"],
                "replayed": bool(res.get("replayed", False)),
                "request_id": req_id,
            },
            ensure_ascii=False,
        ),
        flush=True,
    )
    clear_durable_request_id(journal_path)
    return 0


def main(argv: list[str] | None = None) -> int:
    common = argparse.ArgumentParser(add_help=False)
    common.add_argument("--server", dest="sub_server", default=None, help="Review server base URL")
    common.add_argument("--token-file", "--admin-token-file", dest="token_file", default=None)
    common.add_argument("--session", default=None, help="Optional per-chat session key for local cursors")

    parser = argparse.ArgumentParser(description="Cross-Review CLI")
    parser.add_argument("--server", default=None, help="Review server base URL")
    sub = parser.add_subparsers(dest="cmd", required=True)

    p_cfg = sub.add_parser("configure")
    p_cfg.add_argument("--server", dest="cfg_server", required=True)

    sub.add_parser("show-config", parents=[common])

    p_start = sub.add_parser("start", parents=[common])
    p_start.add_argument("--payload-file", default=None, help="JSON file with start arguments")
    p_start.add_argument("--title", default=None, help="Short task title shown in the room list")
    p_start.add_argument("--subtask", default=None, help="Initial active subtask shown alongside room title")
    p_start.add_argument("--client", default=None, help="Author model/chat name")
    p_start.add_argument("--reviewer", default=None, help="Optional reviewer name if already known")
    p_start.add_argument("--room-id", default=None, help="Optional custom room slug")
    p_start.add_argument("--summary", default=None, help="Optional 1-line summary of first step done")
    p_start.add_argument("--next", default=None, help="Optional 1-line summary of what remains")
    p_start.add_argument("--action", choices=["review", "ask_operator", "done"], default=None)
    p_start.add_argument("--details", default=None, help="Technical message for reviewer")
    p_start.add_argument("--details-file", default=None, help="Read technical message from file")
    p_start.add_argument("--stdin", dest="read_stdin", action="store_true", default=None)
    p_start.add_argument("--request-id", default=None)
    p_start.add_argument("--no-claim", dest="claim", action="store_false", default=None)
    p_start.add_argument("--listen", action="store_true", default=None, help="Listen on SSE stream after sending first step")
    p_start.add_argument("--timeout", type=float, default=None)

    p_join = sub.add_parser("join", parents=[common])
    p_join.add_argument("room", nargs="?", default=None, help="Room URL (http://.../r/<id>) or room_id")
    p_join.add_argument("--room", dest="room_opt", default=None, help="Room URL or room_id")
    p_join.add_argument("--payload-file", default=None, help="JSON file with join arguments")
    p_join.add_argument("--client", default=None, help="Your model/chat name")
    p_join.add_argument("--role", choices=ROLE_CHOICES, default=None)
    p_join.add_argument("--subtask", default=None, help="Optional subtask update if ball already belongs to role")
    p_join.add_argument("--no-claim", dest="claim", action="store_false", default=None)
    p_join.add_argument("--listen", action="store_true", default=None, help="Wait via SSE if ball is still with partner")
    p_join.add_argument("--timeout", type=float, default=None)

    p_prog = sub.add_parser("progress", parents=[common])
    p_prog.add_argument("--payload-file", default=None, help="JSON file with progress/subtask arguments")
    p_prog.add_argument("--room", default=None, help="Room URL or room_id")
    p_prog.add_argument("--role", default=None, choices=ROLE_CHOICES)
    p_prog.add_argument("--expected-seq", type=int, default=None, help="Current turn_count being worked on")
    p_prog.add_argument("--subtask", default=None, help="Concrete subtask currently being solved")
    p_prog.add_argument("--no-claim", dest="claim", action="store_false", default=None)
    p_prog.add_argument("--client", default=None, help="Optional client display name")

    p_send = sub.add_parser("send", parents=[common])
    p_send.add_argument("--payload-file", default=None, help="JSON file with send arguments")
    p_send.add_argument("--room", default=None, help="Room URL or room_id")
    p_send.add_argument("--role", default=None, choices=ROLE_CHOICES)
    p_send.add_argument("--expected-seq", type=int, default=None, help="Turn count this reply answers")
    p_send.add_argument("--seen-operator-msg", type=int, default=None, help="Highest operator message ID already read")
    p_send.add_argument("--subtask", default=None, help="Updated shared subtask formulation")
    p_send.add_argument("--summary", default=None, help="1-line human summary: what was done or reviewed")
    p_send.add_argument("--next", default=None, help="1-line human summary: what remains or next review point")
    p_send.add_argument("--action", choices=["review", "return", "ask_operator", "done"], default=None)
    p_send.add_argument("--client", default=None, help="Optional client display name")
    p_send.add_argument("--details", default=None, help="Technical details for partner model")
    p_send.add_argument("--details-file", default=None, help="Read technical details from file")
    p_send.add_argument("--stdin", dest="read_stdin", action="store_true", default=None)
    p_send.add_argument("--request-id", default=None)
    p_send.add_argument("--no-claim", dest="claim", action="store_false", default=None)
    p_send.add_argument("--listen", action="store_true", default=None, help="Listen via SSE push for the partner's reply")
    p_send.add_argument("--timeout", type=float, default=None)

    p_listen = sub.add_parser("listen", parents=[common])
    p_listen.add_argument("--payload-file", default=None, help="JSON file with listen arguments")
    p_listen.add_argument("--room", default=None, help="Room URL or room_id")
    p_listen.add_argument("--role", default=None, choices=ROLE_CHOICES)
    p_listen.add_argument("--no-claim", dest="claim", action="store_false", default=None)
    p_listen.add_argument("--timeout", type=float, default=None)
    p_listen.add_argument(
        "--after-timeout-id",
        type=int,
        default=None,
        help="Resume waiting past an already reported opponent_timeout message ID",
    )

    p_status = sub.add_parser("status", parents=[common])
    p_status.add_argument("room_arg", nargs="?", default=None)
    p_status.add_argument("--room", dest="room_opt", default=None)
    p_status.add_argument("--role", choices=ROLE_CHOICES, default=None, help="Record observed state when --session is set")
    p_status.add_argument("--payload-file", default=None, help="JSON file with status arguments")

    p_msg = sub.add_parser("message", parents=[common])
    p_msg.add_argument("--payload-file", default=None, help="JSON file with operator message arguments")
    p_msg.add_argument("--room", default=None, help="Room URL or room_id")
    p_msg.add_argument("--text", default=None, help="Shared message text for models")
    p_msg.add_argument("--author", default=None, help="Operator display name")
    p_msg.add_argument("--to", choices=["both", "author", "reviewer"], default=None, help="Optional recipient role")
    p_msg.add_argument("--request-id", default=None)

    args = parser.parse_args(argv)
    if args.cmd == "configure":
        args.server = args.cfg_server
        return cmd_configure(args)
    if getattr(args, "sub_server", None):
        args.server = args.sub_server
    if args.cmd == "show-config":
        return cmd_show_config(args)
    if args.cmd == "start":
        return cmd_start(args)
    if args.cmd == "join":
        return cmd_join(args)
    if args.cmd == "progress":
        return cmd_progress(args)
    if args.cmd == "send":
        return cmd_send(args)
    if args.cmd == "listen":
        return cmd_listen(args)
    if args.cmd == "status":
        return cmd_status(args)
    if args.cmd == "message":
        return cmd_message(args)
    return 1


if __name__ == "__main__":
    raise SystemExit(main())
