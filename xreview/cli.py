"""CLI helper for creating Cross-Review rooms, joining by link, updating subtask progress, sending turns, and listening via SSE."""

from __future__ import annotations

import argparse
import hashlib
import json
import os
from pathlib import Path
import re
import shlex
import subprocess
import sys
import tempfile
import time
from typing import Any
from urllib.parse import urlparse
import uuid

from .client import (
    ListenTimeoutError,
    OpponentTimeoutError,
    RemoteAPIError,
    ReviewClient,
    is_project_external_wait_holding,
    is_room_ready_for_role,
)
from .store import ROLE_CHOICES, actionable_balls_for_role, normalize_role

ROOM_URL_PATH_RE = re.compile(r"^/(?:r|api/rooms)/([A-Za-z0-9._-]{2,64})/?$")
PROJECT_URL_PATH_RE = re.compile(r"^/(?:p|api/projects)/([A-Za-z0-9._-]{2,64})/?$")
COMMIT_SHA_RE = re.compile(r"^[0-9a-f]{40}$")
SKILL_REPO_ROOT = Path(__file__).resolve().parent.parent
CLI_AUTOSYNC_RETRY_INTERVAL = 600.0


def _is_git_auto_update_disabled_fast(git_dir: Path) -> bool:
    try:
        cfg_text = (git_dir / "config").read_text(encoding="utf-8", errors="replace")
    except OSError:
        return False
    in_section = False
    disabled = False
    for raw_line in cfg_text.splitlines():
        line = raw_line.strip()
        if not line or line.startswith(("#", ";")):
            continue
        if line.startswith("[") and line.endswith("]"):
            in_section = line[1:-1].strip().lower() == "cross-review"
            continue
        if in_section:
            cleaned = line.split("#", 1)[0].split(";", 1)[0].strip()
            if "=" not in cleaned:
                if cleaned.lower() == "autoupdate":
                    disabled = False
                continue
            key, val = cleaned.split("=", 1)
            if key.strip().lower() == "autoupdate":
                disabled = val.strip().strip('"').lower() in ("false", "0", "no", "off")
    return disabled


def _read_git_head_sha_fast(repo_root: Path) -> str | None:
    git_dir = repo_root / ".git"
    if not git_dir.is_dir():
        return None
    try:
        head_txt = (git_dir / "HEAD").read_text(encoding="utf-8", errors="replace").strip()
    except OSError:
        return None
    if COMMIT_SHA_RE.match(head_txt):
        return head_txt
    if head_txt.startswith("ref: "):
        ref_rel = head_txt[5:].strip()
        try:
            sha = (git_dir / ref_rel).read_text(encoding="utf-8", errors="replace").strip()
            if COMMIT_SHA_RE.match(sha):
                return sha
        except OSError:
            pass
        try:
            packed_txt = (git_dir / "packed-refs").read_text(encoding="utf-8", errors="replace")
            for line in packed_txt.splitlines():
                if not line or line.startswith(("#", "^")):
                    continue
                parts = line.split(" ", 1)
                if len(parts) == 2 and parts[1].strip() == ref_rel and COMMIT_SHA_RE.match(parts[0]):
                    return parts[0]
        except OSError:
            pass
    return None


def _is_site_auto_update_disabled_fast(skill_root: Path) -> bool:
    try:
        cfg = json.loads((skill_root / ".xreview-skill-config.json").read_text(encoding="utf-8", errors="replace"))
    except (OSError, json.JSONDecodeError, ValueError):
        return False
    return bool(isinstance(cfg, dict) and cfg.get("auto_update") is False)


def _sync_site_skill_to_server_hash(
    client: ReviewClient | None,
    server_url: str | None,
    root: Path,
) -> dict[str, Any] | None:
    srv_hash = (client.last_server_skill_hash or "").strip() if client is not None else ""
    if not srv_hash or not server_url:
        return None
    has_journal = (root / ".xreview-update-journal.json").is_file()
    manifest_path = root / ".xreview-skill-manifest.json"
    if (not manifest_path.is_file() and not has_journal) or _is_site_auto_update_disabled_fast(root):
        return None
    local_hash = ""
    if manifest_path.is_file():
        try:
            manifest = json.loads(manifest_path.read_text(encoding="utf-8", errors="replace"))
        except (OSError, json.JSONDecodeError, ValueError):
            if not has_journal:
                return None
            manifest = {}
        local_hash = str(manifest.get("skill_hash") or "").strip() if isinstance(manifest, dict) else ""
    if not has_journal and (not local_hash or local_hash == srv_hash):
        return None
    retry_stamp = root / ".xreview-cli-autosync"
    now = time.time()
    try:
        stamp_parts = retry_stamp.read_text(encoding="utf-8", errors="replace").strip().split()
        if (
            len(stamp_parts) == 2
            and stamp_parts[0] == srv_hash
            and 0 <= now - float(stamp_parts[1]) < CLI_AUTOSYNC_RETRY_INTERVAL
        ):
            return None
    except (OSError, ValueError):
        pass
    updater = root / "scripts" / "update.py"
    if not updater.is_file():
        return None
    cmd = [
        sys.executable,
        "-B",
        str(updater),
        "--force",
        "--server",
        server_url,
        "--server-skill-hash",
        srv_hash,
    ]
    try:
        proc = subprocess.run(
            cmd,
            capture_output=True,
            text=True,
            timeout=12,
            check=False,
        )
        parsed = json.loads((proc.stdout or "").strip())
    except (OSError, subprocess.SubprocessError, json.JSONDecodeError, ValueError):
        try:
            retry_stamp.write_text(f"{srv_hash} {now}\n", encoding="utf-8")
        except OSError:
            pass
        return None
    if isinstance(parsed, dict) and parsed.get("status") == "updated":
        actual_hash = str(parsed.get("skill_hash") or parsed.get("new") or srv_hash)
        actual_srv_ver = parsed.get("server_version") or (
            client.last_server_version if client is not None else None
        )
        return {
            "old": parsed.get("old", local_hash),
            "new": actual_hash,
            "skill_hash": actual_hash,
            "server_version": actual_srv_ver,
            "action": "reread SKILL.md before continuing",
        }
    try:
        retry_stamp.write_text(f"{srv_hash} {now}\n", encoding="utf-8")
    except OSError:
        pass
    return None


def maybe_sync_skill_to_server_version(
    client: ReviewClient | None,
    server_url: str | None = None,
    skill_root: Path | None = None,
) -> dict[str, Any] | None:
    """Best-effort fast-forward of a standalone Git or site-synced skill when the live server deploys an update."""
    try:
        if os.environ.get("XREVIEW_DISABLE_AUTO_UPDATE", "").strip() == "1":
            return None
        root = skill_root or SKILL_REPO_ROOT
        git_dir = root / ".git"
        if not git_dir.exists():
            eff_srv = server_url or (client.base_url if client is not None else None)
            return _sync_site_skill_to_server_hash(client, eff_srv, root)
        srv_ver = (client.last_server_version or "").strip() if client is not None else ""
        if not COMMIT_SHA_RE.match(srv_ver):
            return None
        local_sha = _read_git_head_sha_fast(root)
        if local_sha is None or local_sha == srv_ver:
            return None
        if _is_git_auto_update_disabled_fast(git_dir):
            return None
        try:
            last_srv = (git_dir / "cross-review-last-server-sha").read_text(
                encoding="utf-8",
                errors="replace",
            ).strip()
            if last_srv == srv_ver:
                return None
        except OSError:
            pass
        retry_stamp = git_dir / "cross-review-cli-autosync"
        now = time.time()
        try:
            stamp_parts = retry_stamp.read_text(encoding="utf-8", errors="replace").strip().split()
            if (
                len(stamp_parts) == 2
                and stamp_parts[0] == srv_ver
                and 0 <= now - float(stamp_parts[1]) < CLI_AUTOSYNC_RETRY_INTERVAL
            ):
                return None
        except (OSError, ValueError):
            pass
        updater = root / "scripts" / "update.py"
        if not updater.is_file():
            return None
        cmd = [sys.executable, "-B", str(updater), "--server-version", srv_ver]
        if server_url:
            cmd.extend(["--server", server_url])
        try:
            proc = subprocess.run(
                cmd,
                capture_output=True,
                text=True,
                timeout=10,
                check=False,
            )
            parsed = json.loads((proc.stdout or "").strip())
        except (OSError, subprocess.SubprocessError, json.JSONDecodeError, ValueError):
            try:
                retry_stamp.write_text(f"{srv_ver} {now}\n", encoding="utf-8")
            except OSError:
                pass
            return None
        if isinstance(parsed, dict) and parsed.get("status") == "updated":
            return {
                "old": parsed.get("old", local_sha),
                "new": parsed.get("new"),
                "server_version": srv_ver,
                "action": "reread SKILL.md before continuing",
            }
        try:
            retry_stamp.write_text(f"{srv_ver} {now}\n", encoding="utf-8")
        except OSError:
            pass
        return None
    except Exception:
        return None


def _attach_skill_update_if_any(
    out_payload: dict[str, Any],
    client: ReviewClient | None,
    server_url: str | None = None,
) -> dict[str, Any]:
    try:
        updated_info = maybe_sync_skill_to_server_version(client, server_url=server_url)
    except Exception:
        updated_info = None
    if updated_info is not None:
        out_payload["skill_updated"] = updated_info
    return out_payload

START_PAYLOAD_KEYS = frozenset(
    {
        "server",
        "token_file",
        "session",
        "project",
        "project_id",
        "title",
        "review_title",
        "goal",
        "goal_spec",
        "goal_spec_file",
        "artifacts",
        "artifacts_file",
        "empty_artifacts",
        "roadmap",
        "roadmap_file",
        "outcomes",
        "outcomes_file",
        "steps",
        "steps_file",
        "step_updates",
        "step_updates_file",
        "empty_roadmap",
        "findings",
        "findings_file",
        "base_commit",
        "head_commit",
        "verification",
        "options",
        "question_options",
        "recommendation",
        "current_stage",
        "subtask",
        "done_items",
        "remaining_items",
        "deferred_items",
        "expected_state_version",
        "final_review",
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
        "fresh_request",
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
        "project",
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
        "project",
        "room_id",
        "role",
        "expected_seq",
        "expected_turn_seq",
        "expected_state_version",
        "goal",
        "goal_spec",
        "goal_spec_file",
        "artifacts",
        "artifacts_file",
        "empty_artifacts",
        "roadmap",
        "roadmap_file",
        "outcomes",
        "outcomes_file",
        "steps",
        "steps_file",
        "step_updates",
        "step_updates_file",
        "empty_roadmap",
        "findings",
        "findings_file",
        "subtask",
        "current_stage",
        "done_items",
        "remaining_items",
        "deferred_items",
        "final_review",
        "wait_external",
        "claim",
        "client",
        "request_id",
        "fresh_request",
    }
)
SEND_PAYLOAD_KEYS = frozenset(
    {
        "server",
        "token_file",
        "session",
        "room",
        "project",
        "room_id",
        "role",
        "expected_seq",
        "expected_turn_seq",
        "expected_state_version",
        "seen_operator_msg",
        "seen_operator_msg_id",
        "goal",
        "goal_spec",
        "goal_spec_file",
        "artifacts",
        "artifacts_file",
        "empty_artifacts",
        "verified_artifact_keys",
        "roadmap",
        "roadmap_file",
        "outcomes",
        "outcomes_file",
        "steps",
        "steps_file",
        "step_updates",
        "step_updates_file",
        "empty_roadmap",
        "findings",
        "findings_file",
        "base_commit",
        "head_commit",
        "reviewed_commit",
        "verification",
        "options",
        "question_options",
        "recommendation",
        "subtask",
        "current_stage",
        "done_items",
        "remaining_items",
        "deferred_items",
        "final_review",
        "summary",
        "summary_primary",
        "next",
        "summary_next",
        "action",
        "client",
        "details",
        "details_file",
        "request_id",
        "fresh_request",
        "claim",
        "listen",
        "timeout",
    }
)
LISTEN_PAYLOAD_KEYS = frozenset(
    {
        "server",
        "token_file",
        "session",
        "room",
        "project",
        "room_id",
        "role",
        "claim",
        "timeout",
        "after_timeout_id",
    }
)
STATUS_PAYLOAD_KEYS = frozenset({"server", "token_file", "session", "room", "project", "role"})
MESSAGE_PAYLOAD_KEYS = frozenset(
    {
        "server",
        "token_file",
        "room",
        "project",
        "text",
        "author",
        "author_name",
        "to",
        "target_role",
        "request_id",
        "fresh_request",
    }
)
PAUSE_PAYLOAD_KEYS = frozenset({"server", "token_file", "project", "room", "reason"})
RESUME_PAYLOAD_KEYS = frozenset({"server", "token_file", "project", "room"})
SYNC_SKILL_PAYLOAD_KEYS = frozenset({"server", "bootstrap"})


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
    r_match = ROOM_URL_PATH_RE.match(raw)
    if r_match:
        return resolve_server_url(explicit_server, config_dir), r_match.group(1)
    return resolve_server_url(explicit_server, config_dir), raw


def parse_any_target(
    target: str,
    explicit_server: str | None = None,
    config_dir: Path | None = None,
    default_kind: str = "room",
) -> tuple[str, str, str]:
    """Parse `/r/<room_id>`, `/p/<project_id>`, or a bare ID into `(server_url, kind, id)`."""
    raw = target.strip()
    if raw.startswith(("http://", "https://")):
        parsed = urlparse(raw)
        if not parsed.netloc:
            raise ValueError(f"invalid target URL: {target!r}")
        url_server = f"{parsed.scheme}://{parsed.netloc}"
        server_url = (
            explicit_server.strip().rstrip("/")
            if (explicit_server and explicit_server.strip())
            else url_server
        )
        r_match = ROOM_URL_PATH_RE.match(parsed.path)
        if r_match:
            return server_url, "room", r_match.group(1)
        p_match = PROJECT_URL_PATH_RE.match(parsed.path)
        if p_match:
            return server_url, "project", p_match.group(1)
        raise ValueError(
            f"expected URL ending with /r/<room_id> or /p/<project_id>: {target!r}"
        )
    r_rel = ROOM_URL_PATH_RE.match(raw)
    if r_rel:
        return resolve_server_url(explicit_server, config_dir), "room", r_rel.group(1)
    p_rel = PROJECT_URL_PATH_RE.match(raw)
    if p_rel:
        return resolve_server_url(explicit_server, config_dir), "project", p_rel.group(1)
    return resolve_server_url(explicit_server, config_dir), default_kind, raw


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
    fresh_request: bool = False,
) -> tuple[str, Path | None, bool]:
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

    op = str(intent.get("op", ""))
    if fresh_request:
        for kind, cand_path, _ in candidate_records:
            if kind == "current" or _is_legacy_pending_unambiguous(
                state_dir=state_dir,
                op=op,
                session_id=session_id,
                server_url=server_url,
                room_id=room_id,
                canonical_role=canonical_role,
            ):
                clear_durable_request_id(cand_path)
        clear_durable_request_id(journal_path)
        candidate_records.clear()

    if explicit_request_id:
        for _, cand_path, cand_req_id in candidate_records:
            if cand_req_id == explicit_request_id:
                return explicit_request_id, cand_path, True
        return explicit_request_id, None, False

    for kind, cand_path, cand_req_id in candidate_records:
        if kind == "current":
            return cand_req_id, cand_path, True
        if _is_legacy_pending_unambiguous(
            state_dir=state_dir,
            op=op,
            session_id=session_id,
            server_url=server_url,
            room_id=room_id,
            canonical_role=canonical_role,
        ):
            return cand_req_id, cand_path, True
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
    return req_id, journal_path, False


def _should_clear_journal_on_remote_error(exc: RemoteAPIError, reused_existing: bool) -> bool:
    # A rejection on a retry says nothing about whether an earlier attempt already committed:
    # never discard a previously issued pending request_id until a receipt is printed or --fresh-request is passed.
    if reused_existing:
        return False
    if bool(getattr(exc, "after_mutation", False)):
        return False
    if exc.code == "idempotency_key_mismatch":
        return False
    if bool(getattr(exc, "before_mutation", False)):
        return True
    if exc.status == 408:
        return False
    if 400 <= exc.status < 500:
        return True
    return False


def _handle_journal_on_remote_error(
    exc: RemoteAPIError,
    journal_path: Path | None,
    reused_existing: bool,
    server_url: str,
) -> None:
    if _should_clear_journal_on_remote_error(exc, reused_existing):
        clear_durable_request_id(journal_path)
        return
    if journal_path is not None and exc.code == "idempotency_key_mismatch":
        proj_m = re.search(r"existing project_id=([A-Za-z0-9._-]+)", exc.message)
        room_m = re.search(r"existing room_id=([A-Za-z0-9._-]+)", exc.message)
        if proj_m:
            status_cmd = f"status {server_url}/p/{proj_m.group(1)}"
        elif room_m:
            status_cmd = f"status {server_url}/r/{room_m.group(1)}"
        else:
            status_cmd = f"status --server {server_url}"
        hint = (
            f"; kept pending request_id journal at {journal_path} to prevent duplicates — "
            f"inspect the existing object via '{status_cmd}', "
            "or pass --fresh-request ('\"fresh_request\": true') to start a new operation"
        )
        if hint not in str(exc):
            new_err = RemoteAPIError(exc.status, exc.code, f"{exc.message}{hint}")
            raise new_err from exc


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


def _pick_opt_bool_nullable(
    cli_val: bool | None,
    payload: dict[str, Any],
    key: str,
) -> bool | None:
    if cli_val is not None:
        return bool(cli_val)
    if key in payload and payload[key] is not None:
        val = payload[key]
        if not isinstance(val, bool):
            raise ValueError(f"payload field {key!r} must be a boolean")
        return val
    return None


