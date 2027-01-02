"""SQLite persistence, consistent snapshots, and SSE notification store for Cross-Review rooms."""

from __future__ import annotations

from contextlib import contextmanager
import hashlib
import hmac
import http.client
import io
import json
import logging
from pathlib import Path
import re
import secrets
import sqlite3
import ssl
import threading
import time
from typing import Any, Callable, Iterator, Mapping
from urllib.parse import urlparse, urlsplit
import uuid

LOGGER = logging.getLogger("xreview.store")

ROOM_ID_RE = re.compile(r"^[A-Za-z0-9._-]{2,64}$")
MENTION_TOKEN_RE = re.compile(r"(?:^|\s)@([A-Za-zА-Яа-яЁё0-9._-]+)")
ROOM_ID_ALPHABET = "abcdefghjkmnpqrstuvwxyz23456789"
ROLES = frozenset({"developer", "reviewer"})
ROLE_CHOICES = ("author", "developer", "reviewer")
OPERATOR_TARGETS = frozenset({"both", "author", "reviewer"})
DEVELOPER_ACTIONS = frozenset({"review", "ask_operator", "done"})
REVIEWER_ACTIONS = frozenset({"return", "ask_operator", "done"})
BALL_STATES = frozenset({"developer", "reviewer", "operator_dev", "operator_rev", "done"})

MAX_TITLE_CHARS = 200
MAX_GOAL_CHARS = 1_000
MAX_GOAL_SPEC_CHARS = 4_000
MAX_SUBTASK_CHARS = 300
MAX_MAP_ITEM_CHARS = 300
MAX_DEFERRED_REASON_CHARS = 360
MAX_MAP_ITEMS = 100
MAX_CLIENT_CHARS = 80
MAX_SUMMARY_CHARS = 400
MAX_DETAILS_CHARS = 65_536
MAX_OPERATOR_MSG_CHARS = 8_192
MAX_PAUSE_REASON_CHARS = 400

MAX_ARTIFACTS = 30
MAX_ARTIFACT_KEY_CHARS = 64
MAX_ARTIFACT_TITLE_CHARS = 200
MAX_ARTIFACT_SUMMARY_CHARS = 400
MAX_ARTIFACT_LOCATION_CHARS = 300
MAX_ARTIFACT_CONTENT_CHARS = 16_000
ARTIFACT_KEY_RE = re.compile(r"^[A-Za-z0-9._-]{1,64}$")
ARTIFACT_STATUSES = frozenset({"planned", "in_progress", "ready", "verified"})
UNFINISHED_ARTIFACT_STATUSES = frozenset({"planned", "in_progress"})

MAX_OUTCOMES = 12
MAX_OUTCOME_TITLE_CHARS = 200
MAX_OUTCOME_RESULT_CHARS = 400
MAX_OUTCOME_CHECK_CHARS = 400

MAX_PLAN_STEPS = 80
MAX_STEP_TITLE_CHARS = 200
MAX_STEP_TRACK_CHARS = 80
MAX_STEP_VALUE_CHARS = 360
MAX_STEP_CHECK_CHARS = 360
MAX_STEP_EVIDENCE_CHARS = 360
MAX_STEP_DEFER_REASON_CHARS = 360

STEP_STATUSES = frozenset({"planned", "in_progress", "done", "deferred"})
UNFINISHED_STEP_STATUSES = frozenset({"planned", "in_progress"})
STEP_DETAILS = frozenset({"detailed", "sketch"})
OUTCOME_DERIVED_STATUSES = frozenset(
    {"done", "awaiting_artifact", "in_progress", "ready", "sketch", "blocked", "deferred"}
)
ALLOWED_OUTCOME_INPUT_KEYS = frozenset(
    {
        "key",
        "title",
        "result",
        "check",
        "artifact_keys",
        "index",
        "status",
        "progress_pct",
        "total_steps",
        "active_steps",
        "done_steps",
        "in_progress_steps",
        "ready_steps",
        "blocked_steps",
        "sketch_steps",
        "sketch_total_steps",
        "deferred_steps",
        "unready_artifact_keys",
    }
)
ALLOWED_STEP_INPUT_KEYS = frozenset(
    {
        "key",
        "outcome_key",
        "title",
        "status",
        "detail",
        "track",
        "value",
        "check",
        "evidence",
        "defer_reason",
        "depends_on",
        "requires_artifacts",
        "produces_artifacts",
        "updated_at",
        "index",
        "effective_status",
        "unmet_step_keys",
        "deferred_blocker_keys",
        "unmet_artifact_keys",
        "external_artifact_keys",
        "unlocks_step_keys",
    }
)

MAX_FINDINGS = 50
MAX_FINDING_KEY_CHARS = 64
MAX_FINDING_TITLE_CHARS = 240
MAX_FINDING_LOCATION_CHARS = 300
MAX_FINDING_RESOLUTION_CHARS = 600
FINDING_SEVERITIES = frozenset({"blocking", "non_blocking"})
FINDING_STATUSES = frozenset({"open", "addressed", "verified", "dismissed"})
UNRESOLVED_FINDING_STATUSES = frozenset({"open", "addressed"})
ALLOWED_FINDING_PATCH_KEYS = frozenset(
    {
        "key",
        "severity",
        "title",
        "location",
        "status",
        "resolution",
        "opened_by",
        "opened_turn_seq",
        "updated_turn_seq",
        "addressed_commit",
        "verified_commit",
        "updated_at",
    }
)

MAX_COMMIT_REF_CHARS = 64
MAX_VERIFICATION_CHARS = 240
HEX_COMMIT_RE = re.compile(r"^[0-9A-Fa-f]{7,64}$")

DEFAULT_OPPONENT_TIMEOUT_SEC = 4 * 3600.0
DEFAULT_PICKUP_TIMEOUT_SEC = 15 * 60.0
DEFAULT_STALL_THRESHOLD_SEC = 30 * 60.0
DEFAULT_WEBHOOK_TIMEOUT_SEC = 5.0
DEFAULT_WEBHOOK_MAX_ATTEMPTS = 3
DEFAULT_WEBHOOK_RETRY_BASE_SEC = 2.0

MAX_ASK_OPTIONS = 8
MAX_ASK_OPTION_CHARS = 280
MAX_RECOMMENDATION_CHARS = 400
DEV_WORK_STATES = frozenset({"waiting_pickup", "working", "waiting_external"})
ACTIVITY_STATES = frozenset(
    {
        "working",
        "waiting_pickup",
        "waiting_operator",
        "waiting_operator_pickup",
        "listening_idle",
        "paused",
        "stalled",
        "completed",
    }
)


def _clean_webhook_url(value: str | None, field_name: str) -> str:
    if value is None:
        return ""
    if not isinstance(value, str):
        raise ValueError(f"{field_name} must be a string")
    trimmed = value.strip()
    if not trimmed:
        return ""
    if any(ch.isspace() for ch in trimmed):
        raise ValueError(f"{field_name} must not contain whitespace")
    parsed = urlsplit(trimmed)
    if parsed.scheme not in ("http", "https") or not parsed.hostname:
        raise ValueError(f"{field_name} must be a valid http:// or https:// URL")
    try:
        _ = parsed.port
    except ValueError as exc:
        raise ValueError(f"{field_name} has an invalid port: {exc}") from exc
    if parsed.fragment or "#" in trimmed:
        raise ValueError(f"{field_name} must not contain a URL fragment ('#')")
    return trimmed


def _clean_public_base_url(value: str | None, field_name: str = "public_base_url") -> str:
    cleaned = _clean_webhook_url(value, field_name)
    if not cleaned:
        return ""
    parsed = urlparse(cleaned)
    if parsed.query or "?" in cleaned or parsed.params or ";" in cleaned:
        raise ValueError(
            f"{field_name} must not contain query parameters ('?') or path parameters (';')"
        )
    return cleaned.rstrip("/")


def _apply_public_base_url(payload_obj: dict[str, Any], base_url: str) -> dict[str, Any]:
    out = dict(payload_obj)
    for path_key, url_key in (
        ("target_path", "target_url"),
        ("project_path", "project_url"),
        ("room_path", "room_url"),
    ):
        pval = out.get(path_key)
        if base_url and isinstance(pval, str) and pval.startswith("/"):
            out[url_key] = f"{base_url}{pval}"
        else:
            out[url_key] = None
    return out


class _DeadlineSocketIO(io.RawIOBase):
    """Enforce a hard monotonic wall-clock deadline across every buffered socket read."""

    def __init__(self, sock: Any, deadline: float) -> None:
        self._sock = sock
        self._deadline = deadline

    def readable(self) -> bool:
        return True

    def readinto(self, b: Any) -> int | None:
        if self.closed:
            raise ValueError("I/O operation on closed file.")
        rem = self._deadline - time.monotonic()
        if rem <= 0:
            raise TimeoutError("webhook HTTP timeout exceeded")
        self._sock.settimeout(rem)
        return int(self._sock.recv_into(b))


class _DeadlineSocketProxy:
    """Wrap an HTTPConnection socket so both request writes and response line reads obey one deadline."""

    def __init__(self, sock: Any, deadline: float) -> None:
        self._sock = sock
        self._deadline = deadline

    def sendall(self, data: Any, *args: Any) -> Any:
        rem = self._deadline - time.monotonic()
        if rem <= 0:
            raise TimeoutError("webhook HTTP timeout exceeded")
        self._sock.settimeout(rem)
        return self._sock.sendall(data, *args)

    def makefile(self, mode: str = "rb", buffering: int = -1, **kwargs: Any) -> Any:
        raw = _DeadlineSocketIO(self._sock, self._deadline)
        buf_size = buffering if (isinstance(buffering, int) and buffering > 0) else io.DEFAULT_BUFFER_SIZE
        return io.BufferedReader(raw, buffer_size=buf_size)

    def close(self) -> None:
        self._sock.close()

    def __getattr__(self, name: str) -> Any:
        return getattr(self._sock, name)


def _default_webhook_sender(
    url: str,
    headers: dict[str, str],
    body: bytes,
    timeout: float,
) -> tuple[int, str]:
    total_timeout = max(0.01, float(timeout))
    deadline = time.monotonic() + total_timeout
    parsed = urlsplit(url)
    if parsed.scheme not in ("http", "https") or not parsed.hostname:
        raise ValueError(f"invalid webhook URL: {url!r}")
    host = parsed.hostname
    port = parsed.port
    target_uri = (parsed.path or "/") + (f"?{parsed.query}" if parsed.query else "")

    rem_conn = deadline - time.monotonic()
    if rem_conn <= 0:
        raise TimeoutError("webhook HTTP timeout exceeded before connect")

    if parsed.scheme == "https":
        conn: http.client.HTTPConnection = http.client.HTTPSConnection(
            host,
            port,
            timeout=rem_conn,
            context=ssl.create_default_context(),
        )
    else:
        conn = http.client.HTTPConnection(host, port, timeout=rem_conn)

    raw_sock: Any = None
    resp: http.client.HTTPResponse | None = None
    try:
        conn.connect()
        raw_sock = conn.sock
        if raw_sock is not None:
            conn.sock = _DeadlineSocketProxy(raw_sock, deadline)  # type: ignore[assignment]
        conn.putrequest("POST", target_uri, skip_accept_encoding=True)
        has_clen = False
        for h_key, h_val in headers.items():
            if h_key.lower() == "content-length":
                has_clen = True
            conn.putheader(h_key, h_val)
        if not has_clen:
            conn.putheader("Content-Length", str(len(body)))
        conn.endheaders(body)

        resp = conn.getresponse()
        status = int(resp.status)
        # Complete 2xx deliveries immediately upon receiving status + headers so a delayed optional body never triggers retries.
        if 200 <= status < 300:
            return status, ""

        snippet = ""
        if deadline - time.monotonic() > 0.001:
            try:
                snippet = resp.read(512).decode("utf-8", errors="replace").strip()
            except (TimeoutError, OSError, http.client.HTTPException):
                snippet = ""
        return status, snippet
    finally:
        if resp is not None:
            try:
                resp.close()
            except OSError:
                pass
        try:
            conn.close()
        except OSError:
            pass
        if raw_sock is not None:
            try:
                raw_sock.close()
            except OSError:
                pass


def _classify_operator_notification(
    event_type: str,
    room_view: Mapping[str, Any] | None,
) -> str | None:
    if event_type == "turn_ask_operator":
        return "ask_operator"
    if event_type in ("room_created", "review_started") and isinstance(room_view, Mapping):
        if room_view.get("ball") in ("operator_dev", "operator_rev"):
            return "ask_operator"
    if event_type == "pickup_timeout":
        return "pickup_timeout"
    if event_type == "opponent_timeout":
        return "opponent_timeout"
    if event_type in ("project_approved", "project_closed_by_author"):
        return "project_completed"
    return None


def _format_timeout_duration(seconds: float) -> str:
    sec = max(1, int(round(seconds)))
    if sec >= 3600 and sec % 3600 == 0:
        return f"{sec // 3600} ч"
    if sec >= 3600:
        return f"{seconds / 3600.0:.1f} ч"
    if sec >= 60 and sec % 60 == 0:
        return f"{sec // 60} мин"
    return f"{sec} с"


class ValidationError(Exception):
    """Raised when an input field violates room or turn constraints (HTTP 400)."""


class AuthError(Exception):
    """Raised when a bearer token or session cookie is missing or invalid (HTTP 401)."""


class NotFoundError(Exception):
    """Raised when a requested room does not exist (HTTP 404)."""


class ConflictError(Exception):
    """Raised on turn sequence, turn ownership, closed room, or idempotency conflicts (HTTP 409)."""

    def __init__(self, code: str, message: str) -> None:
        super().__init__(message)
        self.code = code
        self.message = message


def normalize_role(value: Any, field_name: str = "role") -> str:
    if value == "author" or value == "developer":
        return "developer"
    if value == "reviewer":
        return "reviewer"
    raise ValidationError(f"{field_name} must be 'author' ('developer') or 'reviewer'")


def own_pause_ball(canonical_role: str) -> str:
    return "operator_dev" if canonical_role == "developer" else "operator_rev"


def actionable_balls_for_role(canonical_role: str) -> frozenset[str]:
    return frozenset({canonical_role, own_pause_ball(canonical_role), "done"})


def compute_work_state(
    ball: str,
    turn_count: int,
    ball_claimed_turn_seq: int | None,
) -> str:
    if ball == "done":
        return "done"
    if ball in ("operator_dev", "operator_rev"):
        return "paused"
    if ball_claimed_turn_seq is not None and int(ball_claimed_turn_seq) == int(turn_count):
        return "in_progress"
    return "handed_off"


def _handle_slug(name: str) -> str:
    collapsed = "-".join((name or "").strip().split())
    cleaned = re.sub(r"[^A-Za-zА-Яа-яЁё0-9._-]", "", collapsed)
    return cleaned.lower()


def resolve_operator_message_target(
    text: str,
    explicit_target: Any,
    developer_client: str,
    reviewer_client: str,
) -> str:
    if explicit_target is not None:
        if not isinstance(explicit_target, str):
            raise ValidationError("target_role must be a string")
        norm = explicit_target.strip().lower()
        if norm in ("both", "all"):
            return "both"
        if norm in ("author", "developer"):
            return "author"
        if norm == "reviewer":
            return "reviewer"
        raise ValidationError("target_role must be 'both', 'author', or 'reviewer'")

    tokens = [m.group(1).lower() for m in MENTION_TOKEN_RE.finditer(text or "")]
    if not tokens:
        return "both"
    if any(tok in ("all", "both", "все", "оба", "обеим", "всем") for tok in tokens):
        return "both"

    dev_low = (developer_client or "").strip().lower()
    rev_low = (reviewer_client or "").strip().lower()
    dev_slug = _handle_slug(developer_client)
    rev_slug = _handle_slug(reviewer_client)
    reserved_for_dev = {"reviewer", "ревьюер", "ревьюеру", "all", "both", "все", "оба", "обеим", "всем"}
    reserved_for_rev = {"author", "developer", "автор", "автору", "all", "both", "все", "оба", "обеим", "всем"}
    colliding_names = bool(
        dev_low
        and rev_low
        and (dev_low == rev_low or (dev_slug and rev_slug and dev_slug == rev_slug))
    )

    author_aliases = {"author", "developer", "автор", "автору"}
    reviewer_aliases = {"reviewer", "ревьюер", "ревьюеру"}
    if not colliding_names:
        if dev_low and dev_low not in reserved_for_dev:
            author_aliases.add(dev_low)
        if dev_slug and dev_slug not in reserved_for_dev:
            author_aliases.add(dev_slug)
        if rev_low and rev_low not in reserved_for_rev:
            reviewer_aliases.add(rev_low)
        if rev_slug and rev_slug not in reserved_for_rev:
            reviewer_aliases.add(rev_slug)

    hit_author = any(tok in author_aliases for tok in tokens)
    hit_reviewer = any(tok in reviewer_aliases for tok in tokens)
    if hit_author and not hit_reviewer:
        return "author"
    if hit_reviewer and not hit_author:
        return "reviewer"
    return "both"


def _is_strict_non_negative_int(value: Any) -> bool:
    return not isinstance(value, bool) and isinstance(value, int) and value >= 0


def _hash_token(token: str) -> str:
    return hashlib.sha256(token.encode("utf-8")).hexdigest()


def _clean_required_line(value: Any, field_name: str, max_chars: int) -> str:
    if not isinstance(value, str):
        raise ValidationError(f"{field_name} must be a string")
    collapsed = " ".join(value.strip().split())
    if not collapsed:
        raise ValidationError(f"{field_name} must not be empty")
    if len(collapsed) > max_chars:
        raise ValidationError(f"{field_name} exceeds {max_chars} characters")
    return collapsed


def _clean_optional_text(value: Any, field_name: str, max_chars: int) -> str:
    if value is None:
        return ""
    if not isinstance(value, str):
        raise ValidationError(f"{field_name} must be a string")
    trimmed = value.strip()
    if len(trimmed) > max_chars:
        raise ValidationError(f"{field_name} exceeds {max_chars} characters")
    return trimmed


def _clean_optional_request_id(value: Any) -> str | None:
    if value is None:
        return None
    if not isinstance(value, str):
        raise ValidationError("request_id must be a string")
    cleaned = value.strip()
    if not cleaned:
        return None
    if len(cleaned) > 128:
        raise ValidationError("request_id must be 1..128 characters")
    return cleaned


def _clean_request_id(value: Any) -> str:
    cleaned = _clean_optional_request_id(value)
    if cleaned is None:
        return f"req-{uuid.uuid4().hex}"
    return cleaned


def _payload_digest(payload: dict[str, Any]) -> str:
    canonical = json.dumps(payload, sort_keys=True, separators=(",", ":"), ensure_ascii=False)
    return hashlib.sha256(canonical.encode("utf-8")).hexdigest()


def _clean_map_items(
    value: Any,
    field_name: str,
    allow_empty: bool = True,
) -> list[str]:
    if not isinstance(value, list):
        raise ValidationError(f"{field_name} must be a list of strings")
    if len(value) > MAX_MAP_ITEMS:
        raise ValidationError(f"{field_name} exceeds maximum of {MAX_MAP_ITEMS} items")
    cleaned: list[str] = []
    for idx, item in enumerate(value):
        line = _clean_required_line(item, f"{field_name}[{idx}]", MAX_MAP_ITEM_CHARS)
        cleaned.append(line)
    if not allow_empty and not cleaned:
        raise ValidationError(f"{field_name} must contain at least one item")
    return cleaned


def _clean_deferred_items(value: Any) -> list[dict[str, str]]:
    if value is None:
        return []
    if not isinstance(value, list):
        raise ValidationError("deferred_items must be a list of {item, reason} objects")
    if len(value) > MAX_MAP_ITEMS:
        raise ValidationError(f"deferred_items exceeds maximum of {MAX_MAP_ITEMS} items")
    cleaned: list[dict[str, str]] = []
    for idx, entry in enumerate(value):
        if not isinstance(entry, dict):
            raise ValidationError(f"deferred_items[{idx}] must be an object with 'item' and 'reason'")
        item_txt = _clean_required_line(
            entry.get("item"),
            f"deferred_items[{idx}].item",
            MAX_MAP_ITEM_CHARS,
        )
        reason_txt = _clean_required_line(
            entry.get("reason"),
            f"deferred_items[{idx}].reason",
            MAX_DEFERRED_REASON_CHARS,
        )
        cleaned.append({"item": item_txt, "reason": reason_txt})
    return cleaned


def _normalize_legacy_list_for_hash(
    has_field: bool,
    raw_value: Any,
    cleaner: Callable[[Any], Any],
) -> Any:
    if not has_field or raw_value is None:
        return None
    try:
        return cleaner(raw_value)
    except ValidationError:
        return {"__raw__": repr(raw_value)}


def _safe_json_list(raw: Any) -> list[Any]:
    if not raw or not isinstance(raw, str):
        return []
    try:
        parsed = json.loads(raw)
        return parsed if isinstance(parsed, list) else []
    except json.JSONDecodeError:
        return []


def _clean_goal_spec(value: Any) -> str:
    return _clean_optional_text(value, "goal_spec", MAX_GOAL_SPEC_CHARS)


def _parse_artifacts_input(value: Any) -> list[dict[str, Any]]:
    if not isinstance(value, list):
        raise ValidationError("artifacts must be a list of artifact objects")
    if len(value) > MAX_ARTIFACTS:
        raise ValidationError(f"artifacts exceeds maximum of {MAX_ARTIFACTS} items")
    parsed: list[dict[str, Any]] = []
    seen_keys: set[str] = set()
    for idx, entry in enumerate(value):
        if not isinstance(entry, dict):
            raise ValidationError(f"artifacts[{idx}] must be an object")
        raw_key = entry.get("key")
        if not isinstance(raw_key, str) or not ARTIFACT_KEY_RE.match(raw_key.strip()):
            raise ValidationError(
                f"artifacts[{idx}].key must match [A-Za-z0-9._-]{{1,{MAX_ARTIFACT_KEY_CHARS}}}"
            )
        key = raw_key.strip()
        if key in seen_keys:
            raise ValidationError(f"duplicate artifact key: {key!r}")
        seen_keys.add(key)

        title = _clean_required_line(
            entry.get("title"),
            f"artifacts[{idx}].title",
            MAX_ARTIFACT_TITLE_CHARS,
        )
        raw_status = entry.get("status")
        if not isinstance(raw_status, str) or raw_status.strip() not in ARTIFACT_STATUSES:
            raise ValidationError(
                f"artifacts[{idx}].status must be one of {sorted(ARTIFACT_STATUSES)}"
            )
        status = raw_status.strip()
        summary = _clean_required_line(
            entry.get("summary"),
            f"artifacts[{idx}].summary",
            MAX_ARTIFACT_SUMMARY_CHARS,
        )
        raw_loc = _clean_optional_text(
            entry.get("location"),
            f"artifacts[{idx}].location",
            MAX_ARTIFACT_LOCATION_CHARS,
        )
        location = " ".join(raw_loc.split()) if raw_loc else ""

        content: str | None = None
        if "content" in entry and entry["content"] is not None:
            content = _clean_optional_text(
                entry["content"],
                f"artifacts[{idx}].content",
                MAX_ARTIFACT_CONTENT_CHARS,
            )
        parsed.append(
            {
                "key": key,
                "title": title,
                "status": status,
                "summary": summary,
                "location": location,
                "content": content,
            }
        )
    return parsed


def _load_stored_artifacts(raw: Any) -> list[dict[str, Any]]:
    items: list[dict[str, Any]] = []
    for entry in _safe_json_list(raw):
        if not isinstance(entry, dict):
            continue
        key = str(entry.get("key") or "").strip()
        if not key:
            continue
        status = str(entry.get("status") or "planned").strip()
        if status not in ARTIFACT_STATUSES:
            status = "planned"
        items.append(
            {
                "key": key,
                "title": str(entry.get("title") or ""),
                "status": status,
                "summary": str(entry.get("summary") or ""),
                "location": str(entry.get("location") or ""),
                "content": str(entry.get("content") or ""),
                "updated_at": float(entry.get("updated_at") or 0.0),
            }
        )
    return items


def _apply_author_artifacts_update(
    prev_artifacts: list[dict[str, Any]],
    parsed_inputs: list[dict[str, Any]],
    now: float,
) -> tuple[list[dict[str, Any]], bool]:
    prev_by_key = {str(a["key"]): a for a in prev_artifacts}
    updated_list: list[dict[str, Any]] = []
    for inp in parsed_inputs:
        key = str(inp["key"])
        prev = prev_by_key.get(key)
        eff_content = (
            inp["content"]
            if inp["content"] is not None
            else (str(prev.get("content") or "") if prev is not None else "")
        )
        req_status = str(inp["status"])
        if prev is None:
            if req_status == "verified":
                raise ValidationError(
                    f"author cannot mark new or unverified artifact {key!r} as 'verified'; "
                    "use 'ready' for reviewer verification"
                )
            eff_status = req_status
            updated_at = now
        else:
            prev_status = str(prev.get("status") or "planned")
            fields_changed = (
                inp["title"] != str(prev.get("title") or "")
                or inp["summary"] != str(prev.get("summary") or "")
                or inp["location"] != str(prev.get("location") or "")
                or eff_content != str(prev.get("content") or "")
            )
            if req_status == "verified":
                if prev_status != "verified":
                    raise ValidationError(
                        f"author cannot mark unverified artifact {key!r} as 'verified'; "
                        "use 'ready' for reviewer verification"
                    )
                eff_status = "ready" if fields_changed else "verified"
            else:
                eff_status = req_status
            item_changed = fields_changed or (eff_status != prev_status)
            updated_at = now if item_changed else float(prev.get("updated_at") or now)

        updated_list.append(
            {
                "key": key,
                "title": inp["title"],
                "status": eff_status,
                "summary": inp["summary"],
                "location": inp["location"],
                "content": eff_content,
                "updated_at": updated_at,
            }
        )
    changed = updated_list != prev_artifacts
    return updated_list, changed


def _clean_verified_artifact_keys(value: Any) -> list[str]:
    if not isinstance(value, list):
        raise ValidationError("verified_artifact_keys must be a list of artifact keys")
    if len(value) > MAX_ARTIFACTS:
        raise ValidationError(f"verified_artifact_keys exceeds maximum of {MAX_ARTIFACTS} keys")
    cleaned: list[str] = []
    seen: set[str] = set()
    for idx, raw_key in enumerate(value):
        if not isinstance(raw_key, str) or not ARTIFACT_KEY_RE.match(raw_key.strip()):
            raise ValidationError(
                f"verified_artifact_keys[{idx}] must match [A-Za-z0-9._-]{{1,{MAX_ARTIFACT_KEY_CHARS}}}"
            )
        key = raw_key.strip()
        if key not in seen:
            seen.add(key)
            cleaned.append(key)
    return cleaned


def _apply_reviewer_artifact_verification(
    cur_artifacts: list[dict[str, Any]],
    verified_keys: list[str] | None,
    *,
    promote_all_ready: bool,
    now: float,
) -> tuple[list[dict[str, Any]], bool]:
    by_key = {str(a["key"]): a for a in cur_artifacts}
    explicit_set: set[str] = set()
    if verified_keys:
        for key in verified_keys:
            art = by_key.get(key)
            if art is None:
                raise ValidationError(f"unknown artifact key in verified_artifact_keys: {key!r}")
            if art["status"] in UNFINISHED_ARTIFACT_STATUSES:
                raise ValidationError(
                    f"cannot verify unfinished artifact {key!r} (status={art['status']!r}); "
                    "artifact must be 'ready' or 'verified'"
                )
            explicit_set.add(key)

    next_list: list[dict[str, Any]] = []
    changed = False
    for art in cur_artifacts:
        key = str(art["key"])
        status = str(art["status"])
        should_promote = status == "ready" and (promote_all_ready or key in explicit_set)
        if should_promote:
            patched = dict(art)
            patched["status"] = "verified"
            patched["updated_at"] = now
            next_list.append(patched)
            changed = True
        else:
            next_list.append(dict(art))
    return next_list, changed


def _ensure_no_unfinished_artifacts(
    artifacts: list[dict[str, Any]],
    *,
    context: str,
) -> None:
    unfinished = [
        f"{a['key']} ({a['status']})"
        for a in artifacts
        if str(a.get("status")) in UNFINISHED_ARTIFACT_STATUSES
    ]
    if unfinished:
        raise ValidationError(
            f"cannot {context} while project has unfinished artifacts: {', '.join(unfinished)}; "
            "bring all goal artifacts to 'ready' or 'verified' first"
        )


def _format_artifact_view(art: dict[str, Any], include_content: bool) -> dict[str, Any]:
    content_str = str(art.get("content") or "")
    content_sha256 = (
        hashlib.sha256(content_str.encode("utf-8")).hexdigest()[:16]
        if content_str
        else ""
    )
    item: dict[str, Any] = {
        "key": str(art["key"]),
        "title": str(art.get("title") or ""),
        "status": str(art.get("status") or "planned"),
        "summary": str(art.get("summary") or ""),
        "location": str(art.get("location") or ""),
        "has_content": bool(content_str),
        "content_sha256": content_sha256,
        "updated_at": float(art.get("updated_at") or 0.0),
    }
    if include_content:
        item["content"] = content_str
    return item


def _clean_key_ref_list(value: Any, field_name: str, max_items: int) -> list[str]:
    if value is None:
        return []
    if not isinstance(value, list):
        raise ValidationError(f"{field_name} must be a list of keys")
    if len(value) > max_items:
        raise ValidationError(f"{field_name} exceeds maximum of {max_items} keys")
    cleaned: list[str] = []
    seen: set[str] = set()
    for idx, raw_key in enumerate(value):
        if not isinstance(raw_key, str) or not ARTIFACT_KEY_RE.match(raw_key.strip()):
            raise ValidationError(
                f"{field_name}[{idx}] must match [A-Za-z0-9._-]{{1,{MAX_ARTIFACT_KEY_CHARS}}}"
            )
        key = raw_key.strip()
        if key in seen:
            raise ValidationError(f"duplicate key {key!r} in {field_name}")
        seen.add(key)
        cleaned.append(key)
    return cleaned


def _parse_outcomes_input(value: Any) -> list[dict[str, Any]]:
    if not isinstance(value, list):
        raise ValidationError("outcomes must be a list of outcome objects")
    if len(value) == 0:
        raise ValidationError(
            "outcomes must contain 1..12 items (pass empty_roadmap=True with replacement map items to clear a structured roadmap)"
        )
    if len(value) > MAX_OUTCOMES:
        raise ValidationError(f"outcomes exceeds maximum of {MAX_OUTCOMES} items")
    parsed: list[dict[str, Any]] = []
    seen_keys: set[str] = set()
    for idx, entry in enumerate(value):
        if not isinstance(entry, dict):
            raise ValidationError(f"outcomes[{idx}] must be an object")
        unknown = sorted(set(entry.keys()) - ALLOWED_OUTCOME_INPUT_KEYS)
        if unknown:
            raise ValidationError(f"unknown field(s) in outcomes[{idx}]: {', '.join(unknown)}")
        raw_key = entry.get("key")
        if not isinstance(raw_key, str) or not ARTIFACT_KEY_RE.match(raw_key.strip()):
            raise ValidationError(
                f"outcomes[{idx}].key must match [A-Za-z0-9._-]{{1,{MAX_ARTIFACT_KEY_CHARS}}}"
            )
        key = raw_key.strip()
        if key in seen_keys:
            raise ValidationError(f"duplicate outcome key: {key!r}")
        seen_keys.add(key)
        title = _clean_required_line(
            entry.get("title"),
            f"outcomes[{idx}].title",
            MAX_OUTCOME_TITLE_CHARS,
        )
        result = _clean_required_line(
            entry.get("result"),
            f"outcomes[{idx}].result",
            MAX_OUTCOME_RESULT_CHARS,
        )
        check = _clean_required_line(
            entry.get("check"),
            f"outcomes[{idx}].check",
            MAX_OUTCOME_CHECK_CHARS,
        )
        artifact_keys = _clean_key_ref_list(
            entry.get("artifact_keys"),
            f"outcomes[{idx}].artifact_keys",
            MAX_ARTIFACTS,
        )
        parsed.append(
            {
                "key": key,
                "title": title,
                "result": result,
                "check": check,
                "artifact_keys": artifact_keys,
            }
        )
    return parsed


def _parse_steps_input(value: Any) -> list[dict[str, Any]]:
    if not isinstance(value, list):
        raise ValidationError("steps must be a list of step objects")
    if len(value) == 0:
        raise ValidationError(
            "steps must contain 1..80 items (pass empty_roadmap=True with replacement map items to clear a structured roadmap)"
        )
    if len(value) > MAX_PLAN_STEPS:
        raise ValidationError(f"steps exceeds maximum of {MAX_PLAN_STEPS} items")
    parsed: list[dict[str, Any]] = []
    seen_keys: set[str] = set()
    for idx, entry in enumerate(value):
        if not isinstance(entry, dict):
            raise ValidationError(f"steps[{idx}] must be an object")
        unknown = sorted(set(entry.keys()) - ALLOWED_STEP_INPUT_KEYS)
        if unknown:
            raise ValidationError(f"unknown field(s) in steps[{idx}]: {', '.join(unknown)}")
        raw_key = entry.get("key")
        if not isinstance(raw_key, str) or not ARTIFACT_KEY_RE.match(raw_key.strip()):
            raise ValidationError(
                f"steps[{idx}].key must match [A-Za-z0-9._-]{{1,{MAX_ARTIFACT_KEY_CHARS}}}"
            )
        key = raw_key.strip()
        if key in seen_keys:
            raise ValidationError(f"duplicate step key: {key!r}")
        seen_keys.add(key)

        raw_okey = entry.get("outcome_key")
        if not isinstance(raw_okey, str) or not ARTIFACT_KEY_RE.match(raw_okey.strip()):
            raise ValidationError(
                f"steps[{idx}].outcome_key must match [A-Za-z0-9._-]{{1,{MAX_ARTIFACT_KEY_CHARS}}}"
            )
        outcome_key = raw_okey.strip()

        title = _clean_required_line(
            entry.get("title"),
            f"steps[{idx}].title",
            MAX_STEP_TITLE_CHARS,
        )
        raw_status = entry.get("status", "planned")
        if raw_status is None:
            raw_status = "planned"
        if not isinstance(raw_status, str) or raw_status.strip() not in STEP_STATUSES:
            raise ValidationError(
                f"steps[{idx}].status must be one of {sorted(STEP_STATUSES)}"
            )
        status = raw_status.strip()

        raw_detail = entry.get("detail", "detailed")
        if raw_detail is None:
            raw_detail = "detailed"
        if not isinstance(raw_detail, str) or raw_detail.strip() not in STEP_DETAILS:
            raise ValidationError(
                f"steps[{idx}].detail must be one of {sorted(STEP_DETAILS)}"
            )
        detail = raw_detail.strip()

        raw_track = _clean_optional_text(
            entry.get("track"),
            f"steps[{idx}].track",
            MAX_STEP_TRACK_CHARS,
        )
        track = " ".join(raw_track.split()) if raw_track else ""

        val_txt = _clean_required_line(
            entry.get("value"),
            f"steps[{idx}].value",
            MAX_STEP_VALUE_CHARS,
        )
        check_txt = _clean_required_line(
            entry.get("check"),
            f"steps[{idx}].check",
            MAX_STEP_CHECK_CHARS,
        )

        raw_ev = _clean_optional_text(
            entry.get("evidence"),
            f"steps[{idx}].evidence",
            MAX_STEP_EVIDENCE_CHARS,
        )
        evidence = " ".join(raw_ev.split()) if raw_ev else ""

        raw_dr = _clean_optional_text(
            entry.get("defer_reason"),
            f"steps[{idx}].defer_reason",
            MAX_STEP_DEFER_REASON_CHARS,
        )
        defer_reason = (" ".join(raw_dr.split()) if raw_dr else "") if status == "deferred" else ""

        depends_on = _clean_key_ref_list(
            entry.get("depends_on"),
            f"steps[{idx}].depends_on",
            MAX_PLAN_STEPS,
        )
        requires_artifacts = _clean_key_ref_list(
            entry.get("requires_artifacts"),
            f"steps[{idx}].requires_artifacts",
            MAX_ARTIFACTS,
        )
        produces_artifacts = _clean_key_ref_list(
            entry.get("produces_artifacts"),
            f"steps[{idx}].produces_artifacts",
            MAX_ARTIFACTS,
        )
        parsed.append(
            {
                "key": key,
                "outcome_key": outcome_key,
                "title": title,
                "status": status,
                "detail": detail,
                "track": track,
                "value": val_txt,
                "check": check_txt,
                "evidence": evidence,
                "defer_reason": defer_reason,
                "depends_on": depends_on,
                "requires_artifacts": requires_artifacts,
                "produces_artifacts": produces_artifacts,
            }
        )
    return parsed


def _parse_step_updates_input(value: Any) -> list[dict[str, Any]]:
    if not isinstance(value, list):
        raise ValidationError("step_updates must be a list of step patch objects")
    if len(value) == 0:
        raise ValidationError("step_updates must contain at least one step patch object")
    if len(value) > MAX_PLAN_STEPS:
        raise ValidationError(f"step_updates exceeds maximum of {MAX_PLAN_STEPS} items")
    parsed: list[dict[str, Any]] = []
    seen_keys: set[str] = set()
    for idx, entry in enumerate(value):
        if not isinstance(entry, dict):
            raise ValidationError(f"step_updates[{idx}] must be an object")
        unknown = sorted(set(entry.keys()) - ALLOWED_STEP_INPUT_KEYS)
        if unknown:
            raise ValidationError(f"unknown field(s) in step_updates[{idx}]: {', '.join(unknown)}")
        raw_key = entry.get("key")
        if not isinstance(raw_key, str) or not ARTIFACT_KEY_RE.match(raw_key.strip()):
            raise ValidationError(
                f"step_updates[{idx}].key must match [A-Za-z0-9._-]{{1,{MAX_ARTIFACT_KEY_CHARS}}}"
            )
        key = raw_key.strip()
        if key in seen_keys:
            raise ValidationError(f"duplicate step key in step_updates: {key!r}")
        seen_keys.add(key)

        patch: dict[str, Any] = {"key": key}
        if "outcome_key" in entry and entry["outcome_key"] is not None:
            raw_okey = entry["outcome_key"]
            if not isinstance(raw_okey, str) or not ARTIFACT_KEY_RE.match(raw_okey.strip()):
                raise ValidationError(
                    f"step_updates[{idx}].outcome_key must match [A-Za-z0-9._-]{{1,{MAX_ARTIFACT_KEY_CHARS}}}"
                )
            patch["outcome_key"] = raw_okey.strip()
        if "title" in entry and entry["title"] is not None:
            patch["title"] = _clean_required_line(
                entry["title"],
                f"step_updates[{idx}].title",
                MAX_STEP_TITLE_CHARS,
            )
        if "status" in entry and entry["status"] is not None:
            raw_st = entry["status"]
            if not isinstance(raw_st, str) or raw_st.strip() not in STEP_STATUSES:
                raise ValidationError(
                    f"step_updates[{idx}].status must be one of {sorted(STEP_STATUSES)}"
                )
            patch["status"] = raw_st.strip()
        if "detail" in entry and entry["detail"] is not None:
            raw_det = entry["detail"]
            if not isinstance(raw_det, str) or raw_det.strip() not in STEP_DETAILS:
                raise ValidationError(
                    f"step_updates[{idx}].detail must be one of {sorted(STEP_DETAILS)}"
                )
            patch["detail"] = raw_det.strip()
        if "track" in entry and entry["track"] is not None:
            raw_tr = _clean_optional_text(
                entry["track"],
                f"step_updates[{idx}].track",
                MAX_STEP_TRACK_CHARS,
            )
            patch["track"] = " ".join(raw_tr.split()) if raw_tr else ""
        if "value" in entry and entry["value"] is not None:
            patch["value"] = _clean_required_line(
                entry["value"],
                f"step_updates[{idx}].value",
                MAX_STEP_VALUE_CHARS,
            )
        if "check" in entry and entry["check"] is not None:
            patch["check"] = _clean_required_line(
                entry["check"],
                f"step_updates[{idx}].check",
                MAX_STEP_CHECK_CHARS,
            )
        if "evidence" in entry and entry["evidence"] is not None:
            raw_ev = _clean_optional_text(
                entry["evidence"],
                f"step_updates[{idx}].evidence",
                MAX_STEP_EVIDENCE_CHARS,
            )
            patch["evidence"] = " ".join(raw_ev.split()) if raw_ev else ""
        if "defer_reason" in entry and entry["defer_reason"] is not None:
            raw_dr = _clean_optional_text(
                entry["defer_reason"],
                f"step_updates[{idx}].defer_reason",
                MAX_STEP_DEFER_REASON_CHARS,
            )
            patch["defer_reason"] = " ".join(raw_dr.split()) if raw_dr else ""
        if "depends_on" in entry and entry["depends_on"] is not None:
            patch["depends_on"] = _clean_key_ref_list(
                entry["depends_on"],
                f"step_updates[{idx}].depends_on",
                MAX_PLAN_STEPS,
            )
        if "requires_artifacts" in entry and entry["requires_artifacts"] is not None:
            patch["requires_artifacts"] = _clean_key_ref_list(
                entry["requires_artifacts"],
                f"step_updates[{idx}].requires_artifacts",
                MAX_ARTIFACTS,
            )
        if "produces_artifacts" in entry and entry["produces_artifacts"] is not None:
            patch["produces_artifacts"] = _clean_key_ref_list(
                entry["produces_artifacts"],
                f"step_updates[{idx}].produces_artifacts",
                MAX_ARTIFACTS,
            )
        parsed.append(patch)
    return parsed


def _parse_roadmap_edit_inputs(
    payload: Mapping[str, Any],
) -> tuple[
    list[dict[str, Any]] | None,
    list[dict[str, Any]] | None,
    list[dict[str, Any]] | None,
    bool,
    bool,
]:
    empty_roadmap = False
    if "empty_roadmap" in payload and payload.get("empty_roadmap") is not None:
        if not isinstance(payload["empty_roadmap"], bool):
            raise ValidationError("empty_roadmap must be a boolean")
        empty_roadmap = payload["empty_roadmap"]

    has_rm_obj = "roadmap" in payload and payload.get("roadmap") is not None
    has_out = "outcomes" in payload and payload.get("outcomes") is not None
    has_st = "steps" in payload and payload.get("steps") is not None
    if has_rm_obj:
        rm_val = payload["roadmap"]
        if not isinstance(rm_val, dict):
            raise ValidationError("roadmap must be an object with 'outcomes' and 'steps'")
        unknown_rm = sorted(set(rm_val.keys()) - {"outcomes", "steps"})
        if unknown_rm:
            raise ValidationError(f"unknown field(s) in roadmap: {', '.join(unknown_rm)}")
        if has_out or has_st:
            raise ValidationError("cannot pass both 'roadmap' and top-level 'outcomes'/'steps'")
        if rm_val.get("outcomes") is None or rm_val.get("steps") is None:
            raise ValidationError("roadmap object requires both 'outcomes' and 'steps'")
        outcomes_in: list[dict[str, Any]] | None = _parse_outcomes_input(rm_val["outcomes"])
        steps_in: list[dict[str, Any]] | None = _parse_steps_input(rm_val["steps"])
    else:
        outcomes_in = _parse_outcomes_input(payload["outcomes"]) if has_out else None
        steps_in = _parse_steps_input(payload["steps"]) if has_st else None

    step_updates_in = (
        _parse_step_updates_input(payload["step_updates"])
        if ("step_updates" in payload and payload.get("step_updates") is not None)
        else None
    )
    has_edit = bool(
        empty_roadmap
        or outcomes_in is not None
        or steps_in is not None
        or step_updates_in is not None
    )
    return outcomes_in, steps_in, step_updates_in, empty_roadmap, has_edit


def _reject_roadmap_fields(payload: Mapping[str, Any], *, context: str) -> None:
    present = [
        k
        for k in ("roadmap", "outcomes", "steps", "step_updates", "empty_roadmap")
        if k in payload and payload.get(k) is not None
    ]
    if present:
        raise ValidationError(
            f"project roadmap fields ({', '.join(present)}) are only supported on projects (/p/<id>), not {context}"
        )


def _load_stored_outcomes(raw: Any) -> list[dict[str, Any]]:
    items: list[dict[str, Any]] = []
    for entry in _safe_json_list(raw):
        if not isinstance(entry, dict):
            continue
        key = str(entry.get("key") or "").strip()
        if not key:
            continue
        art_keys = [
            str(k).strip()
            for k in (entry.get("artifact_keys") or [])
            if isinstance(k, str) and str(k).strip()
        ]
        items.append(
            {
                "key": key,
                "title": str(entry.get("title") or ""),
                "result": str(entry.get("result") or ""),
                "check": str(entry.get("check") or ""),
                "artifact_keys": art_keys,
            }
        )
    return items


def _load_stored_steps(raw: Any) -> list[dict[str, Any]]:
    items: list[dict[str, Any]] = []
    for entry in _safe_json_list(raw):
        if not isinstance(entry, dict):
            continue
        key = str(entry.get("key") or "").strip()
        if not key:
            continue
        status = str(entry.get("status") or "planned").strip()
        if status not in STEP_STATUSES:
            status = "planned"
        detail = str(entry.get("detail") or "detailed").strip()
        if detail not in STEP_DETAILS:
            detail = "detailed"
        items.append(
            {
                "key": key,
                "outcome_key": str(entry.get("outcome_key") or "").strip(),
                "title": str(entry.get("title") or ""),
                "status": status,
                "detail": detail,
                "track": str(entry.get("track") or ""),
                "value": str(entry.get("value") or ""),
                "check": str(entry.get("check") or ""),
                "evidence": str(entry.get("evidence") or ""),
                "defer_reason": str(entry.get("defer_reason") or "") if status == "deferred" else "",
                "depends_on": [
                    str(k).strip()
                    for k in (entry.get("depends_on") or [])
                    if isinstance(k, str) and str(k).strip()
                ],
                "requires_artifacts": [
                    str(k).strip()
                    for k in (entry.get("requires_artifacts") or [])
                    if isinstance(k, str) and str(k).strip()
                ],
                "produces_artifacts": [
                    str(k).strip()
                    for k in (entry.get("produces_artifacts") or [])
                    if isinstance(k, str) and str(k).strip()
                ],
                "updated_at": float(entry.get("updated_at") or 0.0),
            }
        )
    return items


_STEP_COMPARABLE_FIELDS = (
    "outcome_key",
    "title",
    "status",
    "detail",
    "track",
    "value",
    "check",
    "evidence",
    "defer_reason",
    "depends_on",
    "requires_artifacts",
    "produces_artifacts",
)


def _apply_full_steps_update(
    prev_steps: list[dict[str, Any]],
    parsed_steps: list[dict[str, Any]],
    now: float,
) -> list[dict[str, Any]]:
    prev_by_key = {str(s["key"]): s for s in prev_steps}
    out: list[dict[str, Any]] = []
    for inp in parsed_steps:
        key = str(inp["key"])
        prev = prev_by_key.get(key)
        item = dict(inp)
        if prev is not None and all(item[f] == prev.get(f) for f in _STEP_COMPARABLE_FIELDS):
            item["updated_at"] = float(prev.get("updated_at") or now)
        else:
            item["updated_at"] = now
        out.append(item)
    return out


def _apply_step_updates_patch(
    prev_steps: list[dict[str, Any]],
    step_updates: list[dict[str, Any]],
    now: float,
) -> list[dict[str, Any]]:
    by_key: dict[str, dict[str, Any]] = {str(s["key"]): dict(s) for s in prev_steps}
    order: list[str] = [str(s["key"]) for s in prev_steps]
    for patch in step_updates:
        key = str(patch["key"])
        prev = by_key.get(key)
        if prev is None:
            if len(order) >= MAX_PLAN_STEPS:
                raise ValidationError(f"steps cannot exceed {MAX_PLAN_STEPS} items")
            missing_req = [
                req_f
                for req_f in ("outcome_key", "title", "value", "check")
                if req_f not in patch
            ]
            if missing_req:
                raise ValidationError(
                    f"unknown step key in step_updates: {key!r} "
                    f"(to append a new step, provide {', '.join(missing_req)})"
                )
            eff_status = str(patch.get("status", "planned"))
            new_item: dict[str, Any] = {
                "key": key,
                "outcome_key": str(patch["outcome_key"]),
                "title": str(patch["title"]),
                "status": eff_status,
                "detail": str(patch.get("detail", "detailed")),
                "track": str(patch.get("track", "")),
                "value": str(patch["value"]),
                "check": str(patch["check"]),
                "evidence": str(patch.get("evidence", "")),
                "defer_reason": str(patch.get("defer_reason", "")) if eff_status == "deferred" else "",
                "depends_on": list(patch.get("depends_on", [])),
                "requires_artifacts": list(patch.get("requires_artifacts", [])),
                "produces_artifacts": list(patch.get("produces_artifacts", [])),
                "updated_at": now,
            }
            by_key[key] = new_item
            order.append(key)
            continue

        prev_status = str(prev.get("status") or "planned")
        eff_status = str(patch.get("status", prev_status))
        if "evidence" in patch:
            eff_evidence = str(patch["evidence"])
        elif prev_status == "done" and eff_status != "done":
            eff_evidence = ""
        else:
            eff_evidence = str(prev.get("evidence") or "")

        if eff_status == "deferred":
            eff_defer_reason = (
                str(patch["defer_reason"])
                if "defer_reason" in patch
                else str(prev.get("defer_reason") or "")
            )
        else:
            eff_defer_reason = ""

        merged: dict[str, Any] = {
            "key": key,
            "outcome_key": str(patch.get("outcome_key", prev.get("outcome_key") or "")),
            "title": str(patch.get("title", prev.get("title") or "")),
            "status": eff_status,
            "detail": str(patch.get("detail", prev.get("detail") or "detailed")),
            "track": str(patch.get("track", prev.get("track") or "")),
            "value": str(patch.get("value", prev.get("value") or "")),
            "check": str(patch.get("check", prev.get("check") or "")),
            "evidence": eff_evidence,
            "defer_reason": eff_defer_reason,
            "depends_on": list(patch["depends_on"]) if "depends_on" in patch else list(prev.get("depends_on") or []),
            "requires_artifacts": (
                list(patch["requires_artifacts"])
                if "requires_artifacts" in patch
                else list(prev.get("requires_artifacts") or [])
            ),
            "produces_artifacts": (
                list(patch["produces_artifacts"])
                if "produces_artifacts" in patch
                else list(prev.get("produces_artifacts") or [])
            ),
        }
        if all(merged[f] == prev.get(f) for f in _STEP_COMPARABLE_FIELDS):
            merged["updated_at"] = float(prev.get("updated_at") or now)
        else:
            merged["updated_at"] = now
        by_key[key] = merged
    return [by_key[k] for k in order]


def _empty_roadmap_summary() -> dict[str, Any]:
    return {
        "has_roadmap": False,
        "outcomes_total": 0,
        "outcomes_done": 0,
        "outcomes_awaiting_artifact": 0,
        "outcomes_in_progress": 0,
        "outcomes_ready": 0,
        "outcomes_sketch": 0,
        "outcomes_blocked": 0,
        "outcomes_deferred": 0,
        "steps_total": 0,
        "steps_active": 0,
        "steps_done": 0,
        "steps_in_progress": 0,
        "steps_ready": 0,
        "steps_blocked": 0,
        "steps_sketch": 0,
        "steps_waiting": 0,
        "steps_deferred": 0,
        "parallel_tracks_ready": 0,
        "progress_pct": 0,
    }


def _find_step_graph_cycle(
    remaining_order: list[str],
    adj: Mapping[str, list[tuple[str, str]]],
) -> str:
    rem_set = set(remaining_order)
    state: dict[str, int] = {}
    for start in remaining_order:
        if state.get(start, 0) != 0:
            continue
        frames: list[tuple[str, int]] = [(start, 0)]
        state[start] = 1
        stack_nodes: list[str] = [start]
        stack_labels: list[str] = []
        while frames:
            u, idx = frames[-1]
            neighbors = [(v, lbl) for v, lbl in adj.get(u, []) if v in rem_set]
            if idx >= len(neighbors):
                state[u] = 2
                frames.pop()
                stack_nodes.pop()
                if stack_labels:
                    stack_labels.pop()
                continue
            frames[-1] = (u, idx + 1)
            v, lbl = neighbors[idx]
            v_st = state.get(v, 0)
            if v_st == 1:
                pos = stack_nodes.index(v)
                cyc_nodes = stack_nodes[pos:]
                cyc_labels = stack_labels[pos:] + [lbl]
                parts: list[str] = [cyc_nodes[0]]
                for step_i, edge_lbl in enumerate(cyc_labels):
                    nxt = cyc_nodes[step_i + 1] if (step_i + 1) < len(cyc_nodes) else v
                    via = f" (via artifact {edge_lbl})" if edge_lbl else ""
                    parts.append(f"{via} -> {nxt}")
                return "".join(parts)
            if v_st == 0:
                state[v] = 1
                stack_nodes.append(v)
                stack_labels.append(lbl)
                frames.append((v, 0))
    return " -> ".join(remaining_order[:4])


def _enrich_roadmap_views(
    outcomes: list[dict[str, Any]],
    steps: list[dict[str, Any]],
    artifacts: list[dict[str, Any]],
) -> tuple[list[dict[str, Any]], list[dict[str, Any]], dict[str, Any]]:
    if not outcomes or not steps:
        return [], [], _empty_roadmap_summary()

    artifact_by_key = {str(a["key"]): a for a in artifacts if a.get("key")}
    step_by_key = {str(s["key"]): s for s in steps if s.get("key")}
    producer_by_artifact: dict[str, str] = {}
    for s in steps:
        sk = str(s["key"])
        for ak in s.get("produces_artifacts") or []:
            if ak not in producer_by_artifact:
                producer_by_artifact[ak] = sk

    unlocks_by_step: dict[str, list[str]] = {str(s["key"]): [] for s in steps}
    for s in steps:
        vk = str(s["key"])
        prereq_steps: list[str] = []
        for u in s.get("depends_on") or []:
            if u in unlocks_by_step and u not in prereq_steps:
                prereq_steps.append(u)
        for ak in s.get("requires_artifacts") or []:
            prod = producer_by_artifact.get(ak)
            if prod and prod in unlocks_by_step and prod != vk and prod not in prereq_steps:
                prereq_steps.append(prod)
        for u in prereq_steps:
            unlocks_by_step[u].append(vk)

    steps_view: list[dict[str, Any]] = []
    for idx, s in enumerate(steps, start=1):
        sk = str(s["key"])
        st = str(s.get("status") or "planned")
        det = str(s.get("detail") or "detailed")
        deps = [str(u) for u in (s.get("depends_on") or [])]
        req_arts = [str(ak) for ak in (s.get("requires_artifacts") or [])]
        prod_arts = [str(ak) for ak in (s.get("produces_artifacts") or [])]

        unmet_steps = [
            u for u in deps if (u not in step_by_key or str(step_by_key[u].get("status")) != "done")
        ]
        def_blockers: list[str] = [
            u for u in deps if (u in step_by_key and str(step_by_key[u].get("status")) == "deferred")
        ]
        unmet_arts = [
            ak
            for ak in req_arts
            if (ak not in artifact_by_key or str(artifact_by_key[ak].get("status")) in UNFINISHED_ARTIFACT_STATUSES)
        ]
        for ak in unmet_arts:
            prod = producer_by_artifact.get(ak)
            if (
                prod
                and prod in step_by_key
                and str(step_by_key[prod].get("status")) == "deferred"
                and prod not in def_blockers
            ):
                def_blockers.append(prod)
        ext_arts = [ak for ak in req_arts if ak not in producer_by_artifact]

        if st in ("done", "in_progress", "deferred"):
            eff_st = st
        elif unmet_steps or unmet_arts:
            eff_st = "blocked"
        elif det == "sketch":
            eff_st = "sketch"
        else:
            eff_st = "ready"

        steps_view.append(
            {
                "index": idx,
                "key": sk,
                "outcome_key": str(s.get("outcome_key") or ""),
                "title": str(s.get("title") or ""),
                "status": st,
                "effective_status": eff_st,
                "detail": det,
                "track": str(s.get("track") or ""),
                "value": str(s.get("value") or ""),
                "check": str(s.get("check") or ""),
                "evidence": str(s.get("evidence") or ""),
                "defer_reason": str(s.get("defer_reason") or "") if st == "deferred" else "",
                "depends_on": deps,
                "requires_artifacts": req_arts,
                "produces_artifacts": prod_arts,
                "unmet_step_keys": unmet_steps,
                "deferred_blocker_keys": def_blockers,
                "unmet_artifact_keys": unmet_arts,
                "external_artifact_keys": ext_arts,
                "unlocks_step_keys": unlocks_by_step.get(sk, []),
                "updated_at": float(s.get("updated_at") or 0.0),
            }
        )

    steps_by_outcome: dict[str, list[dict[str, Any]]] = {str(o["key"]): [] for o in outcomes}
    for sv in steps_view:
        ok = sv["outcome_key"]
        if ok in steps_by_outcome:
            steps_by_outcome[ok].append(sv)

    outcomes_view: list[dict[str, Any]] = []
    for o_idx, o in enumerate(outcomes, start=1):
        ok = str(o["key"])
        o_arts = [str(ak) for ak in (o.get("artifact_keys") or [])]
        o_steps = steps_by_outcome.get(ok, [])
        active_s = [sv for sv in o_steps if sv["status"] != "deferred"]
        done_s = [sv for sv in active_s if sv["status"] == "done"]
        in_prog_s = [sv for sv in active_s if sv["status"] == "in_progress"]
        ready_s = [sv for sv in active_s if sv["effective_status"] == "ready"]
        sketch_s = [sv for sv in active_s if sv["effective_status"] == "sketch"]
        blocked_s = [sv for sv in active_s if sv["effective_status"] == "blocked"]
        deferred_s = [sv for sv in o_steps if sv["status"] == "deferred"]
        sketch_total = sum(1 for sv in active_s if sv["detail"] == "sketch")
        unready_o_arts = [
            ak
            for ak in o_arts
            if (ak not in artifact_by_key or str(artifact_by_key[ak].get("status")) in UNFINISHED_ARTIFACT_STATUSES)
        ]

        if not active_s:
            o_pct = 0
            o_status = "deferred"
        else:
            o_pct = int(round(100.0 * len(done_s) / len(active_s)))
            if len(done_s) == len(active_s):
                o_status = "done" if not unready_o_arts else "awaiting_artifact"
            elif in_prog_s or done_s:
                o_status = "in_progress"
            elif ready_s:
                o_status = "ready"
            elif len(sketch_s) == len(active_s):
                o_status = "sketch"
            else:
                o_status = "blocked"

        outcomes_view.append(
            {
                "index": o_idx,
                "key": ok,
                "title": str(o.get("title") or ""),
                "result": str(o.get("result") or ""),
                "check": str(o.get("check") or ""),
                "artifact_keys": o_arts,
                "unready_artifact_keys": unready_o_arts,
                "status": o_status,
                "progress_pct": o_pct,
                "total_steps": len(o_steps),
                "active_steps": len(active_s),
                "done_steps": len(done_s),
                "in_progress_steps": len(in_prog_s),
                "ready_steps": len(ready_s),
                "blocked_steps": len(blocked_s),
                "sketch_steps": len(sketch_s),
                "sketch_total_steps": sketch_total,
                "deferred_steps": len(deferred_s),
            }
        )

    s_active = sum(1 for sv in steps_view if sv["status"] != "deferred")
    s_done = sum(1 for sv in steps_view if sv["status"] == "done")
    s_in_prog = sum(1 for sv in steps_view if sv["status"] == "in_progress")
    s_ready = sum(1 for sv in steps_view if sv["effective_status"] == "ready")
    s_blocked = sum(1 for sv in steps_view if sv["effective_status"] == "blocked")
    s_sketch = sum(1 for sv in steps_view if sv["effective_status"] == "sketch")
    s_deferred = sum(1 for sv in steps_view if sv["status"] == "deferred")
    active_or_ready_tracks = {
        (sv["track"] if sv["track"] else f"__step__:{sv['key']}")
        for sv in steps_view
        if sv["effective_status"] in ("in_progress", "ready")
    }
    total_pct = int(round(100.0 * s_done / s_active)) if s_active > 0 else 0

    summary = {
        "has_roadmap": True,
        "outcomes_total": len(outcomes_view),
        "outcomes_done": sum(1 for ov in outcomes_view if ov["status"] == "done"),
        "outcomes_awaiting_artifact": sum(
            1 for ov in outcomes_view if ov["status"] == "awaiting_artifact"
        ),
        "outcomes_in_progress": sum(1 for ov in outcomes_view if ov["status"] == "in_progress"),
        "outcomes_ready": sum(1 for ov in outcomes_view if ov["status"] == "ready"),
        "outcomes_sketch": sum(1 for ov in outcomes_view if ov["status"] == "sketch"),
        "outcomes_blocked": sum(1 for ov in outcomes_view if ov["status"] == "blocked"),
        "outcomes_deferred": sum(1 for ov in outcomes_view if ov["status"] == "deferred"),
        "steps_total": len(steps_view),
        "steps_active": s_active,
        "steps_done": s_done,
        "steps_in_progress": s_in_prog,
        "steps_ready": s_ready,
        "steps_blocked": s_blocked,
        "steps_sketch": s_sketch,
        "steps_waiting": s_blocked + s_sketch,
        "steps_deferred": s_deferred,
        "parallel_tracks_ready": len(active_or_ready_tracks),
        "progress_pct": total_pct,
    }
    return outcomes_view, steps_view, summary


def _validate_and_enrich_roadmap(
    outcomes: list[dict[str, Any]],
    steps: list[dict[str, Any]],
    artifacts: list[dict[str, Any]],
    *,
    prev_artifacts: list[dict[str, Any]] | None = None,
) -> tuple[list[dict[str, Any]], list[dict[str, Any]], dict[str, Any]]:
    if not outcomes and not steps:
        return [], [], _empty_roadmap_summary()
    if not outcomes or not steps:
        raise ValidationError(
            "structured project roadmap requires both non-empty 'outcomes' (1..12) and 'steps' (1..80)"
        )
    if len(outcomes) > MAX_OUTCOMES:
        raise ValidationError(f"outcomes exceeds maximum of {MAX_OUTCOMES} items")
    if len(steps) > MAX_PLAN_STEPS:
        raise ValidationError(f"steps exceeds maximum of {MAX_PLAN_STEPS} items")

    artifact_by_key = {str(a["key"]): a for a in artifacts}
    outcome_by_key: dict[str, dict[str, Any]] = {}
    for o in outcomes:
        ok = str(o["key"])
        if ok in outcome_by_key:
            raise ValidationError(f"duplicate outcome key: {ok!r}")
        for ak in o.get("artifact_keys") or []:
            if ak not in artifact_by_key:
                raise ValidationError(
                    f"outcome {ok!r} references unknown artifact {ak!r} (declare it in project artifacts first)"
                )
        outcome_by_key[ok] = o

    step_by_key: dict[str, dict[str, Any]] = {}
    steps_per_outcome: dict[str, int] = {ok: 0 for ok in outcome_by_key}
    producer_by_artifact: dict[str, str] = {}
    for s in steps:
        sk = str(s["key"])
        if sk in step_by_key:
            raise ValidationError(f"duplicate step key: {sk!r}")
        ok = str(s["outcome_key"])
        if ok not in outcome_by_key:
            raise ValidationError(f"step {sk!r} references unknown outcome_key {ok!r}")
        steps_per_outcome[ok] += 1

        req_arts = list(s.get("requires_artifacts") or [])
        prod_arts = list(s.get("produces_artifacts") or [])
        for ak in req_arts:
            if ak not in artifact_by_key:
                raise ValidationError(
                    f"step {sk!r} requires unknown artifact {ak!r} (declare it in project artifacts first)"
                )
        overlap = set(req_arts) & set(prod_arts)
        if overlap:
            raise ValidationError(
                f"step {sk!r} cannot both require and produce artifact(s): {', '.join(sorted(overlap))}"
            )
        for ak in prod_arts:
            if ak not in artifact_by_key:
                raise ValidationError(
                    f"step {sk!r} produces unknown artifact {ak!r} (declare it in project artifacts first)"
                )
            if ak in producer_by_artifact:
                raise ValidationError(
                    f"artifact {ak!r} cannot have multiple producer steps ({producer_by_artifact[ak]!r} and {sk!r})"
                )
            producer_by_artifact[ak] = sk
        step_by_key[sk] = s

    empty_outcomes = [ok for ok, cnt in steps_per_outcome.items() if cnt == 0]
    if empty_outcomes:
        raise ValidationError(
            f"every outcome must have at least one step; empty outcome(s): {', '.join(empty_outcomes)}"
        )

    step_order = [str(s["key"]) for s in steps]
    adj: dict[str, list[tuple[str, str]]] = {sk: [] for sk in step_order}
    in_degree: dict[str, int] = {sk: 0 for sk in step_order}
    seen_edges: set[tuple[str, str]] = set()

    for s in steps:
        vk = str(s["key"])
        for u in s.get("depends_on") or []:
            if u not in step_by_key:
                raise ValidationError(f"step {vk!r} depends_on unknown step {u!r}")
            if u == vk:
                raise ValidationError(f"step {vk!r} cannot depend on itself")
            if (u, vk) not in seen_edges:
                seen_edges.add((u, vk))
                adj[u].append((vk, ""))
                in_degree[vk] += 1
        for ak in s.get("requires_artifacts") or []:
            prod = producer_by_artifact.get(ak)
            if prod is not None:
                if prod == vk:
                    raise ValidationError(f"step {vk!r} has a self-dependency via artifact {ak!r}")
                if (prod, vk) not in seen_edges:
                    seen_edges.add((prod, vk))
                    adj[prod].append((vk, ak))
                    in_degree[vk] += 1

    queue = [sk for sk in step_order if in_degree[sk] == 0]
    q_idx = 0
    while q_idx < len(queue):
        u = queue[q_idx]
        q_idx += 1
        for v, _ in adj[u]:
            in_degree[v] -= 1
            if in_degree[v] == 0:
                queue.append(v)

    if len(queue) < len(step_order):
        rem_nodes = [sk for sk in step_order if in_degree[sk] > 0]
        cycle_desc = _find_step_graph_cycle(rem_nodes, adj)
        raise ValidationError(f"cycle detected in step dependency graph: {cycle_desc}")

    for s in steps:
        sk = str(s["key"])
        st = str(s["status"])
        det = str(s["detail"])
        if det == "sketch" and st in ("in_progress", "done"):
            raise ValidationError(
                f"sketch step {sk!r} cannot enter status {st!r}; refine detail to 'detailed' first"
            )
        if st == "done" and not str(s.get("evidence") or "").strip():
            raise ValidationError(f"step {sk!r} requires non-empty 'evidence' when marked 'done'")
        if st == "deferred" and not str(s.get("defer_reason") or "").strip():
            raise ValidationError(
                f"step {sk!r} requires non-empty 'defer_reason' when marked 'deferred'"
            )

    if prev_artifacts:
        prev_ready_keys = {
            str(a["key"])
            for a in prev_artifacts
            if str(a.get("status")) in ("ready", "verified")
        }
        for ak in sorted(prev_ready_keys):
            cur_art = artifact_by_key.get(ak)
            if cur_art is not None and str(cur_art["status"]) in UNFINISHED_ARTIFACT_STATUSES:
                holders: list[str] = []
                for s in steps:
                    if ak in (s.get("produces_artifacts") or []) and s["status"] == "done":
                        holders.append(f"{s['key']} (done producer)")
                    elif ak in (s.get("requires_artifacts") or []) and s["status"] in (
                        "in_progress",
                        "done",
                    ):
                        holders.append(f"{s['key']} ({s['status']} consumer)")
                if holders:
                    raise ConflictError(
                        "artifact_in_use_by_steps",
                        (
                            f"cannot revert artifact {ak!r} to {cur_art['status']!r} while in use by "
                            f"step(s): {', '.join(holders)}; update those steps in the same request"
                        ),
                    )

    for s in steps:
        sk = str(s["key"])
        st = str(s["status"])
        if st in ("in_progress", "done"):
            unmet_deps = [
                f"{u} ({step_by_key[u]['status']})"
                for u in (s.get("depends_on") or [])
                if step_by_key[u]["status"] != "done"
            ]
            unmet_arts = [
                f"{ak} ({artifact_by_key[ak]['status']})"
                for ak in (s.get("requires_artifacts") or [])
                if str(artifact_by_key[ak]["status"]) in UNFINISHED_ARTIFACT_STATUSES
            ]
            if unmet_deps or unmet_arts:
                parts: list[str] = []
                if unmet_deps:
                    parts.append(f"depends_on not done: {', '.join(unmet_deps)}")
                if unmet_arts:
                    parts.append(f"requires_artifacts not ready: {', '.join(unmet_arts)}")
                raise ConflictError(
                    "unmet_step_dependencies",
                    f"step {sk!r} cannot have status {st!r} with unmet prerequisites ({'; '.join(parts)})",
                )
        if st == "done":
            unprod_arts = [
                f"{ak} ({artifact_by_key[ak]['status']})"
                for ak in (s.get("produces_artifacts") or [])
                if str(artifact_by_key[ak]["status"]) in UNFINISHED_ARTIFACT_STATUSES
            ]
            if unprod_arts:
                raise ConflictError(
                    "artifact_in_use_by_steps",
                    (
                        f"producer step {sk!r} cannot be marked 'done' while its produced artifact(s) "
                        f"remain unfinished: {', '.join(unprod_arts)}; mark produced artifacts 'ready' "
                        "in the same or prior update"
                    ),
                )

    return _enrich_roadmap_views(outcomes, steps, artifacts)


def _derive_legacy_map_from_steps(
    steps: list[dict[str, Any]],
) -> tuple[list[str], list[str], list[dict[str, str]]]:
    done_items = [f"{s['key']} · {s['title']}" for s in steps if s["status"] == "done"]
    remaining_items = [
        f"{s['key']} · {s['title']}"
        for s in steps
        if s["status"] in ("planned", "in_progress")
    ]
    deferred_items = [
        {"item": f"{s['key']} · {s['title']}", "reason": str(s.get("defer_reason") or "")}
        for s in steps
        if s["status"] == "deferred"
    ]
    return done_items, remaining_items, deferred_items


def _default_stage_from_steps(
    outcomes: list[dict[str, Any]],
    steps: list[dict[str, Any]],
    artifacts: list[dict[str, Any]],
) -> str:
    if not steps:
        return ""
    _, enriched_steps, _ = _enrich_roadmap_views(outcomes, steps, artifacts)
    for target_eff in ("in_progress", "ready", "sketch", "blocked"):
        for s in enriched_steps:
            if s.get("effective_status") == target_eff:
                return f"{s['key']} · {s['title']}"
    return ""


def _resolve_roadmap_stage(
    *,
    explicit_stage: str | None,
    fallback_subtask: str | None,
    prev_stage: str,
    cur_outcomes: list[dict[str, Any]],
    cur_steps: list[dict[str, Any]],
    cur_artifacts: list[dict[str, Any]],
    cur_rem: list[str],
    eff_outcomes: list[dict[str, Any]],
    eff_steps: list[dict[str, Any]],
    eff_artifacts: list[dict[str, Any]],
    eff_rem: list[str],
    empty_roadmap: bool = False,
) -> str:
    if explicit_stage is not None:
        return explicit_stage
    prev_clean = str(prev_stage or "").strip()
    if eff_steps:
        auto_now = _default_stage_from_steps(eff_outcomes, eff_steps, eff_artifacts)
        if prev_clean:
            if cur_steps:
                prev_auto = _default_stage_from_steps(cur_outcomes, cur_steps, cur_artifacts)
                cur_step_labels = {f"{s['key']} · {s['title']}" for s in cur_steps}
                open_eff_labels = {
                    f"{s['key']} · {s['title']}"
                    for s in eff_steps
                    if s.get("status") in ("planned", "in_progress")
                }
                is_prev_auto_managed = prev_clean == prev_auto or (
                    prev_clean in cur_step_labels and prev_clean not in open_eff_labels
                )
            else:
                prev_legacy_auto = str(cur_rem[0]).strip() if cur_rem else ""
                is_prev_auto_managed = prev_clean == prev_legacy_auto
            if not is_prev_auto_managed:
                return prev_clean
        return auto_now or (fallback_subtask or "")

    if empty_roadmap and cur_steps:
        prev_auto = _default_stage_from_steps(cur_outcomes, cur_steps, cur_artifacts)
        cur_step_labels = {f"{s['key']} · {s['title']}" for s in cur_steps}
        if not prev_clean or prev_clean == prev_auto or prev_clean in cur_step_labels:
            return fallback_subtask or (eff_rem[0] if eff_rem else "")
        return prev_clean

    if fallback_subtask is not None:
        return fallback_subtask
    return prev_stage or ""


def _resolve_project_roadmap_mutation(
    *,
    cur_outcomes: list[dict[str, Any]],
    cur_steps: list[dict[str, Any]],
    cur_artifacts: list[dict[str, Any]],
    eff_artifacts: list[dict[str, Any]],
    cur_done: list[str],
    cur_rem: list[str],
    cur_def: list[dict[str, str]],
    outcomes_in: list[dict[str, Any]] | None,
    steps_in: list[dict[str, Any]] | None,
    step_updates_in: list[dict[str, Any]] | None,
    empty_roadmap: bool,
    raw_done_in: Any = None,
    has_done_in: bool = False,
    raw_rem_in: Any = None,
    has_rem_in: bool = False,
    raw_def_in: Any = None,
    has_def_in: bool = False,
    now: float,
    is_create: bool = False,
    require_rem_list_when_legacy_create: bool = False,
) -> tuple[
    list[dict[str, Any]],
    list[dict[str, Any]],
    list[str],
    list[str],
    list[dict[str, str]],
]:
    if empty_roadmap:
        if is_create:
            raise ValidationError("empty_roadmap cannot be True when creating a new project")
        if outcomes_in is not None or steps_in is not None or step_updates_in is not None:
            raise ValidationError(
                "cannot combine empty_roadmap=True with outcomes, steps, or step_updates"
            )
        eff_done = (
            _clean_map_items(raw_done_in, "done_items", allow_empty=True)
            if has_done_in
            else []
        )
        eff_rem = (
            _clean_map_items(raw_rem_in, "remaining_items", allow_empty=True)
            if has_rem_in
            else []
        )
        eff_def = _clean_deferred_items(raw_def_in) if has_def_in else []
        if not eff_done and not eff_rem and not eff_def:
            raise ValidationError(
                "empty_roadmap=True requires non-empty replacement map items "
                "(remaining_items, done_items, or deferred_items)"
            )
        return [], [], eff_done, eff_rem, eff_def

    if is_create and step_updates_in is not None:
        raise ValidationError(
            "step_updates cannot be used when creating a new project; pass full 'outcomes' and 'steps'"
        )
    if steps_in is not None and step_updates_in is not None:
        raise ValidationError(
            "cannot pass both full 'steps' replacement and partial 'step_updates' in the same request"
        )

    wants_structured = bool(
        cur_outcomes
        or cur_steps
        or outcomes_in is not None
        or steps_in is not None
        or step_updates_in is not None
    )
    if wants_structured:
        if has_done_in or has_rem_in or has_def_in:
            raise ConflictError(
                "structured_plan_active",
                (
                    "project uses a structured roadmap (outcomes + steps); "
                    "done_items, remaining_items, and deferred_items are derived automatically from steps "
                    "(omit manual map lists, or pass empty_roadmap=True with replacement lists to switch back)"
                ),
            )
        eff_outcomes = (
            [dict(o) for o in outcomes_in]
            if outcomes_in is not None
            else [dict(o) for o in cur_outcomes]
        )
        if steps_in is not None:
            eff_steps = _apply_full_steps_update(cur_steps, steps_in, now)
        elif step_updates_in is not None:
            if not eff_outcomes or not cur_steps:
                raise ValidationError(
                    "cannot apply step_updates before initializing structured roadmap (outcomes and steps)"
                )
            eff_steps = _apply_step_updates_patch(cur_steps, step_updates_in, now)
        else:
            eff_steps = [dict(s) for s in cur_steps]

        if not eff_outcomes or not eff_steps:
            raise ValidationError(
                "outcomes and steps must both be provided when initializing a structured project roadmap"
            )
        _validate_and_enrich_roadmap(
            eff_outcomes,
            eff_steps,
            eff_artifacts,
            prev_artifacts=cur_artifacts,
        )
        eff_done, eff_rem, eff_def = _derive_legacy_map_from_steps(eff_steps)
        return eff_outcomes, eff_steps, eff_done, eff_rem, eff_def

    done_in = (
        _clean_map_items(raw_done_in, "done_items", allow_empty=True)
        if has_done_in
        else None
    )
    if has_rem_in or require_rem_list_when_legacy_create:
        rem_in: list[str] | None = _clean_map_items(
            raw_rem_in,
            "remaining_items",
            allow_empty=True,
        )
    else:
        rem_in = None
    def_in = _clean_deferred_items(raw_def_in) if has_def_in else None
    eff_done = done_in if done_in is not None else cur_done
    eff_rem = rem_in if rem_in is not None else cur_rem
    eff_def = def_in if def_in is not None else cur_def
    return [], [], eff_done, eff_rem, eff_def


def _ensure_project_ready_for_closure(
    *,
    outcomes: list[dict[str, Any]],
    steps: list[dict[str, Any]],
    artifacts: list[dict[str, Any]],
    done_items: list[str],
    remaining_items: list[str],
    deferred_items: list[dict[str, str]],
    context: str,
) -> None:
    if outcomes or steps:
        unfinished_steps = [
            f"{s['key']} ({s['status']})"
            for s in steps
            if str(s.get("status")) in UNFINISHED_STEP_STATUSES
        ]
        if unfinished_steps:
            raise ValidationError(
                f"cannot {context} while project has unfinished roadmap steps: "
                f"{', '.join(unfinished_steps)}; complete steps with evidence or defer them with defer_reason"
            )
        _ensure_no_unfinished_artifacts(artifacts, context=context)
        _, _, summary = _enrich_roadmap_views(outcomes, steps, artifacts)
        if int(summary["steps_done"]) < 1 or int(summary["outcomes_done"]) < 1:
            raise ValidationError(
                f"cannot {context}: structured project roadmap requires at least one completed ('done') "
                "step and at least one completed ('done') outcome (cannot close with all outcomes deferred)"
            )
        return

    if not done_items and not remaining_items and not deferred_items:
        raise ValidationError(
            f"cannot {context} before project plan (remaining_items) has been initialized"
        )
    if len(remaining_items) > 0:
        raise ValidationError(
            f"cannot {context}: remaining_items must be empty; move postponed tasks to deferred_items with a reason"
        )
    if not done_items and not deferred_items:
        raise ValidationError("project map must have at least one completed or deferred item")
    _ensure_no_unfinished_artifacts(artifacts, context=context)


def _build_map_snapshot_dict(
    *,
    goal: str,
    goal_spec: str,
    current_stage: str,
    done_items: list[str],
    remaining_items: list[str],
    deferred_items: list[dict[str, str]],
    artifacts: list[dict[str, Any]],
    outcomes: list[dict[str, Any]] | None = None,
    steps: list[dict[str, Any]] | None = None,
) -> dict[str, Any]:
    outcomes_view, steps_view, roadmap_summary = _enrich_roadmap_views(
        outcomes or [],
        steps or [],
        artifacts,
    )
    return {
        "goal": goal,
        "goal_spec": goal_spec,
        "current_stage": current_stage,
        "done_items": done_items,
        "remaining_items": remaining_items,
        "deferred_items": deferred_items,
        "artifacts": [_format_artifact_view(a, include_content=False) for a in artifacts],
        "outcomes": outcomes_view,
        "steps": steps_view,
        "roadmap_summary": roadmap_summary,
    }


def _clean_optional_commit_ref(value: Any, field_name: str) -> str:
    if value is None:
        return ""
    if not isinstance(value, str):
        raise ValidationError(f"{field_name} must be a string")
    trimmed = value.strip()
    if not trimmed:
        return ""
    if len(trimmed) > MAX_COMMIT_REF_CHARS or not HEX_COMMIT_RE.match(trimmed):
        raise ValidationError(
            f"{field_name} must be a 7..{MAX_COMMIT_REF_CHARS} character hexadecimal Git commit SHA "
            "(e.g. from 'git rev-parse HEAD'); mutable symbolic refs like 'HEAD' or 'main' "
            "do not uniquely identify a code version"
        )
    return trimmed.lower()


def _commits_match(sha_a: str, sha_b: str) -> bool:
    if not sha_a or not sha_b:
        return False
    if sha_a == sha_b:
        return True
    if not (HEX_COMMIT_RE.match(sha_a) and HEX_COMMIT_RE.match(sha_b)):
        return False
    a_low = sha_a.lower()
    b_low = sha_b.lower()
    if len(a_low) == len(b_low):
        return a_low == b_low
    short, full = (a_low, b_low) if len(a_low) < len(b_low) else (b_low, a_low)
    return full.startswith(short)


def _clean_optional_verification(value: Any, field_name: str = "verification") -> str:
    raw = _clean_optional_text(value, field_name, MAX_VERIFICATION_CHARS)
    return " ".join(raw.split()) if raw else ""


def _parse_turn_version_fields(
    turn_obj: Mapping[str, Any] | dict[str, Any],
    *,
    actor: str,
    fallback_obj: Mapping[str, Any] | dict[str, Any] | None = None,
) -> tuple[str, str, str, str]:
    def _pick_field(name: str) -> Any:
        has_primary = name in turn_obj and turn_obj.get(name) is not None
        has_fb = fallback_obj is not None and name in fallback_obj and fallback_obj.get(name) is not None
        if has_primary and has_fb and turn_obj.get(name) != fallback_obj.get(name):
            raise ValidationError(
                f"conflicting {name} values between initial_turn and top-level payload"
            )
        if has_primary:
            return turn_obj.get(name)
        if has_fb and fallback_obj is not None:
            return fallback_obj.get(name)
        return None

    base_commit = _clean_optional_commit_ref(_pick_field("base_commit"), "base_commit")
    head_commit = _clean_optional_commit_ref(_pick_field("head_commit"), "head_commit")
    reviewed_commit = _clean_optional_commit_ref(_pick_field("reviewed_commit"), "reviewed_commit")
    verification = _clean_optional_verification(_pick_field("verification"), "verification")

    if actor == "developer" and reviewed_commit:
        raise ValidationError(
            "only reviewer can set reviewed_commit; author should pass base_commit and/or head_commit"
        )
    if actor == "reviewer" and (base_commit or head_commit):
        raise ValidationError(
            "only author can set base_commit or head_commit; reviewer should pass reviewed_commit"
        )
    return base_commit, head_commit, reviewed_commit, verification


def _parse_turn_question_fields(
    turn_obj: Mapping[str, Any] | dict[str, Any],
    *,
    action: str,
    fallback_obj: Mapping[str, Any] | dict[str, Any] | None = None,
) -> tuple[list[str], str]:
    def _pick_opt_field(names: tuple[str, ...], label: str) -> Any:
        primary_vals = [
            (n, turn_obj.get(n))
            for n in names
            if n in turn_obj and turn_obj.get(n) is not None
        ]
        fb_vals = [
            (n, fallback_obj.get(n))
            for n in names
            if fallback_obj is not None and n in fallback_obj and fallback_obj.get(n) is not None
        ]
        if len(primary_vals) > 1 and primary_vals[0][1] != primary_vals[1][1]:
            raise ValidationError(f"conflicting {label} aliases in turn payload")
        if len(fb_vals) > 1 and fb_vals[0][1] != fb_vals[1][1]:
            raise ValidationError(f"conflicting {label} aliases in payload")
        if primary_vals and fb_vals and primary_vals[0][1] != fb_vals[0][1]:
            raise ValidationError(
                f"conflicting {label} values between initial_turn and top-level payload"
            )
        if primary_vals:
            return primary_vals[0][1]
        if fb_vals:
            return fb_vals[0][1]
        return None

    raw_options = _pick_opt_field(("options", "question_options"), "options")
    raw_rec = _pick_opt_field(("recommendation",), "recommendation")

    cleaned_options: list[str] = []
    if raw_options is not None:
        if not isinstance(raw_options, list):
            raise ValidationError("options must be a list of strings")
        if len(raw_options) > MAX_ASK_OPTIONS:
            raise ValidationError(f"options cannot exceed {MAX_ASK_OPTIONS} items")
        for idx, item in enumerate(raw_options, start=1):
            line = _clean_required_line(item, "options item", MAX_ASK_OPTION_CHARS)
            m_num = re.match(r"^(\d{1,2})[.)]\s+(.+)$", line)
            if m_num and int(m_num.group(1)) == idx:
                line = m_num.group(2).strip()
            cleaned_options.append(line)

    cleaned_rec = ""
    if raw_rec is not None:
        raw_rec_str = _clean_optional_text(raw_rec, "recommendation", MAX_RECOMMENDATION_CHARS)
        cleaned_rec = " ".join(raw_rec_str.split()) if raw_rec_str else ""

    if (cleaned_options or cleaned_rec) and action != "ask_operator":
        raise ValidationError("options and recommendation are only valid when action is 'ask_operator'")
    return cleaned_options, cleaned_rec


def _compute_room_activity_meta(
    room_view: Mapping[str, Any],
    *,
    now: float,
    pickup_timeout_sec: float,
    stall_threshold_sec: float,
) -> dict[str, Any]:
    ball = str(room_view.get("ball") or "developer")
    work_state = str(room_view.get("work_state") or "handed_off")
    ball_updated_at = float(room_view.get("ball_updated_at") or room_view.get("updated_at") or now)
    ball_claimed_at_raw = room_view.get("ball_claimed_at")
    ball_claimed_at = float(ball_claimed_at_raw) if ball_claimed_at_raw is not None else None
    ball_activity_at = float(
        room_view.get("ball_activity_at")
        or (ball_claimed_at if ball_claimed_at is not None else ball_updated_at)
    )
    is_timed_out = bool(room_view.get("opponent_timed_out"))
    operator_answered = bool(room_view.get("operator_answered"))
    op_ans_at_raw = room_view.get("operator_answer_at")
    op_ans_at = float(op_ans_at_raw) if op_ans_at_raw is not None else None
    pickup_limit = pickup_timeout_sec if pickup_timeout_sec > 0 else stall_threshold_sec

    if ball == "done":
        return {
            "activity_state": "completed",
            "ball_holder": None,
            "last_activity_at": ball_updated_at,
            "silence_episode_anchor": None,
        }

    if ball in ("operator_dev", "operator_rev"):
        owner_role = "author" if ball == "operator_dev" else "reviewer"
        if not operator_answered:
            return {
                "activity_state": "waiting_operator",
                "ball_holder": "operator",
                "last_activity_at": ball_updated_at,
                "silence_episode_anchor": None,
            }
        anchor = op_ans_at if op_ans_at is not None else ball_updated_at
        stalled = bool(pickup_limit > 0 and max(0.0, now - anchor) >= pickup_limit)
        return {
            "activity_state": "stalled" if stalled else "waiting_operator_pickup",
            "ball_holder": owner_role,
            "last_activity_at": anchor,
            "silence_episode_anchor": anchor,
        }

    holder = "author" if ball == "developer" else "reviewer"
    if work_state == "in_progress":
        anchor = ball_activity_at
        stalled = bool(
            is_timed_out
            or (stall_threshold_sec > 0 and max(0.0, now - anchor) >= stall_threshold_sec)
        )
        return {
            "activity_state": "stalled" if stalled else "working",
            "ball_holder": holder,
            "last_activity_at": anchor,
            "silence_episode_anchor": anchor,
        }

    anchor = ball_updated_at
    stalled = bool(
        is_timed_out or (pickup_limit > 0 and max(0.0, now - anchor) >= pickup_limit)
    )
    return {
        "activity_state": "stalled" if stalled else "waiting_pickup",
        "ball_holder": holder,
        "last_activity_at": anchor,
        "silence_episode_anchor": anchor,
    }


def _compute_project_activity_meta(
    *,
    phase: str,
    dev_work_state: str,
    developer_client: str,
    active_room_view: Mapping[str, Any] | None,
    updated_at: float,
    completed_at: float | None,
    paused_at: float | None,
    dev_state_updated_at: float | None,
    last_model_activity_at: float | None,
    external_wait_answered: bool,
    external_wait_answer_at: float | None,
    now: float,
    pickup_timeout_sec: float,
    stall_threshold_sec: float,
) -> dict[str, Any]:
    if phase == "completed":
        return {
            "activity_state": "completed",
            "ball_holder": None,
            "last_activity_at": float(completed_at if completed_at is not None else updated_at),
            "silence_episode_anchor": None,
        }

    if active_room_view is not None and active_room_view.get("ball") != "done":
        return {
            "activity_state": str(active_room_view["activity_state"]),
            "ball_holder": active_room_view["ball_holder"],
            "last_activity_at": float(active_room_view["last_activity_at"]),
            "silence_episode_anchor": active_room_view["silence_episode_anchor"],
        }

    if phase == "paused":
        return {
            "activity_state": "paused",
            "ball_holder": "operator",
            "last_activity_at": float(paused_at if paused_at is not None else updated_at),
            "silence_episode_anchor": None,
        }

    pickup_limit = pickup_timeout_sec if pickup_timeout_sec > 0 else stall_threshold_sec
    eff_dev_state = dev_work_state if dev_work_state in DEV_WORK_STATES else "waiting_pickup"

    if eff_dev_state == "waiting_external":
        if external_wait_answered:
            anchor = float(
                external_wait_answer_at
                if external_wait_answer_at is not None
                else (dev_state_updated_at if dev_state_updated_at is not None else updated_at)
            )
            stalled = bool(pickup_limit > 0 and max(0.0, now - anchor) >= pickup_limit)
            return {
                "activity_state": "stalled" if stalled else "waiting_pickup",
                "ball_holder": "author",
                "last_activity_at": anchor,
                "silence_episode_anchor": anchor,
            }
        return {
            "activity_state": "listening_idle",
            "ball_holder": "operator",
            "last_activity_at": float(
                dev_state_updated_at if dev_state_updated_at is not None else updated_at
            ),
            "silence_episode_anchor": None,
        }

    if eff_dev_state == "waiting_pickup":
        anchor = float(dev_state_updated_at if dev_state_updated_at is not None else updated_at)
        stalled = bool(pickup_limit > 0 and max(0.0, now - anchor) >= pickup_limit)
        return {
            "activity_state": "stalled" if stalled else "waiting_pickup",
            "ball_holder": "author",
            "last_activity_at": anchor,
            "silence_episode_anchor": anchor,
        }

    anchor = float(
        last_model_activity_at
        if last_model_activity_at is not None
        else (dev_state_updated_at if dev_state_updated_at is not None else updated_at)
    )
    stalled = bool(stall_threshold_sec > 0 and max(0.0, now - anchor) >= stall_threshold_sec)
    return {
        "activity_state": "stalled" if stalled else "working",
        "ball_holder": "author",
        "last_activity_at": anchor,
        "silence_episode_anchor": anchor,
    }


def _reject_version_or_findings_without_turn(
    payload: Mapping[str, Any] | dict[str, Any],
    *,
    context: str,
) -> None:
    present = [
        k
        for k in (
            "findings",
            "base_commit",
            "head_commit",
            "reviewed_commit",
            "verification",
            "options",
            "question_options",
            "recommendation",
        )
        if k in payload and payload.get(k) is not None
    ]
    if present:
        raise ValidationError(f"{', '.join(present)} cannot be passed to {context}")


def _extract_initial_findings_patch(
    payload: Mapping[str, Any] | dict[str, Any],
    initial_turn: Mapping[str, Any] | dict[str, Any],
) -> list[dict[str, Any]] | None:
    has_top = "findings" in payload and payload.get("findings") is not None
    has_turn = "findings" in initial_turn and initial_turn.get("findings") is not None
    if has_top and has_turn and payload.get("findings") != initial_turn.get("findings"):
        raise ValidationError(
            "conflicting findings values between initial_turn and top-level payload"
        )
    if has_turn:
        return _parse_findings_patch(initial_turn.get("findings"))
    if has_top:
        return _parse_findings_patch(payload.get("findings"))
    return None


def _empty_version_binding() -> dict[str, Any]:
    return {
        "has_version_info": False,
        "base_commit": "",
        "head_commit": "",
        "head_turn_seq": None,
        "author_verification": "",
        "reviewed_commit": "",
        "reviewed_turn_seq": None,
        "reviewer_verification": "",
        "head_verified": False,
    }


def _compute_version_binding_from_turns(turn_rows: list[Any]) -> dict[str, Any]:
    base_commit = ""
    head_commit = ""
    head_turn_seq: int | None = None
    author_verification = ""
    reviewed_commit = ""
    reviewed_turn_seq: int | None = None
    reviewer_verification = ""

    for row in turn_rows:
        keys = row.keys() if hasattr(row, "keys") else ()
        seq = int(row["seq"])
        actor = str(row["actor"] or "")
        b_c = str(row["base_commit"] or "") if "base_commit" in keys else ""
        h_c = str(row["head_commit"] or "") if "head_commit" in keys else ""
        rev_c = str(row["reviewed_commit"] or "") if "reviewed_commit" in keys else ""
        ver_txt = str(row["verification"] or "") if "verification" in keys else ""

        if actor == "developer":
            if b_c:
                base_commit = b_c
            if h_c:
                if not _commits_match(h_c, head_commit):
                    head_commit = h_c
                    author_verification = ver_txt
                else:
                    if len(h_c) >= len(head_commit):
                        head_commit = h_c
                    if ver_txt:
                        author_verification = ver_txt
                head_turn_seq = seq
            elif ver_txt and not head_commit:
                author_verification = ver_txt
        elif actor == "reviewer":
            if rev_c:
                if not _commits_match(rev_c, reviewed_commit):
                    reviewed_commit = rev_c
                    reviewer_verification = ver_txt
                else:
                    if len(rev_c) >= len(reviewed_commit):
                        reviewed_commit = rev_c
                    if ver_txt:
                        reviewer_verification = ver_txt
                reviewed_turn_seq = seq
            elif ver_txt and not reviewed_commit:
                reviewer_verification = ver_txt

    has_info = bool(
        base_commit
        or head_commit
        or reviewed_commit
        or author_verification
        or reviewer_verification
    )
    head_verified = _commits_match(head_commit, reviewed_commit)
    return {
        "has_version_info": has_info,
        "base_commit": base_commit,
        "head_commit": head_commit,
        "head_turn_seq": head_turn_seq,
        "author_verification": author_verification,
        "reviewed_commit": reviewed_commit,
        "reviewed_turn_seq": reviewed_turn_seq,
        "reviewer_verification": reviewer_verification,
        "head_verified": head_verified,
    }


def _parse_findings_patch(value: Any) -> list[dict[str, Any]]:
    if not isinstance(value, list):
        raise ValidationError("findings must be a list of finding objects")
    if len(value) > MAX_FINDINGS:
        raise ValidationError(f"findings exceeds maximum of {MAX_FINDINGS} items")
    parsed: list[dict[str, Any]] = []
    seen_keys: set[str] = set()
    for idx, entry in enumerate(value):
        if not isinstance(entry, dict):
            raise ValidationError(f"findings[{idx}] must be an object")
        unknown = sorted(set(entry.keys()) - ALLOWED_FINDING_PATCH_KEYS)
        if unknown:
            raise ValidationError(f"unknown field(s) in findings[{idx}]: {', '.join(unknown)}")
        raw_key = entry.get("key")
        if not isinstance(raw_key, str) or not ARTIFACT_KEY_RE.match(raw_key.strip()):
            raise ValidationError(
                f"findings[{idx}].key must match [A-Za-z0-9._-]{{1,{MAX_FINDING_KEY_CHARS}}}"
            )
        key = raw_key.strip()
        if key in seen_keys:
            raise ValidationError(f"duplicate finding key in patch: {key!r}")
        seen_keys.add(key)

        severity: str | None = None
        if "severity" in entry and entry["severity"] is not None:
            raw_sev = entry["severity"]
            if not isinstance(raw_sev, str) or raw_sev.strip() not in FINDING_SEVERITIES:
                raise ValidationError(
                    f"findings[{idx}].severity must be one of {sorted(FINDING_SEVERITIES)}"
                )
            severity = raw_sev.strip()

        title: str | None = None
        if "title" in entry and entry["title"] is not None:
            title = _clean_required_line(
                entry["title"],
                f"findings[{idx}].title",
                MAX_FINDING_TITLE_CHARS,
            )

        location: str | None = None
        if "location" in entry and entry["location"] is not None:
            raw_loc = _clean_optional_text(
                entry["location"],
                f"findings[{idx}].location",
                MAX_FINDING_LOCATION_CHARS,
            )
            location = " ".join(raw_loc.split()) if raw_loc else ""

        status: str | None = None
        if "status" in entry and entry["status"] is not None:
            raw_st = entry["status"]
            if not isinstance(raw_st, str) or raw_st.strip() not in FINDING_STATUSES:
                raise ValidationError(
                    f"findings[{idx}].status must be one of {sorted(FINDING_STATUSES)}"
                )
            status = raw_st.strip()

        resolution: str | None = None
        if "resolution" in entry and entry["resolution"] is not None:
            raw_res = _clean_optional_text(
                entry["resolution"],
                f"findings[{idx}].resolution",
                MAX_FINDING_RESOLUTION_CHARS,
            )
            resolution = " ".join(raw_res.split()) if raw_res else ""

        parsed.append(
            {
                "key": key,
                "severity": severity,
                "title": title,
                "location": location,
                "status": status,
                "resolution": resolution,
            }
        )
    return parsed


def _load_stored_findings(raw: Any) -> list[dict[str, Any]]:
    items: list[dict[str, Any]] = []
    for entry in _safe_json_list(raw):
        if not isinstance(entry, dict):
            continue
        key = str(entry.get("key") or "").strip()
        if not key:
            continue
        severity = str(entry.get("severity") or "blocking").strip()
        if severity not in FINDING_SEVERITIES:
            severity = "blocking"
        status = str(entry.get("status") or "open").strip()
        if status not in FINDING_STATUSES:
            status = "open"
        opened_by = str(entry.get("opened_by") or "reviewer").strip()
        if opened_by not in ("author", "reviewer"):
            opened_by = "reviewer"
        raw_pend = entry.get("pending_commit_seq")
        pend_seq = (
            int(raw_pend)
            if isinstance(raw_pend, int) and not isinstance(raw_pend, bool) and raw_pend >= 0
            else None
        )
        items.append(
            {
                "key": key,
                "severity": severity,
                "title": str(entry.get("title") or ""),
                "location": str(entry.get("location") or ""),
                "status": status,
                "resolution": str(entry.get("resolution") or ""),
                "opened_by": opened_by,
                "opened_turn_seq": int(entry.get("opened_turn_seq") or 0),
                "updated_turn_seq": int(entry.get("updated_turn_seq") or 0),
                "addressed_commit": str(entry.get("addressed_commit") or ""),
                "verified_commit": str(entry.get("verified_commit") or ""),
                "updated_at": float(entry.get("updated_at") or 0.0),
                "pending_commit_seq": pend_seq,
            }
        )
    return items


def _format_finding_view(entry: dict[str, Any]) -> dict[str, Any]:
    return {
        "key": str(entry["key"]),
        "severity": str(entry.get("severity") or "blocking"),
        "title": str(entry.get("title") or ""),
        "location": str(entry.get("location") or ""),
        "status": str(entry.get("status") or "open"),
        "resolution": str(entry.get("resolution") or ""),
        "opened_by": str(entry.get("opened_by") or "reviewer"),
        "opened_turn_seq": int(entry.get("opened_turn_seq") or 0),
        "updated_turn_seq": int(entry.get("updated_turn_seq") or 0),
        "addressed_commit": str(entry.get("addressed_commit") or ""),
        "verified_commit": str(entry.get("verified_commit") or ""),
        "updated_at": float(entry.get("updated_at") or 0.0),
    }


def _apply_findings_patch(
    prev_findings: list[dict[str, Any]],
    parsed_patch: list[dict[str, Any]] | None,
    *,
    actor: str,
    turn_seq: int,
    is_turn_commit: bool = True,
    pending_progress_seq: int | None = None,
    eff_head_commit: str = "",
    eff_reviewed_commit: str = "",
    now: float,
) -> tuple[list[dict[str, Any]], bool, list[str]]:
    by_key: dict[str, dict[str, Any]] = {str(f["key"]): dict(f) for f in prev_findings}
    order: list[str] = [str(f["key"]) for f in prev_findings]
    active_pend_seq = (
        pending_progress_seq
        if (is_turn_commit and pending_progress_seq is not None)
        else turn_seq
    )

    for inp in parsed_patch or []:
        key = str(inp["key"])
        prev = by_key.get(key)
        if prev is None:
            if len(order) >= MAX_FINDINGS:
                raise ValidationError(f"room findings cannot exceed {MAX_FINDINGS} items")
            req_status = str(inp["status"] or "open")
            if req_status != "open":
                raise ValidationError(
                    f"new finding {key!r} must start with status 'open' (got {req_status!r})"
                )
            if inp["title"] is None:
                raise ValidationError(
                    f"finding {key!r} requires a non-empty 'title' when opened"
                )
            eff_sev = str(inp["severity"] or "blocking")
            eff_loc = str(inp["location"] or "") if inp["location"] is not None else ""
            eff_res = str(inp["resolution"] or "") if inp["resolution"] is not None else ""
            by_key[key] = {
                "key": key,
                "severity": eff_sev,
                "title": str(inp["title"]),
                "location": eff_loc,
                "status": "open",
                "resolution": eff_res,
                "opened_by": "author" if actor == "developer" else "reviewer",
                "opened_turn_seq": turn_seq,
                "updated_turn_seq": turn_seq,
                "addressed_commit": "",
                "verified_commit": "",
                "updated_at": now,
                "pending_commit_seq": None,
            }
            order.append(key)
            continue

        prev_status = str(prev.get("status") or "open")
        prev_sev = str(prev.get("severity") or "blocking")
        prev_title = str(prev.get("title") or "")
        prev_loc = str(prev.get("location") or "")
        prev_res = str(prev.get("resolution") or "")
        prev_addr_c = str(prev.get("addressed_commit") or "")
        prev_ver_c = str(prev.get("verified_commit") or "")
        prev_pend_seq = prev.get("pending_commit_seq")

        if actor == "developer":
            if inp["severity"] is not None and inp["severity"] != prev_sev:
                raise ValidationError(
                    f"author cannot change severity of existing finding {key!r}"
                )
            if inp["title"] is not None and inp["title"] != prev_title:
                raise ValidationError(
                    f"author cannot change title of existing finding {key!r}"
                )
            req_status = str(inp["status"]) if inp["status"] is not None else prev_status
            if req_status in ("verified", "dismissed"):
                raise ValidationError(
                    f"author cannot mark finding {key!r} as {req_status!r}; "
                    "mark it 'addressed' with a resolution so reviewer can verify it"
                )
            if prev_status in ("verified", "dismissed"):
                raise ValidationError(
                    f"author cannot modify {prev_status!r} finding {key!r}; "
                    "ask reviewer in turn details if it needs to be reopened"
                )
            eff_sev = prev_sev
            eff_title = prev_title
            eff_loc = inp["location"] if inp["location"] is not None else prev_loc
            if req_status == "addressed":
                if prev_status != "addressed":
                    if not inp["resolution"]:
                        raise ValidationError(
                            f"marking finding {key!r} as 'addressed' requires a non-empty 'resolution' in this update"
                        )
                    eff_res = str(inp["resolution"])
                elif inp["resolution"] is not None:
                    if not inp["resolution"]:
                        raise ValidationError(
                            f"finding {key!r} in status 'addressed' requires a non-empty 'resolution'"
                        )
                    eff_res = str(inp["resolution"])
                else:
                    eff_res = prev_res

                explicitly_readdressed = (
                    inp["status"] == "addressed"
                    or prev_status != "addressed"
                    or inp["resolution"] is not None
                )
                if explicitly_readdressed:
                    next_addr_c = ""
                    next_pend_seq = active_pend_seq
                else:
                    next_addr_c = prev_addr_c
                    next_pend_seq = prev_pend_seq
            else:
                if inp["resolution"] is not None:
                    eff_res = str(inp["resolution"])
                elif prev_status == "open":
                    eff_res = prev_res
                else:
                    eff_res = ""
                next_addr_c = ""
                next_pend_seq = None
            next_ver_c = ""
        else:
            req_status = str(inp["status"]) if inp["status"] is not None else prev_status
            if req_status == "addressed":
                raise ValidationError(
                    f"reviewer cannot mark finding {key!r} as 'addressed'; "
                    "use 'verified', 'open', or 'dismissed'"
                )
            eff_sev = inp["severity"] if inp["severity"] is not None else prev_sev
            eff_title = inp["title"] if inp["title"] is not None else prev_title
            eff_loc = inp["location"] if inp["location"] is not None else prev_loc

            if req_status == "dismissed":
                if prev_status != "dismissed":
                    if not inp["resolution"]:
                        raise ValidationError(
                            f"dismissing finding {key!r} requires a non-empty 'resolution' reason in this update"
                        )
                    eff_res = str(inp["resolution"])
                elif inp["resolution"] is not None:
                    if not inp["resolution"]:
                        raise ValidationError(
                            f"dismissed finding {key!r} requires a non-empty 'resolution' reason"
                        )
                    eff_res = str(inp["resolution"])
                else:
                    eff_res = prev_res
                next_addr_c = ""
                next_ver_c = ""
                next_pend_seq = None
            elif req_status == "open":
                if inp["resolution"] is not None:
                    eff_res = str(inp["resolution"])
                elif prev_status == "open":
                    eff_res = prev_res
                else:
                    eff_res = ""
                next_addr_c = ""
                next_ver_c = ""
                next_pend_seq = None
            else:
                # req_status == "verified"
                if inp["resolution"] is not None:
                    eff_res = str(inp["resolution"])
                elif prev_status in ("addressed", "verified"):
                    eff_res = prev_res
                else:
                    eff_res = ""
                next_addr_c = prev_addr_c
                explicitly_reverified = (
                    inp["status"] == "verified"
                    or prev_status != "verified"
                    or inp["resolution"] is not None
                )
                if explicitly_reverified:
                    next_ver_c = ""
                    next_pend_seq = active_pend_seq
                else:
                    next_ver_c = prev_ver_c
                    next_pend_seq = prev_pend_seq

        item_changed = (
            eff_sev != prev_sev
            or eff_title != prev_title
            or eff_loc != prev_loc
            or req_status != prev_status
            or eff_res != prev_res
            or next_addr_c != prev_addr_c
            or next_ver_c != prev_ver_c
            or next_pend_seq != prev_pend_seq
        )
        updated_item = dict(prev)
        updated_item.update(
            {
                "severity": eff_sev,
                "title": eff_title,
                "location": eff_loc,
                "status": req_status,
                "resolution": eff_res,
                "addressed_commit": next_addr_c,
                "verified_commit": next_ver_c,
                "pending_commit_seq": next_pend_seq,
                "updated_turn_seq": turn_seq if item_changed else int(prev.get("updated_turn_seq") or 0),
                "updated_at": now if item_changed else float(prev.get("updated_at") or now),
            }
        )
        by_key[key] = updated_item

    bound_keys: list[str] = []
    if is_turn_commit:
        for key in order:
            item = by_key[key]
            if item.get("pending_commit_seq") != active_pend_seq:
                continue
            if actor == "developer" and item.get("status") == "addressed":
                patched = dict(item)
                patched["addressed_commit"] = eff_head_commit
                patched["pending_commit_seq"] = None
                patched["updated_turn_seq"] = turn_seq
                patched["updated_at"] = now
                by_key[key] = patched
                bound_keys.append(key)
            elif actor == "reviewer" and item.get("status") == "verified":
                patched = dict(item)
                patched["verified_commit"] = eff_reviewed_commit
                patched["pending_commit_seq"] = None
                patched["updated_turn_seq"] = turn_seq
                patched["updated_at"] = now
                by_key[key] = patched
                bound_keys.append(key)

    next_list = [by_key[k] for k in order]
    return next_list, (next_list != prev_findings), bound_keys


def _build_findings_summary(findings: list[dict[str, Any]]) -> dict[str, int]:
    open_b = 0
    addr_b = 0
    ver_b = 0
    dis_b = 0
    open_nb = 0
    addr_nb = 0
    ver_nb = 0
    dis_nb = 0
    for item in findings:
        is_blk = item.get("severity", "blocking") == "blocking"
        st = item.get("status", "open")
        if is_blk:
            if st == "open":
                open_b += 1
            elif st == "addressed":
                addr_b += 1
            elif st == "verified":
                ver_b += 1
            elif st == "dismissed":
                dis_b += 1
        else:
            if st == "open":
                open_nb += 1
            elif st == "addressed":
                addr_nb += 1
            elif st == "verified":
                ver_nb += 1
            elif st == "dismissed":
                dis_nb += 1
    return {
        "total": len(findings),
        "blocking_total": open_b + addr_b + ver_b + dis_b,
        "open_blocking": open_b,
        "addressed_blocking": addr_b,
        "verified_blocking": ver_b,
        "dismissed_blocking": dis_b,
        "unresolved_blocking": open_b + addr_b,
        "non_blocking_total": open_nb + addr_nb + ver_nb + dis_nb,
        "open_non_blocking": open_nb,
        "addressed_non_blocking": addr_nb,
        "verified_non_blocking": ver_nb,
        "dismissed_non_blocking": dis_nb,
    }


def _ensure_reviewer_commit_matches_head(
    *,
    room_id: str,
    action: str,
    room_head_commit: str,
    prior_reviewed_commit: str,
    turn_reviewed_commit: str,
    verifying_finding_keys: list[str],
    verifying_artifact_keys: list[str] | None = None,
) -> None:
    art_keys = [str(k) for k in (verifying_artifact_keys or []) if str(k)]
    requires_matching_version = (
        (action == "done")
        or bool(verifying_finding_keys)
        or bool(art_keys)
    )
    if not requires_matching_version:
        return

    def _describe_op() -> str:
        if action == "done":
            return f"approve/close room {room_id!r}"
        parts: list[str] = []
        if verifying_finding_keys:
            parts.append(f"verify finding(s) {', '.join(verifying_finding_keys)}")
        if art_keys:
            parts.append(f"verify artifact(s) {', '.join(art_keys)}")
        return f"{' and '.join(parts)} in room {room_id!r}"

    if turn_reviewed_commit:
        if room_head_commit and not _commits_match(room_head_commit, turn_reviewed_commit):
            raise ConflictError(
                "commit_mismatch",
                f"cannot {_describe_op()}: reviewer reviewed_commit {turn_reviewed_commit!r} "
                f"does not match author's latest head_commit {room_head_commit!r}; "
                f"inspect {room_head_commit!r} and pass reviewed_commit={room_head_commit!r}",
            )
    elif room_head_commit and prior_reviewed_commit and not _commits_match(
        room_head_commit, prior_reviewed_commit
    ):
        raise ConflictError(
            "commit_mismatch",
            f"cannot {_describe_op()}: author's latest head_commit is {room_head_commit!r} "
            f"while reviewer's last reviewed_commit is {prior_reviewed_commit!r}; "
            f"inspect {room_head_commit!r} and pass reviewed_commit={room_head_commit!r}",
        )


def _ensure_no_unresolved_blocking_findings(
    findings: list[dict[str, Any]],
    *,
    actor: str,
    room_id: str,
) -> None:
    unresolved: list[str] = []
    for item in findings:
        if item.get("severity", "blocking") != "blocking":
            continue
        st = str(item.get("status") or "open")
        if st in UNRESOLVED_FINDING_STATUSES:
            label = (
                f"{item['key']} (addressed, awaiting reviewer verification)"
                if st == "addressed"
                else f"{item['key']} (open)"
            )
            unresolved.append(label)
    if not unresolved:
        return
    if actor == "reviewer":
        hint = (
            "verify or dismiss each blocking finding in 'send' via JSON "
            '\'"findings": [{"key": "<key>", "status": "verified"}]\' '
            "(or '--verify-finding <key>' / '--dismiss-finding <key>::<reason>'; "
            "run 'bin/xreview sync-skill' or 'git pull --ff-only' if your CLI predates room findings)"
        )
    else:
        hint = (
            "author cannot close a room while blocking findings await reviewer confirmation; "
            "mark fixes via '--address-finding <key>::<resolution>' and pass the turn to reviewer "
            "('action': 'review') so reviewer can verify or dismiss them"
        )
    raise ConflictError(
        "unresolved_blocking_findings",
        f"cannot close room {room_id!r} while blocking findings remain unverified: "
        f"{', '.join(unresolved)}; {hint}",
    )


class ReviewStore:
    """Thread-safe SQLite store for cross-review rooms, transitions, and historical SSE events."""

    def __init__(
        self,
        db_path: str | Path,
        clock: Callable[[], float] = time.time,
        admin_token: str | None = None,
        opponent_timeout_sec: float = DEFAULT_OPPONENT_TIMEOUT_SEC,
        pickup_timeout_sec: float = DEFAULT_PICKUP_TIMEOUT_SEC,
        *,
        stall_threshold_sec: float = DEFAULT_STALL_THRESHOLD_SEC,
        notify_webhook_url: str | None = None,
        notify_webhook_timeout_sec: float = DEFAULT_WEBHOOK_TIMEOUT_SEC,
        notify_webhook_max_attempts: int = DEFAULT_WEBHOOK_MAX_ATTEMPTS,
        notify_webhook_retry_base_sec: float = DEFAULT_WEBHOOK_RETRY_BASE_SEC,
        public_base_url: str | None = None,
        webhook_sender: Callable[[str, dict[str, str], bytes, float], tuple[int, str]] | None = None,
        start_webhook_worker: bool = True,
    ) -> None:
        self.db_path = Path(db_path)
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        self._wal_path = Path(str(self.db_path) + "-wal")
        self._clock = clock
        self.opponent_timeout_sec = float(opponent_timeout_sec)
        self.pickup_timeout_sec = float(pickup_timeout_sec)
        self.stall_threshold_sec = float(stall_threshold_sec)
        self.notify_webhook_url = _clean_webhook_url(notify_webhook_url, "notify_webhook_url")
        self.public_base_url = _clean_public_base_url(public_base_url, "public_base_url")
        if float(notify_webhook_timeout_sec) <= 0:
            raise ValueError("notify_webhook_timeout_sec must be positive")
        if int(notify_webhook_max_attempts) < 1:
            raise ValueError("notify_webhook_max_attempts must be >= 1")
        if float(notify_webhook_retry_base_sec) < 0:
            raise ValueError("notify_webhook_retry_base_sec must be >= 0")
        self.notify_webhook_timeout_sec = float(notify_webhook_timeout_sec)
        self.notify_webhook_max_attempts = int(notify_webhook_max_attempts)
        self.notify_webhook_retry_base_sec = float(notify_webhook_retry_base_sec)
        self._webhook_sender = webhook_sender or _default_webhook_sender
        self._webhook_enabled = bool(self.notify_webhook_url)
        self.admin_token = admin_token or secrets.token_hex(24)
        self._admin_token_hash = _hash_token(self.admin_token)
        self.browser_read_token = hmac.new(
            self.admin_token.encode("utf-8"),
            b"xreview-browser-read-v1",
            hashlib.sha256,
        ).hexdigest()
        self._browser_read_token_hash = _hash_token(self.browser_read_token)
        self._lock = threading.RLock()
        self._cond = threading.Condition(self._lock)
        self._write_gen = 0
        self._closed = False
        self._next_timeout_deadline_ts: float | None = None
        self._deadline_db_sig: tuple[int, int, int, int] = (0, 0, 0, 0)
        self._cli_listeners: dict[tuple[str, str], int] = {}
        self._event_wake_callbacks: list[Callable[[], None]] = []
        self._webhook_delivery_lock = threading.Lock()
        self._webhook_wake_lock = threading.Lock()
        self._webhook_cond = threading.Condition(self._webhook_wake_lock)
        self._webhook_wake_gen = 0
        self._webhook_stop = threading.Event()
        self._webhook_thread: threading.Thread | None = None
        self._init_schema()
        if start_webhook_worker and self._webhook_enabled:
            self.start_webhook_worker()

    def start_webhook_worker(self) -> None:
        """Start the background post-commit webhook delivery worker if enabled and not yet running."""
        if not self._webhook_enabled:
            return
        with self._webhook_cond:
            if self._closed or self._webhook_stop.is_set():
                return
            if self._webhook_thread is not None and self._webhook_thread.is_alive():
                return
            self._webhook_thread = threading.Thread(
                target=self._webhook_worker_loop,
                name="xreview-webhook-notifier",
                daemon=True,
            )
            self._webhook_thread.start()

    def _on_empty_timeout_scan(self) -> None:
        """Hook point for deterministic concurrency tests between empty timeout read and publication."""

    def _record_project_presence_event(self, project_id: str) -> None:
        """Emit a lightweight `cli_presence` SSE event on active projects without altering `state_version` or `updated_at`."""
        now = self._clock()
        conn = self._connect()
        recorded = False
        try:
            conn.execute("BEGIN IMMEDIATE")
            p_row = conn.execute(
                "SELECT * FROM projects WHERE project_id = ?",
                (project_id,),
            ).fetchone()
            if p_row is not None and p_row["status"] != "completed":
                cur = conn.execute(
                    """
                    INSERT INTO room_events (
                        room_id, project_id, event_type, turn_seq,
                        snapshot_json, project_snapshot_json, created_at
                    ) VALUES (NULL, ?, 'cli_presence', NULL, NULL, NULL, ?)
                    """,
                    (project_id, now),
                )
                ev_seq = int(cur.lastrowid)
                conn.execute(
                    "UPDATE projects SET event_seq = ? WHERE project_id = ?",
                    (ev_seq, project_id),
                )
                p_row_after = conn.execute(
                    "SELECT * FROM projects WHERE project_id = ?",
                    (project_id,),
                ).fetchone()
                assert p_row_after is not None
                proj_overview = self._build_project_view(conn, p_row_after, include_details=False)
                proj_snap_str = json.dumps(proj_overview, ensure_ascii=False, separators=(",", ":"))
                conn.execute(
                    "UPDATE room_events SET project_snapshot_json = ? WHERE event_seq = ?",
                    (proj_snap_str, ev_seq),
                )
                self._sync_next_timeout_deadline_from_conn(conn)
                recorded = True
            conn.execute("COMMIT")
        except Exception:
            if conn.in_transaction:
                conn.execute("ROLLBACK")
            raise
        finally:
            conn.close()
        if recorded:
            self._refresh_deadline_db_sig()
            self._bump_write_gen_and_notify()

    def _record_room_presence_event(self, room_id: str) -> None:
        """Emit a lightweight `cli_presence` SSE event on standalone rooms without altering `updated_at`."""
        now = self._clock()
        conn = self._connect()
        recorded = False
        try:
            conn.execute("BEGIN IMMEDIATE")
            r_row = conn.execute(
                "SELECT * FROM rooms WHERE room_id = ?",
                (room_id,),
            ).fetchone()
            if r_row is not None and not r_row["project_id"] and r_row["ball"] != "done":
                cur = conn.execute(
                    """
                    INSERT INTO room_events (
                        room_id, project_id, event_type, turn_seq,
                        snapshot_json, project_snapshot_json, created_at
                    ) VALUES (?, NULL, 'cli_presence', NULL, NULL, NULL, ?)
                    """,
                    (room_id, now),
                )
                ev_seq = int(cur.lastrowid)
                conn.execute(
                    "UPDATE rooms SET event_seq = ? WHERE room_id = ?",
                    (ev_seq, room_id),
                )
                r_row_after = conn.execute(
                    "SELECT * FROM rooms WHERE room_id = ?",
                    (room_id,),
                ).fetchone()
                assert r_row_after is not None
                room_overview = self._build_room_view(conn, r_row_after, include_turns=False)
                room_snap_str = json.dumps(room_overview, ensure_ascii=False, separators=(",", ":"))
                conn.execute(
                    "UPDATE room_events SET snapshot_json = ? WHERE event_seq = ?",
                    (room_snap_str, ev_seq),
                )
                self._sync_next_timeout_deadline_from_conn(conn)
                recorded = True
            conn.execute("COMMIT")
        except Exception:
            if conn.in_transaction:
                conn.execute("ROLLBACK")
            raise
        finally:
            conn.close()
        if recorded:
            self._refresh_deadline_db_sig()
            self._bump_write_gen_and_notify()

    def register_event_wake_callback(self, callback: Callable[[], None]) -> None:
        with self._cond:
            self._event_wake_callbacks.append(callback)

    def register_cli_listener(
        self,
        *,
        project_id: str | None = None,
        room_id: str | None = None,
        role: str | None = None,
    ) -> Callable[[], None]:
        """Track live CLI SSE listener connections separately from browser dashboard tabs."""
        if not role or self._closed:
            return lambda: None
        try:
            canonical_role = normalize_role(role, "role")
        except ValidationError:
            return lambda: None

        target_key = f"p:{project_id}" if project_id else (f"r:{room_id}" if room_id else "")
        if not target_key:
            return lambda: None

        eff_proj_id: str | None = None
        eff_active_rid: str | None = None
        eff_standalone_rid: str | None = None
        try:
            with self._read_tx() as conn:
                if project_id:
                    p_row = conn.execute(
                        "SELECT active_room_id, status FROM projects WHERE project_id = ?",
                        (project_id,),
                    ).fetchone()
                    if p_row is not None and p_row["status"] != "completed":
                        eff_proj_id = project_id
                        eff_active_rid = p_row["active_room_id"]
                elif room_id:
                    r_row = conn.execute(
                        """
                        SELECT r.project_id, r.ball, p.active_room_id, p.status
                        FROM rooms r
                        LEFT JOIN projects p ON p.project_id = r.project_id
                        WHERE r.room_id = ?
                        """,
                        (room_id,),
                    ).fetchone()
                    if r_row is not None and r_row["ball"] != "done":
                        if not r_row["project_id"]:
                            eff_standalone_rid = room_id
                        elif (
                            r_row["status"] != "completed"
                            and r_row["active_room_id"] == room_id
                        ):
                            eff_proj_id = str(r_row["project_id"])
                            eff_active_rid = room_id
        except sqlite3.Error:
            eff_proj_id = None
            eff_active_rid = None
            eff_standalone_rid = None

        key = (target_key, canonical_role)
        with self._cond:
            if self._closed:
                return lambda: None
            was_connected = (
                self._is_cli_role_connected(eff_proj_id, eff_active_rid, canonical_role)
                if eff_proj_id
                else (
                    self._is_room_cli_role_connected(eff_standalone_rid, None, canonical_role)
                    if eff_standalone_rid
                    else False
                )
            )
            self._cli_listeners[key] = self._cli_listeners.get(key, 0) + 1
            now_connected = (
                self._is_cli_role_connected(eff_proj_id, eff_active_rid, canonical_role)
                if eff_proj_id
                else (
                    self._is_room_cli_role_connected(eff_standalone_rid, None, canonical_role)
                    if eff_standalone_rid
                    else False
                )
            )
            if eff_proj_id and now_connected != was_connected:
                try:
                    self._record_project_presence_event(eff_proj_id)
                except sqlite3.Error:
                    pass
            elif eff_standalone_rid and now_connected != was_connected:
                try:
                    self._record_room_presence_event(eff_standalone_rid)
                except sqlite3.Error:
                    pass
        released = False

        def _unregister() -> None:
            nonlocal released
            with self._cond:
                if released:
                    return
                released = True
                cur = self._cli_listeners.get(key, 0)
                if cur <= 1:
                    self._cli_listeners.pop(key, None)
                    if (
                        eff_proj_id
                        and not self._closed
                        and self._cli_listeners.get((f"p:{eff_proj_id}", canonical_role), 0) == 0
                    ):
                        try:
                            self._record_project_presence_event(eff_proj_id)
                        except sqlite3.Error:
                            pass
                    elif eff_standalone_rid and not self._closed:
                        try:
                            self._record_room_presence_event(eff_standalone_rid)
                        except sqlite3.Error:
                            pass
                else:
                    self._cli_listeners[key] = cur - 1

        return _unregister

    def _is_room_cli_role_connected(
        self,
        room_id: str,
        project_id: str | None,
        canonical_role: str,
    ) -> bool:
        with self._cond:
            if self._cli_listeners.get((f"r:{room_id}", canonical_role), 0) > 0:
                return True
            if project_id and self._cli_listeners.get((f"p:{project_id}", canonical_role), 0) > 0:
                return True
            return False

    def _is_cli_role_connected(
        self,
        project_id: str,
        active_room_id: str | None,
        canonical_role: str,
    ) -> bool:
        with self._cond:
            if self._cli_listeners.get((f"p:{project_id}", canonical_role), 0) > 0:
                return True
            if active_room_id and self._cli_listeners.get((f"r:{active_room_id}", canonical_role), 0) > 0:
                return True
            return False

    def list_live_project_presence(
        self,
        project_id: str | None = None,
    ) -> list[dict[str, Any]]:
        """Read current live CLI SSE presence for one or all projects after SSE event replay."""
        with self._read_tx() as conn:
            if project_id is not None:
                p_rows = conn.execute(
                    "SELECT project_id, status, active_room_id FROM projects WHERE project_id = ?",
                    (project_id,),
                ).fetchall()
            else:
                p_rows = conn.execute(
                    """
                    SELECT project_id, status, active_room_id
                    FROM projects
                    ORDER BY CASE WHEN status = 'completed' THEN 1 ELSE 0 END ASC,
                             updated_at DESC
                    """
                ).fetchall()
            out: list[dict[str, Any]] = []
            for row in p_rows:
                pid = str(row["project_id"])
                is_comp = str(row["status"] or "active") == "completed"
                active_rid: str | None = row["active_room_id"]
                if active_rid and not is_comp:
                    ar = conn.execute(
                        "SELECT ball FROM rooms WHERE room_id = ?",
                        (active_rid,),
                    ).fetchone()
                    if ar is None or ar["ball"] == "done":
                        active_rid = None
                out.append(
                    {
                        "project_id": pid,
                        "cli_author_connected": (
                            False
                            if is_comp
                            else self._is_cli_role_connected(pid, active_rid, "developer")
                        ),
                        "cli_reviewer_connected": (
                            False
                            if is_comp
                            else self._is_cli_role_connected(pid, active_rid, "reviewer")
                        ),
                    }
                )
            return out

    def list_live_room_presence(self, room_id: str | None = None) -> list[dict[str, Any]]:
        """Read current live CLI SSE connection flags for standalone rooms without advancing event_seq."""
        with self._read_tx() as conn:
            if room_id is not None:
                rows = conn.execute(
                    "SELECT room_id, project_id, ball FROM rooms WHERE room_id = ?",
                    (room_id,),
                ).fetchall()
            else:
                rows = conn.execute(
                    "SELECT room_id, project_id, ball FROM rooms WHERE project_id IS NULL"
                ).fetchall()
            out: list[dict[str, Any]] = []
            for r in rows:
                rid = str(r["room_id"])
                pid = str(r["project_id"]) if r["project_id"] else None
                is_done = str(r["ball"] or "") == "done"
                out.append(
                    {
                        "room_id": rid,
                        "cli_author_connected": (
                            False
                            if is_done
                            else self._is_cli_role_connected(pid, rid, "developer")
                        ),
                        "cli_reviewer_connected": (
                            False
                            if is_done
                            else self._is_cli_role_connected(pid, rid, "reviewer")
                        ),
                    }
                )
            return out

    def close(self) -> None:
        self._webhook_stop.set()
        with self._webhook_cond:
            self._webhook_wake_gen += 1
            self._webhook_cond.notify_all()
        with self._cond:
            self._closed = True
            self._cond.notify_all()
            callbacks = list(self._event_wake_callbacks)
        for cb in callbacks:
            try:
                cb()
            except Exception:
                pass
        if self._webhook_thread is not None and self._webhook_thread.is_alive():
            self._webhook_thread.join(
                timeout=min(5.0, max(0.5, self.notify_webhook_timeout_sec + 1.0))
            )

    def notify_all(self) -> None:
        with self._cond:
            self._cond.notify_all()
            callbacks = list(self._event_wake_callbacks)
        if self._webhook_enabled:
            with self._webhook_cond:
                self._webhook_cond.notify_all()
        for cb in callbacks:
            try:
                cb()
            except Exception:
                pass

    def _bump_write_gen_and_notify(self) -> None:
        with self._cond:
            self._write_gen += 1
            self._cond.notify_all()
            callbacks = list(self._event_wake_callbacks)
        if self._webhook_enabled:
            with self._webhook_cond:
                self._webhook_wake_gen += 1
                self._webhook_cond.notify_all()
        for cb in callbacks:
            try:
                cb()
            except Exception:
                pass

    def _db_file_signature(self) -> tuple[int, int, int, int]:
        """Fast stat-only signature to spot writes made by other OS processes without SQL polling."""
        db_mtime, db_size = 0, 0
        wal_mtime, wal_size = 0, 0
        try:
            st = self.db_path.stat()
            db_mtime, db_size = st.st_mtime_ns, st.st_size
        except OSError:
            pass
        try:
            wst = self._wal_path.stat()
            wal_mtime, wal_size = wst.st_mtime_ns, wst.st_size
        except OSError:
            pass
        return (db_mtime, db_size, wal_mtime, wal_size)

    def verify_token(self, token: str | None) -> None:
        if not token or not secrets.compare_digest(_hash_token(token), self._admin_token_hash):
            raise AuthError("invalid or missing authorization token")

    def verify_read_token(self, token: str | None) -> None:
        if not token:
            raise AuthError("invalid or missing authorization token")
        digest = _hash_token(token)
        is_admin = secrets.compare_digest(digest, self._admin_token_hash)
        is_reader = secrets.compare_digest(digest, self._browser_read_token_hash)
        if not (is_admin or is_reader):
            raise AuthError("invalid or missing authorization token")

    def _connect(self) -> sqlite3.Connection:
        conn = sqlite3.connect(str(self.db_path), timeout=30.0, isolation_level=None)
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA journal_mode = WAL")
        conn.execute("PRAGMA synchronous = NORMAL")
        conn.execute("PRAGMA foreign_keys = ON")
        return conn

    @contextmanager
    def _read_tx(self) -> Iterator[sqlite3.Connection]:
        """Pin a single MVCC read snapshot across multiple SELECT statements in WAL mode."""
        conn = self._connect()
        try:
            conn.execute("BEGIN")
            yield conn
            conn.execute("COMMIT")
        except Exception:
            if conn.in_transaction:
                conn.execute("ROLLBACK")
            raise
        finally:
            conn.close()

    def _init_schema(self) -> None:
        conn = self._connect()
        try:
            conn.executescript(
                """
                CREATE TABLE IF NOT EXISTS projects (
                    project_id TEXT PRIMARY KEY,
                    title TEXT NOT NULL,
                    goal TEXT NOT NULL DEFAULT '',
                    goal_spec TEXT NOT NULL DEFAULT '',
                    current_stage TEXT NOT NULL DEFAULT '',
                    developer_client TEXT NOT NULL,
                    reviewer_client TEXT NOT NULL DEFAULT '',
                    status TEXT NOT NULL DEFAULT 'active',
                    completed_by TEXT,
                    completion_summary TEXT NOT NULL DEFAULT '',
                    done_items_json TEXT NOT NULL DEFAULT '[]',
                    remaining_items_json TEXT NOT NULL DEFAULT '[]',
                    deferred_items_json TEXT NOT NULL DEFAULT '[]',
                    artifacts_json TEXT NOT NULL DEFAULT '[]',
                    outcomes_json TEXT NOT NULL DEFAULT '[]',
                    steps_json TEXT NOT NULL DEFAULT '[]',
                    operator_paused INTEGER NOT NULL DEFAULT 0,
                    pause_reason TEXT NOT NULL DEFAULT '',
                    paused_at REAL,
                    dev_work_state TEXT NOT NULL DEFAULT 'waiting_pickup',
                    dev_state_updated_at REAL,
                    dev_wait_after_op_msg_id INTEGER NOT NULL DEFAULT 0,
                    last_model_activity_at REAL,
                    review_count INTEGER NOT NULL DEFAULT 0,
                    active_room_id TEXT,
                    state_version INTEGER NOT NULL DEFAULT 1,
                    event_seq INTEGER NOT NULL DEFAULT 0,
                    create_request_id TEXT,
                    create_payload_hash TEXT,
                    complete_request_id TEXT,
                    complete_payload_hash TEXT,
                    created_at REAL NOT NULL,
                    updated_at REAL NOT NULL,
                    completed_at REAL
                );

                CREATE UNIQUE INDEX IF NOT EXISTS idx_projects_create_request_id
                    ON projects(create_request_id)
                    WHERE create_request_id IS NOT NULL;

                CREATE TABLE IF NOT EXISTS rooms (
                    room_id TEXT PRIMARY KEY,
                    title TEXT NOT NULL,
                    subtask TEXT NOT NULL DEFAULT '',
                    developer_client TEXT NOT NULL,
                    reviewer_client TEXT NOT NULL DEFAULT '',
                    ball TEXT NOT NULL,
                    turn_count INTEGER NOT NULL DEFAULT 0,
                    ball_claimed_turn_seq INTEGER,
                    ball_claimed_at REAL,
                    ball_activity_at REAL,
                    timeout_notified_activity_at REAL,
                    pickup_notified_activity_at REAL,
                    pickup_timeout_message_id INTEGER,
                    timeout_message_id INTEGER,
                    timeout_kind TEXT,
                    project_id TEXT REFERENCES projects(project_id),
                    review_number INTEGER,
                    is_final_review INTEGER NOT NULL DEFAULT 0,
                    map_snapshot_json TEXT,
                    findings_json TEXT NOT NULL DEFAULT '[]',
                    event_seq INTEGER NOT NULL DEFAULT 0,
                    create_request_id TEXT,
                    create_payload_hash TEXT,
                    created_at REAL NOT NULL,
                    updated_at REAL NOT NULL,
                    ball_updated_at REAL NOT NULL
                );

                CREATE TABLE IF NOT EXISTS turns (
                    turn_id INTEGER PRIMARY KEY AUTOINCREMENT,
                    room_id TEXT NOT NULL REFERENCES rooms(room_id),
                    seq INTEGER NOT NULL,
                    actor TEXT NOT NULL,
                    client_name TEXT NOT NULL,
                    action TEXT NOT NULL,
                    ball_after TEXT NOT NULL,
                    summary_primary TEXT NOT NULL,
                    summary_next TEXT NOT NULL,
                    details TEXT NOT NULL DEFAULT '',
                    base_commit TEXT NOT NULL DEFAULT '',
                    head_commit TEXT NOT NULL DEFAULT '',
                    reviewed_commit TEXT NOT NULL DEFAULT '',
                    verification TEXT NOT NULL DEFAULT '',
                    options_json TEXT NOT NULL DEFAULT '[]',
                    recommendation TEXT NOT NULL DEFAULT '',
                    request_id TEXT NOT NULL,
                    payload_hash TEXT NOT NULL,
                    created_at REAL NOT NULL,
                    UNIQUE (room_id, seq),
                    UNIQUE (room_id, actor, request_id)
                );

                CREATE INDEX IF NOT EXISTS idx_turns_room_seq
                    ON turns(room_id, seq);

                CREATE TABLE IF NOT EXISTS operator_messages (
                    message_id INTEGER PRIMARY KEY AUTOINCREMENT,
                    room_id TEXT REFERENCES rooms(room_id),
                    project_id TEXT REFERENCES projects(project_id),
                    after_turn_seq INTEGER NOT NULL DEFAULT 0,
                    after_review_number INTEGER NOT NULL DEFAULT 0,
                    author_name TEXT NOT NULL DEFAULT 'Оператор',
                    target_role TEXT NOT NULL DEFAULT 'both',
                    message_kind TEXT NOT NULL DEFAULT 'operator',
                    text TEXT NOT NULL,
                    request_id TEXT NOT NULL,
                    payload_hash TEXT NOT NULL,
                    created_at REAL NOT NULL,
                    CHECK (room_id IS NOT NULL OR project_id IS NOT NULL)
                );

                CREATE TABLE IF NOT EXISTS room_events (
                    event_seq INTEGER PRIMARY KEY AUTOINCREMENT,
                    room_id TEXT REFERENCES rooms(room_id),
                    project_id TEXT REFERENCES projects(project_id),
                    event_type TEXT NOT NULL,
                    turn_seq INTEGER,
                    snapshot_json TEXT,
                    project_snapshot_json TEXT,
                    created_at REAL NOT NULL
                );

                CREATE TABLE IF NOT EXISTS webhook_notifications (
                    event_seq INTEGER PRIMARY KEY,
                    notification_type TEXT NOT NULL,
                    event_type TEXT NOT NULL,
                    room_id TEXT,
                    project_id TEXT,
                    payload_json TEXT NOT NULL,
                    status TEXT NOT NULL DEFAULT 'pending',
                    attempts INTEGER NOT NULL DEFAULT 0,
                    next_attempt_at REAL NOT NULL,
                    claiming_until REAL,
                    claim_token TEXT,
                    last_error TEXT NOT NULL DEFAULT '',
                    delivered_at REAL,
                    created_at REAL NOT NULL,
                    updated_at REAL NOT NULL
                );

                CREATE INDEX IF NOT EXISTS idx_webhook_notifications_due
                    ON webhook_notifications(status, next_attempt_at);

                CREATE TABLE IF NOT EXISTS progress_requests (
                    request_id TEXT PRIMARY KEY,
                    project_id TEXT REFERENCES projects(project_id),
                    room_id TEXT REFERENCES rooms(room_id),
                    actor TEXT NOT NULL,
                    payload_hash TEXT NOT NULL,
                    changed INTEGER NOT NULL DEFAULT 0,
                    created_at REAL NOT NULL
                );

                CREATE TABLE IF NOT EXISTS telegram_bot_state (
                    bot_id TEXT PRIMARY KEY,
                    chat_id TEXT NOT NULL DEFAULT '',
                    config_chat_id TEXT NOT NULL DEFAULT '',
                    chat_locked INTEGER NOT NULL DEFAULT 0,
                    owner_user_id TEXT NOT NULL DEFAULT '',
                    config_owner_user_id TEXT NOT NULL DEFAULT '',
                    pair_code TEXT NOT NULL DEFAULT '',
                    active_message_id INTEGER,
                    pending_finalize_message_id INTEGER,
                    last_rendered_hash TEXT NOT NULL DEFAULT '',
                    last_edit_at REAL NOT NULL DEFAULT 0,
                    last_event_seq INTEGER NOT NULL DEFAULT 0,
                    next_update_id INTEGER NOT NULL DEFAULT 0,
                    avatar_hash TEXT NOT NULL DEFAULT '',
                    updated_at REAL NOT NULL
                );

                CREATE TABLE IF NOT EXISTS telegram_message_targets (
                    bot_id TEXT NOT NULL,
                    chat_id TEXT NOT NULL,
                    message_id INTEGER NOT NULL,
                    target_kind TEXT NOT NULL,
                    project_id TEXT,
                    room_id TEXT,
                    ask_turn_seq INTEGER,
                    ask_role TEXT,
                    options_json TEXT NOT NULL DEFAULT '[]',
                    recommendation TEXT NOT NULL DEFAULT '',
                    header_html TEXT NOT NULL DEFAULT '',
                    reply_markup TEXT NOT NULL DEFAULT '',
                    is_deleted INTEGER NOT NULL DEFAULT 0,
                    needs_finalize INTEGER NOT NULL DEFAULT 0,
                    created_at REAL NOT NULL,
                    PRIMARY KEY (bot_id, chat_id, message_id)
                );

                CREATE INDEX IF NOT EXISTS idx_telegram_targets_room
                    ON telegram_message_targets(room_id, ask_turn_seq);

                CREATE TABLE IF NOT EXISTS telegram_pending_candidates (
                    bot_id TEXT NOT NULL,
                    chat_id TEXT NOT NULL,
                    chat_type TEXT NOT NULL DEFAULT '',
                    chat_title TEXT NOT NULL DEFAULT '',
                    from_user_id TEXT NOT NULL DEFAULT '',
                    from_label TEXT NOT NULL DEFAULT '',
                    seen_at REAL NOT NULL,
                    PRIMARY KEY (bot_id, chat_id)
                );

                CREATE TABLE IF NOT EXISTS telegram_stall_alerts (
                    bot_id TEXT NOT NULL,
                    target_key TEXT NOT NULL,
                    episode_anchor_ts REAL NOT NULL,
                    event_seq INTEGER NOT NULL DEFAULT 0,
                    alerted_at REAL NOT NULL,
                    PRIMARY KEY (bot_id, target_key, episode_anchor_ts)
                );
                """
            )
            wh_cols = {
                row["name"]
                for row in conn.execute("PRAGMA table_info(webhook_notifications)").fetchall()
            }
            if "claim_token" not in wh_cols:
                conn.execute("ALTER TABLE webhook_notifications ADD COLUMN claim_token TEXT")

            proj_cols = {
                row["name"]
                for row in conn.execute("PRAGMA table_info(projects)").fetchall()
            }
            if "goal_spec" not in proj_cols:
                conn.execute("ALTER TABLE projects ADD COLUMN goal_spec TEXT NOT NULL DEFAULT ''")
            if "artifacts_json" not in proj_cols:
                conn.execute("ALTER TABLE projects ADD COLUMN artifacts_json TEXT NOT NULL DEFAULT '[]'")
            if "outcomes_json" not in proj_cols:
                conn.execute("ALTER TABLE projects ADD COLUMN outcomes_json TEXT NOT NULL DEFAULT '[]'")
            if "steps_json" not in proj_cols:
                conn.execute("ALTER TABLE projects ADD COLUMN steps_json TEXT NOT NULL DEFAULT '[]'")
            if "operator_paused" not in proj_cols:
                conn.execute("ALTER TABLE projects ADD COLUMN operator_paused INTEGER NOT NULL DEFAULT 0")
            if "pause_reason" not in proj_cols:
                conn.execute("ALTER TABLE projects ADD COLUMN pause_reason TEXT NOT NULL DEFAULT ''")
            if "paused_at" not in proj_cols:
                conn.execute("ALTER TABLE projects ADD COLUMN paused_at REAL")
            had_dev_ws = "dev_work_state" in proj_cols
            if not had_dev_ws:
                conn.execute(
                    "ALTER TABLE projects ADD COLUMN dev_work_state TEXT NOT NULL DEFAULT 'waiting_pickup'"
                )
            if "dev_state_updated_at" not in proj_cols:
                conn.execute("ALTER TABLE projects ADD COLUMN dev_state_updated_at REAL")
            if "dev_wait_after_op_msg_id" not in proj_cols:
                conn.execute(
                    "ALTER TABLE projects ADD COLUMN dev_wait_after_op_msg_id INTEGER NOT NULL DEFAULT 0"
                )
            if "last_model_activity_at" not in proj_cols:
                conn.execute("ALTER TABLE projects ADD COLUMN last_model_activity_at REAL")

            if not had_dev_ws or "last_model_activity_at" not in proj_cols:
                # Reconstruct pickup vs real author progress strictly from project_progress events (never operator_messages or join --no-claim).
                p_mig_rows = conn.execute(
                    "SELECT project_id, status, active_room_id, developer_client, created_at FROM projects"
                ).fetchall()
                for pm in p_mig_rows:
                    pm_id = str(pm["project_id"])
                    pm_created = float(pm["created_at"])
                    pm_dev = str(pm["developer_client"] or "").strip()
                    rec_ws, rec_st_at, rec_act_at = self._reconstruct_project_dev_activity_from_events(
                        conn,
                        pm_id,
                        pm_created,
                        max_event_seq=None,
                    )
                    if str(pm["status"] or "") == "completed" or pm["active_room_id"]:
                        eff_ws = "working" if pm_dev else "waiting_pickup"
                        eff_st_at = rec_st_at
                        eff_act_at: float | None = rec_act_at if pm_dev else None
                    else:
                        eff_ws = rec_ws
                        eff_st_at = rec_st_at
                        eff_act_at = rec_act_at
                    conn.execute(
                        """
                        UPDATE projects
                        SET dev_work_state = ?, dev_state_updated_at = ?, last_model_activity_at = ?
                        WHERE project_id = ?
                        """,
                        (eff_ws, eff_st_at, eff_act_at, pm_id),
                    )

            tg_state_cols = {
                row["name"]
                for row in conn.execute("PRAGMA table_info(telegram_bot_state)").fetchall()
            }
            if "config_chat_id" not in tg_state_cols:
                conn.execute(
                    "ALTER TABLE telegram_bot_state ADD COLUMN config_chat_id TEXT NOT NULL DEFAULT ''"
                )
            if "owner_user_id" not in tg_state_cols:
                conn.execute(
                    "ALTER TABLE telegram_bot_state ADD COLUMN owner_user_id TEXT NOT NULL DEFAULT ''"
                )
            if "config_owner_user_id" not in tg_state_cols:
                conn.execute(
                    "ALTER TABLE telegram_bot_state ADD COLUMN config_owner_user_id TEXT NOT NULL DEFAULT ''"
                )
            if "pair_code" not in tg_state_cols:
                conn.execute(
                    "ALTER TABLE telegram_bot_state ADD COLUMN pair_code TEXT NOT NULL DEFAULT ''"
                )

            tg_target_cols = {
                row["name"]
                for row in conn.execute("PRAGMA table_info(telegram_message_targets)").fetchall()
            }
            if "is_deleted" not in tg_target_cols:
                conn.execute(
                    "ALTER TABLE telegram_message_targets ADD COLUMN is_deleted INTEGER NOT NULL DEFAULT 0"
                )
            if "needs_finalize" not in tg_target_cols:
                conn.execute(
                    "ALTER TABLE telegram_message_targets ADD COLUMN needs_finalize INTEGER NOT NULL DEFAULT 0"
                )
            if "reply_markup" not in tg_target_cols:
                conn.execute("ALTER TABLE telegram_message_targets ADD COLUMN reply_markup TEXT NOT NULL DEFAULT ''")

            room_cols = {
                row["name"]
                for row in conn.execute("PRAGMA table_info(rooms)").fetchall()
            }
            if "create_request_id" not in room_cols:
                conn.execute("ALTER TABLE rooms ADD COLUMN create_request_id TEXT")
            if "create_payload_hash" not in room_cols:
                conn.execute("ALTER TABLE rooms ADD COLUMN create_payload_hash TEXT")
            if "subtask" not in room_cols:
                conn.execute("ALTER TABLE rooms ADD COLUMN subtask TEXT NOT NULL DEFAULT ''")
            if "ball_claimed_turn_seq" not in room_cols:
                conn.execute("ALTER TABLE rooms ADD COLUMN ball_claimed_turn_seq INTEGER")
            if "ball_claimed_at" not in room_cols:
                conn.execute("ALTER TABLE rooms ADD COLUMN ball_claimed_at REAL")
            if "ball_activity_at" not in room_cols:
                conn.execute("ALTER TABLE rooms ADD COLUMN ball_activity_at REAL")
            if "timeout_notified_activity_at" not in room_cols:
                conn.execute("ALTER TABLE rooms ADD COLUMN timeout_notified_activity_at REAL")
            if "pickup_notified_activity_at" not in room_cols:
                conn.execute("ALTER TABLE rooms ADD COLUMN pickup_notified_activity_at REAL")
            if "pickup_timeout_message_id" not in room_cols:
                conn.execute("ALTER TABLE rooms ADD COLUMN pickup_timeout_message_id INTEGER")
            if "timeout_message_id" not in room_cols:
                conn.execute("ALTER TABLE rooms ADD COLUMN timeout_message_id INTEGER")
            if "timeout_kind" not in room_cols:
                conn.execute("ALTER TABLE rooms ADD COLUMN timeout_kind TEXT")
            if "project_id" not in room_cols:
                conn.execute("ALTER TABLE rooms ADD COLUMN project_id TEXT REFERENCES projects(project_id)")
            if "review_number" not in room_cols:
                conn.execute("ALTER TABLE rooms ADD COLUMN review_number INTEGER")
            if "is_final_review" not in room_cols:
                conn.execute("ALTER TABLE rooms ADD COLUMN is_final_review INTEGER NOT NULL DEFAULT 0")
            if "map_snapshot_json" not in room_cols:
                conn.execute("ALTER TABLE rooms ADD COLUMN map_snapshot_json TEXT")
            if "findings_json" not in room_cols:
                conn.execute("ALTER TABLE rooms ADD COLUMN findings_json TEXT NOT NULL DEFAULT '[]'")
            turn_cols = {
                row["name"]
                for row in conn.execute("PRAGMA table_info(turns)").fetchall()
            }
            if "base_commit" not in turn_cols:
                conn.execute("ALTER TABLE turns ADD COLUMN base_commit TEXT NOT NULL DEFAULT ''")
            if "head_commit" not in turn_cols:
                conn.execute("ALTER TABLE turns ADD COLUMN head_commit TEXT NOT NULL DEFAULT ''")
            if "reviewed_commit" not in turn_cols:
                conn.execute("ALTER TABLE turns ADD COLUMN reviewed_commit TEXT NOT NULL DEFAULT ''")
            if "verification" not in turn_cols:
                conn.execute("ALTER TABLE turns ADD COLUMN verification TEXT NOT NULL DEFAULT ''")
            if "options_json" not in turn_cols:
                conn.execute("ALTER TABLE turns ADD COLUMN options_json TEXT NOT NULL DEFAULT '[]'")
            if "recommendation" not in turn_cols:
                conn.execute("ALTER TABLE turns ADD COLUMN recommendation TEXT NOT NULL DEFAULT ''")
            conn.execute(
                """
                CREATE UNIQUE INDEX IF NOT EXISTS idx_rooms_create_request_id
                    ON rooms(create_request_id)
                    WHERE create_request_id IS NOT NULL
                """
            )
            conn.execute(
                """
                CREATE INDEX IF NOT EXISTS idx_rooms_project_num
                    ON rooms(project_id, review_number)
                """
            )

            ev_info = {
                row["name"]: row
                for row in conn.execute("PRAGMA table_info(room_events)").fetchall()
            }
            if "turn_seq" not in ev_info:
                conn.execute("ALTER TABLE room_events ADD COLUMN turn_seq INTEGER")
                ev_info["turn_seq"] = None  # type: ignore[assignment]
            if "snapshot_json" not in ev_info:
                conn.execute("ALTER TABLE room_events ADD COLUMN snapshot_json TEXT")
                ev_info["snapshot_json"] = None  # type: ignore[assignment]
            ev_info = {
                row["name"]: row
                for row in conn.execute("PRAGMA table_info(room_events)").fetchall()
            }
            if (
                int(ev_info["room_id"]["notnull"]) == 1
                or "project_id" not in ev_info
                or "project_snapshot_json" not in ev_info
            ):
                has_proj_col = "project_id" in ev_info
                has_proj_snap_col = "project_snapshot_json" in ev_info
                old_ev_seq = self._read_sqlite_sequence(conn, "room_events")
                conn.execute("PRAGMA foreign_keys = OFF")
                try:
                    conn.execute("BEGIN IMMEDIATE")
                    conn.execute("DROP TABLE IF EXISTS room_events_v2")
                    conn.execute(
                        """
                        CREATE TABLE room_events_v2 (
                            event_seq INTEGER PRIMARY KEY AUTOINCREMENT,
                            room_id TEXT REFERENCES rooms(room_id),
                            project_id TEXT REFERENCES projects(project_id),
                            event_type TEXT NOT NULL,
                            turn_seq INTEGER,
                            snapshot_json TEXT,
                            project_snapshot_json TEXT,
                            created_at REAL NOT NULL
                        )
                        """
                    )
                    proj_expr = "project_id" if has_proj_col else "NULL"
                    psnap_expr = "project_snapshot_json" if has_proj_snap_col else "NULL"
                    conn.execute(
                        f"""
                        INSERT INTO room_events_v2 (
                            event_seq, room_id, project_id, event_type, turn_seq,
                            snapshot_json, project_snapshot_json, created_at
                        )
                        SELECT
                            event_seq, room_id, {proj_expr}, event_type, turn_seq,
                            snapshot_json, {psnap_expr}, created_at
                        FROM room_events
                        ORDER BY event_seq ASC
                        """
                    )
                    conn.execute("DROP TABLE room_events")
                    conn.execute("ALTER TABLE room_events_v2 RENAME TO room_events")
                    self._restore_sqlite_sequence(conn, "room_events", "event_seq", old_ev_seq)
                    conn.execute("COMMIT")
                except Exception:
                    if conn.in_transaction:
                        conn.execute("ROLLBACK")
                    raise
                finally:
                    conn.execute("PRAGMA foreign_keys = ON")

            conn.execute(
                """
                CREATE INDEX IF NOT EXISTS idx_room_events_room_seq
                    ON room_events(room_id, event_seq)
                """
            )
            conn.execute(
                """
                CREATE INDEX IF NOT EXISTS idx_room_events_proj_seq
                    ON room_events(project_id, event_seq)
                """
            )

            op_info = {
                row["name"]: row
                for row in conn.execute("PRAGMA table_info(operator_messages)").fetchall()
            }
            if "target_role" not in op_info:
                conn.execute(
                    "ALTER TABLE operator_messages ADD COLUMN target_role TEXT NOT NULL DEFAULT 'both'"
                )
            if "message_kind" not in op_info:
                conn.execute(
                    "ALTER TABLE operator_messages ADD COLUMN message_kind TEXT NOT NULL DEFAULT 'operator'"
                )
            op_info = {
                row["name"]: row
                for row in conn.execute("PRAGMA table_info(operator_messages)").fetchall()
            }
            if (
                int(op_info["room_id"]["notnull"]) == 1
                or "project_id" not in op_info
                or "after_review_number" not in op_info
            ):
                has_op_proj = "project_id" in op_info
                has_op_revnum = "after_review_number" in op_info
                old_op_seq = self._read_sqlite_sequence(conn, "operator_messages")
                conn.execute("PRAGMA foreign_keys = OFF")
                try:
                    conn.execute("BEGIN IMMEDIATE")
                    conn.execute("DROP TABLE IF EXISTS operator_messages_v2")
                    conn.execute(
                        """
                        CREATE TABLE operator_messages_v2 (
                            message_id INTEGER PRIMARY KEY AUTOINCREMENT,
                            room_id TEXT REFERENCES rooms(room_id),
                            project_id TEXT REFERENCES projects(project_id),
                            after_turn_seq INTEGER NOT NULL DEFAULT 0,
                            after_review_number INTEGER NOT NULL DEFAULT 0,
                            author_name TEXT NOT NULL DEFAULT 'Оператор',
                            target_role TEXT NOT NULL DEFAULT 'both',
                            message_kind TEXT NOT NULL DEFAULT 'operator',
                            text TEXT NOT NULL,
                            request_id TEXT NOT NULL,
                            payload_hash TEXT NOT NULL,
                            created_at REAL NOT NULL,
                            CHECK (room_id IS NOT NULL OR project_id IS NOT NULL)
                        )
                        """
                    )
                    op_proj_expr = "project_id" if has_op_proj else "NULL"
                    op_rev_expr = "after_review_number" if has_op_revnum else "0"
                    conn.execute(
                        f"""
                        INSERT INTO operator_messages_v2 (
                            message_id, room_id, project_id, after_turn_seq, after_review_number,
                            author_name, target_role, message_kind, text, request_id, payload_hash, created_at
                        )
                        SELECT
                            message_id, room_id, {op_proj_expr}, after_turn_seq, {op_rev_expr},
                            author_name, COALESCE(target_role, 'both'), COALESCE(message_kind, 'operator'),
                            text, request_id, payload_hash, created_at
                        FROM operator_messages
                        ORDER BY message_id ASC
                        """
                    )
                    conn.execute("DROP TABLE operator_messages")
                    conn.execute("ALTER TABLE operator_messages_v2 RENAME TO operator_messages")
                    self._restore_sqlite_sequence(conn, "operator_messages", "message_id", old_op_seq)
                    conn.execute("COMMIT")
                except Exception:
                    if conn.in_transaction:
                        conn.execute("ROLLBACK")
                    raise
                finally:
                    conn.execute("PRAGMA foreign_keys = ON")

            conn.execute(
                """
                CREATE UNIQUE INDEX IF NOT EXISTS idx_op_msg_room_req
                    ON operator_messages(room_id, request_id)
                    WHERE project_id IS NULL
                """
            )
            conn.execute(
                """
                CREATE UNIQUE INDEX IF NOT EXISTS idx_op_msg_proj_req
                    ON operator_messages(project_id, request_id)
                    WHERE project_id IS NOT NULL
                """
            )
            conn.execute(
                """
                CREATE INDEX IF NOT EXISTS idx_operator_messages_room_id
                    ON operator_messages(room_id, message_id)
                """
            )
            conn.execute(
                """
                CREATE INDEX IF NOT EXISTS idx_operator_messages_proj_id
                    ON operator_messages(project_id, message_id)
                """
            )
            conn.execute(
                """
                UPDATE rooms
                SET ball_activity_at = MAX(
                    ball_updated_at,
                    CASE
                        WHEN ball_claimed_turn_seq = turn_count AND ball_claimed_at IS NOT NULL
                        THEN ball_claimed_at
                        ELSE ball_updated_at
                    END,
                    COALESCE(
                        (
                            SELECT MAX(e.created_at)
                            FROM room_events e
                            WHERE e.room_id = rooms.room_id
                              AND e.created_at >= rooms.ball_updated_at
                              AND (
                                  (
                                      e.event_type IN ('progress_updated', 'ball_claimed')
                                      AND e.turn_seq = rooms.turn_count
                                  )
                                  OR (rooms.ball = 'reviewer' AND e.event_type = 'reviewer_joined')
                                  OR (rooms.ball = 'developer' AND e.event_type = 'developer_joined')
                              )
                        ),
                        ball_updated_at
                    ),
                    CASE
                        WHEN turn_count = 0 AND ball = 'developer' AND developer_client != '' AND reviewer_client != ''
                        THEN COALESCE(
                            (
                                SELECT MIN(e2.created_at)
                                FROM room_events e2
                                WHERE e2.room_id = rooms.room_id
                                  AND e2.event_type = 'reviewer_joined'
                                  AND e2.created_at >= rooms.ball_updated_at
                            ),
                            ball_updated_at
                        )
                        ELSE ball_updated_at
                    END
                )
                WHERE ball_activity_at IS NULL
                """
            )
            conn.execute(
                """
                UPDATE rooms
                SET pickup_timeout_message_id = COALESCE(
                    (
                        SELECT MAX(m.message_id)
                        FROM operator_messages m
                        WHERE m.room_id = rooms.room_id
                          AND COALESCE(m.message_kind, 'operator') = 'opponent_timeout'
                          AND m.request_id LIKE 'sys-pickup-%'
                    ),
                    CASE WHEN timeout_kind = 'pickup_timeout' THEN timeout_message_id ELSE NULL END
                )
                WHERE pickup_notified_activity_at IS NOT NULL
                  AND pickup_timeout_message_id IS NULL
                """
            )
            self._sync_next_timeout_deadline_from_conn(conn)
        finally:
            conn.close()
        self._refresh_deadline_db_sig()

    @staticmethod
    def _read_sqlite_sequence(conn: sqlite3.Connection, table_name: str) -> int:
        try:
            row = conn.execute(
                "SELECT seq FROM sqlite_sequence WHERE name = ?",
                (table_name,),
            ).fetchone()
            return int(row["seq"]) if row is not None and row["seq"] is not None else 0
        except sqlite3.OperationalError:
            return 0

    @staticmethod
    def _restore_sqlite_sequence(
        conn: sqlite3.Connection,
        table_name: str,
        pk_col: str,
        min_seq: int,
    ) -> None:
        max_row = conn.execute(f"SELECT COALESCE(MAX({pk_col}), 0) AS m FROM {table_name}").fetchone()
        max_val = int(max_row["m"]) if max_row is not None else 0
        target_seq = max(max_val, int(min_seq))
        if target_seq <= 0:
            return
        try:
            existing = conn.execute(
                "SELECT seq FROM sqlite_sequence WHERE name = ?",
                (table_name,),
            ).fetchone()
            if existing is None:
                conn.execute(
                    "INSERT INTO sqlite_sequence (name, seq) VALUES (?, ?)",
                    (table_name, target_seq),
                )
            elif int(existing["seq"] or 0) < target_seq:
                conn.execute(
                    "UPDATE sqlite_sequence SET seq = ? WHERE name = ?",
                    (target_seq, table_name),
                )
        except sqlite3.OperationalError:
            pass

    def _compute_next_timeout_deadline(self, conn: sqlite3.Connection) -> float | None:
        candidates: list[float] = []
        if self.opponent_timeout_sec > 0:
            row = conn.execute(
                """
                SELECT MIN(
                    COALESCE(
                        ball_activity_at,
                        CASE
                            WHEN ball_claimed_turn_seq = turn_count THEN ball_claimed_at
                            ELSE NULL
                        END,
                        ball_updated_at
                    )
                ) AS earliest
                FROM rooms
                WHERE ball IN ('developer', 'reviewer')
                  AND timeout_notified_activity_at IS NULL
                  AND (ball = 'reviewer' OR turn_count > 0 OR (developer_client != '' AND reviewer_client != ''))
                """
            ).fetchone()
            earliest = row["earliest"] if row is not None else None
            if earliest is not None:
                candidates.append(float(earliest) + self.opponent_timeout_sec)

        if self.pickup_timeout_sec > 0:
            prow = conn.execute(
                """
                SELECT MIN(ball_updated_at) AS earliest
                FROM rooms
                WHERE project_id IS NOT NULL
                  AND ball IN ('developer', 'reviewer')
                  AND ball_claimed_turn_seq IS NULL
                  AND pickup_notified_activity_at IS NULL
                  AND timeout_notified_activity_at IS NULL
                """
            ).fetchone()
            pearliest = prow["earliest"] if prow is not None else None
            if pearliest is not None:
                candidates.append(float(pearliest) + self.pickup_timeout_sec)

        return min(candidates) if candidates else None

    def _sync_next_timeout_deadline_from_conn(self, conn: sqlite3.Connection) -> None:
        next_ts = self._compute_next_timeout_deadline(conn)
        with self._cond:
            self._next_timeout_deadline_ts = next_ts

    def _refresh_deadline_db_sig(self) -> None:
        sig = self._db_file_signature()
        with self._cond:
            self._deadline_db_sig = sig

    def _record_event(
        self,
        conn: sqlite3.Connection,
        room_id: str | None,
        event_type: str,
        now: float,
        turn_seq: int | None = None,
        project_id: str | None = None,
    ) -> int:
        if project_id is None and room_id is not None:
            r_proj = conn.execute(
                "SELECT project_id FROM rooms WHERE room_id = ?",
                (room_id,),
            ).fetchone()
            if r_proj is not None and r_proj["project_id"]:
                project_id = str(r_proj["project_id"])

        cur = conn.execute(
            """
            INSERT INTO room_events (
                room_id, project_id, event_type, turn_seq,
                snapshot_json, project_snapshot_json, created_at
            )
            VALUES (?, ?, ?, ?, NULL, NULL, ?)
            """,
            (room_id, project_id, event_type, turn_seq, now),
        )
        event_seq = int(cur.lastrowid)
        if room_id is not None:
            conn.execute(
                "UPDATE rooms SET event_seq = ?, updated_at = ? WHERE room_id = ?",
                (event_seq, now, room_id),
            )
        if project_id is not None:
            conn.execute(
                "UPDATE projects SET event_seq = ?, updated_at = ? WHERE project_id = ?",
                (event_seq, now, project_id),
            )

        room_snap_str: str | None = None
        room_row: sqlite3.Row | None = None
        overview_snapshot: dict[str, Any] | None = None
        if room_id is not None:
            room_row = conn.execute(
                "SELECT * FROM rooms WHERE room_id = ?", (room_id,)
            ).fetchone()
            assert room_row is not None
            overview_snapshot = self._build_room_view(conn, room_row, include_turns=False)
            room_snap_str = json.dumps(overview_snapshot, ensure_ascii=False, separators=(",", ":"))

        proj_snap_str: str | None = None
        proj_overview: dict[str, Any] | None = None
        if project_id is not None:
            proj_row = conn.execute(
                "SELECT * FROM projects WHERE project_id = ?", (project_id,)
            ).fetchone()
            if proj_row is not None:
                proj_overview = self._build_project_view(conn, proj_row, include_details=False)
                proj_snap_str = json.dumps(proj_overview, ensure_ascii=False, separators=(",", ":"))

        conn.execute(
            "UPDATE room_events SET snapshot_json = ?, project_snapshot_json = ? WHERE event_seq = ?",
            (room_snap_str, proj_snap_str, event_seq),
        )
        if self._webhook_enabled:
            notif_type = _classify_operator_notification(event_type, overview_snapshot)
            if notif_type is not None:
                wh_payload = self._build_webhook_payload(
                    conn,
                    event_seq=event_seq,
                    notification_type=notif_type,
                    event_type=event_type,
                    now=now,
                    turn_seq=turn_seq,
                    room_id=room_id,
                    project_id=project_id,
                    room_row=room_row,
                    room_view=overview_snapshot,
                    proj_view=proj_overview,
                )
                conn.execute(
                    """
                    INSERT OR IGNORE INTO webhook_notifications (
                        event_seq, notification_type, event_type, room_id, project_id,
                        payload_json, status, attempts, next_attempt_at,
                        claiming_until, last_error, delivered_at, created_at, updated_at
                    ) VALUES (?, ?, ?, ?, ?, ?, 'pending', 0, ?, NULL, '', NULL, ?, ?)
                    """,
                    (
                        event_seq,
                        notif_type,
                        event_type,
                        room_id,
                        project_id,
                        json.dumps(wh_payload, ensure_ascii=False, separators=(",", ":")),
                        now,
                        now,
                        now,
                    ),
                )
        return event_seq

    def _build_webhook_payload(
        self,
        conn: sqlite3.Connection,
        *,
        event_seq: int,
        notification_type: str,
        event_type: str,
        now: float,
        turn_seq: int | None,
        room_id: str | None,
        project_id: str | None,
        room_row: sqlite3.Row | None,
        room_view: Mapping[str, Any] | None,
        proj_view: Mapping[str, Any] | None,
    ) -> dict[str, Any]:
        project_path = f"/p/{project_id}" if project_id else None
        room_path = f"/r/{room_id}" if room_id else None
        target_path = project_path or room_path or "/"

        title = (
            str(proj_view.get("title") or "")
            if isinstance(proj_view, Mapping)
            else (str(room_view.get("title") or "") if isinstance(room_view, Mapping) else "")
        )
        room_title = str(room_view.get("title") or "") if isinstance(room_view, Mapping) else None
        author_client = (
            (str(room_view.get("developer_client") or "") if isinstance(room_view, Mapping) else "")
            or (str(proj_view.get("developer_client") or "") if isinstance(proj_view, Mapping) else "")
        )
        reviewer_client = (
            (str(room_view.get("reviewer_client") or "") if isinstance(room_view, Mapping) else "")
            or (str(proj_view.get("reviewer_client") or "") if isinstance(proj_view, Mapping) else "")
        )
        ball = str(room_view.get("ball")) if (isinstance(room_view, Mapping) and room_view.get("ball")) else None
        phase = str(proj_view.get("phase")) if (isinstance(proj_view, Mapping) and proj_view.get("phase")) else None
        project_status = (
            str(proj_view.get("status"))
            if (isinstance(proj_view, Mapping) and proj_view.get("status"))
            else None
        )
        eff_turn_seq = (
            int(turn_seq)
            if turn_seq is not None
            else (
                int(room_view["turn_count"])
                if (isinstance(room_view, Mapping) and room_view.get("turn_count") is not None)
                else None
            )
        )

        actor_role: str | None = None
        waiting_role: str | None = None
        silent_role: str | None = None
        completed_by: str | None = None
        approved_by_reviewer = False
        summary = ""
        next_step = ""

        if notification_type == "ask_operator":
            actor_role = "author" if ball == "operator_dev" else "reviewer"
            waiting_role = "operator"
            latest_t = room_view.get("latest_turn") if isinstance(room_view, Mapping) else None
            if isinstance(latest_t, Mapping):
                summary = str(latest_t.get("summary_primary") or "")
                next_step = str(latest_t.get("summary_next") or "")
        elif notification_type in ("pickup_timeout", "opponent_timeout"):
            if ball == "reviewer":
                waiting_role = "author"
                silent_role = "reviewer"
            elif ball == "developer":
                waiting_role = "reviewer"
                silent_role = "author"
            msg_col = (
                "pickup_timeout_message_id"
                if notification_type == "pickup_timeout"
                else "timeout_message_id"
            )
            msg_id_val = (
                room_row[msg_col]
                if (room_row is not None and msg_col in room_row.keys())
                else None
            )
            if msg_id_val is not None:
                tmo_row = conn.execute(
                    "SELECT text FROM operator_messages WHERE message_id = ?",
                    (int(msg_id_val),),
                ).fetchone()
                if tmo_row is not None:
                    summary = str(tmo_row["text"] or "")
            if not summary and isinstance(room_view, Mapping):
                summary = str(room_view.get("timeout_message") or "")
        elif notification_type == "project_completed":
            actor_role = "reviewer" if event_type == "project_approved" else "author"
            if isinstance(proj_view, Mapping):
                raw_comp_by = proj_view.get("completed_by")
                completed_by = str(raw_comp_by) if raw_comp_by else None
                approved_by_reviewer = bool(proj_view.get("approved_by_reviewer"))
                summary = str(proj_view.get("completion_summary") or "")

        return {
            "schema_version": 1,
            "event_seq": int(event_seq),
            "notification_type": notification_type,
            "event_type": event_type,
            "created_at": float(now),
            "project_id": project_id,
            "room_id": room_id,
            "review_number": (
                int(room_view["review_number"])
                if (isinstance(room_view, Mapping) and room_view.get("review_number") is not None)
                else None
            ),
            "target_path": target_path,
            "project_path": project_path,
            "room_path": room_path,
            "target_url": None,
            "project_url": None,
            "room_url": None,
            "title": title,
            "room_title": room_title,
            "author_client": author_client,
            "reviewer_client": reviewer_client,
            "actor_role": actor_role,
            "waiting_role": waiting_role,
            "silent_role": silent_role,
            "ball": ball,
            "phase": phase,
            "project_status": project_status,
            "completed_by": completed_by,
            "approved_by_reviewer": approved_by_reviewer,
            "turn_seq": eff_turn_seq,
            "summary": summary,
            "next": next_step,
        }

    def _prepare_outbound_webhook_body(self, raw_payload_json: str) -> bytes:
        try:
            obj = json.loads(raw_payload_json)
        except Exception:
            return raw_payload_json.encode("utf-8")
        if isinstance(obj, dict):
            obj = _apply_public_base_url(obj, self.public_base_url)
        return json.dumps(obj, ensure_ascii=False, separators=(",", ":")).encode("utf-8")

    def _webhook_worker_loop(self) -> None:
        poll_slice = min(0.25, max(0.02, self.notify_webhook_retry_base_sec / 2.0 or 0.05))
        seen_gen = -1
        has_future_retries = True
        while not self._webhook_stop.is_set():
            try:
                _, _, has_future_retries = self._drain_due_webhooks_once()
            except Exception:
                LOGGER.exception("webhook_worker_unexpected_error")
                has_future_retries = True
            if self._webhook_stop.is_set():
                break
            with self._webhook_cond:
                if self._webhook_stop.is_set():
                    break
                if self._webhook_wake_gen == seen_gen:
                    if has_future_retries:
                        self._webhook_cond.wait(timeout=poll_slice)
                    else:
                        self._webhook_cond.wait()
                seen_gen = self._webhook_wake_gen

    def flush_webhook_notifications(self, max_rounds: int = 10) -> int:
        """Deliver all currently due outbound webhook notifications synchronously outside SQLite transactions."""
        if not self._webhook_enabled or self._closed:
            return 0
        delivered_total = 0
        for _ in range(max(1, int(max_rounds))):
            processed, delivered, _ = self._drain_due_webhooks_once()
            delivered_total += delivered
            if processed == 0:
                break
        return delivered_total

    def list_webhook_notifications(self) -> list[dict[str, Any]]:
        with self._read_tx() as conn:
            rows = conn.execute(
                """
                SELECT event_seq, notification_type, event_type, room_id, project_id,
                       payload_json, status, attempts, next_attempt_at,
                       last_error, delivered_at, created_at, updated_at
                FROM webhook_notifications
                ORDER BY event_seq ASC
                """
            ).fetchall()
        out: list[dict[str, Any]] = []
        for r in rows:
            try:
                raw_obj = json.loads(r["payload_json"])
                parsed_payload = (
                    _apply_public_base_url(raw_obj, self.public_base_url)
                    if isinstance(raw_obj, dict)
                    else raw_obj
                )
            except Exception:
                parsed_payload = None
            out.append(
                {
                    "event_seq": int(r["event_seq"]),
                    "notification_type": str(r["notification_type"]),
                    "event_type": str(r["event_type"]),
                    "room_id": r["room_id"],
                    "project_id": r["project_id"],
                    "payload": parsed_payload,
                    "status": str(r["status"]),
                    "attempts": int(r["attempts"]),
                    "next_attempt_at": float(r["next_attempt_at"]),
                    "last_error": str(r["last_error"] or ""),
                    "delivered_at": float(r["delivered_at"]) if r["delivered_at"] is not None else None,
                    "created_at": float(r["created_at"]),
                    "updated_at": float(r["updated_at"]),
                }
            )
        return out

    def _drain_due_webhooks_once(self) -> tuple[int, int, bool]:
        if not self._webhook_enabled or self._closed or self._webhook_stop.is_set():
            return 0, 0, False
        with self._webhook_delivery_lock:
            if self._closed or self._webhook_stop.is_set() or not self.db_path.parent.exists():
                return 0, 0, False
            max_att = self.notify_webhook_max_attempts
            now_scan = self._clock()
            with self._read_tx() as rconn:
                exhausted_row = rconn.execute(
                    """
                    SELECT COUNT(*) AS cnt
                    FROM webhook_notifications
                    WHERE (status = 'pending' AND attempts >= ?)
                       OR (
                           status = 'sending'
                           AND claiming_until IS NOT NULL
                           AND claiming_until <= ?
                           AND attempts >= ?
                       )
                    """,
                    (max_att, now_scan, max_att),
                ).fetchone()
                has_exhausted = bool(exhausted_row is not None and int(exhausted_row["cnt"]) > 0)
                due_rows = rconn.execute(
                    """
                    SELECT event_seq, notification_type, payload_json
                    FROM webhook_notifications
                    WHERE (status = 'pending' AND next_attempt_at <= ? AND attempts < ?)
                       OR (
                           status = 'sending'
                           AND claiming_until IS NOT NULL
                           AND claiming_until <= ?
                           AND attempts < ?
                       )
                    ORDER BY event_seq ASC
                    LIMIT 32
                    """,
                    (now_scan, max_att, now_scan, max_att),
                ).fetchall()
                future_row = rconn.execute(
                    """
                    SELECT COUNT(*) AS cnt
                    FROM webhook_notifications
                    WHERE status IN ('pending', 'sending')
                    """
                ).fetchone()
                has_any_open = bool(future_row is not None and int(future_row["cnt"]) > 0)

            newly_failed_logs: list[tuple[int, str, int, str]] = []
            if has_exhausted:
                conn = self._connect()
                try:
                    conn.execute("BEGIN IMMEDIATE")
                    if self._closed or self._webhook_stop.is_set() or not self.db_path.parent.exists():
                        conn.execute("ROLLBACK")
                        return 0, 0, False
                    ex_now = self._clock()
                    cand_failed = conn.execute(
                        """
                        SELECT event_seq, notification_type, status, attempts, claiming_until, claim_token, last_error
                        FROM webhook_notifications
                        WHERE (status = 'pending' AND attempts >= ?)
                           OR (
                               status = 'sending'
                               AND claiming_until IS NOT NULL
                               AND claiming_until <= ?
                               AND attempts >= ?
                           )
                        ORDER BY event_seq ASC
                        """,
                        (max_att, ex_now, max_att),
                    ).fetchall()
                    for frow in cand_failed:
                        f_seq = int(frow["event_seq"])
                        f_type = str(frow["notification_type"])
                        f_st = str(frow["status"])
                        f_att = int(frow["attempts"])
                        f_err = str(frow["last_error"] or "") or "interrupted before delivery confirmation"
                        if f_st == "pending":
                            cur_ex = conn.execute(
                                """
                                UPDATE webhook_notifications
                                SET status = 'failed',
                                    claiming_until = NULL,
                                    claim_token = NULL,
                                    last_error = ?,
                                    updated_at = ?
                                WHERE event_seq = ? AND status = 'pending' AND attempts = ?
                                """,
                                (f_err, ex_now, f_seq, f_att),
                            )
                        else:
                            cur_ex = conn.execute(
                                """
                                UPDATE webhook_notifications
                                SET status = 'failed',
                                    claiming_until = NULL,
                                    claim_token = NULL,
                                    last_error = ?,
                                    updated_at = ?
                                WHERE event_seq = ?
                                  AND status = 'sending'
                                  AND attempts = ?
                                  AND claiming_until IS NOT NULL
                                  AND claiming_until <= ?
                                """,
                                (f_err, ex_now, f_seq, f_att, ex_now),
                            )
                        if cur_ex.rowcount == 1:
                            newly_failed_logs.append((f_seq, f_type, f_att, f_err))
                    conn.execute("COMMIT")
                except Exception:
                    if conn.in_transaction:
                        conn.execute("ROLLBACK")
                    raise
                finally:
                    conn.close()

                for f_seq, f_type, f_att, f_err in newly_failed_logs:
                    LOGGER.error(
                        "webhook_delivery_failed event_seq=%d type=%s attempts=%d error=%s",
                        f_seq,
                        f_type,
                        f_att,
                        f_err,
                    )

            if not due_rows:
                if not has_exhausted:
                    return 0, 0, has_any_open
                with self._read_tx() as rconn2:
                    rem_row = rconn2.execute(
                        "SELECT COUNT(*) AS cnt FROM webhook_notifications WHERE status IN ('pending', 'sending')"
                    ).fetchone()
                return 0, 0, bool(rem_row is not None and int(rem_row["cnt"]) > 0)

            processed = 0
            delivered = 0
            lease_duration = max(5.0, self.notify_webhook_timeout_sec + 5.0)

            for cand in due_rows:
                if self._closed or self._webhook_stop.is_set() or not self.db_path.parent.exists():
                    break
                ev_seq = int(cand["event_seq"])
                notif_type = str(cand["notification_type"])
                raw_payload_json = str(cand["payload_json"])
                attempt_num = 0
                claim_tok = uuid.uuid4().hex
                aborted_before_claim = False

                conn_claim = self._connect()
                try:
                    conn_claim.execute("BEGIN IMMEDIATE")
                    if self._closed or self._webhook_stop.is_set() or not self.db_path.parent.exists():
                        conn_claim.execute("ROLLBACK")
                        aborted_before_claim = True
                    else:
                        claim_now = self._clock()
                        claim_until = claim_now + lease_duration
                        cur_claim = conn_claim.execute(
                            """
                            UPDATE webhook_notifications
                            SET status = 'sending',
                                attempts = attempts + 1,
                                claiming_until = ?,
                                claim_token = ?,
                                updated_at = ?
                            WHERE event_seq = ?
                              AND (
                                  (status = 'pending' AND next_attempt_at <= ? AND attempts < ?)
                                  OR (
                                      status = 'sending'
                                      AND claiming_until IS NOT NULL
                                      AND claiming_until <= ?
                                      AND attempts < ?
                                  )
                              )
                            """,
                            (
                                claim_until,
                                claim_tok,
                                claim_now,
                                ev_seq,
                                claim_now,
                                max_att,
                                claim_now,
                                max_att,
                            ),
                        )
                        if cur_claim.rowcount != 1:
                            conn_claim.execute("COMMIT")
                            continue
                        att_row = conn_claim.execute(
                            "SELECT attempts FROM webhook_notifications WHERE event_seq = ?",
                            (ev_seq,),
                        ).fetchone()
                        attempt_num = int(att_row["attempts"]) if att_row is not None else 1
                        conn_claim.execute("COMMIT")
                except Exception:
                    if conn_claim.in_transaction:
                        conn_claim.execute("ROLLBACK")
                    raise
                finally:
                    conn_claim.close()

                if aborted_before_claim:
                    break

                processed += 1
                body_bytes = self._prepare_outbound_webhook_body(raw_payload_json)
                headers = {
                    "Content-Type": "application/json; charset=utf-8",
                    "User-Agent": "xreview-webhook/1.0",
                    "Connection": "close",
                    "X-XReview-Event": notif_type,
                    "X-XReview-Delivery-Seq": str(ev_seq),
                }
                ok = False
                http_status = 0
                err_msg = ""
                try:
                    http_status, resp_snippet = self._webhook_sender(
                        self.notify_webhook_url,
                        headers,
                        body_bytes,
                        self.notify_webhook_timeout_sec,
                    )
                    if 200 <= http_status < 300:
                        ok = True
                    else:
                        detail = f": {resp_snippet[:160]}" if resp_snippet else ""
                        err_msg = f"HTTP {http_status}{detail}"
                except Exception as exc:
                    err_msg = f"{type(exc).__name__}: {exc}"[:240]

                if not self.db_path.parent.exists():
                    break
                finish_now = self._clock()
                applied = False
                conn_fin = self._connect()
                try:
                    conn_fin.execute("BEGIN IMMEDIATE")
                    if ok:
                        cur_fin = conn_fin.execute(
                            """
                            UPDATE webhook_notifications
                            SET status = 'delivered',
                                claiming_until = NULL,
                                claim_token = NULL,
                                last_error = '',
                                delivered_at = ?,
                                updated_at = ?
                            WHERE event_seq = ?
                              AND status = 'sending'
                              AND attempts = ?
                              AND claim_token = ?
                            """,
                            (finish_now, finish_now, ev_seq, attempt_num, claim_tok),
                        )
                    elif attempt_num < max_att:
                        backoff = min(
                            60.0,
                            self.notify_webhook_retry_base_sec * (2 ** max(0, attempt_num - 1)),
                        )
                        next_at = finish_now + backoff
                        cur_fin = conn_fin.execute(
                            """
                            UPDATE webhook_notifications
                            SET status = 'pending',
                                next_attempt_at = ?,
                                claiming_until = NULL,
                                claim_token = NULL,
                                last_error = ?,
                                updated_at = ?
                            WHERE event_seq = ?
                              AND status = 'sending'
                              AND attempts = ?
                              AND claim_token = ?
                            """,
                            (next_at, err_msg, finish_now, ev_seq, attempt_num, claim_tok),
                        )
                    else:
                        cur_fin = conn_fin.execute(
                            """
                            UPDATE webhook_notifications
                            SET status = 'failed',
                                claiming_until = NULL,
                                claim_token = NULL,
                                last_error = ?,
                                updated_at = ?
                            WHERE event_seq = ?
                              AND status = 'sending'
                              AND attempts = ?
                              AND claim_token = ?
                            """,
                            (err_msg, finish_now, ev_seq, attempt_num, claim_tok),
                        )
                    applied = cur_fin.rowcount == 1
                    conn_fin.execute("COMMIT")
                except Exception:
                    if conn_fin.in_transaction:
                        conn_fin.execute("ROLLBACK")
                    raise
                finally:
                    conn_fin.close()

                if not applied:
                    LOGGER.info(
                        "webhook_attempt_superseded event_seq=%d type=%s attempt=%d",
                        ev_seq,
                        notif_type,
                        attempt_num,
                    )
                elif ok:
                    delivered += 1
                    LOGGER.info(
                        "webhook_delivered event_seq=%d type=%s attempt=%d status=%d",
                        ev_seq,
                        notif_type,
                        attempt_num,
                        http_status,
                    )
                elif attempt_num < max_att:
                    LOGGER.warning(
                        "webhook_delivery_retry_scheduled event_seq=%d type=%s attempt=%d/%d error=%s",
                        ev_seq,
                        notif_type,
                        attempt_num,
                        max_att,
                        err_msg,
                    )
                else:
                    LOGGER.error(
                        "webhook_delivery_failed event_seq=%d type=%s attempts=%d error=%s",
                        ev_seq,
                        notif_type,
                        attempt_num,
                        err_msg,
                    )

            has_remaining = False
            if not self._closed and not self._webhook_stop.is_set() and self.db_path.parent.exists():
                with self._read_tx() as rconn_end:
                    rem_end = rconn_end.execute(
                        "SELECT COUNT(*) AS cnt FROM webhook_notifications WHERE status IN ('pending', 'sending')"
                    ).fetchone()
                has_remaining = bool(rem_end is not None and int(rem_end["cnt"]) > 0)
            return processed, delivered, has_remaining

    def _generate_unique_room_id(self, conn: sqlite3.Connection) -> str:
        for _ in range(32):
            candidate = "".join(secrets.choice(ROOM_ID_ALPHABET) for _ in range(6))
            exists = conn.execute(
                "SELECT 1 FROM rooms WHERE room_id = ?", (candidate,)
            ).fetchone()
            if exists is None:
                return candidate
        return f"r-{uuid.uuid4().hex[:10]}"

    def _generate_unique_project_id(self, conn: sqlite3.Connection) -> str:
        for _ in range(32):
            candidate = "".join(secrets.choice(ROOM_ID_ALPHABET) for _ in range(6))
            exists = conn.execute(
                "SELECT 1 FROM projects WHERE project_id = ?", (candidate,)
            ).fetchone()
            if exists is None:
                return candidate
        return f"p-{uuid.uuid4().hex[:10]}"

    @staticmethod
    def _turn_row_to_dict(row: sqlite3.Row, include_details: bool = True) -> dict[str, Any]:
        keys = row.keys()
        item: dict[str, Any] = {
            "seq": int(row["seq"]),
            "actor": row["actor"],
            "client_name": row["client_name"],
            "action": row["action"],
            "ball_after": row["ball_after"],
            "summary_primary": row["summary_primary"],
            "summary_next": row["summary_next"],
            "base_commit": str(row["base_commit"] or "") if "base_commit" in keys else "",
            "head_commit": str(row["head_commit"] or "") if "head_commit" in keys else "",
            "reviewed_commit": str(row["reviewed_commit"] or "") if "reviewed_commit" in keys else "",
            "verification": str(row["verification"] or "") if "verification" in keys else "",
            "options": (
                [str(x) for x in _safe_json_list(row["options_json"])]
                if "options_json" in keys
                else []
            ),
            "recommendation": str(row["recommendation"] or "") if "recommendation" in keys else "",
            "created_at": float(row["created_at"]),
        }
        if include_details:
            item["details"] = row["details"]
        else:
            item["has_details"] = bool(row["details"])
        return item

    @staticmethod
    def _operator_msg_row_to_dict(row: sqlite3.Row) -> dict[str, Any]:
        keys = row.keys()
        raw_target = row["target_role"] if "target_role" in keys else "both"
        target = "author" if raw_target == "developer" else (raw_target or "both")
        raw_kind = row["message_kind"] if "message_kind" in keys else "operator"
        item: dict[str, Any] = {
            "id": int(row["message_id"]),
            "after_turn_seq": int(row["after_turn_seq"]),
            "author_name": row["author_name"],
            "target_role": target,
            "kind": raw_kind or "operator",
            "text": row["text"],
            "created_at": float(row["created_at"]),
        }
        if "room_id" in keys:
            item["room_id"] = row["room_id"]
        if "project_id" in keys and row["project_id"] is not None:
            item["project_id"] = row["project_id"]
            item["after_review_number"] = int(row["after_review_number"] or 0)
        return item

    @staticmethod
    def _operator_answer_for_turn(
        conn: sqlite3.Connection,
        room_id: str,
        turn_seq: int,
        target_role: str,
    ) -> sqlite3.Row | None:
        return conn.execute(
            """
            SELECT message_id, created_at, text, request_id
            FROM operator_messages
            WHERE room_id = ?
              AND after_turn_seq = ?
              AND COALESCE(message_kind, 'operator') = 'operator'
              AND (CASE WHEN target_role = 'developer' THEN 'author' ELSE COALESCE(target_role, 'both') END) IN ('both', ?)
            ORDER BY message_id DESC
            LIMIT 1
            """,
            (room_id, turn_seq, target_role),
        ).fetchone()

    def _build_room_view(
        self,
        conn: sqlite3.Connection,
        room_row: sqlite3.Row,
        include_turns: bool,
    ) -> dict[str, Any]:
        room_id = room_row["room_id"]
        room_keys = room_row.keys()
        proj_id: str | None = room_row["project_id"] if "project_id" in room_keys else None
        raw_rev_num = room_row["review_number"] if "review_number" in room_keys else None
        rev_num: int | None = int(raw_rev_num) if raw_rev_num is not None else None
        is_final_rev = bool(room_row["is_final_review"]) if "is_final_review" in room_keys else False
        raw_map_snap = room_row["map_snapshot_json"] if "map_snapshot_json" in room_keys else None
        map_snapshot: dict[str, Any] | None = None
        if raw_map_snap and isinstance(raw_map_snap, str):
            try:
                parsed_ms = json.loads(raw_map_snap)
                if isinstance(parsed_ms, dict):
                    map_snapshot = dict(parsed_ms)
                    map_snapshot.setdefault("outcomes", [])
                    map_snapshot.setdefault("steps", [])
                    if not isinstance(map_snapshot.get("roadmap_summary"), dict):
                        map_snapshot["roadmap_summary"] = _empty_roadmap_summary()
            except json.JSONDecodeError:
                map_snapshot = None

        bound_turn_count = int(room_row["turn_count"])
        stored_findings = (
            _load_stored_findings(room_row["findings_json"])
            if "findings_json" in room_keys
            else []
        )
        findings_summary = _build_findings_summary(stored_findings)
        full_turn_rows: list[sqlite3.Row] = []
        if include_turns:
            full_turn_rows = conn.execute(
                "SELECT * FROM turns WHERE room_id = ? AND seq <= ? ORDER BY seq ASC",
                (room_id, bound_turn_count),
            ).fetchall()
            latest_row = full_turn_rows[-1] if full_turn_rows else None
            version_binding = _compute_version_binding_from_turns(full_turn_rows)
        elif bound_turn_count > 0:
            ver_rows = conn.execute(
                """
                SELECT seq, actor, base_commit, head_commit, reviewed_commit, verification
                FROM turns
                WHERE room_id = ? AND seq <= ?
                ORDER BY seq ASC
                """,
                (room_id, bound_turn_count),
            ).fetchall()
            version_binding = _compute_version_binding_from_turns(ver_rows)
            latest_row = conn.execute(
                "SELECT * FROM turns WHERE room_id = ? AND seq <= ? ORDER BY seq DESC LIMIT 1",
                (room_id, bound_turn_count),
            ).fetchone()
        else:
            latest_row = None
            version_binding = _empty_version_binding()
        latest_turn = (
            self._turn_row_to_dict(latest_row, include_details=include_turns)
            if latest_row is not None
            else None
        )
        if proj_id is not None:
            max_op_row = conn.execute(
                "SELECT COALESCE(MAX(message_id), 0) AS m FROM operator_messages WHERE project_id = ? OR room_id = ?",
                (proj_id, room_id),
            ).fetchone()
        else:
            max_op_row = conn.execute(
                "SELECT COALESCE(MAX(message_id), 0) AS m FROM operator_messages WHERE room_id = ?",
                (room_id,),
            ).fetchone()
        last_op_id = int(max_op_row["m"]) if max_op_row is not None else 0
        raw_claimed_seq = room_row["ball_claimed_turn_seq"]
        claimed_seq = int(raw_claimed_seq) if raw_claimed_seq is not None else None
        raw_claimed_at = room_row["ball_claimed_at"]
        claimed_at = (
            float(raw_claimed_at)
            if (raw_claimed_at is not None and claimed_seq == bound_turn_count)
            else None
        )
        work_state = compute_work_state(room_row["ball"], bound_turn_count, claimed_seq)
        raw_activity_at = room_row["ball_activity_at"] if "ball_activity_at" in room_keys else None
        eff_activity_at = (
            float(raw_activity_at)
            if raw_activity_at is not None
            else (claimed_at if claimed_at is not None else float(room_row["ball_updated_at"]))
        )
        raw_notified_at = (
            room_row["timeout_notified_activity_at"]
            if "timeout_notified_activity_at" in room_keys
            else None
        )
        raw_pickup_notified_at = (
            room_row["pickup_notified_activity_at"]
            if "pickup_notified_activity_at" in room_keys
            else None
        )
        opp_active = (
            raw_notified_at is not None and abs(float(raw_notified_at) - eff_activity_at) < 1e-6
        )
        pickup_active = (
            claimed_seq != bound_turn_count
            and raw_pickup_notified_at is not None
            and abs(float(raw_pickup_notified_at) - float(room_row["ball_updated_at"])) < 1e-6
        )
        is_timed_out = bool(
            room_row["ball"] in ("developer", "reviewer") and (opp_active or pickup_active)
        )
        raw_tmo_kind = room_row["timeout_kind"] if "timeout_kind" in room_keys else None
        timeout_kind: str | None = None
        timeout_msg_id: int | None = None
        timeout_msg_text: str | None = None
        if is_timed_out:
            if opp_active:
                timeout_kind = "opponent_timeout"
                raw_opp_id = room_row["timeout_message_id"] if "timeout_message_id" in room_keys else None
                if raw_opp_id is not None:
                    timeout_msg_id = int(raw_opp_id)
                else:
                    fb_opp = conn.execute(
                        """
                        SELECT message_id FROM operator_messages
                        WHERE room_id = ?
                          AND COALESCE(message_kind, 'operator') = 'opponent_timeout'
                          AND request_id LIKE 'sys-timeout-%'
                        ORDER BY message_id DESC LIMIT 1
                        """,
                        (room_id,),
                    ).fetchone()
                    if fb_opp is not None:
                        timeout_msg_id = int(fb_opp["message_id"])
            else:
                timeout_kind = "pickup_timeout"
                raw_pick_id = (
                    room_row["pickup_timeout_message_id"]
                    if "pickup_timeout_message_id" in room_keys
                    else None
                )
                if raw_pick_id is None and raw_tmo_kind == "pickup_timeout":
                    raw_pick_id = (
                        room_row["timeout_message_id"] if "timeout_message_id" in room_keys else None
                    )
                if raw_pick_id is not None:
                    timeout_msg_id = int(raw_pick_id)
                else:
                    fb_pick = conn.execute(
                        """
                        SELECT message_id FROM operator_messages
                        WHERE room_id = ?
                          AND COALESCE(message_kind, 'operator') = 'opponent_timeout'
                          AND request_id LIKE 'sys-pickup-%'
                        ORDER BY message_id DESC LIMIT 1
                        """,
                        (room_id,),
                    ).fetchone()
                    if fb_pick is not None:
                        timeout_msg_id = int(fb_pick["message_id"])
            if timeout_msg_id is not None:
                tmo_row = conn.execute(
                    "SELECT text FROM operator_messages WHERE message_id = ?",
                    (timeout_msg_id,),
                ).fetchone()
                if tmo_row is not None:
                    timeout_msg_text = str(tmo_row["text"])

        prev_rev_num = (rev_num - 1) if (proj_id is not None and rev_num is not None and rev_num >= 1) else -1
        if is_timed_out and timeout_msg_id is not None:
            if proj_id is not None and prev_rev_num >= 0:
                latest_op_row = conn.execute(
                    """
                    SELECT * FROM operator_messages
                    WHERE (room_id = ? OR (project_id = ? AND room_id IS NULL AND after_review_number = ?))
                      AND (COALESCE(message_kind, 'operator') = 'operator' OR message_id = ?)
                    ORDER BY message_id DESC LIMIT 1
                    """,
                    (room_id, proj_id, prev_rev_num, timeout_msg_id),
                ).fetchone()
            else:
                latest_op_row = conn.execute(
                    """
                    SELECT * FROM operator_messages
                    WHERE room_id = ?
                      AND (COALESCE(message_kind, 'operator') = 'operator' OR message_id = ?)
                    ORDER BY message_id DESC LIMIT 1
                    """,
                    (room_id, timeout_msg_id),
                ).fetchone()
        elif is_timed_out:
            if proj_id is not None and prev_rev_num >= 0:
                latest_op_row = conn.execute(
                    """
                    SELECT * FROM operator_messages
                    WHERE room_id = ? OR (project_id = ? AND room_id IS NULL AND after_review_number = ?)
                    ORDER BY message_id DESC LIMIT 1
                    """,
                    (room_id, proj_id, prev_rev_num),
                ).fetchone()
            else:
                latest_op_row = conn.execute(
                    "SELECT * FROM operator_messages WHERE room_id = ? ORDER BY message_id DESC LIMIT 1",
                    (room_id,),
                ).fetchone()
        else:
            if proj_id is not None and prev_rev_num >= 0:
                latest_op_row = conn.execute(
                    """
                    SELECT * FROM operator_messages
                    WHERE (room_id = ? OR (project_id = ? AND room_id IS NULL AND after_review_number = ?))
                      AND COALESCE(message_kind, 'operator') = 'operator'
                    ORDER BY message_id DESC LIMIT 1
                    """,
                    (room_id, proj_id, prev_rev_num),
                ).fetchone()
            else:
                latest_op_row = conn.execute(
                    """
                    SELECT * FROM operator_messages
                    WHERE room_id = ? AND COALESCE(message_kind, 'operator') = 'operator'
                    ORDER BY message_id DESC LIMIT 1
                    """,
                    (room_id,),
                ).fetchone()
        latest_op = (
            self._operator_msg_row_to_dict(latest_op_row)
            if latest_op_row is not None
            else None
        )
        timeout_waiting_role = (
            ("author" if room_row["ball"] == "reviewer" else "reviewer")
            if is_timed_out
            else None
        )

        operator_answered = False
        operator_answer_msg_id: int | None = None
        operator_answer_at: float | None = None
        if room_row["ball"] in ("operator_dev", "operator_rev"):
            pause_owner_target = "author" if room_row["ball"] == "operator_dev" else "reviewer"
            ans_row = self._operator_answer_for_turn(conn, room_id, bound_turn_count, pause_owner_target)
            if ans_row is not None:
                operator_answered = True
                operator_answer_msg_id = int(ans_row["message_id"])
                operator_answer_at = float(ans_row["created_at"])

        is_room_done = room_row["ball"] == "done"
        cli_author_conn = (
            False
            if is_room_done
            else self._is_room_cli_role_connected(room_id, proj_id, "developer")
        )
        cli_rev_conn = (
            False
            if is_room_done
            else self._is_room_cli_role_connected(room_id, proj_id, "reviewer")
        )
        now_view = self._clock()

        view: dict[str, Any] = {
            "room_id": room_id,
            "project_id": proj_id,
            "review_number": rev_num,
            "is_final_review": is_final_rev,
            "map_snapshot": map_snapshot,
            "title": room_row["title"],
            "subtask": room_row["subtask"] or "",
            "developer_client": room_row["developer_client"],
            "reviewer_client": room_row["reviewer_client"],
            "ball": room_row["ball"],
            "work_state": work_state,
            "turn_count": bound_turn_count,
            "event_seq": int(room_row["event_seq"]),
            "last_operator_msg_id": last_op_id,
            "latest_operator_message": latest_op,
            "operator_answered": operator_answered,
            "operator_answer_msg_id": operator_answer_msg_id,
            "operator_answer_at": operator_answer_at,
            "cli_author_connected": cli_author_conn,
            "cli_reviewer_connected": cli_rev_conn,
            "created_at": float(room_row["created_at"]),
            "updated_at": float(room_row["updated_at"]),
            "ball_updated_at": float(room_row["ball_updated_at"]),
            "ball_claimed_at": claimed_at,
            "ball_activity_at": eff_activity_at,
            "opponent_timed_out": is_timed_out,
            "timeout_kind": timeout_kind,
            "timeout_waiting_role": timeout_waiting_role,
            "timeout_message_id": timeout_msg_id,
            "timeout_message": timeout_msg_text,
            "findings": [_format_finding_view(f) for f in stored_findings],
            "findings_summary": findings_summary,
            "version_binding": version_binding,
            "latest_turn": latest_turn,
            "stall_threshold_sec": self.stall_threshold_sec,
            "pickup_timeout_sec": self.pickup_timeout_sec,
            "server_now": now_view,
        }
        view.update(
            _compute_room_activity_meta(
                view,
                now=now_view,
                pickup_timeout_sec=self.pickup_timeout_sec,
                stall_threshold_sec=self.stall_threshold_sec,
            )
        )
        if include_turns:
            view["turns"] = [
                self._turn_row_to_dict(r, include_details=True) for r in full_turn_rows
            ]
            if proj_id is not None and prev_rev_num >= 0:
                op_rows = conn.execute(
                    """
                    SELECT * FROM operator_messages
                    WHERE room_id = ? OR (project_id = ? AND room_id IS NULL AND after_review_number = ?)
                    ORDER BY message_id ASC
                    """,
                    (room_id, proj_id, prev_rev_num),
                ).fetchall()
            else:
                op_rows = conn.execute(
                    "SELECT * FROM operator_messages WHERE room_id = ? ORDER BY message_id ASC",
                    (room_id,),
                ).fetchall()
            view["operator_messages"] = [
                self._operator_msg_row_to_dict(r) for r in op_rows
            ]
        return view

    def _build_project_view(
        self,
        conn: sqlite3.Connection,
        proj_row: sqlite3.Row,
        include_details: bool,
        *,
        include_artifact_content: bool | None = None,
    ) -> dict[str, Any]:
        eff_inc_art_content = (
            include_details if include_artifact_content is None else include_artifact_content
        )
        project_id = str(proj_row["project_id"])
        status = str(proj_row["status"] or "active")
        completed_by: str | None = proj_row["completed_by"]
        approved_by_reviewer = bool(status == "completed" and completed_by == "reviewer")
        active_room_id: str | None = proj_row["active_room_id"]
        active_room_view: dict[str, Any] | None = None
        if active_room_id:
            ar_row = conn.execute(
                "SELECT * FROM rooms WHERE room_id = ?",
                (active_room_id,),
            ).fetchone()
            if ar_row is not None and ar_row["ball"] != "done":
                active_room_view = self._build_room_view(conn, ar_row, include_turns=include_details)
            else:
                active_room_id = None

        latest_room_view: dict[str, Any] | None = None
        lr_row = conn.execute(
            """
            SELECT * FROM rooms
            WHERE project_id = ?
            ORDER BY COALESCE(review_number, 0) DESC, created_at DESC
            LIMIT 1
            """,
            (project_id,),
        ).fetchone()
        if lr_row is not None:
            if active_room_view is not None and lr_row["room_id"] == active_room_view["room_id"]:
                latest_room_view = active_room_view
            else:
                latest_room_view = self._build_room_view(conn, lr_row, include_turns=include_details)

        proj_keys = proj_row.keys()
        operator_paused = (
            False
            if status == "completed"
            else bool(proj_row["operator_paused"] if "operator_paused" in proj_keys else 0)
        )
        pause_reason = (
            str(proj_row["pause_reason"] or "")
            if (operator_paused and "pause_reason" in proj_keys)
            else ""
        )
        paused_at = (
            float(proj_row["paused_at"])
            if (operator_paused and "paused_at" in proj_keys and proj_row["paused_at"] is not None)
            else None
        )
        if status == "completed":
            phase = "completed"
        elif active_room_view is not None:
            phase = "in_review"
        elif operator_paused:
            phase = "paused"
        else:
            phase = "developing"

        goal_spec = str(proj_row["goal_spec"] or "") if "goal_spec" in proj_keys else ""
        stored_artifacts = (
            _load_stored_artifacts(proj_row["artifacts_json"])
            if "artifacts_json" in proj_keys
            else []
        )
        artifacts_view = [
            _format_artifact_view(a, include_content=eff_inc_art_content) for a in stored_artifacts
        ]
        stored_outcomes = (
            _load_stored_outcomes(proj_row["outcomes_json"])
            if "outcomes_json" in proj_keys
            else []
        )
        stored_steps = (
            _load_stored_steps(proj_row["steps_json"])
            if "steps_json" in proj_keys
            else []
        )
        outcomes_view, steps_view, roadmap_summary = _enrich_roadmap_views(
            stored_outcomes,
            stored_steps,
            stored_artifacts,
        )
        done_items = [str(x) for x in _safe_json_list(proj_row["done_items_json"])]
        remaining_items = [str(x) for x in _safe_json_list(proj_row["remaining_items_json"])]
        deferred_items = [
            {"item": str(d.get("item", "")), "reason": str(d.get("reason", ""))}
            for d in _safe_json_list(proj_row["deferred_items_json"])
            if isinstance(d, dict)
        ]

        max_op_row = conn.execute(
            "SELECT COALESCE(MAX(message_id), 0) AS m FROM operator_messages WHERE project_id = ?",
            (project_id,),
        ).fetchone()
        last_op_id = int(max_op_row["m"]) if max_op_row is not None else 0

        ar_timed_out = bool(active_room_view and active_room_view.get("opponent_timed_out"))
        ar_tmo_msg_id = active_room_view.get("timeout_message_id") if ar_timed_out and active_room_view else None
        if ar_timed_out and ar_tmo_msg_id is not None:
            latest_op_row = conn.execute(
                """
                SELECT * FROM operator_messages
                WHERE project_id = ?
                  AND (COALESCE(message_kind, 'operator') = 'operator' OR message_id = ?)
                ORDER BY message_id DESC LIMIT 1
                """,
                (project_id, int(ar_tmo_msg_id)),
            ).fetchone()
        elif ar_timed_out:
            latest_op_row = conn.execute(
                "SELECT * FROM operator_messages WHERE project_id = ? ORDER BY message_id DESC LIMIT 1",
                (project_id,),
            ).fetchone()
        else:
            latest_op_row = conn.execute(
                """
                SELECT * FROM operator_messages
                WHERE project_id = ? AND COALESCE(message_kind, 'operator') = 'operator'
                ORDER BY message_id DESC LIMIT 1
                """,
                (project_id,),
            ).fetchone()
        latest_op = (
            self._operator_msg_row_to_dict(latest_op_row)
            if latest_op_row is not None
            else None
        )

        raw_dev_ws = (
            str(proj_row["dev_work_state"] or "waiting_pickup")
            if "dev_work_state" in proj_keys
            else "waiting_pickup"
        )
        dev_work_state = raw_dev_ws if raw_dev_ws in DEV_WORK_STATES else "waiting_pickup"
        dev_state_updated_at = (
            float(proj_row["dev_state_updated_at"])
            if ("dev_state_updated_at" in proj_keys and proj_row["dev_state_updated_at"] is not None)
            else float(proj_row["updated_at"])
        )
        dev_wait_after_op_msg_id = (
            int(proj_row["dev_wait_after_op_msg_id"] or 0)
            if "dev_wait_after_op_msg_id" in proj_keys
            else 0
        )
        last_model_activity_at = (
            float(proj_row["last_model_activity_at"])
            if ("last_model_activity_at" in proj_keys and proj_row["last_model_activity_at"] is not None)
            else float(proj_row["updated_at"])
        )
        external_wait_answered = False
        external_wait_answer_at: float | None = None
        if phase == "developing" and dev_work_state == "waiting_external":
            ext_row = conn.execute(
                """
                SELECT message_id, created_at
                FROM operator_messages
                WHERE project_id = ?
                  AND message_id > ?
                  AND COALESCE(message_kind, 'operator') = 'operator'
                  AND (CASE WHEN target_role = 'developer' THEN 'author' ELSE COALESCE(target_role, 'both') END) IN ('both', 'author')
                ORDER BY message_id DESC
                LIMIT 1
                """,
                (project_id, dev_wait_after_op_msg_id),
            ).fetchone()
            if ext_row is not None:
                external_wait_answered = True
                external_wait_answer_at = float(ext_row["created_at"])

        now_proj_view = self._clock()
        completed_at_val = (
            float(proj_row["completed_at"]) if proj_row["completed_at"] is not None else None
        )
        proj_act_meta = _compute_project_activity_meta(
            phase=phase,
            dev_work_state=dev_work_state,
            developer_client=str(proj_row["developer_client"] or ""),
            active_room_view=active_room_view,
            updated_at=float(proj_row["updated_at"]),
            completed_at=completed_at_val,
            paused_at=paused_at,
            dev_state_updated_at=dev_state_updated_at,
            last_model_activity_at=last_model_activity_at,
            external_wait_answered=external_wait_answered,
            external_wait_answer_at=external_wait_answer_at,
            now=now_proj_view,
            pickup_timeout_sec=self.pickup_timeout_sec,
            stall_threshold_sec=self.stall_threshold_sec,
        )

        view: dict[str, Any] = {
            "project_id": project_id,
            "title": proj_row["title"],
            "goal": proj_row["goal"] or "",
            "goal_spec": goal_spec,
            "current_stage": proj_row["current_stage"] or "",
            "developer_client": proj_row["developer_client"],
            "reviewer_client": proj_row["reviewer_client"],
            "status": status,
            "phase": phase,
            "dev_work_state": dev_work_state,
            "dev_state_updated_at": dev_state_updated_at,
            "last_model_activity_at": last_model_activity_at,
            "dev_wait_after_op_msg_id": dev_wait_after_op_msg_id,
            "external_wait_answered": external_wait_answered,
            "external_wait_answer_at": external_wait_answer_at,
            "operator_paused": operator_paused,
            "pause_reason": pause_reason,
            "paused_at": paused_at,
            "completed_by": completed_by,
            "approved_by_reviewer": approved_by_reviewer,
            "completion_summary": proj_row["completion_summary"] or "",
            "done_items": done_items,
            "remaining_items": remaining_items,
            "deferred_items": deferred_items,
            "artifacts": artifacts_view,
            "outcomes": outcomes_view,
            "steps": steps_view,
            "roadmap_summary": roadmap_summary,
            "review_count": int(proj_row["review_count"]),
            "active_room_id": active_room_id,
            "state_version": int(proj_row["state_version"]),
            "event_seq": int(proj_row["event_seq"]),
            "last_operator_msg_id": last_op_id,
            "latest_operator_message": latest_op,
            "cli_author_connected": (
                False
                if status == "completed"
                else self._is_cli_role_connected(project_id, active_room_id, "developer")
            ),
            "cli_reviewer_connected": (
                False
                if status == "completed"
                else self._is_cli_role_connected(project_id, active_room_id, "reviewer")
            ),
            "created_at": float(proj_row["created_at"]),
            "updated_at": float(proj_row["updated_at"]),
            "completed_at": completed_at_val,
            "stall_threshold_sec": self.stall_threshold_sec,
            "pickup_timeout_sec": self.pickup_timeout_sec,
            "server_now": now_proj_view,
            "active_room": active_room_view,
            "latest_room": latest_room_view,
        }
        view.update(proj_act_meta)
        if include_details:
            rev_rows = conn.execute(
                """
                SELECT * FROM rooms
                WHERE project_id = ?
                ORDER BY COALESCE(review_number, 0) DESC, created_at DESC
                """,
                (project_id,),
            ).fetchall()
            view["reviews"] = [self._build_room_view(conn, r, include_turns=True) for r in rev_rows]
            op_rows = conn.execute(
                "SELECT * FROM operator_messages WHERE project_id = ? ORDER BY message_id ASC",
                (project_id,),
            ).fetchall()
            view["operator_messages"] = [self._operator_msg_row_to_dict(r) for r in op_rows]
        return view

    @staticmethod
    def _reconstruct_room_operator_answer(
        conn: sqlite3.Connection,
        room_id: str,
        ball: str,
        turn_count: int,
        max_op_msg_id: int,
    ) -> tuple[bool, int | None, float | None]:
        if ball not in ("operator_dev", "operator_rev") or max_op_msg_id <= 0 or not room_id:
            return False, None, None
        pause_owner_target = "author" if ball == "operator_dev" else "reviewer"
        ans_row = conn.execute(
            """
            SELECT message_id, created_at
            FROM operator_messages
            WHERE room_id = ?
              AND message_id <= ?
              AND after_turn_seq = ?
              AND COALESCE(message_kind, 'operator') = 'operator'
              AND (CASE WHEN target_role = 'developer' THEN 'author' ELSE COALESCE(target_role, 'both') END) IN ('both', ?)
            ORDER BY message_id DESC
            LIMIT 1
            """,
            (room_id, int(max_op_msg_id), int(turn_count), pause_owner_target),
        ).fetchone()
        if ans_row is None:
            return False, None, None
        return True, int(ans_row["message_id"]), float(ans_row["created_at"])

    def _hydrate_historical_snapshot(
        self,
        conn: sqlite3.Connection,
        snapshot: dict[str, Any],
        include_turns: bool,
    ) -> dict[str, Any]:
        need_defaults = (
            "last_operator_msg_id" not in snapshot
            or "latest_operator_message" not in snapshot
            or "operator_answered" not in snapshot
            or "subtask" not in snapshot
            or "work_state" not in snapshot
            or "ball_claimed_at" not in snapshot
            or "ball_activity_at" not in snapshot
            or "opponent_timed_out" not in snapshot
            or "timeout_waiting_role" not in snapshot
            or "timeout_message_id" not in snapshot
            or "findings" not in snapshot
            or "findings_summary" not in snapshot
            or "version_binding" not in snapshot
            or (
                isinstance(snapshot.get("map_snapshot"), dict)
                and not isinstance(snapshot["map_snapshot"].get("roadmap_summary"), dict)
            )
        )
        if not include_turns:
            if need_defaults:
                patched = dict(snapshot)
                if isinstance(patched.get("map_snapshot"), dict):
                    ms_short = dict(patched["map_snapshot"])
                    ms_short.setdefault("outcomes", [])
                    ms_short.setdefault("steps", [])
                    if not isinstance(ms_short.get("roadmap_summary"), dict):
                        ms_short["roadmap_summary"] = _empty_roadmap_summary()
                    patched["map_snapshot"] = ms_short
                patched.setdefault("last_operator_msg_id", 0)
                patched.setdefault("latest_operator_message", None)
                if "operator_answered" not in patched or (
                    patched.get("operator_answer_msg_id") is not None
                    and int(patched["operator_answer_msg_id"]) > int(patched.get("last_operator_msg_id") or 0)
                ):
                    op_ans_s, op_ans_id_s, op_ans_at_s = self._reconstruct_room_operator_answer(
                        conn,
                        str(patched.get("room_id") or ""),
                        str(patched.get("ball") or ""),
                        int(patched.get("turn_count") or 0),
                        int(patched.get("last_operator_msg_id") or 0),
                    )
                    patched["operator_answered"] = op_ans_s
                    patched["operator_answer_msg_id"] = op_ans_id_s
                    patched["operator_answer_at"] = op_ans_at_s
                patched.setdefault("subtask", "")
                patched.setdefault(
                    "work_state",
                    compute_work_state(
                        str(patched.get("ball", "developer")),
                        int(patched.get("turn_count", 0)),
                        None,
                    ),
                )
                patched.setdefault("ball_claimed_at", None)
                patched.setdefault(
                    "ball_activity_at",
                    patched.get("ball_claimed_at") or patched.get("ball_updated_at"),
                )
                patched.setdefault("opponent_timed_out", False)
                patched.setdefault("timeout_waiting_role", None)
                patched.setdefault("timeout_message_id", None)
                raw_hist_findings = patched.get("findings")
                hist_findings = (
                    [_format_finding_view(f) for f in raw_hist_findings if isinstance(f, dict) and f.get("key")]
                    if isinstance(raw_hist_findings, list)
                    else []
                )
                patched["findings"] = hist_findings
                patched.setdefault("findings_summary", _build_findings_summary(hist_findings))
                if not isinstance(patched.get("version_binding"), dict):
                    hist_tc = int(patched.get("turn_count", 0))
                    hist_rid = patched.get("room_id")
                    if hist_tc > 0 and isinstance(hist_rid, str) and hist_rid:
                        v_rows = conn.execute(
                            """
                            SELECT seq, actor, base_commit, head_commit, reviewed_commit, verification
                            FROM turns
                            WHERE room_id = ? AND seq <= ?
                            ORDER BY seq ASC
                            """,
                            (hist_rid, hist_tc),
                        ).fetchall()
                        patched["version_binding"] = _compute_version_binding_from_turns(v_rows)
                    else:
                        patched["version_binding"] = _empty_version_binding()
                return self._refresh_replayed_room_live_meta(patched)
            return self._refresh_replayed_room_live_meta(dict(snapshot))
        room_id = snapshot["room_id"]
        proj_id = snapshot.get("project_id")
        rev_num = snapshot.get("review_number")
        prev_rev_num = (int(rev_num) - 1) if (proj_id and rev_num is not None and int(rev_num) >= 1) else -1
        historical_turn_count = int(snapshot.get("turn_count", 0))
        historical_op_id = int(snapshot.get("last_operator_msg_id", 0))
        turn_rows = conn.execute(
            "SELECT * FROM turns WHERE room_id = ? AND seq <= ? ORDER BY seq ASC",
            (room_id, historical_turn_count),
        ).fetchall()
        turns_full = [self._turn_row_to_dict(r, include_details=True) for r in turn_rows]
        if proj_id and prev_rev_num >= 0:
            op_rows = conn.execute(
                """
                SELECT * FROM operator_messages
                WHERE (room_id = ? OR (project_id = ? AND room_id IS NULL AND after_review_number = ?))
                  AND message_id <= ?
                ORDER BY message_id ASC
                """,
                (room_id, proj_id, prev_rev_num, historical_op_id),
            ).fetchall()
        else:
            op_rows = conn.execute(
                "SELECT * FROM operator_messages WHERE room_id = ? AND message_id <= ? ORDER BY message_id ASC",
                (room_id, historical_op_id),
            ).fetchall()
        ops_full = [self._operator_msg_row_to_dict(r) for r in op_rows]
        hydrated = dict(snapshot)
        hydrated.setdefault("project_id", None)
        hydrated.setdefault("review_number", None)
        hydrated.setdefault("is_final_review", False)
        hydrated.setdefault("map_snapshot", None)
        if isinstance(hydrated.get("map_snapshot"), dict):
            ms_full = dict(hydrated["map_snapshot"])
            ms_full.setdefault("outcomes", [])
            ms_full.setdefault("steps", [])
            if not isinstance(ms_full.get("roadmap_summary"), dict):
                ms_full["roadmap_summary"] = _empty_roadmap_summary()
            hydrated["map_snapshot"] = ms_full
        hydrated.setdefault("subtask", "")
        hydrated.setdefault(
            "work_state",
            compute_work_state(
                str(hydrated.get("ball", "developer")),
                historical_turn_count,
                None,
            ),
        )
        hydrated.setdefault("ball_claimed_at", None)
        hydrated.setdefault(
            "ball_activity_at",
            hydrated.get("ball_claimed_at") or hydrated.get("ball_updated_at"),
        )
        hydrated.setdefault("opponent_timed_out", False)
        hydrated.setdefault("timeout_kind", None)
        hydrated.setdefault("timeout_waiting_role", None)
        hydrated.setdefault("timeout_message_id", None)
        hydrated.setdefault("timeout_message", None)
        raw_h_findings = hydrated.get("findings")
        eff_h_findings = (
            [_format_finding_view(f) for f in raw_h_findings if isinstance(f, dict) and f.get("key")]
            if isinstance(raw_h_findings, list)
            else []
        )
        hydrated["findings"] = eff_h_findings
        hydrated.setdefault("findings_summary", _build_findings_summary(eff_h_findings))
        if not isinstance(hydrated.get("version_binding"), dict):
            hydrated["version_binding"] = _compute_version_binding_from_turns(turn_rows)
        hydrated["turns"] = turns_full
        hydrated["latest_turn"] = turns_full[-1] if turns_full else None
        hydrated["operator_messages"] = ops_full
        if hydrated.get("opponent_timed_out"):
            active_tmo_id = hydrated.get("timeout_message_id")
            if active_tmo_id is not None:
                hydrated["latest_operator_message"] = next(
                    (
                        m
                        for m in reversed(ops_full)
                        if m.get("kind") != "opponent_timeout" or m.get("id") == active_tmo_id
                    ),
                    None,
                )
            else:
                hydrated["latest_operator_message"] = ops_full[-1] if ops_full else None
        else:
            hydrated["latest_operator_message"] = next(
                (m for m in reversed(ops_full) if m.get("kind") != "opponent_timeout"),
                None,
            )
        hydrated["last_operator_msg_id"] = historical_op_id
        if "operator_answered" not in hydrated or (
            hydrated.get("operator_answer_msg_id") is not None
            and int(hydrated["operator_answer_msg_id"]) > historical_op_id
        ):
            op_ans_f, op_ans_id_f, op_ans_at_f = self._reconstruct_room_operator_answer(
                conn,
                str(room_id),
                str(hydrated.get("ball") or ""),
                historical_turn_count,
                historical_op_id,
            )
            hydrated["operator_answered"] = op_ans_f
            hydrated["operator_answer_msg_id"] = op_ans_id_f
            hydrated["operator_answer_at"] = op_ans_at_f
        return self._refresh_replayed_room_live_meta(hydrated)

    def _refresh_replayed_room_live_meta(self, room_snap: dict[str, Any]) -> dict[str, Any]:
        now_replay = self._clock()
        rid = str(room_snap.get("room_id") or "")
        raw_pid = room_snap.get("project_id")
        pid = str(raw_pid) if isinstance(raw_pid, str) and raw_pid else None
        is_done = str(room_snap.get("ball") or "") == "done"
        room_snap["cli_author_connected"] = (
            False
            if (is_done or not rid)
            else self._is_cli_role_connected(pid, rid, "developer")
        )
        room_snap["cli_reviewer_connected"] = (
            False
            if (is_done or not rid)
            else self._is_cli_role_connected(pid, rid, "reviewer")
        )
        room_snap["server_now"] = now_replay
        room_snap["stall_threshold_sec"] = self.stall_threshold_sec
        room_snap["pickup_timeout_sec"] = self.pickup_timeout_sec
        room_snap.update(
            _compute_room_activity_meta(
                room_snap,
                now=now_replay,
                pickup_timeout_sec=self.pickup_timeout_sec,
                stall_threshold_sec=self.stall_threshold_sec,
            )
        )
        return room_snap

    @staticmethod
    def _reconstruct_project_dev_activity_from_events(
        conn: sqlite3.Connection,
        project_id: str,
        created_at: float,
        *,
        max_event_seq: int | None = None,
    ) -> tuple[str, float, float | None]:
        """Reconstruct `(dev_work_state, dev_state_updated_at, last_model_activity_at)` strictly from author progress events."""
        if max_event_seq is not None:
            b_ev = conn.execute(
                """
                SELECT MAX(created_at) AS m
                FROM room_events
                WHERE project_id = ?
                  AND event_type IN ('turn_done', 'project_resumed')
                  AND event_seq <= ?
                """,
                (project_id, int(max_event_seq)),
            ).fetchone()
            boundary_ts = (
                float(b_ev["m"])
                if b_ev is not None and b_ev["m"] is not None
                else 0.0
            )
            p_ev = conn.execute(
                """
                SELECT MAX(created_at) AS m
                FROM room_events
                WHERE project_id = ?
                  AND event_type = 'project_progress'
                  AND created_at > ?
                  AND event_seq <= ?
                """,
                (project_id, boundary_ts, int(max_event_seq)),
            ).fetchone()
        else:
            last_done_r = conn.execute(
                "SELECT MAX(ball_updated_at) AS m FROM rooms WHERE project_id = ? AND ball = 'done'",
                (project_id,),
            ).fetchone()
            last_done_ts = (
                float(last_done_r["m"])
                if last_done_r is not None and last_done_r["m"] is not None
                else 0.0
            )
            b_ev = conn.execute(
                """
                SELECT MAX(created_at) AS m
                FROM room_events
                WHERE project_id = ?
                  AND event_type IN ('turn_done', 'project_resumed')
                """,
                (project_id,),
            ).fetchone()
            ev_bound_ts = (
                float(b_ev["m"])
                if b_ev is not None and b_ev["m"] is not None
                else 0.0
            )
            boundary_ts = max(last_done_ts, ev_bound_ts)
            p_ev = conn.execute(
                """
                SELECT MAX(created_at) AS m
                FROM room_events
                WHERE project_id = ?
                  AND event_type = 'project_progress'
                  AND created_at > ?
                """,
                (project_id, boundary_ts),
            ).fetchone()

        post_prog_ts = (
            float(p_ev["m"])
            if p_ev is not None and p_ev["m"] is not None
            else None
        )
        if post_prog_ts is not None:
            return "working", post_prog_ts, post_prog_ts
        if boundary_ts <= 0:
            # At review_count == 0, distinguish author-created projects (`project_created` already recorded
            # non-empty `developer_client`) from web-created projects (`project_created` had empty
            # `developer_client`, even if author later ran `join --no-claim`).
            cr_ev = conn.execute(
                """
                SELECT project_snapshot_json
                FROM room_events
                WHERE project_id = ? AND event_type = 'project_created'
                ORDER BY event_seq ASC LIMIT 1
                """,
                (project_id,),
            ).fetchone()
            if cr_ev is not None and cr_ev["project_snapshot_json"]:
                try:
                    cr_snap = json.loads(cr_ev["project_snapshot_json"])
                    if isinstance(cr_snap, dict) and str(cr_snap.get("developer_client") or "").strip():
                        return "working", created_at, created_at
                except Exception:
                    pass
        anchor = boundary_ts if boundary_ts > 0 else created_at
        return "waiting_pickup", anchor, (boundary_ts if boundary_ts > 0 else None)

    def _refresh_replayed_project_live_meta(self, proj_snap: dict[str, Any]) -> dict[str, Any]:
        now_replay = self._clock()
        proj_snap["server_now"] = now_replay
        proj_snap["stall_threshold_sec"] = self.stall_threshold_sec
        proj_snap["pickup_timeout_sec"] = self.pickup_timeout_sec
        ar_view = proj_snap.get("active_room")
        eff_ar = ar_view if isinstance(ar_view, dict) else None
        phase = str(proj_snap.get("phase") or "developing")
        fallback_ts = float(
            proj_snap.get("last_activity_at")
            or proj_snap.get("created_at")
            or proj_snap.get("updated_at")
            or now_replay
        )
        dev_st_at = (
            float(proj_snap["dev_state_updated_at"])
            if proj_snap.get("dev_state_updated_at") is not None
            else fallback_ts
        )
        last_mod_at = (
            float(proj_snap["last_model_activity_at"])
            if proj_snap.get("last_model_activity_at") is not None
            else None
        )
        proj_snap.update(
            _compute_project_activity_meta(
                phase=phase,
                dev_work_state=str(proj_snap.get("dev_work_state") or "waiting_pickup"),
                developer_client=str(proj_snap.get("developer_client") or ""),
                active_room_view=eff_ar,
                updated_at=float(proj_snap.get("updated_at") or now_replay),
                completed_at=(
                    float(proj_snap["completed_at"])
                    if proj_snap.get("completed_at") is not None
                    else None
                ),
                paused_at=(
                    float(proj_snap["paused_at"])
                    if proj_snap.get("paused_at") is not None
                    else None
                ),
                dev_state_updated_at=dev_st_at,
                last_model_activity_at=last_mod_at,
                external_wait_answered=bool(proj_snap.get("external_wait_answered")),
                external_wait_answer_at=(
                    float(proj_snap["external_wait_answer_at"])
                    if proj_snap.get("external_wait_answer_at") is not None
                    else None
                ),
                now=now_replay,
                pickup_timeout_sec=self.pickup_timeout_sec,
                stall_threshold_sec=self.stall_threshold_sec,
            )
        )
        return proj_snap

    def _hydrate_historical_project_snapshot(
        self,
        conn: sqlite3.Connection,
        proj_snapshot: dict[str, Any],
        include_details: bool,
    ) -> dict[str, Any]:
        hydrated = dict(proj_snapshot)
        hydrated.setdefault("goal_spec", "")
        hydrated.setdefault("artifacts", [])
        hydrated.setdefault("outcomes", [])
        hydrated.setdefault("steps", [])
        if not isinstance(hydrated.get("roadmap_summary"), dict):
            hydrated["roadmap_summary"] = _empty_roadmap_summary()
        hydrated.setdefault("operator_paused", False)
        hydrated.setdefault("pause_reason", "")
        hydrated.setdefault("paused_at", None)
        project_id = str(hydrated["project_id"])
        if "dev_work_state" not in hydrated or "dev_state_updated_at" not in hydrated:
            hist_seq_raw = int(hydrated.get("event_seq") or 0)
            rec_ws, rec_st_at, rec_act_at = self._reconstruct_project_dev_activity_from_events(
                conn,
                project_id,
                float(hydrated.get("created_at") or hydrated.get("updated_at") or 0.0),
                max_event_seq=hist_seq_raw if hist_seq_raw > 0 else None,
            )
            hydrated.setdefault("dev_work_state", rec_ws)
            hydrated.setdefault("dev_state_updated_at", rec_st_at)
            hydrated.setdefault("last_model_activity_at", rec_act_at)
        active_rid = hydrated.get("active_room_id")
        eff_active_rid = active_rid if isinstance(active_rid, str) and active_rid else None
        is_comp_snap = str(hydrated.get("status", "active")) == "completed"
        hydrated["cli_author_connected"] = (
            False
            if is_comp_snap
            else self._is_cli_role_connected(project_id, eff_active_rid, "developer")
        )
        hydrated["cli_reviewer_connected"] = (
            False
            if is_comp_snap
            else self._is_cli_role_connected(project_id, eff_active_rid, "reviewer")
        )
        if not include_details:
            active_short = hydrated.get("active_room")
            if isinstance(active_short, dict):
                hydrated["active_room"] = self._hydrate_historical_snapshot(
                    conn, active_short, include_turns=False
                )
            latest_short = hydrated.get("latest_room")
            if isinstance(latest_short, dict):
                if (
                    isinstance(hydrated.get("active_room"), dict)
                    and latest_short.get("room_id") == hydrated["active_room"].get("room_id")
                ):
                    hydrated["latest_room"] = hydrated["active_room"]
                else:
                    hydrated["latest_room"] = self._hydrate_historical_snapshot(
                        conn, latest_short, include_turns=False
                    )
            return self._refresh_replayed_project_live_meta(hydrated)
        hist_event_seq = int(hydrated.get("event_seq", 0))
        hist_op_id = int(hydrated.get("last_operator_msg_id", 0))
        hist_rev_count = int(hydrated.get("review_count", 0))
        active_snap = hydrated.get("active_room")
        if isinstance(active_snap, dict):
            a_patched = dict(active_snap)
            a_patched["last_operator_msg_id"] = min(
                int(a_patched.get("last_operator_msg_id", hist_op_id)), hist_op_id
            )
            hydrated["active_room"] = self._hydrate_historical_snapshot(conn, a_patched, include_turns=True)
        latest_snap = hydrated.get("latest_room")
        if isinstance(latest_snap, dict):
            if (
                isinstance(hydrated.get("active_room"), dict)
                and latest_snap.get("room_id") == hydrated["active_room"].get("room_id")
            ):
                hydrated["latest_room"] = hydrated["active_room"]
            else:
                l_patched = dict(latest_snap)
                l_patched["last_operator_msg_id"] = min(
                    int(l_patched.get("last_operator_msg_id", hist_op_id)), hist_op_id
                )
                hydrated["latest_room"] = self._hydrate_historical_snapshot(conn, l_patched, include_turns=True)
        op_rows = conn.execute(
            "SELECT * FROM operator_messages WHERE project_id = ? AND message_id <= ? ORDER BY message_id ASC",
            (project_id, hist_op_id),
        ).fetchall()
        hydrated["operator_messages"] = [self._operator_msg_row_to_dict(r) for r in op_rows]
        rev_rows = conn.execute(
            """
            SELECT * FROM rooms
            WHERE project_id = ? AND COALESCE(review_number, 0) <= ?
            ORDER BY COALESCE(review_number, 0) DESC, created_at DESC
            """,
            (project_id, hist_rev_count),
        ).fetchall()
        reviews_list: list[dict[str, Any]] = []
        for r in rev_rows:
            rid = r["room_id"]
            if isinstance(hydrated.get("active_room"), dict) and rid == hydrated["active_room"].get("room_id"):
                reviews_list.append(hydrated["active_room"])
            elif isinstance(hydrated.get("latest_room"), dict) and rid == hydrated["latest_room"].get("room_id"):
                reviews_list.append(hydrated["latest_room"])
            else:
                ev_r = (
                    conn.execute(
                        """
                        SELECT snapshot_json FROM room_events
                        WHERE room_id = ? AND event_seq <= ? AND snapshot_json IS NOT NULL
                        ORDER BY event_seq DESC LIMIT 1
                        """,
                        (rid, hist_event_seq),
                    ).fetchone()
                    if hist_event_seq > 0
                    else None
                )
                if ev_r is not None and ev_r["snapshot_json"]:
                    arch_snap = json.loads(ev_r["snapshot_json"])
                    arch_snap["last_operator_msg_id"] = min(
                        int(arch_snap.get("last_operator_msg_id", hist_op_id)), hist_op_id
                    )
                    reviews_list.append(
                        self._hydrate_historical_snapshot(conn, arch_snap, include_turns=True)
                    )
                else:
                    fallback_r = self._build_room_view(conn, r, include_turns=True)
                    fallback_r["operator_messages"] = [
                        m for m in fallback_r.get("operator_messages", []) if int(m.get("id", 0)) <= hist_op_id
                    ]
                    fallback_r["last_operator_msg_id"] = min(
                        int(fallback_r.get("last_operator_msg_id", 0)), hist_op_id
                    )
                    reviews_list.append(fallback_r)
        hydrated["reviews"] = reviews_list
        return self._refresh_replayed_project_live_meta(hydrated)

    def create_room(
        self,
        payload: dict[str, Any],
        token: str | None = None,
        require_auth: bool = False,
    ) -> dict[str, Any]:
        if require_auth:
            self.verify_token(token)
        _reject_roadmap_fields(payload, context="standalone create_room")
        raw_created_by = payload.get("created_by")
        is_operator_created = False
        if raw_created_by is not None:
            if not isinstance(raw_created_by, str) or raw_created_by.strip() not in (
                "operator",
                "author",
                "developer",
            ):
                raise ValidationError("created_by must be 'operator' or 'author'")
            is_operator_created = raw_created_by.strip() == "operator"

        title = _clean_required_line(payload.get("title"), "title", MAX_TITLE_CHARS)
        subtask = _clean_optional_text(payload.get("subtask"), "subtask", MAX_SUBTASK_CHARS)
        if subtask:
            subtask = " ".join(subtask.split())
        if is_operator_created:
            raw_dev_client = _clean_optional_text(
                payload.get("developer_client"),
                "developer_client",
                MAX_CLIENT_CHARS,
            )
            developer_client = " ".join(raw_dev_client.split()) if raw_dev_client else ""
        else:
            developer_client = _clean_required_line(
                payload.get("developer_client") or "Author",
                "developer_client",
                MAX_CLIENT_CHARS,
            )
        reviewer_client = _clean_optional_text(
            payload.get("reviewer_client"),
            "reviewer_client",
            MAX_CLIENT_CHARS,
        )
        if reviewer_client:
            reviewer_client = " ".join(reviewer_client.split())

        initial_message = _clean_optional_text(
            payload.get("initial_message"),
            "initial_message",
            MAX_OPERATOR_MSG_CHARS,
        )
        raw_init_msg_target = payload.get("initial_message_target")
        explicit_init_msg_target: str | None = None
        if raw_init_msg_target is not None:
            explicit_init_msg_target = resolve_operator_message_target(
                text="",
                explicit_target=raw_init_msg_target,
                developer_client="",
                reviewer_client="",
            )
        init_msg_author = (
            _clean_required_line(
                payload.get("initial_message_author") or "Оператор",
                "initial_message_author",
                MAX_CLIENT_CHARS,
            )
            if initial_message
            else "Оператор"
        )

        explicit_id = payload.get("room_id")
        if explicit_id is not None:
            if not isinstance(explicit_id, str) or not ROOM_ID_RE.match(explicit_id.strip()):
                raise ValidationError("room_id must match [A-Za-z0-9._-]{2,64}")
            explicit_id = explicit_id.strip()

        create_req_id = _clean_optional_request_id(payload.get("request_id"))
        initial_turn = payload.get("initial_turn")
        if is_operator_created and initial_turn is not None:
            raise ValidationError("operator-created room cannot include initial_turn")
        if initial_turn is None:
            _reject_version_or_findings_without_turn(
                payload, context="create_room without initial_turn"
            )
        parsed_initial: tuple[str, str, str, str, str, str, str, str, list[str], str] | None = None
        parsed_init_findings: list[dict[str, Any]] | None = None
        if initial_turn is not None:
            if not isinstance(initial_turn, dict):
                raise ValidationError("initial_turn must be an object")
            action = str(initial_turn.get("action") or "review").strip()
            if action not in DEVELOPER_ACTIONS:
                raise ValidationError(
                    f"author action must be one of {sorted(DEVELOPER_ACTIONS)}"
                )
            s_primary = _clean_required_line(
                initial_turn.get("summary_primary"),
                "summary_primary",
                MAX_SUMMARY_CHARS,
            )
            s_next = _clean_required_line(
                initial_turn.get("summary_next"),
                "summary_next",
                MAX_SUMMARY_CHARS,
            )
            details = _clean_optional_text(
                initial_turn.get("details"),
                "details",
                MAX_DETAILS_CHARS,
            )
            init_base_c, init_head_c, _, init_verif = _parse_turn_version_fields(
                initial_turn,
                actor="developer",
                fallback_obj=payload,
            )
            init_opts, init_rec = _parse_turn_question_fields(
                initial_turn,
                action=action,
                fallback_obj=payload,
            )
            parsed_init_findings = _extract_initial_findings_patch(payload, initial_turn)
            init_req_id = _clean_optional_request_id(initial_turn.get("request_id"))
            if create_req_id is None and init_req_id is not None:
                create_req_id = init_req_id
            parsed_initial = (
                action,
                s_primary,
                s_next,
                details,
                init_req_id or create_req_id or f"init-{uuid.uuid4().hex}",
                init_base_c,
                init_head_c,
                init_verif,
                init_opts,
                init_rec,
            )
            if action == "done" and initial_message:
                raise ValidationError(
                    "cannot create an already-closed room (action='done') with an unread initial_message"
                )

        init_turn_hash_obj: dict[str, Any] | None = None
        if parsed_initial is not None:
            init_turn_hash_obj = {
                "action": parsed_initial[0],
                "summary_primary": parsed_initial[1],
                "summary_next": parsed_initial[2],
                "details": parsed_initial[3],
            }
            if parsed_initial[5]:
                init_turn_hash_obj["base_commit"] = parsed_initial[5]
            if parsed_initial[6]:
                init_turn_hash_obj["head_commit"] = parsed_initial[6]
            if parsed_initial[7]:
                init_turn_hash_obj["verification"] = parsed_initial[7]
            if parsed_initial[8]:
                init_turn_hash_obj["options"] = parsed_initial[8]
            if parsed_initial[9]:
                init_turn_hash_obj["recommendation"] = parsed_initial[9]
            if parsed_init_findings is not None:
                init_turn_hash_obj["findings"] = parsed_init_findings

        base_create_fields: dict[str, Any] = {
            "room_id": explicit_id,
            "title": title,
            "developer_client": developer_client,
            "reviewer_client": reviewer_client,
            "initial_turn": init_turn_hash_obj,
        }
        if is_operator_created:
            base_create_fields["created_by"] = "operator"
        if initial_message:
            base_create_fields["initial_message"] = initial_message
            base_create_fields["initial_message_author"] = init_msg_author
            if explicit_init_msg_target is not None:
                base_create_fields["initial_message_target"] = explicit_init_msg_target
        legacy_create_hash = _payload_digest(base_create_fields)
        if subtask:
            with_subtask = dict(base_create_fields)
            with_subtask["subtask"] = subtask
            create_hash = _payload_digest(with_subtask)
            accepted_create_hashes = {create_hash}
        else:
            # Keep empty-subtask digest identical to pre-subtask releases while accepting explicit "" hashes too.
            create_hash = legacy_create_hash
            with_empty_subtask = dict(base_create_fields)
            with_empty_subtask["subtask"] = ""
            accepted_create_hashes = {legacy_create_hash, _payload_digest(with_empty_subtask)}

        now = self._clock()
        init_findings: list[dict[str, Any]] = []
        if parsed_initial is not None and parsed_init_findings is not None:
            init_findings, _, _ = _apply_findings_patch(
                [],
                parsed_init_findings,
                actor="developer",
                turn_seq=1,
                eff_head_commit=parsed_initial[6],
                now=now,
            )
        if parsed_initial is not None and parsed_initial[0] == "done":
            _ensure_no_unresolved_blocking_findings(
                init_findings,
                actor="developer",
                room_id=explicit_id or "<new>",
            )
        init_findings_json = json.dumps(init_findings, ensure_ascii=False, separators=(",", ":"))
        replayed = False
        with self._cond:
            conn = self._connect()
            try:
                conn.execute("BEGIN IMMEDIATE")
                if create_req_id is not None:
                    prior_room = conn.execute(
                        "SELECT * FROM rooms WHERE create_request_id = ?",
                        (create_req_id,),
                    ).fetchone()
                    if prior_room is not None:
                        if prior_room["create_payload_hash"] not in accepted_create_hashes:
                            raise ConflictError(
                                "idempotency_key_mismatch",
                                f"request_id was already used with different room creation parameters (existing room_id={prior_room['room_id']})",
                            )
                        view = self._build_room_view(conn, prior_room, include_turns=True)
                        conn.execute("COMMIT")
                        replayed = True
                        return view

                if explicit_id is not None:
                    exists = conn.execute(
                        "SELECT 1 FROM rooms WHERE room_id = ?", (explicit_id,)
                    ).fetchone()
                    if exists is not None:
                        raise ConflictError("room_exists", f"room already exists: {explicit_id}")
                    room_id = explicit_id
                else:
                    room_id = self._generate_unique_room_id(conn)

                initial_ball = "developer"
                turn_count = 0
                if is_operator_created and not developer_client:
                    claimed_seq: int | None = None
                    claimed_at: float | None = None
                else:
                    claimed_seq = 0
                    claimed_at = now
                if parsed_initial is not None:
                    act = parsed_initial[0]
                    initial_ball = (
                        "reviewer"
                        if act == "review"
                        else ("operator_dev" if act == "ask_operator" else "done")
                    )
                    turn_count = 1
                    claimed_seq = None
                    claimed_at = None

                conn.execute(
                    """
                    INSERT INTO rooms (
                        room_id, title, subtask, developer_client, reviewer_client,
                        ball, turn_count, ball_claimed_turn_seq, ball_claimed_at,
                        ball_activity_at, timeout_notified_activity_at, timeout_message_id,
                        findings_json, event_seq, create_request_id, create_payload_hash,
                        created_at, updated_at, ball_updated_at
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, NULL, NULL, ?, 0, ?, ?, ?, ?, ?)
                    """,
                    (
                        room_id,
                        title,
                        subtask,
                        developer_client,
                        reviewer_client,
                        initial_ball,
                        turn_count,
                        claimed_seq,
                        claimed_at,
                        now,
                        init_findings_json,
                        create_req_id,
                        create_hash if create_req_id is not None else None,
                        now,
                        now,
                        now,
                    ),
                )

                if parsed_initial is not None:
                    (
                        act,
                        s_primary,
                        s_next,
                        details,
                        turn_req_id,
                        init_base_c,
                        init_head_c,
                        init_verif,
                        init_opts,
                        init_rec,
                    ) = parsed_initial
                    t_hash_dict: dict[str, Any] = {
                        "actor": "developer",
                        "action": act,
                        "summary_primary": s_primary,
                        "summary_next": s_next,
                        "details": details,
                    }
                    if init_base_c:
                        t_hash_dict["base_commit"] = init_base_c
                    if init_head_c:
                        t_hash_dict["head_commit"] = init_head_c
                    if init_verif:
                        t_hash_dict["verification"] = init_verif
                    if init_opts:
                        t_hash_dict["options"] = init_opts
                    if init_rec:
                        t_hash_dict["recommendation"] = init_rec
                    if parsed_init_findings is not None:
                        t_hash_dict["findings"] = parsed_init_findings
                    p_hash = _payload_digest(t_hash_dict)
                    conn.execute(
                        """
                        INSERT INTO turns (
                            room_id, seq, actor, client_name, action, ball_after,
                            summary_primary, summary_next, details,
                            base_commit, head_commit, reviewed_commit, verification,
                            options_json, recommendation,
                            request_id, payload_hash, created_at
                        ) VALUES (?, 1, 'developer', ?, ?, ?, ?, ?, ?, ?, ?, '', ?, ?, ?, ?, ?, ?)
                        """,
                        (
                            room_id,
                            developer_client,
                            act,
                            initial_ball,
                            s_primary,
                            s_next,
                            details,
                            init_base_c,
                            init_head_c,
                            init_verif,
                            json.dumps(init_opts, ensure_ascii=False, separators=(",", ":")),
                            init_rec,
                            turn_req_id,
                            p_hash,
                            now,
                        ),
                    )

                if initial_message:
                    init_msg_target = resolve_operator_message_target(
                        text=initial_message,
                        explicit_target=explicit_init_msg_target,
                        developer_client=developer_client,
                        reviewer_client=reviewer_client,
                    )
                    init_msg_req_id = f"init-msg-{uuid.uuid4().hex}"
                    init_msg_hash = _payload_digest(
                        {
                            "v": 2,
                            "author_name": init_msg_author,
                            "explicit_target": explicit_init_msg_target,
                            "text": initial_message,
                        }
                    )
                    conn.execute(
                        """
                        INSERT INTO operator_messages (
                            room_id, project_id, after_turn_seq, after_review_number,
                            author_name, target_role, message_kind, text,
                            request_id, payload_hash, created_at
                        ) VALUES (?, NULL, ?, 0, ?, ?, 'operator', ?, ?, ?, ?)
                        """,
                        (
                            room_id,
                            turn_count,
                            init_msg_author,
                            init_msg_target,
                            initial_message,
                            init_msg_req_id,
                            init_msg_hash,
                            now,
                        ),
                    )

                self._record_event(
                    conn,
                    room_id,
                    "room_created",
                    now,
                    turn_seq=1 if parsed_initial is not None else None,
                )
                row = conn.execute(
                    "SELECT * FROM rooms WHERE room_id = ?", (room_id,)
                ).fetchone()
                assert row is not None
                view = self._build_room_view(conn, row, include_turns=True)
                self._sync_next_timeout_deadline_from_conn(conn)
                conn.execute("COMMIT")
            except Exception:
                if conn.in_transaction:
                    conn.execute("ROLLBACK")
                raise
            finally:
                conn.close()
            if not replayed:
                self._refresh_deadline_db_sig()
                self._bump_write_gen_and_notify()

        LOGGER.info(
            "room_created room_id=%s author=%s ball=%s",
            view["room_id"],
            developer_client,
            view["ball"],
        )
        return view

    def join_room(
        self,
        room_id: str,
        payload: dict[str, Any],
        token: str | None = None,
        require_auth: bool = False,
    ) -> dict[str, Any]:
        if require_auth:
            self.verify_token(token)
        client_name = _clean_required_line(
            payload.get("client_name") or "Reviewer",
            "client_name",
            MAX_CLIENT_CHARS,
        )
        requested_role = payload.get("role")
        if requested_role is not None:
            requested_role = normalize_role(requested_role, "role")
        else:
            requested_role = "reviewer"

        raw_claim = payload.get("claim", True)
        if not isinstance(raw_claim, bool):
            raise ValidationError("claim must be a boolean")
        has_subtask = "subtask" in payload and payload.get("subtask") is not None
        new_subtask = ""
        if has_subtask:
            new_subtask = _clean_optional_text(payload.get("subtask"), "subtask", MAX_SUBTASK_CHARS)
            if new_subtask:
                new_subtask = " ".join(new_subtask.split())

        now = self._clock()
        with self._cond:
            conn = self._connect()
            try:
                conn.execute("BEGIN IMMEDIATE")
                row = conn.execute(
                    "SELECT * FROM rooms WHERE room_id = ?", (room_id,)
                ).fetchone()
                if row is None:
                    raise NotFoundError(f"room not found: {room_id}")

                proj_id = row["project_id"]
                if row["ball"] == "done":
                    closed_view = self._build_room_view(conn, row, include_turns=True)
                    conn.execute("COMMIT")
                    return {"role": requested_role, "room": closed_view}
                if proj_id:
                    p_check = conn.execute(
                        "SELECT active_room_id, status FROM projects WHERE project_id = ?",
                        (proj_id,),
                    ).fetchone()
                    if (
                        p_check is None
                        or p_check["status"] == "completed"
                        or p_check["active_room_id"] != room_id
                    ):
                        arch_view = self._build_room_view(conn, row, include_turns=True)
                        conn.execute("COMMIT")
                        return {"role": requested_role, "room": arch_view}

                col = "reviewer_client" if requested_role == "reviewer" else "developer_client"
                name_changed = row[col] != client_name
                cur_turn = int(row["turn_count"])
                cur_claimed_seq = row["ball_claimed_turn_seq"]
                should_claim = bool(
                    raw_claim
                    and row["ball"] == requested_role
                    and (cur_claimed_seq is None or int(cur_claimed_seq) != cur_turn)
                )
                next_claimed_seq = cur_turn if should_claim else cur_claimed_seq
                is_now_claimed = next_claimed_seq is not None and int(next_claimed_seq) == cur_turn
                can_edit_subtask = has_subtask and row["ball"] in (
                    requested_role,
                    own_pause_ball(requested_role),
                )
                subtask_changed = bool(can_edit_subtask and (row["subtask"] or "") != new_subtask)
                next_dev_client = (
                    client_name if requested_role == "developer" else (row["developer_client"] or "")
                )
                next_rev_client = (
                    client_name if requested_role == "reviewer" else (row["reviewer_client"] or "")
                )
                became_both_present_at_zero = bool(
                    cur_turn == 0
                    and (not row["developer_client"] or not row["reviewer_client"])
                    and next_dev_client
                    and next_rev_client
                )
                reset_activity = bool(
                    became_both_present_at_zero
                    or (row["ball"] == requested_role and (should_claim or subtask_changed))
                )
                had_opp_timeout = bool(reset_activity and row["timeout_notified_activity_at"] is not None)
                had_pickup_timeout = bool(should_claim and row["pickup_notified_activity_at"] is not None)
                was_timed_out = had_opp_timeout or had_pickup_timeout
                changed = name_changed or should_claim or subtask_changed or was_timed_out
                if changed:
                    next_claimed_at = now if should_claim else row["ball_claimed_at"]
                    next_subtask = new_subtask if can_edit_subtask else (row["subtask"] or "")
                    next_opp_notif = None if reset_activity else row["timeout_notified_activity_at"]
                    next_opp_msg_id = None if reset_activity else row["timeout_message_id"]
                    next_pickup_notif = None if is_now_claimed else row["pickup_notified_activity_at"]
                    next_pickup_msg_id = None if is_now_claimed else row["pickup_timeout_message_id"]
                    next_tmo_kind = (
                        "opponent_timeout"
                        if next_opp_notif is not None
                        else ("pickup_timeout" if next_pickup_notif is not None else None)
                    )
                    if reset_activity:
                        conn.execute(
                            f"""
                            UPDATE rooms
                            SET {col} = ?, subtask = ?, ball_claimed_turn_seq = ?, ball_claimed_at = ?,
                                ball_activity_at = ?, timeout_notified_activity_at = NULL,
                                pickup_notified_activity_at = ?, pickup_timeout_message_id = ?,
                                timeout_message_id = ?, timeout_kind = ?,
                                updated_at = ?
                            WHERE room_id = ?
                            """,
                            (
                                client_name,
                                next_subtask,
                                next_claimed_seq,
                                next_claimed_at,
                                now,
                                next_pickup_notif,
                                next_pickup_msg_id,
                                next_opp_msg_id,
                                next_tmo_kind,
                                now,
                                room_id,
                            ),
                        )
                    else:
                        conn.execute(
                            f"""
                            UPDATE rooms
                            SET {col} = ?, subtask = ?, ball_claimed_turn_seq = ?, ball_claimed_at = ?,
                                pickup_notified_activity_at = ?, pickup_timeout_message_id = ?,
                                timeout_message_id = ?, timeout_kind = ?,
                                updated_at = ?
                            WHERE room_id = ?
                            """,
                            (
                                client_name,
                                next_subtask,
                                next_claimed_seq,
                                next_claimed_at,
                                next_pickup_notif,
                                next_pickup_msg_id,
                                next_opp_msg_id,
                                next_tmo_kind,
                                now,
                                room_id,
                            ),
                        )
                    if proj_id and (name_changed or should_claim or subtask_changed):
                        if name_changed:
                            conn.execute(
                                f"UPDATE projects SET {col} = ?, last_model_activity_at = ?, updated_at = ? WHERE project_id = ?",
                                (client_name, now, now, proj_id),
                            )
                        else:
                            conn.execute(
                                "UPDATE projects SET last_model_activity_at = ? WHERE project_id = ?",
                                (now, proj_id),
                            )
                    self._record_event(conn, room_id, f"{requested_role}_joined", now, project_id=proj_id)
                elif reset_activity:
                    conn.execute(
                        "UPDATE rooms SET ball_activity_at = ? WHERE room_id = ?",
                        (now, room_id),
                    )

                updated = conn.execute(
                    "SELECT * FROM rooms WHERE room_id = ?", (room_id,)
                ).fetchone()
                assert updated is not None
                view = self._build_room_view(conn, updated, include_turns=True)
                if changed or reset_activity:
                    self._sync_next_timeout_deadline_from_conn(conn)
                conn.execute("COMMIT")
            except Exception:
                if conn.in_transaction:
                    conn.execute("ROLLBACK")
                raise
            finally:
                conn.close()
            if changed or reset_activity:
                self._refresh_deadline_db_sig()
            if changed:
                self._bump_write_gen_and_notify()

        LOGGER.info(
            "room_joined room_id=%s role=%s client=%s ball=%s",
            room_id,
            requested_role,
            client_name,
            view["ball"],
        )
        return {"role": requested_role, "room": view}

    def add_turn(
        self,
        room_id: str,
        payload: dict[str, Any],
        token: str | None = None,
        require_auth: bool = False,
    ) -> dict[str, Any]:
        if require_auth:
            self.verify_token(token)
        actor = normalize_role(payload.get("actor"), "actor")

        default_action = "review" if actor == "developer" else "return"
        action = str(payload.get("action") or default_action).strip()
        allowed = DEVELOPER_ACTIONS if actor == "developer" else REVIEWER_ACTIONS
        if action not in allowed:
            raise ValidationError(
                f"invalid action {action!r} for {actor}; expected one of {sorted(allowed)}"
            )

        summary_primary = _clean_required_line(
            payload.get("summary_primary"),
            "summary_primary",
            MAX_SUMMARY_CHARS,
        )
        summary_next = _clean_required_line(
            payload.get("summary_next"),
            "summary_next",
            MAX_SUMMARY_CHARS,
        )
        details = _clean_optional_text(
            payload.get("details"),
            "details",
            MAX_DETAILS_CHARS,
        )
        explicit_client = _clean_optional_text(
            payload.get("client_name"),
            "client_name",
            MAX_CLIENT_CHARS,
        )
        request_id = _clean_request_id(payload.get("request_id"))
        raw_expected_seq = payload.get("expected_turn_seq")
        if raw_expected_seq is None:
            raise ValidationError("expected_turn_seq is required")
        if not _is_strict_non_negative_int(raw_expected_seq):
            raise ValidationError("expected_turn_seq must be a non-negative integer")
        raw_seen_op_id = payload.get("seen_operator_msg_id")
        if raw_seen_op_id is not None and not _is_strict_non_negative_int(raw_seen_op_id):
            raise ValidationError("seen_operator_msg_id must be a non-negative integer")
        seen_op_id = int(raw_seen_op_id) if raw_seen_op_id is not None else 0

        has_subtask = "subtask" in payload and payload.get("subtask") is not None
        cleaned_subtask = ""
        if has_subtask:
            cleaned_subtask = _clean_optional_text(payload.get("subtask"), "subtask", MAX_SUBTASK_CHARS)
            if cleaned_subtask:
                cleaned_subtask = " ".join(cleaned_subtask.split())

        expected_proj_id = payload.get("project_id")
        if expected_proj_id is not None:
            if not isinstance(expected_proj_id, str) or not expected_proj_id.strip():
                raise ValidationError("project_id must be a non-empty string")
            expected_proj_id = expected_proj_id.strip()

        (
            parsed_outcomes_edit,
            parsed_steps_edit,
            parsed_step_updates_edit,
            empty_roadmap_edit,
            has_roadmap_edit,
        ) = _parse_roadmap_edit_inputs(payload)

        has_map_edit = has_roadmap_edit or any(
            k in payload and payload.get(k) is not None
            for k in (
                "goal",
                "goal_spec",
                "artifacts",
                "done_items",
                "remaining_items",
                "deferred_items",
                "current_stage",
                "final_review",
            )
        )
        has_verified_keys = (
            "verified_artifact_keys" in payload and payload.get("verified_artifact_keys") is not None
        )
        raw_exp_state_ver = payload.get("expected_state_version")
        exp_state_ver: int | None = None
        if raw_exp_state_ver is not None:
            if not _is_strict_non_negative_int(raw_exp_state_ver):
                raise ValidationError("expected_state_version must be a non-negative integer")
            exp_state_ver = int(raw_exp_state_ver)
        if has_map_edit:
            if actor != "developer" or action == "done":
                raise ValidationError("only author can update project map on review/ask_operator turns")
            if exp_state_ver is None:
                raise ValidationError("expected_state_version is required when updating project map")
        if has_verified_keys:
            if actor != "reviewer":
                raise ValidationError("only reviewer can pass verified_artifact_keys")
            if exp_state_ver is None:
                raise ValidationError(
                    "expected_state_version is required when passing verified_artifact_keys"
                )

        cleaned_goal_edit: str | None = (
            _clean_required_line(payload["goal"], "goal", MAX_GOAL_CHARS)
            if "goal" in payload and payload.get("goal") is not None
            else None
        )
        cleaned_goal_spec_edit: str | None = (
            _clean_goal_spec(payload["goal_spec"])
            if "goal_spec" in payload and payload.get("goal_spec") is not None
            else None
        )
        parsed_artifacts_edit: list[dict[str, Any]] | None = (
            _parse_artifacts_input(payload["artifacts"])
            if "artifacts" in payload and payload.get("artifacts") is not None
            else None
        )
        cleaned_verified_keys: list[str] | None = (
            _clean_verified_artifact_keys(payload["verified_artifact_keys"])
            if has_verified_keys
            else None
        )
        has_done_edit = "done_items" in payload and payload.get("done_items") is not None
        raw_done_edit = payload.get("done_items") if has_done_edit else None
        has_rem_edit = "remaining_items" in payload and payload.get("remaining_items") is not None
        raw_rem_edit = payload.get("remaining_items") if has_rem_edit else None
        has_def_edit = "deferred_items" in payload and payload.get("deferred_items") is not None
        raw_def_edit = payload.get("deferred_items") if has_def_edit else None
        cleaned_stage_edit: str | None = None
        if "current_stage" in payload and payload.get("current_stage") is not None:
            cleaned_stage_edit = " ".join(
                _clean_optional_text(payload.get("current_stage"), "current_stage", MAX_SUBTASK_CHARS).split()
            )
        final_rev_edit: bool | None = None
        if "final_review" in payload and payload.get("final_review") is not None:
            if not isinstance(payload["final_review"], bool):
                raise ValidationError("final_review must be a boolean")
            final_rev_edit = payload["final_review"]

        base_commit, head_commit, reviewed_commit, verification = _parse_turn_version_fields(
            payload,
            actor=actor,
        )
        turn_options, turn_recommendation = _parse_turn_question_fields(
            payload,
            action=action,
        )
        parsed_findings_edit: list[dict[str, Any]] | None = (
            _parse_findings_patch(payload["findings"])
            if "findings" in payload and payload.get("findings") is not None
            else None
        )

        hash_input: dict[str, Any] = {
            "actor": actor,
            "action": action,
            "summary_primary": summary_primary,
            "summary_next": summary_next,
            "details": details,
        }
        if base_commit:
            hash_input["base_commit"] = base_commit
        if head_commit:
            hash_input["head_commit"] = head_commit
        if reviewed_commit:
            hash_input["reviewed_commit"] = reviewed_commit
        if verification:
            hash_input["verification"] = verification
        if turn_options:
            hash_input["options"] = turn_options
        if turn_recommendation:
            hash_input["recommendation"] = turn_recommendation
        if parsed_findings_edit is not None:
            hash_input["findings"] = parsed_findings_edit
        if has_subtask:
            hash_input["subtask"] = cleaned_subtask
        if has_map_edit:
            map_hash_obj: dict[str, Any] = {
                "expected_state_version": exp_state_ver,
                "done_items": _normalize_legacy_list_for_hash(
                    has_done_edit,
                    raw_done_edit,
                    lambda v: _clean_map_items(v, "done_items", allow_empty=True),
                ),
                "remaining_items": _normalize_legacy_list_for_hash(
                    has_rem_edit,
                    raw_rem_edit,
                    lambda v: _clean_map_items(v, "remaining_items", allow_empty=True),
                ),
                "deferred_items": _normalize_legacy_list_for_hash(
                    has_def_edit,
                    raw_def_edit,
                    _clean_deferred_items,
                ),
                "current_stage": cleaned_stage_edit,
                "final_review": final_rev_edit,
            }
            if cleaned_goal_edit is not None:
                map_hash_obj["goal"] = cleaned_goal_edit
            if cleaned_goal_spec_edit is not None:
                map_hash_obj["goal_spec"] = cleaned_goal_spec_edit
            if parsed_artifacts_edit is not None:
                map_hash_obj["artifacts"] = parsed_artifacts_edit
            if parsed_outcomes_edit is not None:
                map_hash_obj["outcomes"] = parsed_outcomes_edit
            if parsed_steps_edit is not None:
                map_hash_obj["steps"] = parsed_steps_edit
            if parsed_step_updates_edit is not None:
                map_hash_obj["step_updates"] = parsed_step_updates_edit
            if empty_roadmap_edit:
                map_hash_obj["empty_roadmap"] = True
            hash_input["map_edit"] = map_hash_obj
        legacy_no_ver_p_hash: str | None = None
        if cleaned_verified_keys is not None:
            hash_input["verified_edit"] = {
                "expected_state_version": exp_state_ver,
                "verified_artifact_keys": cleaned_verified_keys,
            }
        elif exp_state_ver is not None and not has_map_edit:
            legacy_no_ver_p_hash = _payload_digest(hash_input)
            hash_input["expected_state_version"] = exp_state_ver
        p_hash = _payload_digest(hash_input)

        if action == "done":
            ball_after = "done"
        elif action == "ask_operator":
            ball_after = own_pause_ball(actor)
        elif actor == "developer":
            ball_after = "reviewer"
        else:
            ball_after = "developer"

        now = self._clock()
        with self._cond:
            conn = self._connect()
            try:
                conn.execute("BEGIN IMMEDIATE")
                room_row = conn.execute(
                    "SELECT * FROM rooms WHERE room_id = ?", (room_id,)
                ).fetchone()
                if room_row is None:
                    raise NotFoundError(f"room not found: {room_id}")

                room_proj_id: str | None = room_row["project_id"]
                if expected_proj_id is not None and room_proj_id != expected_proj_id:
                    raise ConflictError(
                        "room_project_mismatch",
                        f"room {room_id!r} does not belong to project {expected_proj_id!r}",
                    )
                if (has_map_edit or has_verified_keys or exp_state_ver is not None) and not room_proj_id:
                    raise ValidationError("project map and artifact fields can only be updated on a project review room")

                # 1. Idempotency check BEFORE checking current ball ownership; must match payload AND original expected_turn_seq.
                existing_turn = conn.execute(
                    "SELECT * FROM turns WHERE room_id = ? AND actor = ? AND request_id = ?",
                    (room_id, actor, request_id),
                ).fetchone()
                if existing_turn is not None:
                    prior_expected_seq = int(existing_turn["seq"]) - 1
                    accepted_turn_hashes = {p_hash}
                    if legacy_no_ver_p_hash is not None:
                        accepted_turn_hashes.add(legacy_no_ver_p_hash)
                    if existing_turn["payload_hash"] not in accepted_turn_hashes or prior_expected_seq != int(raw_expected_seq):
                        raise ConflictError(
                            "idempotency_key_mismatch",
                            (
                                "request_id was already used with a different turn payload or turn sequence "
                                f"(existing room_id={room_id}, turn_seq={existing_turn['seq']})"
                            ),
                        )
                    view = self._build_room_view(conn, room_row, include_turns=True)
                    turn_dict = self._turn_row_to_dict(existing_turn, include_details=True)
                    res_replay: dict[str, Any] = {"turn": turn_dict, "room": view, "replayed": True}
                    if room_proj_id:
                        pr_rep = conn.execute(
                            "SELECT * FROM projects WHERE project_id = ?",
                            (room_proj_id,),
                        ).fetchone()
                        if pr_rep is not None:
                            res_replay["project"] = self._build_project_view(conn, pr_rep, include_details=True)
                    conn.execute("COMMIT")
                    return res_replay

                # 2. Verify expected_turn_seq so a stale client cannot answer or close a newer turn.
                current_turn_count = int(room_row["turn_count"])
                role_flag = "author" if actor == "developer" else "reviewer"
                if current_turn_count != raw_expected_seq:
                    raise ConflictError(
                        "turn_seq_mismatch",
                        (
                            f"expected turn_seq {raw_expected_seq}, current room turn_count is {current_turn_count}; "
                            f"run 'status {room_id} --role {role_flag}' to refresh"
                        ),
                    )

                # 3. Verify ball ownership, including strict role-scoped operator pause.
                current_ball = room_row["ball"]
                if current_ball == "done":
                    raise ConflictError("room_closed", "review room is already completed")
                if current_ball == "operator_dev" and actor != "developer":
                    raise ConflictError(
                        "paused_for_operator",
                        "room is paused waiting for operator answer in author chat",
                    )
                if current_ball == "operator_rev" and actor != "reviewer":
                    raise ConflictError(
                        "paused_for_operator",
                        "room is paused waiting for operator answer in reviewer chat",
                    )
                if current_ball == "developer" and actor != "developer":
                    raise ConflictError("not_your_turn", "ball is currently with author")
                if current_ball == "reviewer" and actor != "reviewer":
                    raise ConflictError("not_your_turn", "ball is currently with reviewer")

                proj_row: sqlite3.Row | None = None
                if room_proj_id:
                    proj_row = conn.execute(
                        "SELECT * FROM projects WHERE project_id = ?",
                        (room_proj_id,),
                    ).fetchone()
                    if proj_row is not None and (has_map_edit or has_verified_keys or exp_state_ver is not None):
                        if proj_row["status"] == "completed":
                            raise ConflictError("project_closed", "project is already completed")
                        if exp_state_ver is not None and int(proj_row["state_version"]) != exp_state_ver:
                            raise ConflictError(
                                "project_version_mismatch",
                                (
                                    f"expected project state_version {exp_state_ver}, "
                                    f"current is {proj_row['state_version']}"
                                ),
                            )

                # 4. Prevent closing the room while an unread human operator message exists (project-wide in projects).
                if action == "done":
                    if room_proj_id:
                        latest_op_row = conn.execute(
                            """
                            SELECT COALESCE(MAX(message_id), 0) AS m
                            FROM operator_messages
                            WHERE (project_id = ? OR room_id = ?)
                              AND COALESCE(message_kind, 'operator') = 'operator'
                            """,
                            (room_proj_id, room_id),
                        ).fetchone()
                        target_label = f"/p/{room_proj_id}"
                    else:
                        latest_op_row = conn.execute(
                            """
                            SELECT COALESCE(MAX(message_id), 0) AS m
                            FROM operator_messages
                            WHERE room_id = ? AND COALESCE(message_kind, 'operator') = 'operator'
                            """,
                            (room_id,),
                        ).fetchone()
                        target_label = room_id
                    latest_op_id = int(latest_op_row["m"]) if latest_op_row is not None else 0
                    if latest_op_id > seen_op_id:
                        raise ConflictError(
                            "unread_operator_message",
                            (
                                f"operator posted message #{latest_op_id} in {target_label}; "
                                f"read 'status {target_label}' and pass --seen-operator-msg {latest_op_id} "
                                f"(seen_operator_msg_id={latest_op_id}) before closing"
                            ),
                        )

                role_col = "developer_client" if actor == "developer" else "reviewer_client"
                stored_client = room_row[role_col]
                client_name = (
                    " ".join(explicit_client.split())
                    if explicit_client
                    else (stored_client or ("Author" if actor == "developer" else "Reviewer"))
                )

                next_is_final = bool(room_row["is_final_review"])
                next_map_snap_json: str | None = room_row["map_snapshot_json"]
                cur_artifacts: list[dict[str, Any]] = (
                    _load_stored_artifacts(proj_row["artifacts_json"])
                    if proj_row is not None
                    else []
                )
                reviewer_ver_changed = False
                next_seq = current_turn_count + 1
                cur_findings = _load_stored_findings(room_row["findings_json"])
                next_findings, _, bound_finding_keys = _apply_findings_patch(
                    cur_findings,
                    parsed_findings_edit,
                    actor=actor,
                    turn_seq=next_seq,
                    is_turn_commit=True,
                    pending_progress_seq=current_turn_count,
                    eff_head_commit=head_commit,
                    eff_reviewed_commit=reviewed_commit,
                    now=now,
                )
                if proj_row is not None and actor == "reviewer":
                    cur_outcomes_rev = _load_stored_outcomes(proj_row["outcomes_json"])
                    cur_steps_rev = _load_stored_steps(proj_row["steps_json"])
                    cur_done_rev = [str(x) for x in _safe_json_list(proj_row["done_items_json"])]
                    rem_for_rev = [str(x) for x in _safe_json_list(proj_row["remaining_items_json"])]
                    cur_def_rev = [
                        {"item": str(d.get("item", "")), "reason": str(d.get("reason", ""))}
                        for d in _safe_json_list(proj_row["deferred_items_json"])
                        if isinstance(d, dict)
                    ]
                    is_final_rev_done = bool(action == "done" and next_is_final)
                    if is_final_rev_done:
                        _ensure_project_ready_for_closure(
                            outcomes=cur_outcomes_rev,
                            steps=cur_steps_rev,
                            artifacts=cur_artifacts,
                            done_items=cur_done_rev,
                            remaining_items=rem_for_rev,
                            deferred_items=cur_def_rev,
                            context="approve final project review",
                        )
                    if cleaned_verified_keys is not None or is_final_rev_done:
                        cur_artifacts, reviewer_ver_changed = _apply_reviewer_artifact_verification(
                            cur_artifacts,
                            cleaned_verified_keys,
                            promote_all_ready=is_final_rev_done,
                            now=now,
                        )
                        if reviewer_ver_changed:
                            next_map_snap_json = json.dumps(
                                _build_map_snapshot_dict(
                                    goal=str(proj_row["goal"] or ""),
                                    goal_spec=str(proj_row["goal_spec"] or ""),
                                    current_stage=str(proj_row["current_stage"] or ""),
                                    done_items=cur_done_rev,
                                    remaining_items=rem_for_rev,
                                    deferred_items=cur_def_rev,
                                    artifacts=cur_artifacts,
                                    outcomes=cur_outcomes_rev,
                                    steps=cur_steps_rev,
                                ),
                                ensure_ascii=False,
                                separators=(",", ":"),
                            )
                if actor == "reviewer":
                    prior_ver_rows = (
                        conn.execute(
                            """
                            SELECT seq, actor, base_commit, head_commit, reviewed_commit, verification
                            FROM turns
                            WHERE room_id = ? AND seq <= ?
                            ORDER BY seq ASC
                            """,
                            (room_id, current_turn_count),
                        ).fetchall()
                        if current_turn_count > 0
                        else []
                    )
                    prior_vb = _compute_version_binding_from_turns(prior_ver_rows)
                    _ensure_reviewer_commit_matches_head(
                        room_id=room_id,
                        action=action,
                        room_head_commit=str(prior_vb["head_commit"] or ""),
                        prior_reviewed_commit=str(prior_vb["reviewed_commit"] or ""),
                        turn_reviewed_commit=reviewed_commit,
                        verifying_finding_keys=bound_finding_keys,
                        verifying_artifact_keys=cleaned_verified_keys,
                    )
                if action == "done":
                    _ensure_no_unresolved_blocking_findings(
                        next_findings,
                        actor=actor,
                        room_id=room_id,
                    )
                next_findings_json = json.dumps(
                    next_findings, ensure_ascii=False, separators=(",", ":")
                )

                if proj_row is not None and has_map_edit:
                    cur_done = [str(x) for x in _safe_json_list(proj_row["done_items_json"])]
                    cur_rem = [str(x) for x in _safe_json_list(proj_row["remaining_items_json"])]
                    cur_def = [
                        {"item": str(d.get("item", "")), "reason": str(d.get("reason", ""))}
                        for d in _safe_json_list(proj_row["deferred_items_json"])
                        if isinstance(d, dict)
                    ]
                    cur_outcomes = _load_stored_outcomes(proj_row["outcomes_json"])
                    cur_steps = _load_stored_steps(proj_row["steps_json"])
                    was_map_empty_turn = (
                        not cur_outcomes
                        and not cur_steps
                        and not cur_done
                        and not cur_rem
                        and not cur_def
                    )
                    prev_artifacts_snap = list(cur_artifacts)
                    eff_goal = (
                        cleaned_goal_edit
                        if cleaned_goal_edit is not None
                        else str(proj_row["goal"] or "")
                    )
                    eff_goal_spec = (
                        cleaned_goal_spec_edit
                        if cleaned_goal_spec_edit is not None
                        else str(proj_row["goal_spec"] or "")
                    )
                    if parsed_artifacts_edit is not None:
                        cur_artifacts, _ = _apply_author_artifacts_update(
                            cur_artifacts, parsed_artifacts_edit, now
                        )
                    eff_outcomes, eff_steps, eff_done, eff_rem, eff_def = _resolve_project_roadmap_mutation(
                        cur_outcomes=cur_outcomes,
                        cur_steps=cur_steps,
                        cur_artifacts=prev_artifacts_snap,
                        eff_artifacts=cur_artifacts,
                        cur_done=cur_done,
                        cur_rem=cur_rem,
                        cur_def=cur_def,
                        outcomes_in=parsed_outcomes_edit,
                        steps_in=parsed_steps_edit,
                        step_updates_in=parsed_step_updates_edit,
                        empty_roadmap=empty_roadmap_edit,
                        raw_done_in=raw_done_edit,
                        has_done_in=has_done_edit,
                        raw_rem_in=raw_rem_edit,
                        has_rem_in=has_rem_edit,
                        raw_def_in=raw_def_edit,
                        has_def_in=has_def_edit,
                        now=now,
                    )
                    prev_p_stage = str(proj_row["current_stage"] or "")
                    eff_stage = _resolve_roadmap_stage(
                        explicit_stage=cleaned_stage_edit,
                        fallback_subtask=(
                            cleaned_subtask
                            if (has_subtask and (not eff_steps or not prev_p_stage))
                            else None
                        ),
                        prev_stage=prev_p_stage,
                        cur_outcomes=cur_outcomes,
                        cur_steps=cur_steps,
                        cur_artifacts=prev_artifacts_snap,
                        cur_rem=cur_rem,
                        eff_outcomes=eff_outcomes,
                        eff_steps=eff_steps,
                        eff_artifacts=cur_artifacts,
                        eff_rem=eff_rem,
                        empty_roadmap=empty_roadmap_edit,
                    )
                    if final_rev_edit is not None:
                        next_is_final = final_rev_edit
                    touched_turn_map = (
                        bool(eff_outcomes)
                        or empty_roadmap_edit
                        or has_done_edit
                        or has_rem_edit
                        or has_def_edit
                    )
                    if was_map_empty_turn:
                        if touched_turn_map and not eff_rem:
                            raise ValidationError(
                                "initial project plan must include at least one item in remaining_items "
                                "(or at least one planned/in_progress roadmap step)"
                            )
                    elif not eff_outcomes and not eff_done and not eff_rem and not eff_def:
                        raise ValidationError("project map cannot have empty done_items and remaining_items")
                    if next_is_final:
                        _ensure_project_ready_for_closure(
                            outcomes=eff_outcomes,
                            steps=eff_steps,
                            artifacts=cur_artifacts,
                            done_items=eff_done,
                            remaining_items=eff_rem,
                            deferred_items=eff_def,
                            context="set final_review=True",
                        )
                    next_map_snap_json = json.dumps(
                        _build_map_snapshot_dict(
                            goal=eff_goal,
                            goal_spec=eff_goal_spec,
                            current_stage=eff_stage,
                            done_items=eff_done,
                            remaining_items=eff_rem,
                            deferred_items=eff_def,
                            artifacts=cur_artifacts,
                            outcomes=eff_outcomes,
                            steps=eff_steps,
                        ),
                        ensure_ascii=False,
                        separators=(",", ":"),
                    )
                    conn.execute(
                        """
                        UPDATE projects
                        SET goal = ?, goal_spec = ?, current_stage = ?,
                            done_items_json = ?, remaining_items_json = ?, deferred_items_json = ?,
                            artifacts_json = ?, outcomes_json = ?, steps_json = ?,
                            state_version = state_version + 1, updated_at = ?
                        WHERE project_id = ?
                        """,
                        (
                            eff_goal,
                            eff_goal_spec,
                            eff_stage,
                            json.dumps(eff_done, ensure_ascii=False, separators=(",", ":")),
                            json.dumps(eff_rem, ensure_ascii=False, separators=(",", ":")),
                            json.dumps(eff_def, ensure_ascii=False, separators=(",", ":")),
                            json.dumps(cur_artifacts, ensure_ascii=False, separators=(",", ":")),
                            json.dumps(eff_outcomes, ensure_ascii=False, separators=(",", ":")),
                            json.dumps(eff_steps, ensure_ascii=False, separators=(",", ":")),
                            now,
                            room_proj_id,
                        ),
                    )
                    proj_row = conn.execute(
                        "SELECT * FROM projects WHERE project_id = ?",
                        (room_proj_id,),
                    ).fetchone()

                conn.execute(
                    """
                    INSERT INTO turns (
                        room_id, seq, actor, client_name, action, ball_after,
                        summary_primary, summary_next, details,
                        base_commit, head_commit, reviewed_commit, verification,
                        options_json, recommendation,
                        request_id, payload_hash, created_at
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                    """,
                    (
                        room_id,
                        next_seq,
                        actor,
                        client_name,
                        action,
                        ball_after,
                        summary_primary,
                        summary_next,
                        details,
                        base_commit,
                        head_commit,
                        reviewed_commit,
                        verification,
                        json.dumps(turn_options, ensure_ascii=False, separators=(",", ":")),
                        turn_recommendation,
                        request_id,
                        p_hash,
                        now,
                    ),
                )

                next_subtask = cleaned_subtask if has_subtask else (room_row["subtask"] or "")
                if not stored_client or (explicit_client and stored_client != client_name):
                    conn.execute(
                        f"""
                        UPDATE rooms
                        SET {role_col} = ?, subtask = ?, ball = ?, turn_count = ?,
                            is_final_review = ?, map_snapshot_json = ?, findings_json = ?,
                            ball_claimed_turn_seq = NULL, ball_claimed_at = NULL,
                            ball_activity_at = ?, timeout_notified_activity_at = NULL,
                            pickup_notified_activity_at = NULL, pickup_timeout_message_id = NULL,
                            timeout_message_id = NULL, timeout_kind = NULL,
                            updated_at = ?, ball_updated_at = ?
                        WHERE room_id = ?
                        """,
                        (
                            client_name,
                            next_subtask,
                            ball_after,
                            next_seq,
                            1 if next_is_final else 0,
                            next_map_snap_json,
                            next_findings_json,
                            now,
                            now,
                            now,
                            room_id,
                        ),
                    )
                else:
                    conn.execute(
                        """
                        UPDATE rooms
                        SET subtask = ?, ball = ?, turn_count = ?,
                            is_final_review = ?, map_snapshot_json = ?, findings_json = ?,
                            ball_claimed_turn_seq = NULL, ball_claimed_at = NULL,
                            ball_activity_at = ?, timeout_notified_activity_at = NULL,
                            pickup_notified_activity_at = NULL, pickup_timeout_message_id = NULL,
                            timeout_message_id = NULL, timeout_kind = NULL,
                            updated_at = ?, ball_updated_at = ?
                        WHERE room_id = ?
                        """,
                        (
                            next_subtask,
                            ball_after,
                            next_seq,
                            1 if next_is_final else 0,
                            next_map_snap_json,
                            next_findings_json,
                            now,
                            now,
                            now,
                            room_id,
                        ),
                    )

                ev_type = f"turn_{action}"
                if room_proj_id and proj_row is not None:
                    if not proj_row[role_col] or (explicit_client and proj_row[role_col] != client_name):
                        conn.execute(
                            f"UPDATE projects SET {role_col} = ? WHERE project_id = ?",
                            (client_name, room_proj_id),
                        )
                    if action == "done":
                        is_paused_now = bool(proj_row["operator_paused"])
                        completes_proj = bool(
                            actor == "reviewer"
                            and next_is_final
                            and not is_paused_now
                        )
                        art_json_str = json.dumps(
                            cur_artifacts, ensure_ascii=False, separators=(",", ":")
                        )
                        if completes_proj:
                            conn.execute(
                                """
                                UPDATE projects
                                SET active_room_id = NULL, status = 'completed', completed_by = 'reviewer',
                                    completion_summary = ?, current_stage = '',
                                    artifacts_json = ?, operator_paused = 0, pause_reason = '', paused_at = NULL,
                                    dev_work_state = 'waiting_pickup', dev_state_updated_at = ?, dev_wait_after_op_msg_id = 0,
                                    last_model_activity_at = ?,
                                    state_version = state_version + 1, updated_at = ?, completed_at = ?
                                WHERE project_id = ?
                                """,
                                (summary_primary, art_json_str, now, now, now, now, room_proj_id),
                            )
                            ev_type = "project_approved"
                        else:
                            conn.execute(
                                """
                                UPDATE projects
                                SET active_room_id = CASE WHEN active_room_id = ? THEN NULL ELSE active_room_id END,
                                    artifacts_json = ?,
                                    dev_work_state = 'waiting_pickup', dev_state_updated_at = ?, dev_wait_after_op_msg_id = 0,
                                    last_model_activity_at = ?,
                                    state_version = state_version + 1, updated_at = ?
                                WHERE project_id = ?
                                """,
                                (room_id, art_json_str, now, now, now, room_proj_id),
                            )
                    elif reviewer_ver_changed:
                        conn.execute(
                            """
                            UPDATE projects
                            SET artifacts_json = ?, last_model_activity_at = ?, state_version = state_version + 1, updated_at = ?
                            WHERE project_id = ?
                            """,
                            (
                                json.dumps(cur_artifacts, ensure_ascii=False, separators=(",", ":")),
                                now,
                                now,
                                room_proj_id,
                            ),
                        )
                    else:
                        conn.execute(
                            "UPDATE projects SET last_model_activity_at = ? WHERE project_id = ?",
                            (now, room_proj_id),
                        )

                self._record_event(
                    conn,
                    room_id,
                    ev_type,
                    now,
                    turn_seq=next_seq,
                    project_id=room_proj_id,
                )
                updated_room = conn.execute(
                    "SELECT * FROM rooms WHERE room_id = ?", (room_id,)
                ).fetchone()
                inserted_turn = conn.execute(
                    "SELECT * FROM turns WHERE room_id = ? AND seq = ?",
                    (room_id, next_seq),
                ).fetchone()
                assert updated_room is not None and inserted_turn is not None
                view = self._build_room_view(conn, updated_room, include_turns=True)
                turn_dict = self._turn_row_to_dict(inserted_turn, include_details=True)
                proj_view_out: dict[str, Any] | None = None
                if room_proj_id:
                    pr_after = conn.execute(
                        "SELECT * FROM projects WHERE project_id = ?",
                        (room_proj_id,),
                    ).fetchone()
                    if pr_after is not None:
                        proj_view_out = self._build_project_view(conn, pr_after, include_details=True)
                self._sync_next_timeout_deadline_from_conn(conn)
                conn.execute("COMMIT")
            except Exception:
                if conn.in_transaction:
                    conn.execute("ROLLBACK")
                raise
            finally:
                conn.close()
            self._refresh_deadline_db_sig()
            self._bump_write_gen_and_notify()

        LOGGER.info(
            "turn_added room_id=%s project_id=%s seq=%d actor=%s action=%s ball=%s",
            room_id,
            room_proj_id,
            turn_dict["seq"],
            actor,
            action,
            ball_after,
        )
        out: dict[str, Any] = {"turn": turn_dict, "room": view, "replayed": False}
        if proj_view_out is not None:
            out["project"] = proj_view_out
        return out

    def update_progress(
        self,
        room_id: str,
        payload: dict[str, Any],
        token: str | None = None,
        require_auth: bool = False,
    ) -> dict[str, Any]:
        """Claim active work on a specific turn_count and/or update the shared subtask without passing the ball."""
        if require_auth:
            self.verify_token(token)
        actor = normalize_role(payload.get("actor"), "actor")
        raw_expected_seq = payload.get("expected_turn_seq")
        if raw_expected_seq is None:
            raise ValidationError("expected_turn_seq is required")
        if not _is_strict_non_negative_int(raw_expected_seq):
            raise ValidationError("expected_turn_seq must be a non-negative integer")
        expected_seq = int(raw_expected_seq)

        raw_claim = payload.get("claim", True)
        if not isinstance(raw_claim, bool):
            raise ValidationError("claim must be a boolean")

        has_subtask = "subtask" in payload and payload.get("subtask") is not None
        cleaned_subtask = ""
        if has_subtask:
            cleaned_subtask = _clean_optional_text(payload.get("subtask"), "subtask", MAX_SUBTASK_CHARS)
            if cleaned_subtask:
                cleaned_subtask = " ".join(cleaned_subtask.split())

        explicit_client = _clean_optional_text(
            payload.get("client_name"),
            "client_name",
            MAX_CLIENT_CHARS,
        )
        if explicit_client:
            explicit_client = " ".join(explicit_client.split())

        expected_proj_id = payload.get("project_id")
        if expected_proj_id is not None:
            if not isinstance(expected_proj_id, str) or not expected_proj_id.strip():
                raise ValidationError("project_id must be a non-empty string")
            expected_proj_id = expected_proj_id.strip()

        (
            parsed_outcomes_edit,
            parsed_steps_edit,
            parsed_step_updates_edit,
            empty_roadmap_edit,
            has_roadmap_edit,
        ) = _parse_roadmap_edit_inputs(payload)

        has_map_edit = has_roadmap_edit or any(
            k in payload and payload.get(k) is not None
            for k in (
                "goal",
                "goal_spec",
                "artifacts",
                "done_items",
                "remaining_items",
                "deferred_items",
                "current_stage",
                "final_review",
            )
        )
        raw_exp_state_ver = payload.get("expected_state_version")
        exp_state_ver: int | None = None
        if raw_exp_state_ver is not None:
            if not _is_strict_non_negative_int(raw_exp_state_ver):
                raise ValidationError("expected_state_version must be a non-negative integer")
            exp_state_ver = int(raw_exp_state_ver)
        if has_map_edit:
            if actor != "developer":
                raise ValidationError("only author can update project map")
            if exp_state_ver is None:
                raise ValidationError("expected_state_version is required when updating project map")

        cleaned_goal_edit: str | None = (
            _clean_required_line(payload["goal"], "goal", MAX_GOAL_CHARS)
            if "goal" in payload and payload.get("goal") is not None
            else None
        )
        cleaned_goal_spec_edit: str | None = (
            _clean_goal_spec(payload["goal_spec"])
            if "goal_spec" in payload and payload.get("goal_spec") is not None
            else None
        )
        parsed_artifacts_edit: list[dict[str, Any]] | None = (
            _parse_artifacts_input(payload["artifacts"])
            if "artifacts" in payload and payload.get("artifacts") is not None
            else None
        )
        has_done_edit = "done_items" in payload and payload.get("done_items") is not None
        raw_done_edit = payload.get("done_items") if has_done_edit else None
        has_rem_edit = "remaining_items" in payload and payload.get("remaining_items") is not None
        raw_rem_edit = payload.get("remaining_items") if has_rem_edit else None
        has_def_edit = "deferred_items" in payload and payload.get("deferred_items") is not None
        raw_def_edit = payload.get("deferred_items") if has_def_edit else None
        has_stage_edit = "current_stage" in payload and payload.get("current_stage") is not None
        cleaned_stage_edit: str | None = None
        if has_stage_edit:
            cleaned_stage_edit = " ".join(
                _clean_optional_text(payload.get("current_stage"), "current_stage", MAX_SUBTASK_CHARS).split()
            )
        final_rev_edit: bool | None = None
        if "final_review" in payload and payload.get("final_review") is not None:
            if not isinstance(payload["final_review"], bool):
                raise ValidationError("final_review must be a boolean")
            final_rev_edit = payload["final_review"]

        disallowed_prog_ver = [
            k
            for k in ("base_commit", "head_commit", "reviewed_commit", "verification")
            if k in payload and payload.get(k) is not None
        ]
        if disallowed_prog_ver:
            raise ValidationError(
                f"{', '.join(disallowed_prog_ver)} belong on review turns ('send' or 'start'), not 'progress'"
            )
        if payload.get("wait_external") is not None:
            raise ValidationError("wait_external is only valid on a project between reviews")
        parsed_findings_edit: list[dict[str, Any]] | None = (
            _parse_findings_patch(payload["findings"])
            if "findings" in payload and payload.get("findings") is not None
            else None
        )
        req_id = _clean_optional_request_id(payload.get("request_id"))

        now = self._clock()
        role_flag = "author" if actor == "developer" else "reviewer"
        with self._cond:
            conn = self._connect()
            try:
                conn.execute("BEGIN IMMEDIATE")
                room_row = conn.execute(
                    "SELECT * FROM rooms WHERE room_id = ?", (room_id,)
                ).fetchone()
                if room_row is None:
                    raise NotFoundError(f"room not found: {room_id}")

                room_proj_id: str | None = room_row["project_id"]
                if expected_proj_id is not None and room_proj_id != expected_proj_id:
                    raise ConflictError(
                        "room_project_mismatch",
                        f"room {room_id!r} does not belong to project {expected_proj_id!r}",
                    )
                if has_map_edit and not room_proj_id:
                    raise ValidationError("project map and artifact fields can only be updated on a project review room")

                prog_req_hash = ""
                if req_id is not None:
                    prog_req_hash = _payload_digest(
                        {
                            "op": "room_progress",
                            "project_id": room_proj_id,
                            "room_id": room_id,
                            "actor": actor,
                            "expected_turn_seq": expected_seq,
                            "claim": raw_claim,
                            "has_subtask": has_subtask,
                            "subtask": cleaned_subtask,
                            "client_name": explicit_client,
                            "expected_state_version": exp_state_ver,
                            "has_map_edit": has_map_edit,
                            "goal": cleaned_goal_edit,
                            "goal_spec": cleaned_goal_spec_edit,
                            "artifacts": parsed_artifacts_edit,
                            "outcomes": parsed_outcomes_edit,
                            "steps": parsed_steps_edit,
                            "step_updates": parsed_step_updates_edit,
                            "empty_roadmap": empty_roadmap_edit,
                            "done_items": _normalize_legacy_list_for_hash(
                                has_done_edit,
                                raw_done_edit,
                                lambda v: _clean_map_items(v, "done_items", allow_empty=True),
                            ),
                            "remaining_items": _normalize_legacy_list_for_hash(
                                has_rem_edit,
                                raw_rem_edit,
                                lambda v: _clean_map_items(v, "remaining_items", allow_empty=True),
                            ),
                            "deferred_items": _normalize_legacy_list_for_hash(
                                has_def_edit,
                                raw_def_edit,
                                _clean_deferred_items,
                            ),
                            "has_current_stage": has_stage_edit,
                            "current_stage": cleaned_stage_edit,
                            "final_review": final_rev_edit,
                            "findings": parsed_findings_edit,
                        }
                    )
                    prior_prog = conn.execute(
                        "SELECT * FROM progress_requests WHERE request_id = ?",
                        (req_id,),
                    ).fetchone()
                    if prior_prog is not None:
                        if (
                            prior_prog["room_id"] != room_id
                            or prior_prog["project_id"] != room_proj_id
                            or prior_prog["payload_hash"] != prog_req_hash
                        ):
                            loc_parts: list[str] = []
                            if prior_prog["project_id"]:
                                loc_parts.append(f"existing project_id={prior_prog['project_id']}")
                            if prior_prog["room_id"]:
                                loc_parts.append(f"existing room_id={prior_prog['room_id']}")
                            loc_suffix = f" ({', '.join(loc_parts)})" if loc_parts else ""
                            raise ConflictError(
                                "idempotency_key_mismatch",
                                f"request_id was already used with different progress parameters{loc_suffix}",
                            )
                        view_rep = self._build_room_view(conn, room_row, include_turns=True)
                        out_rep: dict[str, Any] = {
                            "room": view_rep,
                            "changed": bool(prior_prog["changed"]),
                            "replayed": True,
                        }
                        if room_proj_id:
                            pr_rep = conn.execute(
                                "SELECT * FROM projects WHERE project_id = ?",
                                (room_proj_id,),
                            ).fetchone()
                            if pr_rep is not None:
                                out_rep["project"] = self._build_project_view(
                                    conn, pr_rep, include_details=True
                                )
                        conn.execute("COMMIT")
                        return out_rep

                current_ball = room_row["ball"]
                if current_ball == "done":
                    raise ConflictError("room_closed", "review room is already completed")

                current_turn_count = int(room_row["turn_count"])
                if current_turn_count != expected_seq:
                    raise ConflictError(
                        "turn_seq_mismatch",
                        (
                            f"expected turn_seq {expected_seq}, current room turn_count is {current_turn_count}; "
                            f"run 'status {room_id} --role {role_flag}' to refresh"
                        ),
                    )

                if current_ball == "operator_dev" and actor != "developer":
                    raise ConflictError(
                        "paused_for_operator",
                        "room is paused waiting for operator answer in author chat",
                    )
                if current_ball == "operator_rev" and actor != "reviewer":
                    raise ConflictError(
                        "paused_for_operator",
                        "room is paused waiting for operator answer in reviewer chat",
                    )
                if current_ball == "developer" and actor != "developer":
                    raise ConflictError("not_your_turn", "ball is currently with author")
                if current_ball == "reviewer" and actor != "reviewer":
                    raise ConflictError("not_your_turn", "ball is currently with reviewer")

                proj_row: sqlite3.Row | None = None
                if room_proj_id:
                    proj_row = conn.execute(
                        "SELECT * FROM projects WHERE project_id = ?",
                        (room_proj_id,),
                    ).fetchone()
                    if proj_row is not None and has_map_edit:
                        if proj_row["status"] == "completed":
                            raise ConflictError("project_closed", "project is already completed")
                        if int(proj_row["state_version"]) != exp_state_ver:
                            raise ConflictError(
                                "project_version_mismatch",
                                (
                                    f"expected project state_version {exp_state_ver}, "
                                    f"current is {proj_row['state_version']}"
                                ),
                            )

                role_col = "developer_client" if actor == "developer" else "reviewer_client"
                stored_client = room_row[role_col]
                next_client = explicit_client if explicit_client else stored_client

                cur_claimed_seq = room_row["ball_claimed_turn_seq"]
                should_claim = bool(
                    raw_claim
                    and current_ball == actor
                    and (cur_claimed_seq is None or int(cur_claimed_seq) != current_turn_count)
                )
                next_claimed_seq = current_turn_count if should_claim else cur_claimed_seq
                next_claimed_at = now if should_claim else room_row["ball_claimed_at"]
                next_subtask = cleaned_subtask if has_subtask else (room_row["subtask"] or "")

                next_is_final = bool(room_row["is_final_review"])
                next_map_snap_json: str | None = room_row["map_snapshot_json"]
                map_changed = False
                if proj_row is not None and has_map_edit:
                    cur_done = [str(x) for x in _safe_json_list(proj_row["done_items_json"])]
                    cur_rem = [str(x) for x in _safe_json_list(proj_row["remaining_items_json"])]
                    cur_def = [
                        {"item": str(d.get("item", "")), "reason": str(d.get("reason", ""))}
                        for d in _safe_json_list(proj_row["deferred_items_json"])
                        if isinstance(d, dict)
                    ]
                    cur_artifacts = _load_stored_artifacts(proj_row["artifacts_json"])
                    cur_outcomes = _load_stored_outcomes(proj_row["outcomes_json"])
                    cur_steps = _load_stored_steps(proj_row["steps_json"])
                    was_map_empty_prog = (
                        not cur_outcomes
                        and not cur_steps
                        and not cur_done
                        and not cur_rem
                        and not cur_def
                    )
                    eff_goal = (
                        cleaned_goal_edit
                        if cleaned_goal_edit is not None
                        else str(proj_row["goal"] or "")
                    )
                    eff_goal_spec = (
                        cleaned_goal_spec_edit
                        if cleaned_goal_spec_edit is not None
                        else str(proj_row["goal_spec"] or "")
                    )
                    eff_artifacts = cur_artifacts
                    if parsed_artifacts_edit is not None:
                        eff_artifacts, _ = _apply_author_artifacts_update(
                            cur_artifacts, parsed_artifacts_edit, now
                        )
                    eff_outcomes, eff_steps, eff_done, eff_rem, eff_def = _resolve_project_roadmap_mutation(
                        cur_outcomes=cur_outcomes,
                        cur_steps=cur_steps,
                        cur_artifacts=cur_artifacts,
                        eff_artifacts=eff_artifacts,
                        cur_done=cur_done,
                        cur_rem=cur_rem,
                        cur_def=cur_def,
                        outcomes_in=parsed_outcomes_edit,
                        steps_in=parsed_steps_edit,
                        step_updates_in=parsed_step_updates_edit,
                        empty_roadmap=empty_roadmap_edit,
                        raw_done_in=raw_done_edit,
                        has_done_in=has_done_edit,
                        raw_rem_in=raw_rem_edit,
                        has_rem_in=has_rem_edit,
                        raw_def_in=raw_def_edit,
                        has_def_in=has_def_edit,
                        now=now,
                    )
                    eff_stage = _resolve_roadmap_stage(
                        explicit_stage=cleaned_stage_edit,
                        fallback_subtask=None,
                        prev_stage=str(proj_row["current_stage"] or ""),
                        cur_outcomes=cur_outcomes,
                        cur_steps=cur_steps,
                        cur_artifacts=cur_artifacts,
                        cur_rem=cur_rem,
                        eff_outcomes=eff_outcomes,
                        eff_steps=eff_steps,
                        eff_artifacts=eff_artifacts,
                        eff_rem=eff_rem,
                        empty_roadmap=empty_roadmap_edit,
                    )
                    if final_rev_edit is not None:
                        next_is_final = final_rev_edit
                    touched_prog_map = (
                        bool(eff_outcomes)
                        or empty_roadmap_edit
                        or has_done_edit
                        or has_rem_edit
                        or has_def_edit
                    )
                    if was_map_empty_prog:
                        if touched_prog_map and not eff_rem:
                            raise ValidationError(
                                "initial project plan must include at least one item in remaining_items "
                                "(or at least one planned/in_progress roadmap step)"
                            )
                    elif not eff_outcomes and not eff_done and not eff_rem and not eff_def:
                        raise ValidationError("project map cannot have empty done_items and remaining_items")
                    if next_is_final:
                        _ensure_project_ready_for_closure(
                            outcomes=eff_outcomes,
                            steps=eff_steps,
                            artifacts=eff_artifacts,
                            done_items=eff_done,
                            remaining_items=eff_rem,
                            deferred_items=eff_def,
                            context="set final_review=True",
                        )
                    next_map_snap_json = json.dumps(
                        _build_map_snapshot_dict(
                            goal=eff_goal,
                            goal_spec=eff_goal_spec,
                            current_stage=eff_stage,
                            done_items=eff_done,
                            remaining_items=eff_rem,
                            deferred_items=eff_def,
                            artifacts=eff_artifacts,
                            outcomes=eff_outcomes,
                            steps=eff_steps,
                        ),
                        ensure_ascii=False,
                        separators=(",", ":"),
                    )
                    conn.execute(
                        """
                        UPDATE projects
                        SET goal = ?, goal_spec = ?, current_stage = ?,
                            done_items_json = ?, remaining_items_json = ?, deferred_items_json = ?,
                            artifacts_json = ?, outcomes_json = ?, steps_json = ?,
                            state_version = state_version + 1, updated_at = ?
                        WHERE project_id = ?
                        """,
                        (
                            eff_goal,
                            eff_goal_spec,
                            eff_stage,
                            json.dumps(eff_done, ensure_ascii=False, separators=(",", ":")),
                            json.dumps(eff_rem, ensure_ascii=False, separators=(",", ":")),
                            json.dumps(eff_def, ensure_ascii=False, separators=(",", ":")),
                            json.dumps(eff_artifacts, ensure_ascii=False, separators=(",", ":")),
                            json.dumps(eff_outcomes, ensure_ascii=False, separators=(",", ":")),
                            json.dumps(eff_steps, ensure_ascii=False, separators=(",", ":")),
                            now,
                            room_proj_id,
                        ),
                    )
                    map_changed = True

                cur_findings = _load_stored_findings(room_row["findings_json"])
                next_findings = cur_findings
                findings_changed = False
                if parsed_findings_edit is not None:
                    next_findings, findings_changed, _ = _apply_findings_patch(
                        cur_findings,
                        parsed_findings_edit,
                        actor=actor,
                        turn_seq=current_turn_count,
                        is_turn_commit=False,
                        now=now,
                    )
                next_findings_json = json.dumps(
                    next_findings, ensure_ascii=False, separators=(",", ":")
                )

                name_changed = bool(explicit_client and next_client != stored_client)
                subtask_changed = bool(has_subtask and next_subtask != (room_row["subtask"] or ""))
                is_now_claimed = next_claimed_seq is not None and int(next_claimed_seq) == current_turn_count
                did_real_work = (
                    should_claim
                    or subtask_changed
                    or map_changed
                    or findings_changed
                    or is_now_claimed
                    or current_turn_count == 0
                )
                had_opp_timeout = bool(did_real_work and room_row["timeout_notified_activity_at"] is not None)
                had_pickup_timeout = bool(is_now_claimed and room_row["pickup_notified_activity_at"] is not None)
                was_timed_out = had_opp_timeout or had_pickup_timeout
                changed = (
                    should_claim
                    or name_changed
                    or subtask_changed
                    or was_timed_out
                    or map_changed
                    or findings_changed
                )

                emitted_event = False
                if changed:
                    next_act_at = now if did_real_work else room_row["ball_activity_at"]
                    next_opp_notif = None if did_real_work else room_row["timeout_notified_activity_at"]
                    next_opp_msg_id = None if did_real_work else room_row["timeout_message_id"]
                    next_pickup_notif = None if is_now_claimed else room_row["pickup_notified_activity_at"]
                    next_pickup_msg_id = None if is_now_claimed else room_row["pickup_timeout_message_id"]
                    next_tmo_kind = (
                        "opponent_timeout"
                        if next_opp_notif is not None
                        else ("pickup_timeout" if next_pickup_notif is not None else None)
                    )
                    conn.execute(
                        f"""
                        UPDATE rooms
                        SET {role_col} = ?, subtask = ?, is_final_review = ?, map_snapshot_json = ?,
                            findings_json = ?,
                            ball_claimed_turn_seq = ?, ball_claimed_at = ?,
                            ball_activity_at = ?, timeout_notified_activity_at = ?,
                            pickup_notified_activity_at = ?, pickup_timeout_message_id = ?,
                            timeout_message_id = ?, timeout_kind = ?,
                            updated_at = ?
                        WHERE room_id = ?
                        """,
                        (
                            next_client,
                            next_subtask,
                            1 if next_is_final else 0,
                            next_map_snap_json,
                            next_findings_json,
                            next_claimed_seq,
                            next_claimed_at,
                            next_act_at,
                            next_opp_notif,
                            next_pickup_notif,
                            next_pickup_msg_id,
                            next_opp_msg_id,
                            next_tmo_kind,
                            now,
                            room_id,
                        ),
                    )
                    if room_proj_id:
                        if name_changed:
                            conn.execute(
                                f"UPDATE projects SET {role_col} = ?, last_model_activity_at = ? WHERE project_id = ?",
                                (next_client, now, room_proj_id),
                            )
                        elif should_claim or did_real_work:
                            conn.execute(
                                "UPDATE projects SET last_model_activity_at = ? WHERE project_id = ?",
                                (now, room_proj_id),
                            )
                    ev_type = (
                        "ball_claimed"
                        if (
                            should_claim
                            and not subtask_changed
                            and not was_timed_out
                            and not map_changed
                            and not findings_changed
                        )
                        else "progress_updated"
                    )
                    self._record_event(
                        conn,
                        room_id,
                        ev_type,
                        now,
                        turn_seq=current_turn_count,
                        project_id=room_proj_id,
                    )
                    emitted_event = True
                elif did_real_work:
                    prev_ball_act = room_row["ball_activity_at"]
                    conn.execute(
                        "UPDATE rooms SET ball_activity_at = ? WHERE room_id = ?",
                        (now, room_id),
                    )
                    if room_proj_id:
                        conn.execute(
                            "UPDATE projects SET last_model_activity_at = ? WHERE project_id = ?",
                            (now, room_proj_id),
                        )
                    if prev_ball_act is None or float(prev_ball_act) != now:
                        self._record_event(
                            conn,
                            room_id,
                            "progress_updated",
                            now,
                            turn_seq=current_turn_count,
                            project_id=room_proj_id,
                        )
                        emitted_event = True

                if req_id is not None:
                    conn.execute(
                        """
                        INSERT INTO progress_requests (
                            request_id, project_id, room_id, actor, payload_hash, changed, created_at
                        ) VALUES (?, ?, ?, ?, ?, ?, ?)
                        """,
                        (req_id, room_proj_id, room_id, actor, prog_req_hash, 1 if changed else 0, now),
                    )
                updated_room = conn.execute(
                    "SELECT * FROM rooms WHERE room_id = ?", (room_id,)
                ).fetchone()
                assert updated_room is not None
                view = self._build_room_view(conn, updated_room, include_turns=True)
                proj_view_out: dict[str, Any] | None = None
                if room_proj_id:
                    pr_after = conn.execute(
                        "SELECT * FROM projects WHERE project_id = ?",
                        (room_proj_id,),
                    ).fetchone()
                    if pr_after is not None:
                        proj_view_out = self._build_project_view(conn, pr_after, include_details=True)
                self._sync_next_timeout_deadline_from_conn(conn)
                conn.execute("COMMIT")
            except Exception:
                if conn.in_transaction:
                    conn.execute("ROLLBACK")
                raise
            finally:
                conn.close()
            self._refresh_deadline_db_sig()
            if emitted_event:
                self._bump_write_gen_and_notify()

        LOGGER.info(
            "progress_updated room_id=%s actor=%s seq=%d work_state=%s subtask=%r",
            room_id,
            actor,
            expected_seq,
            view["work_state"],
            view["subtask"],
        )
        out_res: dict[str, Any] = {"room": view, "changed": changed, "replayed": False}
        if proj_view_out is not None:
            out_res["project"] = proj_view_out
        return out_res

    def add_operator_message(
        self,
        room_id: str,
        payload: dict[str, Any],
        token: str | None = None,
        require_auth: bool = False,
    ) -> dict[str, Any]:
        """Record a shared message from the human operator visible to both models in the room."""
        if require_auth:
            self.verify_read_token(token)
        text = _clean_optional_text(payload.get("text"), "text", MAX_OPERATOR_MSG_CHARS)
        if not text:
            raise ValidationError("text must not be empty")
        author_name = _clean_required_line(
            payload.get("author_name") or "Оператор",
            "author_name",
            MAX_CLIENT_CHARS,
        )
        raw_target = payload.get("target_role")
        explicit_target_norm: str | None = None
        if raw_target is not None:
            explicit_target_norm = resolve_operator_message_target(
                text="",
                explicit_target=raw_target,
                developer_client="",
                reviewer_client="",
            )
        request_id = _clean_request_id(payload.get("request_id"))
        p_hash = _payload_digest(
            {
                "v": 2,
                "author_name": author_name,
                "explicit_target": explicit_target_norm,
                "text": text,
            }
        )
        legacy_2f6_hash = _payload_digest({"author_name": author_name, "text": text})

        now = self._clock()
        with self._cond:
            conn = self._connect()
            try:
                conn.execute("BEGIN IMMEDIATE")
                room_row = conn.execute(
                    "SELECT * FROM rooms WHERE room_id = ?", (room_id,)
                ).fetchone()
                if room_row is None:
                    raise NotFoundError(f"room not found: {room_id}")

                room_proj_id: str | None = room_row["project_id"]
                if room_proj_id:
                    existing = conn.execute(
                        "SELECT * FROM operator_messages WHERE project_id = ? AND request_id = ?",
                        (room_proj_id, request_id),
                    ).fetchone()
                else:
                    existing = conn.execute(
                        "SELECT * FROM operator_messages WHERE room_id = ? AND project_id IS NULL AND request_id = ?",
                        (room_id, request_id),
                    ).fetchone()
                if existing is not None:
                    stored_hash = existing["payload_hash"]
                    stored_target = existing["target_role"]
                    legacy_f83_hash = _payload_digest(
                        {
                            "author_name": author_name,
                            "target_role": stored_target,
                            "text": text,
                        }
                    )
                    accepted_hashes = {p_hash}
                    if explicit_target_norm is None:
                        accepted_hashes.add(legacy_2f6_hash)
                        accepted_hashes.add(legacy_f83_hash)
                    elif explicit_target_norm == stored_target:
                        accepted_hashes.add(legacy_f83_hash)

                    if stored_hash not in accepted_hashes:
                        raise ConflictError(
                            "idempotency_key_mismatch",
                            (
                                "request_id was already used with a different operator message "
                                f"(existing room_id={room_id}, message_id={existing['message_id']})"
                            ),
                        )
                    view = self._build_room_view(conn, room_row, include_turns=True)
                    msg_dict = self._operator_msg_row_to_dict(existing)
                    out_rep: dict[str, Any] = {"message": msg_dict, "room": view, "replayed": True}
                    if room_proj_id:
                        pr_r = conn.execute(
                            "SELECT * FROM projects WHERE project_id = ?",
                            (room_proj_id,),
                        ).fetchone()
                        if pr_r is not None:
                            out_rep["project"] = self._build_project_view(conn, pr_r, include_details=True)
                    conn.execute("COMMIT")
                    return out_rep

                if room_row["ball"] == "done":
                    raise ConflictError("room_closed", "review room is already completed")

                target_role = resolve_operator_message_target(
                    text=text,
                    explicit_target=explicit_target_norm,
                    developer_client=room_row["developer_client"],
                    reviewer_client=room_row["reviewer_client"],
                )

                after_seq = int(room_row["turn_count"])
                after_rev_num = int(room_row["review_number"] or 0) if room_proj_id else 0
                cur = conn.execute(
                    """
                    INSERT INTO operator_messages (
                        room_id, project_id, after_turn_seq, after_review_number,
                        author_name, target_role, text, request_id, payload_hash, created_at
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                    """,
                    (
                        room_id,
                        room_proj_id,
                        after_seq,
                        after_rev_num,
                        author_name,
                        target_role,
                        text,
                        request_id,
                        p_hash,
                        now,
                    ),
                )
                msg_id = int(cur.lastrowid)
                self._record_event(conn, room_id, "operator_message", now, project_id=room_proj_id)
                updated_room = conn.execute(
                    "SELECT * FROM rooms WHERE room_id = ?", (room_id,)
                ).fetchone()
                inserted_msg = conn.execute(
                    "SELECT * FROM operator_messages WHERE message_id = ?", (msg_id,)
                ).fetchone()
                assert updated_room is not None and inserted_msg is not None
                view = self._build_room_view(conn, updated_room, include_turns=True)
                msg_dict = self._operator_msg_row_to_dict(inserted_msg)
                proj_view_msg: dict[str, Any] | None = None
                if room_proj_id:
                    pr_m = conn.execute(
                        "SELECT * FROM projects WHERE project_id = ?",
                        (room_proj_id,),
                    ).fetchone()
                    if pr_m is not None:
                        proj_view_msg = self._build_project_view(conn, pr_m, include_details=True)
                self._sync_next_timeout_deadline_from_conn(conn)
                conn.execute("COMMIT")
            except Exception:
                if conn.in_transaction:
                    conn.execute("ROLLBACK")
                raise
            finally:
                conn.close()
            self._refresh_deadline_db_sig()
            self._bump_write_gen_and_notify()

        LOGGER.info(
            "operator_message_added room_id=%s message_id=%d after_turn_seq=%d",
            room_id,
            msg_dict["id"],
            msg_dict["after_turn_seq"],
        )
        out_msg: dict[str, Any] = {"message": msg_dict, "room": view, "replayed": False}
        if proj_view_msg is not None:
            out_msg["project"] = proj_view_msg
        return out_msg

    def create_project(
        self,
        payload: dict[str, Any],
        token: str | None = None,
        require_auth: bool = False,
    ) -> dict[str, Any]:
        """Create a multi-review project with an explicit roadmap (`goal`, `done_items`, `remaining_items`)."""
        if require_auth:
            self.verify_token(token)
        raw_created_by = payload.get("created_by")
        is_operator_created = False
        if raw_created_by is not None:
            if not isinstance(raw_created_by, str) or raw_created_by.strip() not in (
                "operator",
                "author",
                "developer",
            ):
                raise ValidationError("created_by must be 'operator' or 'author'")
            is_operator_created = raw_created_by.strip() == "operator"

        title = _clean_required_line(payload.get("title"), "title", MAX_TITLE_CHARS)
        goal = _clean_required_line(payload.get("goal"), "goal", MAX_GOAL_CHARS)
        goal_spec = _clean_goal_spec(payload.get("goal_spec"))
        has_init_artifacts = "artifacts" in payload and payload.get("artifacts") is not None
        parsed_init_artifacts = (
            _parse_artifacts_input(payload.get("artifacts"))
            if has_init_artifacts
            else []
        )
        (
            parsed_init_outcomes,
            parsed_init_steps,
            parsed_init_step_updates,
            init_empty_roadmap,
            has_init_roadmap,
        ) = _parse_roadmap_edit_inputs(payload)

        has_init_done = payload.get("done_items") is not None
        has_init_rem = payload.get("remaining_items") is not None
        has_init_def = payload.get("deferred_items") is not None

        raw_final_rev = payload.get("final_review", False)
        if not isinstance(raw_final_rev, bool):
            raise ValidationError("final_review must be a boolean")

        now = self._clock()
        init_artifacts, _ = _apply_author_artifacts_update([], parsed_init_artifacts, now)
        init_outcomes, init_steps, done_items, remaining_items, deferred_items = (
            _resolve_project_roadmap_mutation(
                cur_outcomes=[],
                cur_steps=[],
                cur_artifacts=[],
                eff_artifacts=init_artifacts,
                cur_done=[],
                cur_rem=[],
                cur_def=[],
                outcomes_in=parsed_init_outcomes,
                steps_in=parsed_init_steps,
                step_updates_in=parsed_init_step_updates,
                empty_roadmap=init_empty_roadmap,
                raw_done_in=payload.get("done_items"),
                has_done_in=has_init_done,
                raw_rem_in=payload.get("remaining_items"),
                has_rem_in=has_init_rem,
                raw_def_in=payload.get("deferred_items"),
                has_def_in=has_init_def,
                now=now,
                is_create=True,
                require_rem_list_when_legacy_create=not (is_operator_created or has_init_roadmap),
            )
        )

        initial_turn = payload.get("initial_turn")
        if is_operator_created:
            if initial_turn is not None:
                raise ValidationError("operator-created project cannot include initial_turn")
            if raw_final_rev:
                raise ValidationError("operator-created project cannot start with final_review=True")
            if init_outcomes and not remaining_items:
                raise ValidationError(
                    "initial project roadmap must include at least one planned or in_progress step"
                )
            if not init_outcomes and (done_items or deferred_items) and not remaining_items:
                raise ValidationError(
                    "initial project plan must include at least one item in remaining_items"
                )
        else:
            if initial_turn is None and not remaining_items:
                raise ValidationError(
                    "remaining_items (or at least one planned/in_progress roadmap step) is required when starting a project"
                )
            if not init_outcomes and not done_items and not remaining_items and not deferred_items:
                raise ValidationError("project map must contain at least one item")
            if raw_final_rev:
                _ensure_project_ready_for_closure(
                    outcomes=init_outcomes,
                    steps=init_steps,
                    artifacts=init_artifacts,
                    done_items=done_items,
                    remaining_items=remaining_items,
                    deferred_items=deferred_items,
                    context="open final_review",
                )

        raw_init_subtask = _clean_optional_text(
            payload.get("subtask"),
            "subtask",
            MAX_SUBTASK_CHARS,
        )
        cleaned_init_subtask = " ".join(raw_init_subtask.split()) if raw_init_subtask else ""
        cleaned_rev_title = _clean_optional_text(
            payload.get("review_title"),
            "review_title",
            MAX_TITLE_CHARS,
        )
        raw_stage = _clean_optional_text(
            payload.get("current_stage")
            if init_steps
            else (payload.get("current_stage") or payload.get("subtask")),
            "current_stage",
            MAX_SUBTASK_CHARS,
        )
        current_stage = (
            " ".join(raw_stage.split())
            if raw_stage
            else (
                _default_stage_from_steps(init_outcomes, init_steps, init_artifacts)
                if init_steps
                else (remaining_items[0] if remaining_items else "")
            )
        )
        if is_operator_created:
            raw_dev_client = _clean_optional_text(
                payload.get("developer_client"),
                "developer_client",
                MAX_CLIENT_CHARS,
            )
            developer_client = " ".join(raw_dev_client.split()) if raw_dev_client else ""
        else:
            developer_client = _clean_required_line(
                payload.get("developer_client") or "Author",
                "developer_client",
                MAX_CLIENT_CHARS,
            )
        reviewer_client = _clean_optional_text(
            payload.get("reviewer_client"),
            "reviewer_client",
            MAX_CLIENT_CHARS,
        )
        if reviewer_client:
            reviewer_client = " ".join(reviewer_client.split())

        initial_message = _clean_optional_text(
            payload.get("initial_message"),
            "initial_message",
            MAX_OPERATOR_MSG_CHARS,
        )
        raw_init_msg_target = payload.get("initial_message_target")
        explicit_init_msg_target: str | None = None
        if raw_init_msg_target is not None:
            explicit_init_msg_target = resolve_operator_message_target(
                text="",
                explicit_target=raw_init_msg_target,
                developer_client="",
                reviewer_client="",
            )
        init_msg_author = (
            _clean_required_line(
                payload.get("initial_message_author") or "Оператор",
                "initial_message_author",
                MAX_CLIENT_CHARS,
            )
            if initial_message
            else "Оператор"
        )

        explicit_pid = payload.get("project_id")
        if explicit_pid is not None:
            if not isinstance(explicit_pid, str) or not ROOM_ID_RE.match(explicit_pid.strip()):
                raise ValidationError("project_id must match [A-Za-z0-9._-]{2,64}")
            explicit_pid = explicit_pid.strip()

        explicit_rid = payload.get("room_id")
        if explicit_rid is not None:
            if not isinstance(explicit_rid, str) or not ROOM_ID_RE.match(explicit_rid.strip()):
                raise ValidationError("room_id must match [A-Za-z0-9._-]{2,64}")
            explicit_rid = explicit_rid.strip()

        create_req_id = _clean_optional_request_id(payload.get("request_id"))
        if initial_turn is None:
            _reject_version_or_findings_without_turn(
                payload, context="create_project without initial_turn"
            )
        parsed_initial: tuple[str, str, str, str, str, str, str, str] | None = None
        parsed_init_findings: list[dict[str, Any]] | None = None
        if initial_turn is not None:
            if not isinstance(initial_turn, dict):
                raise ValidationError("initial_turn must be an object")
            act = str(initial_turn.get("action") or "review").strip()
            if act not in ("review", "ask_operator"):
                raise ValidationError("initial project review action must be 'review' or 'ask_operator'")
            s_primary = _clean_required_line(
                initial_turn.get("summary_primary"),
                "summary_primary",
                MAX_SUMMARY_CHARS,
            )
            s_next = _clean_required_line(
                initial_turn.get("summary_next"),
                "summary_next",
                MAX_SUMMARY_CHARS,
            )
            details = _clean_optional_text(
                initial_turn.get("details"),
                "details",
                MAX_DETAILS_CHARS,
            )
            init_base_c, init_head_c, _, init_verif = _parse_turn_version_fields(
                initial_turn,
                actor="developer",
                fallback_obj=payload,
            )
            init_opts_p, init_rec_p = _parse_turn_question_fields(
                initial_turn,
                action=act,
                fallback_obj=payload,
            )
            parsed_init_findings = _extract_initial_findings_patch(payload, initial_turn)
            init_req_id = _clean_optional_request_id(initial_turn.get("request_id"))
            if create_req_id is None and init_req_id is not None:
                create_req_id = init_req_id
            parsed_initial = (
                act,
                s_primary,
                s_next,
                details,
                init_req_id or create_req_id or f"init-{uuid.uuid4().hex}",
                init_base_c,
                init_head_c,
                init_verif,
                init_opts_p,
                init_rec_p,
            )

        init_proj_turn_hash_obj: dict[str, Any] | None = None
        if parsed_initial is not None:
            init_proj_turn_hash_obj = {
                "action": parsed_initial[0],
                "summary_primary": parsed_initial[1],
                "summary_next": parsed_initial[2],
                "details": parsed_initial[3],
            }
            if parsed_initial[5]:
                init_proj_turn_hash_obj["base_commit"] = parsed_initial[5]
            if parsed_initial[6]:
                init_proj_turn_hash_obj["head_commit"] = parsed_initial[6]
            if parsed_initial[7]:
                init_proj_turn_hash_obj["verification"] = parsed_initial[7]
            if parsed_initial[8]:
                init_proj_turn_hash_obj["options"] = parsed_initial[8]
            if parsed_initial[9]:
                init_proj_turn_hash_obj["recommendation"] = parsed_initial[9]
            if parsed_init_findings is not None:
                init_proj_turn_hash_obj["findings"] = parsed_init_findings

        create_hash_fields: dict[str, Any] = {
            "op": "create_project",
            "project_id": explicit_pid,
            "room_id": explicit_rid,
            "title": title,
            "review_title": cleaned_rev_title or "",
            "goal": goal,
            "current_stage": current_stage,
            "subtask": cleaned_init_subtask,
            "developer_client": developer_client,
            "reviewer_client": reviewer_client,
            "done_items": done_items,
            "remaining_items": remaining_items,
            "deferred_items": deferred_items,
            "final_review": raw_final_rev,
            "initial_turn": init_proj_turn_hash_obj,
        }
        if is_operator_created:
            create_hash_fields["created_by"] = "operator"
        if goal_spec:
            create_hash_fields["goal_spec"] = goal_spec
        if has_init_artifacts:
            create_hash_fields["artifacts"] = parsed_init_artifacts
        if has_init_roadmap:
            create_hash_fields["outcomes"] = parsed_init_outcomes
            create_hash_fields["steps"] = parsed_init_steps
        if initial_message:
            create_hash_fields["initial_message"] = initial_message
            create_hash_fields["initial_message_author"] = init_msg_author
            if explicit_init_msg_target is not None:
                create_hash_fields["initial_message_target"] = explicit_init_msg_target
        create_hash = _payload_digest(create_hash_fields)

        init_proj_findings: list[dict[str, Any]] = []
        if parsed_initial is not None and parsed_init_findings is not None:
            init_proj_findings, _, _ = _apply_findings_patch(
                [],
                parsed_init_findings,
                actor="developer",
                turn_seq=1,
                eff_head_commit=parsed_initial[6],
                now=now,
            )
        init_proj_findings_json = json.dumps(
            init_proj_findings, ensure_ascii=False, separators=(",", ":")
        )
        replayed = False
        with self._cond:
            conn = self._connect()
            try:
                conn.execute("BEGIN IMMEDIATE")
                if create_req_id is not None:
                    prior_proj = conn.execute(
                        "SELECT * FROM projects WHERE create_request_id = ?",
                        (create_req_id,),
                    ).fetchone()
                    if prior_proj is not None:
                        if prior_proj["create_payload_hash"] != create_hash:
                            ex_ar = prior_proj["active_room_id"]
                            ar_note = f", active_room_id={ex_ar}" if ex_ar else ""
                            raise ConflictError(
                                "idempotency_key_mismatch",
                                (
                                    "request_id was already used with different project creation parameters "
                                    f"(existing project_id={prior_proj['project_id']}{ar_note})"
                                ),
                            )
                        pview = self._build_project_view(conn, prior_proj, include_details=True)
                        conn.execute("COMMIT")
                        replayed = True
                        return pview

                if explicit_pid is not None:
                    exists_p = conn.execute(
                        "SELECT 1 FROM projects WHERE project_id = ?",
                        (explicit_pid,),
                    ).fetchone()
                    if exists_p is not None:
                        raise ConflictError("project_exists", f"project already exists: {explicit_pid}")
                    project_id = explicit_pid
                else:
                    project_id = self._generate_unique_project_id(conn)

                room_id: str | None = None
                if parsed_initial is not None:
                    if explicit_rid is not None:
                        exists_r = conn.execute(
                            "SELECT 1 FROM rooms WHERE room_id = ?",
                            (explicit_rid,),
                        ).fetchone()
                        if exists_r is not None:
                            raise ConflictError("room_exists", f"room already exists: {explicit_rid}")
                        room_id = explicit_rid
                    else:
                        room_id = self._generate_unique_room_id(conn)

                init_dev_ws = (
                    "waiting_pickup"
                    if (room_id is None and (is_operator_created or not developer_client))
                    else "working"
                )
                init_model_act_at = (
                    None
                    if (room_id is None and is_operator_created and not developer_client)
                    else now
                )

                conn.execute(
                    """
                    INSERT INTO projects (
                        project_id, title, goal, goal_spec, current_stage, developer_client, reviewer_client,
                        status, completed_by, completion_summary,
                        done_items_json, remaining_items_json, deferred_items_json, artifacts_json,
                        outcomes_json, steps_json,
                        dev_work_state, dev_state_updated_at, dev_wait_after_op_msg_id, last_model_activity_at,
                        review_count, active_room_id, state_version, event_seq,
                        create_request_id, create_payload_hash, created_at, updated_at, completed_at
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, 'active', NULL, '', ?, ?, ?, ?, ?, ?, ?, ?, 0, ?, ?, ?, 1, 0, ?, ?, ?, ?, NULL)
                    """,
                    (
                        project_id,
                        title,
                        goal,
                        goal_spec,
                        current_stage,
                        developer_client,
                        reviewer_client,
                        json.dumps(done_items, ensure_ascii=False, separators=(",", ":")),
                        json.dumps(remaining_items, ensure_ascii=False, separators=(",", ":")),
                        json.dumps(deferred_items, ensure_ascii=False, separators=(",", ":")),
                        json.dumps(init_artifacts, ensure_ascii=False, separators=(",", ":")),
                        json.dumps(init_outcomes, ensure_ascii=False, separators=(",", ":")),
                        json.dumps(init_steps, ensure_ascii=False, separators=(",", ":")),
                        init_dev_ws,
                        now,
                        init_model_act_at,
                        1 if room_id is not None else 0,
                        room_id,
                        create_req_id,
                        create_hash if create_req_id is not None else None,
                        now,
                        now,
                    ),
                )

                if parsed_initial is not None and room_id is not None:
                    (
                        act,
                        s_primary,
                        s_next,
                        details,
                        turn_req_id,
                        init_base_c,
                        init_head_c,
                        init_verif,
                        init_opts_p,
                        init_rec_p,
                    ) = parsed_initial
                    initial_ball = "reviewer" if act == "review" else "operator_dev"
                    map_snap_str = json.dumps(
                        _build_map_snapshot_dict(
                            goal=goal,
                            goal_spec=goal_spec,
                            current_stage=current_stage,
                            done_items=done_items,
                            remaining_items=remaining_items,
                            deferred_items=deferred_items,
                            artifacts=init_artifacts,
                            outcomes=init_outcomes,
                            steps=init_steps,
                        ),
                        ensure_ascii=False,
                        separators=(",", ":"),
                    )
                    room_title = cleaned_rev_title or f"{title} · Ревью № 1"
                    eff_init_subtask = cleaned_init_subtask or current_stage
                    conn.execute(
                        """
                        INSERT INTO rooms (
                            room_id, title, subtask, developer_client, reviewer_client,
                            ball, turn_count, ball_claimed_turn_seq, ball_claimed_at,
                            ball_activity_at, timeout_notified_activity_at, pickup_notified_activity_at,
                            timeout_message_id, timeout_kind,
                            project_id, review_number, is_final_review, map_snapshot_json, findings_json,
                            event_seq, create_request_id, create_payload_hash,
                            created_at, updated_at, ball_updated_at
                        ) VALUES (?, ?, ?, ?, ?, ?, 1, NULL, NULL, ?, NULL, NULL, NULL, NULL, ?, 1, ?, ?, ?, 0, NULL, NULL, ?, ?, ?)
                        """,
                        (
                            room_id,
                            room_title,
                            eff_init_subtask,
                            developer_client,
                            reviewer_client,
                            initial_ball,
                            now,
                            project_id,
                            1 if raw_final_rev else 0,
                            map_snap_str,
                            init_proj_findings_json,
                            now,
                            now,
                            now,
                        ),
                    )
                    t_hash_obj: dict[str, Any] = {
                        "actor": "developer",
                        "action": act,
                        "summary_primary": s_primary,
                        "summary_next": s_next,
                        "details": details,
                    }
                    if init_base_c:
                        t_hash_obj["base_commit"] = init_base_c
                    if init_head_c:
                        t_hash_obj["head_commit"] = init_head_c
                    if init_verif:
                        t_hash_obj["verification"] = init_verif
                    if init_opts_p:
                        t_hash_obj["options"] = init_opts_p
                    if init_rec_p:
                        t_hash_obj["recommendation"] = init_rec_p
                    if parsed_init_findings is not None:
                        t_hash_obj["findings"] = parsed_init_findings
                    t_hash = _payload_digest(t_hash_obj)
                    conn.execute(
                        """
                        INSERT INTO turns (
                            room_id, seq, actor, client_name, action, ball_after,
                            summary_primary, summary_next, details,
                            base_commit, head_commit, reviewed_commit, verification,
                            options_json, recommendation,
                            request_id, payload_hash, created_at
                        ) VALUES (?, 1, 'developer', ?, ?, ?, ?, ?, ?, ?, ?, '', ?, ?, ?, ?, ?, ?)
                        """,
                        (
                            room_id,
                            developer_client,
                            act,
                            initial_ball,
                            s_primary,
                            s_next,
                            details,
                            init_base_c,
                            init_head_c,
                            init_verif,
                            json.dumps(init_opts_p, ensure_ascii=False, separators=(",", ":")),
                            init_rec_p,
                            turn_req_id,
                            t_hash,
                            now,
                        ),
                    )
                    if initial_message:
                        init_msg_target = resolve_operator_message_target(
                            text=initial_message,
                            explicit_target=explicit_init_msg_target,
                            developer_client=developer_client,
                            reviewer_client=reviewer_client,
                        )
                        init_msg_req_id = f"init-msg-{uuid.uuid4().hex}"
                        init_msg_hash = _payload_digest(
                            {
                                "v": 2,
                                "author_name": init_msg_author,
                                "explicit_target": explicit_init_msg_target,
                                "text": initial_message,
                            }
                        )
                        conn.execute(
                            """
                            INSERT INTO operator_messages (
                                room_id, project_id, after_turn_seq, after_review_number,
                                author_name, target_role, message_kind, text,
                                request_id, payload_hash, created_at
                            ) VALUES (?, ?, 1, 1, ?, ?, 'operator', ?, ?, ?, ?)
                            """,
                            (
                                room_id,
                                project_id,
                                init_msg_author,
                                init_msg_target,
                                initial_message,
                                init_msg_req_id,
                                init_msg_hash,
                                now,
                            ),
                        )
                    self._record_event(
                        conn,
                        room_id,
                        "review_started",
                        now,
                        turn_seq=1,
                        project_id=project_id,
                    )
                else:
                    if initial_message:
                        init_msg_target = resolve_operator_message_target(
                            text=initial_message,
                            explicit_target=explicit_init_msg_target,
                            developer_client=developer_client,
                            reviewer_client=reviewer_client,
                        )
                        init_msg_req_id = f"init-msg-{uuid.uuid4().hex}"
                        init_msg_hash = _payload_digest(
                            {
                                "v": 2,
                                "author_name": init_msg_author,
                                "explicit_target": explicit_init_msg_target,
                                "text": initial_message,
                            }
                        )
                        conn.execute(
                            """
                            INSERT INTO operator_messages (
                                room_id, project_id, after_turn_seq, after_review_number,
                                author_name, target_role, message_kind, text,
                                request_id, payload_hash, created_at
                            ) VALUES (NULL, ?, 0, 0, ?, ?, 'operator', ?, ?, ?, ?)
                            """,
                            (
                                project_id,
                                init_msg_author,
                                init_msg_target,
                                initial_message,
                                init_msg_req_id,
                                init_msg_hash,
                                now,
                            ),
                        )
                    self._record_event(
                        conn,
                        None,
                        "project_created",
                        now,
                        project_id=project_id,
                    )

                p_row = conn.execute(
                    "SELECT * FROM projects WHERE project_id = ?",
                    (project_id,),
                ).fetchone()
                assert p_row is not None
                pview = self._build_project_view(conn, p_row, include_details=True)
                self._sync_next_timeout_deadline_from_conn(conn)
                conn.execute("COMMIT")
            except Exception:
                if conn.in_transaction:
                    conn.execute("ROLLBACK")
                raise
            finally:
                conn.close()
            if not replayed:
                self._refresh_deadline_db_sig()
                self._bump_write_gen_and_notify()

        LOGGER.info(
            "project_created project_id=%s author=%s phase=%s",
            pview["project_id"],
            developer_client,
            pview["phase"],
        )
        return pview

    def join_project(
        self,
        project_id: str,
        payload: dict[str, Any],
        token: str | None = None,
        require_auth: bool = False,
    ) -> dict[str, Any]:
        """Register participant on a project without bumping `state_version`, optionally claiming active review."""
        if require_auth:
            self.verify_token(token)
        client_name = _clean_required_line(
            payload.get("client_name") or "Reviewer",
            "client_name",
            MAX_CLIENT_CHARS,
        )
        requested_role = payload.get("role")
        if requested_role is not None:
            requested_role = normalize_role(requested_role, "role")
        else:
            requested_role = "reviewer"
        raw_claim = payload.get("claim", True)
        if not isinstance(raw_claim, bool):
            raise ValidationError("claim must be a boolean")
        has_subtask = "subtask" in payload and payload.get("subtask") is not None
        new_subtask = ""
        if has_subtask:
            new_subtask = _clean_optional_text(payload.get("subtask"), "subtask", MAX_SUBTASK_CHARS)
            if new_subtask:
                new_subtask = " ".join(new_subtask.split())

        now = self._clock()
        col = "reviewer_client" if requested_role == "reviewer" else "developer_client"
        with self._cond:
            conn = self._connect()
            try:
                conn.execute("BEGIN IMMEDIATE")
                p_row = conn.execute(
                    "SELECT * FROM projects WHERE project_id = ?",
                    (project_id,),
                ).fetchone()
                if p_row is None:
                    raise NotFoundError(f"project not found: {project_id}")
                if p_row["status"] == "completed":
                    pview_done = self._build_project_view(conn, p_row, include_details=True)
                    conn.execute("COMMIT")
                    return {
                        "role": requested_role,
                        "project": pview_done,
                        "room": pview_done["active_room"],
                    }

                proj_name_changed = p_row[col] != client_name
                active_rid: str | None = p_row["active_room_id"]
                ar_row = (
                    conn.execute("SELECT * FROM rooms WHERE room_id = ?", (active_rid,)).fetchone()
                    if active_rid
                    else None
                )
                if ar_row is not None and ar_row["ball"] == "done":
                    ar_row = None
                    active_rid = None

                room_changed = False
                reset_activity = False
                should_claim = False
                subtask_changed = False
                if ar_row is not None and active_rid is not None:
                    cur_turn = int(ar_row["turn_count"])
                    cur_claimed_seq = ar_row["ball_claimed_turn_seq"]
                    should_claim = bool(
                        raw_claim
                        and ar_row["ball"] == requested_role
                        and (cur_claimed_seq is None or int(cur_claimed_seq) != cur_turn)
                    )
                    next_claimed_seq = cur_turn if should_claim else cur_claimed_seq
                    is_now_claimed = next_claimed_seq is not None and int(next_claimed_seq) == cur_turn
                    can_edit_subtask = has_subtask and ar_row["ball"] in (
                        requested_role,
                        own_pause_ball(requested_role),
                    )
                    subtask_changed = bool(can_edit_subtask and (ar_row["subtask"] or "") != new_subtask)
                    reset_activity = bool(ar_row["ball"] == requested_role and (should_claim or subtask_changed))
                    had_opp_timeout = bool(reset_activity and ar_row["timeout_notified_activity_at"] is not None)
                    had_pickup_timeout = bool(should_claim and ar_row["pickup_notified_activity_at"] is not None)
                    was_timed_out = had_opp_timeout or had_pickup_timeout
                    room_name_changed = ar_row[col] != client_name
                    room_changed = room_name_changed or should_claim or subtask_changed or was_timed_out
                    if room_changed:
                        next_claimed_at = now if should_claim else ar_row["ball_claimed_at"]
                        next_subtask = new_subtask if can_edit_subtask else (ar_row["subtask"] or "")
                        next_opp_notif = None if reset_activity else ar_row["timeout_notified_activity_at"]
                        next_opp_msg_id = None if reset_activity else ar_row["timeout_message_id"]
                        next_pickup_notif = None if is_now_claimed else ar_row["pickup_notified_activity_at"]
                        next_pickup_msg_id = None if is_now_claimed else ar_row["pickup_timeout_message_id"]
                        next_tmo_kind = (
                            "opponent_timeout"
                            if next_opp_notif is not None
                            else ("pickup_timeout" if next_pickup_notif is not None else None)
                        )
                        if reset_activity:
                            conn.execute(
                                f"""
                                UPDATE rooms
                                SET {col} = ?, subtask = ?, ball_claimed_turn_seq = ?, ball_claimed_at = ?,
                                    ball_activity_at = ?, timeout_notified_activity_at = NULL,
                                    pickup_notified_activity_at = ?, pickup_timeout_message_id = ?,
                                    timeout_message_id = ?, timeout_kind = ?,
                                    updated_at = ?
                                WHERE room_id = ?
                                """,
                                (
                                    client_name,
                                    next_subtask,
                                    next_claimed_seq,
                                    next_claimed_at,
                                    now,
                                    next_pickup_notif,
                                    next_pickup_msg_id,
                                    next_opp_msg_id,
                                    next_tmo_kind,
                                    now,
                                    active_rid,
                                ),
                            )
                        else:
                            conn.execute(
                                f"""
                                UPDATE rooms
                                SET {col} = ?, subtask = ?, ball_claimed_turn_seq = ?, ball_claimed_at = ?,
                                    pickup_notified_activity_at = ?, pickup_timeout_message_id = ?,
                                    timeout_message_id = ?, timeout_kind = ?,
                                    updated_at = ?
                                WHERE room_id = ?
                                """,
                                (
                                    client_name,
                                    next_subtask,
                                    next_claimed_seq,
                                    next_claimed_at,
                                    next_pickup_notif,
                                    next_pickup_msg_id,
                                    next_opp_msg_id,
                                    next_tmo_kind,
                                    now,
                                    active_rid,
                                ),
                            )
                    elif reset_activity:
                        conn.execute(
                            "UPDATE rooms SET ball_activity_at = ? WHERE room_id = ?",
                            (now, active_rid),
                        )

                if proj_name_changed:
                    if should_claim or subtask_changed:
                        conn.execute(
                            f"UPDATE projects SET {col} = ?, last_model_activity_at = ?, updated_at = ? WHERE project_id = ?",
                            (client_name, now, now, project_id),
                        )
                    else:
                        conn.execute(
                            f"UPDATE projects SET {col} = ?, updated_at = ? WHERE project_id = ?",
                            (client_name, now, project_id),
                        )
                elif should_claim or subtask_changed:
                    conn.execute(
                        "UPDATE projects SET last_model_activity_at = ? WHERE project_id = ?",
                        (now, project_id),
                    )
                any_changed = proj_name_changed or room_changed
                if any_changed:
                    self._record_event(
                        conn,
                        active_rid,
                        f"{requested_role}_joined",
                        now,
                        project_id=project_id,
                    )

                updated_p = conn.execute(
                    "SELECT * FROM projects WHERE project_id = ?",
                    (project_id,),
                ).fetchone()
                assert updated_p is not None
                pview = self._build_project_view(conn, updated_p, include_details=True)
                if any_changed or reset_activity:
                    self._sync_next_timeout_deadline_from_conn(conn)
                conn.execute("COMMIT")
            except Exception:
                if conn.in_transaction:
                    conn.execute("ROLLBACK")
                raise
            finally:
                conn.close()
            if any_changed or reset_activity:
                self._refresh_deadline_db_sig()
            if any_changed:
                self._bump_write_gen_and_notify()

        return {
            "role": requested_role,
            "project": pview,
            "room": pview["active_room"],
        }

    def start_project_review(
        self,
        project_id: str,
        payload: dict[str, Any],
        token: str | None = None,
        require_auth: bool = False,
    ) -> dict[str, Any]:
        """Atomically open the next review room in a project with its first turn and updated project map."""
        if require_auth:
            self.verify_token(token)
        raw_exp_ver = payload.get("expected_state_version")
        if raw_exp_ver is None:
            raise ValidationError("expected_state_version is required")
        if not _is_strict_non_negative_int(raw_exp_ver):
            raise ValidationError("expected_state_version must be a non-negative integer")
        exp_state_ver = int(raw_exp_ver)

        (
            parsed_outcomes_in,
            parsed_steps_in,
            parsed_step_updates_in,
            empty_roadmap_in,
            has_roadmap_in,
        ) = _parse_roadmap_edit_inputs(payload)

        has_done_rev = payload.get("done_items") is not None
        raw_done_rev = payload.get("done_items") if has_done_rev else None
        has_rem_rev = payload.get("remaining_items") is not None
        raw_rem_rev = payload.get("remaining_items") if has_rem_rev else None
        has_def = "deferred_items" in payload and payload.get("deferred_items") is not None
        raw_def_rev = payload.get("deferred_items") if has_def else None
        goal_in: str | None = (
            _clean_required_line(payload["goal"], "goal", MAX_GOAL_CHARS)
            if "goal" in payload and payload.get("goal") is not None
            else None
        )
        goal_spec_in: str | None = (
            _clean_goal_spec(payload["goal_spec"])
            if "goal_spec" in payload and payload.get("goal_spec") is not None
            else None
        )
        parsed_artifacts_in: list[dict[str, Any]] | None = (
            _parse_artifacts_input(payload["artifacts"])
            if "artifacts" in payload and payload.get("artifacts") is not None
            else None
        )

        raw_final_rev = payload.get("final_review", False)
        if not isinstance(raw_final_rev, bool):
            raise ValidationError("final_review must be a boolean")

        initial_turn = payload.get("initial_turn")
        if not isinstance(initial_turn, dict):
            raise ValidationError("initial_turn with summary_primary and summary_next is required to open a project review")
        act = str(initial_turn.get("action") or "review").strip()
        if act not in ("review", "ask_operator"):
            raise ValidationError("project review initial action must be 'review' or 'ask_operator'")
        s_primary = _clean_required_line(
            initial_turn.get("summary_primary"),
            "summary_primary",
            MAX_SUMMARY_CHARS,
        )
        s_next = _clean_required_line(
            initial_turn.get("summary_next"),
            "summary_next",
            MAX_SUMMARY_CHARS,
        )
        details = _clean_optional_text(
            initial_turn.get("details"),
            "details",
            MAX_DETAILS_CHARS,
        )
        rev_base_c, rev_head_c, _, rev_verif = _parse_turn_version_fields(
            initial_turn,
            actor="developer",
            fallback_obj=payload,
        )
        rev_opts, rev_rec = _parse_turn_question_fields(
            initial_turn,
            action=act,
            fallback_obj=payload,
        )
        parsed_rev_findings = _extract_initial_findings_patch(payload, initial_turn)

        explicit_title = _clean_optional_text(payload.get("title"), "title", MAX_TITLE_CHARS)
        raw_subtask = _clean_optional_text(payload.get("subtask"), "subtask", MAX_SUBTASK_CHARS)
        cleaned_subtask = " ".join(raw_subtask.split()) if raw_subtask else ""
        raw_stage = _clean_optional_text(payload.get("current_stage"), "current_stage", MAX_SUBTASK_CHARS)
        cleaned_stage = " ".join(raw_stage.split()) if raw_stage else ""
        explicit_client = _clean_optional_text(
            payload.get("developer_client") or payload.get("client_name"),
            "developer_client",
            MAX_CLIENT_CHARS,
        )
        if explicit_client:
            explicit_client = " ".join(explicit_client.split())

        explicit_rid = payload.get("room_id")
        if explicit_rid is not None:
            if not isinstance(explicit_rid, str) or not ROOM_ID_RE.match(explicit_rid.strip()):
                raise ValidationError("room_id must match [A-Za-z0-9._-]{2,64}")
            explicit_rid = explicit_rid.strip()

        req_id = _clean_request_id(payload.get("request_id") or initial_turn.get("request_id"))
        rev_init_turn_hash: dict[str, Any] = {
            "action": act,
            "summary_primary": s_primary,
            "summary_next": s_next,
            "details": details,
        }
        if rev_base_c:
            rev_init_turn_hash["base_commit"] = rev_base_c
        if rev_head_c:
            rev_init_turn_hash["head_commit"] = rev_head_c
        if rev_verif:
            rev_init_turn_hash["verification"] = rev_verif
        if rev_opts:
            rev_init_turn_hash["options"] = rev_opts
        if rev_rec:
            rev_init_turn_hash["recommendation"] = rev_rec
        if parsed_rev_findings is not None:
            rev_init_turn_hash["findings"] = parsed_rev_findings
        req_hash_fields: dict[str, Any] = {
            "op": "start_project_review",
            "project_id": project_id,
            "expected_state_version": exp_state_ver,
            "room_id": explicit_rid,
            "title": explicit_title or "",
            "subtask": cleaned_subtask,
            "current_stage": cleaned_stage,
            "done_items": _normalize_legacy_list_for_hash(
                has_done_rev,
                raw_done_rev,
                lambda v: _clean_map_items(v, "done_items", allow_empty=True),
            ),
            "remaining_items": _normalize_legacy_list_for_hash(
                has_rem_rev,
                raw_rem_rev,
                lambda v: _clean_map_items(v, "remaining_items", allow_empty=True),
            ),
            "deferred_items": _normalize_legacy_list_for_hash(
                has_def,
                raw_def_rev,
                _clean_deferred_items,
            ),
            "final_review": raw_final_rev,
            "initial_turn": rev_init_turn_hash,
        }
        if goal_in is not None:
            req_hash_fields["goal"] = goal_in
        if goal_spec_in is not None:
            req_hash_fields["goal_spec"] = goal_spec_in
        if parsed_artifacts_in is not None:
            req_hash_fields["artifacts"] = parsed_artifacts_in
        if has_roadmap_in:
            if parsed_outcomes_in is not None:
                req_hash_fields["outcomes"] = parsed_outcomes_in
            if parsed_steps_in is not None:
                req_hash_fields["steps"] = parsed_steps_in
            if parsed_step_updates_in is not None:
                req_hash_fields["step_updates"] = parsed_step_updates_in
            if empty_roadmap_in:
                req_hash_fields["empty_roadmap"] = True
        req_hash = _payload_digest(req_hash_fields)

        now = self._clock()
        init_rev_findings: list[dict[str, Any]] = []
        if parsed_rev_findings is not None:
            init_rev_findings, _, _ = _apply_findings_patch(
                [],
                parsed_rev_findings,
                actor="developer",
                turn_seq=1,
                eff_head_commit=rev_head_c,
                now=now,
            )
        init_rev_findings_json = json.dumps(
            init_rev_findings, ensure_ascii=False, separators=(",", ":")
        )
        replayed = False
        with self._cond:
            conn = self._connect()
            try:
                conn.execute("BEGIN IMMEDIATE")
                p_row = conn.execute(
                    "SELECT * FROM projects WHERE project_id = ?",
                    (project_id,),
                ).fetchone()
                if p_row is None:
                    raise NotFoundError(f"project not found: {project_id}")

                # 1. Idempotency check BEFORE status / active_room / state_version checks!
                prior_room = conn.execute(
                    "SELECT * FROM rooms WHERE create_request_id = ?",
                    (req_id,),
                ).fetchone()
                if prior_room is not None:
                    if prior_room["project_id"] != project_id or prior_room["create_payload_hash"] != req_hash:
                        raise ConflictError(
                            "idempotency_key_mismatch",
                            (
                                "request_id was already used with different project review parameters "
                                f"(existing project_id={prior_room['project_id']}, room_id={prior_room['room_id']})"
                            ),
                        )
                    pview_rep = self._build_project_view(conn, p_row, include_details=True)
                    rview_rep = self._build_room_view(conn, prior_room, include_turns=True)
                    conn.execute("COMMIT")
                    replayed = True
                    return {"project": pview_rep, "room": rview_rep, "replayed": True}

                if p_row["status"] == "completed":
                    raise ConflictError("project_closed", "project is already completed")

                cur_active_rid = p_row["active_room_id"]
                if cur_active_rid:
                    ar_check = conn.execute(
                        "SELECT ball FROM rooms WHERE room_id = ?",
                        (cur_active_rid,),
                    ).fetchone()
                    if ar_check is not None and ar_check["ball"] != "done":
                        raise ConflictError(
                            "active_review_in_progress",
                            f"review room {cur_active_rid!r} is still open in project {project_id!r}",
                        )

                if bool(p_row["operator_paused"]):
                    raise ConflictError(
                        "project_paused",
                        (
                            f"project /p/{project_id} is paused at checkpoint; "
                            "save checkpoint state via 'progress' if needed and wait on 'listen' until resumed"
                        ),
                    )

                if int(p_row["state_version"]) != exp_state_ver:
                    raise ConflictError(
                        "project_version_mismatch",
                        (
                            f"expected project state_version {exp_state_ver}, "
                            f"current is {p_row['state_version']}"
                        ),
                    )

                cur_done_before = [str(x) for x in _safe_json_list(p_row["done_items_json"])]
                cur_rem_before = [str(x) for x in _safe_json_list(p_row["remaining_items_json"])]
                cur_def_before = [
                    {"item": str(d.get("item", "")), "reason": str(d.get("reason", ""))}
                    for d in _safe_json_list(p_row["deferred_items_json"])
                    if isinstance(d, dict)
                ]
                cur_outcomes_before = _load_stored_outcomes(p_row["outcomes_json"])
                cur_steps_before = _load_stored_steps(p_row["steps_json"])
                cur_artifacts_before = _load_stored_artifacts(p_row["artifacts_json"])
                eff_artifacts = cur_artifacts_before
                if parsed_artifacts_in is not None:
                    eff_artifacts, _ = _apply_author_artifacts_update(
                        cur_artifacts_before, parsed_artifacts_in, now
                    )

                eff_outcomes, eff_steps, done_items, remaining_items, eff_deferred = (
                    _resolve_project_roadmap_mutation(
                        cur_outcomes=cur_outcomes_before,
                        cur_steps=cur_steps_before,
                        cur_artifacts=cur_artifacts_before,
                        eff_artifacts=eff_artifacts,
                        cur_done=cur_done_before,
                        cur_rem=cur_rem_before,
                        cur_def=cur_def_before,
                        outcomes_in=parsed_outcomes_in,
                        steps_in=parsed_steps_in,
                        step_updates_in=parsed_step_updates_in,
                        empty_roadmap=empty_roadmap_in,
                        raw_done_in=raw_done_rev,
                        has_done_in=has_done_rev,
                        raw_rem_in=raw_rem_rev,
                        has_rem_in=has_rem_rev,
                        raw_def_in=raw_def_rev,
                        has_def_in=has_def,
                        now=now,
                    )
                )

                if not eff_outcomes and (not has_done_rev or not has_rem_rev):
                    raise ValidationError(
                        "done_items and remaining_items are required when opening a project review "
                        "(unless the project uses a structured outcomes+steps roadmap)"
                    )

                was_map_empty = (
                    not cur_outcomes_before
                    and not cur_steps_before
                    and not cur_done_before
                    and not cur_rem_before
                    and not cur_def_before
                )
                if was_map_empty and not remaining_items:
                    raise ValidationError(
                        "initialize project plan (remaining_items or at least one planned/in_progress roadmap step) "
                        "before opening a final or empty-remaining review"
                    )
                if not eff_outcomes and not done_items and not remaining_items and not eff_deferred:
                    raise ValidationError("project map must contain at least one item")
                if raw_final_rev:
                    _ensure_project_ready_for_closure(
                        outcomes=eff_outcomes,
                        steps=eff_steps,
                        artifacts=eff_artifacts,
                        done_items=done_items,
                        remaining_items=remaining_items,
                        deferred_items=eff_deferred,
                        context="open final_review",
                    )

                if explicit_rid is not None:
                    exists_r = conn.execute(
                        "SELECT 1 FROM rooms WHERE room_id = ?",
                        (explicit_rid,),
                    ).fetchone()
                    if exists_r is not None:
                        raise ConflictError("room_exists", f"room already exists: {explicit_rid}")
                    room_id = explicit_rid
                else:
                    room_id = self._generate_unique_room_id(conn)

                next_rev_num = int(p_row["review_count"]) + 1
                dev_client = explicit_client or p_row["developer_client"] or "Author"
                rev_client = p_row["reviewer_client"] or ""
                eff_goal = goal_in if goal_in is not None else str(p_row["goal"] or "")
                eff_goal_spec = (
                    goal_spec_in if goal_spec_in is not None else str(p_row["goal_spec"] or "")
                )
                if eff_steps or (empty_roadmap_in and cur_steps_before):
                    eff_stage = _resolve_roadmap_stage(
                        explicit_stage=(cleaned_stage if cleaned_stage else None),
                        fallback_subtask=(cleaned_subtask if cleaned_subtask else None),
                        prev_stage=str(p_row["current_stage"] or ""),
                        cur_outcomes=cur_outcomes_before,
                        cur_steps=cur_steps_before,
                        cur_artifacts=cur_artifacts_before,
                        cur_rem=cur_rem_before,
                        eff_outcomes=eff_outcomes,
                        eff_steps=eff_steps,
                        eff_artifacts=eff_artifacts,
                        eff_rem=remaining_items,
                        empty_roadmap=empty_roadmap_in,
                    )
                else:
                    eff_stage = (
                        cleaned_stage
                        or cleaned_subtask
                        or (remaining_items[0] if remaining_items else "")
                        or (p_row["current_stage"] or "")
                    )
                eff_subtask = cleaned_subtask or eff_stage
                room_title = explicit_title or f"{p_row['title']} · Ревью № {next_rev_num}"
                initial_ball = "reviewer" if act == "review" else "operator_dev"
                map_snap_str = json.dumps(
                    _build_map_snapshot_dict(
                        goal=eff_goal,
                        goal_spec=eff_goal_spec,
                        current_stage=eff_stage,
                        done_items=done_items,
                        remaining_items=remaining_items,
                        deferred_items=eff_deferred,
                        artifacts=eff_artifacts,
                        outcomes=eff_outcomes,
                        steps=eff_steps,
                    ),
                    ensure_ascii=False,
                    separators=(",", ":"),
                )

                conn.execute(
                    """
                    INSERT INTO rooms (
                        room_id, title, subtask, developer_client, reviewer_client,
                        ball, turn_count, ball_claimed_turn_seq, ball_claimed_at,
                        ball_activity_at, timeout_notified_activity_at, pickup_notified_activity_at,
                        timeout_message_id, timeout_kind,
                        project_id, review_number, is_final_review, map_snapshot_json, findings_json,
                        event_seq, create_request_id, create_payload_hash,
                        created_at, updated_at, ball_updated_at
                    ) VALUES (?, ?, ?, ?, ?, ?, 1, NULL, NULL, ?, NULL, NULL, NULL, NULL, ?, ?, ?, ?, ?, 0, ?, ?, ?, ?, ?)
                    """,
                    (
                        room_id,
                        room_title,
                        eff_subtask,
                        dev_client,
                        rev_client,
                        initial_ball,
                        now,
                        project_id,
                        next_rev_num,
                        1 if raw_final_rev else 0,
                        map_snap_str,
                        init_rev_findings_json,
                        req_id,
                        req_hash,
                        now,
                        now,
                        now,
                    ),
                )

                t_hash_obj_rev: dict[str, Any] = {
                    "actor": "developer",
                    "action": act,
                    "summary_primary": s_primary,
                    "summary_next": s_next,
                    "details": details,
                }
                if rev_base_c:
                    t_hash_obj_rev["base_commit"] = rev_base_c
                if rev_head_c:
                    t_hash_obj_rev["head_commit"] = rev_head_c
                if rev_verif:
                    t_hash_obj_rev["verification"] = rev_verif
                if rev_opts:
                    t_hash_obj_rev["options"] = rev_opts
                if rev_rec:
                    t_hash_obj_rev["recommendation"] = rev_rec
                if parsed_rev_findings is not None:
                    t_hash_obj_rev["findings"] = parsed_rev_findings
                t_hash = _payload_digest(t_hash_obj_rev)
                conn.execute(
                    """
                    INSERT INTO turns (
                        room_id, seq, actor, client_name, action, ball_after,
                        summary_primary, summary_next, details,
                        base_commit, head_commit, reviewed_commit, verification,
                        options_json, recommendation,
                        request_id, payload_hash, created_at
                    ) VALUES (?, 1, 'developer', ?, ?, ?, ?, ?, ?, ?, ?, '', ?, ?, ?, ?, ?, ?)
                    """,
                    (
                        room_id,
                        dev_client,
                        act,
                        initial_ball,
                        s_primary,
                        s_next,
                        details,
                        rev_base_c,
                        rev_head_c,
                        rev_verif,
                        json.dumps(rev_opts, ensure_ascii=False, separators=(",", ":")),
                        rev_rec,
                        req_id,
                        t_hash,
                        now,
                    ),
                )

                conn.execute(
                    """
                    UPDATE projects
                    SET developer_client = ?, goal = ?, goal_spec = ?, current_stage = ?,
                        done_items_json = ?, remaining_items_json = ?, deferred_items_json = ?,
                        artifacts_json = ?, outcomes_json = ?, steps_json = ?,
                        dev_work_state = 'working', dev_state_updated_at = ?, dev_wait_after_op_msg_id = 0,
                        last_model_activity_at = ?,
                        review_count = ?, active_room_id = ?,
                        state_version = state_version + 1, updated_at = ?
                    WHERE project_id = ?
                    """,
                    (
                        dev_client,
                        eff_goal,
                        eff_goal_spec,
                        eff_stage,
                        json.dumps(done_items, ensure_ascii=False, separators=(",", ":")),
                        json.dumps(remaining_items, ensure_ascii=False, separators=(",", ":")),
                        json.dumps(eff_deferred, ensure_ascii=False, separators=(",", ":")),
                        json.dumps(eff_artifacts, ensure_ascii=False, separators=(",", ":")),
                        json.dumps(eff_outcomes, ensure_ascii=False, separators=(",", ":")),
                        json.dumps(eff_steps, ensure_ascii=False, separators=(",", ":")),
                        now,
                        now,
                        next_rev_num,
                        room_id,
                        now,
                        project_id,
                    ),
                )

                self._record_event(
                    conn,
                    room_id,
                    "review_started",
                    now,
                    turn_seq=1,
                    project_id=project_id,
                )
                updated_p = conn.execute(
                    "SELECT * FROM projects WHERE project_id = ?",
                    (project_id,),
                ).fetchone()
                created_r = conn.execute(
                    "SELECT * FROM rooms WHERE room_id = ?",
                    (room_id,),
                ).fetchone()
                assert updated_p is not None and created_r is not None
                pview = self._build_project_view(conn, updated_p, include_details=True)
                rview = self._build_room_view(conn, created_r, include_turns=True)
                self._sync_next_timeout_deadline_from_conn(conn)
                conn.execute("COMMIT")
            except Exception:
                if conn.in_transaction:
                    conn.execute("ROLLBACK")
                raise
            finally:
                conn.close()
            if not replayed:
                self._refresh_deadline_db_sig()
                self._bump_write_gen_and_notify()

        LOGGER.info(
            "project_review_started project_id=%s room_id=%s review_number=%d",
            project_id,
            rview["room_id"],
            rview["review_number"] or 0,
        )
        return {"project": pview, "room": rview, "replayed": False}

    def update_project_progress(
        self,
        project_id: str,
        payload: dict[str, Any],
        token: str | None = None,
        require_auth: bool = False,
    ) -> dict[str, Any]:
        """Update project stage/roadmap (with `expected_state_version`) or claim/update an active project review turn."""
        if require_auth:
            self.verify_token(token)
        room_id_in = payload.get("room_id")
        if room_id_in is not None:
            if not isinstance(room_id_in, str) or not room_id_in.strip():
                raise ValidationError("room_id must be a non-empty string")
            patched = dict(payload)
            patched["project_id"] = project_id
            return self.update_progress(
                room_id_in.strip(),
                patched,
                token=token,
                require_auth=False,
            )

        if payload.get("expected_turn_seq") is not None:
            raise ValidationError("room_id is required when expected_turn_seq is provided on a project")
        _reject_version_or_findings_without_turn(
            payload,
            context="project progress between reviews (pass room_id and expected_turn_seq for room findings, or use 'send' for commits)",
        )
        actor = normalize_role(payload.get("actor") or "author", "actor")
        if actor != "developer":
            raise ValidationError("reviewer progress requires room_id and expected_turn_seq")
        raw_exp_ver = payload.get("expected_state_version")
        if raw_exp_ver is None:
            raise ValidationError("expected_state_version is required for project progress")
        if not _is_strict_non_negative_int(raw_exp_ver):
            raise ValidationError("expected_state_version must be a non-negative integer")
        exp_state_ver = int(raw_exp_ver)

        has_stage = (
            ("current_stage" in payload and payload.get("current_stage") is not None)
            or ("subtask" in payload and payload.get("subtask") is not None)
        )
        raw_stage = _clean_optional_text(
            payload.get("current_stage") if payload.get("current_stage") is not None else payload.get("subtask"),
            "current_stage",
            MAX_SUBTASK_CHARS,
        )
        cleaned_stage = " ".join(raw_stage.split()) if raw_stage else ""

        has_done_p = "done_items" in payload and payload.get("done_items") is not None
        raw_done_p = payload.get("done_items") if has_done_p else None
        has_rem_p = "remaining_items" in payload and payload.get("remaining_items") is not None
        raw_rem_p = payload.get("remaining_items") if has_rem_p else None
        has_def_p = "deferred_items" in payload and payload.get("deferred_items") is not None
        raw_def_p = payload.get("deferred_items") if has_def_p else None
        goal_in: str | None = (
            _clean_required_line(payload["goal"], "goal", MAX_GOAL_CHARS)
            if "goal" in payload and payload.get("goal") is not None
            else None
        )
        goal_spec_in: str | None = (
            _clean_goal_spec(payload["goal_spec"])
            if "goal_spec" in payload and payload.get("goal_spec") is not None
            else None
        )
        parsed_artifacts_in: list[dict[str, Any]] | None = (
            _parse_artifacts_input(payload["artifacts"])
            if "artifacts" in payload and payload.get("artifacts") is not None
            else None
        )
        (
            parsed_outcomes_in,
            parsed_steps_in,
            parsed_step_updates_in,
            empty_roadmap_in,
            _,
        ) = _parse_roadmap_edit_inputs(payload)
        raw_wait_ext = payload.get("wait_external")
        if raw_wait_ext is not None and not isinstance(raw_wait_ext, bool):
            raise ValidationError("wait_external must be a boolean")
        wait_external_in = bool(raw_wait_ext)

        explicit_client = _clean_optional_text(
            payload.get("client_name"),
            "client_name",
            MAX_CLIENT_CHARS,
        )
        if explicit_client:
            explicit_client = " ".join(explicit_client.split())
        req_id = _clean_optional_request_id(payload.get("request_id"))
        pprog_req_hash = ""
        if req_id is not None:
            pprog_hash_obj: dict[str, Any] = {
                "op": "project_progress",
                "project_id": project_id,
                "room_id": None,
                "actor": actor,
                "expected_state_version": exp_state_ver,
                "has_stage": has_stage,
                "current_stage": cleaned_stage,
                "client_name": explicit_client,
                "goal": goal_in,
                "goal_spec": goal_spec_in,
                "artifacts": parsed_artifacts_in,
                "outcomes": parsed_outcomes_in,
                "steps": parsed_steps_in,
                "step_updates": parsed_step_updates_in,
                "empty_roadmap": empty_roadmap_in,
                "done_items": _normalize_legacy_list_for_hash(
                    has_done_p,
                    raw_done_p,
                    lambda v: _clean_map_items(v, "done_items", allow_empty=True),
                ),
                "remaining_items": _normalize_legacy_list_for_hash(
                    has_rem_p,
                    raw_rem_p,
                    lambda v: _clean_map_items(v, "remaining_items", allow_empty=True),
                ),
                "deferred_items": _normalize_legacy_list_for_hash(
                    has_def_p,
                    raw_def_p,
                    _clean_deferred_items,
                ),
            }
            if wait_external_in:
                pprog_hash_obj["wait_external"] = True
            pprog_req_hash = _payload_digest(pprog_hash_obj)

        now = self._clock()
        with self._cond:
            conn = self._connect()
            try:
                conn.execute("BEGIN IMMEDIATE")
                p_row = conn.execute(
                    "SELECT * FROM projects WHERE project_id = ?",
                    (project_id,),
                ).fetchone()
                if p_row is None:
                    raise NotFoundError(f"project not found: {project_id}")

                if req_id is not None:
                    prior_prog = conn.execute(
                        "SELECT * FROM progress_requests WHERE request_id = ?",
                        (req_id,),
                    ).fetchone()
                    if prior_prog is not None:
                        if (
                            prior_prog["project_id"] != project_id
                            or prior_prog["room_id"] is not None
                            or prior_prog["payload_hash"] != pprog_req_hash
                        ):
                            loc_parts_p: list[str] = []
                            if prior_prog["project_id"]:
                                loc_parts_p.append(f"existing project_id={prior_prog['project_id']}")
                            if prior_prog["room_id"]:
                                loc_parts_p.append(f"existing room_id={prior_prog['room_id']}")
                            loc_suffix_p = f" ({', '.join(loc_parts_p)})" if loc_parts_p else ""
                            raise ConflictError(
                                "idempotency_key_mismatch",
                                f"request_id was already used with different project progress parameters{loc_suffix_p}",
                            )
                        pview_rep = self._build_project_view(conn, p_row, include_details=True)
                        conn.execute("COMMIT")
                        return {
                            "project": pview_rep,
                            "room": pview_rep["active_room"],
                            "changed": bool(prior_prog["changed"]),
                            "replayed": True,
                        }

                if p_row["status"] == "completed":
                    raise ConflictError("project_closed", "project is already completed")

                active_rid = p_row["active_room_id"]
                ar_row = (
                    conn.execute("SELECT * FROM rooms WHERE room_id = ?", (active_rid,)).fetchone()
                    if active_rid
                    else None
                )
                if ar_row is not None and ar_row["ball"] == "done":
                    ar_row = None
                    active_rid = None
                if ar_row is not None:
                    raise ConflictError(
                        "active_review_in_progress",
                        (
                            f"review room {active_rid!r} is open; pass room_id and expected_turn_seq "
                            "to update progress or project map during an active review"
                        ),
                    )

                if int(p_row["state_version"]) != exp_state_ver:
                    raise ConflictError(
                        "project_version_mismatch",
                        (
                            f"expected project state_version {exp_state_ver}, "
                            f"current is {p_row['state_version']}"
                        ),
                    )

                cur_done = [str(x) for x in _safe_json_list(p_row["done_items_json"])]
                cur_rem = [str(x) for x in _safe_json_list(p_row["remaining_items_json"])]
                cur_def = [
                    {"item": str(d.get("item", "")), "reason": str(d.get("reason", ""))}
                    for d in _safe_json_list(p_row["deferred_items_json"])
                    if isinstance(d, dict)
                ]
                cur_artifacts = _load_stored_artifacts(p_row["artifacts_json"])
                cur_outcomes = _load_stored_outcomes(p_row["outcomes_json"])
                cur_steps = _load_stored_steps(p_row["steps_json"])
                was_map_empty = (
                    not cur_outcomes
                    and not cur_steps
                    and not cur_done
                    and not cur_rem
                    and not cur_def
                )
                eff_goal = goal_in if goal_in is not None else str(p_row["goal"] or "")
                eff_goal_spec = (
                    goal_spec_in if goal_spec_in is not None else str(p_row["goal_spec"] or "")
                )
                eff_dev = explicit_client or p_row["developer_client"]
                eff_artifacts = cur_artifacts
                artifacts_changed = False
                if parsed_artifacts_in is not None:
                    eff_artifacts, artifacts_changed = _apply_author_artifacts_update(
                        cur_artifacts, parsed_artifacts_in, now
                    )
                eff_outcomes, eff_steps, eff_done, eff_rem, eff_def = (
                    _resolve_project_roadmap_mutation(
                        cur_outcomes=cur_outcomes,
                        cur_steps=cur_steps,
                        cur_artifacts=cur_artifacts,
                        eff_artifacts=eff_artifacts,
                        cur_done=cur_done,
                        cur_rem=cur_rem,
                        cur_def=cur_def,
                        outcomes_in=parsed_outcomes_in,
                        steps_in=parsed_steps_in,
                        step_updates_in=parsed_step_updates_in,
                        empty_roadmap=empty_roadmap_in,
                        raw_done_in=raw_done_p,
                        has_done_in=has_done_p,
                        raw_rem_in=raw_rem_p,
                        has_rem_in=has_rem_p,
                        raw_def_in=raw_def_p,
                        has_def_in=has_def_p,
                        now=now,
                    )
                )

                eff_stage = _resolve_roadmap_stage(
                    explicit_stage=(cleaned_stage if has_stage else None),
                    fallback_subtask=None,
                    prev_stage=str(p_row["current_stage"] or ""),
                    cur_outcomes=cur_outcomes,
                    cur_steps=cur_steps,
                    cur_artifacts=cur_artifacts,
                    cur_rem=cur_rem,
                    eff_outcomes=eff_outcomes,
                    eff_steps=eff_steps,
                    eff_artifacts=eff_artifacts,
                    eff_rem=eff_rem,
                    empty_roadmap=empty_roadmap_in,
                )

                touched_map_lists = (
                    bool(eff_outcomes)
                    or empty_roadmap_in
                    or has_done_p
                    or has_rem_p
                    or has_def_p
                )
                if was_map_empty:
                    if touched_map_lists and not eff_rem:
                        raise ValidationError(
                            "initial project plan must include at least one item in remaining_items "
                            "(or at least one planned/in_progress roadmap step)"
                        )
                elif not eff_outcomes and not eff_done and not eff_rem and not eff_def:
                    raise ValidationError("project map cannot have empty done_items and remaining_items")
                if ar_row is not None and bool(ar_row["is_final_review"]):
                    _ensure_project_ready_for_closure(
                        outcomes=eff_outcomes,
                        steps=eff_steps,
                        artifacts=eff_artifacts,
                        done_items=eff_done,
                        remaining_items=eff_rem,
                        deferred_items=eff_def,
                        context="update final_review project map",
                    )

                cur_dev_ws = str(p_row["dev_work_state"] or "waiting_pickup")
                cur_wait_op_id = int(p_row["dev_wait_after_op_msg_id"] or 0)
                next_dev_ws = "waiting_external" if wait_external_in else "working"
                if wait_external_in:
                    max_op_p = conn.execute(
                        """
                        SELECT COALESCE(MAX(message_id), 0) AS m
                        FROM operator_messages
                        WHERE project_id = ? AND COALESCE(message_kind, 'operator') = 'operator'
                        """,
                        (project_id,),
                    ).fetchone()
                    next_wait_op_id = int(max_op_p["m"]) if max_op_p is not None else 0
                else:
                    next_wait_op_id = 0
                ws_changed = (cur_dev_ws != next_dev_ws) or (
                    wait_external_in and cur_wait_op_id != next_wait_op_id
                )

                roadmap_changed = (eff_outcomes != cur_outcomes) or (eff_steps != cur_steps)
                changed = (
                    eff_goal != str(p_row["goal"] or "")
                    or eff_goal_spec != str(p_row["goal_spec"] or "")
                    or artifacts_changed
                    or roadmap_changed
                    or eff_done != cur_done
                    or eff_rem != cur_rem
                    or eff_def != cur_def
                    or eff_stage != (p_row["current_stage"] or "")
                    or eff_dev != p_row["developer_client"]
                    or ws_changed
                )
                emitted_proj_event = False
                if changed:
                    next_dev_state_ts = (
                        now
                        if ws_changed
                        else float(p_row["dev_state_updated_at"] or now)
                    )
                    conn.execute(
                        """
                        UPDATE projects
                        SET developer_client = ?, goal = ?, goal_spec = ?, current_stage = ?,
                            done_items_json = ?, remaining_items_json = ?, deferred_items_json = ?,
                            artifacts_json = ?, outcomes_json = ?, steps_json = ?,
                            dev_work_state = ?, dev_state_updated_at = ?, dev_wait_after_op_msg_id = ?,
                            last_model_activity_at = ?,
                            state_version = state_version + 1, updated_at = ?
                        WHERE project_id = ?
                        """,
                        (
                            eff_dev,
                            eff_goal,
                            eff_goal_spec,
                            eff_stage,
                            json.dumps(eff_done, ensure_ascii=False, separators=(",", ":")),
                            json.dumps(eff_rem, ensure_ascii=False, separators=(",", ":")),
                            json.dumps(eff_def, ensure_ascii=False, separators=(",", ":")),
                            json.dumps(eff_artifacts, ensure_ascii=False, separators=(",", ":")),
                            json.dumps(eff_outcomes, ensure_ascii=False, separators=(",", ":")),
                            json.dumps(eff_steps, ensure_ascii=False, separators=(",", ":")),
                            next_dev_ws,
                            next_dev_state_ts,
                            next_wait_op_id,
                            now,
                            now,
                            project_id,
                        ),
                    )
                    if ar_row is not None and active_rid is not None:
                        snap_str = json.dumps(
                            _build_map_snapshot_dict(
                                goal=eff_goal,
                                goal_spec=eff_goal_spec,
                                current_stage=eff_stage,
                                done_items=eff_done,
                                remaining_items=eff_rem,
                                deferred_items=eff_def,
                                artifacts=eff_artifacts,
                                outcomes=eff_outcomes,
                                steps=eff_steps,
                            ),
                            ensure_ascii=False,
                            separators=(",", ":"),
                        )
                        conn.execute(
                            "UPDATE rooms SET map_snapshot_json = ?, updated_at = ? WHERE room_id = ?",
                            (snap_str, now, active_rid),
                        )
                    self._record_event(
                        conn,
                        active_rid,
                        "project_progress",
                        now,
                        project_id=project_id,
                    )
                    emitted_proj_event = True
                elif not wait_external_in:
                    prev_model_act = p_row["last_model_activity_at"]
                    conn.execute(
                        "UPDATE projects SET last_model_activity_at = ? WHERE project_id = ?",
                        (now, project_id),
                    )
                    if prev_model_act is None or float(prev_model_act) != now:
                        self._record_event(
                            conn,
                            active_rid,
                            "project_progress",
                            now,
                            project_id=project_id,
                        )
                        emitted_proj_event = True

                if req_id is not None:
                    conn.execute(
                        """
                        INSERT INTO progress_requests (
                            request_id, project_id, room_id, actor, payload_hash, changed, created_at
                        ) VALUES (?, ?, NULL, ?, ?, ?, ?)
                        """,
                        (req_id, project_id, actor, pprog_req_hash, 1 if changed else 0, now),
                    )
                updated_p = conn.execute(
                    "SELECT * FROM projects WHERE project_id = ?",
                    (project_id,),
                ).fetchone()
                assert updated_p is not None
                pview = self._build_project_view(conn, updated_p, include_details=True)
                self._sync_next_timeout_deadline_from_conn(conn)
                conn.execute("COMMIT")
            except Exception:
                if conn.in_transaction:
                    conn.execute("ROLLBACK")
                raise
            finally:
                conn.close()
            if emitted_proj_event:
                self._refresh_deadline_db_sig()
                self._bump_write_gen_and_notify()

        return {"project": pview, "room": pview["active_room"], "changed": changed, "replayed": False}

    def complete_project(
        self,
        project_id: str,
        payload: dict[str, Any],
        token: str | None = None,
        require_auth: bool = False,
    ) -> dict[str, Any]:
        """Explicitly complete a project between reviews (`action: complete_project`)."""
        if require_auth:
            self.verify_token(token)
        forbidden_fields = [
            k
            for k in (
                "goal",
                "goal_spec",
                "artifacts",
                "verified_artifact_keys",
                "roadmap",
                "outcomes",
                "steps",
                "step_updates",
                "empty_roadmap",
                "findings",
                "base_commit",
                "head_commit",
                "reviewed_commit",
                "verification",
                "options",
                "question_options",
                "recommendation",
                "wait_external",
                "current_stage",
                "subtask",
                "final_review",
            )
            if k in payload and payload.get(k) is not None
        ]
        if forbidden_fields:
            raise ValidationError(
                f"complete_project does not accept {', '.join(forbidden_fields)}; "
                "save goal_spec or artifacts via 'progress' (or verify selective artifacts in a review turn) first"
            )
        actor = normalize_role(payload.get("actor"), "actor")
        raw_exp_ver = payload.get("expected_state_version")
        if raw_exp_ver is None:
            raise ValidationError("expected_state_version is required to complete a project")
        if not _is_strict_non_negative_int(raw_exp_ver):
            raise ValidationError("expected_state_version must be a non-negative integer")
        exp_state_ver = int(raw_exp_ver)

        raw_seen_op_id = payload.get("seen_operator_msg_id")
        if raw_seen_op_id is not None and not _is_strict_non_negative_int(raw_seen_op_id):
            raise ValidationError("seen_operator_msg_id must be a non-negative integer")
        seen_op_id = int(raw_seen_op_id) if raw_seen_op_id is not None else 0

        summary_primary = _clean_required_line(
            payload.get("summary_primary"),
            "summary_primary",
            MAX_SUMMARY_CHARS,
        )
        summary_next = _clean_optional_text(
            payload.get("summary_next"),
            "summary_next",
            MAX_SUMMARY_CHARS,
        )
        has_done_comp = "done_items" in payload and payload.get("done_items") is not None
        raw_done_comp = payload.get("done_items") if has_done_comp else None
        has_rem_comp = "remaining_items" in payload and payload.get("remaining_items") is not None
        raw_rem_comp = payload.get("remaining_items") if has_rem_comp else None
        has_def_comp = "deferred_items" in payload and payload.get("deferred_items") is not None
        raw_def_comp = payload.get("deferred_items") if has_def_comp else None
        req_id = _clean_request_id(payload.get("request_id"))
        comp_hash = _payload_digest(
            {
                "op": "complete_project",
                "project_id": project_id,
                "actor": actor,
                "expected_state_version": exp_state_ver,
                "summary_primary": summary_primary,
                "summary_next": summary_next,
                "done_items": _normalize_legacy_list_for_hash(
                    has_done_comp,
                    raw_done_comp,
                    lambda v: _clean_map_items(v, "done_items", allow_empty=True),
                ),
                "remaining_items": _normalize_legacy_list_for_hash(
                    has_rem_comp,
                    raw_rem_comp,
                    lambda v: _clean_map_items(v, "remaining_items", allow_empty=True),
                ),
                "deferred_items": _normalize_legacy_list_for_hash(
                    has_def_comp,
                    raw_def_comp,
                    _clean_deferred_items,
                ),
            }
        )

        now = self._clock()
        replayed = False
        with self._cond:
            conn = self._connect()
            try:
                conn.execute("BEGIN IMMEDIATE")
                p_row = conn.execute(
                    "SELECT * FROM projects WHERE project_id = ?",
                    (project_id,),
                ).fetchone()
                if p_row is None:
                    raise NotFoundError(f"project not found: {project_id}")

                # 1. Idempotency check BEFORE status / active_room / version checks!
                if p_row["complete_request_id"] == req_id:
                    if p_row["complete_payload_hash"] != comp_hash:
                        raise ConflictError(
                            "idempotency_key_mismatch",
                            (
                                "request_id was already used with different project completion parameters "
                                f"(existing project_id={project_id})"
                            ),
                        )
                    pview_rep = self._build_project_view(conn, p_row, include_details=True)
                    conn.execute("COMMIT")
                    replayed = True
                    return {
                        "project": pview_rep,
                        "completed_by": pview_rep["completed_by"],
                        "approved_by_reviewer": pview_rep["approved_by_reviewer"],
                        "replayed": True,
                    }

                if p_row["status"] == "completed":
                    raise ConflictError("project_closed", "project is already completed")

                cur_active_rid = p_row["active_room_id"]
                if cur_active_rid:
                    ar_check = conn.execute(
                        "SELECT ball FROM rooms WHERE room_id = ?",
                        (cur_active_rid,),
                    ).fetchone()
                    if ar_check is not None and ar_check["ball"] != "done":
                        raise ConflictError(
                            "active_review_in_progress",
                            f"close active review room {cur_active_rid!r} before completing the project",
                        )

                if bool(p_row["operator_paused"]):
                    raise ConflictError(
                        "project_paused",
                        f"project /p/{project_id} is paused by operator; resume project before completing it",
                    )

                if int(p_row["state_version"]) != exp_state_ver:
                    raise ConflictError(
                        "project_version_mismatch",
                        (
                            f"expected project state_version {exp_state_ver}, "
                            f"current is {p_row['state_version']}"
                        ),
                    )

                cur_done = [str(x) for x in _safe_json_list(p_row["done_items_json"])]
                cur_rem = [str(x) for x in _safe_json_list(p_row["remaining_items_json"])]
                cur_def = [
                    {"item": str(d.get("item", "")), "reason": str(d.get("reason", ""))}
                    for d in _safe_json_list(p_row["deferred_items_json"])
                    if isinstance(d, dict)
                ]
                cur_outcomes = _load_stored_outcomes(p_row["outcomes_json"])
                cur_steps = _load_stored_steps(p_row["steps_json"])
                cur_artifacts = _load_stored_artifacts(p_row["artifacts_json"])
                if cur_outcomes or cur_steps:
                    if has_done_comp or has_rem_comp or has_def_comp:
                        raise ConflictError(
                            "structured_plan_active",
                            (
                                f"project /p/{project_id} uses a structured roadmap (outcomes + steps); "
                                "done_items, remaining_items, and deferred_items are derived automatically "
                                "from steps — omit manual map lists when completing the project"
                            ),
                        )
                    eff_done, eff_rem, eff_def = _derive_legacy_map_from_steps(cur_steps)
                else:
                    done_in = (
                        _clean_map_items(raw_done_comp, "done_items", allow_empty=True)
                        if has_done_comp
                        else None
                    )
                    rem_in = (
                        _clean_map_items(raw_rem_comp, "remaining_items", allow_empty=True)
                        if has_rem_comp
                        else None
                    )
                    def_in = _clean_deferred_items(raw_def_comp) if has_def_comp else None
                    if not cur_done and not cur_rem and not cur_def:
                        raise ValidationError(
                            "cannot complete project before project plan (remaining_items) has been initialized"
                        )
                    eff_done = done_in if done_in is not None else cur_done
                    eff_rem = rem_in if rem_in is not None else cur_rem
                    eff_def = def_in if def_in is not None else cur_def

                _ensure_project_ready_for_closure(
                    outcomes=cur_outcomes,
                    steps=cur_steps,
                    artifacts=cur_artifacts,
                    done_items=eff_done,
                    remaining_items=eff_rem,
                    deferred_items=eff_def,
                    context="complete project",
                )
                if actor == "reviewer":
                    cur_artifacts, _ = _apply_reviewer_artifact_verification(
                        cur_artifacts,
                        None,
                        promote_all_ready=True,
                        now=now,
                    )

                latest_op_row = conn.execute(
                    """
                    SELECT COALESCE(MAX(message_id), 0) AS m
                    FROM operator_messages
                    WHERE project_id = ? AND COALESCE(message_kind, 'operator') = 'operator'
                    """,
                    (project_id,),
                ).fetchone()
                latest_op_id = int(latest_op_row["m"]) if latest_op_row is not None else 0
                if latest_op_id > seen_op_id:
                    raise ConflictError(
                        "unread_operator_message",
                        (
                            f"operator posted message #{latest_op_id} in /p/{project_id}; "
                            f"read 'status /p/{project_id}' and pass --seen-operator-msg {latest_op_id} "
                            f"(seen_operator_msg_id={latest_op_id}) before completing project"
                        ),
                    )

                conn.execute(
                    """
                    UPDATE projects
                    SET status = 'completed', completed_by = ?, completion_summary = ?,
                        current_stage = '', active_room_id = NULL,
                        done_items_json = ?, remaining_items_json = '[]', deferred_items_json = ?,
                        artifacts_json = ?, operator_paused = 0, pause_reason = '', paused_at = NULL,
                        dev_work_state = 'waiting_pickup', dev_state_updated_at = ?, dev_wait_after_op_msg_id = 0,
                        last_model_activity_at = ?,
                        state_version = state_version + 1,
                        complete_request_id = ?, complete_payload_hash = ?,
                        updated_at = ?, completed_at = ?
                    WHERE project_id = ?
                    """,
                    (
                        actor,
                        summary_primary,
                        json.dumps(eff_done, ensure_ascii=False, separators=(",", ":")),
                        json.dumps(eff_def, ensure_ascii=False, separators=(",", ":")),
                        json.dumps(cur_artifacts, ensure_ascii=False, separators=(",", ":")),
                        now,
                        now,
                        req_id,
                        comp_hash,
                        now,
                        now,
                        project_id,
                    ),
                )
                ev_type = "project_approved" if actor == "reviewer" else "project_closed_by_author"
                self._record_event(
                    conn,
                    None,
                    ev_type,
                    now,
                    project_id=project_id,
                )
                updated_p = conn.execute(
                    "SELECT * FROM projects WHERE project_id = ?",
                    (project_id,),
                ).fetchone()
                assert updated_p is not None
                pview = self._build_project_view(conn, updated_p, include_details=True)
                self._sync_next_timeout_deadline_from_conn(conn)
                conn.execute("COMMIT")
            except Exception:
                if conn.in_transaction:
                    conn.execute("ROLLBACK")
                raise
            finally:
                conn.close()
            if not replayed:
                self._refresh_deadline_db_sig()
                self._bump_write_gen_and_notify()

        return {
            "project": pview,
            "completed_by": pview["completed_by"],
            "approved_by_reviewer": pview["approved_by_reviewer"],
            "replayed": False,
        }

    def set_project_paused(
        self,
        project_id: str,
        payload: dict[str, Any],
        token: str | None = None,
        require_auth: bool = False,
    ) -> dict[str, Any]:
        """Request checkpoint pause (`paused=True`) or resume (`paused=False`) without bumping `state_version`."""
        if require_auth:
            self.verify_read_token(token)
        raw_paused = payload.get("paused")
        if not isinstance(raw_paused, bool):
            raise ValidationError("paused must be a boolean")
        raw_reason = _clean_optional_text(payload.get("reason"), "reason", MAX_PAUSE_REASON_CHARS)
        cleaned_reason = " ".join(raw_reason.split()) if raw_reason else ""

        now = self._clock()
        with self._cond:
            conn = self._connect()
            try:
                conn.execute("BEGIN IMMEDIATE")
                p_row = conn.execute(
                    "SELECT * FROM projects WHERE project_id = ?",
                    (project_id,),
                ).fetchone()
                if p_row is None:
                    raise NotFoundError(f"project not found: {project_id}")
                if p_row["status"] == "completed":
                    raise ConflictError(
                        "project_closed",
                        "cannot pause or resume a completed project",
                    )

                active_rid: str | None = p_row["active_room_id"]
                if active_rid:
                    ar_row = conn.execute(
                        "SELECT ball FROM rooms WHERE room_id = ?",
                        (active_rid,),
                    ).fetchone()
                    if ar_row is None or ar_row["ball"] == "done":
                        active_rid = None

                cur_paused = bool(p_row["operator_paused"])
                cur_reason = str(p_row["pause_reason"] or "")
                if raw_paused:
                    eff_reason = cleaned_reason if (cleaned_reason or not cur_paused) else cur_reason
                    changed = (not cur_paused) or (eff_reason != cur_reason)
                    if changed:
                        eff_paused_at = (
                            float(p_row["paused_at"])
                            if (cur_paused and p_row["paused_at"] is not None)
                            else now
                        )
                        conn.execute(
                            """
                            UPDATE projects
                            SET operator_paused = 1, pause_reason = ?, paused_at = ?, updated_at = ?
                            WHERE project_id = ?
                            """,
                            (eff_reason, eff_paused_at, now, project_id),
                        )
                        self._record_event(
                            conn,
                            active_rid,
                            "project_paused",
                            now,
                            project_id=project_id,
                        )
                else:
                    changed = cur_paused
                    if changed:
                        conn.execute(
                            """
                            UPDATE projects
                            SET operator_paused = 0, pause_reason = '', paused_at = NULL,
                                dev_work_state = 'waiting_pickup', dev_state_updated_at = ?, dev_wait_after_op_msg_id = 0,
                                updated_at = ?
                            WHERE project_id = ?
                            """,
                            (now, now, project_id),
                        )
                        self._record_event(
                            conn,
                            active_rid,
                            "project_resumed",
                            now,
                            project_id=project_id,
                        )

                updated_p = conn.execute(
                    "SELECT * FROM projects WHERE project_id = ?",
                    (project_id,),
                ).fetchone()
                assert updated_p is not None
                pview = self._build_project_view(conn, updated_p, include_details=True)
                self._sync_next_timeout_deadline_from_conn(conn)
                conn.execute("COMMIT")
            except Exception:
                if conn.in_transaction:
                    conn.execute("ROLLBACK")
                raise
            finally:
                conn.close()
            if changed:
                self._refresh_deadline_db_sig()
                self._bump_write_gen_and_notify()

        return {
            "project": pview,
            "room": pview["active_room"],
            "changed": changed,
        }

    def add_project_operator_message(
        self,
        project_id: str,
        payload: dict[str, Any],
        token: str | None = None,
        require_auth: bool = False,
    ) -> dict[str, Any]:
        """Record a project-wide human operator message (works both during a review and between reviews)."""
        if require_auth:
            self.verify_read_token(token)
        text = _clean_optional_text(payload.get("text"), "text", MAX_OPERATOR_MSG_CHARS)
        if not text:
            raise ValidationError("text must not be empty")
        author_name = _clean_required_line(
            payload.get("author_name") or "Оператор",
            "author_name",
            MAX_CLIENT_CHARS,
        )
        raw_target = payload.get("target_role")
        explicit_target_norm: str | None = None
        if raw_target is not None:
            explicit_target_norm = resolve_operator_message_target(
                text="",
                explicit_target=raw_target,
                developer_client="",
                reviewer_client="",
            )
        request_id = _clean_request_id(payload.get("request_id"))
        p_hash = _payload_digest(
            {
                "v": 2,
                "author_name": author_name,
                "explicit_target": explicit_target_norm,
                "text": text,
            }
        )

        now = self._clock()
        with self._cond:
            conn = self._connect()
            try:
                conn.execute("BEGIN IMMEDIATE")
                p_row = conn.execute(
                    "SELECT * FROM projects WHERE project_id = ?",
                    (project_id,),
                ).fetchone()
                if p_row is None:
                    raise NotFoundError(f"project not found: {project_id}")

                # 1. Project-wide idempotency check BEFORE status / active_room checks!
                existing = conn.execute(
                    "SELECT * FROM operator_messages WHERE project_id = ? AND request_id = ?",
                    (project_id, request_id),
                ).fetchone()
                if existing is not None:
                    if existing["payload_hash"] != p_hash:
                        raise ConflictError(
                            "idempotency_key_mismatch",
                            (
                                "request_id was already used with a different operator message "
                                f"(existing project_id={project_id}, message_id={existing['message_id']})"
                            ),
                        )
                    pview_rep = self._build_project_view(conn, p_row, include_details=True)
                    msg_rep = self._operator_msg_row_to_dict(existing)
                    conn.execute("COMMIT")
                    return {
                        "message": msg_rep,
                        "project": pview_rep,
                        "room": pview_rep["active_room"],
                        "replayed": True,
                    }

                if p_row["status"] == "completed":
                    raise ConflictError("project_closed", "project is already completed")

                target_role = resolve_operator_message_target(
                    text=text,
                    explicit_target=explicit_target_norm,
                    developer_client=p_row["developer_client"],
                    reviewer_client=p_row["reviewer_client"],
                )

                active_rid: str | None = p_row["active_room_id"]
                after_turn_seq = 0
                after_rev_num = int(p_row["review_count"])
                if active_rid:
                    ar_row = conn.execute(
                        "SELECT * FROM rooms WHERE room_id = ?",
                        (active_rid,),
                    ).fetchone()
                    if ar_row is not None and ar_row["ball"] != "done":
                        after_turn_seq = int(ar_row["turn_count"])
                        after_rev_num = int(ar_row["review_number"] or after_rev_num)
                    else:
                        active_rid = None

                cur = conn.execute(
                    """
                    INSERT INTO operator_messages (
                        room_id, project_id, after_turn_seq, after_review_number,
                        author_name, target_role, text, request_id, payload_hash, created_at
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                    """,
                    (
                        active_rid,
                        project_id,
                        after_turn_seq,
                        after_rev_num,
                        author_name,
                        target_role,
                        text,
                        request_id,
                        p_hash,
                        now,
                    ),
                )
                msg_id = int(cur.lastrowid)
                self._record_event(
                    conn,
                    active_rid,
                    "operator_message",
                    now,
                    project_id=project_id,
                )
                updated_p = conn.execute(
                    "SELECT * FROM projects WHERE project_id = ?",
                    (project_id,),
                ).fetchone()
                inserted_msg = conn.execute(
                    "SELECT * FROM operator_messages WHERE message_id = ?",
                    (msg_id,),
                ).fetchone()
                assert updated_p is not None and inserted_msg is not None
                pview = self._build_project_view(conn, updated_p, include_details=True)
                msg_dict = self._operator_msg_row_to_dict(inserted_msg)
                self._sync_next_timeout_deadline_from_conn(conn)
                conn.execute("COMMIT")
            except Exception:
                if conn.in_transaction:
                    conn.execute("ROLLBACK")
                raise
            finally:
                conn.close()
            self._refresh_deadline_db_sig()
            self._bump_write_gen_and_notify()

        return {
            "message": msg_dict,
            "project": pview,
            "room": pview["active_room"],
            "replayed": False,
        }

    def list_projects(
        self,
        token: str | None = None,
        require_auth: bool = False,
    ) -> list[dict[str, Any]]:
        if require_auth:
            self.verify_read_token(token)
        with self._read_tx() as conn:
            rows = conn.execute(
                """
                SELECT * FROM projects
                ORDER BY CASE WHEN status = 'completed' THEN 1 ELSE 0 END ASC,
                         updated_at DESC
                """
            ).fetchall()
            return [self._build_project_view(conn, row, include_details=False) for row in rows]

    def list_dashboard_snapshot(
        self,
        token: str | None = None,
        require_auth: bool = False,
    ) -> tuple[int, list[dict[str, Any]], list[dict[str, Any]]]:
        """Read global event_seq, room summaries, and project summaries in one consistent read transaction."""
        if require_auth:
            self.verify_read_token(token)
        with self._read_tx() as conn:
            seq_row = conn.execute(
                "SELECT COALESCE(MAX(event_seq), 0) AS m FROM room_events"
            ).fetchone()
            seq = int(seq_row["m"]) if seq_row is not None else 0
            r_rows = conn.execute(
                """
                SELECT * FROM rooms
                ORDER BY CASE WHEN ball = 'done' THEN 1 ELSE 0 END ASC,
                         updated_at DESC
                """
            ).fetchall()
            p_rows = conn.execute(
                """
                SELECT * FROM projects
                ORDER BY CASE WHEN status = 'completed' THEN 1 ELSE 0 END ASC,
                         updated_at DESC
                """
            ).fetchall()
            r_views = [self._build_room_view(conn, r, include_turns=False) for r in r_rows]
            p_views = [self._build_project_view(conn, p, include_details=False) for p in p_rows]
            return seq, r_views, p_views

    def get_project(
        self,
        project_id: str,
        token: str | None = None,
        require_auth: bool = False,
    ) -> dict[str, Any]:
        if require_auth:
            self.verify_read_token(token)
        with self._read_tx() as conn:
            row = conn.execute(
                "SELECT * FROM projects WHERE project_id = ?",
                (project_id,),
            ).fetchone()
            if row is None:
                raise NotFoundError(f"project not found: {project_id}")
            return self._build_project_view(conn, row, include_details=True)

    def get_project_snapshot(
        self,
        project_id: str,
        token: str | None = None,
        require_auth: bool = False,
    ) -> tuple[int, dict[str, Any]]:
        if require_auth:
            self.verify_read_token(token)
        with self._read_tx() as conn:
            seq_row = conn.execute(
                "SELECT COALESCE(MAX(event_seq), 0) AS m FROM room_events"
            ).fetchone()
            seq = int(seq_row["m"]) if seq_row is not None else 0
            row = conn.execute(
                "SELECT * FROM projects WHERE project_id = ?",
                (project_id,),
            ).fetchone()
            if row is None:
                raise NotFoundError(f"project not found: {project_id}")
            pview = self._build_project_view(
                conn,
                row,
                include_details=True,
                include_artifact_content=False,
            )
            return max(seq, int(pview["event_seq"])), pview

    def list_rooms(
        self,
        token: str | None = None,
        require_auth: bool = False,
    ) -> list[dict[str, Any]]:
        if require_auth:
            self.verify_read_token(token)
        with self._read_tx() as conn:
            rows = conn.execute(
                """
                SELECT * FROM rooms
                ORDER BY CASE WHEN ball = 'done' THEN 1 ELSE 0 END ASC,
                         updated_at DESC
                """
            ).fetchall()
            return [self._build_room_view(conn, row, include_turns=False) for row in rows]

    def list_rooms_snapshot(
        self,
        token: str | None = None,
        require_auth: bool = False,
    ) -> tuple[int, list[dict[str, Any]]]:
        """Read global event_seq and all room summaries in one consistent read transaction."""
        if require_auth:
            self.verify_read_token(token)
        with self._read_tx() as conn:
            seq_row = conn.execute(
                "SELECT COALESCE(MAX(event_seq), 0) AS m FROM room_events"
            ).fetchone()
            seq = int(seq_row["m"]) if seq_row is not None else 0
            rows = conn.execute(
                """
                SELECT * FROM rooms
                ORDER BY CASE WHEN ball = 'done' THEN 1 ELSE 0 END ASC,
                         updated_at DESC
                """
            ).fetchall()
            views = [self._build_room_view(conn, row, include_turns=False) for row in rows]
            return seq, views

    def get_room(
        self,
        room_id: str,
        token: str | None = None,
        require_auth: bool = False,
    ) -> dict[str, Any]:
        if require_auth:
            self.verify_read_token(token)
        with self._read_tx() as conn:
            row = conn.execute(
                "SELECT * FROM rooms WHERE room_id = ?", (room_id,)
            ).fetchone()
            if row is None:
                raise NotFoundError(f"room not found: {room_id}")
            return self._build_room_view(conn, row, include_turns=True)

    def get_room_snapshot(
        self,
        room_id: str,
        token: str | None = None,
        require_auth: bool = False,
    ) -> tuple[int, dict[str, Any]]:
        """Read global event_seq and a full room view in one consistent read transaction."""
        if require_auth:
            self.verify_read_token(token)
        with self._read_tx() as conn:
            seq_row = conn.execute(
                "SELECT COALESCE(MAX(event_seq), 0) AS m FROM room_events"
            ).fetchone()
            seq = int(seq_row["m"]) if seq_row is not None else 0
            row = conn.execute(
                "SELECT * FROM rooms WHERE room_id = ?", (room_id,)
            ).fetchone()
            if row is None:
                raise NotFoundError(f"room not found: {room_id}")
            view = self._build_room_view(conn, row, include_turns=True)
            return max(seq, int(view["event_seq"])), view

    def current_event_seq(self) -> int:
        with self._read_tx() as conn:
            row = conn.execute("SELECT COALESCE(MAX(event_seq), 0) AS m FROM room_events").fetchone()
            return int(row["m"]) if row is not None else 0

    def events_since_or_reset(
        self,
        after_seq: int,
        room_id: str | None = None,
        include_turns: bool = False,
        *,
        project_id: str | None = None,
    ) -> tuple[bool, int, Any, list[dict[str, Any]]]:
        """Replay historical events after `after_seq`, or signal a fresh snapshot reset if legacy rows lack snapshots."""
        with self._read_tx() as conn:
            if project_id is not None:
                rows = conn.execute(
                    """
                    SELECT event_seq, room_id, project_id, event_type, snapshot_json, project_snapshot_json
                    FROM room_events
                    WHERE project_id = ? AND event_seq > ?
                    ORDER BY event_seq ASC
                    """,
                    (project_id, after_seq),
                ).fetchall()
                missing_snap = any(not ev["project_snapshot_json"] for ev in rows)
            elif room_id is not None:
                rows = conn.execute(
                    """
                    SELECT event_seq, room_id, project_id, event_type, snapshot_json, project_snapshot_json
                    FROM room_events
                    WHERE room_id = ? AND event_seq > ?
                    ORDER BY event_seq ASC
                    """,
                    (room_id, after_seq),
                ).fetchall()
                missing_snap = any(not ev["snapshot_json"] for ev in rows)
            else:
                rows = conn.execute(
                    """
                    SELECT event_seq, room_id, project_id, event_type, snapshot_json, project_snapshot_json
                    FROM room_events
                    WHERE event_seq > ?
                    ORDER BY event_seq ASC
                    """,
                    (after_seq,),
                ).fetchall()
                missing_snap = any(
                    (not ev["snapshot_json"] and not ev["project_snapshot_json"]) for ev in rows
                )

            if missing_snap:
                seq_row = conn.execute(
                    "SELECT COALESCE(MAX(event_seq), 0) AS m FROM room_events"
                ).fetchone()
                latest_seq = int(seq_row["m"]) if seq_row is not None else 0
                if project_id is not None:
                    p_row = conn.execute(
                        "SELECT * FROM projects WHERE project_id = ?",
                        (project_id,),
                    ).fetchone()
                    if p_row is None:
                        raise NotFoundError(f"project not found: {project_id}")
                    p_snap = self._build_project_view(
                        conn,
                        p_row,
                        include_details=True,
                        include_artifact_content=False,
                    )
                    return True, max(latest_seq, int(p_snap["event_seq"])), p_snap, []
                if room_id is not None:
                    r_row = conn.execute(
                        "SELECT * FROM rooms WHERE room_id = ?", (room_id,)
                    ).fetchone()
                    if r_row is None:
                        raise NotFoundError(f"room not found: {room_id}")
                    room_snap = self._build_room_view(conn, r_row, include_turns=True)
                    return True, max(latest_seq, int(room_snap["event_seq"])), room_snap, []
                all_rows = conn.execute(
                    """
                    SELECT * FROM rooms
                    ORDER BY CASE WHEN ball = 'done' THEN 1 ELSE 0 END ASC,
                             updated_at DESC
                    """
                ).fetchall()
                rooms_snap = [self._build_room_view(conn, r, include_turns=False) for r in all_rows]
                return True, latest_seq, rooms_snap, []

            results: list[dict[str, Any]] = []
            for ev in rows:
                item: dict[str, Any] = {
                    "event_seq": int(ev["event_seq"]),
                    "event_type": ev["event_type"],
                }
                if ev["snapshot_json"]:
                    snap_obj = json.loads(ev["snapshot_json"])
                    item["room"] = self._hydrate_historical_snapshot(
                        conn, snap_obj, include_turns=include_turns
                    )
                if ev["project_snapshot_json"]:
                    psnap_obj = json.loads(ev["project_snapshot_json"])
                    p_hydrated = self._hydrate_historical_project_snapshot(
                        conn, psnap_obj, include_details=include_turns
                    )
                    item["project"] = p_hydrated
                    if "room" not in item and p_hydrated.get("active_room") is not None:
                        item["room"] = p_hydrated["active_room"]
                results.append(item)
            return False, after_seq, None, results

    def events_since(
        self,
        after_seq: int,
        room_id: str | None = None,
        include_turns: bool = False,
        *,
        project_id: str | None = None,
    ) -> list[dict[str, Any]]:
        """Return historical room or project update events strictly after after_seq."""
        need_reset, reset_seq, reset_snap, events = self.events_since_or_reset(
            after_seq=after_seq,
            room_id=room_id,
            include_turns=include_turns,
            project_id=project_id,
        )
        if not need_reset:
            return events
        if project_id is not None and isinstance(reset_snap, dict):
            return [
                {
                    "event_seq": reset_seq,
                    "event_type": "snapshot_reset",
                    "project": reset_snap,
                    "room": reset_snap.get("active_room"),
                }
            ]
        if room_id is not None and isinstance(reset_snap, dict):
            return [
                {
                    "event_seq": reset_seq,
                    "event_type": "snapshot_reset",
                    "room": reset_snap,
                }
            ]
        if isinstance(reset_snap, list):
            return [
                {
                    "event_seq": reset_seq,
                    "event_type": "snapshot_reset",
                    "room": item,
                }
                for item in reset_snap
            ]
        return []

    def check_expired_opponent_timeouts(self) -> list[dict[str, Any]]:
        """Emit one-shot `pickup_timeout` (for unclaimed project reviews) or `opponent_timeout` (for 4h silence)."""
        if self._closed or (self.opponent_timeout_sec <= 0 and self.pickup_timeout_sec <= 0):
            return []

        candidate_ids: list[str] = []
        for _attempt in range(4):
            if self._closed:
                return []
            now = self._clock()
            with self._cond:
                gen_before = self._write_gen
                sig_before = self._db_file_signature()
                sig_changed = sig_before != self._deadline_db_sig
                next_dl = self._next_timeout_deadline_ts
            if not sig_changed and (next_dl is None or now < next_dl):
                return []

            opp_cutoff = (now - self.opponent_timeout_sec) if self.opponent_timeout_sec > 0 else None
            pick_cutoff = (now - self.pickup_timeout_sec) if self.pickup_timeout_sec > 0 else None

            candidate_ids = []
            computed_next_dl: float | None = None
            with self._read_tx() as conn:
                if opp_cutoff is not None:
                    opp_rows = conn.execute(
                        """
                        SELECT room_id
                        FROM rooms
                        WHERE ball IN ('developer', 'reviewer')
                          AND timeout_notified_activity_at IS NULL
                          AND (ball = 'reviewer' OR turn_count > 0 OR (developer_client != '' AND reviewer_client != ''))
                          AND COALESCE(
                              ball_activity_at,
                              CASE
                                  WHEN ball_claimed_turn_seq = turn_count THEN ball_claimed_at
                                  ELSE NULL
                              END,
                              ball_updated_at
                          ) <= ?
                        """,
                        (opp_cutoff,),
                    ).fetchall()
                    for r in opp_rows:
                        rid = str(r["room_id"])
                        if rid not in candidate_ids:
                            candidate_ids.append(rid)

                if pick_cutoff is not None:
                    pick_rows = conn.execute(
                        """
                        SELECT room_id
                        FROM rooms
                        WHERE project_id IS NOT NULL
                          AND ball IN ('developer', 'reviewer')
                          AND ball_claimed_turn_seq IS NULL
                          AND pickup_notified_activity_at IS NULL
                          AND timeout_notified_activity_at IS NULL
                          AND ball_updated_at <= ?
                        """,
                        (pick_cutoff,),
                    ).fetchall()
                    for r in pick_rows:
                        rid = str(r["room_id"])
                        if rid not in candidate_ids:
                            candidate_ids.append(rid)

                if not candidate_ids:
                    computed_next_dl = self._compute_next_timeout_deadline(conn)

            if candidate_ids:
                break

            self._on_empty_timeout_scan()
            with self._cond:
                curr_sig_after = self._db_file_signature()
                if self._write_gen == gen_before and curr_sig_after == sig_before:
                    self._next_timeout_deadline_ts = computed_next_dl
                    self._deadline_db_sig = sig_before
                    return []
        else:
            return []

        fired: list[dict[str, Any]] = []
        opp_label = _format_timeout_duration(self.opponent_timeout_sec) if self.opponent_timeout_sec > 0 else ""
        pick_label = _format_timeout_duration(self.pickup_timeout_sec) if self.pickup_timeout_sec > 0 else ""

        with self._cond:
            if self._closed:
                return []
            now = self._clock()
            opp_cutoff = (now - self.opponent_timeout_sec) if self.opponent_timeout_sec > 0 else None
            pick_cutoff = (now - self.pickup_timeout_sec) if self.pickup_timeout_sec > 0 else None
            conn = self._connect()
            try:
                conn.execute("BEGIN IMMEDIATE")
                for room_id in candidate_ids:
                    room_row = conn.execute(
                        "SELECT * FROM rooms WHERE room_id = ?",
                        (room_id,),
                    ).fetchone()
                    if room_row is None:
                        continue
                    ball = room_row["ball"]
                    cur_turn = int(room_row["turn_count"])
                    if ball not in ("developer", "reviewer"):
                        continue

                    proj_id: str | None = room_row["project_id"]
                    rev_num = int(room_row["review_number"] or 0) if proj_id else 0
                    raw_claimed_seq = room_row["ball_claimed_turn_seq"]
                    claimed_seq = int(raw_claimed_seq) if raw_claimed_seq is not None else None
                    raw_claimed_at = room_row["ball_claimed_at"]
                    claimed_at = (
                        float(raw_claimed_at)
                        if (raw_claimed_at is not None and claimed_seq == cur_turn)
                        else None
                    )
                    raw_act = room_row["ball_activity_at"]
                    hand_off_at = float(room_row["ball_updated_at"])
                    eff_act = (
                        float(raw_act)
                        if raw_act is not None
                        else (claimed_at if claimed_at is not None else hand_off_at)
                    )

                    fire_kind: str | None = None
                    if (
                        opp_cutoff is not None
                        and room_row["timeout_notified_activity_at"] is None
                        and (
                            ball == "reviewer"
                            or cur_turn > 0
                            or (bool(room_row["developer_client"]) and bool(room_row["reviewer_client"]))
                        )
                        and eff_act <= opp_cutoff
                    ):
                        fire_kind = "opponent_timeout"
                    elif (
                        pick_cutoff is not None
                        and proj_id is not None
                        and claimed_seq is None
                        and room_row["pickup_notified_activity_at"] is None
                        and room_row["timeout_notified_activity_at"] is None
                        and hand_off_at <= pick_cutoff
                    ):
                        fire_kind = "pickup_timeout"

                    if fire_kind is None:
                        continue

                    waiting_target = "author" if ball == "reviewer" else "reviewer"
                    opponent_name = (
                        (room_row["reviewer_client"] or "Ревьюер")
                        if ball == "reviewer"
                        else (room_row["developer_client"] or "Автор")
                    )
                    if fire_kind == "pickup_timeout":
                        msg_text = (
                            f"Не подтверждено начало работы ({pick_label}) в проекте /p/{proj_id}: "
                            f"{opponent_name} ещё не вызвал progress по ревью № {rev_num}. "
                            f"Проверьте чат {opponent_name} по ссылке /p/{proj_id}."
                        )
                        req_id = f"sys-pickup-t{cur_turn}-{int(round(hand_off_at * 1000))}"
                    else:
                        proj_hint = f" (проект /p/{proj_id})" if proj_id else ""
                        msg_text = (
                            f"Тайм-аут ожидания ({opp_label}){proj_hint}: от {opponent_name} нет ответа. "
                            "Проверьте, жив ли чат оппонента — возможно, закончились токены "
                            "или сессия перезагрузилась."
                        )
                        req_id = f"sys-timeout-t{cur_turn}-{int(round(eff_act * 1000))}"

                    p_hash = _payload_digest(
                        {
                            "v": 2,
                            "kind": fire_kind,
                            "target_role": waiting_target,
                            "text": msg_text,
                        }
                    )
                    if proj_id:
                        existing_msg = conn.execute(
                            "SELECT message_id FROM operator_messages WHERE project_id = ? AND request_id = ?",
                            (proj_id, req_id),
                        ).fetchone()
                    else:
                        existing_msg = conn.execute(
                            "SELECT message_id FROM operator_messages WHERE room_id = ? AND project_id IS NULL AND request_id = ?",
                            (room_id, req_id),
                        ).fetchone()
                    if existing_msg is not None:
                        msg_id = int(existing_msg["message_id"])
                    else:
                        cur = conn.execute(
                            """
                            INSERT INTO operator_messages (
                                room_id, project_id, after_turn_seq, after_review_number,
                                author_name, target_role, message_kind,
                                text, request_id, payload_hash, created_at
                            ) VALUES (?, ?, ?, ?, 'Сервер', ?, 'opponent_timeout', ?, ?, ?, ?)
                            """,
                            (
                                room_id,
                                proj_id,
                                cur_turn,
                                rev_num,
                                waiting_target,
                                msg_text,
                                req_id,
                                p_hash,
                                now,
                            ),
                        )
                        msg_id = int(cur.lastrowid)

                    if fire_kind == "pickup_timeout":
                        conn.execute(
                            """
                            UPDATE rooms
                            SET pickup_notified_activity_at = ?, pickup_timeout_message_id = ?,
                                timeout_kind = CASE
                                    WHEN timeout_notified_activity_at IS NOT NULL THEN 'opponent_timeout'
                                    ELSE 'pickup_timeout'
                                END
                            WHERE room_id = ?
                            """,
                            (hand_off_at, msg_id, room_id),
                        )
                    else:
                        conn.execute(
                            """
                            UPDATE rooms
                            SET timeout_notified_activity_at = ?, timeout_message_id = ?, timeout_kind = 'opponent_timeout'
                            WHERE room_id = ?
                            """,
                            (eff_act, msg_id, room_id),
                        )
                    self._record_event(
                        conn,
                        room_id,
                        fire_kind,
                        now,
                        turn_seq=cur_turn,
                        project_id=proj_id,
                    )
                    updated_room = conn.execute(
                        "SELECT * FROM rooms WHERE room_id = ?",
                        (room_id,),
                    ).fetchone()
                    assert updated_room is not None
                    fired.append(self._build_room_view(conn, updated_room, include_turns=True))
                self._sync_next_timeout_deadline_from_conn(conn)
                conn.execute("COMMIT")
            except Exception:
                if conn.in_transaction:
                    conn.execute("ROLLBACK")
                raise
            finally:
                conn.close()
            self._refresh_deadline_db_sig()
            if fired:
                self._bump_write_gen_and_notify()

        for view in fired:
            LOGGER.warning(
                "timeout_notified kind=%s room_id=%s project_id=%s ball=%s waiting_role=%s msg_id=%s",
                view.get("timeout_kind"),
                view["room_id"],
                view.get("project_id"),
                view["ball"],
                view["timeout_waiting_role"],
                view["timeout_message_id"],
            )
        return fired

    def wait_for_events(
        self,
        after_seq: int,
        timeout_sec: float = 15.0,
        room_id: str | None = None,
        include_turns: bool = False,
        stop_event: threading.Event | None = None,
        abort_check: Callable[[], bool] | None = None,
        *,
        project_id: str | None = None,
    ) -> list[dict[str, Any]]:
        """Block until new events > after_seq arrive without polling SQLite on idle ticks."""
        if self._closed or (stop_event and stop_event.is_set()) or (abort_check and abort_check()):
            return []

        self.check_expired_opponent_timeouts()
        with self._cond:
            seen_gen = self._write_gen
        seen_sig = self._db_file_signature()
        immediate = self.events_since(
            after_seq,
            room_id=room_id,
            project_id=project_id,
            include_turns=include_turns,
        )
        if immediate or timeout_sec <= 0:
            return immediate

        deadline = time.monotonic() + timeout_sec
        pos_timeouts = [t for t in (self.opponent_timeout_sec, self.pickup_timeout_sec) if t > 0]
        min_pos_tmo = min(pos_timeouts) if pos_timeouts else 0.0
        timeout_poll_sec = (
            min(1.0, max(0.03, min_pos_tmo / 2.0))
            if min_pos_tmo > 0
            else 0.5
        )
        next_timeout_check = time.monotonic() + timeout_poll_sec

        while (
            not self._closed
            and not (stop_event and stop_event.is_set())
            and not (abort_check and abort_check())
        ):
            now_mono = time.monotonic()
            if min_pos_tmo > 0 and now_mono >= next_timeout_check:
                self.check_expired_opponent_timeouts()
                next_timeout_check = time.monotonic() + timeout_poll_sec

            with self._cond:
                curr_sig = self._db_file_signature()
                if self._write_gen != seen_gen or curr_sig != seen_sig:
                    seen_gen = self._write_gen
                    seen_sig = curr_sig
                    found = self.events_since(
                        after_seq,
                        room_id=room_id,
                        project_id=project_id,
                        include_turns=include_turns,
                    )
                    if found:
                        return found

                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    break
                wait_slice = min(remaining, 0.5, max(0.02, next_timeout_check - time.monotonic()))
                self._cond.wait(timeout=wait_slice)

        if not self._closed and not (stop_event and stop_event.is_set()) and not (abort_check and abort_check()):
            fired_end = self.check_expired_opponent_timeouts()
            if fired_end:
                return self.events_since(
                    after_seq,
                    room_id=room_id,
                    project_id=project_id,
                    include_turns=include_turns,
                )
        return []

    @staticmethod
    def _telegram_bot_state_row_to_dict(row: sqlite3.Row) -> dict[str, Any]:
        keys = row.keys()
        return {
            "bot_id": str(row["bot_id"]),
            "chat_id": str(row["chat_id"] or ""),
            "config_chat_id": str(row["config_chat_id"] or "") if "config_chat_id" in keys else "",
            "chat_locked": bool(row["chat_locked"]),
            "owner_user_id": str(row["owner_user_id"] or "") if "owner_user_id" in keys else "",
            "config_owner_user_id": (
                str(row["config_owner_user_id"] or "") if "config_owner_user_id" in keys else ""
            ),
            "pair_code": str(row["pair_code"] or "") if "pair_code" in keys else "",
            "active_message_id": (
                int(row["active_message_id"]) if row["active_message_id"] is not None else None
            ),
            "pending_finalize_message_id": (
                int(row["pending_finalize_message_id"])
                if row["pending_finalize_message_id"] is not None
                else None
            ),
            "last_rendered_hash": str(row["last_rendered_hash"] or ""),
            "last_edit_at": float(row["last_edit_at"] or 0.0),
            "last_event_seq": int(row["last_event_seq"] or 0),
            "next_update_id": int(row["next_update_id"] or 0),
            "avatar_hash": str(row["avatar_hash"] or ""),
            "updated_at": float(row["updated_at"] or 0.0),
        }

    def get_or_init_telegram_bot_state(
        self,
        bot_id: str,
        configured_chat_id: str | None = None,
        configured_owner_user_id: str | None = None,
    ) -> dict[str, Any]:
        clean_bot = str(bot_id).strip()
        has_cfg_chat_arg = configured_chat_id is not None
        has_cfg_owner_arg = configured_owner_user_id is not None
        clean_chat = str(configured_chat_id or "").strip() if has_cfg_chat_arg else ""
        clean_owner = str(configured_owner_user_id or "").strip() if has_cfg_owner_arg else ""
        if has_cfg_chat_arg and not clean_owner and clean_chat and clean_chat.isdigit():
            clean_owner = clean_chat
        now = self._clock()
        with self._cond:
            conn = self._connect()
            try:
                conn.execute("BEGIN IMMEDIATE")
                row = conn.execute(
                    "SELECT * FROM telegram_bot_state WHERE bot_id = ?",
                    (clean_bot,),
                ).fetchone()
                if row is None:
                    max_ev = conn.execute(
                        "SELECT COALESCE(MAX(event_seq), 0) AS m FROM room_events"
                    ).fetchone()
                    init_seq = int(max_ev["m"]) if max_ev is not None else 0
                    new_pair = secrets.token_hex(5)
                    conn.execute(
                        """
                        INSERT INTO telegram_bot_state (
                            bot_id, chat_id, config_chat_id, chat_locked,
                            owner_user_id, config_owner_user_id, pair_code,
                            active_message_id, pending_finalize_message_id,
                            last_rendered_hash, last_edit_at, last_event_seq, next_update_id, avatar_hash, updated_at
                        ) VALUES (?, ?, ?, ?, ?, ?, ?, NULL, NULL, '', 0, ?, 0, '', ?)
                        """,
                        (
                            clean_bot,
                            clean_chat,
                            clean_chat,
                            1 if clean_chat else 0,
                            clean_owner,
                            clean_owner,
                            new_pair,
                            init_seq,
                            now,
                        ),
                    )
                else:
                    cur_chat = str(row["chat_id"] or "")
                    cur_cfg_chat = str(row["config_chat_id"] or "")
                    cur_locked = bool(row["chat_locked"])
                    cur_owner = str(row["owner_user_id"] or "")
                    cur_cfg_owner = str(row["config_owner_user_id"] or "")
                    cur_pair = str(row["pair_code"] or "") or secrets.token_hex(5)

                    next_chat = cur_chat
                    next_cfg_chat = cur_cfg_chat
                    next_locked = cur_locked
                    if has_cfg_chat_arg:
                        if clean_chat:
                            next_chat = clean_chat
                            next_cfg_chat = clean_chat
                            next_locked = True
                        elif cur_cfg_chat:
                            # Root removed TELEGRAM_CHAT from telegram.conf: unlock until owner binds a target.
                            next_chat = ""
                            next_cfg_chat = ""
                            next_locked = False

                    next_owner = cur_owner
                    next_cfg_owner = cur_cfg_owner
                    if has_cfg_owner_arg or (has_cfg_chat_arg and clean_chat.isdigit()):
                        if clean_owner:
                            next_owner = clean_owner
                            next_cfg_owner = clean_owner
                        elif has_cfg_owner_arg and cur_cfg_owner:
                            next_owner = ""
                            next_cfg_owner = ""

                    changed_chat = next_chat != cur_chat
                    if (
                        changed_chat
                        or next_cfg_chat != cur_cfg_chat
                        or next_locked != cur_locked
                        or next_owner != cur_owner
                        or next_cfg_owner != cur_cfg_owner
                        or cur_pair != str(row["pair_code"] or "")
                    ):
                        conn.execute(
                            """
                            UPDATE telegram_bot_state
                            SET chat_id = ?,
                                config_chat_id = ?,
                                chat_locked = ?,
                                owner_user_id = ?,
                                config_owner_user_id = ?,
                                pair_code = ?,
                                active_message_id = CASE WHEN ? THEN NULL ELSE active_message_id END,
                                pending_finalize_message_id = CASE WHEN ? THEN NULL ELSE pending_finalize_message_id END,
                                last_rendered_hash = CASE WHEN ? THEN '' ELSE last_rendered_hash END,
                                updated_at = ?
                            WHERE bot_id = ?
                            """,
                            (
                                next_chat,
                                next_cfg_chat,
                                1 if next_locked else 0,
                                next_owner,
                                next_cfg_owner,
                                cur_pair,
                                1 if changed_chat else 0,
                                1 if changed_chat else 0,
                                1 if changed_chat else 0,
                                now,
                                clean_bot,
                            ),
                        )
                out_row = conn.execute(
                    "SELECT * FROM telegram_bot_state WHERE bot_id = ?",
                    (clean_bot,),
                ).fetchone()
                assert out_row is not None
                out = self._telegram_bot_state_row_to_dict(out_row)
                conn.execute("COMMIT")
                return out
            except Exception:
                if conn.in_transaction:
                    conn.execute("ROLLBACK")
                raise
            finally:
                conn.close()

    def list_telegram_pending_candidates(self, bot_id: str) -> list[dict[str, Any]]:
        with self._read_tx() as conn:
            rows = conn.execute(
                """
                SELECT * FROM telegram_pending_candidates
                WHERE bot_id = ?
                ORDER BY seen_at DESC
                """,
                (str(bot_id).strip(),),
            ).fetchall()
            return [
                {
                    "chat_id": str(r["chat_id"]),
                    "chat_type": str(r["chat_type"] or ""),
                    "chat_title": str(r["chat_title"] or ""),
                    "from_user_id": str(r["from_user_id"] or ""),
                    "from_label": str(r["from_label"] or ""),
                    "seen_at": float(r["seen_at"]),
                }
                for r in rows
            ]

    def bind_telegram_owner_and_chat(
        self,
        bot_id: str,
        *,
        chat_id: str = "",
        owner_user_id: str = "",
        configured_chat_id: str | None = None,
        configured_owner_user_id: str | None = None,
    ) -> dict[str, Any]:
        """Confirm Telegram destination chat and/or owner user ID via trusted Web UI or local CLI."""
        clean_bot = str(bot_id).strip()
        req_chat = str(chat_id or "").strip()
        req_owner = str(owner_user_id or "").strip()
        if req_chat and not re.match(r"^(?:@[A-Za-z0-9_]{4,}|-?[0-9]{3,25})$", req_chat):
            raise ValidationError("invalid Telegram chat_id format")
        if req_owner and not re.match(r"^[0-9]{3,25}$", req_owner):
            raise ValidationError("owner_user_id must be a positive numeric Telegram user ID")
        if not req_chat and not req_owner:
            raise ValidationError("at least one of chat_id or owner_user_id is required")

        self.get_or_init_telegram_bot_state(
            clean_bot,
            configured_chat_id=configured_chat_id,
            configured_owner_user_id=configured_owner_user_id,
        )
        now = self._clock()
        with self._cond:
            conn = self._connect()
            try:
                conn.execute("BEGIN IMMEDIATE")
                row = conn.execute(
                    "SELECT * FROM telegram_bot_state WHERE bot_id = ?",
                    (clean_bot,),
                ).fetchone()
                assert row is not None
                cur_chat = str(row["chat_id"] or "")
                cur_cfg_chat = str(row["config_chat_id"] or "")
                cur_owner = str(row["owner_user_id"] or "")
                cur_cfg_owner = str(row["config_owner_user_id"] or "")
                if cur_cfg_chat and req_chat and req_chat != cur_cfg_chat:
                    raise ConflictError(
                        "telegram_chat_pinned_in_config",
                        "TELEGRAM_CHAT is pinned in telegram.conf; edit telegram.conf to change destination chat",
                    )
                if cur_cfg_owner and req_owner and req_owner != cur_cfg_owner:
                    raise ConflictError(
                        "telegram_owner_pinned_in_config",
                        "TELEGRAM_OWNER_ID is pinned in telegram.conf; edit telegram.conf to change owner_user_id",
                    )
                next_chat = cur_cfg_chat or req_chat or cur_chat
                eff_req_owner = req_owner or (req_chat if req_chat.isdigit() else "")
                next_owner = cur_cfg_owner or eff_req_owner or cur_owner
                next_locked = bool(next_chat)
                changed_chat = next_chat != cur_chat
                new_pair = secrets.token_hex(5)
                conn.execute(
                    """
                    UPDATE telegram_bot_state
                    SET chat_id = ?,
                        chat_locked = ?,
                        owner_user_id = ?,
                        pair_code = ?,
                        active_message_id = CASE WHEN ? THEN NULL ELSE active_message_id END,
                        pending_finalize_message_id = CASE WHEN ? THEN NULL ELSE pending_finalize_message_id END,
                        last_rendered_hash = CASE WHEN ? THEN '' ELSE last_rendered_hash END,
                        updated_at = ?
                    WHERE bot_id = ?
                    """,
                    (
                        next_chat,
                        1 if next_locked else 0,
                        next_owner,
                        new_pair,
                        1 if changed_chat else 0,
                        1 if changed_chat else 0,
                        1 if changed_chat else 0,
                        now,
                        clean_bot,
                    ),
                )
                if next_locked:
                    conn.execute(
                        "DELETE FROM telegram_pending_candidates WHERE bot_id = ?",
                        (clean_bot,),
                    )
                out_row = conn.execute(
                    "SELECT * FROM telegram_bot_state WHERE bot_id = ?",
                    (clean_bot,),
                ).fetchone()
                assert out_row is not None
                out = self._telegram_bot_state_row_to_dict(out_row)
                conn.execute("COMMIT")
            except Exception:
                if conn.in_transaction:
                    conn.execute("ROLLBACK")
                raise
            finally:
                conn.close()
        self.notify_all()
        return out

    def list_telegram_events_since(
        self,
        after_seq: int,
        limit: int = 64,
        max_seq: int | None = None,
    ) -> list[dict[str, Any]]:
        with self._read_tx() as conn:
            if max_seq is not None:
                rows = conn.execute(
                    """
                    SELECT event_seq, room_id, project_id, event_type, turn_seq,
                           snapshot_json, project_snapshot_json, created_at
                    FROM room_events
                    WHERE event_seq > ? AND event_seq <= ?
                    ORDER BY event_seq ASC
                    LIMIT ?
                    """,
                    (int(after_seq), int(max_seq), max(1, int(limit))),
                ).fetchall()
            else:
                rows = conn.execute(
                    """
                    SELECT event_seq, room_id, project_id, event_type, turn_seq,
                           snapshot_json, project_snapshot_json, created_at
                    FROM room_events
                    WHERE event_seq > ?
                    ORDER BY event_seq ASC
                    LIMIT ?
                    """,
                    (int(after_seq), max(1, int(limit))),
                ).fetchall()
            out: list[dict[str, Any]] = []
            for r in rows:
                room_snap: dict[str, Any] | None = None
                if r["snapshot_json"]:
                    try:
                        parsed_r = json.loads(r["snapshot_json"])
                        if isinstance(parsed_r, dict):
                            room_snap = parsed_r
                    except Exception:
                        room_snap = None
                proj_snap: dict[str, Any] | None = None
                if r["project_snapshot_json"]:
                    try:
                        parsed_p = json.loads(r["project_snapshot_json"])
                        if isinstance(parsed_p, dict):
                            proj_snap = parsed_p
                    except Exception:
                        proj_snap = None
                turn_dict: dict[str, Any] | None = None
                if r["room_id"] and r["turn_seq"] is not None:
                    t_row = conn.execute(
                        "SELECT * FROM turns WHERE room_id = ? AND seq = ?",
                        (str(r["room_id"]), int(r["turn_seq"])),
                    ).fetchone()
                    if t_row is not None:
                        turn_dict = self._turn_row_to_dict(t_row, include_details=True)
                out.append(
                    {
                        "event_seq": int(r["event_seq"]),
                        "room_id": r["room_id"],
                        "project_id": r["project_id"],
                        "event_type": str(r["event_type"]),
                        "turn_seq": int(r["turn_seq"]) if r["turn_seq"] is not None else None,
                        "room": room_snap,
                        "project": proj_snap,
                        "turn": turn_dict,
                        "created_at": float(r["created_at"]),
                    }
                )
            return out

    def get_telegram_message_target(
        self,
        bot_id: str,
        chat_id: str,
        message_id: int,
    ) -> dict[str, Any] | None:
        with self._read_tx() as conn:
            row = conn.execute(
                """
                SELECT * FROM telegram_message_targets
                WHERE bot_id = ? AND chat_id = ? AND message_id = ?
                """,
                (str(bot_id), str(chat_id), int(message_id)),
            ).fetchone()
            if row is None:
                return None
            keys = row.keys()
            return {
                "bot_id": str(row["bot_id"]),
                "chat_id": str(row["chat_id"]),
                "message_id": int(row["message_id"]),
                "target_kind": str(row["target_kind"]),
                "project_id": row["project_id"],
                "room_id": row["room_id"],
                "ask_turn_seq": int(row["ask_turn_seq"]) if row["ask_turn_seq"] is not None else None,
                "ask_role": row["ask_role"],
                "options": [str(x) for x in _safe_json_list(row["options_json"])],
                "recommendation": str(row["recommendation"] or ""),
                "header_html": str(row["header_html"] or ""),
                "reply_markup": str(row["reply_markup"] or ""),
                "is_deleted": bool(row["is_deleted"]) if "is_deleted" in keys else False,
                "needs_finalize": bool(row["needs_finalize"]) if "needs_finalize" in keys else False,
                "created_at": float(row["created_at"]),
            }

    def has_telegram_question_target(
        self,
        bot_id: str,
        chat_id: str,
        room_id: str,
        ask_turn_seq: int,
        ask_role: str,
    ) -> bool:
        with self._read_tx() as conn:
            row = conn.execute(
                """
                SELECT 1 FROM telegram_message_targets
                WHERE bot_id = ?
                  AND chat_id = ?
                  AND target_kind = 'ask_operator'
                  AND room_id = ?
                  AND ask_turn_seq = ?
                  AND ask_role = ?
                  AND COALESCE(is_deleted, 0) = 0
                LIMIT 1
                """,
                (
                    str(bot_id).strip(),
                    str(chat_id).strip(),
                    str(room_id).strip(),
                    int(ask_turn_seq),
                    str(ask_role).strip(),
                ),
            ).fetchone()
            return row is not None

    def record_telegram_stall_alert(
        self,
        bot_id: str,
        target_key: str,
        episode_anchor_ts: float,
        event_seq: int = 0,
    ) -> None:
        now = self._clock()
        with self._cond:
            conn = self._connect()
            try:
                conn.execute("BEGIN IMMEDIATE")
                conn.execute(
                    """
                    INSERT OR IGNORE INTO telegram_stall_alerts (
                        bot_id, target_key, episode_anchor_ts, event_seq, alerted_at
                    ) VALUES (?, ?, ?, ?, ?)
                    """,
                    (str(bot_id).strip(), str(target_key), round(float(episode_anchor_ts), 3), int(event_seq), now),
                )
                conn.execute("COMMIT")
            except Exception:
                if conn.in_transaction:
                    conn.execute("ROLLBACK")
                raise
            finally:
                conn.close()

    def is_telegram_stall_episode_alerted(
        self,
        bot_id: str,
        target_key: str,
        episode_anchor_ts: float,
    ) -> bool:
        anchor_key = round(float(episode_anchor_ts), 3)
        with self._read_tx() as conn:
            row = conn.execute(
                """
                SELECT 1 FROM telegram_stall_alerts
                WHERE bot_id = ? AND target_key = ? AND episode_anchor_ts = ?
                """,
                (str(bot_id), str(target_key), anchor_key),
            ).fetchone()
            return row is not None

    def record_telegram_sent_message(
        self,
        *,
        bot_id: str,
        chat_id: str,
        message_id: int,
        target_kind: str,
        rendered_hash: str,
        last_event_seq: int,
        header_html: str,
        reply_markup: str = "",
        project_id: str | None = None,
        room_id: str | None = None,
        ask_turn_seq: int | None = None,
        ask_role: str | None = None,
        options: list[str] | None = None,
        recommendation: str = "",
        stall_episode: tuple[str, float] | None = None,
        make_active_board: bool = True,
    ) -> dict[str, Any]:
        clean_bot = str(bot_id).strip()
        clean_chat = str(chat_id).strip()
        msg_id_int = int(message_id)
        now = self._clock()
        opts_json = json.dumps(list(options or []), ensure_ascii=False, separators=(",", ":"))
        with self._cond:
            conn = self._connect()
            try:
                conn.execute("BEGIN IMMEDIATE")
                conn.execute(
                    """
                    INSERT OR REPLACE INTO telegram_message_targets (
                        bot_id, chat_id, message_id, target_kind, project_id, room_id,
                        ask_turn_seq, ask_role, options_json, recommendation, header_html,
                        reply_markup, is_deleted, needs_finalize, created_at
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 0, 0, ?)
                    """,
                    (
                        clean_bot,
                        clean_chat,
                        msg_id_int,
                        str(target_kind),
                        project_id,
                        room_id,
                        int(ask_turn_seq) if ask_turn_seq is not None else None,
                        str(ask_role) if ask_role else None,
                        opts_json,
                        str(recommendation or ""),
                        str(header_html or ""),
                        reply_markup,
                        now,
                    ),
                )
                if stall_episode is not None:
                    t_key, ep_anchor = stall_episode
                    conn.execute(
                        """
                        INSERT OR IGNORE INTO telegram_stall_alerts (
                            bot_id, target_key, episode_anchor_ts, event_seq, alerted_at
                        ) VALUES (?, ?, ?, ?, ?)
                        """,
                        (clean_bot, str(t_key), round(float(ep_anchor), 3), int(last_event_seq), now),
                    )
                st_row = conn.execute(
                    "SELECT * FROM telegram_bot_state WHERE bot_id = ?",
                    (clean_bot,),
                ).fetchone()
                is_current_dest = (
                    True
                    if st_row is None
                    else (bool(st_row["chat_locked"]) and str(st_row["chat_id"] or "") == clean_chat)
                )
                prev_active: int | None = None
                if is_current_dest and st_row is not None and st_row["active_message_id"] is not None:
                    cand_prev = int(st_row["active_message_id"])
                    if cand_prev != msg_id_int:
                        prev_active = cand_prev
                if make_active_board and is_current_dest:
                    if prev_active is not None:
                        conn.execute(
                            """
                            UPDATE telegram_message_targets
                            SET needs_finalize = 1
                            WHERE bot_id = ? AND chat_id = ? AND message_id = ?
                              AND COALESCE(is_deleted, 0) = 0
                            """,
                            (clean_bot, clean_chat, prev_active),
                        )
                    if st_row is None:
                        conn.execute(
                            """
                            INSERT INTO telegram_bot_state (
                                bot_id, chat_id, config_chat_id, chat_locked,
                                owner_user_id, config_owner_user_id, pair_code,
                                active_message_id, pending_finalize_message_id,
                                last_rendered_hash, last_edit_at, last_event_seq, next_update_id, avatar_hash, updated_at
                            ) VALUES (?, ?, '', 1, '', '', ?, ?, NULL, ?, ?, ?, 0, '', ?)
                            """,
                            (
                                clean_bot,
                                clean_chat,
                                secrets.token_hex(5),
                                msg_id_int,
                                rendered_hash,
                                now,
                                int(last_event_seq),
                                now,
                            ),
                        )
                    else:
                        next_seq = max(int(st_row["last_event_seq"] or 0), int(last_event_seq))
                        same_active = (
                            st_row["active_message_id"] is not None
                            and int(st_row["active_message_id"]) == msg_id_int
                        )
                        next_edit_at = float(st_row["last_edit_at"] or 0.0) if same_active else now
                        conn.execute(
                            """
                            UPDATE telegram_bot_state
                            SET active_message_id = ?,
                                pending_finalize_message_id = ?,
                                last_rendered_hash = ?,
                                last_edit_at = ?,
                                last_event_seq = ?,
                                updated_at = ?
                            WHERE bot_id = ?
                            """,
                            (
                                msg_id_int,
                                prev_active,
                                rendered_hash,
                                next_edit_at,
                                next_seq,
                                now,
                                clean_bot,
                            ),
                        )
                elif st_row is not None and int(last_event_seq) > int(st_row["last_event_seq"] or 0):
                    conn.execute(
                        """
                        UPDATE telegram_bot_state
                        SET last_event_seq = MAX(last_event_seq, ?), updated_at = ?
                        WHERE bot_id = ?
                        """,
                        (int(last_event_seq), now, clean_bot),
                    )
                out_row = conn.execute(
                    "SELECT * FROM telegram_bot_state WHERE bot_id = ?",
                    (clean_bot,),
                ).fetchone()
                assert out_row is not None
                out_state = self._telegram_bot_state_row_to_dict(out_row)
                out_state["destination_changed"] = bool(make_active_board and not is_current_dest)
                conn.execute("COMMIT")
                return out_state
            except Exception:
                if conn.in_transaction:
                    conn.execute("ROLLBACK")
                raise
            finally:
                conn.close()

    def finished_telegram_questions(self, bot_id: str, chat_id: str) -> list[dict[str, Any]]:
        """Find keyboards to retire, including answers received while the worker was offline."""
        finished = []
        with self._read_tx() as conn:
            targets = conn.execute(
                """
                SELECT m.message_id, m.project_id, m.room_id, m.ask_turn_seq, m.ask_role,
                       t.summary_primary, r.ball, r.turn_count, m.options_json
                FROM telegram_message_targets m
                JOIN rooms r ON r.room_id = m.room_id
                JOIN turns t ON t.room_id = m.room_id AND t.seq = m.ask_turn_seq
                WHERE m.bot_id = ? AND m.chat_id = ? AND m.target_kind = 'ask_operator'
                  AND m.is_deleted = 0 AND m.reply_markup != '' AND m.reply_markup != '{"inline_keyboard":[]}'
                """,
                (bot_id, chat_id),
            )
            for target in targets:
                role = target["ask_role"]
                seq = target["ask_turn_seq"]
                answer = self._operator_answer_for_turn(conn, target["room_id"], seq, role)
                expected_ball = "operator_dev" if role == "author" else "operator_rev"
                if not answer and target["turn_count"] == seq and target["ball"] == expected_ball:
                    continue
                choice = None
                choice_text = ""
                if answer and str(answer["request_id"]).startswith(f"tg-upd-{bot_id}-"):
                    for index, option in enumerate(_safe_json_list(target["options_json"]), 1):
                        if answer["text"].split("\n", 1)[0] == f"Выбран вариант {index}: {option}":
                            choice, choice_text = index, option
                            break
                finished.append(dict(target, answered=bool(answer), choice=choice, choice_text=choice_text))
        return finished

    def retire_telegram_keyboard(self, bot_id: str, chat_id: str, message_id: int, header_html: str) -> None:
        # A previous message needs a retryable edit. The live board picks up its header on refresh.
        with self._cond:
            conn = self._connect()
            try:
                conn.execute(
                    """
                    UPDATE telegram_message_targets
                    SET reply_markup = '{"inline_keyboard":[]}', header_html = ?, needs_finalize = 1
                    WHERE bot_id = ? AND chat_id = ? AND message_id = ? AND target_kind = 'ask_operator'
                    """,
                    (header_html, bot_id, chat_id, message_id),
                )
                conn.commit()
            finally:
                conn.close()

    def list_telegram_unfinalized_targets(
        self,
        bot_id: str,
        chat_id: str,
        exclude_message_id: int | None = None,
    ) -> list[dict[str, Any]]:
        clean_bot = str(bot_id).strip()
        clean_chat = str(chat_id).strip()
        with self._read_tx() as conn:
            st_row = conn.execute(
                "SELECT chat_id, pending_finalize_message_id, active_message_id FROM telegram_bot_state WHERE bot_id = ?",
                (clean_bot,),
            ).fetchone()
            eff_excl = (
                int(exclude_message_id)
                if exclude_message_id is not None
                else (
                    int(st_row["active_message_id"])
                    if st_row is not None and st_row["active_message_id"] is not None
                    else -1
                )
            )
            rows = conn.execute(
                """
                SELECT message_id, header_html, reply_markup
                FROM telegram_message_targets
                WHERE bot_id = ?
                  AND chat_id = ?
                  AND COALESCE(needs_finalize, 0) = 1
                  AND COALESCE(is_deleted, 0) = 0
                  AND message_id != ?
                ORDER BY message_id ASC
                """,
                (clean_bot, clean_chat, eff_excl),
            ).fetchall()
            out = [
                {"message_id": int(r["message_id"]), "header_html": r["header_html"], "reply_markup": r["reply_markup"]}
                for r in rows
            ]
            seen_ids = {item["message_id"] for item in out}
            if (
                st_row is not None
                and str(st_row["chat_id"]) == clean_chat
                and st_row["pending_finalize_message_id"] is not None
                and int(st_row["pending_finalize_message_id"]) != eff_excl
                and int(st_row["pending_finalize_message_id"]) not in seen_ids
            ):
                legacy_mid = int(st_row["pending_finalize_message_id"])
                l_row = conn.execute(
                    """
                    SELECT header_html, reply_markup, COALESCE(is_deleted, 0) AS del_flag
                    FROM telegram_message_targets
                    WHERE bot_id = ? AND chat_id = ? AND message_id = ?
                    """,
                    (clean_bot, clean_chat, legacy_mid),
                ).fetchone()
                if l_row is None or not bool(l_row["del_flag"]):
                    out.append(
                        {
                            "message_id": legacy_mid,
                            "header_html": str(l_row["header_html"] or "") if l_row is not None else "",
                            "reply_markup": str(l_row["reply_markup"] or "") if l_row is not None else "",
                        }
                    )
            return out

    def mark_telegram_target_finalized(
        self,
        bot_id: str,
        chat_id: str,
        finalized_message_id: int,
        *,
        is_deleted: bool = False,
    ) -> None:
        clean_bot = str(bot_id).strip()
        clean_chat = str(chat_id).strip()
        mid_int = int(finalized_message_id)
        now = self._clock()
        with self._cond:
            conn = self._connect()
            try:
                conn.execute("BEGIN IMMEDIATE")
                conn.execute(
                    """
                    UPDATE telegram_message_targets
                    SET needs_finalize = 0,
                        is_deleted = CASE WHEN ? THEN 1 ELSE COALESCE(is_deleted, 0) END
                    WHERE bot_id = ? AND chat_id = ? AND message_id = ?
                    """,
                    (1 if is_deleted else 0, clean_bot, clean_chat, mid_int),
                )
                conn.execute(
                    """
                    UPDATE telegram_bot_state
                    SET pending_finalize_message_id = CASE
                            WHEN pending_finalize_message_id = ? THEN NULL
                            ELSE pending_finalize_message_id
                        END,
                        updated_at = ?
                    WHERE bot_id = ? AND chat_id = ?
                    """,
                    (mid_int, now, clean_bot, clean_chat),
                )
                conn.execute("COMMIT")
            except Exception:
                if conn.in_transaction:
                    conn.execute("ROLLBACK")
                raise
            finally:
                conn.close()

    def clear_telegram_pending_finalize(
        self,
        bot_id: str,
        finalized_message_id: int,
    ) -> None:
        st = self.get_or_init_telegram_bot_state(bot_id)
        self.mark_telegram_target_finalized(
            bot_id,
            str(st.get("chat_id") or ""),
            finalized_message_id,
            is_deleted=False,
        )

    def record_telegram_board_edit(
        self,
        *,
        bot_id: str,
        message_id: int,
        rendered_hash: str,
        last_event_seq: int,
        chat_id: str = "",
    ) -> None:
        clean_chat = str(chat_id or "").strip()
        now = self._clock()
        with self._cond:
            conn = self._connect()
            try:
                conn.execute("BEGIN IMMEDIATE")
                conn.execute(
                    """
                    UPDATE telegram_bot_state
                    SET last_rendered_hash = CASE
                            WHEN (? = '' OR chat_id = ?) AND active_message_id = ? THEN ?
                            ELSE last_rendered_hash
                        END,
                        last_edit_at = CASE
                            WHEN (? = '' OR chat_id = ?) AND active_message_id = ? THEN ?
                            ELSE last_edit_at
                        END,
                        last_event_seq = MAX(last_event_seq, ?),
                        updated_at = ?
                    WHERE bot_id = ?
                    """,
                    (
                        clean_chat,
                        clean_chat,
                        int(message_id),
                        str(rendered_hash),
                        clean_chat,
                        clean_chat,
                        int(message_id),
                        now,
                        int(last_event_seq),
                        now,
                        str(bot_id).strip(),
                    ),
                )
                conn.execute("COMMIT")
            except Exception:
                if conn.in_transaction:
                    conn.execute("ROLLBACK")
                raise
            finally:
                conn.close()

    def advance_telegram_event_seq(self, bot_id: str, last_event_seq: int) -> None:
        now = self._clock()
        with self._cond:
            conn = self._connect()
            try:
                conn.execute("BEGIN IMMEDIATE")
                conn.execute(
                    """
                    UPDATE telegram_bot_state
                    SET last_event_seq = MAX(last_event_seq, ?), updated_at = ?
                    WHERE bot_id = ?
                    """,
                    (int(last_event_seq), now, str(bot_id).strip()),
                )
                conn.execute("COMMIT")
            except Exception:
                if conn.in_transaction:
                    conn.execute("ROLLBACK")
                raise
            finally:
                conn.close()

    def clear_telegram_lost_active_message(
        self,
        bot_id: str,
        lost_message_id: int,
        last_event_seq: int | None = None,
        *,
        chat_id: str = "",
    ) -> None:
        clean_bot = str(bot_id).strip()
        clean_chat = str(chat_id or "").strip()
        mid_int = int(lost_message_id)
        now = self._clock()
        with self._cond:
            conn = self._connect()
            try:
                conn.execute("BEGIN IMMEDIATE")
                eff_chat = clean_chat
                if not eff_chat:
                    st_r = conn.execute(
                        "SELECT chat_id FROM telegram_bot_state WHERE bot_id = ?",
                        (clean_bot,),
                    ).fetchone()
                    if st_r is not None:
                        eff_chat = str(st_r["chat_id"] or "")
                if eff_chat:
                    conn.execute(
                        """
                        UPDATE telegram_message_targets
                        SET is_deleted = 1, needs_finalize = 0
                        WHERE bot_id = ? AND chat_id = ? AND message_id = ?
                        """,
                        (clean_bot, eff_chat, mid_int),
                    )
                if last_event_seq is not None:
                    conn.execute(
                        """
                        UPDATE telegram_bot_state
                        SET active_message_id = CASE
                                WHEN (? = '' OR chat_id = ?) AND active_message_id = ? THEN NULL
                                ELSE active_message_id
                            END,
                            last_rendered_hash = CASE
                                WHEN (? = '' OR chat_id = ?) AND active_message_id = ? THEN ''
                                ELSE last_rendered_hash
                            END,
                            last_event_seq = MAX(last_event_seq, ?),
                            updated_at = ?
                        WHERE bot_id = ?
                        """,
                        (
                            clean_chat,
                            clean_chat,
                            mid_int,
                            clean_chat,
                            clean_chat,
                            mid_int,
                            int(last_event_seq),
                            now,
                            clean_bot,
                        ),
                    )
                else:
                    conn.execute(
                        """
                        UPDATE telegram_bot_state
                        SET active_message_id = NULL, last_rendered_hash = '', updated_at = ?
                        WHERE bot_id = ? AND active_message_id = ? AND (? = '' OR chat_id = ?)
                        """,
                        (now, clean_bot, mid_int, clean_chat, clean_chat),
                    )
                conn.execute("COMMIT")
            except Exception:
                if conn.in_transaction:
                    conn.execute("ROLLBACK")
                raise
            finally:
                conn.close()

    def record_telegram_avatar_hash(self, bot_id: str, avatar_hash: str) -> None:
        now = self._clock()
        with self._cond:
            conn = self._connect()
            try:
                conn.execute("BEGIN IMMEDIATE")
                conn.execute(
                    """
                    UPDATE telegram_bot_state
                    SET avatar_hash = ?, updated_at = ?
                    WHERE bot_id = ?
                    """,
                    (str(avatar_hash), now, str(bot_id).strip()),
                )
                conn.execute("COMMIT")
            except Exception:
                if conn.in_transaction:
                    conn.execute("ROLLBACK")
                raise
            finally:
                conn.close()

    @staticmethod
    def _telegram_button_exists(reply_markup: str, data: str) -> bool:
        try:
            markup = json.loads(reply_markup)
        except (ValueError, TypeError):
            return False
        rows = markup.get("inline_keyboard") if isinstance(markup, dict) else None
        return isinstance(rows, list) and any(
            isinstance(button, dict) and button.get("callback_data") == data
            for row in rows if isinstance(row, list)
            for button in row
        )

    def process_telegram_inbound_update(
        self,
        *,
        bot_id: str,
        allowed_chat_id: str,
        update_id: int,
        update_obj: Mapping[str, Any],
        has_configured_chat: bool = False,
        configured_owner_user_id: str = "",
    ) -> dict[str, Any]:
        """Atomically process one Telegram incoming update and advance `next_update_id` in the same SQLite commit."""
        clean_bot = str(bot_id).strip()
        clean_allowed = str(allowed_chat_id).strip()
        clean_cfg_owner = str(configured_owner_user_id or "").strip()
        upd_int = int(update_id)
        now = self._clock()
        recorded_op = False

        msg_obj = update_obj.get("message")
        if not isinstance(msg_obj, Mapping):
            msg_obj = update_obj.get("channel_post")

        with self._cond:
            conn = self._connect()
            try:
                conn.execute("BEGIN IMMEDIATE")
                st_row = conn.execute(
                    "SELECT * FROM telegram_bot_state WHERE bot_id = ?",
                    (clean_bot,),
                ).fetchone()
                if st_row is not None and upd_int < int(st_row["next_update_id"] or 0):
                    conn.execute("COMMIT")
                    return {"status": "already_processed", "update_id": upd_int}

                cur_locked = bool(st_row["chat_locked"]) if st_row is not None else bool(clean_allowed)
                cur_chat = str(st_row["chat_id"] or "") if st_row is not None else clean_allowed
                eff_allowed = cur_chat if cur_locked else ""
                cur_owner = (
                    str(st_row["owner_user_id"] or "")
                    if (st_row is not None and "owner_user_id" in st_row.keys())
                    else ""
                )
                if clean_cfg_owner:
                    cur_owner = clean_cfg_owner
                elif not cur_owner and eff_allowed and eff_allowed.isdigit():
                    cur_owner = eff_allowed
                cur_pair_code = (
                    str(st_row["pair_code"] or "")
                    if (st_row is not None and "pair_code" in st_row.keys())
                    else ""
                )

                def _advance_offset_in_tx() -> None:
                    if st_row is None:
                        max_ev = conn.execute(
                            "SELECT COALESCE(MAX(event_seq), 0) AS m FROM room_events"
                        ).fetchone()
                        init_seq = int(max_ev["m"]) if max_ev is not None else 0
                        conn.execute(
                            """
                            INSERT INTO telegram_bot_state (
                                bot_id, chat_id, config_chat_id, chat_locked,
                                owner_user_id, config_owner_user_id, pair_code,
                                active_message_id, pending_finalize_message_id,
                                last_rendered_hash, last_edit_at, last_event_seq, next_update_id, avatar_hash, updated_at
                            ) VALUES (?, ?, ?, ?, ?, ?, ?, NULL, NULL, '', 0, ?, ?, '', ?)
                            """,
                            (
                                clean_bot,
                                clean_allowed,
                                clean_allowed if has_configured_chat else "",
                                1 if clean_allowed else 0,
                                cur_owner,
                                clean_cfg_owner,
                                secrets.token_hex(5),
                                init_seq,
                                upd_int + 1,
                                now,
                            ),
                        )
                    else:
                        conn.execute(
                            """
                            UPDATE telegram_bot_state
                            SET next_update_id = MAX(next_update_id, ?), updated_at = ?
                            WHERE bot_id = ?
                            """,
                            (upd_int + 1, now, clean_bot),
                        )

                def _extract_human_sender(src_obj: Mapping[str, Any] | None) -> tuple[str, str]:
                    if not isinstance(src_obj, Mapping):
                        return "", ""
                    f_obj = src_obj.get("from")
                    if not isinstance(f_obj, Mapping) or f_obj.get("is_bot") or f_obj.get("id") is None:
                        return "", ""
                    uid = str(f_obj["id"]).strip()
                    if not uid.isdigit():
                        return "", ""
                    uname = str(f_obj.get("username") or "").strip()
                    fname = " ".join(
                        p
                        for p in (
                            str(f_obj.get("first_name") or "").strip(),
                            str(f_obj.get("last_name") or "").strip(),
                        )
                        if p
                    )
                    lbl = fname or (f"@{uname}" if uname else uid)
                    if fname and uname:
                        lbl = f"{fname} (@{uname})"
                    return uid, lbl

                def _extract_chat_meta(c_obj: Mapping[str, Any] | None) -> tuple[str, str, str]:
                    if not isinstance(c_obj, Mapping) or c_obj.get("id") is None:
                        return "", "", ""
                    cid = str(c_obj["id"]).strip()
                    ctype = str(c_obj.get("type") or "").strip().lower()
                    ctitle = str(c_obj.get("title") or "").strip()
                    uname = str(c_obj.get("username") or "").strip()
                    if not ctitle:
                        ctitle = " ".join(
                            p
                            for p in (
                                str(c_obj.get("first_name") or "").strip(),
                                str(c_obj.get("last_name") or "").strip(),
                            )
                            if p
                        )
                    if uname and f"@{uname}" not in ctitle:
                        ctitle = f"{ctitle} (@{uname})".strip()
                    return cid, ctype, ctitle or cid

                callback = update_obj.get("callback_query")
                if "callback_query" in update_obj:
                    if (
                        not isinstance(callback, Mapping)
                        or not isinstance(callback.get("message"), Mapping)
                        or not callback.get("id")
                        or any(k in update_obj for k in ("message", "channel_post", "my_chat_member"))
                    ):
                        _advance_offset_in_tx()
                        conn.execute("COMMIT")
                        return {"status": "ignored_non_message", "update_id": upd_int}
                    msg_obj = callback["message"]

                # 1. Handle my_chat_member updates (candidate recording when unbound, or owner-authenticated channel migration).
                if not isinstance(msg_obj, Mapping):
                    mcm_obj = update_obj.get("my_chat_member")
                    if isinstance(mcm_obj, Mapping):
                        m_uid, m_ulbl = _extract_human_sender(mcm_obj)
                        m_cid, m_ctype, m_ctitle = _extract_chat_meta(
                            mcm_obj.get("chat") if isinstance(mcm_obj.get("chat"), Mapping) else None
                        )
                        m_new = mcm_obj.get("new_chat_member")
                        m_status = (
                            str(m_new.get("status") or "").strip().lower()
                            if isinstance(m_new, Mapping)
                            else ""
                        )
                        # Never silently redirect an already-confirmed destination chat on my_chat_member
                        # (e.g. admin permission edits in another group); record candidates only for explicit selection.
                        if m_cid and not has_configured_chat and m_cid != cur_chat:
                            if m_status in ("left", "kicked"):
                                conn.execute(
                                    "DELETE FROM telegram_pending_candidates WHERE bot_id = ? AND chat_id = ?",
                                    (clean_bot, m_cid),
                                )
                            elif m_status in ("administrator", "member") and (
                                not cur_owner or not m_uid or m_uid == cur_owner
                            ):
                                conn.execute(
                                    """
                                    INSERT OR REPLACE INTO telegram_pending_candidates (
                                        bot_id, chat_id, chat_type, chat_title, from_user_id, from_label, seen_at
                                    ) VALUES (?, ?, ?, ?, ?, ?, ?)
                                    """,
                                    (clean_bot, m_cid, m_ctype, m_ctitle[:160], m_uid, m_ulbl[:160], now),
                                )
                            _advance_offset_in_tx()
                            conn.execute("COMMIT")
                            return {"status": "recorded_pending_candidate", "update_id": upd_int}
                    _advance_offset_in_tx()
                    conn.execute("COMMIT")
                    return {"status": "ignored_non_message", "update_id": upd_int}

                chat_obj = msg_obj.get("chat")
                incoming_chat_id, incoming_chat_type, incoming_chat_title = _extract_chat_meta(
                    chat_obj if isinstance(chat_obj, Mapping) else None
                )
                if not incoming_chat_id:
                    _advance_offset_in_tx()
                    conn.execute("COMMIT")
                    return {"status": "ignored_non_message", "update_id": upd_int}

                sender_uid, sender_label = _extract_human_sender(callback if callback is not None else msg_obj)
                incoming_username = (
                    str(chat_obj.get("username") or "").strip()
                    if isinstance(chat_obj, Mapping)
                    else ""
                )
                if callback is not None:
                    # The sender of a callback is the person who tapped. The attached message belongs to the bot.
                    source = msg_obj.get("from")
                    card_id = msg_obj.get("message_id")
                    if (
                        not eff_allowed
                        or not cur_owner
                        or sender_uid != cur_owner
                        or incoming_chat_type != "private"
                        or incoming_chat_id != cur_owner
                        or type(card_id) is not int
                        or not 0 < card_id < 2**63
                        or not isinstance(source, Mapping)
                        or str(source.get("id")) != clean_bot
                        or not source.get("is_bot")
                    ):
                        _advance_offset_in_tx()
                        conn.execute("COMMIT")
                        return {"status": "ignored_unauthorized", "update_id": upd_int}
                    callback_data = callback.get("data")
                    if (
                        not isinstance(callback_data, str)
                        or len(callback_data) > 64
                        or not re.fullmatch(r"xr:[A-Za-z0-9._-]+:[1-9][0-9]*:[1-9]", callback_data)
                    ):
                        _advance_offset_in_tx()
                        conn.execute("COMMIT")
                        return {"status": "invalid_option_index", "update_id": upd_int}
                    # Only the validated digit can enter reply parsing. Never process the card's text as a command.
                    trimmed_text = callback_data[-1]
                else:
                    raw_text = msg_obj.get("text")
                    trimmed_text = raw_text.strip() if isinstance(raw_text, str) else ""

                # 2. Trusted one-time `/bind <code>` pairing from Web UI / local CLI.
                m_bind = re.match(
                    r"^/bind(?:@[A-Za-z0-9_]+)?\s+([A-Za-z0-9_-]{4,64})\s*$",
                    trimmed_text,
                    flags=re.IGNORECASE,
                )
                if m_bind is not None and cur_pair_code:
                    submitted_code = m_bind.group(1).strip()
                    if secrets.compare_digest(submitted_code.lower(), cur_pair_code.lower()):
                        if cur_owner and sender_uid and sender_uid != cur_owner:
                            _advance_offset_in_tx()
                            conn.execute("COMMIT")
                            return {"status": "ignored_unauthorized", "update_id": upd_int}
                        if has_configured_chat:
                            next_chat_b = cur_chat
                        elif cur_locked and cur_chat and not cur_owner and incoming_chat_type == "private":
                            # Completing owner confirmation in DM after binding an anonymous channel preserves the channel!
                            next_chat_b = cur_chat
                        else:
                            next_chat_b = incoming_chat_id
                        next_owner_b = (
                            clean_cfg_owner
                            or cur_owner
                            or sender_uid
                            or (incoming_chat_id if incoming_chat_type == "private" and incoming_chat_id.isdigit() else "")
                        )
                        changed_b = next_chat_b != cur_chat
                        rotated_pair = secrets.token_hex(5)
                        if st_row is None:
                            max_ev = conn.execute(
                                "SELECT COALESCE(MAX(event_seq), 0) AS m FROM room_events"
                            ).fetchone()
                            init_seq = int(max_ev["m"]) if max_ev is not None else 0
                            conn.execute(
                                """
                                INSERT INTO telegram_bot_state (
                                    bot_id, chat_id, config_chat_id, chat_locked,
                                    owner_user_id, config_owner_user_id, pair_code,
                                    active_message_id, pending_finalize_message_id,
                                    last_rendered_hash, last_edit_at, last_event_seq, next_update_id, avatar_hash, updated_at
                                ) VALUES (?, ?, ?, 1, ?, ?, ?, NULL, NULL, '', 0, ?, ?, '', ?)
                                """,
                                (
                                    clean_bot,
                                    next_chat_b,
                                    clean_allowed if has_configured_chat else "",
                                    next_owner_b,
                                    clean_cfg_owner,
                                    rotated_pair,
                                    init_seq,
                                    upd_int + 1,
                                    now,
                                ),
                            )
                        else:
                            conn.execute(
                                """
                                UPDATE telegram_bot_state
                                SET chat_id = ?,
                                    chat_locked = 1,
                                    owner_user_id = ?,
                                    pair_code = ?,
                                    active_message_id = CASE WHEN ? THEN NULL ELSE active_message_id END,
                                    pending_finalize_message_id = CASE WHEN ? THEN NULL ELSE pending_finalize_message_id END,
                                    last_rendered_hash = CASE WHEN ? THEN '' ELSE last_rendered_hash END,
                                    next_update_id = MAX(next_update_id, ?),
                                    updated_at = ?
                                WHERE bot_id = ?
                                """,
                                (
                                    next_chat_b,
                                    next_owner_b,
                                    rotated_pair,
                                    1 if changed_b else 0,
                                    1 if changed_b else 0,
                                    1 if changed_b else 0,
                                    upd_int + 1,
                                    now,
                                    clean_bot,
                                ),
                            )
                        conn.execute(
                            "DELETE FROM telegram_pending_candidates WHERE bot_id = ?",
                            (clean_bot,),
                        )
                        conn.execute("COMMIT")
                        return {
                            "status": "bound_via_code",
                            "chat_id": next_chat_b,
                            "owner_user_id": next_owner_b,
                            "update_id": upd_int,
                        }

                # 3. Until destination chat is confirmed, record candidate only and send zero project data.
                if not cur_locked or not eff_allowed:
                    conn.execute(
                        """
                        INSERT OR REPLACE INTO telegram_pending_candidates (
                            bot_id, chat_id, chat_type, chat_title, from_user_id, from_label, seen_at
                        ) VALUES (?, ?, ?, ?, ?, ?, ?)
                        """,
                        (
                            clean_bot,
                            incoming_chat_id,
                            incoming_chat_type,
                            incoming_chat_title[:160],
                            sender_uid,
                            sender_label[:160],
                            now,
                        ),
                    )
                    _advance_offset_in_tx()
                    conn.execute("COMMIT")
                    return {"status": "recorded_pending_candidate", "update_id": upd_int}

                chat_matches_publish = incoming_chat_id == eff_allowed or (
                    eff_allowed.startswith("@")
                    and bool(incoming_username)
                    and f"@{incoming_username}".lower() == eff_allowed.lower()
                )
                if (
                    chat_matches_publish
                    and not eff_allowed.startswith("-")
                    and not eff_allowed.startswith("@")
                    and incoming_chat_type
                    and incoming_chat_type != "private"
                ):
                    chat_matches_publish = False
                chat_matches_owner_dm = bool(
                    cur_owner
                    and incoming_chat_type == "private"
                    and incoming_chat_id == cur_owner
                )
                if not (chat_matches_publish or chat_matches_owner_dm):
                    if not cur_owner and sender_uid and incoming_chat_type in ("private", "group", "supergroup"):
                        conn.execute(
                            """
                            INSERT OR REPLACE INTO telegram_pending_candidates (
                                bot_id, chat_id, chat_type, chat_title, from_user_id, from_label, seen_at
                            ) VALUES (?, ?, ?, ?, ?, ?, ?)
                            """,
                            (
                                clean_bot,
                                incoming_chat_id,
                                incoming_chat_type,
                                incoming_chat_title[:160],
                                sender_uid,
                                sender_label[:160],
                                now,
                            ),
                        )
                        _advance_offset_in_tx()
                        conn.execute("COMMIT")
                        return {"status": "recorded_pending_candidate", "update_id": upd_int}
                    _advance_offset_in_tx()
                    conn.execute("COMMIT")
                    return {"status": "ignored_unauthorized", "update_id": upd_int}

                if not trimmed_text:
                    _advance_offset_in_tx()
                    conn.execute("COMMIT")
                    return {"status": "ignored_empty_text", "update_id": upd_int}

                first_tok = trimmed_text.split()[0].lower()
                cmd_base = first_tok.split("@", 1)[0]
                if cmd_base in ("/status", "/start"):
                    if (
                        incoming_chat_type in ("group", "supergroup")
                        and cur_owner
                        and sender_uid != cur_owner
                    ):
                        _advance_offset_in_tx()
                        conn.execute("COMMIT")
                        return {"status": "ignored_unauthorized", "update_id": upd_int}
                    _advance_offset_in_tx()
                    conn.execute("COMMIT")
                    return {"status": "send_fresh_board", "update_id": upd_int}

                # 4. Decision authority check: ONLY the confirmed human owner (`sender_uid == cur_owner`) may answer questions.
                if not cur_owner:
                    _advance_offset_in_tx()
                    conn.execute("COMMIT")
                    return {
                        "status": "owner_not_bound",
                        "update_id": upd_int,
                        "reply_chat_id": incoming_chat_id,
                    }
                if not sender_uid:
                    _advance_offset_in_tx()
                    conn.execute("COMMIT")
                    return {
                        "status": "anonymous_sender_rejected",
                        "update_id": upd_int,
                        "reply_chat_id": incoming_chat_id,
                    }
                if sender_uid != cur_owner:
                    _advance_offset_in_tx()
                    conn.execute("COMMIT")
                    return {"status": "ignored_unauthorized", "update_id": upd_int}

                reply_obj = msg_obj if callback is not None else msg_obj.get("reply_to_message")
                if not isinstance(reply_obj, Mapping) or reply_obj.get("message_id") is None:
                    _advance_offset_in_tx()
                    conn.execute("COMMIT")
                    return {
                        "status": "hint_need_reply",
                        "update_id": upd_int,
                        "reply_chat_id": incoming_chat_id,
                        "reply_to_incoming_id": msg_obj.get("message_id"),
                    }

                reply_msg_id = int(reply_obj["message_id"])
                target_lookup_chats = [incoming_chat_id]
                if callback is None and chat_matches_publish and eff_allowed not in target_lookup_chats:
                    target_lookup_chats.append(eff_allowed)
                trow = None
                for cand_tchat in target_lookup_chats:
                    trow = conn.execute(
                        """
                        SELECT * FROM telegram_message_targets
                        WHERE bot_id = ? AND chat_id = ? AND message_id = ?
                        """,
                        (clean_bot, cand_tchat, reply_msg_id),
                    ).fetchone()
                    if trow is not None:
                        break
                if (
                    trow is None
                    or str(trow["target_kind"]) != "ask_operator"
                    or not trow["room_id"]
                    or trow["ask_turn_seq"] is None
                    or (callback is not None and (trow["is_deleted"] or trow["ask_role"] not in ROLE_CHOICES))
                ):
                    _advance_offset_in_tx()
                    conn.execute("COMMIT")
                    return {
                        "status": "not_a_question",
                        "update_id": upd_int,
                        "reply_chat_id": incoming_chat_id,
                        "reply_to_incoming_id": msg_obj.get("message_id"),
                    }

                bound_room_id = str(trow["room_id"])
                bound_proj_id: str | None = trow["project_id"]
                ask_turn_seq = int(trow["ask_turn_seq"])
                raw_ask_role = str(trow["ask_role"] or "author").strip().lower()
                canonical_ask_role = normalize_role(raw_ask_role, "ask_role")
                target_role_out = "author" if canonical_ask_role == "developer" else "reviewer"
                expected_pause_ball = own_pause_ball(canonical_ask_role)

                r_row = conn.execute(
                    "SELECT * FROM rooms WHERE room_id = ?",
                    (bound_room_id,),
                ).fetchone()
                if r_row is None:
                    _advance_offset_in_tx()
                    conn.execute("COMMIT")
                    return {
                        "status": "stale_question",
                        "update_id": upd_int,
                        "ask_turn_seq": ask_turn_seq,
                        "room_id": bound_room_id,
                        "project_id": bound_proj_id,
                        "reply_chat_id": incoming_chat_id,
                        "reply_to_incoming_id": msg_obj.get("message_id"),
                    }

                eff_proj_id: str | None = r_row["project_id"]
                p_row: sqlite3.Row | None = None
                if eff_proj_id:
                    p_row = conn.execute(
                        "SELECT * FROM projects WHERE project_id = ?",
                        (eff_proj_id,),
                    ).fetchone()
                    if (
                        p_row is None
                        or str(p_row["status"] or "active") == "completed"
                        or str(p_row["active_room_id"] or "") != bound_room_id
                    ):
                        _advance_offset_in_tx()
                        conn.execute("COMMIT")
                        return {
                            "status": "stale_question",
                            "update_id": upd_int,
                            "ask_turn_seq": ask_turn_seq,
                            "room_id": bound_room_id,
                            "project_id": eff_proj_id,
                            "reply_chat_id": incoming_chat_id,
                            "reply_to_incoming_id": msg_obj.get("message_id"),
                        }

                if (
                    str(r_row["ball"]) != expected_pause_ball
                    or int(r_row["turn_count"]) != ask_turn_seq
                    or (
                        callback is not None
                        and (
                            callback_data != f"xr:{bound_room_id}:{ask_turn_seq}:{trimmed_text}"
                            or bound_proj_id != eff_proj_id
                        )
                    )
                ):
                    _advance_offset_in_tx()
                    conn.execute("COMMIT")
                    return {
                        "status": "stale_question",
                        "update_id": upd_int,
                        "ask_turn_seq": ask_turn_seq,
                        "room_id": bound_room_id,
                        "project_id": eff_proj_id,
                        "reply_chat_id": incoming_chat_id,
                        "reply_to_incoming_id": msg_obj.get("message_id"),
                    }

                saved_options = [str(x) for x in _safe_json_list(trow["options_json"])]
                if callback is not None:
                    # Serialize taps with all other operator replies. A deliberate text reply can still add a note.
                    if self._operator_answer_for_turn(conn, bound_room_id, ask_turn_seq, target_role_out) is not None:
                        _advance_offset_in_tx()
                        conn.execute("COMMIT")
                        return {
                            "status": "already_answered",
                            "update_id": upd_int,
                            "ask_turn_seq": ask_turn_seq,
                            "room_id": bound_room_id,
                            "project_id": eff_proj_id,
                            "reply_chat_id": incoming_chat_id,
                            "reply_to_incoming_id": reply_msg_id,
                        }
                    if not 2 <= len(saved_options) <= MAX_ASK_OPTIONS or not self._telegram_button_exists(
                        trow["reply_markup"], callback_data
                    ):
                        _advance_offset_in_tx()
                        conn.execute("COMMIT")
                        return {"status": "invalid_option_index", "update_id": upd_int, "max_option": len(saved_options)}
                resolved_text = trimmed_text
                selected_option_idx: int | None = None
                if saved_options:
                    m_bare = re.fullmatch(r"(\d{1,2})", trimmed_text)
                    m_pref = (
                        None
                        if m_bare is not None
                        else re.fullmatch(r"(\d{1,2})[).:](?:\s+([\s\S]+))?", trimmed_text)
                    )
                    if m_bare is not None or m_pref is not None:
                        cand_idx = int(
                            m_bare.group(1) if m_bare is not None else m_pref.group(1)  # type: ignore[union-attr]
                        )
                        extra_note = (
                            ""
                            if m_bare is not None
                            else str(m_pref.group(2) or "").strip()  # type: ignore[union-attr]
                        )
                        if 1 <= cand_idx <= len(saved_options):
                            selected_option_idx = cand_idx
                            opt_body = saved_options[cand_idx - 1]
                            resolved_text = f"Выбран вариант {cand_idx}: {opt_body}"
                            if extra_note:
                                resolved_text += f"\nКомментарий оператора: {extra_note}"
                        else:
                            _advance_offset_in_tx()
                            conn.execute("COMMIT")
                            return {
                                "status": "invalid_option_index",
                                "update_id": upd_int,
                                "max_option": len(saved_options),
                                "reply_chat_id": incoming_chat_id,
                                "reply_to_incoming_id": msg_obj.get("message_id"),
                            }

                if len(resolved_text) > MAX_OPERATOR_MSG_CHARS:
                    resolved_text = resolved_text[:MAX_OPERATOR_MSG_CHARS]

                req_id = f"tg-upd-{clean_bot}-{upd_int}"
                author_name = "Оператор (Telegram)"
                p_hash = _payload_digest(
                    {
                        "author_name": author_name,
                        "target_role": target_role_out,
                        "text": resolved_text,
                        "room_id": bound_room_id,
                        "ask_turn_seq": ask_turn_seq,
                    }
                )
                existing_op = conn.execute(
                    "SELECT message_id FROM operator_messages WHERE room_id = ? AND request_id = ?",
                    (bound_room_id, req_id),
                ).fetchone()
                if existing_op is None:
                    after_rev_num = int(r_row["review_number"] or (p_row["review_count"] if p_row is not None else 0) or 0)
                    cur_ins = conn.execute(
                        """
                        INSERT INTO operator_messages (
                            room_id, project_id, after_turn_seq, after_review_number,
                            author_name, target_role, message_kind, text,
                            request_id, payload_hash, created_at
                        ) VALUES (?, ?, ?, ?, ?, ?, 'operator', ?, ?, ?, ?)
                        """,
                        (
                            bound_room_id,
                            eff_proj_id,
                            ask_turn_seq,
                            after_rev_num,
                            author_name,
                            target_role_out,
                            resolved_text,
                            req_id,
                            p_hash,
                            now,
                        ),
                    )
                    op_msg_id = int(cur_ins.lastrowid)
                    self._record_event(
                        conn,
                        bound_room_id,
                        "operator_message",
                        now,
                        project_id=eff_proj_id,
                    )
                    recorded_op = True
                else:
                    op_msg_id = int(existing_op["message_id"])

                _advance_offset_in_tx()
                self._sync_next_timeout_deadline_from_conn(conn)
                conn.execute("COMMIT")
            except Exception:
                if conn.in_transaction:
                    conn.execute("ROLLBACK")
                raise
            finally:
                conn.close()

        if recorded_op:
            self._refresh_deadline_db_sig()
            self._bump_write_gen_and_notify()

        return {
            "status": "accepted",
            "update_id": upd_int,
            "operator_message_id": op_msg_id,
            "room_id": bound_room_id,
            "project_id": eff_proj_id,
            "ask_turn_seq": ask_turn_seq,
            "target_role": target_role_out,
            "selected_option_index": selected_option_idx,
            "resolved_text": resolved_text,
            "reply_chat_id": incoming_chat_id,
            "reply_to_incoming_id": msg_obj.get("message_id"),
        }
