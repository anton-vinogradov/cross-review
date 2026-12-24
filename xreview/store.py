"""SQLite persistence and event stream notification store for cross-review rooms."""

from __future__ import annotations

import hashlib
import hmac
import json
import logging
from pathlib import Path
import re
import secrets
import sqlite3
import threading
import time
from typing import Any, Callable
import uuid

LOGGER = logging.getLogger("xreview.store")

ROOM_ID_RE = re.compile(r"^[A-Za-z0-9._-]{2,64}$")
ROOM_ID_ALPHABET = "abcdefghjkmnpqrstuvwxyz23456789"
ROLES = frozenset({"developer", "reviewer"})
ROLE_CHOICES = ("author", "developer", "reviewer")
DEVELOPER_ACTIONS = frozenset({"review", "ask_operator", "done"})


def normalize_role(value: Any, field_name: str = "role") -> str:
    if value == "author" or value == "developer":
        return "developer"
    if value == "reviewer":
        return "reviewer"
    raise ValidationError(f"{field_name} must be 'author' ('developer') or 'reviewer'")
REVIEWER_ACTIONS = frozenset({"return", "ask_operator", "done"})
BALL_STATES = frozenset({"developer", "reviewer", "operator_dev", "operator_rev", "done"})

MAX_TITLE_CHARS = 200
MAX_CLIENT_CHARS = 80
MAX_SUMMARY_CHARS = 400
MAX_DETAILS_CHARS = 65_536


class ValidationError(Exception):
    """Raised when an input field violates room or turn constraints (HTTP 400)."""


class AuthError(Exception):
    """Raised when a bearer token or session cookie is missing or invalid (HTTP 401)."""


class NotFoundError(Exception):
    """Raised when a requested room does not exist (HTTP 404)."""


class ConflictError(Exception):
    """Raised on turn ownership, closed room, or idempotency conflicts (HTTP 409)."""

    def __init__(self, code: str, message: str) -> None:
        super().__init__(message)
        self.code = code
        self.message = message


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


def _clean_request_id(value: Any) -> str:
    if value is None:
        return f"req-{uuid.uuid4().hex}"
    if not isinstance(value, str):
        raise ValidationError("request_id must be a string")
    cleaned = value.strip()
    if not cleaned or len(cleaned) > 128:
        raise ValidationError("request_id must be 1..128 characters")
    return cleaned


def _payload_digest(payload: dict[str, Any]) -> str:
    canonical = json.dumps(payload, sort_keys=True, separators=(",", ":"), ensure_ascii=False)
    return hashlib.sha256(canonical.encode("utf-8")).hexdigest()