def _pick_opt_str_list(
    cli_items: list[str] | None,
    cli_empty: bool,
    payload: dict[str, Any],
    key: str,
) -> list[str] | None:
    if cli_empty:
        return []
    if cli_items:
        return list(cli_items)
    if key in payload and payload[key] is not None:
        val = payload[key]
        if not isinstance(val, list) or any(not isinstance(x, str) for x in val):
            raise ValueError(f"payload field {key!r} must be a list of strings")
        return list(val)
    return None


def _pick_opt_deferred_list(
    cli_items: list[str] | None,
    cli_empty: bool,
    payload: dict[str, Any],
    key: str = "deferred_items",
) -> list[dict[str, str]] | None:
    if cli_empty:
        return []
    if cli_items:
        parsed_cli: list[dict[str, str]] = []
        for entry in cli_items:
            if "::" not in entry:
                raise ValueError(
                    f"--deferred-item must have format 'task::reason', got {entry!r}"
                )
            item_part, reason_part = entry.split("::", 1)
            parsed_cli.append({"item": item_part.strip(), "reason": reason_part.strip()})
        return parsed_cli
    if key in payload and payload[key] is not None:
        val = payload[key]
        if not isinstance(val, list):
            raise ValueError(f"payload field {key!r} must be a list of {{item, reason}} objects")
        parsed_pl: list[dict[str, str]] = []
        for idx, entry in enumerate(val):
            if (
                not isinstance(entry, dict)
                or not isinstance(entry.get("item"), str)
                or not isinstance(entry.get("reason"), str)
            ):
                raise ValueError(
                    f"payload field {key}[{idx}] must be an object with string 'item' and 'reason'"
                )
            parsed_pl.append({"item": entry["item"], "reason": entry["reason"]})
        return parsed_pl
    return None


def _pick_opt_goal_spec(
    cli_text: str | None,
    cli_file: str | None,
    payload: dict[str, Any],
) -> str | None:
    if cli_text is not None:
        return cli_text
    if cli_file:
        return Path(cli_file).expanduser().read_text(encoding="utf-8")
    if "goal_spec" in payload and payload["goal_spec"] is not None:
        val = payload["goal_spec"]
        if not isinstance(val, str):
            raise ValueError("payload field 'goal_spec' must be a string")
        return val
    if "goal_spec_file" in payload and payload["goal_spec_file"] is not None:
        fval = payload["goal_spec_file"]
        if not isinstance(fval, str) or not fval.strip():
            raise ValueError("payload field 'goal_spec_file' must be a file path string")
        return Path(fval).expanduser().read_text(encoding="utf-8")
    return None


def _pick_opt_artifacts_list(
    cli_file: str | None,
    cli_empty: bool,
    payload: dict[str, Any],
) -> list[dict[str, Any]] | None:
    if cli_empty or payload.get("empty_artifacts") is True:
        return []
    raw_val: Any = None
    source_label = "artifacts"
    if cli_file:
        source_label = f"--artifacts-file {cli_file!r}"
        try:
            raw_val = json.loads(Path(cli_file).expanduser().read_text(encoding="utf-8"))
        except json.JSONDecodeError as exc:
            raise ValueError(f"invalid JSON in {source_label}: {exc}") from exc
    elif "artifacts" in payload and payload["artifacts"] is not None:
        raw_val = payload["artifacts"]
    elif "artifacts_file" in payload and payload["artifacts_file"] is not None:
        fval = payload["artifacts_file"]
        if not isinstance(fval, str) or not fval.strip():
            raise ValueError("payload field 'artifacts_file' must be a file path string")
        source_label = f"artifacts_file {fval!r}"
        try:
            raw_val = json.loads(Path(fval).expanduser().read_text(encoding="utf-8"))
        except json.JSONDecodeError as exc:
            raise ValueError(f"invalid JSON in {source_label}: {exc}") from exc
    else:
        return None

    if not isinstance(raw_val, list) or any(not isinstance(item, dict) for item in raw_val):
        raise ValueError(f"{source_label} must be a JSON array of artifact objects")
    return [dict(item) for item in raw_val]


def _parse_step_status_flag(raw: str) -> dict[str, Any]:
    if "=" not in raw:
        raise ValueError(
            f"--step-status must have format 'key=(planned|in_progress)', got {raw!r}"
        )
    key_part, st_part = raw.split("=", 1)
    key = key_part.strip()
    st = st_part.strip()
    if not key or not st:
        raise ValueError(
            f"--step-status requires non-empty key and status, got {raw!r}"
        )
    if st == "done":
        raise ValueError(
            f"use --step-done '{key}::<evidence>' when marking step {key!r} as 'done'"
        )
    if st == "deferred":
        raise ValueError(
            f"use --step-defer '{key}::<reason>' when marking step {key!r} as 'deferred'"
        )
    if st not in ("planned", "in_progress"):
        raise ValueError(
            f"--step-status status must be 'planned' or 'in_progress' "
            f"(use --step-done / --step-defer for done/deferred), got {st!r}"
        )
    return {"key": key, "status": st}


def _parse_step_done_flag(raw: str) -> dict[str, Any]:
    if "::" not in raw:
        raise ValueError(f"--step-done must have format 'key::evidence', got {raw!r}")
    key_part, ev_part = raw.split("::", 1)
    key = key_part.strip()
    ev = ev_part.strip()
    if not key or not ev:
        raise ValueError(f"--step-done requires non-empty key and evidence, got {raw!r}")
    return {"key": key, "status": "done", "evidence": ev}


def _parse_step_defer_flag(raw: str) -> dict[str, Any]:
    if "::" not in raw:
        raise ValueError(f"--step-defer must have format 'key::reason', got {raw!r}")
    key_part, reason_part = raw.split("::", 1)
    key = key_part.strip()
    reason = reason_part.strip()
    if not key or not reason:
        raise ValueError(f"--step-defer requires non-empty key and reason, got {raw!r}")
    return {"key": key, "status": "deferred", "defer_reason": reason}


def _unwrap_single_cli_file_arg(raw_arg: Any, flag_name: str) -> str | None:
    if isinstance(raw_arg, list):
        if len(raw_arg) > 1:
            raise ValueError(f"{flag_name} cannot be specified more than once")
        return raw_arg[0] if raw_arg else None
    return raw_arg


def _load_json_dict_list(file_path: str, source_label: str, item_noun: str) -> list[dict[str, Any]]:
    if not isinstance(file_path, str) or not file_path.strip():
        raise ValueError(f"{source_label} must be a non-empty file path")
    try:
        parsed = json.loads(Path(file_path).expanduser().read_text(encoding="utf-8"))
    except json.JSONDecodeError as exc:
        raise ValueError(f"invalid JSON in {source_label}: {exc}") from exc
    if not isinstance(parsed, list) or any(not isinstance(x, dict) for x in parsed):
        raise ValueError(f"{source_label} must be a JSON array of {item_noun} objects")
    return [dict(x) for x in parsed]


def _pick_opt_roadmap_fields(
    args: argparse.Namespace,
    payload: dict[str, Any],
) -> tuple[
    list[dict[str, Any]] | None,
    list[dict[str, Any]] | None,
    list[dict[str, Any]] | None,
    bool,
]:
    cli_empty = bool(getattr(args, "empty_roadmap", False))
    pl_empty_raw = payload.get("empty_roadmap")
    if pl_empty_raw is not None and not isinstance(pl_empty_raw, bool):
        raise ValueError("payload field 'empty_roadmap' must be a boolean")
    empty_roadmap = cli_empty or (pl_empty_raw is True)

    cli_rm_file = _unwrap_single_cli_file_arg(getattr(args, "roadmap_file", None), "--roadmap-file")
    cli_out_file = _unwrap_single_cli_file_arg(getattr(args, "outcomes_file", None), "--outcomes-file")
    cli_steps_file = _unwrap_single_cli_file_arg(getattr(args, "steps_file", None), "--steps-file")
    cli_sup_file = _unwrap_single_cli_file_arg(
        getattr(args, "step_updates_file", None), "--step-updates-file"
    )

    rm_sources: list[str] = []
    if cli_rm_file is not None:
        rm_sources.append("--roadmap-file")
    if "roadmap" in payload and payload["roadmap"] is not None:
        rm_sources.append("payload 'roadmap'")
    if "roadmap_file" in payload and payload["roadmap_file"] is not None:
        rm_sources.append("payload 'roadmap_file'")
    if len(rm_sources) > 1:
        raise ValueError(
            f"conflicting roadmap sources ({', '.join(rm_sources)}); "
            "specify at most one of --roadmap-file, 'roadmap', or 'roadmap_file'"
        )

    out_sources = list(rm_sources)
    if cli_out_file is not None:
        out_sources.append("--outcomes-file")
    if "outcomes" in payload and payload["outcomes"] is not None:
        out_sources.append("payload 'outcomes'")
    if "outcomes_file" in payload and payload["outcomes_file"] is not None:
        out_sources.append("payload 'outcomes_file'")
    if len(out_sources) > 1:
        raise ValueError(
            f"conflicting outcomes sources ({', '.join(out_sources)}); "
            "specify at most one source for outcomes"
        )

    steps_sources = list(rm_sources)
    if cli_steps_file is not None:
        steps_sources.append("--steps-file")
    if "steps" in payload and payload["steps"] is not None:
        steps_sources.append("payload 'steps'")
    if "steps_file" in payload and payload["steps_file"] is not None:
        steps_sources.append("payload 'steps_file'")
    if len(steps_sources) > 1:
        raise ValueError(
            f"conflicting steps sources ({', '.join(steps_sources)}); "
            "specify at most one source for steps"
        )

    outcomes: list[dict[str, Any]] | None = None
    steps: list[dict[str, Any]] | None = None
    if rm_sources:
        rm_obj: Any
        rm_label: str
        if cli_rm_file is not None:
            if not isinstance(cli_rm_file, str) or not cli_rm_file.strip():
                raise ValueError("--roadmap-file must be a non-empty file path")
            rm_label = f"--roadmap-file {cli_rm_file!r}"
            try:
                rm_obj = json.loads(Path(cli_rm_file).expanduser().read_text(encoding="utf-8"))
            except json.JSONDecodeError as exc:
                raise ValueError(f"invalid JSON in {rm_label}: {exc}") from exc
        elif "roadmap" in payload and payload["roadmap"] is not None:
            rm_label = "payload 'roadmap'"
            rm_obj = payload["roadmap"]
        else:
            fval = payload["roadmap_file"]
            if not isinstance(fval, str) or not fval.strip():
                raise ValueError("payload field 'roadmap_file' must be a file path string")
            rm_label = f"roadmap_file {fval!r}"
            try:
                rm_obj = json.loads(Path(fval).expanduser().read_text(encoding="utf-8"))
            except json.JSONDecodeError as exc:
                raise ValueError(f"invalid JSON in {rm_label}: {exc}") from exc

        if not isinstance(rm_obj, dict):
            raise ValueError(f"{rm_label} must be a JSON object with 'outcomes' and 'steps'")
        unknown_rm = sorted(set(rm_obj.keys()) - {"outcomes", "steps"})
        if unknown_rm:
            raise ValueError(f"unknown field(s) in {rm_label}: {', '.join(unknown_rm)}")
        raw_out = rm_obj.get("outcomes")
        raw_st = rm_obj.get("steps")
        if not isinstance(raw_out, list) or any(not isinstance(x, dict) for x in raw_out):
            raise ValueError(f"{rm_label} 'outcomes' must be a JSON array of outcome objects")
        if not isinstance(raw_st, list) or any(not isinstance(x, dict) for x in raw_st):
            raise ValueError(f"{rm_label} 'steps' must be a JSON array of step objects")
        outcomes = [dict(x) for x in raw_out]
        steps = [dict(x) for x in raw_st]
    else:
        if cli_out_file is not None:
            outcomes = _load_json_dict_list(
                cli_out_file, f"--outcomes-file {cli_out_file!r}", "outcome"
            )
        elif "outcomes" in payload and payload["outcomes"] is not None:
            raw_o = payload["outcomes"]
            if not isinstance(raw_o, list) or any(not isinstance(x, dict) for x in raw_o):
                raise ValueError("outcomes must be a JSON array of outcome objects")
            outcomes = [dict(x) for x in raw_o]
        elif "outcomes_file" in payload and payload["outcomes_file"] is not None:
            fo = payload["outcomes_file"]
            outcomes = _load_json_dict_list(fo, f"outcomes_file {fo!r}", "outcome")

        if cli_steps_file is not None:
            steps = _load_json_dict_list(
                cli_steps_file, f"--steps-file {cli_steps_file!r}", "step"
            )
        elif "steps" in payload and payload["steps"] is not None:
            raw_s = payload["steps"]
            if not isinstance(raw_s, list) or any(not isinstance(x, dict) for x in raw_s):
                raise ValueError("steps must be a JSON array of step objects")
            steps = [dict(x) for x in raw_s]
        elif "steps_file" in payload and payload["steps_file"] is not None:
            fs = payload["steps_file"]
            steps = _load_json_dict_list(fs, f"steps_file {fs!r}", "step")

    sup_sources: list[str] = []
    if cli_sup_file is not None:
        sup_sources.append("--step-updates-file")
    if "step_updates" in payload and payload["step_updates"] is not None:
        sup_sources.append("payload 'step_updates'")
    if "step_updates_file" in payload and payload["step_updates_file"] is not None:
        sup_sources.append("payload 'step_updates_file'")
    if len(sup_sources) > 1:
        raise ValueError(
            f"conflicting step_updates sources ({', '.join(sup_sources)}); "
            "specify at most one of --step-updates-file, 'step_updates', or 'step_updates_file'"
        )

    sup_items: list[dict[str, Any]] = []
    has_sup = False
    if cli_sup_file is not None:
        has_sup = True
        sup_items.extend(
            _load_json_dict_list(
                cli_sup_file, f"--step-updates-file {cli_sup_file!r}", "step patch"
            )
        )
    elif "step_updates" in payload and payload["step_updates"] is not None:
        has_sup = True
        raw_su = payload["step_updates"]
        if not isinstance(raw_su, list) or any(not isinstance(x, dict) for x in raw_su):
            raise ValueError("step_updates must be a JSON array of step patch objects")
        sup_items.extend(dict(x) for x in raw_su)
    elif "step_updates_file" in payload and payload["step_updates_file"] is not None:
        has_sup = True
        fsu = payload["step_updates_file"]
        sup_items.extend(_load_json_dict_list(fsu, f"step_updates_file {fsu!r}", "step patch"))

    for raw_ss in getattr(args, "step_statuses", None) or []:
        has_sup = True
        sup_items.append(_parse_step_status_flag(raw_ss))
    for raw_sd in getattr(args, "done_steps", None) or []:
        has_sup = True
        sup_items.append(_parse_step_done_flag(raw_sd))
    for raw_sdf in getattr(args, "deferred_steps", None) or []:
        has_sup = True
        sup_items.append(_parse_step_defer_flag(raw_sdf))

    step_updates: list[dict[str, Any]] | None = None
    if has_sup:
        seen_sup: set[str] = set()
        for item in sup_items:
            k = str(item.get("key") or "").strip()
            if k:
                if k in seen_sup:
                    raise ValueError(f"duplicate step key in step_updates: {k!r}")
                seen_sup.add(k)
        step_updates = sup_items

    if steps is not None and step_updates is not None:
        raise ValueError(
            "cannot combine full steps/roadmap replacement with incremental step_updates "
            "(--step-status / --step-done / --step-defer)"
        )
    if empty_roadmap and (outcomes is not None or steps is not None or step_updates is not None):
        raise ValueError(
            "cannot combine --empty-roadmap (empty_roadmap=true) with outcomes, steps, or step_updates"
        )
    return outcomes, steps, step_updates, empty_roadmap


def _parse_open_finding_flag(raw: str) -> dict[str, Any]:
    if "::" not in raw:
        raise ValueError(
            f"--finding must have format 'key::title' or 'key::(blocking|non_blocking)::title', got {raw!r}"
        )
    key_part, rest = raw.split("::", 1)
    key = key_part.strip()
    severity = "blocking"
    title = rest.strip()
    if "::" in rest:
        maybe_sev, after_sev = rest.split("::", 1)
        if maybe_sev.strip() in ("blocking", "non_blocking"):
            severity = maybe_sev.strip()
            title = after_sev.strip()
    if not key or not title:
        raise ValueError(
            f"--finding requires non-empty key and title, got {raw!r}"
        )
    return {"key": key, "severity": severity, "title": title, "status": "open"}


def _parse_key_and_required_note_flag(raw: str, flag_name: str, status: str) -> dict[str, Any]:
    if "::" not in raw:
        raise ValueError(f"{flag_name} must have format 'key::resolution', got {raw!r}")
    key_part, note_part = raw.split("::", 1)
    key = key_part.strip()
    note = note_part.strip()
    if not key or not note:
        raise ValueError(f"{flag_name} requires non-empty key and resolution, got {raw!r}")
    return {"key": key, "status": status, "resolution": note}


def _parse_key_and_optional_note_flag(raw: str, flag_name: str, status: str) -> dict[str, Any]:
    if "::" in raw:
        key_part, note_part = raw.split("::", 1)
        key = key_part.strip()
        note = note_part.strip()
        if not key:
            raise ValueError(f"{flag_name} requires a non-empty key, got {raw!r}")
        item: dict[str, Any] = {"key": key, "status": status}
        if note:
            item["resolution"] = note
        return item
    key = raw.strip()
    if not key:
        raise ValueError(f"{flag_name} requires a non-empty key, got {raw!r}")
    return {"key": key, "status": status}


