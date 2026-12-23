"""SQLite persistence and transactional state machine for cross-review sessions."""

from __future__ import annotations

from dataclasses import dataclass
import hashlib
import json
import logging
from pathlib import Path
import secrets
import sqlite3
import threading
import time
from typing import Any, Callable
import uuid

from .validation import (
    CheckOutcome,
    DeveloperResult,
    ProtocolValidationError,
    ROLES,
    ReviewerResult,
    SemanticRuleError,
    canonical_payload_hash,
    is_strict_int,
    validate_check_outcomes,
    validate_developer_result,
    validate_full_sha,
    validate_non_empty_text,
    validate_request_id,
    validate_reviewer_result,
)

LOGGER = logging.getLogger("xreview.store")

HEARTBEAT_TTL_SEC = 20.0
WAIT_TTL_SEC = 40.0
MAX_WAIT_TIMEOUT_SEC = 25.0


class AuthError(Exception):
    """Raised when a bearer token is missing or unauthorized for the action."""


class ConflictError(Exception):
    """Raised on turn/version/idempotency conflicts (HTTP 409)."""

    def __init__(self, code: str, message: str) -> None:
        super().__init__(message)
        self.code = code
        self.message = message


class NotFoundError(Exception):
    """Raised when a session does not exist (HTTP 404)."""


@dataclass(frozen=True)
class ActorAuth:
    session_id: str
    actor: str  # "developer" | "reviewer" | "human"


def _hash_token(token: str) -> str:
    return hashlib.sha256(token.encode("utf-8")).hexdigest()