class ReviewStore:
    """Thread-safe SQLite store for cross-review chat rooms, transitions, and SSE events."""

    def __init__(
        self,
        db_path: str | Path,
        clock: Callable[[], float] = time.time,
        admin_token: str | None = None,
    ) -> None:
        self.db_path = Path(db_path)
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        self._clock = clock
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
        self._closed = False
        self._init_schema()

    def close(self) -> None:
        with self._cond:
            self._closed = True
            self._cond.notify_all()

    def notify_all(self) -> None:
        with self._cond:
            self._cond.notify_all()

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

    def _init_schema(self) -> None:
        conn = self._connect()
        try:
            conn.executescript(
                """
                CREATE TABLE IF NOT EXISTS rooms (
                    room_id TEXT PRIMARY KEY,
                    title TEXT NOT NULL,
                    developer_client TEXT NOT NULL,
                    reviewer_client TEXT NOT NULL DEFAULT '',
                    ball TEXT NOT NULL,
                    turn_count INTEGER NOT NULL DEFAULT 0,
                    event_seq INTEGER NOT NULL DEFAULT 0,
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
                    request_id TEXT NOT NULL,
                    payload_hash TEXT NOT NULL,
                    created_at REAL NOT NULL,
                    UNIQUE (room_id, seq),
                    UNIQUE (room_id, actor, request_id)
                );

                CREATE INDEX IF NOT EXISTS idx_turns_room_seq
                    ON turns(room_id, seq);

                CREATE TABLE IF NOT EXISTS room_events (
                    event_seq INTEGER PRIMARY KEY AUTOINCREMENT,
                    room_id TEXT NOT NULL REFERENCES rooms(room_id),
                    event_type TEXT NOT NULL,
                    created_at REAL NOT NULL
                );

                CREATE INDEX IF NOT EXISTS idx_room_events_room_seq
                    ON room_events(room_id, event_seq);
                """
            )
        finally:
            conn.close()

    def _record_event(
        self,
        conn: sqlite3.Connection,
        room_id: str,
        event_type: str,
        now: float,
    ) -> int:
        cur = conn.execute(
            "INSERT INTO room_events (room_id, event_type, created_at) VALUES (?, ?, ?)",
            (room_id, event_type, now),
        )
        event_seq = int(cur.lastrowid)
        conn.execute(
            "UPDATE rooms SET event_seq = ?, updated_at = ? WHERE room_id = ?",
            (event_seq, now, room_id),
        )
        return event_seq

    def _generate_unique_room_id(self, conn: sqlite3.Connection) -> str:
        for _ in range(32):
            candidate = "".join(secrets.choice(ROOM_ID_ALPHABET) for _ in range(6))
            exists = conn.execute(
                "SELECT 1 FROM rooms WHERE room_id = ?", (candidate,)
            ).fetchone()
            if exists is None:
                return candidate
        return f"r-{uuid.uuid4().hex[:10]}"

    @staticmethod
    def _turn_row_to_dict(row: sqlite3.Row, include_details: bool = True) -> dict[str, Any]:
        item: dict[str, Any] = {
            "seq": int(row["seq"]),
            "actor": row["actor"],
            "client_name": row["client_name"],
            "action": row["action"],
            "ball_after": row["ball_after"],
            "summary_primary": row["summary_primary"],
            "summary_next": row["summary_next"],
            "created_at": float(row["created_at"]),
        }
        if include_details:
            item["details"] = row["details"]
        else:
            item["has_details"] = bool(row["details"])
        return item

    def _build_room_view(
        self,
        conn: sqlite3.Connection,
        room_row: sqlite3.Row,
        include_turns: bool,
    ) -> dict[str, Any]:
        room_id = room_row["room_id"]
        latest_row = conn.execute(
            "SELECT * FROM turns WHERE room_id = ? ORDER BY seq DESC LIMIT 1",
            (room_id,),
        ).fetchone()
        latest_turn = (
            self._turn_row_to_dict(latest_row, include_details=include_turns)
            if latest_row is not None
            else None
        )
        view: dict[str, Any] = {
            "room_id": room_id,
            "title": room_row["title"],
            "developer_client": room_row["developer_client"],
            "reviewer_client": room_row["reviewer_client"],
            "ball": room_row["ball"],
            "turn_count": int(room_row["turn_count"]),
            "event_seq": int(room_row["event_seq"]),
            "created_at": float(room_row["created_at"]),
            "updated_at": float(room_row["updated_at"]),
            "ball_updated_at": float(room_row["ball_updated_at"]),
            "latest_turn": latest_turn,
        }
        if include_turns:
            turn_rows = conn.execute(
                "SELECT * FROM turns WHERE room_id = ? ORDER BY seq ASC",
                (room_id,),
            ).fetchall()
            view["turns"] = [
                self._turn_row_to_dict(r, include_details=True) for r in turn_rows
            ]
        return view

    def create_room(
        self,
        payload: dict[str, Any],
        token: str | None = None,
        require_auth: bool = False,
    ) -> dict[str, Any]:
        if require_auth:
            self.verify_token(token)
        title = _clean_required_line(payload.get("title"), "title", MAX_TITLE_CHARS)
        developer_client = _clean_required_line(
            payload.get("developer_client") or "Developer",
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

        explicit_id = payload.get("room_id")
        if explicit_id is not None:
            if not isinstance(explicit_id, str) or not ROOM_ID_RE.match(explicit_id.strip()):
                raise ValidationError(
                    "room_id must match [A-Za-z0-9._-]{2,64}"
                )
            explicit_id = explicit_id.strip()

        initial_turn = payload.get("initial_turn")
        parsed_initial: tuple[str, str, str, str, str] | None = None
        if initial_turn is not None:
            if not isinstance(initial_turn, dict):
                raise ValidationError("initial_turn must be an object")
            action = str(initial_turn.get("action") or "review").strip()
            if action not in DEVELOPER_ACTIONS:
                raise ValidationError(
                    f"developer action must be one of {sorted(DEVELOPER_ACTIONS)}"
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
            req_id = _clean_request_id(initial_turn.get("request_id"))
            parsed_initial = (action, s_primary, s_next, details, req_id)

        now = self._clock()
        with self._cond:
            conn = self._connect()
            try:
                conn.execute("BEGIN IMMEDIATE")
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
                if parsed_initial is not None:
                    act = parsed_initial[0]
                    initial_ball = (
                        "reviewer"
                        if act == "review"
                        else ("operator_dev" if act == "ask_operator" else "done")
                    )
                    turn_count = 1

                conn.execute(
                    """
                    INSERT INTO rooms (
                        room_id, title, developer_client, reviewer_client,
                        ball, turn_count, event_seq, created_at, updated_at, ball_updated_at
                    ) VALUES (?, ?, ?, ?, ?, ?, 0, ?, ?, ?)
                    """,
                    (
                        room_id,
                        title,
                        developer_client,
                        reviewer_client,
                        initial_ball,
                        turn_count,
                        now,
                        now,
                        now,
                    ),
                )

                if parsed_initial is not None:
                    act, s_primary, s_next, details, req_id = parsed_initial
                    p_hash = _payload_digest(
                        {
                            "actor": "developer",
                            "action": act,
                            "summary_primary": s_primary,
                            "summary_next": s_next,
                            "details": details,
                        }
                    )
                    conn.execute(
                        """
                        INSERT INTO turns (
                            room_id, seq, actor, client_name, action, ball_after,
                            summary_primary, summary_next, details, request_id, payload_hash, created_at
                        ) VALUES (?, 1, 'developer', ?, ?, ?, ?, ?, ?, ?, ?, ?)
                        """,
                        (
                            room_id,
                            developer_client,
                            act,
                            initial_ball,
                            s_primary,
                            s_next,
                            details,
                            req_id,
                            p_hash,
                            now,
                        ),
                    )

                self._record_event(conn, room_id, "room_created", now)
                row = conn.execute(
                    "SELECT * FROM rooms WHERE room_id = ?", (room_id,)
                ).fetchone()
                assert row is not None
                view = self._build_room_view(conn, row, include_turns=True)
                conn.execute("COMMIT")
            except Exception:
                if conn.in_transaction:
                    conn.execute("ROLLBACK")
                raise
            finally:
                conn.close()
            self._cond.notify_all()

        LOGGER.info(
            "room_created room_id=%s developer=%s ball=%s",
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

                col = "reviewer_client" if requested_role == "reviewer" else "developer_client"
                changed = row[col] != client_name
                if changed:
                    conn.execute(
                        f"UPDATE rooms SET {col} = ?, updated_at = ? WHERE room_id = ?",
                        (client_name, now, room_id),
                    )
                    self._record_event(conn, room_id, f"{requested_role}_joined", now)

                updated = conn.execute(
                    "SELECT * FROM rooms WHERE room_id = ?", (room_id,)
                ).fetchone()
                assert updated is not None
                view = self._build_room_view(conn, updated, include_turns=True)
                conn.execute("COMMIT")
            except Exception:
                if conn.in_transaction:
                    conn.execute("ROLLBACK")
                raise
            finally:
                conn.close()
            if changed:
                self._cond.notify_all()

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
        p_hash = _payload_digest(
            {
                "actor": actor,
                "action": action,
                "summary_primary": summary_primary,
                "summary_next": summary_next,
                "details": details,
            }
        )

        if action == "done":
            ball_after = "done"
        elif action == "ask_operator":
            ball_after = "operator_dev" if actor == "developer" else "operator_rev"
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

                # Idempotency check BEFORE checking current ball ownership so retries succeed cleanly.
                existing_turn = conn.execute(
                    "SELECT * FROM turns WHERE room_id = ? AND actor = ? AND request_id = ?",
                    (room_id, actor, request_id),
                ).fetchone()
                if existing_turn is not None:
                    if existing_turn["payload_hash"] != p_hash:
                        raise ConflictError(
                            "idempotency_key_mismatch",
                            "request_id was already used with a different turn payload",
                        )
                    view = self._build_room_view(conn, room_row, include_turns=True)
                    turn_dict = self._turn_row_to_dict(existing_turn, include_details=True)
                    conn.execute("COMMIT")
                    return {"turn": turn_dict, "room": view, "replayed": True}

                current_ball = room_row["ball"]
                if current_ball == "done":
                    raise ConflictError("room_closed", "review room is already completed")
                if current_ball == "developer" and actor != "developer":
                    raise ConflictError("not_your_turn", "ball is currently with developer")
                if current_ball == "reviewer" and actor != "reviewer":
                    raise ConflictError("not_your_turn", "ball is currently with reviewer")
                # Note: when ball is operator_dev or operator_rev, either role may resume
                # once the human answers in that model's chat.

                role_col = "developer_client" if actor == "developer" else "reviewer_client"
                stored_client = room_row[role_col]
                client_name = (
                    " ".join(explicit_client.split())
                    if explicit_client
                    else (stored_client or ("Developer" if actor == "developer" else "Reviewer"))
                )

                next_seq = int(room_row["turn_count"]) + 1
                conn.execute(
                    """
                    INSERT INTO turns (
                        room_id, seq, actor, client_name, action, ball_after,
                        summary_primary, summary_next, details, request_id, payload_hash, created_at
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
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
                        request_id,
                        p_hash,
                        now,
                    ),
                )

                if not stored_client or (explicit_client and stored_client != client_name):
                    conn.execute(
                        f"""
                        UPDATE rooms
                        SET {role_col} = ?, ball = ?, turn_count = ?, updated_at = ?, ball_updated_at = ?
                        WHERE room_id = ?
                        """,
                        (client_name, ball_after, next_seq, now, now, room_id),
                    )
                else:
                    conn.execute(
                        """
                        UPDATE rooms
                        SET ball = ?, turn_count = ?, updated_at = ?, ball_updated_at = ?
                        WHERE room_id = ?
                        """,
                        (ball_after, next_seq, now, now, room_id),
                    )

                self._record_event(conn, room_id, f"turn_{action}", now)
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
                conn.execute("COMMIT")
            except Exception:
                if conn.in_transaction:
                    conn.execute("ROLLBACK")
                raise
            finally:
                conn.close()
            self._cond.notify_all()

        LOGGER.info(
            "turn_added room_id=%s seq=%d actor=%s action=%s ball=%s",
            room_id,
            turn_dict["seq"],
            actor,
            action,
            ball_after,
        )
        return {"turn": turn_dict, "room": view, "replayed": False}

    def list_rooms(
        self,
        token: str | None = None,
        require_auth: bool = False,
    ) -> list[dict[str, Any]]:
        if require_auth:
            self.verify_read_token(token)
        conn = self._connect()
        try:
            rows = conn.execute(
                """
                SELECT * FROM rooms
                ORDER BY CASE WHEN ball = 'done' THEN 1 ELSE 0 END ASC,
                         updated_at DESC
                """
            ).fetchall()
            return [self._build_room_view(conn, row, include_turns=False) for row in rows]
        finally:
            conn.close()

    def get_room(
        self,
        room_id: str,
        token: str | None = None,
        require_auth: bool = False,
    ) -> dict[str, Any]:
        if require_auth:
            self.verify_read_token(token)
        conn = self._connect()
        try:
            row = conn.execute(
                "SELECT * FROM rooms WHERE room_id = ?", (room_id,)
            ).fetchone()
            if row is None:
                raise NotFoundError(f"room not found: {room_id}")
            return self._build_room_view(conn, row, include_turns=True)
        finally:
            conn.close()

    def current_event_seq(self) -> int:
        conn = self._connect()
        try:
            row = conn.execute("SELECT COALESCE(MAX(event_seq), 0) AS m FROM room_events").fetchone()
            return int(row["m"]) if row is not None else 0
        finally:
            conn.close()

    def events_since(
        self,
        after_seq: int,
        room_id: str | None = None,
        include_turns: bool = False,
    ) -> list[dict[str, Any]]:
        """Return deduplicated room update events strictly after after_seq."""
        conn = self._connect()
        try:
            if room_id is not None:
                rows = conn.execute(
                    """
                    SELECT event_seq, room_id, event_type
                    FROM room_events
                    WHERE room_id = ? AND event_seq > ?
                    ORDER BY event_seq ASC
                    """,
                    (room_id, after_seq),
                ).fetchall()
            else:
                rows = conn.execute(
                    """
                    SELECT event_seq, room_id, event_type
                    FROM room_events
                    WHERE event_seq > ?
                    ORDER BY event_seq ASC
                    """,
                    (after_seq,),
                ).fetchall()

            results: list[dict[str, Any]] = []
            for ev in rows:
                r_row = conn.execute(
                    "SELECT * FROM rooms WHERE room_id = ?", (ev["room_id"],)
                ).fetchone()
                if r_row is None:
                    continue
                results.append(
                    {
                        "event_seq": int(ev["event_seq"]),
                        "event_type": ev["event_type"],
                        "room": self._build_room_view(
                            conn, r_row, include_turns=include_turns
                        ),
                    }
                )
            return results
        finally:
            conn.close()

    def wait_for_events(
        self,
        after_seq: int,
        timeout_sec: float = 15.0,
        room_id: str | None = None,
        include_turns: bool = False,
        stop_event: threading.Event | None = None,
         abort_check: Callable[[], bool] | None = None,
    ) -> list[dict[str, Any]]:
        """Block until at least one new event > after_seq arrives or timeout/shutdown occurs."""
        if self._closed or (stop_event and stop_event.is_set()) or (abort_check and abort_check()):
            return []
        immediate = self.events_since(
            after_seq, room_id=room_id, include_turns=include_turns
        )
        if immediate or timeout_sec <= 0:
            return immediate

        deadline = time.monotonic() + timeout_sec
        with self._cond:
            while (
                not self._closed
                and not (stop_event and stop_event.is_set())
                and not (abort_check and abort_check())
            ):
                found = self.events_since(
                    after_seq, room_id=room_id, include_turns=include_turns
                )
                if found:
                    return found
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    return []
                self._cond.wait(timeout=min(remaining, 0.5))
        return []