def _pick_opt_findings_patch(
    args: argparse.Namespace,
    payload: dict[str, Any],
) -> list[dict[str, Any]] | None:
    items: list[dict[str, Any]] = []
    has_any = False

    raw_cli_file = getattr(args, "findings_file", None)
    cli_file: str | None = None
    if isinstance(raw_cli_file, list):
        if len(raw_cli_file) > 1:
            raise ValueError(
                "--findings-file cannot be specified more than once; "
                "combine findings in one JSON file or add individual items with --finding"
            )
        cli_file = raw_cli_file[0] if raw_cli_file else None
    elif raw_cli_file is not None:
        cli_file = raw_cli_file

    has_cli_file = cli_file is not None
    has_payload_list = "findings" in payload and payload["findings"] is not None
    has_payload_file = "findings_file" in payload and payload["findings_file"] is not None
    list_sources: list[str] = []
    if has_cli_file:
        list_sources.append("--findings-file")
    if has_payload_list:
        list_sources.append("payload 'findings'")
    if has_payload_file:
        list_sources.append("payload 'findings_file'")
    if len(list_sources) > 1:
        raise ValueError(
            f"conflicting findings sources ({', '.join(list_sources)}); "
            "specify at most one of --findings-file, 'findings', or 'findings_file'"
        )

    if has_cli_file:
        has_any = True
        if not isinstance(cli_file, str) or not cli_file.strip():
            raise ValueError("--findings-file must be a non-empty file path")
        source_label = f"--findings-file {cli_file!r}"
        try:
            parsed = json.loads(Path(cli_file).expanduser().read_text(encoding="utf-8"))
        except json.JSONDecodeError as exc:
            raise ValueError(f"invalid JSON in {source_label}: {exc}") from exc
        if not isinstance(parsed, list) or any(not isinstance(x, dict) for x in parsed):
            raise ValueError(f"{source_label} must be a JSON array of finding objects")
        items.extend(dict(x) for x in parsed)
    elif has_payload_list:
        has_any = True
        raw_val = payload["findings"]
        if not isinstance(raw_val, list) or any(not isinstance(x, dict) for x in raw_val):
            raise ValueError("findings must be a JSON array of finding objects")
        items.extend(dict(x) for x in raw_val)
    elif has_payload_file:
        has_any = True
        fval = payload["findings_file"]
        if not isinstance(fval, str) or not fval.strip():
            raise ValueError("payload field 'findings_file' must be a file path string")
        source_label = f"findings_file {fval!r}"
        try:
            parsed = json.loads(Path(fval).expanduser().read_text(encoding="utf-8"))
        except json.JSONDecodeError as exc:
            raise ValueError(f"invalid JSON in {source_label}: {exc}") from exc
        if not isinstance(parsed, list) or any(not isinstance(x, dict) for x in parsed):
            raise ValueError(f"{source_label} must be a JSON array of finding objects")
        items.extend(dict(x) for x in parsed)

    for raw_open in getattr(args, "open_findings", None) or []:
        has_any = True
        items.append(_parse_open_finding_flag(raw_open))
    for raw_addr in getattr(args, "addressed_findings", None) or []:
        has_any = True
        items.append(_parse_key_and_required_note_flag(raw_addr, "--address-finding", "addressed"))
    for raw_ver in getattr(args, "verified_findings", None) or []:
        has_any = True
        items.append(_parse_key_and_optional_note_flag(raw_ver, "--verify-finding", "verified"))
    for raw_reopen in getattr(args, "reopened_findings", None) or []:
        has_any = True
        items.append(_parse_key_and_optional_note_flag(raw_reopen, "--reopen-finding", "open"))
    for raw_dis in getattr(args, "dismissed_findings", None) or []:
        has_any = True
        items.append(_parse_key_and_required_note_flag(raw_dis, "--dismiss-finding", "dismissed"))

    if not has_any:
        return None
    seen: set[str] = set()
    for entry in items:
        k = str(entry.get("key") or "").strip()
        if k:
            if k in seen:
                raise ValueError(f"duplicate finding key in findings patch: {k!r}")
            seen.add(k)
    return items


def _pick_target_and_default_kind(
    cli_room: str | None,
    cli_project: str | None,
    payload: dict[str, Any],
    flag_label: str | None = None,
) -> tuple[str | None, str]:
    if cli_project is not None and cli_project.strip():
        return cli_project, "project"
    if cli_room is not None and cli_room.strip():
        return cli_room, "room"
    if "project" in payload and payload["project"] is not None:
        val = payload["project"]
        if not isinstance(val, str) or not val.strip():
            raise ValueError("payload field 'project' must be a non-empty string")
        return val, "project"
    if "room" in payload and payload["room"] is not None:
        val = payload["room"]
        if not isinstance(val, str) or not val.strip():
            raise ValueError("payload field 'room' must be a non-empty string")
        return val, "room"
    if flag_label is not None:
        raise ValueError(f"{flag_label} is required (via CLI flag or --payload-file)")
    return None, "room"


def _strip_empty_turn_version_fields(turn: dict[str, Any]) -> dict[str, Any]:
    return {
        k: v
        for k, v in turn.items()
        if not (
            k
            in (
                "base_commit",
                "head_commit",
                "reviewed_commit",
                "verification",
                "options",
                "recommendation",
            )
            and not v
        )
    }


def _pick_opt_question_fields(
    args: argparse.Namespace,
    payload: dict[str, Any],
) -> tuple[list[str] | None, str | None]:
    cli_opts = getattr(args, "options", None)
    has_pf_opts = "options" in payload and payload.get("options") is not None
    has_pf_qopts = "question_options" in payload and payload.get("question_options") is not None
    if has_pf_opts and has_pf_qopts and payload["options"] != payload["question_options"]:
        raise ValueError("conflicting 'options' and 'question_options' in payload")
    pf_opts_raw = payload.get("options") if has_pf_opts else (payload.get("question_options") if has_pf_qopts else None)
    if cli_opts is not None and pf_opts_raw is not None:
        raise ValueError("cannot combine --option CLI flags with payload 'options'")
    options_out: list[str] | None = None
    if cli_opts is not None:
        options_out = [str(item) for item in cli_opts]
    elif pf_opts_raw is not None:
        if not isinstance(pf_opts_raw, list) or any(not isinstance(x, str) for x in pf_opts_raw):
            raise ValueError("payload field 'options' must be a list of strings")
        options_out = [str(item) for item in pf_opts_raw]

    recommendation_out = _pick_opt_str(
        getattr(args, "recommendation", None),
        payload,
        ("recommendation",),
    )
    return options_out, recommendation_out


_COMPACT_ROOM_OMIT_KEYS = frozenset(
    {
        "turns",
        "operator_messages",
        "map_snapshot",
        "findings",
        "stall_threshold_sec",
        "pickup_timeout_sec",
        "server_now",
        "silence_episode_anchor",
        "cli_author_connected",
        "cli_reviewer_connected",
        "ball_claimed_at",
        "ball_activity_at",
    }
)


def _strip_unused_room_pause_fields(out: dict[str, Any]) -> None:
    if not out.get("operator_answered"):
        out.pop("operator_answer_msg_id", None)
        out.pop("operator_answer_at", None)
        if out.get("ball") not in ("operator_dev", "operator_rev"):
            out.pop("operator_answered", None)
    if not out.get("opponent_timed_out"):
        out.pop("timeout_kind", None)
        out.pop("timeout_waiting_role", None)
        out.pop("timeout_message_id", None)
        out.pop("timeout_message", None)
        out.pop("opponent_timed_out", None)


def _compact_room_summary(room: Any) -> dict[str, Any] | None:
    if not isinstance(room, dict):
        return None
    out = {k: v for k, v in room.items() if k not in _COMPACT_ROOM_OMIT_KEYS}
    _strip_unused_room_pause_fields(out)
    fs = out.get("findings_summary")
    if isinstance(fs, dict) and not int(fs.get("total") or 0):
        out.pop("findings_summary", None)
    vb = out.get("version_binding")
    if isinstance(vb, dict) and not vb.get("has_version_info"):
        out.pop("version_binding", None)
    lt = out.get("latest_turn")
    if isinstance(lt, dict):
        lt_slim = _strip_empty_turn_version_fields(
            {k: v for k, v in lt.items() if k != "details"}
        )
        if "details" in lt:
            lt_slim["has_details"] = bool(lt.get("details"))
        out["latest_turn"] = lt_slim
    return out


def _compact_primary_room(room: dict[str, Any]) -> dict[str, Any]:
    if not room.get("project_id"):
        return room
    out = {
        k: v
        for k, v in room.items()
        if k
        not in (
            "stall_threshold_sec",
            "pickup_timeout_sec",
            "server_now",
            "silence_episode_anchor",
            "cli_author_connected",
            "cli_reviewer_connected",
        )
    }
    _strip_unused_room_pause_fields(out)
    fs = out.get("findings_summary")
    if isinstance(fs, dict) and not int(fs.get("total") or 0):
        out.pop("findings_summary", None)
    vb = out.get("version_binding")
    if isinstance(vb, dict) and not vb.get("has_version_info"):
        out.pop("version_binding", None)
    lt = out.get("latest_turn")
    if isinstance(lt, dict):
        out["latest_turn"] = _strip_empty_turn_version_fields(lt)
    turns = out.get("turns")
    if isinstance(turns, list):
        slim_turns: list[dict[str, Any]] = []
        for t in turns:
            if isinstance(t, dict):
                t_base = {k: v for k, v in t.items() if k != "details"}
                if "details" in t:
                    t_base["has_details"] = bool(t.get("details"))
                slim_turns.append(_strip_empty_turn_version_fields(t_base))
            else:
                slim_turns.append(t)
        out["turns"] = slim_turns
    return out


def _compact_project_view(project: dict[str, Any]) -> dict[str, Any]:
    out = {
        k: v
        for k, v in project.items()
        if k
        not in (
            "stall_threshold_sec",
            "pickup_timeout_sec",
            "server_now",
            "silence_episode_anchor",
            "cli_author_connected",
            "cli_reviewer_connected",
            "dev_state_updated_at",
            "last_model_activity_at",
            "dev_wait_after_op_msg_id",
        )
    }
    if not out.get("external_wait_answered"):
        out.pop("external_wait_answer_at", None)
        if out.get("dev_work_state") != "waiting_external":
            out.pop("external_wait_answered", None)
    if not out.get("operator_paused"):
        out.pop("pause_reason", None)
        out.pop("paused_at", None)
    if out.get("status") != "completed":
        out.pop("completed_by", None)
        out.pop("approved_by_reviewer", None)
        out.pop("completion_summary", None)
        out.pop("completed_at", None)
    out["active_room"] = _compact_room_summary(project.get("active_room"))
    out["latest_room"] = _compact_room_summary(project.get("latest_room"))
    if isinstance(project.get("reviews"), list):
        out["reviews"] = [
            s for r in project["reviews"] if (s := _compact_room_summary(r)) is not None
        ]
    if isinstance(project.get("artifacts"), list):
        slim_arts: list[dict[str, Any]] = []
        for art in project["artifacts"]:
            if isinstance(art, dict):
                a_slim = {
                    k: v
                    for k, v in art.items()
                    if k not in ("content", "content_sha256")
                }
                a_slim["has_content"] = bool(art.get("has_content") or art.get("content"))
                slim_arts.append(a_slim)
        out["artifacts"] = slim_arts
    return out


def _project_view_fields(
    server_url: str,
    project: dict[str, Any],
    explicit_room: dict[str, Any] | None = None,
    *,
    compact: bool = True,
) -> dict[str, Any]:
    project_id = str(project["project_id"])
    proj_out = _compact_project_view(project) if compact else project
    fields: dict[str, Any] = {
        "project_id": project_id,
        "project_url": f"{server_url}/p/{project_id}",
        "state_version": project["state_version"],
        "phase": project["phase"],
        "activity_state": project.get("activity_state"),
        "ball_holder": project.get("ball_holder"),
        "operator_paused": bool(project.get("operator_paused", False)),
        "project": proj_out,
        "active_room": proj_out.get("active_room"),
        "latest_room": proj_out.get("latest_room"),
    }
    raw_room = explicit_room if isinstance(explicit_room, dict) else project.get("active_room")
    if isinstance(raw_room, dict):
        rid = str(raw_room["room_id"])
        fields["room_id"] = rid
        fields["room_url"] = f"{server_url}/r/{rid}"
        fields["room"] = _compact_primary_room(raw_room) if compact else raw_room
    return fields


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


def _resolve_xreview_hint_bin() -> str:
    candidate = SKILL_REPO_ROOT / "bin" / "xreview"
    if candidate.is_file():
        return shlex.quote(str(candidate.resolve()))
    return "bin/xreview"


def _print_listen_timeout(
    target_url: str,
    role: str,
    exc: ListenTimeoutError,
    server_url: str | None = None,
    is_project: bool = False,
    client: ReviewClient | None = None,
) -> int:
    payload: dict[str, Any] = {
        "event": "listen_timeout",
        "role": role,
    }
    if is_project:
        payload["project_url"] = target_url
    else:
        payload["room_url"] = target_url
    if exc.project is not None and server_url:
        payload["project_url"] = f"{server_url}/p/{exc.project['project_id']}"
        payload["phase"] = exc.project.get("phase")
        payload["state_version"] = exc.project.get("state_version")
    if exc.room is not None:
        if server_url and "room_url" not in payload:
            payload["room_url"] = f"{server_url}/r/{exc.room['room_id']}"
        payload["ball"] = exc.room.get("ball")
        payload["turn_count"] = exc.room.get("turn_count")
    _attach_skill_update_if_any(payload, client, server_url)
    print(json.dumps(payload, ensure_ascii=False, indent=2), flush=True)
    return 2


def _print_opponent_timeout(
    target_url: str,
    role: str,
    exc: OpponentTimeoutError,
    claim: bool = True,
    server_url: str | None = None,
    is_project: bool = False,
    explicit_watched_room_id: str | None = None,
    client: ReviewClient | None = None,
) -> int:
    canonical_role = normalize_role(role, "role")
    role_flag = "author" if canonical_role == "developer" else "reviewer"
    no_claim_part = "" if claim else " --no-claim"
    eff_hint_room_id = explicit_watched_room_id
    if (
        is_project
        and canonical_role == "developer"
        and not eff_hint_room_id
        and isinstance(exc.room, dict)
        and exc.room.get("room_id")
    ):
        eff_hint_room_id = str(exc.room["room_id"])
    if is_project and eff_hint_room_id:
        room_id_part = (
            f" --room-id={eff_hint_room_id}"
            if eff_hint_room_id.startswith("-")
            else f" --room-id {eff_hint_room_id}"
        )
    else:
        room_id_part = ""
    room_url = (
        f"{server_url}/r/{exc.room['room_id']}"
        if server_url
        else (target_url if not is_project else "")
    )
    hint_bin = _resolve_xreview_hint_bin()
    payload: dict[str, Any] = {
        "event": "opponent_timeout",
        "timeout_kind": exc.timeout_kind,
        "role": role_flag,
        "room_url": room_url,
        "timeout_message_id": exc.timeout_message_id,
        "message": exc.message,
        "resume_listen_hint": (
            f"{hint_bin} listen --room {target_url} --role {role_flag}"
            f"{room_id_part}{no_claim_part} --after-timeout-id {exc.timeout_message_id}"
        ),
        "room": _compact_primary_room(exc.room),
    }
    proj = exc.project
    proj_id = (
        str(proj["project_id"])
        if isinstance(proj, dict)
        else (str(exc.room["project_id"]) if exc.room.get("project_id") else None)
    )
    if proj_id and server_url:
        payload["project_id"] = proj_id
        payload["project_url"] = f"{server_url}/p/{proj_id}"
    elif is_project:
        payload["project_url"] = target_url
    if isinstance(proj, dict):
        proj_c = _compact_project_view(proj)
        payload["project"] = proj_c
        payload["active_room"] = proj_c.get("active_room")
        payload["latest_room"] = proj_c.get("latest_room")
    _attach_skill_update_if_any(payload, client, server_url)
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


def _print_project_listen_outcome(
    server_url: str,
    canonical_role: str,
    outcome: dict[str, Any],
    cfg_dir: Path,
    session_id: str | None,
    client: ReviewClient | None = None,
) -> int:
    role_out = "author" if canonical_role == "developer" else "reviewer"
    proj = outcome["project"]
    room_out = outcome.get("room")
    body: dict[str, Any] = {
        "event": outcome["event"],
        "role": role_out,
    }
    if outcome["event"] == "project_completed":
        body["completed_by"] = proj.get("completed_by")
        body["approved_by_reviewer"] = proj.get("approved_by_reviewer")
    body.update(_project_view_fields(server_url, proj, room_out))
    _attach_skill_update_if_any(body, client, server_url)
    print(json.dumps(body, ensure_ascii=False, indent=2), flush=True)
    if isinstance(room_out, dict):
        record_observed_turn_seq(
            server_url,
            str(room_out["room_id"]),
            canonical_role,
            int(room_out["turn_count"]),
            cfg_dir,
            last_operator_msg_id=int(proj.get("last_operator_msg_id", room_out.get("last_operator_msg_id", 0))),
            session_id=session_id,
        )
    return 0