class ReviewStore:
    """Thread-safe SQLite store implementing atomic claim/submit/control transitions."""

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
        self._lock = threading.RLock()
        self._cond = threading.Condition(self._lock)
        self._init_schema()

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
                CREATE TABLE IF NOT EXISTS sessions (
                    session_id TEXT PRIMARY KEY,
                    title TEXT NOT NULL,
                    goal TEXT NOT NULL,
                    repo_path TEXT NOT NULL,
                    base_sha TEXT NOT NULL,
                    initial_head_sha TEXT NOT NULL,
                    current_start_sha TEXT NOT NULL,
                    submitted_head_sha TEXT,
                    previous_reviewed_sha TEXT,
                    accepted_sha TEXT,
                    developer_client TEXT NOT NULL,
                    reviewer_client TEXT NOT NULL,
                    developer_token_hash TEXT NOT NULL,
                    reviewer_token_hash TEXT NOT NULL,
                    human_token_hash TEXT NOT NULL,
                    status TEXT NOT NULL,
                    status_reason TEXT NOT NULL DEFAULT '',
                    paused INTEGER NOT NULL DEFAULT 0,
                    turn_number INTEGER NOT NULL DEFAULT 1,
                    round_number INTEGER NOT NULL DEFAULT 0,
                    max_rounds INTEGER NOT NULL DEFAULT 3,
                    required_checks_json TEXT NOT NULL DEFAULT '[]',
                    human_note TEXT NOT NULL DEFAULT '',
                    stop_ack_attempt_id TEXT,
                    developer_last_wait_at REAL,
                    reviewer_last_wait_at REAL,
                    state_version INTEGER NOT NULL DEFAULT 1,
                    created_at REAL NOT NULL,
                    updated_at REAL NOT NULL
                );

                CREATE TABLE IF NOT EXISTS attempts (
                    attempt_id TEXT PRIMARY KEY,
                    session_id TEXT NOT NULL REFERENCES sessions(session_id),
                    turn_number INTEGER NOT NULL,
                    role TEXT NOT NULL,
                    start_sha TEXT NOT NULL,
                    previous_sha TEXT,
                    status TEXT NOT NULL,
                    started_at REAL NOT NULL,
                    last_heartbeat_at REAL NOT NULL,
                    finished_at REAL,
                    stop_acked_at REAL
                );

                CREATE INDEX IF NOT EXISTS idx_attempts_session_turn
                    ON attempts(session_id, turn_number);

                CREATE TABLE IF NOT EXISTS messages (
                    message_id INTEGER PRIMARY KEY AUTOINCREMENT,
                    session_id TEXT NOT NULL REFERENCES sessions(session_id),
                    turn_number INTEGER NOT NULL,
                    round_number INTEGER NOT NULL,
                    actor TEXT NOT NULL,
                    decision TEXT NOT NULL,
                    summary TEXT NOT NULL,
                    head_sha TEXT,
                    checks_json TEXT NOT NULL DEFAULT '[]',
                    files_json TEXT NOT NULL DEFAULT '[]',
                    findings_json TEXT NOT NULL DEFAULT '[]',
                    created_at REAL NOT NULL
                );

                CREATE TABLE IF NOT EXISTS findings (
                    session_id TEXT NOT NULL REFERENCES sessions(session_id),
                    finding_id TEXT NOT NULL,
                    status TEXT NOT NULL,
                    location TEXT NOT NULL,
                    problem TEXT NOT NULL,
                    verify TEXT NOT NULL,
                    opened_round INTEGER NOT NULL,
                    opened_sha TEXT NOT NULL,
                    updated_round INTEGER NOT NULL,
                    resolved_round INTEGER,
                    resolved_sha TEXT,
                    PRIMARY KEY (session_id, finding_id)
                );

                CREATE TABLE IF NOT EXISTS version_checks (
                    session_id TEXT NOT NULL REFERENCES sessions(session_id),
                    sha TEXT NOT NULL,
                    check_name TEXT NOT NULL,
                    actor TEXT NOT NULL,
                    status TEXT NOT NULL,
                    summary TEXT NOT NULL DEFAULT '',
                    exit_code INTEGER,
                    log_path TEXT NOT NULL DEFAULT '',
                    updated_at REAL NOT NULL,
                    PRIMARY KEY (session_id, sha, check_name)
                );

                CREATE TABLE IF NOT EXISTS idempotency_receipts (
                    session_id TEXT NOT NULL REFERENCES sessions(session_id),
                    actor TEXT NOT NULL,
                    request_id TEXT NOT NULL,
                    operation TEXT NOT NULL,
                    payload_hash TEXT NOT NULL,
                    http_status INTEGER NOT NULL,
                    response_json TEXT NOT NULL,
                    created_at REAL NOT NULL,
                    PRIMARY KEY (session_id, actor, request_id)
                );
                """
            )
        finally:
            conn.close()

    def verify_admin_token(self, token: str | None) -> None:
        if not token or not secrets.compare_digest(_hash_token(token), self._admin_token_hash):
            raise AuthError("invalid admin token")

    def _authenticate_session(
        self, conn: sqlite3.Connection, session_id: str, token: str | None
    ) -> tuple[sqlite3.Row, ActorAuth]:
        row = conn.execute(
            "SELECT * FROM sessions WHERE session_id = ?", (session_id,)
        ).fetchone()
        if row is None:
            raise NotFoundError(f"session not found: {session_id}")
        if not token:
            raise AuthError("missing authorization token")
        token_hash = _hash_token(token)
        if secrets.compare_digest(token_hash, row["developer_token_hash"]):
            return row, ActorAuth(session_id=session_id, actor="developer")
        if secrets.compare_digest(token_hash, row["reviewer_token_hash"]):
            return row, ActorAuth(session_id=session_id, actor="reviewer")
        if secrets.compare_digest(token_hash, row["human_token_hash"]) or secrets.compare_digest(
            token_hash, self._admin_token_hash
        ):
            return row, ActorAuth(session_id=session_id, actor="human")
        raise AuthError("invalid token for session")

    def _lookup_receipt(
        self,
        conn: sqlite3.Connection,
        session_id: str,
        actor: str,
        request_id: str,
        operation: str,
        payload_hash: str,
    ) -> dict[str, Any] | None:
        row = conn.execute(
            """
            SELECT operation, payload_hash, response_json
            FROM idempotency_receipts
            WHERE session_id = ? AND actor = ? AND request_id = ?
            """,
            (session_id, actor, request_id),
        ).fetchone()
        if row is None:
            return None
        if row["operation"] != operation or row["payload_hash"] != payload_hash:
            raise ConflictError(
                "idempotency_key_mismatch",
                "same request_id was already used with different operation or payload",
            )
        return json.loads(row["response_json"])

    def _save_receipt(
        self,
        conn: sqlite3.Connection,
        session_id: str,
        actor: str,
        request_id: str,
        operation: str,
        payload_hash: str,
        response: dict[str, Any],
        now: float,
    ) -> None:
        conn.execute(
            """
            INSERT INTO idempotency_receipts (
                session_id, actor, request_id, operation,
                payload_hash, http_status, response_json, created_at
            ) VALUES (?, ?, ?, ?, ?, 200, ?, ?)
            """,
            (
                session_id,
                actor,
                request_id,
                operation,
                payload_hash,
                json.dumps(response, ensure_ascii=False),
                now,
            ),
        )

    def create_session(self, payload: dict[str, Any], admin_token: str | None) -> dict[str, Any]:
        self.verify_admin_token(admin_token)
        title = validate_non_empty_text(payload.get("title"), "title")
        goal = validate_non_empty_text(payload.get("goal"), "goal")
        repo_path = validate_non_empty_text(payload.get("repo_path", "."), "repo_path")
        base_sha = validate_full_sha(payload.get("base_sha"), "base_sha")
        initial_head_sha = validate_full_sha(
            payload.get("initial_head_sha", base_sha), "initial_head_sha"
        )
        developer_client = validate_non_empty_text(
            payload.get("developer_client", "antigravity"), "developer_client"
        )
        reviewer_client = validate_non_empty_text(
            payload.get("reviewer_client", "codex"), "reviewer_client"
        )
        max_rounds = payload.get("max_rounds", 3)
        if not is_strict_int(max_rounds) or max_rounds < 1 or max_rounds > 20:
            raise ProtocolValidationError("max_rounds must be an integer between 1 and 20")

        raw_req_checks = payload.get("required_checks", [])
        if not isinstance(raw_req_checks, list) or any(
            not isinstance(item, str) or not item.strip() for item in raw_req_checks
        ):
            raise ProtocolValidationError("required_checks must be an array of non-empty strings")
        required_checks = [item.strip() for item in raw_req_checks]

        session_id = payload.get("session_id")
        if session_id is not None:
            session_id = validate_request_id(session_id)
        else:
            session_id = f"xr-{uuid.uuid4().hex[:12]}"

        developer_token = secrets.token_hex(24)
        reviewer_token = secrets.token_hex(24)
        human_token = secrets.token_hex(24)
        now = self._clock()

        with self._cond:
            conn = self._connect()
            try:
                conn.execute("BEGIN IMMEDIATE")
                existing = conn.execute(
                    "SELECT 1 FROM sessions WHERE session_id = ?", (session_id,)
                ).fetchone()
                if existing is not None:
                    raise ConflictError("session_exists", f"session already exists: {session_id}")
                conn.execute(
                    """
                    INSERT INTO sessions (
                        session_id, title, goal, repo_path, base_sha,
                        initial_head_sha, current_start_sha,
                        developer_client, reviewer_client,
                        developer_token_hash, reviewer_token_hash, human_token_hash,
                        status, status_reason, paused, turn_number, round_number,
                        max_rounds, required_checks_json, state_version,
                        created_at, updated_at
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 'developer_turn', '', 0, 1, 0, ?, ?, 1, ?, ?)
                    """,
                    (
                        session_id,
                        title,
                        goal,
                        repo_path,
                        base_sha,
                        initial_head_sha,
                        initial_head_sha,
                        developer_client,
                        reviewer_client,
                        _hash_token(developer_token),
                        _hash_token(reviewer_token),
                        _hash_token(human_token),
                        max_rounds,
                        json.dumps(required_checks, ensure_ascii=False),
                        now,
                        now,
                    ),
                )
                view = self._build_session_view(conn, session_id, now)
                conn.execute("COMMIT")
            except Exception:
                if conn.in_transaction:
                    conn.execute("ROLLBACK")
                raise
            finally:
                conn.close()
            self._cond.notify_all()

        LOGGER.info(
            "session_created session_id=%s status=developer_turn base_sha=%s initial_head_sha=%s max_rounds=%d",
            session_id,
            base_sha[:12],
            initial_head_sha[:12],
            max_rounds,
        )
        return {
            "session": view,
            "tokens": {
                "developer": developer_token,
                "reviewer": reviewer_token,
                "human": human_token,
            },
        }

    def list_sessions(
        self,
        token: str | None = None,
        require_auth: bool = False,
    ) -> list[dict[str, Any]]:
        now = self._clock()
        conn = self._connect()
        try:
            if not require_auth and not token:
                rows = conn.execute(
                    "SELECT session_id FROM sessions ORDER BY updated_at DESC"
                ).fetchall()
                return [
                    self._build_session_view(conn, row["session_id"], now)
                    for row in rows
                ]

            if not token:
                raise AuthError("authorization token required")
            token_hash = _hash_token(token)
            if secrets.compare_digest(token_hash, self._admin_token_hash):
                rows = conn.execute(
                    "SELECT session_id FROM sessions ORDER BY updated_at DESC"
                ).fetchall()
                return [
                    self._build_session_view(conn, row["session_id"], now)
                    for row in rows
                ]

            all_rows = conn.execute(
                """
                SELECT session_id, developer_token_hash, reviewer_token_hash, human_token_hash
                FROM sessions
                ORDER BY updated_at DESC
                """
            ).fetchall()
            matched_ids = [
                row["session_id"]
                for row in all_rows
                if (
                    secrets.compare_digest(token_hash, row["human_token_hash"])
                    or secrets.compare_digest(token_hash, row["developer_token_hash"])
                    or secrets.compare_digest(token_hash, row["reviewer_token_hash"])
                )
            ]
            if not matched_ids:
                raise AuthError("invalid authorization token")
            return [self._build_session_view(conn, sid, now) for sid in matched_ids]
        finally:
            conn.close()

    def get_session(self, session_id: str, token: str | None = None) -> dict[str, Any]:
        now = self._clock()
        conn = self._connect()
        try:
            if token is not None:
                self._authenticate_session(conn, session_id, token)
            else:
                exists = conn.execute(
                    "SELECT 1 FROM sessions WHERE session_id = ?", (session_id,)
                ).fetchone()
                if exists is None:
                    raise NotFoundError(f"session not found: {session_id}")
            return self._build_session_view(conn, session_id, now)
        finally:
            conn.close()

    def wait_for_change(
        self,
        session_id: str,
        token: str | None,
        after_version: int = 0,
        timeout_sec: float = MAX_WAIT_TIMEOUT_SEC,
    ) -> dict[str, Any]:
        bounded_timeout = max(0.0, min(float(timeout_sec), MAX_WAIT_TIMEOUT_SEC))
        now = self._clock()

        with self._cond:
            conn = self._connect()
            try:
                _, auth = self._authenticate_session(conn, session_id, token)
                if auth.actor in ROLES:
                    col = f"{auth.actor}_last_wait_at"
                    conn.execute(
                        f"UPDATE sessions SET {col} = ? WHERE session_id = ?",
                        (now, session_id),
                    )
                view = self._build_session_view(conn, session_id, now)
            finally:
                conn.close()

            if view["state_version"] > after_version or bounded_timeout == 0.0:
                return view

            deadline = time.monotonic() + bounded_timeout
            while True:
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    break
                self._cond.wait(timeout=remaining)
                conn = self._connect()
                try:
                    view = self._build_session_view(conn, session_id, self._clock())
                finally:
                    conn.close()
                if view["state_version"] > after_version:
                    return view

            conn = self._connect()
            try:
                return self._build_session_view(conn, session_id, self._clock())
            finally:
                conn.close()

    def claim_turn(
        self, session_id: str, token: str | None, payload: dict[str, Any]
    ) -> dict[str, Any]:
        request_id = validate_request_id(payload.get("request_id"))
        turn_number = payload.get("turn_number")
        if not is_strict_int(turn_number) or turn_number < 1:
            raise ProtocolValidationError("turn_number must be a positive integer")
        payload_hash = canonical_payload_hash("claim", {"turn_number": turn_number})

        with self._cond:
            now = self._clock()
            conn = self._connect()
            try:
                conn.execute("BEGIN IMMEDIATE")
                session, auth = self._authenticate_session(conn, session_id, token)
                if auth.actor not in ROLES:
                    raise AuthError("only developer or reviewer token may claim a turn")

                cached = self._lookup_receipt(
                    conn, session_id, auth.actor, request_id, "claim", payload_hash
                )
                if cached is not None:
                    conn.execute("COMMIT")
                    return cached

                expected_status = f"{auth.actor}_turn"
                if session["status"] != expected_status:
                    raise ConflictError(
                        "not_your_turn",
                        f"session status is {session['status']!r}, cannot claim for {auth.actor}",
                    )
                if session["turn_number"] != turn_number:
                    raise ConflictError(
                        "turn_mismatch",
                        f"expected turn {session['turn_number']}, got {turn_number}",
                    )
                if session["paused"]:
                    raise ConflictError("session_paused", "session is paused by human")

                active = conn.execute(
                    """
                    SELECT attempt_id FROM attempts
                    WHERE session_id = ? AND turn_number = ? AND status = 'running'
                    """,
                    (session_id, turn_number),
                ).fetchone()
                if active is not None:
                    raise ConflictError(
                        "already_claimed",
                        f"turn {turn_number} is already claimed by attempt {active['attempt_id']}",
                    )

                if auth.actor == "developer":
                    start_sha = session["current_start_sha"]
                    previous_sha = session["submitted_head_sha"]
                else:
                    if not session["submitted_head_sha"]:
                        raise ConflictError(
                            "missing_submitted_sha",
                            "reviewer cannot claim before developer submits a commit",
                        )
                    start_sha = session["submitted_head_sha"]
                    previous_sha = session["previous_reviewed_sha"]

                attempt_id = f"att-{uuid.uuid4().hex[:16]}"
                conn.execute(
                    """
                    INSERT INTO attempts (
                        attempt_id, session_id, turn_number, role,
                        start_sha, previous_sha, status, started_at, last_heartbeat_at
                    ) VALUES (?, ?, ?, ?, ?, ?, 'running', ?, ?)
                    """,
                    (
                        attempt_id,
                        session_id,
                        turn_number,
                        auth.actor,
                        start_sha,
                        previous_sha,
                        now,
                        now,
                    ),
                )
                new_version = session["state_version"] + 1
                conn.execute(
                    "UPDATE sessions SET state_version = ?, updated_at = ? WHERE session_id = ?",
                    (new_version, now, session_id),
                )
                view = self._build_session_view(conn, session_id, now)
                response = {
                    "receipt_type": "claim",
                    "session_id": session_id,
                    "attempt_id": attempt_id,
                    "role": auth.actor,
                    "turn_number": turn_number,
                    "round_number": session["round_number"],
                    "max_rounds": session["max_rounds"],
                    "base_sha": session["base_sha"],
                    "start_sha": start_sha,
                    "head_sha": session["submitted_head_sha"],
                    "previous_sha": previous_sha,
                    "session": view,
                }
                self._save_receipt(
                    conn, session_id, auth.actor, request_id, "claim", payload_hash, response, now
                )
                conn.execute("COMMIT")
            except Exception:
                if conn.in_transaction:
                    conn.execute("ROLLBACK")
                raise
            finally:
                conn.close()
            self._cond.notify_all()

        LOGGER.info(
            "turn_claimed session_id=%s actor=%s turn=%d attempt_id=%s start_sha=%s",
            session_id,
            auth.actor,
            turn_number,
            attempt_id,
            start_sha[:12],
        )
        return response

    def heartbeat(
        self, session_id: str, token: str | None, payload: dict[str, Any]
    ) -> dict[str, Any]:
        attempt_id = validate_non_empty_text(payload.get("attempt_id"), "attempt_id")
        now = self._clock()
        with self._cond:
            conn = self._connect()
            try:
                conn.execute("BEGIN IMMEDIATE")
                session, auth = self._authenticate_session(conn, session_id, token)
                if auth.actor not in ROLES:
                    raise AuthError("only developer or reviewer token may send heartbeat")
                attempt = conn.execute(
                    """
                    SELECT * FROM attempts
                    WHERE attempt_id = ? AND session_id = ? AND role = ?
                    """,
                    (attempt_id, session_id, auth.actor),
                ).fetchone()
                if attempt is None:
                    raise NotFoundError(f"attempt not found: {attempt_id}")
                if attempt["status"] == "running":
                    conn.execute(
                        "UPDATE attempts SET last_heartbeat_at = ? WHERE attempt_id = ?",
                        (now, attempt_id),
                    )
                conn.execute("COMMIT")
                stop_requested = (
                    attempt["status"] == "revoked"
                    or session["status"] in ("stopped", "accepted")
                )
                return {
                    "attempt_id": attempt_id,
                    "attempt_status": attempt["status"],
                    "session_status": session["status"],
                    "stop_requested": stop_requested,
                }
            except Exception:
                if conn.in_transaction:
                    conn.execute("ROLLBACK")
                raise
            finally:
                conn.close()

    def ack_stop(
        self, session_id: str, token: str | None, payload: dict[str, Any]
    ) -> dict[str, Any]:
        request_id = validate_request_id(payload.get("request_id"))
        attempt_id = validate_non_empty_text(payload.get("attempt_id"), "attempt_id")
        payload_hash = canonical_payload_hash("ack_stop", {"attempt_id": attempt_id})

        with self._cond:
            now = self._clock()
            conn = self._connect()
            try:
                conn.execute("BEGIN IMMEDIATE")
                session, auth = self._authenticate_session(conn, session_id, token)
                if auth.actor not in ROLES:
                    raise AuthError("only developer or reviewer token may ack stop")

                cached = self._lookup_receipt(
                    conn, session_id, auth.actor, request_id, "ack_stop", payload_hash
                )
                if cached is not None:
                    conn.execute("COMMIT")
                    return cached

                attempt = conn.execute(
                    "SELECT * FROM attempts WHERE attempt_id = ? AND session_id = ? AND role = ?",
                    (attempt_id, session_id, auth.actor),
                ).fetchone()
                if attempt is None:
                    raise NotFoundError(f"attempt not found: {attempt_id}")

                conn.execute(
                    "UPDATE attempts SET stop_acked_at = COALESCE(stop_acked_at, ?) WHERE attempt_id = ?",
                    (now, attempt_id),
                )
                new_version = session["state_version"] + 1
                clear_pending = (
                    None
                    if session["stop_ack_attempt_id"] == attempt_id
                    else session["stop_ack_attempt_id"]
                )
                conn.execute(
                    """
                    UPDATE sessions
                    SET stop_ack_attempt_id = ?, state_version = ?, updated_at = ?
                    WHERE session_id = ?
                    """,
                    (clear_pending, new_version, now, session_id),
                )
                view = self._build_session_view(conn, session_id, now)
                response = {"receipt_type": "ack_stop", "attempt_id": attempt_id, "session": view}
                self._save_receipt(
                    conn, session_id, auth.actor, request_id, "ack_stop", payload_hash, response, now
                )
                conn.execute("COMMIT")
            except Exception:
                if conn.in_transaction:
                    conn.execute("ROLLBACK")
                raise
            finally:
                conn.close()
            self._cond.notify_all()

        LOGGER.info(
            "stop_acknowledged session_id=%s actor=%s attempt_id=%s",
            session_id,
            auth.actor,
            attempt_id,
        )
        return response

    def submit_turn(
        self, session_id: str, token: str | None, payload: dict[str, Any]
    ) -> dict[str, Any]:
        request_id = validate_request_id(payload.get("request_id"))
        turn_number = payload.get("turn_number")
        if not is_strict_int(turn_number) or turn_number < 1:
            raise ProtocolValidationError("turn_number must be a positive integer")
        attempt_id = validate_non_empty_text(payload.get("attempt_id"), "attempt_id")
        raw_result = payload.get("result")
        if not isinstance(raw_result, dict):
            raise ProtocolValidationError("result must be a JSON object")
        check_outcomes = validate_check_outcomes(payload.get("check_outcomes"))

        hash_input = {
            "turn_number": turn_number,
            "attempt_id": attempt_id,
            "start_sha": payload.get("start_sha"),
            "head_sha": payload.get("head_sha"),
            "result": raw_result,
            "check_outcomes": [item.to_dict() for item in check_outcomes],
        }
        payload_hash = canonical_payload_hash("submit", hash_input)

        with self._cond:
            now = self._clock()
            conn = self._connect()
            try:
                conn.execute("BEGIN IMMEDIATE")
                session, auth = self._authenticate_session(conn, session_id, token)
                if auth.actor not in ROLES:
                    raise AuthError("only developer or reviewer token may submit a turn")

                # Idempotency check BEFORE validating current turn or active status.
                cached = self._lookup_receipt(
                    conn, session_id, auth.actor, request_id, "submit", payload_hash
                )
                if cached is not None:
                    conn.execute("COMMIT")
                    return cached

                if session["status"] in ("accepted", "stopped"):
                    raise ConflictError(
                        "session_closed",
                        f"session is already closed with status {session['status']!r}",
                    )
                expected_status = f"{auth.actor}_turn"
                if session["status"] != expected_status:
                    raise ConflictError(
                        "not_your_turn",
                        f"session status is {session['status']!r}, expected {expected_status!r}",
                    )
                if session["turn_number"] != turn_number:
                    raise ConflictError(
                        "turn_mismatch",
                        f"expected turn {session['turn_number']}, got {turn_number}",
                    )

                attempt = conn.execute(
                    """
                    SELECT * FROM attempts
                    WHERE attempt_id = ? AND session_id = ? AND turn_number = ? AND role = ?
                    """,
                    (attempt_id, session_id, turn_number, auth.actor),
                ).fetchone()
                if attempt is None:
                    raise ConflictError("invalid_attempt", "matching attempt not found for turn")
                if attempt["status"] != "running":
                    raise ConflictError(
                        "attempt_not_active",
                        f"attempt status is {attempt['status']!r}",
                    )

                prev_status = session["status"]
                if auth.actor == "developer":
                    dev_result = validate_developer_result(raw_result)
                    new_status, status_reason, round_number, head_sha = self._apply_developer_submit(
                        conn,
                        session,
                        attempt,
                        payload,
                        dev_result,
                        check_outcomes,
                        now,
                    )
                    decision = dev_result.decision
                else:
                    rev_result = validate_reviewer_result(raw_result)
                    new_status, status_reason, round_number, head_sha = self._apply_reviewer_submit(
                        conn,
                        session,
                        attempt,
                        payload,
                        rev_result,
                        check_outcomes,
                        now,
                    )
                    decision = rev_result.decision

                conn.execute(
                    """
                    UPDATE attempts
                    SET status = 'completed', last_heartbeat_at = ?, finished_at = ?
                    WHERE attempt_id = ?
                    """,
                    (now, now, attempt_id),
                )
                new_turn = session["turn_number"] + 1
                new_version = session["state_version"] + 1
                conn.execute(
                    """
                    UPDATE sessions
                    SET status = ?, status_reason = ?, round_number = ?,
                        turn_number = ?, state_version = ?, updated_at = ?
                    WHERE session_id = ?
                    """,
                    (
                        new_status,
                        status_reason,
                        round_number,
                        new_turn,
                        new_version,
                        now,
                        session_id,
                    ),
                )
                view = self._build_session_view(conn, session_id, now)
                response = {
                    "receipt_type": "submit",
                    "session_id": session_id,
                    "attempt_id": attempt_id,
                    "actor": auth.actor,
                    "submitted_turn": turn_number,
                    "decision": decision,
                    "head_sha": head_sha,
                    "next_status": new_status,
                    "session": view,
                }
                self._save_receipt(
                    conn, session_id, auth.actor, request_id, "submit", payload_hash, response, now
                )
                conn.execute("COMMIT")
            except SemanticRuleError as exc:
                if conn.in_transaction:
                    conn.execute("ROLLBACK")
                raise ProtocolValidationError(str(exc)) from exc
            except Exception:
                if conn.in_transaction:
                    conn.execute("ROLLBACK")
                raise
            finally:
                conn.close()
            self._cond.notify_all()

        LOGGER.info(
            "turn_submitted session_id=%s actor=%s turn=%d decision=%s transition=%s->%s reason=%s",
            session_id,
            auth.actor,
            turn_number,
            decision,
            prev_status,
            new_status,
            status_reason or "normal",
        )
        return response

    def _record_check_outcomes(
        self,
        conn: sqlite3.Connection,
        session_id: str,
        sha: str,
        actor: str,
        outcomes: tuple[CheckOutcome, ...],
        now: float,
    ) -> None:
        for item in outcomes:
            conn.execute(
                """
                INSERT INTO version_checks (
                    session_id, sha, check_name, actor, status,
                    summary, exit_code, log_path, updated_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(session_id, sha, check_name) DO UPDATE SET
                    actor = excluded.actor,
                    status = excluded.status,
                    summary = excluded.summary,
                    exit_code = excluded.exit_code,
                    log_path = excluded.log_path,
                    updated_at = excluded.updated_at
                """,
                (
                    session_id,
                    sha,
                    item.name,
                    actor,
                    item.status,
                    item.summary,
                    item.exit_code,
                    item.log_path,
                    now,
                ),
            )

    def _required_checks_passed(
        self, conn: sqlite3.Connection, session: sqlite3.Row, sha: str
    ) -> tuple[bool, list[str]]:
        required: list[str] = json.loads(session["required_checks_json"])
        if not required:
            return True, []
        rows = conn.execute(
            "SELECT check_name, status FROM version_checks WHERE session_id = ? AND sha = ?",
            (session["session_id"], sha),
        ).fetchall()
        by_name = {row["check_name"]: row["status"] for row in rows}
        missing_or_failed = [name for name in required if by_name.get(name) != "passed"]
        return len(missing_or_failed) == 0, missing_or_failed

    def _apply_developer_submit(
        self,
        conn: sqlite3.Connection,
        session: sqlite3.Row,
        attempt: sqlite3.Row,
        payload: dict[str, Any],
        dev_result: DeveloperResult,
        check_outcomes: tuple[CheckOutcome, ...],
        now: float,
    ) -> tuple[str, str, int, str | None]:
        session_id = session["session_id"]
        round_number = int(session["round_number"])

        if dev_result.decision == "ready":
            start_sha = validate_full_sha(payload.get("start_sha"), "start_sha")
            head_sha = validate_full_sha(payload.get("head_sha"), "head_sha")
            if start_sha != session["current_start_sha"] or start_sha != attempt["start_sha"]:
                raise ConflictError(
                    "start_sha_mismatch",
                    f"expected start_sha {session['current_start_sha']}, got {start_sha}",
                )
            round_number += 1
            prev_submitted = session["submitted_head_sha"]
            conn.execute(
                """
                UPDATE sessions
                SET previous_reviewed_sha = ?,
                    submitted_head_sha = ?,
                    current_start_sha = ?
                WHERE session_id = ?
                """,
                (prev_submitted, head_sha, head_sha, session_id),
            )
            self._record_check_outcomes(
                conn, session_id, head_sha, "developer", check_outcomes, now
            )
            conn.execute(
                """
                INSERT INTO messages (
                    session_id, turn_number, round_number, actor, decision,
                    summary, head_sha, checks_json, files_json, created_at
                ) VALUES (?, ?, ?, 'developer', 'ready', ?, ?, ?, ?, ?)
                """,
                (
                    session_id,
                    session["turn_number"],
                    round_number,
                    dev_result.summary,
                    head_sha,
                    json.dumps(list(dev_result.checks), ensure_ascii=False),
                    json.dumps(list(dev_result.files), ensure_ascii=False),
                    now,
                ),
            )
            if session["paused"]:
                return "needs_human", "paused_by_human", round_number, head_sha
            return "reviewer_turn", "", round_number, head_sha

        # decision == "needs_human" (does not consume a round or overwrite current_start_sha)
        optional_head = payload.get("head_sha")
        head_sha = (
            validate_full_sha(optional_head, "head_sha")
            if optional_head is not None
            else session["current_start_sha"]
        )
        conn.execute(
            """
            INSERT INTO messages (
                session_id, turn_number, round_number, actor, decision,
                summary, head_sha, checks_json, files_json, created_at
            ) VALUES (?, ?, ?, 'developer', 'needs_human', ?, ?, ?, ?, ?)
            """,
            (
                session_id,
                session["turn_number"],
                round_number,
                dev_result.summary,
                head_sha,
                json.dumps(list(dev_result.checks), ensure_ascii=False),
                json.dumps(list(dev_result.files), ensure_ascii=False),
                now,
            ),
        )
        return "needs_human", "developer_requested_human", round_number, head_sha

    def _apply_reviewer_submit(
        self,
        conn: sqlite3.Connection,
        session: sqlite3.Row,
        attempt: sqlite3.Row,
        payload: dict[str, Any],
        rev_result: ReviewerResult,
        check_outcomes: tuple[CheckOutcome, ...],
        now: float,
    ) -> tuple[str, str, int, str]:
        session_id = session["session_id"]
        round_number = int(session["round_number"])
        head_sha = validate_full_sha(payload.get("head_sha"), "head_sha")
        if head_sha != session["submitted_head_sha"] or head_sha != attempt["start_sha"]:
            raise ConflictError(
                "reviewed_sha_mismatch",
                f"reviewer must submit for {session['submitted_head_sha']}, got {head_sha}",
            )

        self._record_check_outcomes(
            conn, session_id, head_sha, "reviewer", check_outcomes, now
        )
        conn.execute(
            """
            INSERT INTO messages (
                session_id, turn_number, round_number, actor, decision,
                summary, head_sha, checks_json, findings_json, created_at
            ) VALUES (?, ?, ?, 'reviewer', ?, ?, ?, ?, ?, ?)
            """,
            (
                session_id,
                session["turn_number"],
                round_number,
                rev_result.decision,
                rev_result.summary,
                head_sha,
                json.dumps(list(rev_result.checks), ensure_ascii=False),
                json.dumps([item.to_dict() for item in rev_result.findings], ensure_ascii=False),
                now,
            ),
        )

        if rev_result.decision in ("accept", "changes_requested"):
            self._sync_findings_ledger(
                conn, session_id, round_number, head_sha, rev_result.findings
            )
        elif rev_result.findings:
            self._upsert_open_findings_only(
                conn, session_id, round_number, head_sha, rev_result.findings
            )

        if session["paused"]:
            return "needs_human", "paused_by_human", round_number, head_sha

        if rev_result.decision == "needs_human":
            return "needs_human", "reviewer_requested_human", round_number, head_sha

        if rev_result.decision == "accept":
            checks_ok, failed_names = self._required_checks_passed(conn, session, head_sha)
            if not checks_ok:
                return (
                    "needs_human",
                    f"required_checks_not_passed:{','.join(failed_names)}",
                    round_number,
                    head_sha,
                )
            conn.execute(
                "UPDATE sessions SET accepted_sha = ? WHERE session_id = ?",
                (head_sha, session_id),
            )
            return "accepted", "", round_number, head_sha

        # changes_requested
        if round_number >= int(session["max_rounds"]):
            return "needs_human", "round_limit_reached", round_number, head_sha
        return "developer_turn", "", round_number, head_sha

    def _sync_findings_ledger(
        self,
        conn: sqlite3.Connection,
        session_id: str,
        round_number: int,
        head_sha: str,
        open_items: tuple[Any, ...],
    ) -> None:
        active_ids = {item.id for item in open_items}
        existing_open = conn.execute(
            "SELECT finding_id FROM findings WHERE session_id = ? AND status = 'open'",
            (session_id,),
        ).fetchall()
        for row in existing_open:
            if row["finding_id"] not in active_ids:
                conn.execute(
                    """
                    UPDATE findings
                    SET status = 'resolved',
                        updated_round = ?,
                        resolved_round = ?,
                        resolved_sha = ?
                    WHERE session_id = ? AND finding_id = ?
                    """,
                    (round_number, round_number, head_sha, session_id, row["finding_id"]),
                )
        self._upsert_open_findings_only(conn, session_id, round_number, head_sha, open_items)

    def _upsert_open_findings_only(
        self,
        conn: sqlite3.Connection,
        session_id: str,
        round_number: int,
        head_sha: str,
        open_items: tuple[Any, ...],
    ) -> None:
        for item in open_items:
            conn.execute(
                """
                INSERT INTO findings (
                    session_id, finding_id, status, location, problem, verify,
                    opened_round, opened_sha, updated_round, resolved_round, resolved_sha
                ) VALUES (?, ?, 'open', ?, ?, ?, ?, ?, ?, NULL, NULL)
                ON CONFLICT(session_id, finding_id) DO UPDATE SET
                    status = 'open',
                    location = excluded.location,
                    problem = excluded.problem,
                    verify = excluded.verify,
                    updated_round = excluded.updated_round,
                    resolved_round = NULL,
                    resolved_sha = NULL
                """,
                (
                    session_id,
                    item.id,
                    item.location,
                    item.problem,
                    item.verify,
                    round_number,
                    head_sha,
                    round_number,
                ),
            )

    def control_session(
        self, session_id: str, token: str | None, payload: dict[str, Any]
    ) -> dict[str, Any]:
        request_id = validate_request_id(payload.get("request_id"))
        action = validate_non_empty_text(payload.get("action"), "action")
        expected_version = payload.get("expected_state_version")
        if not is_strict_int(expected_version) or expected_version < 1:
            raise ProtocolValidationError("expected_state_version must be a positive integer")

        clean_payload = {
            "action": action,
            "expected_state_version": expected_version,
            "note": payload.get("note", ""),
            "next_role": payload.get("next_role"),
            "add_rounds": payload.get("add_rounds", 0),
            "expected_head_sha": payload.get("expected_head_sha"),
        }
        payload_hash = canonical_payload_hash("control", clean_payload)

        with self._cond:
            now = self._clock()
            conn = self._connect()
            try:
                conn.execute("BEGIN IMMEDIATE")
                session, auth = self._authenticate_session(conn, session_id, token)
                if auth.actor != "human":
                    raise AuthError("only human token may perform control actions")

                cached = self._lookup_receipt(
                    conn, session_id, "human", request_id, "control", payload_hash
                )
                if cached is not None:
                    conn.execute("COMMIT")
                    return cached

                if session["state_version"] != expected_version:
                    raise ConflictError(
                        "stale_state_version",
                        f"browser state_version {expected_version} is stale (current {session['state_version']})",
                    )

                prev_status = session["status"]
                if action == "pause":
                    if prev_status in ("accepted", "stopped"):
                        raise ConflictError("session_closed", "cannot pause closed session")
                    conn.execute(
                        "UPDATE sessions SET paused = 1, state_version = state_version + 1, updated_at = ? WHERE session_id = ?",
                        (now, session_id),
                    )
                elif action == "unpause":
                    if prev_status in ("accepted", "stopped"):
                        raise ConflictError("session_closed", "cannot unpause closed session")
                    conn.execute(
                        "UPDATE sessions SET paused = 0, state_version = state_version + 1, updated_at = ? WHERE session_id = ?",
                        (now, session_id),
                    )
                elif action == "resolve":
                    if prev_status in ("accepted", "stopped"):
                        raise ConflictError("session_closed", "cannot resolve closed session")
                    next_role = payload.get("next_role")
                    if next_role not in ROLES:
                        raise ProtocolValidationError("next_role must be 'developer' or 'reviewer'")
                    if next_role == "reviewer" and not session["submitted_head_sha"]:
                        raise ProtocolValidationError(
                            "cannot assign reviewer before developer submits the first commit"
                        )
                    add_rounds = payload.get("add_rounds", 0)
                    if not is_strict_int(add_rounds) or add_rounds < 0 or add_rounds > 20:
                        raise ProtocolValidationError("add_rounds must be integer 0..20")
                    new_max_rounds = int(session["max_rounds"]) + add_rounds
                    if (
                        session["status_reason"] == "round_limit_reached"
                        and int(session["round_number"]) >= new_max_rounds
                    ):
                        raise ProtocolValidationError(
                            "round limit was reached; add at least 1 round to continue"
                        )
                    note = payload.get("note", "")
                    if not isinstance(note, str):
                        raise ProtocolValidationError("note must be a string")
                    note_clean = note.strip()

                    running = conn.execute(
                        "SELECT attempt_id FROM attempts WHERE session_id = ? AND status = 'running'",
                        (session_id,),
                    ).fetchone()
                    if running is not None:
                        raise ConflictError(
                            "attempt_still_running",
                            "cannot reassign turn while an attempt is running; use pause or stop first",
                        )

                    conn.execute(
                        """
                        INSERT INTO messages (
                            session_id, turn_number, round_number, actor, decision,
                            summary, head_sha, created_at
                        ) VALUES (?, ?, ?, 'human', ?, ?, ?, ?)
                        """,
                        (
                            session_id,
                            session["turn_number"],
                            session["round_number"],
                            f"assign_{next_role}",
                            note_clean or f"Turn assigned to {next_role}",
                            session["submitted_head_sha"],
                            now,
                        ),
                    )
                    conn.execute(
                        """
                        UPDATE sessions
                        SET status = ?, status_reason = '', paused = 0,
                            max_rounds = ?, human_note = ?,
                            turn_number = turn_number + 1,
                            state_version = state_version + 1,
                            updated_at = ?
                        WHERE session_id = ?
                        """,
                        (
                            f"{next_role}_turn",
                            new_max_rounds,
                            note_clean,
                            now,
                            session_id,
                        ),
                    )
                elif action == "accept":
                    if prev_status in ("accepted", "stopped"):
                        raise ConflictError("session_closed", "session is already closed")
                    if not session["submitted_head_sha"]:
                        raise ProtocolValidationError(
                            "cannot accept before at least one commit SHA has been submitted"
                        )
                    expected_sha = validate_full_sha(
                        payload.get("expected_head_sha"), "expected_head_sha"
                    )
                    if expected_sha != session["submitted_head_sha"]:
                        raise ConflictError(
                            "head_sha_mismatch",
                            f"expected_head_sha {expected_sha} does not match current submitted_head_sha {session['submitted_head_sha']}",
                        )
                    note_clean = str(payload.get("note", "")).strip() or "Accepted manually by human"
                    revoked_id = self._revoke_running_attempt(conn, session_id, now)
                    conn.execute(
                        """
                        INSERT INTO messages (
                            session_id, turn_number, round_number, actor, decision,
                            summary, head_sha, created_at
                        ) VALUES (?, ?, ?, 'human', 'accept', ?, ?, ?)
                        """,
                        (
                            session_id,
                            session["turn_number"],
                            session["round_number"],
                            note_clean,
                            expected_sha,
                            now,
                        ),
                    )
                    conn.execute(
                        """
                        UPDATE sessions
                        SET status = 'accepted', status_reason = 'accepted_by_human',
                            accepted_sha = ?, paused = 0,
                            stop_ack_attempt_id = COALESCE(?, stop_ack_attempt_id),
                            turn_number = turn_number + 1,
                            state_version = state_version + 1,
                            updated_at = ?
                        WHERE session_id = ?
                        """,
                        (expected_sha, revoked_id, now, session_id),
                    )
                elif action == "stop":
                    if prev_status in ("accepted", "stopped"):
                        raise ConflictError("session_closed", "session is already closed")
                    note_clean = str(payload.get("note", "")).strip() or "Stopped by human"
                    revoked_id = self._revoke_running_attempt(conn, session_id, now)
                    conn.execute(
                        """
                        INSERT INTO messages (
                            session_id, turn_number, round_number, actor, decision,
                            summary, head_sha, created_at
                        ) VALUES (?, ?, ?, 'human', 'stop', ?, ?, ?)
                        """,
                        (
                            session_id,
                            session["turn_number"],
                            session["round_number"],
                            note_clean,
                            session["submitted_head_sha"],
                            now,
                        ),
                    )
                    conn.execute(
                        """
                        UPDATE sessions
                        SET status = 'stopped', status_reason = 'stopped_by_human',
                            paused = 0,
                            stop_ack_attempt_id = COALESCE(?, stop_ack_attempt_id),
                            turn_number = turn_number + 1,
                            state_version = state_version + 1,
                            updated_at = ?
                        WHERE session_id = ?
                        """,
                        (revoked_id, now, session_id),
                    )
                else:
                    raise ProtocolValidationError(f"unknown control action: {action!r}")

                view = self._build_session_view(conn, session_id, now)
                response = {"receipt_type": "control", "action": action, "session": view}
                self._save_receipt(
                    conn, session_id, "human", request_id, "control", payload_hash, response, now
                )
                conn.execute("COMMIT")
            except Exception:
                if conn.in_transaction:
                    conn.execute("ROLLBACK")
                raise
            finally:
                conn.close()
            self._cond.notify_all()

        LOGGER.info(
            "human_control session_id=%s action=%s prev_status=%s new_status=%s",
            session_id,
            action,
            prev_status,
            view["status"],
        )
        return response

    def _revoke_running_attempt(
        self, conn: sqlite3.Connection, session_id: str, now: float
    ) -> str | None:
        running = conn.execute(
            "SELECT attempt_id FROM attempts WHERE session_id = ? AND status = 'running'",
            (session_id,),
        ).fetchone()
        if running is None:
            return None
        attempt_id = str(running["attempt_id"])
        conn.execute(
            "UPDATE attempts SET status = 'revoked', finished_at = ? WHERE attempt_id = ?",
            (now, attempt_id),
        )
        return attempt_id

    def _build_session_view(
        self, conn: sqlite3.Connection, session_id: str, now: float
    ) -> dict[str, Any]:
        session = conn.execute(
            "SELECT * FROM sessions WHERE session_id = ?", (session_id,)
        ).fetchone()
        if session is None:
            raise NotFoundError(f"session not found: {session_id}")

        running_attempt = conn.execute(
            """
            SELECT * FROM attempts
            WHERE session_id = ? AND status = 'running'
            ORDER BY started_at DESC LIMIT 1
            """,
            (session_id,),
        ).fetchone()

        pending_stop_attempt = None
        if session["stop_ack_attempt_id"]:
            pending_stop_attempt = conn.execute(
                "SELECT * FROM attempts WHERE attempt_id = ?",
                (session["stop_ack_attempt_id"],),
            ).fetchone()

        findings_rows = conn.execute(
            """
            SELECT * FROM findings
            WHERE session_id = ?
            ORDER BY opened_round ASC, finding_id ASC
            """,
            (session_id,),
        ).fetchall()

        messages_rows = conn.execute(
            """
            SELECT * FROM messages
            WHERE session_id = ?
            ORDER BY message_id ASC
            """,
            (session_id,),
        ).fetchall()

        target_sha = session["submitted_head_sha"] or session["current_start_sha"]
        checks_rows = conn.execute(
            """
            SELECT * FROM version_checks
            WHERE session_id = ? AND sha = ?
            ORDER BY check_name ASC
            """,
            (session_id, target_sha),
        ).fetchall()

        participants: dict[str, Any] = {}
        for role in ("developer", "reviewer"):
            participants[role] = self._compute_participant_state(
                session, role, running_attempt, pending_stop_attempt, now
            )

        active_role: str | None = None
        if session["status"] == "developer_turn":
            active_role = "developer"
        elif session["status"] == "reviewer_turn":
            active_role = "reviewer"
        elif session["status"] == "needs_human":
            active_role = "human"

        display_status = session["status"]
        if session["stop_ack_attempt_id"]:
            display_status = "stop_requested"

        findings_list = [
            {
                "id": row["finding_id"],
                "status": row["status"],
                "location": row["location"],
                "problem": row["problem"],
                "verify": row["verify"],
                "opened_round": row["opened_round"],
                "opened_sha": row["opened_sha"],
                "updated_round": row["updated_round"],
                "resolved_round": row["resolved_round"],
                "resolved_sha": row["resolved_sha"],
            }
            for row in findings_rows
        ]

        return {
            "session_id": session["session_id"],
            "title": session["title"],
            "goal": session["goal"],
            "repo_path": session["repo_path"],
            "base_sha": session["base_sha"],
            "initial_head_sha": session["initial_head_sha"],
            "current_start_sha": session["current_start_sha"],
            "submitted_head_sha": session["submitted_head_sha"],
            "previous_reviewed_sha": session["previous_reviewed_sha"],
            "accepted_sha": session["accepted_sha"],
            "developer_client": session["developer_client"],
            "reviewer_client": session["reviewer_client"],
            "status": session["status"],
            "display_status": display_status,
            "status_reason": session["status_reason"],
            "active_role": active_role,
            "paused": bool(session["paused"]),
            "turn_number": session["turn_number"],
            "round_number": session["round_number"],
            "max_rounds": session["max_rounds"],
            "required_checks": json.loads(session["required_checks_json"]),
            "human_note": session["human_note"],
            "stop_ack_pending": bool(session["stop_ack_attempt_id"]),
            "stop_ack_attempt_id": session["stop_ack_attempt_id"],
            "active_attempt_id": running_attempt["attempt_id"] if running_attempt else None,
            "participants": participants,
            "version_checks_sha": target_sha,
            "version_checks": [
                {
                    "name": row["check_name"],
                    "actor": row["actor"],
                    "status": row["status"],
                    "summary": row["summary"],
                    "exit_code": row["exit_code"],
                    "log_path": row["log_path"],
                }
                for row in checks_rows
            ],
            "findings": findings_list,
            "open_findings": [item for item in findings_list if item["status"] == "open"],
            "messages": [
                {
                    "message_id": row["message_id"],
                    "turn_number": row["turn_number"],
                    "round_number": row["round_number"],
                    "actor": row["actor"],
                    "decision": row["decision"],
                    "summary": row["summary"],
                    "head_sha": row["head_sha"],
                    "checks": json.loads(row["checks_json"]),
                    "files": json.loads(row["files_json"]),
                    "findings": json.loads(row["findings_json"]),
                    "created_at": row["created_at"],
                }
                for row in messages_rows
            ],
            "state_version": session["state_version"],
            "created_at": session["created_at"],
            "updated_at": session["updated_at"],
        }

    def _compute_participant_state(
        self,
        session: sqlite3.Row,
        role: str,
        running_attempt: sqlite3.Row | None,
        pending_stop_attempt: sqlite3.Row | None,
        now: float,
    ) -> dict[str, Any]:
        client_name = session[f"{role}_client"]
        last_wait = session[f"{role}_last_wait_at"]

        if pending_stop_attempt is not None and pending_stop_attempt["role"] == role:
            last_sig = pending_stop_attempt["last_heartbeat_at"]
            return {
                "role": role,
                "client": client_name,
                "process_state": "stop_requested",
                "label": "остановка запрошена",
                "attempt_id": pending_stop_attempt["attempt_id"],
                "last_signal_at": last_sig,
                "last_signal_ago_sec": round(max(0.0, now - last_sig), 1),
                "turn_duration_sec": round(
                    max(0.0, now - pending_stop_attempt["started_at"]), 1
                ),
            }

        if running_attempt is not None and running_attempt["role"] == role:
            last_sig = running_attempt["last_heartbeat_at"]
            ago = max(0.0, now - last_sig)
            duration = max(0.0, now - running_attempt["started_at"])
            is_alive = ago <= HEARTBEAT_TTL_SEC
            return {
                "role": role,
                "client": client_name,
                "process_state": "running" if is_alive else "disconnected",
                "label": "запущен" if is_alive else "нет связи",
                "attempt_id": running_attempt["attempt_id"],
                "last_signal_at": last_sig,
                "last_signal_ago_sec": round(ago, 1),
                "turn_duration_sec": round(duration, 1),
            }

        if session["status"] == "needs_human":
            ago = round(max(0.0, now - last_wait), 1) if last_wait is not None else None
            return {
                "role": role,
                "client": client_name,
                "process_state": "needs_human",
                "label": "нужен человек",
                "attempt_id": None,
                "last_signal_at": last_wait,
                "last_signal_ago_sec": ago,
                "turn_duration_sec": None,
            }

        if session["status"] in ("accepted", "stopped"):
            ago = round(max(0.0, now - last_wait), 1) if last_wait is not None else None
            return {
                "role": role,
                "client": client_name,
                "process_state": "finished",
                "label": "завершён",
                "attempt_id": None,
                "last_signal_at": last_wait,
                "last_signal_ago_sec": ago,
                "turn_duration_sec": None,
            }

        if last_wait is not None and (now - last_wait) <= WAIT_TTL_SEC:
            return {
                "role": role,
                "client": client_name,
                "process_state": "waiting",
                "label": "ждёт хода",
                "attempt_id": None,
                "last_signal_at": last_wait,
                "last_signal_ago_sec": round(max(0.0, now - last_wait), 1),
                "turn_duration_sec": None,
            }

        ago = round(max(0.0, now - last_wait), 1) if last_wait is not None else None
        return {
            "role": role,
            "client": client_name,
            "process_state": "disconnected",
            "label": "нет связи",
            "attempt_id": None,
            "last_signal_at": last_wait,
            "last_signal_ago_sec": ago,
            "turn_duration_sec": None,
        }
