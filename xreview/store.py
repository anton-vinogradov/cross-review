"""SQLite persistence, consistent snapshots, and SSE notification store for Cross-Review rooms."""

from __future__ import annotations

from contextlib import contextmanager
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
from typing import Any, Callable, Iterator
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
MAX_SUBTASK_CHARS = 240
MAX_CLIENT_CHARS = 80
MAX_SUMMARY_CHARS = 400
MAX_DETAILS_CHARS = 65_536
MAX_OPERATOR_MSG_CHARS = 8_192

DEFAULT_OPPONENT_TIMEOUT_SEC = 4 * 3600.0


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


class ReviewStore:
    """Thread-safe SQLite store for cross-review rooms, transitions, and historical SSE events."""

    def __init__(
        self,
        db_path: str | Path,
        clock: Callable[[], float] = time.time,
        admin_token: str | None = None,
        opponent_timeout_sec: float = DEFAULT_OPPONENT_TIMEOUT_SEC,
    ) -> None:
        self.db_path = Path(db_path)
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        self._wal_path = Path(str(self.db_path) + "-wal")
        self._clock = clock
        self.opponent_timeout_sec = float(opponent_timeout_sec)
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
        self._init_schema()

    def close(self) -> None:
        with self._cond:
            self._closed = True
            self._cond.notify_all()

    def notify_all(self) -> None:
        with self._cond:
            self._cond.notify_all()

    def _bump_write_gen_and_notify(self) -> None:
        with self._cond:
            self._write_gen += 1
            self._cond.notify_all()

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
                    timeout_message_id INTEGER,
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
                    room_id TEXT NOT NULL REFERENCES rooms(room_id),
                    after_turn_seq INTEGER NOT NULL,
                    author_name TEXT NOT NULL DEFAULT 'Оператор',
                    target_role TEXT NOT NULL DEFAULT 'both',
                    message_kind TEXT NOT NULL DEFAULT 'operator',
                    text TEXT NOT NULL,
                    request_id TEXT NOT NULL,
                    payload_hash TEXT NOT NULL,
                    created_at REAL NOT NULL,
                    UNIQUE (room_id, request_id)
                );

                CREATE INDEX IF NOT EXISTS idx_operator_messages_room_id
                    ON operator_messages(room_id, message_id);

                CREATE TABLE IF NOT EXISTS room_events (
                    event_seq INTEGER PRIMARY KEY AUTOINCREMENT,
                    room_id TEXT NOT NULL REFERENCES rooms(room_id),
                    event_type TEXT NOT NULL,
                    turn_seq INTEGER,
                    snapshot_json TEXT,
                    created_at REAL NOT NULL
                );

                CREATE INDEX IF NOT EXISTS idx_room_events_room_seq
                    ON room_events(room_id, event_seq);
                """
            )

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
            if "timeout_message_id" not in room_cols:
                conn.execute("ALTER TABLE rooms ADD COLUMN timeout_message_id INTEGER")
            conn.execute(
                """
                CREATE UNIQUE INDEX IF NOT EXISTS idx_rooms_create_request_id
                    ON rooms(create_request_id)
                    WHERE create_request_id IS NOT NULL
                """
            )

            event_cols = {
                row["name"]
                for row in conn.execute("PRAGMA table_info(room_events)").fetchall()
            }
            if "turn_seq" not in event_cols:
                conn.execute("ALTER TABLE room_events ADD COLUMN turn_seq INTEGER")
            if "snapshot_json" not in event_cols:
                conn.execute("ALTER TABLE room_events ADD COLUMN snapshot_json TEXT")

            op_cols = {
                row["name"]
                for row in conn.execute("PRAGMA table_info(operator_messages)").fetchall()
            }
            if "target_role" not in op_cols:
                conn.execute(
                    "ALTER TABLE operator_messages ADD COLUMN target_role TEXT NOT NULL DEFAULT 'both'"
                )
            if "message_kind" not in op_cols:
                conn.execute(
                    "ALTER TABLE operator_messages ADD COLUMN message_kind TEXT NOT NULL DEFAULT 'operator'"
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
                        WHEN turn_count = 0 AND ball = 'developer' AND reviewer_client != ''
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
            self._sync_next_timeout_deadline_from_conn(conn)
        finally:
            conn.close()
        self._refresh_deadline_db_sig()

    def _sync_next_timeout_deadline_from_conn(self, conn: sqlite3.Connection) -> None:
        if self.opponent_timeout_sec <= 0:
            with self._cond:
                self._next_timeout_deadline_ts = None
            return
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
              AND (ball = 'reviewer' OR turn_count > 0 OR reviewer_client != '')
            """
        ).fetchone()
        earliest = row["earliest"] if row is not None else None
        next_ts = (float(earliest) + self.opponent_timeout_sec) if earliest is not None else None
        with self._cond:
            self._next_timeout_deadline_ts = next_ts

    def _refresh_deadline_db_sig(self) -> None:
        sig = self._db_file_signature()
        with self._cond:
            self._deadline_db_sig = sig

    def _record_event(
        self,
        conn: sqlite3.Connection,
        room_id: str,
        event_type: str,
        now: float,
        turn_seq: int | None = None,
    ) -> int:
        cur = conn.execute(
            """
            INSERT INTO room_events (room_id, event_type, turn_seq, snapshot_json, created_at)
            VALUES (?, ?, ?, NULL, ?)
            """,
            (room_id, event_type, turn_seq, now),
        )
        event_seq = int(cur.lastrowid)
        conn.execute(
            "UPDATE rooms SET event_seq = ?, updated_at = ? WHERE room_id = ?",
            (event_seq, now, room_id),
        )
        room_row = conn.execute(
            "SELECT * FROM rooms WHERE room_id = ?", (room_id,)
        ).fetchone()
        assert room_row is not None
        overview_snapshot = self._build_room_view(conn, room_row, include_turns=False)
        conn.execute(
            "UPDATE room_events SET snapshot_json = ? WHERE event_seq = ?",
            (json.dumps(overview_snapshot, ensure_ascii=False, separators=(",", ":")), event_seq),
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

    @staticmethod
    def _operator_msg_row_to_dict(row: sqlite3.Row) -> dict[str, Any]:
        keys = row.keys()
        raw_target = row["target_role"] if "target_role" in keys else "both"
        target = "author" if raw_target == "developer" else (raw_target or "both")
        raw_kind = row["message_kind"] if "message_kind" in keys else "operator"
        return {
            "id": int(row["message_id"]),
            "after_turn_seq": int(row["after_turn_seq"]),
            "author_name": row["author_name"],
            "target_role": target,
            "kind": raw_kind or "operator",
            "text": row["text"],
            "created_at": float(row["created_at"]),
        }

    def _build_room_view(
        self,
        conn: sqlite3.Connection,
        room_row: sqlite3.Row,
        include_turns: bool,
    ) -> dict[str, Any]:
        room_id = room_row["room_id"]
        bound_turn_count = int(room_row["turn_count"])
        latest_row = conn.execute(
            "SELECT * FROM turns WHERE room_id = ? AND seq <= ? ORDER BY seq DESC LIMIT 1",
            (room_id, bound_turn_count),
        ).fetchone()
        latest_turn = (
            self._turn_row_to_dict(latest_row, include_details=include_turns)
            if latest_row is not None
            else None
        )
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
        room_keys = room_row.keys()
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
        is_timed_out = bool(
            room_row["ball"] in ("developer", "reviewer")
            and raw_notified_at is not None
            and abs(float(raw_notified_at) - eff_activity_at) < 1e-6
        )
        if is_timed_out:
            latest_op_row = conn.execute(
                "SELECT * FROM operator_messages WHERE room_id = ? ORDER BY message_id DESC LIMIT 1",
                (room_id,),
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
        raw_timeout_msg_id = (
            room_row["timeout_message_id"] if "timeout_message_id" in room_keys else None
        )
        timeout_msg_id = (
            int(raw_timeout_msg_id)
            if (is_timed_out and raw_timeout_msg_id is not None)
            else None
        )
        timeout_waiting_role = (
            ("author" if room_row["ball"] == "reviewer" else "reviewer")
            if is_timed_out
            else None
        )

        view: dict[str, Any] = {
            "room_id": room_id,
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
            "created_at": float(room_row["created_at"]),
            "updated_at": float(room_row["updated_at"]),
            "ball_updated_at": float(room_row["ball_updated_at"]),
            "ball_claimed_at": claimed_at,
            "ball_activity_at": eff_activity_at,
            "opponent_timed_out": is_timed_out,
            "timeout_waiting_role": timeout_waiting_role,
            "timeout_message_id": timeout_msg_id,
            "latest_turn": latest_turn,
        }
        if include_turns:
            turn_rows = conn.execute(
                "SELECT * FROM turns WHERE room_id = ? AND seq <= ? ORDER BY seq ASC",
                (room_id, bound_turn_count),
            ).fetchall()
            view["turns"] = [
                self._turn_row_to_dict(r, include_details=True) for r in turn_rows
            ]
            op_rows = conn.execute(
                "SELECT * FROM operator_messages WHERE room_id = ? ORDER BY message_id ASC",
                (room_id,),
            ).fetchall()
            view["operator_messages"] = [
                self._operator_msg_row_to_dict(r) for r in op_rows
            ]
        return view

    def _hydrate_historical_snapshot(
        self,
        conn: sqlite3.Connection,
        snapshot: dict[str, Any],
        include_turns: bool,
    ) -> dict[str, Any]:
        need_defaults = (
            "last_operator_msg_id" not in snapshot
            or "latest_operator_message" not in snapshot
            or "subtask" not in snapshot
            or "work_state" not in snapshot
            or "ball_claimed_at" not in snapshot
            or "ball_activity_at" not in snapshot
            or "opponent_timed_out" not in snapshot
            or "timeout_waiting_role" not in snapshot
            or "timeout_message_id" not in snapshot
        )
        if not include_turns:
            if need_defaults:
                patched = dict(snapshot)
                patched.setdefault("last_operator_msg_id", 0)
                patched.setdefault("latest_operator_message", None)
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
                return patched
            return snapshot
        room_id = snapshot["room_id"]
        historical_turn_count = int(snapshot.get("turn_count", 0))
        historical_op_id = int(snapshot.get("last_operator_msg_id", 0))
        turn_rows = conn.execute(
            "SELECT * FROM turns WHERE room_id = ? AND seq <= ? ORDER BY seq ASC",
            (room_id, historical_turn_count),
        ).fetchall()
        turns_full = [self._turn_row_to_dict(r, include_details=True) for r in turn_rows]
        op_rows = conn.execute(
            "SELECT * FROM operator_messages WHERE room_id = ? AND message_id <= ? ORDER BY message_id ASC",
            (room_id, historical_op_id),
        ).fetchall()
        ops_full = [self._operator_msg_row_to_dict(r) for r in op_rows]
        hydrated = dict(snapshot)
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
        hydrated.setdefault("timeout_waiting_role", None)
        hydrated.setdefault("timeout_message_id", None)
        hydrated["turns"] = turns_full
        hydrated["latest_turn"] = turns_full[-1] if turns_full else None
        hydrated["operator_messages"] = ops_full
        if hydrated.get("opponent_timed_out"):
            hydrated["latest_operator_message"] = ops_full[-1] if ops_full else None
        else:
            hydrated["latest_operator_message"] = next(
                (m for m in reversed(ops_full) if m.get("kind") != "opponent_timeout"),
                None,
            )
        hydrated["last_operator_msg_id"] = historical_op_id
        return hydrated

    def create_room(
        self,
        payload: dict[str, Any],
        token: str | None = None,
        require_auth: bool = False,
    ) -> dict[str, Any]:
        if require_auth:
            self.verify_token(token)
        title = _clean_required_line(payload.get("title"), "title", MAX_TITLE_CHARS)
        subtask = _clean_optional_text(payload.get("subtask"), "subtask", MAX_SUBTASK_CHARS)
        if subtask:
            subtask = " ".join(subtask.split())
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

        explicit_id = payload.get("room_id")
        if explicit_id is not None:
            if not isinstance(explicit_id, str) or not ROOM_ID_RE.match(explicit_id.strip()):
                raise ValidationError("room_id must match [A-Za-z0-9._-]{2,64}")
            explicit_id = explicit_id.strip()

        create_req_id = _clean_optional_request_id(payload.get("request_id"))
        initial_turn = payload.get("initial_turn")
        parsed_initial: tuple[str, str, str, str, str] | None = None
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
            init_req_id = _clean_optional_request_id(initial_turn.get("request_id"))
            if create_req_id is None and init_req_id is not None:
                create_req_id = init_req_id
            parsed_initial = (
                action,
                s_primary,
                s_next,
                details,
                init_req_id or create_req_id or f"init-{uuid.uuid4().hex}",
            )

        base_create_fields: dict[str, Any] = {
            "room_id": explicit_id,
            "title": title,
            "developer_client": developer_client,
            "reviewer_client": reviewer_client,
            "initial_turn": (
                {
                    "action": parsed_initial[0],
                    "summary_primary": parsed_initial[1],
                    "summary_next": parsed_initial[2],
                    "details": parsed_initial[3],
                }
                if parsed_initial is not None
                else None
            ),
        }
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
                                "request_id was already used with different room creation parameters",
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
                claimed_seq: int | None = 0
                claimed_at: float | None = now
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
                        event_seq, create_request_id, create_payload_hash,
                        created_at, updated_at, ball_updated_at
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, NULL, NULL, 0, ?, ?, ?, ?, ?)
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
                        create_req_id,
                        create_hash if create_req_id is not None else None,
                        now,
                        now,
                        now,
                    ),
                )

                if parsed_initial is not None:
                    act, s_primary, s_next, details, turn_req_id = parsed_initial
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
                            turn_req_id,
                            p_hash,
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

                col = "reviewer_client" if requested_role == "reviewer" else "developer_client"
                name_changed = row[col] != client_name
                cur_turn = int(row["turn_count"])
                cur_claimed_seq = row["ball_claimed_turn_seq"]
                should_claim = bool(
                    raw_claim
                    and row["ball"] == requested_role
                    and (cur_claimed_seq is None or int(cur_claimed_seq) != cur_turn)
                )
                can_edit_subtask = has_subtask and row["ball"] in (
                    requested_role,
                    own_pause_ball(requested_role),
                )
                subtask_changed = bool(can_edit_subtask and (row["subtask"] or "") != new_subtask)
                first_reviewer_at_zero = bool(
                    cur_turn == 0 and not row["reviewer_client"] and requested_role == "reviewer"
                )
                reset_activity = bool(row["ball"] == requested_role or first_reviewer_at_zero)
                was_timed_out = bool(reset_activity and row["timeout_notified_activity_at"] is not None)
                changed = name_changed or should_claim or subtask_changed or was_timed_out
                if changed:
                    next_claimed_seq = cur_turn if should_claim else cur_claimed_seq
                    next_claimed_at = now if should_claim else row["ball_claimed_at"]
                    next_subtask = new_subtask if can_edit_subtask else (row["subtask"] or "")
                    if reset_activity:
                        conn.execute(
                            f"""
                            UPDATE rooms
                            SET {col} = ?, subtask = ?, ball_claimed_turn_seq = ?, ball_claimed_at = ?,
                                ball_activity_at = ?, timeout_notified_activity_at = NULL, timeout_message_id = NULL,
                                updated_at = ?
                            WHERE room_id = ?
                            """,
                            (client_name, next_subtask, next_claimed_seq, next_claimed_at, now, now, room_id),
                        )
                    else:
                        conn.execute(
                            f"""
                            UPDATE rooms
                            SET {col} = ?, subtask = ?, ball_claimed_turn_seq = ?, ball_claimed_at = ?, updated_at = ?
                            WHERE room_id = ?
                            """,
                            (client_name, next_subtask, next_claimed_seq, next_claimed_at, now, room_id),
                        )
                    self._record_event(conn, room_id, f"{requested_role}_joined", now)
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

        hash_input: dict[str, Any] = {
            "actor": actor,
            "action": action,
            "summary_primary": summary_primary,
            "summary_next": summary_next,
            "details": details,
        }
        if has_subtask:
            hash_input["subtask"] = cleaned_subtask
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

                # 1. Idempotency check BEFORE checking current ball ownership; must match payload AND original expected_turn_seq.
                existing_turn = conn.execute(
                    "SELECT * FROM turns WHERE room_id = ? AND actor = ? AND request_id = ?",
                    (room_id, actor, request_id),
                ).fetchone()
                if existing_turn is not None:
                    prior_expected_seq = int(existing_turn["seq"]) - 1
                    if existing_turn["payload_hash"] != p_hash or prior_expected_seq != int(raw_expected_seq):
                        raise ConflictError(
                            "idempotency_key_mismatch",
                            "request_id was already used with a different turn payload or turn sequence",
                        )
                    view = self._build_room_view(conn, room_row, include_turns=True)
                    turn_dict = self._turn_row_to_dict(existing_turn, include_details=True)
                    conn.execute("COMMIT")
                    return {"turn": turn_dict, "room": view, "replayed": True}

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

                # 4. Prevent closing the room while an unread human operator message exists.
                if action == "done":
                    latest_op_row = conn.execute(
                        """
                        SELECT COALESCE(MAX(message_id), 0) AS m
                        FROM operator_messages
                        WHERE room_id = ? AND COALESCE(message_kind, 'operator') = 'operator'
                        """,
                        (room_id,),
                    ).fetchone()
                    latest_op_id = int(latest_op_row["m"]) if latest_op_row is not None else 0
                    if latest_op_id > seen_op_id:
                        raise ConflictError(
                            "unread_operator_message",
                            (
                                f"operator posted message #{latest_op_id} in this room; "
                                f"read 'status {room_id}' and pass --seen-operator-msg {latest_op_id} "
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

                next_seq = current_turn_count + 1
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

                next_subtask = cleaned_subtask if has_subtask else (room_row["subtask"] or "")
                if not stored_client or (explicit_client and stored_client != client_name):
                    conn.execute(
                        f"""
                        UPDATE rooms
                        SET {role_col} = ?, subtask = ?, ball = ?, turn_count = ?,
                            ball_claimed_turn_seq = NULL, ball_claimed_at = NULL,
                            ball_activity_at = ?, timeout_notified_activity_at = NULL, timeout_message_id = NULL,
                            updated_at = ?, ball_updated_at = ?
                        WHERE room_id = ?
                        """,
                        (client_name, next_subtask, ball_after, next_seq, now, now, now, room_id),
                    )
                else:
                    conn.execute(
                        """
                        UPDATE rooms
                        SET subtask = ?, ball = ?, turn_count = ?,
                            ball_claimed_turn_seq = NULL, ball_claimed_at = NULL,
                            ball_activity_at = ?, timeout_notified_activity_at = NULL, timeout_message_id = NULL,
                            updated_at = ?, ball_updated_at = ?
                        WHERE room_id = ?
                        """,
                        (next_subtask, ball_after, next_seq, now, now, now, room_id),
                    )

                self._record_event(conn, room_id, f"turn_{action}", now, turn_seq=next_seq)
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
            "turn_added room_id=%s seq=%d actor=%s action=%s ball=%s",
            room_id,
            turn_dict["seq"],
            actor,
            action,
            ball_after,
        )
        return {"turn": turn_dict, "room": view, "replayed": False}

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

                name_changed = bool(explicit_client and next_client != stored_client)
                subtask_changed = bool(has_subtask and next_subtask != (room_row["subtask"] or ""))
                was_timed_out = room_row["timeout_notified_activity_at"] is not None
                changed = should_claim or name_changed or subtask_changed or was_timed_out

                if changed:
                    conn.execute(
                        f"""
                        UPDATE rooms
                        SET {role_col} = ?, subtask = ?, ball_claimed_turn_seq = ?, ball_claimed_at = ?,
                            ball_activity_at = ?, timeout_notified_activity_at = NULL, timeout_message_id = NULL,
                            updated_at = ?
                        WHERE room_id = ?
                        """,
                        (next_client, next_subtask, next_claimed_seq, next_claimed_at, now, now, room_id),
                    )
                    ev_type = (
                        "ball_claimed"
                        if (should_claim and not subtask_changed and not was_timed_out)
                        else "progress_updated"
                    )
                    self._record_event(
                        conn,
                        room_id,
                        ev_type,
                        now,
                        turn_seq=current_turn_count,
                    )
                else:
                    conn.execute(
                        "UPDATE rooms SET ball_activity_at = ? WHERE room_id = ?",
                        (now, room_id),
                    )

                updated_room = conn.execute(
                    "SELECT * FROM rooms WHERE room_id = ?", (room_id,)
                ).fetchone()
                assert updated_room is not None
                view = self._build_room_view(conn, updated_room, include_turns=True)
                self._sync_next_timeout_deadline_from_conn(conn)
                conn.execute("COMMIT")
            except Exception:
                if conn.in_transaction:
                    conn.execute("ROLLBACK")
                raise
            finally:
                conn.close()
            self._refresh_deadline_db_sig()
            if changed:
                self._bump_write_gen_and_notify()

        LOGGER.info(
            "progress_updated room_id=%s actor=%s seq=%d work_state=%s subtask=%r",
            room_id,
            actor,
            expected_seq,
            view["work_state"],
            view["subtask"],
        )
        return {"room": view, "changed": changed}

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

                existing = conn.execute(
                    "SELECT * FROM operator_messages WHERE room_id = ? AND request_id = ?",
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
                            "request_id was already used with a different operator message",
                        )
                    view = self._build_room_view(conn, room_row, include_turns=True)
                    msg_dict = self._operator_msg_row_to_dict(existing)
                    conn.execute("COMMIT")
                    return {"message": msg_dict, "room": view, "replayed": True}

                if room_row["ball"] == "done":
                    raise ConflictError("room_closed", "review room is already completed")

                target_role = resolve_operator_message_target(
                    text=text,
                    explicit_target=explicit_target_norm,
                    developer_client=room_row["developer_client"],
                    reviewer_client=room_row["reviewer_client"],
                )

                after_seq = int(room_row["turn_count"])
                cur = conn.execute(
                    """
                    INSERT INTO operator_messages (
                        room_id, after_turn_seq, author_name, target_role, text, request_id, payload_hash, created_at
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?)
                    """,
                    (room_id, after_seq, author_name, target_role, text, request_id, p_hash, now),
                )
                msg_id = int(cur.lastrowid)
                self._record_event(conn, room_id, "operator_message", now)
                updated_room = conn.execute(
                    "SELECT * FROM rooms WHERE room_id = ?", (room_id,)
                ).fetchone()
                inserted_msg = conn.execute(
                    "SELECT * FROM operator_messages WHERE message_id = ?", (msg_id,)
                ).fetchone()
                assert updated_room is not None and inserted_msg is not None
                view = self._build_room_view(conn, updated_room, include_turns=True)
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

        LOGGER.info(
            "operator_message_added room_id=%s message_id=%d after_turn_seq=%d",
            room_id,
            msg_dict["id"],
            msg_dict["after_turn_seq"],
        )
        return {"message": msg_dict, "room": view, "replayed": False}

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
    ) -> tuple[bool, int, dict[str, Any] | list[dict[str, Any]] | None, list[dict[str, Any]]]:
        """Replay historical events after `after_seq`, or signal a fresh snapshot reset if legacy rows lack snapshots."""
        with self._read_tx() as conn:
            if room_id is not None:
                rows = conn.execute(
                    """
                    SELECT event_seq, room_id, event_type, snapshot_json
                    FROM room_events
                    WHERE room_id = ? AND event_seq > ?
                    ORDER BY event_seq ASC
                    """,
                    (room_id, after_seq),
                ).fetchall()
            else:
                rows = conn.execute(
                    """
                    SELECT event_seq, room_id, event_type, snapshot_json
                    FROM room_events
                    WHERE event_seq > ?
                    ORDER BY event_seq ASC
                    """,
                    (after_seq,),
                ).fetchall()

            if any(not ev["snapshot_json"] for ev in rows):
                seq_row = conn.execute(
                    "SELECT COALESCE(MAX(event_seq), 0) AS m FROM room_events"
                ).fetchone()
                latest_seq = int(seq_row["m"]) if seq_row is not None else 0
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
                snap_obj = json.loads(ev["snapshot_json"])
                room_view = self._hydrate_historical_snapshot(
                    conn, snap_obj, include_turns=include_turns
                )
                results.append(
                    {
                        "event_seq": int(ev["event_seq"]),
                        "event_type": ev["event_type"],
                        "room": room_view,
                    }
                )
            return False, after_seq, None, results

    def events_since(
        self,
        after_seq: int,
        room_id: str | None = None,
        include_turns: bool = False,
    ) -> list[dict[str, Any]]:
        """Return historical room update events strictly after after_seq."""
        need_reset, reset_seq, reset_snap, events = self.events_since_or_reset(
            after_seq=after_seq,
            room_id=room_id,
            include_turns=include_turns,
        )
        if not need_reset:
            return events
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
        """Emit a one-shot system timeout message and SSE event for rooms silent for `opponent_timeout_sec`."""
        if self._closed or self.opponent_timeout_sec <= 0:
            return []

        now = self._clock()
        curr_sig = self._db_file_signature()
        with self._cond:
            sig_changed = curr_sig != self._deadline_db_sig
            next_dl = self._next_timeout_deadline_ts
        if not sig_changed and (next_dl is None or now < next_dl):
            return []

        cutoff = now - self.opponent_timeout_sec
        with self._read_tx() as conn:
            cand_rows = conn.execute(
                """
                SELECT room_id
                FROM rooms
                WHERE ball IN ('developer', 'reviewer')
                  AND timeout_notified_activity_at IS NULL
                  AND (ball = 'reviewer' OR turn_count > 0 OR reviewer_client != '')
                  AND COALESCE(
                      ball_activity_at,
                      CASE
                          WHEN ball_claimed_turn_seq = turn_count THEN ball_claimed_at
                          ELSE NULL
                      END,
                      ball_updated_at
                  ) <= ?
                """,
                (cutoff,),
            ).fetchall()
            if not cand_rows:
                self._sync_next_timeout_deadline_from_conn(conn)

        if not cand_rows:
            self._refresh_deadline_db_sig()
            return []

        candidate_ids = [str(r["room_id"]) for r in cand_rows]
        fired: list[dict[str, Any]] = []
        label = _format_timeout_duration(self.opponent_timeout_sec)

        with self._cond:
            if self._closed:
                return []
            now = self._clock()
            cutoff = now - self.opponent_timeout_sec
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
                    if room_row["timeout_notified_activity_at"] is not None:
                        continue
                    if ball == "developer" and cur_turn == 0 and not room_row["reviewer_client"]:
                        continue

                    raw_claimed_seq = room_row["ball_claimed_turn_seq"]
                    claimed_seq = int(raw_claimed_seq) if raw_claimed_seq is not None else None
                    raw_claimed_at = room_row["ball_claimed_at"]
                    claimed_at = (
                        float(raw_claimed_at)
                        if (raw_claimed_at is not None and claimed_seq == cur_turn)
                        else None
                    )
                    raw_act = room_row["ball_activity_at"]
                    eff_act = (
                        float(raw_act)
                        if raw_act is not None
                        else (claimed_at if claimed_at is not None else float(room_row["ball_updated_at"]))
                    )
                    if eff_act > cutoff:
                        continue

                    waiting_target = "author" if ball == "reviewer" else "reviewer"
                    opponent_name = (
                        (room_row["reviewer_client"] or "Ревьюер")
                        if ball == "reviewer"
                        else (room_row["developer_client"] or "Автор")
                    )
                    msg_text = (
                        f"Тайм-аут ожидания ({label}): от {opponent_name} нет ответа. "
                        "Проверьте, жив ли чат оппонента — возможно, закончились токены "
                        "или сессия перезагрузилась."
                    )
                    req_id = f"sys-timeout-t{cur_turn}-{int(round(eff_act * 1000))}"
                    p_hash = _payload_digest(
                        {
                            "v": 2,
                            "kind": "opponent_timeout",
                            "target_role": waiting_target,
                            "text": msg_text,
                        }
                    )
                    existing_msg = conn.execute(
                        "SELECT message_id FROM operator_messages WHERE room_id = ? AND request_id = ?",
                        (room_id, req_id),
                    ).fetchone()
                    if existing_msg is not None:
                        msg_id = int(existing_msg["message_id"])
                    else:
                        cur = conn.execute(
                            """
                            INSERT INTO operator_messages (
                                room_id, after_turn_seq, author_name, target_role, message_kind,
                                text, request_id, payload_hash, created_at
                            ) VALUES (?, ?, 'Сервер', ?, 'opponent_timeout', ?, ?, ?, ?)
                            """,
                            (room_id, cur_turn, waiting_target, msg_text, req_id, p_hash, now),
                        )
                        msg_id = int(cur.lastrowid)

                    conn.execute(
                        """
                        UPDATE rooms
                        SET timeout_notified_activity_at = ?, timeout_message_id = ?
                        WHERE room_id = ?
                        """,
                        (eff_act, msg_id, room_id),
                    )
                    self._record_event(conn, room_id, "opponent_timeout", now, turn_seq=cur_turn)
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
                "opponent_timeout_notified room_id=%s ball=%s waiting_role=%s msg_id=%s",
                view["room_id"],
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
    ) -> list[dict[str, Any]]:
        """Block until new events > after_seq arrive without polling SQLite on idle ticks."""
        if self._closed or (stop_event and stop_event.is_set()) or (abort_check and abort_check()):
            return []

        self.check_expired_opponent_timeouts()
        with self._cond:
            seen_gen = self._write_gen
        seen_sig = self._db_file_signature()
        immediate = self.events_since(
            after_seq, room_id=room_id, include_turns=include_turns
        )
        if immediate or timeout_sec <= 0:
            return immediate

        deadline = time.monotonic() + timeout_sec
        timeout_poll_sec = (
            min(1.0, max(0.03, self.opponent_timeout_sec / 2.0))
            if self.opponent_timeout_sec > 0
            else 0.5
        )
        next_timeout_check = time.monotonic() + timeout_poll_sec

        while (
            not self._closed
            and not (stop_event and stop_event.is_set())
            and not (abort_check and abort_check())
        ):
            now_mono = time.monotonic()
            if self.opponent_timeout_sec > 0 and now_mono >= next_timeout_check:
                self.check_expired_opponent_timeouts()
                next_timeout_check = time.monotonic() + timeout_poll_sec

            with self._cond:
                curr_sig = self._db_file_signature()
                if self._write_gen != seen_gen or curr_sig != seen_sig:
                    seen_gen = self._write_gen
                    seen_sig = curr_sig
                    found = self.events_since(
                        after_seq, room_id=room_id, include_turns=include_turns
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
                    after_seq, room_id=room_id, include_turns=include_turns
                )
        return []