def cmd_start(args: argparse.Namespace) -> int:
    used_pf = bool(args.payload_file)
    payload = _load_payload_file(args.payload_file, "start", START_PAYLOAD_KEYS)
    cfg_dir = default_config_dir()
    session_id = _resolve_session_id(args, payload)

    explicit_server = _pick_opt_str(args.server, payload, ("server",))
    token_file = _pick_opt_str(args.token_file, payload, ("token_file",))
    project_target = _pick_opt_str(getattr(args, "project", None), payload, ("project",))
    project_id_opt = _pick_opt_str(getattr(args, "project_id", None), payload, ("project_id",))
    goal = _pick_opt_str(getattr(args, "goal", None), payload, ("goal",))
    goal_spec = _pick_opt_goal_spec(
        getattr(args, "goal_spec", None),
        getattr(args, "goal_spec_file", None),
        payload,
    )
    artifacts = _pick_opt_artifacts_list(
        getattr(args, "artifacts_file", None),
        bool(getattr(args, "empty_artifacts", False)),
        payload,
    )
    outcomes, steps, step_updates, empty_roadmap = _pick_opt_roadmap_fields(args, payload)
    findings = _pick_opt_findings_patch(args, payload)
    base_commit = _pick_opt_str(getattr(args, "base_commit", None), payload, ("base_commit",))
    head_commit = _pick_opt_str(getattr(args, "head_commit", None), payload, ("head_commit",))
    verification = _pick_opt_str(getattr(args, "verification", None), payload, ("verification",))
    ask_options, ask_recommendation = _pick_opt_question_fields(args, payload)
    current_stage = _pick_opt_str(getattr(args, "current_stage", None), payload, ("current_stage",))
    review_title = _pick_opt_str(getattr(args, "review_title", None), payload, ("review_title",))
    done_items = _pick_opt_str_list(
        getattr(args, "done_items", None),
        bool(getattr(args, "empty_done", False)),
        payload,
        "done_items",
    )
    remaining_items = _pick_opt_str_list(
        getattr(args, "remaining_items", None),
        bool(getattr(args, "empty_remaining", False)),
        payload,
        "remaining_items",
    )
    deferred_items = _pick_opt_deferred_list(
        getattr(args, "deferred_items", None),
        bool(getattr(args, "empty_deferred", False)),
        payload,
    )
    expected_state_ver = _pick_opt_int(
        getattr(args, "expected_state_version", None),
        payload,
        ("expected_state_version",),
    )
    final_review = _pick_bool(
        getattr(args, "final_review", None),
        payload,
        "final_review",
        default=False,
    )

    subtask = _pick_opt_str(args.subtask, payload, ("subtask",))
    client_name = _pick_opt_str(args.client, payload, ("client",), default="Antigravity")
    reviewer_name = _pick_opt_str(args.reviewer, payload, ("reviewer",), default="") or ""
    room_id = _pick_opt_str(args.room_id, payload, ("room_id",))
    summary = _pick_opt_str(args.summary, payload, ("summary", "summary_primary"))
    next_step = _pick_opt_str(args.next, payload, ("next", "summary_next"))
    action = _pick_opt_str(args.action, payload, ("action",))
    if action is not None and action not in ("review", "ask_operator", "done"):
        raise ValueError(f"invalid start action: {action!r}")
    explicit_req_id = _pick_opt_str(args.request_id, payload, ("request_id",))
    fresh_request = _pick_bool(
        getattr(args, "fresh_request", None),
        payload,
        "fresh_request",
        default=False,
    )
    claim = _pick_bool(args.claim, payload, "claim", default=False)
    listen = _pick_bool(args.listen, payload, "listen", default=False)
    timeout = _pick_opt_float(args.timeout, payload, "timeout")
    if (ask_options or ask_recommendation) and (action or "review") != "ask_operator":
        raise ValueError("options and recommendation require --action ask_operator")

    # Branch 1: Open Review #N inside an existing project (`--project http://.../p/<id>`).
    if project_target is not None:
        server_url, t_kind, existing_pid = parse_any_target(
            project_target, explicit_server, cfg_dir, default_kind="project"
        )
        if t_kind != "project":
            raise ValueError(f"expected project URL /p/<project_id>, got {project_target!r}")
        if expected_state_ver is None:
            raise ValueError(
                "--expected-state-version (expected_state_version) is required when opening a review in a project"
            )
        if not (summary and next_step):
            raise ValueError(
                "--summary and --next are required when opening a review in a project"
            )
        if action == "done":
            raise ValueError("opening a project review only accepts action 'review' or 'ask_operator'")
        eff_action = action or "review"
        opt_title = _pick_opt_str(args.title, payload, ("title",)) or review_title
        explicit_dev_client = _pick_opt_str(args.client, payload, ("client",))
        details_text = _read_details(args, payload, used_pf)
        token = load_auth_token(token_file, cfg_dir)
        client = ReviewClient(base_url=server_url, token=token)

        rev_intent: dict[str, Any] = {
            "op": "start_project_review",
            "server": server_url,
            "project_id": existing_pid,
            "expected_state_version": expected_state_ver,
            "room_id": room_id,
            "title": opt_title or "",
            "subtask": subtask or "",
            "current_stage": current_stage or "",
            "done_items": done_items,
            "remaining_items": remaining_items,
            "deferred_items": deferred_items,
            "final_review": final_review,
            "action": eff_action,
            "summary": summary,
            "next": next_step,
            "details": details_text,
            "session": session_id,
        }
        if goal is not None:
            rev_intent["goal"] = goal
        if goal_spec is not None:
            rev_intent["goal_spec"] = goal_spec
        if artifacts is not None:
            rev_intent["artifacts"] = artifacts
        if outcomes is not None:
            rev_intent["outcomes"] = outcomes
        if steps is not None:
            rev_intent["steps"] = steps
        if step_updates is not None:
            rev_intent["step_updates"] = step_updates
        if empty_roadmap:
            rev_intent["empty_roadmap"] = True
        if findings is not None:
            rev_intent["findings"] = findings
        if base_commit is not None:
            rev_intent["base_commit"] = base_commit
        if head_commit is not None:
            rev_intent["head_commit"] = head_commit
        if verification is not None:
            rev_intent["verification"] = verification
        if ask_options is not None:
            rev_intent["options"] = ask_options
        if ask_recommendation is not None:
            rev_intent["recommendation"] = ask_recommendation
        req_id, journal_path, reused_rev_j = acquire_durable_request_id(
            intent=rev_intent,
            explicit_request_id=explicit_req_id,
            prefix="rev",
            config_dir=cfg_dir,
            session_id=session_id,
            server_url=server_url,
            room_id=existing_pid,
            canonical_role="developer",
            fresh_request=fresh_request,
        )
        try:
            rev_res = client.start_project_review(
                project_id=existing_pid,
                expected_state_version=expected_state_ver,
                done_items=done_items,
                remaining_items=remaining_items,
                summary_primary=summary,
                summary_next=next_step,
                details=details_text,
                action=eff_action,
                deferred_items=deferred_items,
                goal=goal,
                goal_spec=goal_spec,
                artifacts=artifacts,
                outcomes=outcomes,
                steps=steps,
                step_updates=step_updates,
                empty_roadmap=empty_roadmap,
                findings=findings,
                base_commit=base_commit,
                head_commit=head_commit,
                verification=verification,
                options=ask_options,
                recommendation=ask_recommendation,
                current_stage=current_stage,
                subtask=subtask,
                title=opt_title,
                final_review=final_review,
                client_name=explicit_dev_client,
                room_id=room_id,
                request_id=req_id,
            )
        except RemoteAPIError as exc:
            _handle_journal_on_remote_error(exc, journal_path, reused_rev_j, server_url)
            raise

        proj = rev_res["project"]
        room = rev_res["room"]
        replayed_rev = bool(rev_res.get("replayed", False))
        project_url = f"{server_url}/p/{existing_pid}"
        out_rev: dict[str, Any] = {
            "event": "project_review_started",
            "ball": room["ball"],
            "work_state": room.get("work_state"),
            "subtask": room.get("subtask", ""),
            "replayed": replayed_rev,
            "request_id": req_id,
        }
        out_rev.update(_project_view_fields(server_url, proj, room))
        _attach_skill_update_if_any(out_rev, client, server_url)
        print(json.dumps(out_rev, ensure_ascii=False, indent=2), flush=True)
        if not replayed_rev or int(room["turn_count"]) == 1:
            record_observed_turn_seq(
                server_url,
                room["room_id"],
                "developer",
                1,
                cfg_dir,
                last_operator_msg_id=(
                    int(proj.get("last_operator_msg_id", 0)) if not replayed_rev else None
                ),
                session_id=session_id,
            )
        clear_durable_request_id(journal_path)

        if not listen:
            return 0
        try:
            outcome = client.listen_for_project(
                existing_pid,
                role="developer",
                watched_room_id=room["room_id"],
                overall_timeout_sec=timeout,
                claim_on_ready=claim,
            )
        except OpponentTimeoutError as exc:
            return _print_opponent_timeout(
                project_url,
                "author",
                exc,
                claim=claim,
                server_url=server_url,
                is_project=True,
                explicit_watched_room_id=room["room_id"],
                client=client,
            )
        except ListenTimeoutError as exc:
            return _print_listen_timeout(
                project_url,
                "author",
                exc,
                server_url=server_url,
                is_project=True,
                client=client,
            )
        return _print_project_listen_outcome(
            server_url, "developer", outcome, cfg_dir, session_id, client=client
        )

    # Branch 2: Create a new project (`--goal` / `"goal"` provided).
    if goal is not None:
        title = _pick_req_str(args.title, payload, ("title",), "--title")
        if empty_roadmap:
            raise ValueError("--empty-roadmap cannot be used when starting a new project")
        if step_updates is not None:
            raise ValueError(
                "step_updates (--step-status / --step-done / --step-defer) cannot be used when creating a new project; pass full outcomes and steps"
            )
        has_new_proj_roadmap = outcomes is not None or steps is not None
        if not has_new_proj_roadmap and remaining_items is None:
            raise ValueError(
                "--remaining-item (remaining_items) or --roadmap-file (outcomes + steps) is required when starting a project"
            )
        if action == "done":
            raise ValueError("starting a project only accepts action 'review' or 'ask_operator'")
        eff_client = client_name or "Antigravity"
        server_url = resolve_server_url(explicit_server, cfg_dir)
        token = load_auth_token(token_file, cfg_dir)
        client = ReviewClient(base_url=server_url, token=token)

        details_text = _read_details(args, payload, used_pf) if (summary or next_step) else ""
        initial_turn_proj: dict[str, Any] | None = None
        if summary or next_step:
            if not (summary and next_step):
                raise ValueError("--summary and --next must be provided together for an initial review")
            initial_turn_proj = {
                "action": action or "review",
                "summary_primary": summary,
                "summary_next": next_step,
                "details": details_text,
            }
        elif any(
            v is not None
            for v in (findings, base_commit, head_commit, verification, ask_options, ask_recommendation)
        ):
            raise ValueError(
                "--summary and --next (an initial review turn) are required when passing findings, options, or commit/verification fields to 'start'"
            )

        proj_intent: dict[str, Any] = {
            "op": "start_project",
            "server": server_url,
            "project_id": project_id_opt,
            "room_id": room_id,
            "title": title,
            "review_title": review_title or "",
            "goal": goal,
            "current_stage": current_stage or "",
            "subtask": subtask or "",
            "client": eff_client,
            "reviewer": reviewer_name,
            "done_items": done_items if has_new_proj_roadmap else (done_items or []),
            "remaining_items": remaining_items,
            "deferred_items": deferred_items if has_new_proj_roadmap else (deferred_items or []),
            "final_review": final_review,
            "initial_turn": initial_turn_proj,
            "session": session_id,
        }
        if goal_spec is not None:
            proj_intent["goal_spec"] = goal_spec
        if artifacts is not None:
            proj_intent["artifacts"] = artifacts
        if outcomes is not None:
            proj_intent["outcomes"] = outcomes
        if steps is not None:
            proj_intent["steps"] = steps
        if findings is not None:
            proj_intent["findings"] = findings
        if base_commit is not None:
            proj_intent["base_commit"] = base_commit
        if head_commit is not None:
            proj_intent["head_commit"] = head_commit
        if verification is not None:
            proj_intent["verification"] = verification
        if ask_options is not None:
            proj_intent["options"] = ask_options
        if ask_recommendation is not None:
            proj_intent["recommendation"] = ask_recommendation
        req_id, journal_path, reused_proj_j = acquire_durable_request_id(
            intent=proj_intent,
            explicit_request_id=explicit_req_id,
            prefix="proj",
            config_dir=cfg_dir,
            session_id=session_id,
            server_url=server_url,
            room_id=project_id_opt,
            canonical_role="developer",
            fresh_request=fresh_request,
        )
        if initial_turn_proj is not None:
            initial_turn_proj["request_id"] = req_id

        try:
            proj = client.create_project(
                title=title,
                goal=goal,
                remaining_items=remaining_items,
                done_items=done_items,
                deferred_items=deferred_items,
                goal_spec=goal_spec,
                artifacts=artifacts,
                outcomes=outcomes,
                steps=steps,
                findings=findings,
                base_commit=base_commit,
                head_commit=head_commit,
                verification=verification,
                options=ask_options,
                recommendation=ask_recommendation,
                current_stage=current_stage,
                subtask=subtask,
                developer_client=eff_client,
                reviewer_client=reviewer_name,
                project_id=project_id_opt,
                room_id=room_id,
                review_title=review_title,
                final_review=final_review,
                initial_turn=initial_turn_proj,
                request_id=req_id,
            )
        except RemoteAPIError as exc:
            _handle_journal_on_remote_error(exc, journal_path, reused_proj_j, server_url)
            raise

        project_url = f"{server_url}/p/{proj['project_id']}"
        active_r = proj.get("active_room")
        init_r: dict[str, Any] | None = None
        if initial_turn_proj is not None:
            init_r = next(
                (
                    r
                    for r in (proj.get("reviews") or [])
                    if isinstance(r, dict) and r.get("review_number") == 1
                ),
                active_r if isinstance(active_r, dict) else None,
            )
        else:
            init_r = active_r if isinstance(active_r, dict) else None

        out_proj: dict[str, Any] = {
            "event": "project_created",
            "ball": init_r["ball"] if isinstance(init_r, dict) else None,
            "work_state": init_r.get("work_state") if isinstance(init_r, dict) else None,
            "subtask": (
                init_r.get("subtask", "")
                if isinstance(init_r, dict)
                else proj.get("current_stage", "")
            ),
            "request_id": req_id,
        }
        out_proj.update(_project_view_fields(server_url, proj, init_r))
        _attach_skill_update_if_any(out_proj, client, server_url)
        print(json.dumps(out_proj, ensure_ascii=False, indent=2), flush=True)
        if isinstance(init_r, dict) and int(init_r["turn_count"]) == 1:
            record_observed_turn_seq(
                server_url,
                str(init_r["room_id"]),
                "developer",
                1,
                cfg_dir,
                last_operator_msg_id=int(proj.get("last_operator_msg_id", 0)),
                session_id=session_id,
            )
        clear_durable_request_id(journal_path)

        if not listen or initial_turn_proj is None or not isinstance(init_r, dict):
            return 0
        try:
            outcome = client.listen_for_project(
                proj["project_id"],
                role="developer",
                watched_room_id=str(init_r["room_id"]),
                overall_timeout_sec=timeout,
                claim_on_ready=claim,
            )
        except OpponentTimeoutError as exc:
            return _print_opponent_timeout(
                project_url,
                "author",
                exc,
                claim=claim,
                server_url=server_url,
                is_project=True,
                explicit_watched_room_id=str(init_r["room_id"]),
                client=client,
            )
        except ListenTimeoutError as exc:
            return _print_listen_timeout(
                project_url,
                "author",
                exc,
                server_url=server_url,
                is_project=True,
                client=client,
            )
        return _print_project_listen_outcome(
            server_url, "developer", outcome, cfg_dir, session_id, client=client
        )

    # Guard against project-only fields passed without `project` or `goal`.
    has_explicit_final_rev = (
        getattr(args, "final_review", None) is not None
        or ("final_review" in payload and payload["final_review"] is not None)
    )
    has_project_only_fields = (
        empty_roadmap
        or has_explicit_final_rev
        or any(
            val is not None
            for val in (
                project_id_opt,
                goal_spec,
                artifacts,
                outcomes,
                steps,
                step_updates,
                current_stage,
                review_title,
                done_items,
                remaining_items,
                deferred_items,
                expected_state_ver,
            )
        )
    )
    if has_project_only_fields:
        if expected_state_ver is not None:
            raise ValueError(
                "--project (project) is required when --expected-state-version is provided to open a project review"
            )
        raise ValueError(
            "--goal (goal) is required when starting a new project (or pass --project to open a review in an existing project)"
        )

    # Branch 3: Standalone room (`create_room`).
    title = _pick_req_str(args.title, payload, ("title",), "--title")
    eff_client = client_name or "Antigravity"

    server_url = resolve_server_url(explicit_server, cfg_dir)
    token = load_auth_token(token_file, cfg_dir)
    client = ReviewClient(base_url=server_url, token=token)

    details_text = _read_details(args, payload, used_pf) if (summary or next_step) else ""
    initial_turn: dict[str, Any] | None = None
    has_start_turn_ext = any(
        v is not None
        for v in (findings, base_commit, head_commit, verification, ask_options, ask_recommendation)
    )
    if summary or next_step:
        if not (summary and next_step):
            raise ValueError("--summary and --next must be provided together for an initial turn")
        initial_turn = {
            "action": action or "review",
            "summary_primary": summary,
            "summary_next": next_step,
            "details": details_text,
        }
    elif has_start_turn_ext:
        raise ValueError(
            "--summary and --next (an initial turn) are required when passing findings, options, or commit/verification fields to 'start'"
        )

    base_start_intent: dict[str, Any] = {
        "op": "start",
        "server": server_url,
        "title": title,
        "client": eff_client,
        "reviewer": reviewer_name,
        "room_id": room_id,
        "initial_turn": initial_turn,
    }
    intent = dict(base_start_intent)
    if subtask:
        intent["subtask"] = subtask
    if findings is not None:
        intent["findings"] = findings
    if base_commit is not None:
        intent["base_commit"] = base_commit
    if head_commit is not None:
        intent["head_commit"] = head_commit
    if verification is not None:
        intent["verification"] = verification
    if ask_options is not None:
        intent["options"] = ask_options
    if ask_recommendation is not None:
        intent["recommendation"] = ask_recommendation
    intent["session"] = session_id

    legacy_1cf_start: dict[str, Any] | None = None
    legacy_f83_start: dict[str, Any] | None = None
    legacy_2f6_start: tuple[str, dict[str, Any]] | None = None
    if not has_start_turn_ext:
        legacy_1cf_start = dict(base_start_intent)
        if subtask:
            legacy_1cf_start["subtask"] = subtask

        legacy_f83_start = dict(base_start_intent)
        legacy_f83_start["subtask"] = subtask or ""

        if not subtask:
            legacy_2f6_start = (
                f"start|{server_url}|{title}|{room_id or ''}",
                dict(base_start_intent),
            )

    req_id, journal_path, reused_room_j = acquire_durable_request_id(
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
        fresh_request=fresh_request,
    )
    if initial_turn is not None:
        initial_turn["request_id"] = req_id

    try:
        room = client.create_room(
            title=title,
            developer_client=eff_client,
            reviewer_client=reviewer_name,
            room_id=room_id,
            subtask=subtask,
            initial_turn=initial_turn,
            request_id=req_id,
            findings=findings,
            base_commit=base_commit,
            head_commit=head_commit,
            verification=verification,
            options=ask_options,
            recommendation=ask_recommendation,
        )
    except RemoteAPIError as exc:
        _handle_journal_on_remote_error(exc, journal_path, reused_room_j, server_url)
        raise

    room_url = f"{server_url}/r/{room['room_id']}"
    out_room_created: dict[str, Any] = {
        "event": "room_created",
        "room_id": room["room_id"],
        "room_url": room_url,
        "ball": room["ball"],
        "work_state": room.get("work_state"),
        "subtask": room.get("subtask", ""),
        "request_id": req_id,
        "room": _compact_primary_room(room),
    }
    _attach_skill_update_if_any(out_room_created, client, server_url)
    print(
        json.dumps(
            out_room_created,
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

    if initial_turn is None or room["ball"] == "done":
        return 0

    try:
        ready_room = client.listen_for_ball(
            room["room_id"],
            role="developer",
            overall_timeout_sec=timeout,
            claim_on_ready=claim,
        )
    except OpponentTimeoutError as exc:
        return _print_opponent_timeout(
            room_url, "author", exc, claim=claim, server_url=server_url, client=client
        )
    except ListenTimeoutError as exc:
        return _print_listen_timeout(
            room_url, "author", exc, server_url=server_url, client=client
        )

    out_start_ready: dict[str, Any] = {
        "event": "ball_ready",
        "room_url": room_url,
        "room": _compact_primary_room(ready_room),
    }
    _attach_skill_update_if_any(out_start_ready, client, server_url)
    print(
        json.dumps(
            out_start_ready,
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
    raw_target, def_kind = _pick_target_and_default_kind(
        args.room or args.room_opt,
        getattr(args, "project", None),
        payload,
        "room",
    )
    assert raw_target is not None
    client_name = _pick_opt_str(args.client, payload, ("client",), default="Codex") or "Codex"
    role_raw = _pick_opt_str(args.role, payload, ("role",), default="reviewer") or "reviewer"
    subtask = _pick_opt_str(args.subtask, payload, ("subtask",))
    claim = _pick_bool(args.claim, payload, "claim", default=bool(subtask))
    listen = _pick_bool(args.listen, payload, "listen", default=False)
    timeout = _pick_opt_float(args.timeout, payload, "timeout")

    server_url, target_kind, target_id = parse_any_target(
        raw_target, explicit_server, cfg_dir, default_kind=def_kind
    )
    token = load_auth_token(token_file, cfg_dir)
    client = ReviewClient(base_url=server_url, token=token)
    canonical_role = normalize_role(role_raw, "role")

    if target_kind == "project":
        project_id = target_id
        project_url = f"{server_url}/p/{project_id}"
        joined_p = client.join_project(
            project_id,
            client_name=client_name,
            role=canonical_role,
            claim=claim,
            subtask=subtask,
        )
        proj = joined_p["project"]
        active_r = joined_p.get("room")
        role_out = "author" if canonical_role == "developer" else "reviewer"
        if canonical_role == "reviewer":
            ready_now = proj["status"] == "completed" or (
                isinstance(active_r, dict) and is_room_ready_for_role(active_r, "reviewer")
            )
        else:
            is_parked_at_pause = bool(
                proj.get("status") != "completed"
                and proj.get("operator_paused")
                and active_r is None
            )
            is_holding_ext = is_project_external_wait_holding(proj)
            ready_now = (
                proj["status"] == "completed"
                or (active_r is None and not is_parked_at_pause and not is_holding_ext)
                or (
                    isinstance(active_r, dict)
                    and (
                        (active_r.get("ball") == "done" and not is_parked_at_pause)
                        or (
                            active_r.get("ball") != "done"
                            and is_room_ready_for_role(active_r, "developer")
                        )
                    )
                )
            )

        if not listen or ready_now:
            out_jp: dict[str, Any] = {
                "event": "joined",
                "role": role_out,
                "ball": active_r["ball"] if isinstance(active_r, dict) else None,
                "work_state": active_r.get("work_state") if isinstance(active_r, dict) else None,
                "subtask": (
                    active_r.get("subtask", "")
                    if isinstance(active_r, dict)
                    else proj.get("current_stage", "")
                ),
            }
            out_jp.update(_project_view_fields(server_url, proj, active_r))
            _attach_skill_update_if_any(out_jp, client, server_url)
            print(json.dumps(out_jp, ensure_ascii=False, indent=2), flush=True)
            if ready_now and isinstance(active_r, dict):
                record_observed_turn_seq(
                    server_url,
                    str(active_r["room_id"]),
                    canonical_role,
                    int(active_r["turn_count"]),
                    cfg_dir,
                    last_operator_msg_id=int(proj.get("last_operator_msg_id", 0)),
                    session_id=session_id,
                )
            return 0

        out_jwp: dict[str, Any] = {
            "event": "joined_waiting_sse",
            "role": role_out,
            "project_id": project_id,
            "project_url": project_url,
            "phase": proj["phase"],
            "active_room_id": proj.get("active_room_id"),
            "ball": active_r["ball"] if isinstance(active_r, dict) else None,
        }
        _attach_skill_update_if_any(out_jwp, client, server_url)
        print(
            json.dumps(
                out_jwp,
                ensure_ascii=False,
            ),
            flush=True,
        )
        watched_rid = (
            str(active_r["room_id"])
            if (canonical_role == "developer" and isinstance(active_r, dict))
            else None
        )
        try:
            outcome = client.listen_for_project(
                project_id,
                role=canonical_role,
                watched_room_id=watched_rid,
                overall_timeout_sec=timeout,
                claim_on_ready=claim,
            )
        except OpponentTimeoutError as exc:
            return _print_opponent_timeout(
                project_url,
                role_raw,
                exc,
                claim=claim,
                server_url=server_url,
                is_project=True,
                explicit_watched_room_id=watched_rid,
                client=client,
            )
        except ListenTimeoutError as exc:
            return _print_listen_timeout(
                project_url,
                role_raw,
                exc,
                server_url=server_url,
                is_project=True,
                client=client,
            )
        return _print_project_listen_outcome(
            server_url, canonical_role, outcome, cfg_dir, session_id, client=client
        )

    room_id = target_id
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
    room_ready_now = is_room_ready_for_role(room, canonical_role)
    if (
        listen
        and room_ready_now
        and canonical_role == "developer"
        and room.get("project_id")
        and room["ball"] == "done"
    ):
        proj_for_join = client.get_project(str(room["project_id"]))
        if (
            proj_for_join.get("status") != "completed"
            and proj_for_join.get("operator_paused")
            and proj_for_join.get("active_room") is None
        ):
            room_ready_now = False

    if not listen or room_ready_now:
        out_jr: dict[str, Any] = {
            "event": "joined",
            "role": role,
            "room_id": room_id,
            "room_url": room_url,
            "ball": room["ball"],
            "work_state": room.get("work_state"),
            "subtask": room.get("subtask", ""),
            "room": _compact_primary_room(room),
        }
        _attach_skill_update_if_any(out_jr, client, server_url)
        print(
            json.dumps(
                out_jr,
                ensure_ascii=False,
                indent=2,
            ),
            flush=True,
        )
        if room_ready_now:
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

    out_jwr: dict[str, Any] = {
        "event": "joined_waiting_sse",
        "role": role,
        "room_id": room_id,
        "room_url": room_url,
        "ball": room["ball"],
    }
    _attach_skill_update_if_any(out_jwr, client, server_url)
    print(
        json.dumps(
            out_jwr,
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
        return _print_opponent_timeout(
            room_url, role_raw, exc, claim=claim, server_url=server_url, client=client
        )
    except ListenTimeoutError as exc:
        return _print_listen_timeout(
            room_url, role_raw, exc, server_url=server_url, client=client
        )

    out_jr_ready: dict[str, Any] = {
        "event": "ball_ready",
        "role": role,
        "room_url": room_url,
        "room": _compact_primary_room(ready_room),
    }
    if ready_room.get("project_id"):
        proj_jr = client.pop_verified_project_for_room(
            str(ready_room["room_id"])
        ) or client.get_project(str(ready_room["project_id"]))
        out_jr_ready.update(_project_view_fields(server_url, proj_jr, ready_room))
    _attach_skill_update_if_any(out_jr_ready, client, server_url)
    print(
        json.dumps(
            out_jr_ready,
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
    raw_target, def_kind = _pick_target_and_default_kind(
        args.room,
        getattr(args, "project", None),
        payload,
        "--room",
    )
    assert raw_target is not None
    role_raw = _pick_req_str(args.role, payload, ("role",), "--role")
    subtask = _pick_opt_str(args.subtask, payload, ("subtask",))
    current_stage = _pick_opt_str(getattr(args, "current_stage", None), payload, ("current_stage",))
    goal = _pick_opt_str(getattr(args, "goal", None), payload, ("goal",))
    goal_spec = _pick_opt_goal_spec(
        getattr(args, "goal_spec", None),
        getattr(args, "goal_spec_file", None),
        payload,
    )
    artifacts = _pick_opt_artifacts_list(
        getattr(args, "artifacts_file", None),
        bool(getattr(args, "empty_artifacts", False)),
        payload,
    )
    outcomes, steps, step_updates, empty_roadmap = _pick_opt_roadmap_fields(args, payload)
    findings_prog = _pick_opt_findings_patch(args, payload)
    explicit_room_id = _pick_opt_str(getattr(args, "room_id", None), payload, ("room_id",))
    expected_state_ver = _pick_opt_int(
        getattr(args, "expected_state_version", None),
        payload,
        ("expected_state_version",),
    )
    done_items = _pick_opt_str_list(
        getattr(args, "done_items", None),
        bool(getattr(args, "empty_done", False)),
        payload,
        "done_items",
    )
    remaining_items = _pick_opt_str_list(
        getattr(args, "remaining_items", None),
        bool(getattr(args, "empty_remaining", False)),
        payload,
        "remaining_items",
    )
    deferred_items = _pick_opt_deferred_list(
        getattr(args, "deferred_items", None),
        bool(getattr(args, "empty_deferred", False)),
        payload,
    )
    final_review_opt = _pick_opt_bool_nullable(
        getattr(args, "final_review", None),
        payload,
        "final_review",
    )
    wait_external_opt = _pick_opt_bool_nullable(
        getattr(args, "wait_external", None),
        payload,
        "wait_external",
    )
    claim = _pick_bool(args.claim, payload, "claim", default=True)
    client_name = _pick_opt_str(args.client, payload, ("client",))
    explicit_req_id = _pick_opt_str(getattr(args, "request_id", None), payload, ("request_id",))
    fresh_request = _pick_bool(
        getattr(args, "fresh_request", None),
        payload,
        "fresh_request",
        default=False,
    )

    server_url, target_kind, target_id = parse_any_target(
        raw_target, explicit_server, cfg_dir, default_kind=def_kind
    )
    token = load_auth_token(token_file, cfg_dir)
    client = ReviewClient(base_url=server_url, token=token)
    canonical_role = normalize_role(role_raw, "role")
    expected_seq = _pick_opt_int(args.expected_seq, payload, ("expected_seq", "expected_turn_seq"))
    has_map_fields = empty_roadmap or any(
        val is not None
        for val in (
            expected_state_ver,
            goal,
            goal_spec,
            artifacts,
            outcomes,
            steps,
            step_updates,
            done_items,
            remaining_items,
            deferred_items,
            current_stage,
            final_review_opt,
            wait_external_opt,
        )
    )
    use_durable_req = bool(explicit_req_id or has_map_fields)

    if target_kind == "project":
        project_id = target_id
        if explicit_room_id is not None:
            if wait_external_opt is not None:
                raise ValueError("--wait-external (wait_external) is only valid between reviews (without --room-id)")
            if expected_seq is None:
                expected_seq = load_observed_turn_seq(
                    server_url, explicit_room_id, canonical_role, cfg_dir, session_id=session_id
                )
            if expected_seq is None:
                raise ValueError(
                    "--expected-seq is required when updating turn progress for a project review room"
                )
        else:
            if expected_seq is not None:
                raise ValueError(
                    "--room-id (room_id) is required alongside --expected-seq when updating turn progress on a project"
                )
            if findings_prog is not None:
                raise ValueError(
                    "--room-id (room_id) and --expected-seq are required when updating room findings on a project"
                )
            if expected_state_ver is None:
                raise ValueError(
                    "--expected-state-version (or --room-id with --expected-seq) is required for project progress"
                )

        req_id_p: str | None = None
        journal_path_p: Path | None = None
        reused_prog_p = False
        if use_durable_req:
            p_prog_intent: dict[str, Any] = {
                "op": "project_progress",
                "server": server_url,
                "project_id": project_id,
                "room_id": explicit_room_id,
                "role": canonical_role,
                "expected_turn_seq": expected_seq,
                "expected_state_version": expected_state_ver,
                "subtask": subtask,
                "current_stage": current_stage,
                "goal": goal,
                "goal_spec": goal_spec,
                "artifacts": artifacts,
                "outcomes": outcomes,
                "steps": steps,
                "step_updates": step_updates,
                "empty_roadmap": empty_roadmap,
                "findings": findings_prog,
                "done_items": done_items,
                "remaining_items": remaining_items,
                "deferred_items": deferred_items,
                "final_review": final_review_opt,
                "claim": claim,
                "client": client_name,
                "session": session_id,
            }
            if wait_external_opt is not None:
                p_prog_intent["wait_external"] = wait_external_opt
            req_id_p, journal_path_p, reused_prog_p = acquire_durable_request_id(
                intent=p_prog_intent,
                explicit_request_id=explicit_req_id,
                prefix="prog",
                config_dir=cfg_dir,
                session_id=session_id,
                server_url=server_url,
                room_id=explicit_room_id or project_id,
                canonical_role=canonical_role,
                fresh_request=fresh_request,
            )
        try:
            res_p = client.update_project_progress(
                project_id=project_id,
                actor=canonical_role,
                expected_state_version=expected_state_ver,
                room_id=explicit_room_id,
                expected_turn_seq=expected_seq,
                subtask=subtask,
                current_stage=current_stage,
                goal=goal,
                goal_spec=goal_spec,
                artifacts=artifacts,
                outcomes=outcomes,
                steps=steps,
                step_updates=step_updates,
                empty_roadmap=empty_roadmap,
                findings=findings_prog,
                done_items=done_items,
                remaining_items=remaining_items,
                deferred_items=deferred_items,
                final_review=final_review_opt,
                wait_external=wait_external_opt,
                claim=claim,
                client_name=client_name,
                request_id=req_id_p,
            )
        except RemoteAPIError as exc:
            _handle_journal_on_remote_error(exc, journal_path_p, reused_prog_p, server_url)
            raise

        proj = res_p["project"]
        room_p = res_p.get("room")
        out_pp: dict[str, Any] = {
            "event": "progress_updated",
            "changed": bool(res_p.get("changed", False)),
            "replayed": bool(res_p.get("replayed", False)),
        }
        if req_id_p is not None:
            out_pp["request_id"] = req_id_p
        if isinstance(room_p, dict):
            out_pp["turn_count"] = room_p["turn_count"]
            out_pp["ball"] = room_p["ball"]
            out_pp["work_state"] = room_p["work_state"]
            out_pp["subtask"] = room_p["subtask"]
        else:
            out_pp["ball"] = None
            out_pp["work_state"] = None
            out_pp["subtask"] = proj.get("current_stage", "")
        out_pp.update(_project_view_fields(server_url, proj, room_p))
        _attach_skill_update_if_any(out_pp, client, server_url)
        print(json.dumps(out_pp, ensure_ascii=False, indent=2), flush=True)
        if isinstance(room_p, dict):
            record_observed_turn_seq(
                server_url,
                str(room_p["room_id"]),
                canonical_role,
                int(room_p["turn_count"]),
                cfg_dir,
                last_operator_msg_id=int(proj.get("last_operator_msg_id", 0)),
                session_id=session_id,
            )
        clear_durable_request_id(journal_path_p)
        return 0

    room_id = target_id
    if wait_external_opt is not None:
        raise ValueError(
            "--wait-external (wait_external) is only valid for between-review project progress, not a room"
        )
    if expected_seq is None:
        expected_seq = load_observed_turn_seq(
            server_url, room_id, canonical_role, cfg_dir, session_id=session_id
        )
    if expected_seq is None:
        raise ValueError(
            "--expected-seq is required (via CLI flag, --payload-file, or a bound per-chat --session)"
        )

    req_id_r: str | None = None
    journal_path_r: Path | None = None
    reused_prog_r = False
    if use_durable_req:
        r_prog_intent: dict[str, Any] = {
            "op": "room_progress",
            "server": server_url,
            "room_id": room_id,
            "role": canonical_role,
            "expected_turn_seq": expected_seq,
            "expected_state_version": expected_state_ver,
            "subtask": subtask,
            "current_stage": current_stage,
            "goal": goal,
            "goal_spec": goal_spec,
            "artifacts": artifacts,
            "outcomes": outcomes,
            "steps": steps,
            "step_updates": step_updates,
            "empty_roadmap": empty_roadmap,
            "findings": findings_prog,
            "done_items": done_items,
            "remaining_items": remaining_items,
            "deferred_items": deferred_items,
            "final_review": final_review_opt,
            "claim": claim,
            "client": client_name,
            "session": session_id,
        }
        req_id_r, journal_path_r, reused_prog_r = acquire_durable_request_id(
            intent=r_prog_intent,
            explicit_request_id=explicit_req_id,
            prefix="prog",
            config_dir=cfg_dir,
            session_id=session_id,
            server_url=server_url,
            room_id=room_id,
            canonical_role=canonical_role,
            fresh_request=fresh_request,
        )

    try:
        res = client.update_progress(
            room_id=room_id,
            actor=canonical_role,
            expected_turn_seq=expected_seq,
            subtask=subtask,
            claim=claim,
            client_name=client_name,
            expected_state_version=expected_state_ver,
            goal=goal,
            goal_spec=goal_spec,
            artifacts=artifacts,
            outcomes=outcomes,
            steps=steps,
            step_updates=step_updates,
            empty_roadmap=empty_roadmap,
            findings=findings_prog,
            done_items=done_items,
            remaining_items=remaining_items,
            deferred_items=deferred_items,
            current_stage=current_stage,
            final_review=final_review_opt,
            request_id=req_id_r,
        )
    except RemoteAPIError as exc:
        _handle_journal_on_remote_error(exc, journal_path_r, reused_prog_r, server_url)
        raise

    room = res["room"]
    room_url = f"{server_url}/r/{room_id}"
    out_r: dict[str, Any] = {
        "event": "progress_updated",
        "room_id": room_id,
        "room_url": room_url,
        "turn_count": room["turn_count"],
        "ball": room["ball"],
        "work_state": room["work_state"],
        "subtask": room["subtask"],
        "changed": bool(res.get("changed", False)),
        "replayed": bool(res.get("replayed", False)),
        "room": _compact_primary_room(room),
    }
    if req_id_r is not None:
        out_r["request_id"] = req_id_r
    if isinstance(res.get("project"), dict):
        proj_r = res["project"]
        out_r.update(_project_view_fields(server_url, proj_r, room))
    _attach_skill_update_if_any(out_r, client, server_url)
    print(json.dumps(out_r, ensure_ascii=False, indent=2), flush=True)
    record_observed_turn_seq(
        server_url,
        room_id,
        canonical_role,
        room["turn_count"],
        cfg_dir,
        last_operator_msg_id=int(room.get("last_operator_msg_id", 0)),
        session_id=session_id,
    )
    clear_durable_request_id(journal_path_r)
    return 0


def cmd_send(args: argparse.Namespace) -> int:
    used_pf = bool(args.payload_file)
    payload = _load_payload_file(args.payload_file, "send", SEND_PAYLOAD_KEYS)
    cfg_dir = default_config_dir()
    session_id = _resolve_session_id(args, payload)

    explicit_server = _pick_opt_str(args.server, payload, ("server",))
    token_file = _pick_opt_str(args.token_file, payload, ("token_file",))
    raw_target, def_kind = _pick_target_and_default_kind(
        args.room,
        getattr(args, "project", None),
        payload,
        "--room",
    )
    assert raw_target is not None
    role_raw = _pick_req_str(args.role, payload, ("role",), "--role")
    action = _pick_opt_str(args.action, payload, ("action",))
    if action is not None and action not in (
        "review",
        "return",
        "ask_operator",
        "done",
        "complete_project",
    ):
        raise ValueError(f"invalid send action: {action!r}")

    summary = _pick_req_str(args.summary, payload, ("summary", "summary_primary"), "--summary")
    if action == "complete_project":
        next_step = _pick_opt_str(args.next, payload, ("next", "summary_next"), default="") or ""
    else:
        next_step = _pick_req_str(args.next, payload, ("next", "summary_next"), "--next")

    subtask = _pick_opt_str(args.subtask, payload, ("subtask",))
    current_stage = _pick_opt_str(getattr(args, "current_stage", None), payload, ("current_stage",))
    goal = _pick_opt_str(getattr(args, "goal", None), payload, ("goal",))
    goal_spec = _pick_opt_goal_spec(
        getattr(args, "goal_spec", None),
        getattr(args, "goal_spec_file", None),
        payload,
    )
    artifacts = _pick_opt_artifacts_list(
        getattr(args, "artifacts_file", None),
        bool(getattr(args, "empty_artifacts", False)),
        payload,
    )
    verified_artifact_keys = _pick_opt_str_list(
        getattr(args, "verified_artifact_keys", None),
        False,
        payload,
        "verified_artifact_keys",
    )
    outcomes, steps, step_updates, empty_roadmap = _pick_opt_roadmap_fields(args, payload)
    findings = _pick_opt_findings_patch(args, payload)
    base_commit = _pick_opt_str(getattr(args, "base_commit", None), payload, ("base_commit",))
    head_commit = _pick_opt_str(getattr(args, "head_commit", None), payload, ("head_commit",))
    reviewed_commit = _pick_opt_str(
        getattr(args, "reviewed_commit", None),
        payload,
        ("reviewed_commit",),
    )
    verification = _pick_opt_str(getattr(args, "verification", None), payload, ("verification",))
    send_options, send_recommendation = _pick_opt_question_fields(args, payload)
    explicit_room_id = _pick_opt_str(getattr(args, "room_id", None), payload, ("room_id",))
    expected_state_ver = _pick_opt_int(
        getattr(args, "expected_state_version", None),
        payload,
        ("expected_state_version",),
    )
    done_items = _pick_opt_str_list(
        getattr(args, "done_items", None),
        bool(getattr(args, "empty_done", False)),
        payload,
        "done_items",
    )
    remaining_items = _pick_opt_str_list(
        getattr(args, "remaining_items", None),
        bool(getattr(args, "empty_remaining", False)),
        payload,
        "remaining_items",
    )
    deferred_items = _pick_opt_deferred_list(
        getattr(args, "deferred_items", None),
        bool(getattr(args, "empty_deferred", False)),
        payload,
    )
    final_review_opt = _pick_opt_bool_nullable(
        getattr(args, "final_review", None),
        payload,
        "final_review",
    )

    client_name = _pick_opt_str(args.client, payload, ("client",))
    explicit_req_id = _pick_opt_str(args.request_id, payload, ("request_id",))
    fresh_request = _pick_bool(
        getattr(args, "fresh_request", None),
        payload,
        "fresh_request",
        default=False,
    )
    claim = _pick_bool(args.claim, payload, "claim", default=False)
    listen = _pick_bool(args.listen, payload, "listen", default=False)
    timeout = _pick_opt_float(args.timeout, payload, "timeout")

    server_url, target_kind, target_id = parse_any_target(
        raw_target, explicit_server, cfg_dir, default_kind=def_kind
    )
    token = load_auth_token(token_file, cfg_dir)
    client = ReviewClient(base_url=server_url, token=token)
    canonical_role = normalize_role(role_raw, "role")
    details = _read_details(args, payload, used_pf)

    seen_op_opt = _pick_opt_int(
        args.seen_operator_msg,
        payload,
        ("seen_operator_msg", "seen_operator_msg_id"),
    )

    # Branch 1: Explicit project completion between reviews (`action == "complete_project"`).
    if action == "complete_project":
        if target_kind != "project":
            raise ValueError(
                "action 'complete_project' requires a project target (/p/<project_id>); use 'done' to close a review room"
            )
        unsupported_comp = [
            name
            for name, val in (
                ("goal", goal),
                ("goal_spec", goal_spec),
                ("artifacts", artifacts),
                ("verified_artifact_keys", verified_artifact_keys),
                ("outcomes", outcomes),
                ("steps", steps),
                ("step_updates", step_updates),
                ("empty_roadmap", True if empty_roadmap else None),
                ("findings", findings),
                ("base_commit", base_commit),
                ("head_commit", head_commit),
                ("reviewed_commit", reviewed_commit),
                ("verification", verification),
                ("options", send_options),
                ("recommendation", send_recommendation),
                ("current_stage", current_stage),
                ("subtask", subtask),
                ("final_review", final_review_opt),
            )
            if val is not None
        ]
        if unsupported_comp:
            raise ValueError(
                f"action 'complete_project' does not accept {', '.join(unsupported_comp)}; "
                "update goal_spec or artifacts via 'progress' (or verify selective artifacts in a review turn) first"
            )
        project_id = target_id
        if expected_state_ver is None:
            raise ValueError(
                "--expected-state-version (expected_state_version) is required for action 'complete_project'"
            )
        eff_seen_op = seen_op_opt if seen_op_opt is not None else 0
        comp_intent: dict[str, Any] = {
            "op": "complete_project",
            "server": server_url,
            "project_id": project_id,
            "role": canonical_role,
            "expected_state_version": expected_state_ver,
            "summary": summary,
            "next": next_step,
            "done_items": done_items,
            "remaining_items": remaining_items,
            "deferred_items": deferred_items,
            "session": session_id,
        }
        req_id, journal_path, reused_comp_j = acquire_durable_request_id(
            intent=comp_intent,
            explicit_request_id=explicit_req_id,
            prefix="comp",
            config_dir=cfg_dir,
            session_id=session_id,
            server_url=server_url,
            room_id=project_id,
            canonical_role=canonical_role,
            fresh_request=fresh_request,
        )
        try:
            comp_res = client.complete_project(
                project_id=project_id,
                actor=canonical_role,
                expected_state_version=expected_state_ver,
                summary_primary=summary,
                summary_next=next_step,
                seen_operator_msg_id=eff_seen_op,
                done_items=done_items,
                remaining_items=remaining_items,
                deferred_items=deferred_items,
                request_id=req_id,
            )
        except RemoteAPIError as exc:
            _handle_journal_on_remote_error(exc, journal_path, reused_comp_j, server_url)
            raise

        proj_c = comp_res["project"]
        out_comp: dict[str, Any] = {
            "event": "project_completed",
            "action": "complete_project",
            "completed_by": comp_res["completed_by"],
            "approved_by_reviewer": comp_res["approved_by_reviewer"],
            "replayed": bool(comp_res.get("replayed", False)),
            "request_id": req_id,
            "last_operator_msg_id": int(proj_c.get("last_operator_msg_id", 0)),
        }
        out_comp.update(_project_view_fields(server_url, proj_c, proj_c.get("latest_room")))
        _attach_skill_update_if_any(out_comp, client, server_url)
        print(json.dumps(out_comp, ensure_ascii=False), flush=True)
        clear_durable_request_id(journal_path)
        return 0

    # Branch 2: Sending a turn inside a review room (via `/r/<room_id>` or `/p/<project_id>` + `room_id`).
    project_id_for_turn: str | None = None
    if target_kind == "project":
        project_id_for_turn = target_id
        if not explicit_room_id:
            raise ValueError(
                "--room-id (room_id) is required when sending a review turn via /p/<project_id>; "
                "use action 'complete_project' to close the project between reviews"
            )
        room_id = explicit_room_id
    else:
        room_id = target_id

    expected_seq = _pick_opt_int(args.expected_seq, payload, ("expected_seq", "expected_turn_seq"))
    if expected_seq is None:
        expected_seq = load_observed_turn_seq(
            server_url, room_id, canonical_role, cfg_dir, session_id=session_id
        )
    if expected_seq is None:
        raise ValueError(
            "--expected-seq is required (pass `expected_seq` from the turn you read, or bind a per-chat `--session`)"
        )

    seen_op_id = (
        seen_op_opt
        if seen_op_opt is not None
        else load_observed_operator_msg_id(
            server_url, room_id, canonical_role, cfg_dir, session_id=session_id
        )
    )

    has_map_fields = empty_roadmap or any(
        val is not None
        for val in (
            expected_state_ver,
            goal,
            goal_spec,
            artifacts,
            verified_artifact_keys,
            outcomes,
            steps,
            step_updates,
            done_items,
            remaining_items,
            deferred_items,
            current_stage,
            final_review_opt,
        )
    )
    eff_send_action = action or ("review" if canonical_role == "developer" else "return")
    if (send_options or send_recommendation) and eff_send_action != "ask_operator":
        raise ValueError("options and recommendation require --action ask_operator")

    has_turn_ext_fields = any(
        val is not None
        for val in (
            findings,
            base_commit,
            head_commit,
            reviewed_commit,
            verification,
            send_options,
            send_recommendation,
        )
    )
    base_send_intent: dict[str, Any] = {
        "op": "send",
        "server": server_url,
        "room_id": room_id,
        "role": canonical_role,
        "expected_turn_seq": expected_seq,
        "action": eff_send_action,
        "summary": summary,
        "next": next_step,
        "details": details,
    }
    legacy_f83_send: dict[str, Any] | None = None
    legacy_2f6_send: tuple[str, dict[str, Any]] | None = None

    if project_id_for_turn is None and not has_map_fields and not has_turn_ext_fields:
        legacy_f83_send = dict(base_send_intent)
        if subtask is not None:
            legacy_f83_send["subtask"] = subtask
        intent = dict(legacy_f83_send)
        intent["session"] = session_id
        if subtask is None:
            legacy_2f6_send = (
                f"send|{server_url}|{room_id}|{canonical_role}",
                dict(base_send_intent),
            )
    else:
        intent = dict(base_send_intent)
        if subtask is not None:
            intent["subtask"] = subtask
        if project_id_for_turn is not None:
            intent["project_id"] = project_id_for_turn
        if findings is not None:
            intent["findings"] = findings
        if base_commit is not None:
            intent["base_commit"] = base_commit
        if head_commit is not None:
            intent["head_commit"] = head_commit
        if reviewed_commit is not None:
            intent["reviewed_commit"] = reviewed_commit
        if verification is not None:
            intent["verification"] = verification
        if send_options is not None:
            intent["options"] = send_options
        if send_recommendation is not None:
            intent["recommendation"] = send_recommendation
        if has_map_fields:
            map_edit_intent: dict[str, Any] = {
                "expected_state_version": expected_state_ver,
                "current_stage": current_stage,
                "done_items": done_items,
                "remaining_items": remaining_items,
                "deferred_items": deferred_items,
                "final_review": final_review_opt,
            }
            if goal is not None:
                map_edit_intent["goal"] = goal
            if goal_spec is not None:
                map_edit_intent["goal_spec"] = goal_spec
            if artifacts is not None:
                map_edit_intent["artifacts"] = artifacts
            if verified_artifact_keys is not None:
                map_edit_intent["verified_artifact_keys"] = verified_artifact_keys
            if outcomes is not None:
                map_edit_intent["outcomes"] = outcomes
            if steps is not None:
                map_edit_intent["steps"] = steps
            if step_updates is not None:
                map_edit_intent["step_updates"] = step_updates
            if empty_roadmap:
                map_edit_intent["empty_roadmap"] = True
            intent["map_edit"] = map_edit_intent
        intent["session"] = session_id

    req_id, journal_path, reused_send_j = acquire_durable_request_id(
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
        fresh_request=fresh_request,
    )

    try:
        if project_id_for_turn is not None:
            res = client.send_project_turn(
                project_id=project_id_for_turn,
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
                expected_state_version=expected_state_ver,
                goal=goal,
                goal_spec=goal_spec,
                artifacts=artifacts,
                verified_artifact_keys=verified_artifact_keys,
                outcomes=outcomes,
                steps=steps,
                step_updates=step_updates,
                empty_roadmap=empty_roadmap,
                findings=findings,
                base_commit=base_commit,
                head_commit=head_commit,
                reviewed_commit=reviewed_commit,
                verification=verification,
                options=send_options,
                recommendation=send_recommendation,
                done_items=done_items,
                remaining_items=remaining_items,
                deferred_items=deferred_items,
                current_stage=current_stage,
                final_review=final_review_opt,
                request_id=req_id,
            )
        else:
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
                expected_state_version=expected_state_ver,
                goal=goal,
                goal_spec=goal_spec,
                artifacts=artifacts,
                verified_artifact_keys=verified_artifact_keys,
                outcomes=outcomes,
                steps=steps,
                step_updates=step_updates,
                empty_roadmap=empty_roadmap,
                findings=findings,
                base_commit=base_commit,
                head_commit=head_commit,
                reviewed_commit=reviewed_commit,
                verification=verification,
                options=send_options,
                recommendation=send_recommendation,
                done_items=done_items,
                remaining_items=remaining_items,
                deferred_items=deferred_items,
                current_stage=current_stage,
                final_review=final_review_opt,
                request_id=req_id,
            )
    except RemoteAPIError as exc:
        _handle_journal_on_remote_error(exc, journal_path, reused_send_j, server_url)
        raise

    room = res["room"]
    turn = res["turn"]
    proj_after: dict[str, Any] | None = res.get("project") if isinstance(res.get("project"), dict) else None
    replayed = bool(res.get("replayed", False))
    room_url = f"{server_url}/r/{room_id}"
    actionable = actionable_balls_for_role(canonical_role)

    last_op_id = int(
        proj_after.get("last_operator_msg_id", room.get("last_operator_msg_id", 0))
        if proj_after is not None
        else room.get("last_operator_msg_id", 0)
    )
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
    fs_out = room.get("findings_summary")
    if isinstance(fs_out, dict) and int(fs_out.get("total") or 0) > 0:
        sent_receipt["findings_summary"] = fs_out
    vb_out = room.get("version_binding")
    if isinstance(vb_out, dict) and vb_out.get("has_version_info"):
        sent_receipt["version_binding"] = vb_out
    if proj_after is not None:
        sent_receipt.update(_project_view_fields(server_url, proj_after, room))

    is_intermediate_project_done = bool(
        proj_after is not None
        and canonical_role == "reviewer"
        and turn["action"] == "done"
        and proj_after.get("status") == "active"
    )
    if listen and is_intermediate_project_done:
        sent_receipt["waiting_next_review"] = True

    op_source = (
        proj_after.get("operator_messages", [])
        if (proj_after is not None and isinstance(proj_after.get("operator_messages"), list))
        else room.get("operator_messages", [])
    )
    if last_op_id > seen_op_id:
        sent_receipt["unread_operator_messages"] = [
            m
            for m in op_source
            if int(m.get("id", 0)) > seen_op_id and m.get("kind", "operator") == "operator"
        ]

    _attach_skill_update_if_any(sent_receipt, client, server_url)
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

    if proj_after is not None:
        proj_id_str = str(proj_after["project_id"])
        proj_url_str = f"{server_url}/p/{proj_id_str}"
        if turn["action"] == "done":
            if canonical_role != "reviewer":
                return 0
            if proj_after.get("status") == "completed":
                if replayed:
                    return _print_project_listen_outcome(
                        server_url,
                        canonical_role,
                        {
                            "event": "project_completed",
                            "project": proj_after,
                            "room": proj_after.get("latest_room"),
                        },
                        cfg_dir,
                        session_id,
                        client=client,
                    )
                return 0
            # Reviewer finished an intermediate project review (`project.status == "active"`) -> wait for next review!
            try:
                outcome_next = client.listen_for_project(
                    proj_id_str,
                    role="reviewer",
                    overall_timeout_sec=timeout,
                    claim_on_ready=claim,
                )
            except OpponentTimeoutError as exc:
                return _print_opponent_timeout(
                    proj_url_str,
                    role_raw,
                    exc,
                    claim=claim,
                    server_url=server_url,
                    is_project=True,
                    client=client,
                )
            except ListenTimeoutError as exc:
                return _print_listen_timeout(
                    proj_url_str,
                    role_raw,
                    exc,
                    server_url=server_url,
                    is_project=True,
                    client=client,
                )
            return _print_project_listen_outcome(
                server_url, canonical_role, outcome_next, cfg_dir, session_id, client=client
            )

        watched_for_role = room_id if canonical_role == "developer" else None
        try:
            outcome_turn = client.listen_for_project(
                proj_id_str,
                role=canonical_role,
                watched_room_id=watched_for_role,
                overall_timeout_sec=timeout,
                claim_on_ready=claim,
            )
        except OpponentTimeoutError as exc:
            return _print_opponent_timeout(
                proj_url_str,
                role_raw,
                exc,
                claim=claim,
                server_url=server_url,
                is_project=True,
                explicit_watched_room_id=watched_for_role,
                client=client,
            )
        except ListenTimeoutError as exc:
            return _print_listen_timeout(
                proj_url_str,
                role_raw,
                exc,
                server_url=server_url,
                is_project=True,
                client=client,
            )
        return _print_project_listen_outcome(
            server_url, canonical_role, outcome_turn, cfg_dir, session_id, client=client
        )

    # Standalone room `--listen` handling:
    if turn["action"] == "done" and not replayed:
        return 0

    # On an idempotent replay where the partner/operator already replied (or closed), verify/claim and emit ball_ready!
    if is_room_ready_for_role(room, canonical_role):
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
            return _print_listen_timeout(
                room_url, role_raw, exc, server_url=server_url, client=client
            )
        if ok:
            out_send_rep_ready: dict[str, Any] = {
                "event": "ball_ready",
                "room_url": room_url,
                "room": _compact_primary_room(verified_room),
            }
            _attach_skill_update_if_any(out_send_rep_ready, client, server_url)
            print(
                json.dumps(
                    out_send_rep_ready,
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
        return _print_opponent_timeout(
            room_url, role_raw, exc, claim=claim, server_url=server_url, client=client
        )
    except ListenTimeoutError as exc:
        return _print_listen_timeout(
            room_url, role_raw, exc, server_url=server_url, client=client
        )

    out_send_ready: dict[str, Any] = {
        "event": "ball_ready",
        "room_url": room_url,
        "room": _compact_primary_room(ready_room),
    }
    _attach_skill_update_if_any(out_send_ready, client, server_url)
    print(
        json.dumps(
            out_send_ready,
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
    raw_target, def_kind = _pick_target_and_default_kind(
        args.room,
        getattr(args, "project", None),
        payload,
        "--room",
    )
    assert raw_target is not None
    explicit_room_id = _pick_opt_str(getattr(args, "room_id", None), payload, ("room_id",))
    role_raw = _pick_req_str(args.role, payload, ("role",), "--role")
    claim = _pick_bool(args.claim, payload, "claim", default=False)
    timeout = _pick_opt_float(args.timeout, payload, "timeout")
    after_timeout_id = _pick_opt_int(
        args.after_timeout_id,
        payload,
        ("after_timeout_id",),
    )

    server_url, target_kind, target_id = parse_any_target(
        raw_target, explicit_server, cfg_dir, default_kind=def_kind
    )
    token = load_auth_token(token_file, cfg_dir)
    client = ReviewClient(base_url=server_url, token=token)
    canonical_role = normalize_role(role_raw, "role")

    if target_kind == "project":
        project_id = target_id
        project_url = f"{server_url}/p/{project_id}"
        try:
            outcome = client.listen_for_project(
                project_id,
                role=canonical_role,
                watched_room_id=explicit_room_id,
                overall_timeout_sec=timeout,
                claim_on_ready=claim,
                ignore_timeout_msg_id=int(after_timeout_id or 0),
            )
        except OpponentTimeoutError as exc:
            return _print_opponent_timeout(
                project_url,
                role_raw,
                exc,
                claim=claim,
                server_url=server_url,
                is_project=True,
                explicit_watched_room_id=explicit_room_id,
                client=client,
            )
        except ListenTimeoutError as exc:
            return _print_listen_timeout(
                project_url,
                role_raw,
                exc,
                server_url=server_url,
                is_project=True,
                client=client,
            )
        return _print_project_listen_outcome(
            server_url, canonical_role, outcome, cfg_dir, session_id, client=client
        )

    room_id = target_id
    room_url = f"{server_url}/r/{room_id}"

    try:
        ready_room = client.listen_for_ball(
            room_id,
            role=canonical_role,
            overall_timeout_sec=timeout,
            claim_on_ready=claim,
            ignore_timeout_msg_id=int(after_timeout_id or 0),
        )
    except OpponentTimeoutError as exc:
        return _print_opponent_timeout(
            room_url, role_raw, exc, claim=claim, server_url=server_url, client=client
        )
    except ListenTimeoutError as exc:
        return _print_listen_timeout(
            room_url, role_raw, exc, server_url=server_url, client=client
        )

    out_ready: dict[str, Any] = {
        "event": "ball_ready",
        "room_url": room_url,
        "room": _compact_primary_room(ready_room),
    }
    if ready_room.get("project_id"):
        proj_l = client.pop_verified_project_for_room(
            str(ready_room["room_id"])
        ) or client.get_project(str(ready_room["project_id"]))
        out_ready.update(_project_view_fields(server_url, proj_l, ready_room))
    _attach_skill_update_if_any(out_ready, client, server_url)
    print(json.dumps(out_ready, ensure_ascii=False, indent=2), flush=True)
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
    raw_target, def_kind = _pick_target_and_default_kind(
        args.room_arg or args.room_opt,
        getattr(args, "project", None),
        payload,
        None,
    )
    role_raw = _pick_opt_str(args.role, payload, ("role",))
    token = load_auth_token(token_file, cfg_dir)

    if raw_target:
        server_url, target_kind, target_id = parse_any_target(
            raw_target, explicit_server, cfg_dir, default_kind=def_kind
        )
        client = ReviewClient(base_url=server_url, token=token)
        if target_kind == "project":
            proj = client.get_project(target_id)
            out_sp = _project_view_fields(server_url, proj, proj.get("active_room"), compact=False)
            _attach_skill_update_if_any(out_sp, client, server_url)
            print(json.dumps(out_sp, ensure_ascii=False, indent=2), flush=True)
            if role_raw is not None and session_id and isinstance(proj.get("active_room"), dict):
                canonical_role = normalize_role(role_raw, "role")
                ar = proj["active_room"]
                record_observed_turn_seq(
                    server_url,
                    str(ar["room_id"]),
                    canonical_role,
                    int(ar["turn_count"]),
                    cfg_dir,
                    last_operator_msg_id=int(proj.get("last_operator_msg_id", 0)),
                    session_id=session_id,
                )
            return 0

        room_id = target_id
        room = client.get_room(room_id)
        out_sr: dict[str, Any] = {"room_url": f"{server_url}/r/{room_id}", "room": room}
        if room.get("project_id"):
            proj_r = client.get_project(str(room["project_id"]))
            out_sr.update(_project_view_fields(server_url, proj_r, room, compact=False))
        _attach_skill_update_if_any(out_sr, client, server_url)
        print(json.dumps(out_sr, ensure_ascii=False, indent=2), flush=True)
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
    try:
        projects = client.list_projects()
    except RemoteAPIError as exc:
        if exc.status == 404:
            projects = []
        else:
            raise
    out_all: dict[str, Any] = {"server": server_url, "projects": projects, "rooms": rooms}
    _attach_skill_update_if_any(out_all, client, server_url)
    print(
        json.dumps(
            out_all,
            ensure_ascii=False,
            indent=2,
        ),
        flush=True,
    )
    return 0


def cmd_message(args: argparse.Namespace) -> int:
    payload = _load_payload_file(args.payload_file, "message", MESSAGE_PAYLOAD_KEYS)
    cfg_dir = default_config_dir()

    explicit_server = _pick_opt_str(args.server, payload, ("server",))
    token_file = _pick_opt_str(args.token_file, payload, ("token_file",))
    raw_target, def_kind = _pick_target_and_default_kind(
        args.room,
        getattr(args, "project", None),
        payload,
        "--room",
    )
    assert raw_target is not None
    text = _pick_req_str(args.text, payload, ("text",), "--text")
    author_name = _pick_opt_str(args.author, payload, ("author", "author_name"), default="Оператор") or "Оператор"
    target_role = _pick_opt_str(args.to, payload, ("to", "target_role"))
    explicit_req_id = _pick_opt_str(args.request_id, payload, ("request_id",))
    fresh_request = _pick_bool(
        getattr(args, "fresh_request", None),
        payload,
        "fresh_request",
        default=False,
    )

    server_url, target_kind, target_id = parse_any_target(
        raw_target, explicit_server, cfg_dir, default_kind=def_kind
    )
    token = load_auth_token(token_file, cfg_dir)
    client = ReviewClient(base_url=server_url, token=token)

    if target_kind == "project":
        project_id = target_id
        proj_msg_intent: dict[str, Any] = {
            "op": "project_message",
            "server": server_url,
            "project_id": project_id,
            "author_name": author_name,
            "text": text,
        }
        if target_role:
            proj_msg_intent["target_role"] = target_role
        req_id, journal_path, reused_pmsg_j = acquire_durable_request_id(
            intent=proj_msg_intent,
            explicit_request_id=explicit_req_id,
            prefix="op",
            config_dir=cfg_dir,
            server_url=server_url,
            room_id=project_id,
            fresh_request=fresh_request,
        )
        try:
            res_pm = client.send_project_operator_message(
                project_id=project_id,
                text=text,
                author_name=author_name,
                target_role=target_role,
                request_id=req_id,
            )
        except RemoteAPIError as exc:
            _handle_journal_on_remote_error(exc, journal_path, reused_pmsg_j, server_url)
            raise

        out_pm: dict[str, Any] = {
            "event": "operator_message_sent",
            "message": res_pm["message"],
            "replayed": bool(res_pm.get("replayed", False)),
            "request_id": req_id,
        }
        out_pm.update(_project_view_fields(server_url, res_pm["project"], res_pm.get("room")))
        _attach_skill_update_if_any(out_pm, client, server_url)
        print(json.dumps(out_pm, ensure_ascii=False), flush=True)
        clear_durable_request_id(journal_path)
        return 0

    room_id = target_id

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

    req_id, journal_path, reused_rmsg_j = acquire_durable_request_id(
        intent=intent,
        explicit_request_id=explicit_req_id,
        prefix="op",
        config_dir=cfg_dir,
        legacy_f83_intent=legacy_f83_msg,
        legacy_2f6_slot_and_intent=legacy_2f6_msg,
        server_url=server_url,
        room_id=room_id,
        fresh_request=fresh_request,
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
        _handle_journal_on_remote_error(exc, journal_path, reused_rmsg_j, server_url)
        raise

    out_rm: dict[str, Any] = {
        "event": "operator_message_sent",
        "room_id": room_id,
        "room_url": f"{server_url}/r/{room_id}",
        "message": res["message"],
        "replayed": bool(res.get("replayed", False)),
        "request_id": req_id,
    }
    _attach_skill_update_if_any(out_rm, client, server_url)
    print(
        json.dumps(
            out_rm,
            ensure_ascii=False,
        ),
        flush=True,
    )
    clear_durable_request_id(journal_path)
    return 0


def cmd_pause(args: argparse.Namespace) -> int:
    payload = _load_payload_file(args.payload_file, "pause", PAUSE_PAYLOAD_KEYS)
    cfg_dir = default_config_dir()
    explicit_server = _pick_opt_str(args.server, payload, ("server",))
    token_file = _pick_opt_str(args.token_file, payload, ("token_file",))
    raw_target, def_kind = _pick_target_and_default_kind(
        getattr(args, "room_opt", None),
        args.project_arg or getattr(args, "project", None),
        payload,
        "--project",
    )
    assert raw_target is not None
    reason = _pick_opt_str(getattr(args, "reason", None), payload, ("reason",))

    server_url, target_kind, target_id = parse_any_target(
        raw_target, explicit_server, cfg_dir, default_kind=def_kind
    )
    if target_kind != "project":
        raise ValueError(f"pause requires a project URL (/p/<project_id>), got {raw_target!r}")
    token = load_auth_token(token_file, cfg_dir)
    client = ReviewClient(base_url=server_url, token=token)
    res = client.pause_project(target_id, reason=reason)
    proj = res["project"]
    out: dict[str, Any] = {
        "event": "project_paused",
        "changed": bool(res.get("changed", False)),
    }
    out.update(_project_view_fields(server_url, proj, res.get("room")))
    _attach_skill_update_if_any(out, client, server_url)
    print(json.dumps(out, ensure_ascii=False, indent=2), flush=True)
    return 0


def cmd_resume(args: argparse.Namespace) -> int:
    payload = _load_payload_file(args.payload_file, "resume", RESUME_PAYLOAD_KEYS)
    cfg_dir = default_config_dir()
    explicit_server = _pick_opt_str(args.server, payload, ("server",))
    token_file = _pick_opt_str(args.token_file, payload, ("token_file",))
    raw_target, def_kind = _pick_target_and_default_kind(
        getattr(args, "room_opt", None),
        args.project_arg or getattr(args, "project", None),
        payload,
        "--project",
    )
    assert raw_target is not None

    server_url, target_kind, target_id = parse_any_target(
        raw_target, explicit_server, cfg_dir, default_kind=def_kind
    )
    if target_kind != "project":
        raise ValueError(f"resume requires a project URL (/p/<project_id>), got {raw_target!r}")
    token = load_auth_token(token_file, cfg_dir)
    client = ReviewClient(base_url=server_url, token=token)
    res = client.resume_project(target_id)
    proj = res["project"]
    out: dict[str, Any] = {
        "event": "project_resumed",
        "changed": bool(res.get("changed", False)),
    }
    out.update(_project_view_fields(server_url, proj, res.get("room")))
    _attach_skill_update_if_any(out, client, server_url)
    print(json.dumps(out, ensure_ascii=False, indent=2), flush=True)
    return 0


def cmd_sync_skill(args: argparse.Namespace) -> int:
    payload = _load_payload_file(args.payload_file, "sync-skill", SYNC_SKILL_PAYLOAD_KEYS)
    cfg_dir = default_config_dir()
    explicit_server = _pick_opt_str(args.server, payload, ("server",))
    bootstrap = _pick_bool(getattr(args, "bootstrap", None), payload, "bootstrap", default=False)
    server_url = resolve_server_url(explicit_server, cfg_dir)

    root = SKILL_REPO_ROOT
    updater = root / "scripts" / "update.py"
    if not updater.is_file():
        raise ValueError(f"updater script not found at {updater}")
    cmd = [sys.executable, "-B", str(updater), "--force", "--server", server_url]
    if bootstrap:
        cmd.append("--bootstrap-from-server")
    proc = subprocess.run(
        cmd,
        capture_output=True,
        text=True,
        timeout=20,
        check=False,
    )
    raw_out = (proc.stdout or "").strip()
    try:
        parsed = json.loads(raw_out) if raw_out else {"status": "skipped", "reason": "empty updater output"}
    except json.JSONDecodeError:
        parsed = {"status": "skipped", "reason": raw_out or "invalid updater output"}
    parsed["server"] = server_url
    print(json.dumps(parsed, ensure_ascii=False, indent=2), flush=True)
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
    p_start.add_argument("--project", default=None, help="Existing project URL (/p/<id>) to open the next review")
    p_start.add_argument("--project-id", default=None, help="Optional custom project slug when creating a new project")
    p_start.add_argument("--title", default=None, help="Short task or project title")
    p_start.add_argument("--review-title", default=None, help="Optional review room title inside a project")
    p_start.add_argument("--goal", default=None, help="Project goal (enables project mode when creating)")
    p_start.add_argument("--goal-spec", default=None, help="Formal project goal specification (Markdown)")
    p_start.add_argument("--goal-spec-file", default=None, help="Read formal goal specification from file")
    p_start.add_argument("--artifacts-file", default=None, help="Read JSON list of project artifacts from file")
    p_start.add_argument("--empty-artifacts", action="store_true", default=False)
    p_start.add_argument("--roadmap-file", action="append", default=None, help="Read JSON object {'outcomes': [...], 'steps': [...]} from file")
    p_start.add_argument("--outcomes-file", action="append", default=None, help="Read JSON list of project outcomes from file")
    p_start.add_argument("--steps-file", action="append", default=None, help="Read JSON list of project steps from file")
    p_start.add_argument("--step-updates-file", action="append", default=None, help="Read JSON list of partial step updates from file")
    p_start.add_argument("--step-status", dest="step_statuses", action="append", default=None, help="Set step status as 'key=(planned|in_progress)' (repeatable)")
    p_start.add_argument("--step-done", dest="done_steps", action="append", default=None, help="Mark step done as 'key::evidence' (repeatable)")
    p_start.add_argument("--step-defer", dest="deferred_steps", action="append", default=None, help="Defer step as 'key::reason' (repeatable)")
    p_start.add_argument("--empty-roadmap", action="store_true", default=False, help="Clear structured outcomes+steps roadmap (requires replacement map items)")
    p_start.add_argument("--findings-file", action="append", default=None, help="Read JSON list of initial room findings from file")
    p_start.add_argument("--finding", dest="open_findings", action="append", default=None, help="Open room finding as 'key::title' or 'key::(blocking|non_blocking)::title' (repeatable)")
    p_start.add_argument("--base-commit", default=None, help="Base Git commit hex SHA (7..64 hex chars) for this review")
    p_start.add_argument("--head-commit", default=None, help="Head Git commit hex SHA (7..64 hex chars) submitted by author")
    p_start.add_argument("--verification", default=None, help="1-line verification summary (tests/checks executed)")
    p_start.add_argument("--option", dest="options", action="append", default=None, help="Decision option for --action ask_operator (repeatable)")
    p_start.add_argument("--recommendation", default=None, help="Recommended option and 1-line rationale for --action ask_operator")
    p_start.add_argument("--current-stage", default=None, help="Current project stage")
    p_start.add_argument("--subtask", default=None, help="Initial active subtask")
    p_start.add_argument("--done-item", dest="done_items", action="append", default=None, help="Completed roadmap item (repeatable)")
    p_start.add_argument("--empty-done", action="store_true", default=False)
    p_start.add_argument("--remaining-item", dest="remaining_items", action="append", default=None, help="Remaining roadmap item (repeatable)")
    p_start.add_argument("--empty-remaining", action="store_true", default=False)
    p_start.add_argument("--deferred-item", dest="deferred_items", action="append", default=None, help="Deferred item as 'task::reason' (repeatable)")
    p_start.add_argument("--empty-deferred", action="store_true", default=False)
    p_start.add_argument("--expected-state-version", type=int, default=None, help="Expected project state_version when opening a new review")
    p_start.add_argument("--final-review", action="store_true", default=None, help="Mark this review as the final project review")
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
    p_start.add_argument(
        "--fresh-request",
        action="store_true",
        default=None,
        help="Discard any saved pending request_id journal for this command and generate a fresh request_id",
    )
    p_start.add_argument("--claim", dest="claim", action="store_true", default=None)
    p_start.add_argument("--no-claim", dest="claim", action="store_false", default=None)
    p_start.add_argument("--listen", action="store_true", default=None, help="Listen on SSE stream after sending first step")
    p_start.add_argument("--timeout", type=float, default=None)

    p_join = sub.add_parser("join", parents=[common])
    p_join.add_argument("room", nargs="?", default=None, help="Room (/r/<id>) or Project (/p/<id>) URL")
    p_join.add_argument("--room", dest="room_opt", default=None, help="Room or Project URL")
    p_join.add_argument("--project", default=None, help="Project URL (/p/<id>) or project_id")
    p_join.add_argument("--payload-file", default=None, help="JSON file with join arguments")
    p_join.add_argument("--client", default=None, help="Your model/chat name")
    p_join.add_argument("--role", choices=ROLE_CHOICES, default=None)
    p_join.add_argument("--subtask", default=None, help="Optional subtask update if ball already belongs to role")
    p_join.add_argument("--claim", dest="claim", action="store_true", default=None)
    p_join.add_argument("--no-claim", dest="claim", action="store_false", default=None)
    p_join.add_argument("--listen", action="store_true", default=None, help="Wait via SSE if ball is still with partner")
    p_join.add_argument("--timeout", type=float, default=None)

    p_prog = sub.add_parser("progress", parents=[common])
    p_prog.add_argument("--payload-file", default=None, help="JSON file with progress/subtask arguments")
    p_prog.add_argument("--room", default=None, help="Room or Project URL")
    p_prog.add_argument("--project", default=None, help="Project URL (/p/<id>) or project_id")
    p_prog.add_argument("--room-id", default=None, help="Specific review room_id when updating turn progress on a project")
    p_prog.add_argument("--role", default=None, choices=ROLE_CHOICES)
    p_prog.add_argument("--expected-seq", type=int, default=None, help="Current turn_count being worked on")
    p_prog.add_argument("--expected-state-version", type=int, default=None, help="Expected project state_version when updating roadmap")
    p_prog.add_argument("--subtask", default=None, help="Concrete subtask currently being solved")
    p_prog.add_argument("--current-stage", default=None, help="Current project stage")
    p_prog.add_argument("--goal", default=None, help="Updated 1-line project goal")
    p_prog.add_argument("--goal-spec", default=None, help="Updated formal project goal specification")
    p_prog.add_argument("--goal-spec-file", default=None, help="Read formal goal specification from file")
    p_prog.add_argument("--artifacts-file", default=None, help="Read JSON list of project artifacts from file")
    p_prog.add_argument("--empty-artifacts", action="store_true", default=False)
    p_prog.add_argument("--roadmap-file", action="append", default=None, help="Read JSON object {'outcomes': [...], 'steps': [...]} from file")
    p_prog.add_argument("--outcomes-file", action="append", default=None, help="Read JSON list of project outcomes from file")
    p_prog.add_argument("--steps-file", action="append", default=None, help="Read JSON list of project steps from file")
    p_prog.add_argument("--step-updates-file", action="append", default=None, help="Read JSON list of partial step updates from file")
    p_prog.add_argument("--step-status", dest="step_statuses", action="append", default=None, help="Set step status as 'key=(planned|in_progress)' (repeatable)")
    p_prog.add_argument("--step-done", dest="done_steps", action="append", default=None, help="Mark step done as 'key::evidence' (repeatable)")
    p_prog.add_argument("--step-defer", dest="deferred_steps", action="append", default=None, help="Defer step as 'key::reason' (repeatable)")
    p_prog.add_argument("--empty-roadmap", action="store_true", default=False, help="Clear structured outcomes+steps roadmap (requires replacement map items)")
    p_prog.add_argument("--findings-file", action="append", default=None, help="Read JSON list of room finding updates from file")
    p_prog.add_argument("--finding", dest="open_findings", action="append", default=None, help="Open room finding as 'key::title' or 'key::(blocking|non_blocking)::title'")
    p_prog.add_argument("--address-finding", dest="addressed_findings", action="append", default=None, help="Mark finding addressed by author as 'key::resolution'")
    p_prog.add_argument("--verify-finding", dest="verified_findings", action="append", default=None, help="Mark finding verified by reviewer as 'key' or 'key::note'")
    p_prog.add_argument("--reopen-finding", dest="reopened_findings", action="append", default=None, help="Reopen finding by reviewer as 'key' or 'key::reason'")
    p_prog.add_argument("--dismiss-finding", dest="dismissed_findings", action="append", default=None, help="Dismiss finding by reviewer as 'key::reason'")
    p_prog.add_argument("--done-item", dest="done_items", action="append", default=None)
    p_prog.add_argument("--empty-done", action="store_true", default=False)
    p_prog.add_argument("--remaining-item", dest="remaining_items", action="append", default=None)
    p_prog.add_argument("--empty-remaining", action="store_true", default=False)
    p_prog.add_argument("--deferred-item", dest="deferred_items", action="append", default=None)
    p_prog.add_argument("--empty-deferred", action="store_true", default=False)
    p_prog.add_argument("--final-review", dest="final_review", action="store_true", default=None)
    p_prog.add_argument("--not-final-review", dest="final_review", action="store_false", default=None)
    p_prog.add_argument("--wait-external", dest="wait_external", action="store_true", default=None, help="Explicitly park author between reviews waiting for an external event or operator message")
    p_prog.add_argument("--claim", dest="claim", action="store_true", default=None)
    p_prog.add_argument("--no-claim", dest="claim", action="store_false", default=None)
    p_prog.add_argument("--client", default=None, help="Optional client display name")
    p_prog.add_argument("--request-id", default=None)
    p_prog.add_argument(
        "--fresh-request",
        action="store_true",
        default=None,
        help="Discard any saved pending request_id journal for this command and generate a fresh request_id",
    )

    p_send = sub.add_parser("send", parents=[common])
    p_send.add_argument("--payload-file", default=None, help="JSON file with send arguments")
    p_send.add_argument("--room", default=None, help="Room or Project URL")
    p_send.add_argument("--project", default=None, help="Project URL (/p/<id>) or project_id")
    p_send.add_argument("--room-id", default=None, help="Specific review room_id when sending a turn via /p/<id>")
    p_send.add_argument("--role", default=None, choices=ROLE_CHOICES)
    p_send.add_argument("--expected-seq", type=int, default=None, help="Turn count this reply answers")
    p_send.add_argument("--expected-state-version", type=int, default=None, help="Expected project state_version")
    p_send.add_argument("--seen-operator-msg", type=int, default=None, help="Highest operator message ID already read")
    p_send.add_argument("--subtask", default=None, help="Updated shared subtask formulation")
    p_send.add_argument("--current-stage", default=None, help="Updated project stage")
    p_send.add_argument("--goal", default=None, help="Updated 1-line project goal")
    p_send.add_argument("--goal-spec", default=None, help="Updated formal project goal specification")
    p_send.add_argument("--goal-spec-file", default=None, help="Read formal goal specification from file")
    p_send.add_argument("--artifacts-file", default=None, help="Read JSON list of project artifacts from file")
    p_send.add_argument("--empty-artifacts", action="store_true", default=False)
    p_send.add_argument("--roadmap-file", action="append", default=None, help="Read JSON object {'outcomes': [...], 'steps': [...]} from file")
    p_send.add_argument("--outcomes-file", action="append", default=None, help="Read JSON list of project outcomes from file")
    p_send.add_argument("--steps-file", action="append", default=None, help="Read JSON list of project steps from file")
    p_send.add_argument("--step-updates-file", action="append", default=None, help="Read JSON list of partial step updates from file")
    p_send.add_argument("--step-status", dest="step_statuses", action="append", default=None, help="Set step status as 'key=(planned|in_progress)' (repeatable)")
    p_send.add_argument("--step-done", dest="done_steps", action="append", default=None, help="Mark step done as 'key::evidence' (repeatable)")
    p_send.add_argument("--step-defer", dest="deferred_steps", action="append", default=None, help="Defer step as 'key::reason' (repeatable)")
    p_send.add_argument("--empty-roadmap", action="store_true", default=False, help="Clear structured outcomes+steps roadmap (requires replacement map items)")
    p_send.add_argument(
        "--verify-artifact",
        dest="verified_artifact_keys",
        action="append",
        default=None,
        help="Artifact key verified by reviewer (repeatable)",
    )
    p_send.add_argument("--findings-file", action="append", default=None, help="Read JSON list of room finding updates from file")
    p_send.add_argument("--finding", dest="open_findings", action="append", default=None, help="Open room finding as 'key::title' or 'key::(blocking|non_blocking)::title'")
    p_send.add_argument("--address-finding", dest="addressed_findings", action="append", default=None, help="Mark finding addressed by author as 'key::resolution'")
    p_send.add_argument("--verify-finding", dest="verified_findings", action="append", default=None, help="Mark finding verified by reviewer as 'key' or 'key::note'")
    p_send.add_argument("--reopen-finding", dest="reopened_findings", action="append", default=None, help="Reopen finding by reviewer as 'key' or 'key::reason'")
    p_send.add_argument("--dismiss-finding", dest="dismissed_findings", action="append", default=None, help="Dismiss finding by reviewer as 'key::reason'")
    p_send.add_argument("--base-commit", default=None, help="Base Git commit hex SHA (7..64 hex chars, author)")
    p_send.add_argument("--head-commit", default=None, help="Head Git commit hex SHA (7..64 hex chars) submitted by author")
    p_send.add_argument("--reviewed-commit", default=None, help="Git commit hex SHA (7..64 hex chars) verified by reviewer")
    p_send.add_argument("--verification", default=None, help="1-line verification summary (tests/checks executed)")
    p_send.add_argument("--option", dest="options", action="append", default=None, help="Decision option for --action ask_operator (repeatable)")
    p_send.add_argument("--recommendation", default=None, help="Recommended option and 1-line rationale for --action ask_operator")
    p_send.add_argument("--done-item", dest="done_items", action="append", default=None)
    p_send.add_argument("--empty-done", action="store_true", default=False)
    p_send.add_argument("--remaining-item", dest="remaining_items", action="append", default=None)
    p_send.add_argument("--empty-remaining", action="store_true", default=False)
    p_send.add_argument("--deferred-item", dest="deferred_items", action="append", default=None)
    p_send.add_argument("--empty-deferred", action="store_true", default=False)
    p_send.add_argument("--final-review", dest="final_review", action="store_true", default=None)
    p_send.add_argument("--not-final-review", dest="final_review", action="store_false", default=None)
    p_send.add_argument("--summary", default=None, help="1-line human summary: what was done or reviewed")
    p_send.add_argument("--next", default=None, help="1-line human summary: what remains or next review point")
    p_send.add_argument(
        "--action",
        choices=["review", "return", "ask_operator", "done", "complete_project"],
        default=None,
    )
    p_send.add_argument("--client", default=None, help="Optional client display name")
    p_send.add_argument("--details", default=None, help="Technical details for partner model")
    p_send.add_argument("--details-file", default=None, help="Read technical details from file")
    p_send.add_argument("--stdin", dest="read_stdin", action="store_true", default=None)
    p_send.add_argument("--request-id", default=None)
    p_send.add_argument(
        "--fresh-request",
        action="store_true",
        default=None,
        help="Discard any saved pending request_id journal for this command and generate a fresh request_id",
    )
    p_send.add_argument("--claim", dest="claim", action="store_true", default=None)
    p_send.add_argument("--no-claim", dest="claim", action="store_false", default=None)
    p_send.add_argument("--listen", action="store_true", default=None, help="Listen via SSE push for the partner's reply")
    p_send.add_argument("--timeout", type=float, default=None)

    p_listen = sub.add_parser("listen", parents=[common])
    p_listen.add_argument("--payload-file", default=None, help="JSON file with listen arguments")
    p_listen.add_argument("--room", default=None, help="Room or Project URL")
    p_listen.add_argument("--project", default=None, help="Project URL (/p/<id>) or project_id")
    p_listen.add_argument("--room-id", default=None, help="Specific review room_id to await on /p/<id>")
    p_listen.add_argument("--role", default=None, choices=ROLE_CHOICES)
    p_listen.add_argument("--claim", dest="claim", action="store_true", default=None)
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
    p_status.add_argument("--project", default=None)
    p_status.add_argument("--role", choices=ROLE_CHOICES, default=None, help="Record observed state when --session is set")
    p_status.add_argument("--payload-file", default=None, help="JSON file with status arguments")

    p_msg = sub.add_parser("message", parents=[common])
    p_msg.add_argument("--payload-file", default=None, help="JSON file with operator message arguments")
    p_msg.add_argument("--room", default=None, help="Room or Project URL")
    p_msg.add_argument("--project", default=None, help="Project URL (/p/<id>) or project_id")
    p_msg.add_argument("--text", default=None, help="Shared message text for models")
    p_msg.add_argument("--author", default=None, help="Operator display name")
    p_msg.add_argument("--to", choices=["both", "author", "reviewer"], default=None, help="Optional recipient role")
    p_msg.add_argument("--request-id", default=None)
    p_msg.add_argument(
        "--fresh-request",
        action="store_true",
        default=None,
        help="Discard any saved pending request_id journal for this command and generate a fresh request_id",
    )

    p_pause = sub.add_parser("pause", parents=[common])
    p_pause.add_argument("project_arg", nargs="?", default=None, help="Project URL (/p/<id>)")
    p_pause.add_argument("--project", default=None, help="Project URL (/p/<id>)")
    p_pause.add_argument("--room", dest="room_opt", default=None)
    p_pause.add_argument("--reason", default=None, help="Optional pause reason shown on the project card")
    p_pause.add_argument("--payload-file", default=None)

    p_resume = sub.add_parser("resume", parents=[common])
    p_resume.add_argument("project_arg", nargs="?", default=None, help="Project URL (/p/<id>)")
    p_resume.add_argument("--project", default=None, help="Project URL (/p/<id>)")
    p_resume.add_argument("--room", dest="room_opt", default=None)
    p_resume.add_argument("--payload-file", default=None)

    p_sync = sub.add_parser("sync-skill", parents=[common])
    p_sync.add_argument("--bootstrap", action="store_true", default=None, help="Bootstrap manifest on a clean non-Git skill dir")
    p_sync.add_argument("--payload-file", default=None)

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
    if args.cmd == "pause":
        return cmd_pause(args)
    if args.cmd == "resume":
        return cmd_resume(args)
    if args.cmd == "sync-skill":
        return cmd_sync_skill(args)
    return 1


if __name__ == "__main__":
    raise SystemExit(main())
