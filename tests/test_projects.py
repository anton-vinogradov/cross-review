"""End-to-end tests for Project Mode (`/p/<project_id>`), SQLite migrations, SSE transitions, and project UI."""

from __future__ import annotations

from contextlib import redirect_stdout
import io
import json
import os
from pathlib import Path
import shutil
import sqlite3
import subprocess
import tempfile
import threading
import time
from typing import Any
import unittest
from unittest.mock import patch

from tests.helpers import SwappableServerHarness
from xreview import cli
from xreview.client import ListenTimeoutError, OpponentTimeoutError, RemoteAPIError, ReviewClient
from xreview.store import ConflictError, ReviewStore
from xreview.ui import DASHBOARD_HTML


class ProjectModeTest(unittest.TestCase):
    def _run_cli(
        self,
        harness: SwappableServerHarness,
        state_dir: Path,
        argv: list[str],
        payload: dict[str, Any] | None = None,
    ) -> tuple[int, list[dict[str, Any]]]:
        """Execute `xreview.cli.main` wired to `harness` and parse all emitted JSON blocks."""
        state_dir.mkdir(parents=True, exist_ok=True)
        eff_argv = list(argv)
        tmp_pf: Path | None = None
        if payload is not None:
            fd, raw_path = tempfile.mkstemp(prefix="pf-", suffix=".json", dir=str(state_dir))
            os.close(fd)
            tmp_pf = Path(raw_path)
            tmp_pf.write_text(json.dumps(payload, ensure_ascii=False), encoding="utf-8")
            eff_argv.extend(["--payload-file", str(tmp_pf)])

        def _make_client(base_url: str = "http://127.0.0.1:8765", token: str | None = None) -> ReviewClient:
            return ReviewClient(
                base_url=base_url,
                token=token,
                transport=harness.transport,
                sse_opener=harness.sse_opener,
            )

        buf = io.StringIO()
        env_patch = {
            "XREVIEW_CONFIG_DIR": str(state_dir / "cfg"),
            "XREVIEW_STATE_DIR": str(state_dir / "state"),
            "XREVIEW_SERVER": "http://127.0.0.1:8765",
        }
        try:
            with patch.dict(os.environ, env_patch, clear=False), patch(
                "xreview.cli.ReviewClient", side_effect=_make_client
            ), redirect_stdout(buf):
                rc = cli.main(eff_argv)
        finally:
            if tmp_pf is not None and tmp_pf.exists():
                tmp_pf.unlink()

        raw_out = buf.getvalue().strip()
        parsed_docs: list[dict[str, Any]] = []
        if raw_out:
            decoder = json.JSONDecoder()
            idx = 0
            n = len(raw_out)
            while idx < n:
                while idx < n and raw_out[idx].isspace():
                    idx += 1
                if idx >= n:
                    break
                obj, end_idx = decoder.raw_decode(raw_out, idx)
                parsed_docs.append(obj)
                idx = end_idx
        return rc, parsed_docs

    def test_pre_project_sqlite_migration_preserves_history_ids_and_is_idempotent_on_restart(
        self,
    ) -> None:
        """Codex Check #1: migrate filled pre-project DB (`operator_messages.room_id NOT NULL`), verify twice."""
        with tempfile.TemporaryDirectory() as tmp:
            db_path = Path(tmp) / "legacy.sqlite3"
            conn = sqlite3.connect(str(db_path))
            conn.executescript(
                """
                PRAGMA journal_mode=WAL;
                CREATE TABLE rooms (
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
                    create_request_id TEXT UNIQUE,
                    create_payload_hash TEXT,
                    created_at REAL NOT NULL,
                    updated_at REAL NOT NULL,
                    ball_updated_at REAL NOT NULL
                );
                CREATE TABLE turns (
                    turn_id INTEGER PRIMARY KEY AUTOINCREMENT,
                    room_id TEXT NOT NULL,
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
                CREATE TABLE operator_messages (
                    message_id INTEGER PRIMARY KEY AUTOINCREMENT,
                    room_id TEXT NOT NULL,
                    after_turn_seq INTEGER NOT NULL,
                    author_name TEXT NOT NULL,
                    target_role TEXT NOT NULL DEFAULT 'both',
                    message_kind TEXT NOT NULL DEFAULT 'operator',
                    text TEXT NOT NULL,
                    request_id TEXT NOT NULL,
                    payload_hash TEXT NOT NULL,
                    created_at REAL NOT NULL,
                    UNIQUE (room_id, request_id)
                );
                CREATE TABLE room_events (
                    event_seq INTEGER PRIMARY KEY AUTOINCREMENT,
                    room_id TEXT NOT NULL,
                    event_type TEXT NOT NULL,
                    turn_seq INTEGER,
                    snapshot_json TEXT,
                    created_at REAL NOT NULL
                );
                """
            )
            conn.execute(
                """
                INSERT INTO rooms (
                    room_id, title, subtask, developer_client, reviewer_client,
                    ball, turn_count, ball_claimed_turn_seq, ball_claimed_at, ball_activity_at,
                    event_seq, created_at, updated_at, ball_updated_at
                ) VALUES ('leg-r1', 'Legacy Room 1', 'Fix index', 'Antigravity', 'Codex',
                          'reviewer', 1, 1, 100.0, 100.0, 2, 90.0, 105.0, 100.0)
                """
            )
            conn.execute(
                """
                INSERT INTO turns (
                    room_id, seq, actor, client_name, action, ball_after,
                    summary_primary, summary_next, details, request_id, payload_hash, created_at
                ) VALUES ('leg-r1', 1, 'developer', 'Antigravity', 'review', 'reviewer',
                          'Prepared index', 'Check SQL plan', 'EXPLAIN QUERY PLAN...', 'req-leg-t1', 'h-t1', 100.0)
                """
            )
            from xreview.store import _payload_digest

            op7_hash = _payload_digest(
                {"v": 2, "author_name": "Оператор", "explicit_target": "reviewer", "text": "@Codex проверь WAL"}
            )
            conn.execute(
                """
                INSERT INTO operator_messages (
                    message_id, room_id, after_turn_seq, author_name, target_role, message_kind,
                    text, request_id, payload_hash, created_at
                ) VALUES (7, 'leg-r1', 1, 'Оператор', 'reviewer', 'operator',
                          '@Codex проверь WAL', 'op-leg-7', ?, 102.0)
                """,
                (op7_hash,),
            )
            conn.execute(
                """
                INSERT INTO operator_messages (
                    message_id, room_id, after_turn_seq, author_name, target_role, message_kind,
                    text, request_id, payload_hash, created_at
                ) VALUES (12, 'leg-r1', 1, 'Сервер', 'author', 'opponent_timeout',
                          'Тайм-аут', 'sys-leg-12', 'h-sys12', 105.0)
                """
            )
            conn.execute(
                """
                INSERT INTO room_events (event_seq, room_id, event_type, turn_seq, snapshot_json, created_at)
                VALUES (41, 'leg-r1', 'turn_review', 1, NULL, 100.0),
                       (42, 'leg-r1', 'operator_message', NULL, NULL, 102.0)
                """
            )
            conn.commit()
            conn.close()

            # First startup performs table-rebuild migration.
            store1 = ReviewStore(db_path, clock=lambda: 200.0)
            try:
                room_v = store1.get_room("leg-r1")
                self.assertEqual(room_v["room_id"], "leg-r1")
                self.assertEqual(room_v["turn_count"], 1)
                self.assertEqual(len(room_v["turns"]), 1)
                self.assertEqual([m["id"] for m in room_v["operator_messages"]], [7, 12])
                self.assertEqual(room_v["operator_messages"][0]["target_role"], "reviewer")
                self.assertEqual(room_v["last_operator_msg_id"], 12)

                # Replaying legacy standalone operator message request_id must preserve ID 7 without duplicate.
                rep = store1.add_operator_message(
                    "leg-r1",
                    {
                        "author_name": "Оператор",
                        "target_role": "reviewer",
                        "text": "@Codex проверь WAL",
                        "request_id": "op-leg-7",
                    },
                )
                self.assertTrue(rep["replayed"])
                self.assertEqual(rep["message"]["id"], 7)

                # Create a project and record a between-review message with room_id=NULL.
                proj = store1.create_project(
                    {
                        "project_id": "mig-p1",
                        "title": "Migrated Project",
                        "goal": "Verify roomless operator message after migration",
                        "remaining_items": ["Stage 1"],
                    }
                )
                self.assertGreater(proj["event_seq"], 42)
                msg_res = store1.add_project_operator_message(
                    "mig-p1",
                    {
                        "text": "@author сообщение между ревью без комнаты",
                        "request_id": "op-proj-between-1",
                    },
                )
                self.assertFalse(msg_res["replayed"])
                self.assertGreater(msg_res["message"]["id"], 12)
                self.assertIsNone(msg_res["message"]["room_id"])
                self.assertEqual(msg_res["message"]["project_id"], "mig-p1")
                saved_between_id = msg_res["message"]["id"]
            finally:
                store1.close()

            # Second startup on already-migrated DB must be a clean no-op preserving all rows & sequences.
            store2 = ReviewStore(db_path, clock=lambda: 300.0)
            try:
                room_v2 = store2.get_room("leg-r1")
                self.assertEqual([m["id"] for m in room_v2["operator_messages"]], [7, 12])
                proj_v2 = store2.get_project("mig-p1")
                self.assertEqual(len(proj_v2["operator_messages"]), 1)
                self.assertEqual(proj_v2["operator_messages"][0]["id"], saved_between_id)
                self.assertEqual(proj_v2["operator_messages"][0]["target_role"], "author")
                msg_next = store2.add_project_operator_message(
                    "mig-p1",
                    {"text": "Второе сообщение после перезапуска", "request_id": "op-proj-between-2"},
                )
                self.assertGreater(msg_next["message"]["id"], saved_between_id)
            finally:
                store2.close()

    def test_two_review_project_lifecycle_48h_pause_lost_done_between_review_messages_and_final_approval(
        self,
    ) -> None:
        """Full 2-review project lifecycle with 48h dev pause, lost responses, map updates, and unread message guard."""
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            now = [1_750_000_000.0]
            harness = SwappableServerHarness(
                tmp_path / "proj_e2e.sqlite3",
                opponent_timeout_sec=14400.0,
                pickup_timeout_sec=900.0,
                sse_keepalive_sec=0.15,
                clock=lambda: now[0],
            )
            state_author = tmp_path / "author"
            state_rev = tmp_path / "reviewer"
            try:
                # 1. Author creates project in `developing` phase without an empty room.
                rc, docs = self._run_cli(
                    harness,
                    state_author,
                    ["start"],
                    payload={
                        "project_id": "p-main",
                        "title": "Проектный конвейер",
                        "goal": "Два последовательных ревью под одной ссылкой /p/p-main",
                        "current_stage": "Схема БД",
                        "done_items": [],
                        "remaining_items": ["Схема БД", "HTTP и CLI", "Экспорт метрик"],
                        "client": "Antigravity",
                    },
                )
                self.assertEqual(rc, 0)
                created = docs[0]
                self.assertEqual(created["event"], "project_created")
                self.assertEqual(created["phase"], "developing")
                self.assertEqual(created["state_version"], 1)
                self.assertIsNone(created["active_room"])
                proj_url = created["project_url"]
                self.assertTrue(proj_url.endswith("/p/p-main"))

                # 2. Reviewer joins `/p/p-main` with `--no-claim` while author is in development, then listens via SSE.
                rc_j, docs_j = self._run_cli(
                    harness,
                    state_rev,
                    ["join", proj_url, "--client", "Codex", "--role", "reviewer", "--no-claim"],
                )
                self.assertEqual(rc_j, 0)
                self.assertEqual(docs_j[0]["event"], "joined")
                self.assertEqual(docs_j[0]["state_version"], 1)  # join does not bump state_version

                # Browser SSE stream (without CLI headers) must NOT count as `cli_reviewer_connected`.
                browser_client = harness.client()
                with browser_client.stream_events(project_id="p-main", max_events=1) as b_evs:
                    snap_ev = next(b_evs)
                    self.assertFalse(snap_ev.data["project"]["cli_reviewer_connected"])

                rev_wake_r1: dict[str, Any] = {}
                rev_err_r1: list[BaseException] = []

                def _rev_listen_r1() -> None:
                    try:
                        c = harness.client()
                        rev_wake_r1.update(
                            c.listen_for_project("p-main", role="reviewer", claim_on_ready=False, overall_timeout_sec=4.0)
                        )
                    except BaseException as exc:  # noqa: BLE001
                        rev_err_r1.append(exc)

                t_rev1 = threading.Thread(target=_rev_listen_r1, daemon=True)
                t_rev1.start()
                deadline_conn = time.monotonic() + 2.0
                while time.monotonic() < deadline_conn:
                    if harness.store.get_project("p-main")["cli_reviewer_connected"]:
                        break
                    time.sleep(0.02)
                self.assertTrue(harness.store.get_project("p-main")["cli_reviewer_connected"])

                # 24 hours in `developing` phase -> zero timeouts!
                now[0] += 24 * 3600.0
                self.assertEqual(harness.store.check_expired_opponent_timeouts(), [])

                # Author updates `current_stage` via `progress` (v1 -> v2).
                rc_p, docs_p = self._run_cli(
                    harness,
                    state_author,
                    ["progress"],
                    payload={
                        "project": proj_url,
                        "role": "author",
                        "expected_state_version": 1,
                        "current_stage": "Готовлю Ревью № 1 по схеме БД",
                    },
                )
                self.assertEqual(rc_p, 0)
                self.assertEqual(docs_p[0]["state_version"], 2)
                # Reviewer is still waiting because `active_room` is still None!
                self.assertTrue(t_rev1.is_alive())

                # 3. Author opens Review #1 (`r1`) -> v2 -> v3; Reviewer wakes with `ball_ready`!
                now[0] += 60.0
                rc_r1, docs_r1 = self._run_cli(
                    harness,
                    state_author,
                    ["start"],
                    payload={
                        "project": proj_url,
                        "room_id": "p-main-r1",
                        "expected_state_version": 2,
                        "done_items": ["Схема БД"],
                        "remaining_items": ["HTTP и CLI", "Экспорт метрик"],
                        "summary": "Сделал таблицы проектов и миграцию SQLite.",
                        "next": "Проверить схему перед написанием HTTP и CLI.",
                        "details": "Добавлена таблица projects и пересборка operator_messages.",
                    },
                )
                self.assertEqual(rc_r1, 0)
                self.assertEqual(docs_r1[0]["event"], "project_review_started")
                self.assertEqual(docs_r1[0]["state_version"], 3)
                self.assertEqual(docs_r1[0]["room_id"], "p-main-r1")

                t_rev1.join(timeout=3.0)
                self.assertFalse(t_rev1.is_alive())
                self.assertEqual(rev_err_r1, [])
                self.assertEqual(rev_wake_r1["event"], "ball_ready")
                self.assertEqual(rev_wake_r1["room"]["room_id"], "p-main-r1")
                self.assertEqual(rev_wake_r1["room"]["work_state"], "handed_off")

                # Reviewer confirms receipt via `progress` bound to `(room_id, expected_seq)`.
                rc_rp1, docs_rp1 = self._run_cli(
                    harness,
                    state_rev,
                    ["progress"],
                    payload={
                        "project": proj_url,
                        "room_id": "p-main-r1",
                        "role": "reviewer",
                        "expected_seq": 1,
                        "subtask": "Проверяю миграцию SQLite в p-main-r1",
                    },
                )
                self.assertEqual(rc_rp1, 0)
                self.assertEqual(docs_rp1[0]["work_state"], "in_progress")

                # Author listens for Review #1 outcome while Reviewer sends `done` (simulating a lost response!).
                author_wake_r1: dict[str, Any] = {}

                def _author_listen_r1() -> None:
                    c = harness.client()
                    author_wake_r1.update(
                        c.listen_for_project(
                            "p-main",
                            role="author",
                            watched_room_id="p-main-r1",
                            overall_timeout_sec=4.0,
                        )
                    )

                t_auth1 = threading.Thread(target=_author_listen_r1, daemon=True)
                t_auth1.start()
                time.sleep(0.05)

                now[0] += 120.0
                r1_done_res = harness.client().send_project_turn(
                    project_id="p-main",
                    room_id="p-main-r1",
                    actor="reviewer",
                    expected_turn_seq=1,
                    action="done",
                    summary_primary="Схема БД согласована без замечаний.",
                    summary_next="Можно уходить в долгую разработку HTTP и CLI.",
                    details="Проверено.",
                    seen_operator_msg_id=0,
                    request_id="lost-r1-done-req",
                )
                self.assertEqual(r1_done_res["room"]["ball"], "done")
                self.assertEqual(r1_done_res["project"]["phase"], "developing")
                self.assertEqual(r1_done_res["project"]["status"], "active")
                self.assertEqual(r1_done_res["project"]["state_version"], 4)

                t_auth1.join(timeout=3.0)
                self.assertFalse(t_auth1.is_alive())
                self.assertEqual(author_wake_r1["event"], "ball_ready")
                self.assertEqual(author_wake_r1["room"]["room_id"], "p-main-r1")
                self.assertEqual(author_wake_r1["room"]["ball"], "done")
                self.assertEqual(author_wake_r1["project"]["phase"], "developing")

                # 4. 48-HOUR development pause while Reviewer sleeps on project SSE!
                # Closed `p-main-r1` must NOT wake Reviewer, and zero timeouts may fire across 48h!
                with self.assertRaises(ListenTimeoutError):
                    harness.client().listen_for_project(
                        "p-main",
                        role="reviewer",
                        claim_on_ready=False,
                        overall_timeout_sec=0.12,
                    )

                now[0] += 48 * 3600.0
                self.assertEqual(harness.store.check_expired_opponent_timeouts(), [])

                # 5. Human operator writes a message BETWEEN reviews (`active_room_id is None`).
                op_between = harness.client().send_project_operator_message(
                    "p-main",
                    text="@author вынесем экспорт метрик во вторую очередь",
                    request_id="op-between-r1-r2",
                )
                self.assertFalse(op_between["replayed"])
                between_msg_id = op_between["message"]["id"]
                self.assertIsNone(op_between["message"]["room_id"])
                self.assertEqual(op_between["message"]["after_review_number"], 1)
                self.assertEqual(op_between["message"]["target_role"], "author")

                # 6. Author opens Review #2 (`p-main-r2`) BEFORE Reviewer retries the lost `done` of Review #1!
                now[0] += 300.0
                rc_r2, docs_r2 = self._run_cli(
                    harness,
                    state_author,
                    ["start"],
                    payload={
                        "project": proj_url,
                        "room_id": "p-main-r2",
                        "expected_state_version": 4,
                        "done_items": ["Схема БД", "HTTP и CLI"],
                        "remaining_items": ["Экспорт метрик"],
                        "summary": "Реализовал HTTP, SSE и CLI проектов.",
                        "next": "Проверить переходы и решить по экспорту метрик.",
                        "details": "Все маршруты /api/projects/* готовы.",
                    },
                )
                self.assertEqual(rc_r2, 0)
                self.assertEqual(docs_r2[0]["state_version"], 5)
                self.assertEqual(docs_r2[0]["room_id"], "p-main-r2")
                # Between-review operator message must appear in Review #2's `room.operator_messages`!
                r2_op_ids = [m["id"] for m in docs_r2[0]["room"]["operator_messages"]]
                self.assertIn(between_msg_id, r2_op_ids)

                # 6a. Retrying the between-review operator message AFTER Review #2 opened replays original ID & target!
                op_between_retry = harness.client().send_project_operator_message(
                    "p-main",
                    text="@author вынесем экспорт метрик во вторую очередь",
                    request_id="op-between-r1-r2",
                )
                self.assertTrue(op_between_retry["replayed"])
                self.assertEqual(op_between_retry["message"]["id"], between_msg_id)
                self.assertEqual(op_between_retry["message"]["target_role"], "author")

                # 6b. Author reconnecting late on `watched_room_id="p-main-r1"` STILL receives `p-main-r1`'s `done` outcome!
                late_r1_outcome = harness.client().listen_for_project(
                    "p-main",
                    role="author",
                    watched_room_id="p-main-r1",
                    overall_timeout_sec=1.0,
                )
                self.assertEqual(late_r1_outcome["event"], "ball_ready")
                self.assertEqual(late_r1_outcome["room"]["room_id"], "p-main-r1")
                self.assertEqual(late_r1_outcome["room"]["ball"], "done")
                self.assertEqual(late_r1_outcome["project"]["active_room_id"], "p-main-r2")

                # 6c. Reviewer retries lost `done` of Review #1 with `listen: true, claim: false`:
                #     - replays `p-main-r1` (`replayed=True`) WITHOUT closing `p-main-r2`!
                #     - transitions immediately onto project SSE and wakes with `ball_ready` for `p-main-r2`!
                rc_retry, docs_retry = self._run_cli(
                    harness,
                    state_rev,
                    ["send"],
                    payload={
                        "project": proj_url,
                        "room_id": "p-main-r1",
                        "role": "reviewer",
                        "expected_seq": 1,
                        "action": "done",
                        "seen_operator_msg_id": 0,
                        "summary": "Схема БД согласована без замечаний.",
                        "next": "Можно уходить в долгую разработку HTTP и CLI.",
                        "details": "Проверено.",
                        "request_id": "lost-r1-done-req",
                        "listen": True,
                        "claim": False,
                        "timeout": 2.0,
                    },
                )
                self.assertEqual(rc_retry, 0)
                self.assertEqual(len(docs_retry), 2)
                self.assertEqual(docs_retry[0]["event"], "turn_sent")
                self.assertTrue(docs_retry[0]["replayed"])
                self.assertTrue(docs_retry[0]["waiting_next_review"])
                self.assertEqual(docs_retry[0]["room_id"], "p-main-r1")
                self.assertEqual(docs_retry[1]["event"], "ball_ready")
                self.assertEqual(docs_retry[1]["room_id"], "p-main-r2")
                self.assertEqual(docs_retry[1]["room"]["ball"], "reviewer")
                self.assertEqual(docs_retry[1]["room"]["work_state"], "handed_off")

                # 6d. A fresh (non-replay) stale request to closed `p-main-r1` gets 409 and leaves `p-main-r2` intact!
                with self.assertRaises(RemoteAPIError) as stale_ctx:
                    harness.client().send_turn(
                        room_id="p-main-r1",
                        actor="reviewer",
                        expected_turn_seq=2,
                        action="done",
                        summary_primary="Stale close",
                        summary_next="None",
                        request_id="fresh-stale-r1",
                    )
                self.assertEqual(stale_ctx.exception.status, 409)
                self.assertEqual(stale_ctx.exception.code, "room_closed")
                self.assertEqual(harness.client().get_room("p-main-r2")["ball"], "reviewer")

                # 7. Reviewer claims Review #2 via `progress` and returns remarks asking to move "Экспорт метрик" to deferred.
                rc_rp2, _ = self._run_cli(
                    harness,
                    state_rev,
                    ["progress"],
                    payload={
                        "room": "http://127.0.0.1:8765/r/p-main-r2",
                        "role": "reviewer",
                        "expected_seq": 1,
                        "subtask": "Проверяю HTTP/CLI и сообщение оператора по экспорту метрик",
                    },
                )
                self.assertEqual(rc_rp2, 0)

                rc_ret, _ = self._run_cli(
                    harness,
                    state_rev,
                    ["send"],
                    payload={
                        "room": "http://127.0.0.1:8765/r/p-main-r2",
                        "role": "reviewer",
                        "expected_seq": 1,
                        "seen_operator_msg_id": between_msg_id,
                        "action": "return",
                        "summary": "Проверил HTTP и CLI; учти пожелание оператора по экспорту метрик.",
                        "next": "Перенести экспорт метрик в отложенные и запросить финальное ревью.",
                        "details": "Перенеси пункт в deferred_items с причиной и выставь final_review=true.",
                    },
                )
                self.assertEqual(rc_ret, 0)

                # 8. Author updates map directly in `send` (`remaining_items=[]`, `deferred_items=[...]`, `final_review=True`).
                rc_fin_req, docs_fin_req = self._run_cli(
                    harness,
                    state_author,
                    ["send"],
                    payload={
                        "project": proj_url,
                        "room_id": "p-main-r2",
                        "role": "author",
                        "expected_seq": 2,
                        "expected_state_version": 5,
                        "seen_operator_msg_id": between_msg_id,
                        "current_stage": "Финальная приёмка проекта",
                        "done_items": ["Схема БД", "HTTP и CLI"],
                        "remaining_items": [],
                        "deferred_items": [
                            {
                                "item": "Экспорт метрик",
                                "reason": "По решению оператора вынесено во вторую очередь",
                            }
                        ],
                        "final_review": True,
                        "action": "review",
                        "summary": "Перенёс экспорт метрик в отложенные с причиной, проект готов к закрытию.",
                        "next": "Финальное подтверждение ревьюера.",
                        "details": "Карта обновлена до финального состояния.",
                    },
                )
                self.assertEqual(rc_fin_req, 0)
                self.assertEqual(docs_fin_req[0]["state_version"], 6)
                self.assertTrue(docs_fin_req[0]["room"]["is_final_review"])
                self.assertEqual(len(docs_fin_req[0]["project"]["deferred_items"]), 1)

                # 9. Reviewer claims turn 3 via `progress`, then verifies unread-message guard on BOTH `/r/` and `/p/`!
                harness.client().update_progress(
                    room_id="p-main-r2",
                    actor="reviewer",
                    expected_turn_seq=3,
                    subtask="Финальная проверка карты проекта",
                )
                for via_project_api in (False, True):
                    with self.assertRaises(RemoteAPIError) as unread_ctx:
                        if via_project_api:
                            harness.client().send_project_turn(
                                project_id="p-main",
                                room_id="p-main-r2",
                                actor="reviewer",
                                expected_turn_seq=3,
                                action="done",
                                summary_primary="Готово",
                                summary_next="Закрыто",
                                seen_operator_msg_id=0,
                                request_id=f"try-unread-{'p' if via_project_api else 'r'}",
                            )
                        else:
                            harness.client().send_turn(
                                room_id="p-main-r2",
                                actor="reviewer",
                                expected_turn_seq=3,
                                action="done",
                                summary_primary="Готово",
                                summary_next="Закрыто",
                                seen_operator_msg_id=0,
                                request_id=f"try-unread-{'p' if via_project_api else 'r'}",
                            )
                    self.assertEqual(unread_ctx.exception.status, 409)
                    self.assertEqual(unread_ctx.exception.code, "unread_operator_message")

                # 10. Passing `seen_operator_msg_id = between_msg_id` approves Review #2 AND completes the project!
                rc_done, docs_done = self._run_cli(
                    harness,
                    state_rev,
                    ["send"],
                    payload={
                        "project": proj_url,
                        "room_id": "p-main-r2",
                        "role": "reviewer",
                        "expected_seq": 3,
                        "seen_operator_msg_id": between_msg_id,
                        "action": "done",
                        "summary": "Все этапы проекта проверены и одобрены.",
                        "next": "Проект завершён.",
                        "details": "Замечаний нет.",
                    },
                )
                self.assertEqual(rc_done, 0)
                final_proj = docs_done[0]["project"]
                self.assertEqual(final_proj["status"], "completed")
                self.assertEqual(final_proj["phase"], "completed")
                self.assertEqual(final_proj["completed_by"], "reviewer")
                self.assertTrue(final_proj["approved_by_reviewer"])
                self.assertIsNone(final_proj["active_room_id"])
            finally:
                harness.close()

    def test_split_send_and_listen_concurrency_races_closed_project_guards_and_author_close_distinction(
        self,
    ) -> None:
        """Codex Checks #2, #3, #4: split send+listen, concurrent starts, closed project guards, author vs reviewer close."""
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            harness = SwappableServerHarness(
                tmp_path / "proj_races.sqlite3",
                sse_keepalive_sec=0.15,
            )
            state_dir = tmp_path / "cli"
            c = harness.client()
            try:
                # 1. Split `send` (without `--listen`) + separate `listen` for Reviewer across Review #1 -> Review #2,
                #    plus author closing Review #1 without completing project!
                proj = c.create_project(
                    title="Split Listen Project",
                    goal="Verify split send/listen and concurrency guards",
                    remaining_items=["Item 1", "Item 2"],
                    project_id="p-split",
                    room_id="p-split-r1",
                    initial_turn={
                        "action": "review",
                        "summary_primary": "Item 1 ready",
                        "summary_next": "Item 2 next",
                        "details": "diff 1",
                    },
                    request_id="create-p-split-req",
                )
                self.assertEqual(proj["state_version"], 1)
                self.assertEqual(proj["active_room_id"], "p-split-r1")

                # Reviewer claims r1 via progress, then sends intermediate `done` WITHOUT `--listen`.
                c.update_project_progress(
                    "p-split",
                    actor="reviewer",
                    room_id="p-split-r1",
                    expected_turn_seq=1,
                    subtask="Checking Item 1",
                )
                rc_s1, docs_s1 = self._run_cli(
                    harness,
                    state_dir,
                    ["send"],
                    payload={
                        "room": "http://127.0.0.1:8765/r/p-split-r1",
                        "role": "reviewer",
                        "expected_seq": 1,
                        "action": "done",
                        "summary": "Item 1 approved.",
                        "next": "Proceed to Item 2.",
                    },
                )
                self.assertEqual(rc_s1, 0)
                self.assertNotIn("waiting_next_review", docs_s1[0])
                self.assertEqual(docs_s1[0]["phase"], "developing")
                self.assertEqual(docs_s1[0]["state_version"], 2)

                # Separate `listen` process starts on `/p/p-split` for `reviewer` (`--no-claim`).
                split_wake: list[dict[str, Any]] = []

                def _split_rev_listen() -> None:
                    rc_l, docs_l = self._run_cli(
                        harness,
                        state_dir,
                        [
                            "listen",
                            "--room",
                            "http://127.0.0.1:8765/p/p-split",
                            "--role",
                            "reviewer",
                            "--no-claim",
                            "--timeout",
                            "4.0",
                        ],
                    )
                    if rc_l == 0 and docs_l:
                        split_wake.append(docs_l[0])

                t_split = threading.Thread(target=_split_rev_listen, daemon=True)
                t_split.start()
                time.sleep(0.06)

                # Stale `expected_state_version` in `progress` must fail with 409 `project_version_mismatch`.
                with self.assertRaises(RemoteAPIError) as ver_err:
                    c.update_project_progress(
                        "p-split",
                        actor="author",
                        expected_state_version=1,
                        current_stage="Stale stage",
                    )
                self.assertEqual(ver_err.exception.status, 409)
                self.assertEqual(ver_err.exception.code, "project_version_mismatch")

                # 2. Two simultaneous `start_project_review` requests with `expected_state_version=2`:
                #    exactly one succeeds, the other gets 409!
                barrier = threading.Barrier(2)
                race_results: list[Any] = []
                race_lock = threading.Lock()

                def _concurrent_start(idx: int) -> None:
                    local_c = harness.client()
                    barrier.wait(timeout=2.0)
                    try:
                        res = local_c.start_project_review(
                            "p-split",
                            expected_state_version=2,
                            done_items=["Item 1", "Item 2"],
                            remaining_items=[],
                            summary_primary=f"Attempt {idx}",
                            summary_next="Final check",
                            final_review=False,
                            request_id=f"race-rev2-{idx}",
                        )
                        with race_lock:
                            race_results.append(("ok", res))
                    except RemoteAPIError as exc:
                        with race_lock:
                            race_results.append(("err", exc.status, exc.code))

                th_a = threading.Thread(target=_concurrent_start, args=(1,), daemon=True)
                th_b = threading.Thread(target=_concurrent_start, args=(2,), daemon=True)
                th_a.start()
                th_b.start()
                th_a.join(timeout=3.0)
                th_b.join(timeout=3.0)

                oks = [r for r in race_results if r[0] == "ok"]
                errs = [r for r in race_results if r[0] == "err"]
                self.assertEqual(len(oks), 1)
                self.assertEqual(len(errs), 1)
                self.assertEqual(errs[0][1], 409)
                self.assertIn(errs[0][2], ("active_review_in_progress", "project_version_mismatch"))
                r2_id = oks[0][1]["room"]["room_id"]
                winning_idx = 1 if oks[0][1]["room"]["latest_turn"]["summary_primary"] == "Attempt 1" else 2

                # Separate `listen` process woke up on Review #2, and Reviewer confirms receipt via `progress`!
                t_split.join(timeout=3.0)
                self.assertFalse(t_split.is_alive())
                self.assertEqual(len(split_wake), 1)
                self.assertEqual(split_wake[0]["event"], "ball_ready")
                self.assertEqual(split_wake[0]["room_id"], r2_id)
                self.assertEqual(split_wake[0]["room"]["work_state"], "handed_off")

                prog_r2 = c.update_project_progress(
                    "p-split",
                    actor="reviewer",
                    room_id=r2_id,
                    expected_turn_seq=1,
                    subtask="Reviewing winning Review #2",
                )
                self.assertEqual(prog_r2["room"]["work_state"], "in_progress")

                # Return ball to author and verify that AUTHOR closing a room with `done` does NOT mark project reviewer-approved!
                c.send_turn(
                    room_id=r2_id,
                    actor="reviewer",
                    expected_turn_seq=1,
                    action="return",
                    summary_primary="Returned to author",
                    summary_next="Check author close",
                )
                author_room_close = c.send_turn(
                    room_id=r2_id,
                    actor="author",
                    expected_turn_seq=2,
                    action="done",
                    summary_primary="Author closed room",
                    summary_next="Back to developing",
                )
                self.assertEqual(author_room_close["room"]["ball"], "done")
                self.assertEqual(author_room_close["project"]["status"], "active")
                self.assertEqual(author_room_close["project"]["phase"], "developing")
                cur_ver = author_room_close["project"]["state_version"]

                # 3. Author closes project between reviews via `complete_project`:
                #    - Reviewer waiting on SSE wakes with `project_completed`, `completed_by="developer"`, `approved_by_reviewer=False`!
                #    - SSE event_type is `project_closed_by_author` (distinct from `project_approved`)!
                rev_comp_wake: dict[str, Any] = {}

                def _wait_comp() -> None:
                    rev_comp_wake.update(
                        harness.client().listen_for_project("p-split", role="reviewer", overall_timeout_sec=3.0)
                    )

                t_comp = threading.Thread(target=_wait_comp, daemon=True)
                t_comp.start()
                time.sleep(0.05)

                # Race: operator posts message first -> `complete_project` with `seen_operator_msg_id=0` fails 409!
                op_last = c.send_project_operator_message(
                    "p-split",
                    text="Финальная заметка оператора перед закрытием",
                    request_id="op-before-comp",
                )
                last_op_id = op_last["message"]["id"]
                with self.assertRaises(RemoteAPIError) as comp_unread:
                    c.complete_project(
                        "p-split",
                        actor="author",
                        expected_state_version=cur_ver,
                        summary_primary="Закрываю проект автором",
                        seen_operator_msg_id=0,
                        request_id="comp-try-unread",
                    )
                self.assertEqual(comp_unread.exception.status, 409)
                self.assertEqual(comp_unread.exception.code, "unread_operator_message")

                comp_ok = c.complete_project(
                    "p-split",
                    actor="author",
                    expected_state_version=cur_ver,
                    summary_primary="Закрываю проект автором после чтения заметки",
                    seen_operator_msg_id=last_op_id,
                    request_id="comp-final-req",
                )
                self.assertFalse(comp_ok["replayed"])
                self.assertEqual(comp_ok["completed_by"], "developer")
                self.assertFalse(comp_ok["approved_by_reviewer"])
                closed_ver = comp_ok["project"]["state_version"]

                t_comp.join(timeout=3.0)
                self.assertFalse(t_comp.is_alive())
                self.assertEqual(rev_comp_wake["event"], "project_completed")
                self.assertEqual(rev_comp_wake["project"]["completed_by"], "developer")
                self.assertFalse(rev_comp_wake["project"]["approved_by_reviewer"])

                proj_events = harness.store.events_since(0, project_id="p-split")
                self.assertEqual(proj_events[-1]["event_type"], "project_closed_by_author")

                # 4. Closed project rejects new reviews, map edits, and new operator messages EVEN with matching `closed_ver`!
                with self.assertRaises(RemoteAPIError) as closed_rev_err:
                    c.start_project_review(
                        "p-split",
                        expected_state_version=closed_ver,
                        done_items=["Item 1", "Item 2"],
                        remaining_items=[],
                        summary_primary="Should fail",
                        summary_next="Closed",
                        request_id="new-rev-after-close",
                    )
                self.assertEqual(closed_rev_err.exception.status, 409)
                self.assertEqual(closed_rev_err.exception.code, "project_closed")

                with self.assertRaises(RemoteAPIError) as closed_prog_err:
                    c.update_project_progress(
                        "p-split",
                        actor="author",
                        expected_state_version=closed_ver,
                        done_items=["Item 1"],
                        remaining_items=["Item 2"],
                    )
                self.assertEqual(closed_prog_err.exception.status, 409)
                self.assertEqual(closed_prog_err.exception.code, "project_closed")

                with self.assertRaises(RemoteAPIError) as closed_msg_err:
                    c.send_project_operator_message(
                        "p-split",
                        text="Too late",
                        request_id="late-op-msg",
                    )
                self.assertEqual(closed_msg_err.exception.status, 409)
                self.assertEqual(closed_msg_err.exception.code, "project_closed")

                # 5. Exact `request_id` retries of `create_project`, `start_project_review`, and `complete_project`
                #    replay cleanly AFTER project closure, while modified map/version/final_review raises 409 `idempotency_key_mismatch`!
                rep_create = c.create_project(
                    title="Split Listen Project",
                    goal="Verify split send/listen and concurrency guards",
                    remaining_items=["Item 1", "Item 2"],
                    project_id="p-split",
                    room_id="p-split-r1",
                    initial_turn={
                        "action": "review",
                        "summary_primary": "Item 1 ready",
                        "summary_next": "Item 2 next",
                        "details": "diff 1",
                    },
                    request_id="create-p-split-req",
                )
                self.assertEqual(rep_create["project_id"], "p-split")

                rep_rev2 = c.start_project_review(
                    "p-split",
                    expected_state_version=2,
                    done_items=["Item 1", "Item 2"],
                    remaining_items=[],
                    summary_primary=f"Attempt {winning_idx}",
                    summary_next="Final check",
                    final_review=False,
                    request_id=f"race-rev2-{winning_idx}",
                )
                self.assertTrue(rep_rev2["replayed"])
                self.assertEqual(rep_rev2["room"]["room_id"], r2_id)

                # CLI `start --project ... --listen` replay AFTER Review #2 closed still emits `project_review_started` + `ball_ready`!
                rc_cli_rep, docs_cli_rep = self._run_cli(
                    harness,
                    state_dir,
                    ["start"],
                    payload={
                        "project": "http://127.0.0.1:8765/p/p-split",
                        "expected_state_version": 2,
                        "done_items": ["Item 1", "Item 2"],
                        "remaining_items": [],
                        "summary": f"Attempt {winning_idx}",
                        "next": "Final check",
                        "final_review": False,
                        "request_id": f"race-rev2-{winning_idx}",
                        "listen": True,
                        "timeout": 1.0,
                    },
                )
                self.assertEqual(rc_cli_rep, 0)
                self.assertEqual(len(docs_cli_rep), 2)
                self.assertEqual(docs_cli_rep[0]["event"], "project_review_started")
                self.assertTrue(docs_cli_rep[0]["replayed"])
                self.assertEqual(docs_cli_rep[1]["event"], "ball_ready")
                self.assertEqual(docs_cli_rep[1]["room_id"], r2_id)
                self.assertEqual(docs_cli_rep[1]["room"]["ball"], "done")

                # Changing `final_review` or `done_items` or `expected_state_version` with the same `request_id` -> 409!
                for bad_kwargs in (
                    {"final_review": True},
                    {"done_items": ["Item 1"]},
                    {"expected_state_version": 99},
                ):
                    call_kw: dict[str, Any] = {
                        "expected_state_version": 2,
                        "done_items": ["Item 1", "Item 2"],
                        "remaining_items": [],
                        "summary_primary": f"Attempt {winning_idx}",
                        "summary_next": "Final check",
                        "final_review": False,
                        "request_id": f"race-rev2-{winning_idx}",
                    }
                    call_kw.update(bad_kwargs)
                    with self.assertRaises(RemoteAPIError) as mismatch_ctx:
                        c.start_project_review("p-split", **call_kw)
                    self.assertEqual(mismatch_ctx.exception.status, 409)
                    self.assertEqual(mismatch_ctx.exception.code, "idempotency_key_mismatch")

                rep_comp = c.complete_project(
                    "p-split",
                    actor="author",
                    expected_state_version=cur_ver,
                    summary_primary="Закрываю проект автором после чтения заметки",
                    seen_operator_msg_id=last_op_id,
                    request_id="comp-final-req",
                )
                self.assertTrue(rep_comp["replayed"])
            finally:
                harness.close()

    def test_live_pickup_timeout_fires_without_incoming_http_clears_on_progress_and_skips_pause_dev_and_standalone(
        self,
    ) -> None:
        """Codex Check #3: `pickup_timeout` fires on open SSE with `opponent_timeout_sec=0`, zero incoming HTTP requests."""
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            # 1. Real wall-clock live SSE test with `opponent_timeout_sec=0` and `pickup_timeout_sec=0.16`:
            harness = SwappableServerHarness(
                tmp_path / "pickup_live.sqlite3",
                opponent_timeout_sec=0.0,
                pickup_timeout_sec=0.16,
                sse_keepalive_sec=2.0,
            )
            c = harness.client()
            try:
                c.create_project(
                    title="Pickup Watchdog Project",
                    goal="Detect unclaimed review in Codex Desktop without HTTP polling",
                    remaining_items=["Task A"],
                    project_id="p-pick",
                    room_id="p-pick-r1",
                    reviewer_client="Codex",
                    initial_turn={
                        "action": "review",
                        "summary_primary": "Sent Review 1",
                        "summary_next": "Await pickup",
                        "details": "diff",
                    },
                )

                # Reviewer has an open SSE socket (`--no-claim`) from an ended turn, NOT calling `progress`!
                stop_idle_rev = threading.Event()

                def _idle_rev_sse() -> None:
                    try:
                        with harness.client().stream_events(
                            project_id="p-pick",
                            role="reviewer",
                            client_kind="cli",
                            read_timeout=2.0,
                        ) as evs:
                            for _ in evs:
                                if stop_idle_rev.is_set():
                                    break
                    except Exception:
                        pass

                t_idle_rev = threading.Thread(target=_idle_rev_sse, daemon=True)
                t_idle_rev.start()

                # Author waits on `listen_for_project` with ZERO incoming HTTP requests sent meanwhile!
                t0 = time.monotonic()
                with self.assertRaises(OpponentTimeoutError) as pick_ctx:
                    c.listen_for_project(
                        "p-pick",
                        role="author",
                        watched_room_id="p-pick-r1",
                        overall_timeout_sec=2.5,
                    )
                elapsed = time.monotonic() - t0
                self.assertLess(elapsed, 2.0)
                self.assertEqual(pick_ctx.exception.timeout_kind, "pickup_timeout")
                self.assertIn("/p/p-pick", pick_ctx.exception.message)
                tmo_msg_id = pick_ctx.exception.timeout_message_id
                self.assertGreater(tmo_msg_id, 0)

                # Once Reviewer calls `progress` (`claim=True`), `pickup_timeout` clears immediately!
                prog = c.update_project_progress(
                    "p-pick",
                    actor="reviewer",
                    room_id="p-pick-r1",
                    expected_turn_seq=1,
                    subtask="Начал проверку",
                )
                self.assertFalse(prog["room"]["opponent_timed_out"])
                self.assertIsNone(prog["room"]["timeout_kind"])
                self.assertEqual(prog["room"]["work_state"], "in_progress")

                # Waiting longer than `pickup_timeout_sec` after `progress` does NOT re-fire `pickup_timeout`!
                time.sleep(0.24)
                self.assertFalse(c.get_room("p-pick-r1")["opponent_timed_out"])
                stop_idle_rev.set()
            finally:
                harness.close()

            # 1b. Verify `DaemonThreadingHTTPServer` background `_watchdog_thread` starts when `opponent_timeout_sec == 0`
            #     and `pickup_timeout_sec > 0`, firing `pickup_timeout` with ZERO HTTP requests or SSE streams!
            from xreview.server import DaemonThreadingHTTPServer, ReviewHTTPApp, make_handler_class

            class _NoBindWatchdogServer(DaemonThreadingHTTPServer):
                def server_bind(self) -> None:
                    self.server_name = "127.0.0.1"
                    self.server_port = 0

                def server_activate(self) -> None:
                    pass

            wd_store = ReviewStore(
                tmp_path / "pickup_watchdog.sqlite3",
                opponent_timeout_sec=0.0,
                pickup_timeout_sec=0.12,
            )
            wd_app = ReviewHTTPApp(wd_store)
            wd_srv = _NoBindWatchdogServer(("127.0.0.1", 0), make_handler_class(wd_app), app=wd_app)
            try:
                self.assertIsNotNone(wd_srv._watchdog_thread)
                wd_store.create_project(
                    {
                        "project_id": "p-wd",
                        "room_id": "p-wd-r1",
                        "title": "Watchdog Only",
                        "goal": "Fire pickup_timeout via background server watchdog with zero HTTP calls",
                        "remaining_items": ["Task 1"],
                        "initial_turn": {
                            "action": "review",
                            "summary_primary": "Ready",
                            "summary_next": "Check",
                        },
                    }
                )
                deadline_wd = time.monotonic() + 2.0
                fired_wd = False
                while time.monotonic() < deadline_wd:
                    with wd_store._read_tx() as raw_conn:
                        row_wd = raw_conn.execute(
                            "SELECT timeout_kind FROM rooms WHERE room_id = 'p-wd-r1'"
                        ).fetchone()
                        if row_wd is not None and row_wd["timeout_kind"] == "pickup_timeout":
                            fired_wd = True
                            break
                    time.sleep(0.03)
                self.assertTrue(fired_wd, "DaemonThreadingHTTPServer watchdog must fire pickup_timeout on its own")
            finally:
                wd_srv.server_close()
                wd_store.close()

            # 2. Fake-clock guard: `pickup_timeout` NEVER fires on pause, between reviews, or standalone rooms!
            fake_now = [1_800_000_000.0]
            store = ReviewStore(
                tmp_path / "pickup_guards.sqlite3",
                clock=lambda: fake_now[0],
                opponent_timeout_sec=14400.0,
                pickup_timeout_sec=900.0,
            )
            try:
                # Standalone unclaimed room (`turn_count=1`, `ball='reviewer'`, `ball_claimed_turn_seq=NULL`)
                store.create_room(
                    {
                        "room_id": "standalone-r",
                        "title": "Standalone",
                        "developer_client": "Antigravity",
                        "reviewer_client": "Codex",
                        "initial_turn": {
                            "action": "review",
                            "summary_primary": "Done",
                            "summary_next": "Review",
                        },
                    }
                )
                # Project on `ask_operator` pause (`operator_dev`)
                store.create_project(
                    {
                        "project_id": "p-paused",
                        "room_id": "p-paused-r1",
                        "title": "Paused Project",
                        "goal": "Pause test",
                        "remaining_items": ["Step 1"],
                        "initial_turn": {
                            "action": "ask_operator",
                            "summary_primary": "Question",
                            "summary_next": "Answer in chat",
                        },
                    }
                )
                # Project between reviews (`phase == 'developing'`)
                store.create_project(
                    {
                        "project_id": "p-dev",
                        "title": "Developing Project",
                        "goal": "Between reviews",
                        "remaining_items": ["Step 1"],
                    }
                )
                # Advance 1 hour (> 900s `pickup_timeout_sec`, < 14400s `opponent_timeout_sec`): ZERO timeouts!
                fake_now[0] += 3600.0
                self.assertEqual(store.check_expired_opponent_timeouts(), [])
                self.assertFalse(store.get_room("standalone-r")["opponent_timed_out"])
                self.assertFalse(store.get_room("p-paused-r1")["opponent_timed_out"])
            finally:
                store.close()

    def test_project_dashboard_ui_map_archive_tab_isolation_and_closed_draft_preservation(
        self,
    ) -> None:
        """Codex Check #4: Node.js VM tests for `/p/<id>`, project map, archive tab #1 composer isolation, and 409 draft."""
        node_bin = shutil.which("node")
        if node_bin is None:
            self.skipTest("node is not installed")

        script_start = DASHBOARD_HTML.index("<script>") + len("<script>")
        script_end = DASHBOARD_HTML.rindex("</script>")
        ui_js = DASHBOARD_HTML[script_start:script_end]

        harness_js = r"""
const fs = require("fs");
const vm = require("vm");
const assert = require("assert");

const uiCode = fs.readFileSync(process.argv[2], "utf8");

class Element {
  constructor(tag) {
    this.tagName = tag.toUpperCase();
    this.className = "";
    this._text = "";
    this.children = [];
    this.dataset = {};
    this.style = {};
    this.listeners = {};
    this.open = false;
    this.value = "";
    this.id = "";
    this.disabled = false;
    this.readOnly = false;
    this.selectionStart = 0;
    this.selectionEnd = 0;
    const self = this;
    this.classList = {
      add(c) {
        const parts = new Set(self.className.split(/\s+/).filter(Boolean));
        parts.add(c);
        self.className = Array.from(parts).join(" ");
      },
      remove(c) {
        self.className = self.className.split(/\s+/).filter(x => x && x !== c).join(" ");
      }
    };
  }
  set textContent(v) {
    this._text = String(v ?? "");
    this.children = [];
  }
  get textContent() {
    if (this.children.length === 0) return this._text;
    return this._text + this.children.map(c => c.textContent).join(" ");
  }
  append(...nodes) { for (const n of nodes) this.children.push(n); }
  appendChild(n) { this.children.push(n); return n; }
  replaceChildren(...nodes) { this.children = [...nodes]; this._text = ""; }
  addEventListener(ev, fn) { (this.listeners[ev] = this.listeners[ev] || []).push(fn); }
  trigger(ev, payload) {
    for (const fn of (this.listeners[ev] || [])) fn(Object.assign({ preventDefault() {} }, payload || {}));
  }
  click() { this.trigger("click"); }
  focus() { documentObj.activeElement = this; }
  setSelectionRange(s, e) { this.selectionStart = s; this.selectionEnd = e; }
  select() {}
}

const byId = {
  homeBtn: new Element("button"),
  topCountTag: new Element("span"),
  topRoomRoles: new Element("span"),
  ssePill: new Element("span"),
  sseText: new Element("span"),
  appRoot: new Element("main"),
};

let copiedText = "";
let activeES = null;

class FakeEventSource {
  constructor(url) { this.url = url; this.handlers = {}; activeES = this; }
  addEventListener(type, fn) { (this.handlers[type] = this.handlers[type] || []).push(fn); }
  emit(type, obj) { for (const fn of (this.handlers[type] || [])) fn({ data: JSON.stringify(obj) }); }
  close() {}
}

const windowObj = {
  location: { pathname: "/", origin: "http://example.test:8765" },
  history: { pushState(_s, _t, url) { windowObj.location.pathname = url; } },
  listeners: {},
  addEventListener(ev, fn) { (this.listeners[ev] = this.listeners[ev] || []).push(fn); }
};

const documentObj = {
  title: "",
  body: new Element("body"),
  activeElement: null,
  createElement(tag) { return new Element(tag); },
  getElementById(id) {
    if (byId[id]) return byId[id];
    const stack = [byId.appRoot];
    while (stack.length > 0) {
      const cur = stack.pop();
      if (cur && cur.id === id) return cur;
      for (const ch of (cur && cur.children || [])) stack.push(ch);
    }
    return null;
  },
  querySelectorAll() { return []; },
  execCommand() {}
};
documentObj.body.removeChild = function() {};

const postedMessages = [];
let nextMessageMode = "network_fail";

const rev1 = {
  room_id: "prj-r1",
  project_id: "prj-ui",
  review_number: 1,
  is_final_review: false,
  title: "UI Project · Ревью № 1",
  subtask: "Схема БД",
  developer_client: "Antigravity",
  reviewer_client: "OldReviewerName",
  ball: "done",
  work_state: "done",
  turn_count: 2,
  event_seq: 10,
  updated_at: 100,
  ball_updated_at: 100,
  latest_turn: {
    seq: 2, actor: "reviewer", client_name: "OldReviewerName", action: "done",
    ball_after: "done", summary_primary: "История первого ревью одобрена", summary_next: "К этапу 2", created_at: 100
  },
  turns: [
    {
      seq: 1, actor: "developer", client_name: "Antigravity", action: "review",
      ball_after: "reviewer", summary_primary: "Первый шаг схемы", summary_next: "Этап 2", details: "SQL v1", created_at: 90
    },
    {
      seq: 2, actor: "reviewer", client_name: "OldReviewerName", action: "done",
      ball_after: "done", summary_primary: "История первого ревью одобрена", summary_next: "К этапу 2", details: "LGTM 1", created_at: 100
    }
  ],
  operator_messages: []
};

const rev2 = {
  room_id: "prj-r2",
  project_id: "prj-ui",
  review_number: 2,
  is_final_review: false,
  title: "UI Project · Ревью № 2",
  subtask: "HTTP маршруты",
  developer_client: "Antigravity",
  reviewer_client: "Codex",
  ball: "reviewer",
  work_state: "in_progress",
  turn_count: 1,
  event_seq: 20,
  updated_at: 200,
  ball_updated_at: 195,
  ball_claimed_at: 196,
  latest_turn: {
    seq: 1, actor: "developer", client_name: "Antigravity", action: "review",
    ball_after: "reviewer", summary_primary: "Второе ревью открыто", summary_next: "Финал", created_at: 195
  },
  turns: [
    {
      seq: 1, actor: "developer", client_name: "Antigravity", action: "review",
      ball_after: "reviewer", summary_primary: "Второе ревью открыто", summary_next: "Финал", details: "HTTP diff", created_at: 195
    }
  ],
  operator_messages: []
};

const activeProj = {
  project_id: "prj-ui",
  title: "UI Project",
  goal: "Проверить карту прогресса и изоляцию архивных вкладок",
  current_stage: "HTTP маршруты",
  developer_client: "Antigravity",
  reviewer_client: "Codex",
  status: "active",
  phase: "in_review",
  completed_by: null,
  approved_by_reviewer: false,
  completion_summary: "",
  done_items: ["Схема БД"],
  remaining_items: ["HTTP маршруты", "Веб-панель"],
  deferred_items: [{ item: "Экспорт CSV", reason: "Не входит в MVP" }],
  review_count: 2,
  active_room_id: "prj-r2",
  state_version: 5,
  event_seq: 20,
  last_operator_msg_id: 0,
  latest_operator_message: null,
  cli_author_connected: false,
  cli_reviewer_connected: true,
  created_at: 80,
  updated_at: 200,
  completed_at: null,
  active_room: rev2,
  latest_room: rev2,
  reviews: [rev2, rev1],
  operator_messages: []
};

const authorClosedProj = Object.assign({}, activeProj, {
  project_id: "prj-author-closed",
  title: "Author Closed Project",
  status: "completed",
  phase: "completed",
  completed_by: "developer",
  approved_by_reviewer: false,
  active_room_id: null,
  active_room: null,
  updated_at: 150
});

const reviewerApprovedProj = Object.assign({}, activeProj, {
  project_id: "prj-rev-approved",
  title: "Reviewer Approved Project",
  status: "completed",
  phase: "completed",
  completed_by: "reviewer",
  approved_by_reviewer: true,
  active_room_id: null,
  active_room: null,
  updated_at: 160
});

let fetchHandler = async (url, opts) => {
  if (url === "/api/auth") {
    return { ok: true, status: 200, async json() { return { require_read_auth: false, authenticated: true }; } };
  }
  if (url === "/api/projects/prj-ui") {
    return { ok: true, status: 200, async json() { return { project: activeProj }; } };
  }
  if (url === "/api/projects/prj-ui/messages") {
    const body = JSON.parse(opts.body);
    postedMessages.push({ url, body });
    if (nextMessageMode === "network_fail") {
      throw new Error("simulated network drop");
    }
    if (nextMessageMode === "closed_409") {
      return {
        ok: false,
        status: 409,
        async json() { return { code: "project_closed", error: "project is already completed" }; }
      };
    }
    const createdMsg = {
      id: 55,
      room_id: "prj-r2",
      project_id: "prj-ui",
      after_turn_seq: 1,
      after_review_number: 2,
      author_name: "Оператор",
      target_role: body.target_role,
      kind: "operator",
      text: body.text,
      created_at: 210
    };
    const updatedProj = Object.assign({}, activeProj, {
      event_seq: 21,
      last_operator_msg_id: 55,
      latest_operator_message: createdMsg,
      operator_messages: [createdMsg]
    });
    return {
      ok: true,
      status: 200,
      async json() { return { message: createdMsg, project: updatedProj, room: rev2, replayed: false }; }
    };
  }
  throw new Error("unexpected fetch: " + url);
};

const sandbox = {
  window: windowObj,
  document: documentObj,
  navigator: { clipboard: { async writeText(t) { copiedText = t; } } },
  EventSource: FakeEventSource,
  fetch: (url, opts) => fetchHandler(url, opts),
  setInterval: () => 1,
  setTimeout: () => 1,
  Date, Number, String, Boolean, Object, Array, Set, Map, Math, JSON, encodeURIComponent,
};

vm.createContext(sandbox);
vm.runInContext(uiCode, sandbox);

(async () => {
  await new Promise(r => setTimeout(r, 10));
  activeES.emit("snapshot", {
    event_seq: 20,
    rooms: [rev1, rev2],
    projects: [activeProj, authorClosedProj, reviewerApprovedProj]
  });

  // 1. Home Overview shows active project card (NOT duplicate project rooms!) and distinct completion badges under "Все чаты".
  const homeActive = byId.appRoot.textContent;
  assert(homeActive.includes("UI Project"), "active project must appear on Home");
  assert(homeActive.includes("Сделано по проекту (1 из 3)"), "project card must show Done count");
  assert(!homeActive.includes("Author Closed Project"), "completed project hidden under active filter");

  documentObj.getElementById("filterAllBtn").click();
  const homeAll = byId.appRoot.textContent;
  assert(homeAll.includes("Проект закрыт автором без финального одобрения ревьюера"), "author-closed project badge");
  assert(homeAll.includes("Проект завершён · одобрено ревьюером"), "reviewer-approved project badge");

  // 2. Navigate to `/p/prj-ui`: verify Goal, Done/Remaining/Deferred roadmap, and Review #2 active feed.
  windowObj.location.pathname = "/p/prj-ui";
  windowObj.listeners.popstate[0]();
  await new Promise(r => setTimeout(r, 10));

  const projText = byId.appRoot.textContent;
  assert(projText.includes("Проверить карту прогресса и изоляцию архивных вкладок"), "project goal visible");
  assert(projText.includes("Выполнено 1 из 3 (33%) · отложено: 1 · версия v5"), "roadmap progress & version visible");
  assert(projText.includes("Экспорт CSV · Причина: Не входит в MVP"), "deferred item with reason visible");
  assert(projText.includes("Второе ревью открыто"), "active Review #2 shown by default");

  // 3. Type `@Codex проверь индекс`, trigger network failure to lock in pending `request_id`,
  //    then switch to ARCHIVE TAB `Ревью № 1` (`OldReviewerName`) and retry sending!
  //    Recipient (`reviewer`), text, URL (`/api/projects/prj-ui/messages`), and `request_id` MUST NOT CHANGE!
  const ta1 = documentObj.getElementById("operatorMsgInput");
  assert(ta1, "composer textarea must render");
  ta1.value = "@Codex проверь индекс";
  ta1.trigger("input");
  assert.strictEqual(
    documentObj.getElementById("composerTargetTag").textContent,
    "Адресат: Ревьюер (Codex)",
    "active project reviewer Codex must be inferred"
  );

  // First attempt fails with network error while on Review #2 tab.
  nextMessageMode = "network_fail";
  ta1.trigger("keydown", { metaKey: true, key: "Enter" });
  await new Promise(r => setTimeout(r, 10));
  assert.strictEqual(postedMessages.length, 1);
  const firstPost = postedMessages[0];
  assert.strictEqual(firstPost.url, "/api/projects/prj-ui/messages");
  assert.strictEqual(firstPost.body.target_role, "reviewer");
  assert.strictEqual(firstPost.body.text, "@Codex проверь индекс");
  const savedReqId = firstPost.body.request_id;

  // Switch to archive tab `Ревью № 1` (where historical reviewer was `OldReviewerName`, NOT `Codex`!).
  const tab1 = documentObj.getElementById("reviewTab_1");
  assert(tab1, "reviewTab_1 must render");
  tab1.click();

  const afterTabSwitchText = byId.appRoot.textContent;
  assert(afterTabSwitchText.includes("Просмотр архива Ревью № 1"), "archive banner must appear");
  assert(afterTabSwitchText.includes("История первого ревью одобрена"), "Review #1 history must render");
  assert(afterTabSwitchText.includes("Выполнено 1 из 3 (33%) · отложено: 1 · версия v5"), "live project map must stay bound to project");

  const taOnArch = documentObj.getElementById("operatorMsgInput");
  assert.strictEqual(taOnArch.value, "@Codex проверь индекс", "draft text must survive archive tab switch");
  assert.strictEqual(
    documentObj.getElementById("composerTargetTag").textContent,
    "Адресат: Ревьюер (Codex)",
    "recipient inference must still use project reviewer Codex, NOT archive OldReviewerName"
  );

  // Retry send WHILE viewing archive tab #1 -> must reuse exact same `target_role`, `text`, and `request_id`!
  nextMessageMode = "ok";
  taOnArch.trigger("keydown", { ctrlKey: true, key: "Enter" });
  await new Promise(r => setTimeout(r, 10));
  assert.strictEqual(postedMessages.length, 2);
  assert.strictEqual(postedMessages[1].url, "/api/projects/prj-ui/messages");
  assert.strictEqual(postedMessages[1].body.target_role, "reviewer");
  assert.strictEqual(postedMessages[1].body.text, "@Codex проверь индекс");
  assert.strictEqual(postedMessages[1].body.request_id, savedReqId, "request_id must stay identical across archive tab switch");

  // 4. Simulate 409 `project_closed` race while user has a new draft: draft preserved read-only + copyable!
  const ta2 = documentObj.getElementById("operatorMsgInput");
  ta2.value = "Важная мысль перед закрытием проекта";
  ta2.trigger("input");
  nextMessageMode = "closed_409";
  activeProj.status = "completed";
  activeProj.phase = "completed";
  activeProj.completed_by = "reviewer";
  activeProj.approved_by_reviewer = true;
  ta2.trigger("keydown", { metaKey: true, key: "Enter" });
  await new Promise(r => setTimeout(r, 10));

  assert(byId.appRoot.textContent.includes("Проект завершён. Сообщение не отправлено."), "409 closed notice must appear");
  const roInput = documentObj.getElementById("operatorMsgInput");
  assert(roInput && roInput.readOnly === true, "draft textarea must become readOnly on closed project");
  assert.strictEqual(roInput.value, "Важная мысль перед закрытием проекта");
  documentObj.getElementById("copyUnsentDraftBtn").click();
  await new Promise(r => setTimeout(r, 10));
  assert.strictEqual(copiedText, "Важная мысль перед закрытием проекта");
})().catch(err => {
  console.error(err);
  process.exit(1);
});
"""
        with tempfile.TemporaryDirectory() as tmp:
            ui_path = Path(tmp) / "ui.js"
            harness_path = Path(tmp) / "harness.js"
            ui_path.write_text(ui_js, encoding="utf-8")
            harness_path.write_text(harness_js, encoding="utf-8")
            proc = subprocess.run(
                [node_bin, str(harness_path), str(ui_path)],
                capture_output=True,
                text=True,
                check=False,
            )
            self.assertEqual(
                proc.returncode,
                0,
                f"Node project UI test failed:\nSTDOUT:\n{proc.stdout}\nSTDERR:\n{proc.stderr}",
            )

    def test_project_progress_during_open_review_requires_room_id_and_matching_turn_seq(
        self,
    ) -> None:
        """Turn 6 P1 #1: roomless project progress cannot mutate roadmap during an open review or drop expected_seq."""
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            harness = SwappableServerHarness(tmp_path / "p1_prog.sqlite3")
            state_dir = tmp_path / "cli"
            c = harness.client()
            try:
                c.create_project(
                    title="Progress Guard Project",
                    goal="Prevent stale roomless progress from mutating map on a later turn",
                    remaining_items=["Task 1", "Task 2", "Task 3"],
                    project_id="p-prog",
                )
                c.start_project_review(
                    "p-prog",
                    room_id="p-prog-r1",
                    expected_state_version=1,
                    done_items=["Task 1"],
                    remaining_items=["Task 2", "Task 3"],
                    summary_primary="Turn 1 review",
                    summary_next="Task 2",
                )
                # Advance to Turn 2 (ball='developer'), Turn 3 (ball='reviewer'), Turn 4 (ball='developer'),
                # keeping `state_version == 2` across Turns 1..4.
                c.send_turn("p-prog-r1", "reviewer", 1, "Return T2", "Fix T2", action="return")
                c.send_turn("p-prog-r1", "author", 2, "Review T3", "Check T3", action="review")
                c.send_turn("p-prog-r1", "reviewer", 3, "Return T4", "Fix T4", action="return")
                self.assertEqual(c.get_project("p-prog")["state_version"], 2)
                self.assertEqual(c.get_room("p-prog-r1")["turn_count"], 4)

                # 1. CLI `progress` on `/p/p-prog` with `expected_seq=2` and omitted `room_id` must reject locally.
                with self.assertRaises(ValueError) as cli_err:
                    self._run_cli(
                        harness,
                        state_dir,
                        ["progress"],
                        payload={
                            "project": "http://127.0.0.1:8765/p/p-prog",
                            "role": "author",
                            "expected_seq": 2,
                            "expected_state_version": 2,
                            "done_items": ["Task 1", "Task 2"],
                            "remaining_items": ["Task 3"],
                        },
                    )
                self.assertIn("--room-id", str(cli_err.exception))

                # 2. HTTP/store `POST /api/projects/p-prog/progress` without `room_id` fails 409 even when ball=='developer'.
                with self.assertRaises(RemoteAPIError) as api_no_room:
                    c.update_project_progress(
                        "p-prog",
                        actor="author",
                        expected_state_version=2,
                        done_items=["Task 1", "Task 2"],
                        remaining_items=["Task 3"],
                    )
                self.assertEqual(api_no_room.exception.status, 409)
                self.assertEqual(api_no_room.exception.code, "active_review_in_progress")

                # 3. Passing `expected_turn_seq` without `room_id` to HTTP endpoint fails 400.
                with self.assertRaises(RemoteAPIError) as api_bad_req:
                    c.update_project_progress(
                        "p-prog",
                        actor="author",
                        expected_turn_seq=2,
                        expected_state_version=2,
                        done_items=["Task 1", "Task 2"],
                        remaining_items=["Task 3"],
                    )
                self.assertEqual(api_bad_req.exception.status, 400)

                # 4. Stale `(room_id="p-prog-r1", expected_turn_seq=2)` fails 409 `turn_seq_mismatch` without map mutation.
                with self.assertRaises(RemoteAPIError) as stale_turn:
                    c.update_project_progress(
                        "p-prog",
                        actor="author",
                        room_id="p-prog-r1",
                        expected_turn_seq=2,
                        expected_state_version=2,
                        done_items=["Task 1", "Task 2"],
                        remaining_items=["Task 3"],
                    )
                self.assertEqual(stale_turn.exception.status, 409)
                self.assertEqual(stale_turn.exception.code, "turn_seq_mismatch")
                self.assertEqual(c.get_project("p-prog")["done_items"], ["Task 1"])
                self.assertEqual(c.get_project("p-prog")["state_version"], 2)

                # 5. Matching `(room_id="p-prog-r1", expected_turn_seq=4, expected_state_version=2)` succeeds atomically.
                ok_res = c.update_project_progress(
                    "p-prog",
                    actor="author",
                    room_id="p-prog-r1",
                    expected_turn_seq=4,
                    expected_state_version=2,
                    subtask="Updating roadmap on Turn 4",
                    done_items=["Task 1", "Task 2"],
                    remaining_items=["Task 3"],
                )
                self.assertEqual(ok_res["project"]["state_version"], 3)
                self.assertEqual(ok_res["project"]["done_items"], ["Task 1", "Task 2"])
            finally:
                harness.close()

    def test_concurrent_timeout_scan_during_review_start_preserves_pickup_timeout_deadline(
        self,
    ) -> None:
        """Turn 6 P1 #2: empty timeout scan racing with `start_project_review` never overwrites new deadline with None."""
        with tempfile.TemporaryDirectory() as tmp:
            now = [1_000.0]
            scan_paused = threading.Event()
            writer_committed = threading.Event()
            hook_armed = [False]

            class _HookedStore(ReviewStore):
                def _on_empty_timeout_scan(self) -> None:
                    if hook_armed[0]:
                        hook_armed[0] = False
                        scan_paused.set()
                        writer_committed.wait(timeout=3.0)

            store = _HookedStore(
                Path(tmp) / "p1_race.sqlite3",
                clock=lambda: now[0],
                opponent_timeout_sec=14400.0,
                pickup_timeout_sec=900.0,
            )
            try:
                store.create_project(
                    {
                        "project_id": "p-race",
                        "title": "Deadline Race Project",
                        "goal": "Ensure concurrent write during empty scan keeps 15m pickup deadline",
                        "remaining_items": ["Stage 1"],
                    }
                )
                # Force `_deadline_db_sig` invalidation so Thread 1 runs an SQL scan while `p-race` is in `developing`.
                store._deadline_db_sig = (0, 0, 0, 0)
                hook_armed[0] = True

                scan_errs: list[BaseException] = []

                def _run_scan() -> None:
                    try:
                        store.check_expired_opponent_timeouts()
                    except BaseException as exc:  # noqa: BLE001
                        scan_errs.append(exc)

                t_scan = threading.Thread(target=_run_scan, daemon=True)
                t_scan.start()
                self.assertTrue(scan_paused.wait(timeout=2.0))

                # While Thread 1 holds `computed_next_dl = None`, Thread 2 commits Review #1 (`deadline = 1900.0`).
                store.start_project_review(
                    "p-race",
                    {
                        "room_id": "p-race-r1",
                        "expected_state_version": 1,
                        "done_items": ["Stage 1"],
                        "remaining_items": [],
                        "initial_turn": {
                            "action": "review",
                            "summary_primary": "Ready",
                            "summary_next": "Check",
                        },
                    },
                )
                writer_committed.set()
                t_scan.join(timeout=3.0)
                self.assertFalse(t_scan.is_alive())
                self.assertEqual(scan_errs, [])

                # Advance fake clock past 900s with ZERO new database writes: `pickup_timeout` must fire!
                now[0] = 1_901.0
                fired = store.check_expired_opponent_timeouts()
                self.assertEqual(len(fired), 1)
                self.assertEqual(fired[0]["room_id"], "p-race-r1")
                self.assertEqual(fired[0]["timeout_kind"], "pickup_timeout")
            finally:
                store.close()

    def test_no_claim_join_and_progress_never_postpone_or_clear_pickup_timeout(
        self,
    ) -> None:
        """Turn 6 P2 #1: `claim=False` on `join` or `progress` neither delays 15m pickup_timeout nor erases it after firing."""
        with tempfile.TemporaryDirectory() as tmp:
            now = [10_000.0]
            store = ReviewStore(
                Path(tmp) / "p2_noclaim.sqlite3",
                clock=lambda: now[0],
                opponent_timeout_sec=14400.0,
                pickup_timeout_sec=900.0,
            )
            try:
                store.create_project(
                    {
                        "project_id": "p-nc",
                        "room_id": "p-nc-r1",
                        "title": "No-Claim Pickup Project",
                        "goal": "Keep pickup_timeout anchored strictly to hand-off until claimed",
                        "remaining_items": ["Step 1"],
                        "initial_turn": {
                            "action": "review",
                            "summary_primary": "Handed off at t=10000",
                            "summary_next": "Await claim",
                        },
                    }
                )

                # At t=10899 (1s before 15m deadline), reviewer runs `--no-claim` join and `--no-claim` progress.
                now[0] = 10_899.0
                store.join_project("p-nc", {"client_name": "Codex", "role": "reviewer", "claim": False})
                store.update_progress(
                    "p-nc-r1",
                    {
                        "actor": "reviewer",
                        "expected_turn_seq": 1,
                        "claim": False,
                        "subtask": "Passive inspection without claim",
                    },
                )
                self.assertEqual(store.check_expired_opponent_timeouts(), [])

                # At t=10900 (exact 900s from hand-off), `pickup_timeout` STILL fires on schedule!
                now[0] = 10_900.0
                fired = store.check_expired_opponent_timeouts()
                self.assertEqual(len(fired), 1)
                self.assertEqual(fired[0]["timeout_kind"], "pickup_timeout")

                # At t=10905, `--no-claim` join/progress must NOT erase active `pickup_timeout`!
                now[0] = 10_905.0
                j_proj = store.join_project("p-nc", {"client_name": "Codex", "role": "reviewer", "claim": False})
                self.assertTrue(j_proj["room"]["opponent_timed_out"])
                self.assertEqual(j_proj["room"]["timeout_kind"], "pickup_timeout")

                j_room = store.join_room("p-nc-r1", {"client_name": "Codex", "role": "reviewer", "claim": False})
                self.assertTrue(j_room["room"]["opponent_timed_out"])
                self.assertEqual(j_room["room"]["timeout_kind"], "pickup_timeout")

                p_noclaim = store.update_progress(
                    "p-nc-r1",
                    {"actor": "reviewer", "expected_turn_seq": 1, "claim": False},
                )
                self.assertTrue(p_noclaim["room"]["opponent_timed_out"])
                self.assertEqual(p_noclaim["room"]["timeout_kind"], "pickup_timeout")

                # Explicit `claim=True` progress clears `pickup_timeout` and switches `work_state` to `in_progress`.
                p_claimed = store.update_progress(
                    "p-nc-r1",
                    {
                        "actor": "reviewer",
                        "expected_turn_seq": 1,
                        "claim": True,
                        "subtask": "Claimed and reviewing",
                    },
                )
                self.assertFalse(p_claimed["room"]["opponent_timed_out"])
                self.assertIsNone(p_claimed["room"]["timeout_kind"])
                self.assertEqual(p_claimed["room"]["work_state"], "in_progress")
            finally:
                store.close()

    def test_joining_archived_review_or_completed_project_does_not_overwrite_participants_or_presence(
        self,
    ) -> None:
        """Turn 6 P2 #2: `join` or CLI SSE on closed Review #1 or completed project never mutates participant names."""
        with tempfile.TemporaryDirectory() as tmp:
            harness = SwappableServerHarness(Path(tmp) / "p2_arch.sqlite3")
            c = harness.client()
            try:
                c.create_project(
                    title="Archive Join Isolation",
                    goal="Protect active project participants from joins on archived reviews",
                    remaining_items=["Part 1", "Part 2"],
                    project_id="p-arch",
                    room_id="p-arch-r1",
                    developer_client="Antigravity",
                    reviewer_client="Codex",
                    initial_turn={
                        "action": "review",
                        "summary_primary": "Part 1 ready",
                        "summary_next": "Part 2",
                    },
                )
                c.send_turn("p-arch-r1", "reviewer", 1, "Approved Part 1", "Next", action="done", client_name="Codex")
                c.start_project_review(
                    "p-arch",
                    room_id="p-arch-r2",
                    expected_state_version=2,
                    done_items=["Part 1", "Part 2"],
                    remaining_items=[],
                    final_review=True,
                    summary_primary="Part 2 ready",
                    summary_next="Close project",
                )

                # Join archived Review #1 under a different client name -> read-only, zero participant overwrite!
                arch_join = c.join_room("p-arch-r1", client_name="OtherReviewer", role="reviewer")
                self.assertEqual(arch_join["room"]["reviewer_client"], "Codex")
                self.assertEqual(c.get_project("p-arch")["reviewer_client"], "Codex")

                # `@Codex` mention on `/p/p-arch` must still resolve to `"reviewer"`!
                msg_res = c.send_project_operator_message("p-arch", text="@Codex проверь финал")
                self.assertEqual(msg_res["message"]["target_role"], "reviewer")

                # CLI SSE stream on archived `/api/rooms/p-arch-r1/events` must NOT light up `cli_reviewer_connected` on `p-arch`.
                with c.stream_events("p-arch-r1", max_events=1, role="reviewer", client_kind="cli") as arch_evs:
                    _ = next(arch_evs)
                    self.assertFalse(c.get_project("p-arch")["cli_reviewer_connected"])

                # Complete project and verify `join_project` under another name leaves completed `reviewer_client` intact.
                c.send_turn(
                    "p-arch-r2",
                    "reviewer",
                    1,
                    "All approved",
                    "Done",
                    action="done",
                    seen_operator_msg_id=msg_res["message"]["id"],
                )
                done_join = c.join_project("p-arch", client_name="LateVisitor", role="reviewer")
                self.assertEqual(done_join["project"]["status"], "completed")
                self.assertEqual(done_join["project"]["reviewer_client"], "Codex")
            finally:
                harness.close()

    def test_cli_sse_disconnect_before_body_releases_presence_and_pushes_live_browser_update_without_version_bump(
        self,
    ) -> None:
        """Turn 6 P2 #3: pre-body BrokenPipeError releases CLI SSE presence, and live browser SSE updates without version bump."""
        from xreview.server import make_handler_class

        with tempfile.TemporaryDirectory() as tmp:
            now = [50_000.0]
            harness = SwappableServerHarness(
                Path(tmp) / "p2_sse_pres.sqlite3",
                clock=lambda: now[0],
                sse_keepalive_sec=0.2,
            )
            c = harness.client()
            try:
                c.create_project(
                    title="CLI Presence Project",
                    goal="Verify pre-body disconnect cleanup and live cli_presence SSE push",
                    remaining_items=["Stage 1"],
                    project_id="p-pres",
                    reviewer_client="Codex",
                )
                p_initial = c.get_project("p-pres")
                init_ver = p_initial["state_version"]
                init_updated_at = p_initial["updated_at"]
                self.assertFalse(p_initial["cli_reviewer_connected"])

                # 1. Pre-body `BrokenPipeError` during `wfile.flush()` inside `make_handler_class._handle`
                #    (before `result.chunks` is ever iterated) must still invoke `result.close()`!
                class _BrokenFlushWFile(io.BytesIO):
                    def flush(self) -> None:
                        raise BrokenPipeError("client dropped socket during response header flush")

                handler_cls = make_handler_class(harness.app)

                class _InMemoryBrokenHandler(handler_cls):  # type: ignore[valid-type,misc]
                    def __init__(self, raw_req: bytes) -> None:
                        self.rfile = io.BytesIO(raw_req)
                        self.wfile = _BrokenFlushWFile()
                        self.client_address = ("127.0.0.1", 55123)
                        self.server = None  # type: ignore[assignment]
                        self.close_connection = False
                        try:
                            self.handle_one_request()
                        except BrokenPipeError:
                            # `BaseHTTPRequestHandler.handle_one_request` flushes `wfile` once more on exit.
                            pass

                    def log_message(self, fmt: str, *args: Any) -> None:
                        pass

                raw_get = (
                    b"GET /api/projects/p-pres/events HTTP/1.1\r\n"
                    b"Host: 127.0.0.1:8765\r\n"
                    b"X-XReview-Client-Kind: cli\r\n"
                    b"X-XReview-Role: reviewer\r\n\r\n"
                )
                _InMemoryBrokenHandler(raw_get)
                self.assertFalse(c.get_project("p-pres")["cli_reviewer_connected"])

                # Already-aborted socket (`abort_check() == True`) must not register presence either.
                aborted_res = harness.app.dispatch(
                    "GET",
                    "/api/projects/p-pres/events",
                    headers={"X-XReview-Client-Kind": "cli", "X-XReview-Role": "reviewer"},
                    abort_check=lambda: True,
                )
                try:
                    self.assertFalse(c.get_project("p-pres")["cli_reviewer_connected"])
                finally:
                    if hasattr(aborted_res, "close"):
                        aborted_res.close()

                # 2. Live browser SSE `/api/events` receives `cli_presence` on connect (0->1) and disconnect (1->0)
                #    during `developing`, WITHOUT changing `state_version` or `updated_at`!
                now[0] = 50_123.0
                with c.stream_events(
                    read_timeout=2.0,
                    deadline=time.monotonic() + 2.5,
                ) as browser_evs:
                    b_snap = next(browser_evs)
                    self.assertEqual(b_snap.event, "snapshot")
                    self.assertFalse(b_snap.data["projects"][0]["cli_reviewer_connected"])

                    with harness.client().stream_events(
                        project_id="p-pres",
                        role="reviewer",
                        client_kind="cli",
                        read_timeout=2.0,
                    ) as cli_evs:
                        _ = next(cli_evs)  # initial CLI snapshot
                        ev_on = next(browser_evs)
                        self.assertEqual(ev_on.event, "room_update")
                        self.assertEqual(ev_on.data["event_type"], "cli_presence")
                        self.assertTrue(ev_on.data["project"]["cli_reviewer_connected"])
                        self.assertEqual(ev_on.data["project"]["state_version"], init_ver)
                        self.assertEqual(ev_on.data["project"]["updated_at"], init_updated_at)

                    # Exiting `with ... cli_evs` closes the CLI stream -> browser immediately receives `False`!
                    ev_off = next(browser_evs)
                    self.assertEqual(ev_off.event, "room_update")
                    self.assertEqual(ev_off.data["event_type"], "cli_presence")
                    self.assertFalse(ev_off.data["project"]["cli_reviewer_connected"])
                    self.assertEqual(ev_off.data["project"]["state_version"], init_ver)
                    self.assertEqual(ev_off.data["project"]["updated_at"], init_updated_at)
            finally:
                harness.close()

    def test_legacy_positional_client_and_store_calls_remain_compatible(
        self,
    ) -> None:
        """Turn 6 P2 #6: pre-project positional calls on `ReviewClient` and `ReviewStore` keep exact parameter order."""
        with tempfile.TemporaryDirectory() as tmp:
            harness = SwappableServerHarness(Path(tmp) / "p2_pos.sqlite3")
            c = harness.client()
            try:
                room = c.create_room("Positional Compatibility Room")
                rid = room["room_id"]

                # Pre-project positional `send_turn` (11 positional args ending with `request_id`):
                sent = c.send_turn(
                    rid,
                    "author",
                    0,
                    "Positional summary",
                    "Positional next",
                    "Positional details",
                    "review",
                    "Antigravity",
                    "Positional subtask",
                    0,
                    "req-pos-1",
                )
                self.assertFalse(sent["replayed"])
                self.assertEqual(sent["turn"]["seq"], 1)

                # Exact positional retry replays via `req-pos-1`:
                sent_rep = c.send_turn(
                    rid,
                    "author",
                    0,
                    "Positional summary",
                    "Positional next",
                    "Positional details",
                    "review",
                    "Antigravity",
                    "Positional subtask",
                    0,
                    "req-pos-1",
                )
                self.assertTrue(sent_rep["replayed"])

                # Pre-project positional `stream_events(room_id, after_seq, max_events, read_timeout, deadline)`:
                with c.stream_events(rid, 0, 1, 1.0, None) as evs:
                    ev = next(evs)
                    self.assertEqual(ev.data["room"]["room_id"], rid)

                # Pre-project positional `events_since`, `events_since_or_reset`, and `wait_for_events`:
                evs_list = harness.store.events_since(0, rid, True)
                self.assertTrue(len(evs_list) >= 1)
                self.assertIn("turns", evs_list[-1]["room"])

                need_reset, _, _, reset_evs = harness.store.events_since_or_reset(0, rid, True)
                self.assertFalse(need_reset)
                self.assertIn("turns", reset_evs[-1]["room"])

                waited = harness.store.wait_for_events(0, 0.05, rid, True)
                self.assertIn("turns", waited[-1]["room"])
            finally:
                harness.close()

    def test_historical_project_replay_clamps_archived_review_operator_messages(
        self,
    ) -> None:
        """Turn 6 Additional #1: replaying Review #2 start event after a later message keeps archived Review #1 at point-in-time."""
        with tempfile.TemporaryDirectory() as tmp:
            store = ReviewStore(Path(tmp) / "add1_hist.sqlite3")
            try:
                store.create_project(
                    {
                        "project_id": "p-hist",
                        "room_id": "p-hist-r1",
                        "title": "Historical Replay Clamp",
                        "goal": "Keep archived review snapshots point-in-time during SSE replay",
                        "remaining_items": ["Step 1", "Step 2"],
                        "initial_turn": {
                            "action": "review",
                            "summary_primary": "Step 1",
                            "summary_next": "Step 2",
                        },
                    }
                )
                store.add_turn(
                    "p-hist-r1",
                    {
                        "actor": "reviewer",
                        "expected_turn_seq": 1,
                        "action": "done",
                        "summary_primary": "Step 1 ok",
                        "summary_next": "Step 2",
                        "request_id": "r1-done",
                    },
                )
                r2_res = store.start_project_review(
                    "p-hist",
                    {
                        "room_id": "p-hist-r2",
                        "expected_state_version": 2,
                        "done_items": ["Step 1", "Step 2"],
                        "remaining_items": [],
                        "initial_turn": {
                            "action": "review",
                            "summary_primary": "Step 2",
                            "summary_next": "Finish",
                        },
                    },
                )
                seq_r2_started = r2_res["project"]["event_seq"]

                # Later operator message arrives during Review #2 (`message_id >= 1`).
                msg = store.add_project_operator_message(
                    "p-hist",
                    {"text": "Message sent during Review 2", "request_id": "msg-in-r2"},
                )
                self.assertGreater(msg["message"]["id"], 0)

                # Replay starting right before `seq_r2_started` with `include_turns=True`:
                replayed_events = store.events_since(
                    seq_r2_started - 1,
                    include_turns=True,
                    project_id="p-hist",
                )
                r2_start_ev = next(e for e in replayed_events if e["event_seq"] == seq_r2_started)
                self.assertEqual(r2_start_ev["project"]["last_operator_msg_id"], 0)
                arch_r1 = next(
                    r for r in r2_start_ev["project"]["reviews"] if r["room_id"] == "p-hist-r1"
                )
                self.assertEqual(arch_r1["last_operator_msg_id"], 0)
                self.assertEqual(arch_r1["operator_messages"], [])
            finally:
                store.close()

    def test_cli_start_rejects_project_only_fields_without_goal_or_project(
        self,
    ) -> None:
        """Turn 6 Additional #2: `start` with project-only fields and missing `goal`/`project` fails fast instead of creating a room."""
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            harness = SwappableServerHarness(tmp_path / "add2_start.sqlite3")
            state_dir = tmp_path / "cli"
            try:
                with self.assertRaises(ValueError) as missing_goal:
                    self._run_cli(
                        harness,
                        state_dir,
                        ["start"],
                        payload={
                            "title": "Accidental Project",
                            "project_id": "p-accidental",
                            "remaining_items": ["Stage 1"],
                        },
                    )
                self.assertIn("--goal", str(missing_goal.exception))

                with self.assertRaises(ValueError) as missing_proj:
                    self._run_cli(
                        harness,
                        state_dir,
                        ["start"],
                        payload={
                            "title": "Accidental Review",
                            "expected_state_version": 1,
                            "done_items": ["Stage 1"],
                            "remaining_items": [],
                            "summary": "Done",
                            "next": "Check",
                        },
                    )
                self.assertIn("--project", str(missing_proj.exception))

                self.assertEqual(harness.store.list_rooms(), [])
                self.assertEqual(harness.store.list_projects(), [])
            finally:
                harness.close()

    def test_cli_working_output_deduplicates_turn_details_while_status_preserves_full_history(
        self,
    ) -> None:
        """Turn 6 Additional #3: working CLI commands emit `latest_turn.details` once, while `status` keeps full archive details."""
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            harness = SwappableServerHarness(tmp_path / "add3_compact.sqlite3")
            state_dir = tmp_path / "cli"
            c = harness.client()
            try:
                arch_marker = "ARCHIVED_R1_DETAIL_" + ("A" * 4980)
                r2_t1_marker = "R2_TURN1_DETAIL_" + ("B" * 4980)
                latest_marker = "R2_LATEST_DETAIL_" + ("C" * 4980)

                c.create_project(
                    title="Compact CLI Output Project",
                    goal="Avoid 12x duplication of 5 KB details in working CLI responses",
                    remaining_items=["Item 1", "Item 2"],
                    project_id="p-comp",
                    room_id="p-comp-r1",
                    initial_turn={
                        "action": "review",
                        "summary_primary": "R1 T1",
                        "summary_next": "Next",
                        "details": arch_marker,
                    },
                )
                c.send_turn(
                    "p-comp-r1",
                    "reviewer",
                    1,
                    "R1 approved",
                    "Proceed",
                    details=arch_marker,
                    action="done",
                )
                c.start_project_review(
                    "p-comp",
                    room_id="p-comp-r2",
                    expected_state_version=2,
                    done_items=["Item 1", "Item 2"],
                    remaining_items=[],
                    summary_primary="R2 T1",
                    summary_next="Check",
                    details=r2_t1_marker,
                )
                c.send_turn(
                    "p-comp-r2",
                    "reviewer",
                    1,
                    "R2 return",
                    "Fix",
                    details="Reviewer note",
                    action="return",
                )
                c.send_turn(
                    "p-comp-r2",
                    "author",
                    2,
                    "R2 T3 ready",
                    "Final check",
                    details=latest_marker,
                    action="review",
                )

                proj_url = "http://127.0.0.1:8765/p/p-comp"
                rc_j, docs_j = self._run_cli(
                    harness,
                    state_dir,
                    ["join", proj_url, "--client", "Codex", "--role", "reviewer", "--no-claim"],
                )
                self.assertEqual(rc_j, 0)
                raw_join_json = json.dumps(docs_j[0], ensure_ascii=False)
                self.assertEqual(raw_join_json.count(latest_marker), 1)
                self.assertEqual(raw_join_json.count(r2_t1_marker), 0)
                self.assertEqual(raw_join_json.count(arch_marker), 0)
                self.assertLess(len(raw_join_json), 15_000)
                self.assertEqual(docs_j[0]["room"]["latest_turn"]["details"], latest_marker)
                self.assertTrue(docs_j[0]["room"]["turns"][0]["has_details"])

                # `status` on `/p/p-comp` preserves full uncompacted history for diagnostics!
                rc_st, docs_st = self._run_cli(harness, state_dir, ["status", proj_url])
                self.assertEqual(rc_st, 0)
                raw_status_json = json.dumps(docs_st[0], ensure_ascii=False)
                self.assertGreaterEqual(raw_status_json.count(arch_marker), 1)
                self.assertGreaterEqual(raw_status_json.count(r2_t1_marker), 1)
                self.assertGreaterEqual(raw_status_json.count(latest_marker), 1)
            finally:
                harness.close()

    def test_dashboard_ui_pre_join_mention_retry_cross_route_409_isolation_and_deferred_only_completion(
        self,
    ) -> None:
        """Turn 6 P1 #3, P2 #4, P2 #5: pre-join @Codex retry idempotency, cross-route 409 counter isolation, 409+503 neutral badge, deferred-only close."""
        node_bin = shutil.which("node")
        if node_bin is None:
            self.skipTest("node is not installed")

        script_start = DASHBOARD_HTML.index("<script>") + len("<script>")
        script_end = DASHBOARD_HTML.rindex("</script>")
        ui_js = DASHBOARD_HTML[script_start:script_end]

        harness_js = r"""
const fs = require("fs");
const vm = require("vm");
const assert = require("assert");

const uiCode = fs.readFileSync(process.argv[2], "utf8");

class Element {
  constructor(tag) {
    this.tagName = tag.toUpperCase();
    this.className = "";
    this._text = "";
    this.children = [];
    this.dataset = {};
    this.style = {};
    this.listeners = {};
    this.open = false;
    this.value = "";
    this.id = "";
    this.disabled = false;
    this.readOnly = false;
    this.selectionStart = 0;
    this.selectionEnd = 0;
    const self = this;
    this.classList = {
      add(c) {
        const parts = new Set(self.className.split(/\s+/).filter(Boolean));
        parts.add(c);
        self.className = Array.from(parts).join(" ");
      },
      remove(c) {
        self.className = self.className.split(/\s+/).filter(x => x && x !== c).join(" ");
      }
    };
  }
  set textContent(v) { this._text = String(v ?? ""); this.children = []; }
  get textContent() {
    if (this.children.length === 0) return this._text;
    return this._text + this.children.map(c => c.textContent).join(" ");
  }
  append(...nodes) { for (const n of nodes) this.children.push(n); }
  appendChild(n) { this.children.push(n); return n; }
  replaceChildren(...nodes) { this.children = [...nodes]; this._text = ""; }
  addEventListener(ev, fn) { (this.listeners[ev] = this.listeners[ev] || []).push(fn); }
  trigger(ev, payload) {
    for (const fn of (this.listeners[ev] || [])) fn(Object.assign({ preventDefault() {} }, payload || {}));
  }
  click() { this.trigger("click"); }
  focus() { documentObj.activeElement = this; }
  setSelectionRange(s, e) { this.selectionStart = s; this.selectionEnd = e; }
  select() {}
}

const byId = {
  homeBtn: new Element("button"),
  topCountTag: new Element("span"),
  topRoomRoles: new Element("span"),
  ssePill: new Element("span"),
  sseText: new Element("span"),
  appRoot: new Element("main"),
};

let activeES = null;
class FakeEventSource {
  constructor(url) { this.url = url; this.handlers = {}; activeES = this; }
  addEventListener(type, fn) { (this.handlers[type] = this.handlers[type] || []).push(fn); }
  emit(type, obj) { for (const fn of (this.handlers[type] || [])) fn({ data: JSON.stringify(obj) }); }
  close() {}
}

const windowObj = {
  location: { pathname: "/", origin: "http://example.test:8765" },
  history: { pushState(_s, _t, url) { windowObj.location.pathname = url; } },
  listeners: {},
  addEventListener(ev, fn) { (this.listeners[ev] = this.listeners[ev] || []).push(fn); }
};

const documentObj = {
  title: "",
  body: new Element("body"),
  activeElement: null,
  createElement(tag) { return new Element(tag); },
  getElementById(id) {
    if (byId[id]) return byId[id];
    const stack = [byId.appRoot];
    while (stack.length > 0) {
      const cur = stack.pop();
      if (cur && cur.id === id) return cur;
      for (const ch of (cur && cur.children || [])) stack.push(ch);
    }
    return null;
  },
  querySelectorAll() { return []; },
  execCommand() {}
};
documentObj.body.removeChild = function() {};

function makeProj(id, overrides) {
  return Object.assign({
    project_id: id,
    title: "Project " + id,
    goal: "Goal " + id,
    current_stage: "Stage 1",
    developer_client: "Antigravity",
    reviewer_client: "",
    status: "active",
    phase: "developing",
    completed_by: null,
    approved_by_reviewer: false,
    completion_summary: "",
    done_items: [],
    remaining_items: ["Stage 1"],
    deferred_items: [],
    review_count: 0,
    active_room_id: null,
    state_version: 1,
    event_seq: 10,
    last_operator_msg_id: 0,
    latest_operator_message: null,
    cli_author_connected: false,
    cli_reviewer_connected: false,
    created_at: 100,
    updated_at: 100,
    completed_at: null,
    active_room: null,
    latest_room: null,
    reviews: [],
    operator_messages: []
  }, overrides || {});
}

function makeRoom(id, overrides) {
  return Object.assign({
    room_id: id,
    project_id: null,
    title: "Room " + id,
    subtask: "Subtask " + id,
    developer_client: "Antigravity",
    reviewer_client: "",
    ball: "reviewer",
    work_state: "handed_off",
    turn_count: 1,
    event_seq: 10,
    updated_at: 100,
    ball_updated_at: 100,
    latest_turn: {
      seq: 1, actor: "developer", client_name: "Antigravity", action: "review",
      ball_after: "reviewer", summary_primary: "Turn 1 in " + id, summary_next: "Next", created_at: 100
    },
    turns: [{
      seq: 1, actor: "developer", client_name: "Antigravity", action: "review",
      ball_after: "reviewer", summary_primary: "Turn 1 in " + id, summary_next: "Next", details: "FULL_DETAIL_" + id, created_at: 100
    }],
    operator_messages: []
  }, overrides || {});
}

const pPrejoin = makeProj("p-prejoin");
const rPrejoin = makeRoom("r-prejoin");
const pA = makeProj("p-a", { reviewer_client: "Codex" });
const pB = makeProj("p-b", {
  reviewer_client: "Codex",
  event_seq: 30,
  reviews: [makeRoom("p-b-r1", { project_id: "p-b", review_number: 1, reviewer_client: "Codex" })],
  active_room_id: "p-b-r1",
  active_room: makeRoom("p-b-r1", { project_id: "p-b", review_number: 1, reviewer_client: "Codex" }),
  phase: "in_review",
  review_count: 1
});
const rA = makeRoom("r-a", { reviewer_client: "Codex" });
const rB = makeRoom("r-b", { reviewer_client: "Codex", event_seq: 35 });
const pDefOnly = makeProj("p-def-only", {
  title: "Deferred Only Project",
  status: "completed",
  phase: "completed",
  completed_by: "developer",
  approved_by_reviewer: false,
  completion_summary: "Все задачи перенесены на следующий квартал",
  done_items: [],
  remaining_items: [],
  deferred_items: [{ item: "Миграция аналитики", reason: "Отложено до Q3" }],
  review_count: 0,
  reviews: []
});

// Server-side idempotency simulation: key = scope + ":" + request_id -> { target_role, text, id }
const serverStoredMsgs = new Map();
let nextMsgId = 1;
const postCalls = [];
let dropFirstResponseForScope = new Set(["p:p-prejoin", "r:r-prejoin"]);

// Deferred promises for P2 #4 cross-route race testing:
let resolvePostPA = null;
let resolveGetPB = null;
let resolvePostRA = null;
let resolveGetRB = null;
let pAGetMode = "ok";

let fetchHandler = async (url, opts) => {
  if (url === "/api/auth") {
    return { ok: true, status: 200, async json() { return { require_read_auth: false, authenticated: true }; } };
  }
  if (url === "/api/projects/p-prejoin") {
    return { ok: true, status: 200, async json() { return { project: pPrejoin }; } };
  }
  if (url === "/api/rooms/r-prejoin") {
    return { ok: true, status: 200, async json() { return { room: rPrejoin }; } };
  }
  if (url === "/api/projects/p-def-only") {
    return { ok: true, status: 200, async json() { return { project: pDefOnly }; } };
  }
  if (url === "/api/projects/p-a") {
    if (pAGetMode === "503") {
      return { ok: false, status: 503, async json() { return { error: "temporarily unavailable" }; } };
    }
    return { ok: true, status: 200, async json() { return { project: pA }; } };
  }
  if (url === "/api/projects/p-b") {
    if (resolveGetPB === "hold") {
      await new Promise((res) => { resolveGetPB = res; });
    }
    return { ok: true, status: 200, async json() { return { project: pB }; } };
  }
  if (url === "/api/rooms/r-a") {
    return { ok: true, status: 200, async json() { return { room: rA }; } };
  }
  if (url === "/api/rooms/r-b") {
    if (resolveGetRB === "hold") {
      await new Promise((res) => { resolveGetRB = res; });
    }
    return { ok: true, status: 200, async json() { return { room: rB }; } };
  }
  if (url === "/api/projects/p-a/messages") {
    if (resolvePostPA === "hold") {
      await new Promise((res) => { resolvePostPA = res; });
    }
    return {
      ok: false,
      status: 409,
      async json() { return { code: "project_closed", error: "project is already completed" }; }
    };
  }
  if (url === "/api/rooms/r-a/messages") {
    if (resolvePostRA === "hold") {
      await new Promise((res) => { resolvePostRA = res; });
    }
    return {
      ok: false,
      status: 409,
      async json() { return { code: "room_closed", error: "room is closed" }; }
    };
  }
  if (url === "/api/projects/p-prejoin/messages" || url === "/api/rooms/r-prejoin/messages") {
    const isProj = url.includes("/projects/");
    const scope = isProj ? "p:p-prejoin" : "r:r-prejoin";
    const body = JSON.parse(opts.body);
    postCalls.push({ scope, body });
    const storeKey = scope + ":" + body.request_id;
    let saved = serverStoredMsgs.get(storeKey);
    let replayed = false;
    if (saved) {
      if (saved.target_role !== body.target_role || saved.text !== body.text) {
        return {
          ok: false,
          status: 409,
          async json() { return { code: "idempotency_key_mismatch", error: "payload mismatch" }; }
        };
      }
      replayed = true;
    } else {
      saved = { id: nextMsgId++, target_role: body.target_role, text: body.text, kind: "operator", created_at: 110 };
      serverStoredMsgs.set(storeKey, saved);
    }
    if (dropFirstResponseForScope.has(scope)) {
      dropFirstResponseForScope.delete(scope);
      throw new Error("network response lost after server commit");
    }
    if (isProj) {
      const nextP = Object.assign({}, pPrejoin, {
        event_seq: pPrejoin.event_seq + 1,
        last_operator_msg_id: saved.id,
        operator_messages: [saved]
      });
      return { ok: true, status: 200, async json() { return { message: saved, project: nextP, replayed }; } };
    }
    const nextR = Object.assign({}, rPrejoin, {
      event_seq: rPrejoin.event_seq + 1,
      last_operator_msg_id: saved.id,
      operator_messages: [saved]
    });
    return { ok: true, status: 200, async json() { return { message: saved, room: nextR, replayed }; } };
  }
  throw new Error("unexpected fetch: " + url);
};

const sandbox = {
  window: windowObj,
  document: documentObj,
  navigator: { clipboard: { async writeText() {} } },
  EventSource: FakeEventSource,
  fetch: (url, opts) => fetchHandler(url, opts),
  setInterval: () => 1,
  setTimeout: () => 1,
  Date, Number, String, Boolean, Object, Array, Set, Map, Math, JSON, encodeURIComponent,
};

vm.createContext(sandbox);
vm.runInContext(uiCode, sandbox);

(async () => {
  await new Promise(r => setTimeout(r, 10));
  const pbSummary = Object.assign({}, pB, { reviews: undefined });
  const rbSummary = Object.assign({}, rB, { turns: undefined });
  activeES.emit("snapshot", {
    event_seq: 20,
    rooms: [rPrejoin, rA, rbSummary],
    projects: [pPrejoin, pA, pbSummary, pDefOnly]
  });

  // --- P1 #3 (Project `/p/p-prejoin`): retry unchanged `@Codex` draft after `Codex` joins reuses reqId & target_role ---
  windowObj.location.pathname = "/p/p-prejoin";
  windowObj.listeners.popstate[0]();
  await new Promise(r => setTimeout(r, 10));

  let ta = documentObj.getElementById("operatorMsgInput");
  ta.value = "@Codex проверь схему";
  ta.trigger("input");
  assert.strictEqual(documentObj.getElementById("composerTargetTag").textContent, "Адресат: обе модели");

  ta.trigger("keydown", { metaKey: true, key: "Enter" });
  await new Promise(r => setTimeout(r, 10));
  assert.strictEqual(postCalls.length, 1);
  assert.strictEqual(postCalls[0].body.target_role, "both");
  const projReq1 = postCalls[0].body.request_id;

  // Reviewer `Codex` joins via SSE before user clicks retry!
  pPrejoin.reviewer_client = "Codex";
  pPrejoin.event_seq = 12;
  activeES.emit("room_update", { event_seq: 12, project: pPrejoin });
  await new Promise(r => setTimeout(r, 10));

  // Unchanged pending draft keeps original targetRole ("both") and request_id -> replays without duplicate!
  assert.strictEqual(documentObj.getElementById("composerTargetTag").textContent, "Адресат: обе модели");
  ta = documentObj.getElementById("operatorMsgInput");
  ta.trigger("keydown", { metaKey: true, key: "Enter" });
  await new Promise(r => setTimeout(r, 10));
  assert.strictEqual(postCalls.length, 2);
  assert.strictEqual(postCalls[1].body.request_id, projReq1);
  assert.strictEqual(postCalls[1].body.target_role, "both");

  // New text after Codex joined infers `reviewer` and mints a fresh request_id!
  ta = documentObj.getElementById("operatorMsgInput");
  ta.value = "@Codex второй вопрос";
  ta.trigger("input");
  assert.strictEqual(documentObj.getElementById("composerTargetTag").textContent, "Адресат: Ревьюер (Codex)");
  ta.trigger("keydown", { metaKey: true, key: "Enter" });
  await new Promise(r => setTimeout(r, 10));
  assert.strictEqual(postCalls.length, 3);
  assert.notStrictEqual(postCalls[2].body.request_id, projReq1);
  assert.strictEqual(postCalls[2].body.target_role, "reviewer");

  // --- P1 #3 (Standalone room `/r/r-prejoin`): same pre-join retry guarantee ---
  windowObj.location.pathname = "/r/r-prejoin";
  windowObj.listeners.popstate[0]();
  await new Promise(r => setTimeout(r, 10));

  ta = documentObj.getElementById("operatorMsgInput");
  ta.value = "@Codex проверь комнату";
  ta.trigger("input");
  ta.trigger("keydown", { metaKey: true, key: "Enter" });
  await new Promise(r => setTimeout(r, 10));
  const roomReq1 = postCalls[3].body.request_id;
  assert.strictEqual(postCalls[3].body.target_role, "both");

  rPrejoin.reviewer_client = "Codex";
  rPrejoin.event_seq = 14;
  activeES.emit("room_update", { event_seq: 14, room: rPrejoin });
  await new Promise(r => setTimeout(r, 10));

  ta = documentObj.getElementById("operatorMsgInput");
  ta.trigger("keydown", { metaKey: true, key: "Enter" });
  await new Promise(r => setTimeout(r, 10));
  assert.strictEqual(postCalls[4].body.request_id, roomReq1);
  assert.strictEqual(postCalls[4].body.target_role, "both");
  // Exactly 3 distinct messages stored on server across all 5 POSTs (2 project + 1 room):
  assert.strictEqual(serverStoredMsgs.size, 3);

  // --- P2 #4 Part A: Late `409 project_closed` on `/p/p-a` after navigating to `/p/p-b` never drops `GET /api/projects/p-b` ---
  windowObj.location.pathname = "/p/p-a";
  windowObj.listeners.popstate[0]();
  await new Promise(r => setTimeout(r, 10));

  resolvePostPA = "hold";
  ta = documentObj.getElementById("operatorMsgInput");
  ta.value = "Черновик в проект A";
  ta.trigger("input");
  ta.trigger("keydown", { metaKey: true, key: "Enter" });
  await new Promise(r => setTimeout(r, 5));

  // Navigate to `/p/p-b` while POST to `p-a` is still in flight; hold `GET /api/projects/p-b`.
  resolveGetPB = "hold";
  windowObj.location.pathname = "/p/p-b";
  windowObj.listeners.popstate[0]();
  await new Promise(r => setTimeout(r, 5));

  // Let `POST /api/projects/p-a/messages` return 409 FIRST, then resolve `GET /api/projects/p-b`.
  resolvePostPA();
  await new Promise(r => setTimeout(r, 10));
  resolveGetPB();
  await new Promise(r => setTimeout(r, 15));

  // Full details (`FULL_DETAIL_p-b-r1`) from `GET /api/projects/p-b` MUST be rendered (not dropped by counter bump!).
  assert(byId.appRoot.textContent.includes("FULL_DETAIL_p-b-r1"), "GET /api/projects/p-b must not be dropped by p-a 409");

  // Same cross-room check (`/r/r-a` -> `/r/r-b`):
  windowObj.location.pathname = "/r/r-a";
  windowObj.listeners.popstate[0]();
  await new Promise(r => setTimeout(r, 10));
  resolvePostRA = "hold";
  ta = documentObj.getElementById("operatorMsgInput");
  ta.value = "Черновик в комнату A";
  ta.trigger("input");
  ta.trigger("keydown", { metaKey: true, key: "Enter" });
  await new Promise(r => setTimeout(r, 5));

  resolveGetRB = "hold";
  windowObj.location.pathname = "/r/r-b";
  windowObj.listeners.popstate[0]();
  await new Promise(r => setTimeout(r, 5));
  resolvePostRA();
  await new Promise(r => setTimeout(r, 10));
  resolveGetRB();
  await new Promise(r => setTimeout(r, 15));
  assert(byId.appRoot.textContent.includes("FULL_DETAIL_r-b"), "GET /api/rooms/r-b must not be dropped by r-a 409");

  // --- P2 #4 Part B: `409 project_closed` + `503` on reload shows neutral "Проект завершён" (NOT false author-close!) ---
  pAGetMode = "503";
  windowObj.location.pathname = "/p/p-a";
  windowObj.listeners.popstate[0]();
  await new Promise(r => setTimeout(r, 15));
  const pAText = byId.appRoot.textContent;
  assert(pAText.includes("Проект завершён"), "neutral closed banner must appear when completed_by is unknown");
  assert(!pAText.includes("Проект закрыт автором"), "must NOT falsely accuse author when reload returned 503");
  const roPA = documentObj.getElementById("operatorMsgInput");
  assert(roPA && roPA.readOnly === true && roPA.value === "Черновик в проект A", "unsent draft preserved on p-a");

  // --- P2 #5: Completed project before Review #1 with all tasks deferred shows consistent copy ---
  windowObj.location.pathname = "/";
  windowObj.listeners.popstate[0]();
  await new Promise(r => setTimeout(r, 10));
  documentObj.getElementById("filterAllBtn").click();
  const overviewAllText = byId.appRoot.textContent;
  assert(!overviewAllText.includes("Все пункты карты проекта выполнены"), "deferred-only project must not claim all items completed on overview");

  windowObj.location.pathname = "/p/p-def-only";
  windowObj.listeners.popstate[0]();
  await new Promise(r => setTimeout(r, 10));
  const defOnlyText = byId.appRoot.textContent;
  assert(defOnlyText.includes("Проект завершён до открытия первого ревью."), "closed-before-review message shown");
  assert(defOnlyText.includes("Миграция аналитики · Причина: Отложено до Q3"), "deferred item and reason shown");
  assert(!defOnlyText.includes("Все запланированные пункты выполнены"), "must not claim all items completed");
  assert(!defOnlyText.includes("автор ведёт разработку"), "must not say author is developing on completed project");
  assert(!defOnlyText.includes("готова для передачи ревьюеру"), "must not invite sharing link on completed project");
})().catch(err => {
  console.error(err);
  process.exit(1);
});
"""
        with tempfile.TemporaryDirectory() as tmp:
            ui_path = Path(tmp) / "ui.js"
            harness_path = Path(tmp) / "harness_turn6.js"
            ui_path.write_text(ui_js, encoding="utf-8")
            harness_path.write_text(harness_js, encoding="utf-8")
            proc = subprocess.run(
                [node_bin, str(harness_path), str(ui_path)],
                capture_output=True,
                text=True,
                check=False,
            )
            self.assertEqual(
                proc.returncode,
                0,
                f"Node Turn 6 UI test failed:\nSTDOUT:\n{proc.stdout}\nSTDERR:\n{proc.stderr}",
            )

    def test_standalone_room_cli_preserves_all_turn_details_while_project_cli_compacts_history(
        self,
    ) -> None:
        """Turn 8 P2 #1: standalone `/r/<id>` CLI responses keep all `turns[i].details`, while project rooms stay compact."""
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            harness = SwappableServerHarness(tmp_path / "t8_p2_1.sqlite3")
            state_dir = tmp_path / "cli"
            c = harness.client()
            try:
                c.create_room(
                    title="Standalone 3-Turn Room",
                    room_id="r-stand3",
                    developer_client="Antigravity",
                    initial_turn={
                        "action": "review",
                        "summary_primary": "S1",
                        "summary_next": "N1",
                        "details": "STAND_TURN_1_DETAILS",
                    },
                )
                c.send_turn(
                    "r-stand3",
                    "reviewer",
                    1,
                    "S2",
                    "N2",
                    details="STAND_TURN_2_DETAILS",
                    action="return",
                )
                c.send_turn(
                    "r-stand3",
                    "author",
                    2,
                    "S3",
                    "N3",
                    details="STAND_TURN_3_DETAILS",
                    action="review",
                )
                room_url = "http://127.0.0.1:8765/r/r-stand3"
                expected_details = [
                    "STAND_TURN_1_DETAILS",
                    "STAND_TURN_2_DETAILS",
                    "STAND_TURN_3_DETAILS",
                ]

                rc_j, docs_j = self._run_cli(
                    harness,
                    state_dir,
                    ["join", room_url, "--client", "Codex", "--role", "reviewer", "--no-claim", "--listen"],
                )
                self.assertEqual(rc_j, 0)
                self.assertEqual(
                    [t["details"] for t in docs_j[0]["room"]["turns"]],
                    expected_details,
                )

                rc_l, docs_l = self._run_cli(
                    harness,
                    state_dir,
                    ["listen", "--room", room_url, "--role", "reviewer", "--no-claim"],
                )
                self.assertEqual(rc_l, 0)
                self.assertEqual(
                    [t["details"] for t in docs_l[0]["room"]["turns"]],
                    expected_details,
                )

                rc_p, docs_p = self._run_cli(
                    harness,
                    state_dir,
                    ["progress"],
                    payload={
                        "room": room_url,
                        "role": "reviewer",
                        "expected_seq": 3,
                        "subtask": "Checking standalone 3-turn history",
                    },
                )
                self.assertEqual(rc_p, 0)
                self.assertEqual(
                    [t["details"] for t in docs_p[0]["room"]["turns"]],
                    expected_details,
                )
            finally:
                harness.close()

    def test_author_timeout_resume_hint_binds_timed_out_review_room_while_reviewer_hint_stays_project_wide(
        self,
    ) -> None:
        """Turn 8 P2 #2: author timeout `resume_listen_hint` includes `--room-id <r1>` even without explicit `--room-id`."""
        import shlex

        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            now = [100_000.0]
            harness = SwappableServerHarness(
                tmp_path / "t8_p2_2.sqlite3",
                clock=lambda: now[0],
                opponent_timeout_sec=14400.0,
                pickup_timeout_sec=900.0,
            )
            state_dir = tmp_path / "cli"
            c = harness.client()
            try:
                c.create_project(
                    title="Resume Hint Project",
                    goal="Ensure author resume_listen_hint stays bound to r1 while reviewer listens to project",
                    remaining_items=["Part 1", "Part 2"],
                    project_id="p-hint",
                    room_id="p-hint-r1",
                    reviewer_client="Codex",
                    initial_turn={
                        "action": "review",
                        "summary_primary": "R1 ready",
                        "summary_next": "Part 2",
                    },
                )
                proj_url = "http://127.0.0.1:8765/p/p-hint"

                # Fire 15m `pickup_timeout` on `p-hint-r1`:
                now[0] += 901.0

                # 1. `listen --room /p/p-hint --role author` (WITHOUT `--room-id`) must include `--room-id p-hint-r1`!
                rc_la, docs_la = self._run_cli(
                    harness,
                    state_dir,
                    ["listen", "--room", proj_url, "--role", "author"],
                )
                self.assertEqual(rc_la, 0)
                self.assertEqual(docs_la[0]["event"], "opponent_timeout")
                hint_listen = docs_la[0]["resume_listen_hint"]
                self.assertIn("--room-id p-hint-r1", hint_listen)

                # 2. `join /p/p-hint --role author --listen` must ALSO include `--room-id p-hint-r1`!
                rc_ja, docs_ja = self._run_cli(
                    harness,
                    state_dir,
                    ["join", proj_url, "--client", "Antigravity", "--role", "author", "--listen"],
                )
                self.assertEqual(rc_ja, 0)
                self.assertEqual(docs_ja[-1]["event"], "opponent_timeout")
                self.assertIn("--room-id p-hint-r1", docs_ja[-1]["resume_listen_hint"])

                # 3. Close `p-hint-r1`, open `p-hint-r2`, and return `p-hint-r2` to `author` (`handed_off`).
                c.send_turn("p-hint-r1", "reviewer", 1, "R1 approved", "Proceed", action="done")
                c.start_project_review(
                    "p-hint",
                    room_id="p-hint-r2",
                    expected_state_version=2,
                    done_items=["Part 1", "Part 2"],
                    remaining_items=[],
                    summary_primary="R2 ready",
                    summary_next="Check",
                )
                c.send_turn("p-hint-r2", "reviewer", 1, "R2 remarks", "Fix", action="return")
                self.assertEqual(c.get_room("p-hint-r2")["work_state"], "handed_off")

                # Execute the exact `resume_listen_hint` printed earlier -> returns `p-hint-r1` (`done`)
                # and leaves `p-hint-r2` untouched (`handed_off`, NOT `in_progress`)!
                hint_argv = shlex.split(hint_listen)[1:]  # strip leading `bin/xreview`
                rc_res, docs_res = self._run_cli(harness, state_dir, hint_argv)
                self.assertEqual(rc_res, 0)
                self.assertEqual(docs_res[0]["event"], "ball_ready")
                self.assertEqual(docs_res[0]["room"]["room_id"], "p-hint-r1")
                self.assertEqual(docs_res[0]["room"]["ball"], "done")
                self.assertEqual(c.get_room("p-hint-r2")["work_state"], "handed_off")

                # 4. When `p-hint-r2` times out on `author`, `reviewer`'s `resume_listen_hint` stays project-wide (no `--room-id`).
                now[0] += 14401.0
                rc_lr, docs_lr = self._run_cli(
                    harness,
                    state_dir,
                    ["listen", "--room", proj_url, "--role", "reviewer", "--no-claim"],
                )
                self.assertEqual(rc_lr, 0)
                self.assertEqual(docs_lr[0]["event"], "opponent_timeout")
                self.assertNotIn("--room-id", docs_lr[0]["resume_listen_hint"])
                self.assertIn("--no-claim", docs_lr[0]["resume_listen_hint"])
            finally:
                harness.close()

    def test_dual_pickup_and_opponent_timeouts_keep_consistent_kind_id_and_text_after_no_claim_progress_and_operator_message(
        self,
    ) -> None:
        """Turn 8 P2 #3: after 15m pickup_timeout #1 and 4h opponent_timeout #2, `progress --no-claim` keeps #1 ID & text."""
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            now = [200_000.0]
            harness = SwappableServerHarness(
                tmp_path / "t8_p2_3.sqlite3",
                clock=lambda: now[0],
                opponent_timeout_sec=14400.0,
                pickup_timeout_sec=900.0,
            )
            state_dir = tmp_path / "cli"
            c = harness.client()
            try:
                c.create_project(
                    title="Dual Timeout Consistency Project",
                    goal="Preserve pickup_timeout ID and message text across 4h timeout, no-claim progress, and operator message",
                    remaining_items=["Task 1"],
                    project_id="p-dual",
                    room_id="p-dual-r1",
                    reviewer_client="Codex",
                    initial_turn={
                        "action": "review",
                        "summary_primary": "Handed off",
                        "summary_next": "Review",
                    },
                )
                proj_url = "http://127.0.0.1:8765/p/p-dual"

                # 1. After 15 minutes, `pickup_timeout` #1 fires:
                now[0] += 900.0
                fired_1 = harness.store.check_expired_opponent_timeouts()
                self.assertEqual(len(fired_1), 1)
                self.assertEqual(fired_1[0]["timeout_kind"], "pickup_timeout")
                pickup_msg_id = fired_1[0]["timeout_message_id"]
                self.assertIsNotNone(pickup_msg_id)

                # 2. After 4 hours (still `handed_off`), `opponent_timeout` #2 fires:
                now[0] += 13_500.0
                fired_2 = harness.store.check_expired_opponent_timeouts()
                self.assertEqual(len(fired_2), 1)
                self.assertEqual(fired_2[0]["timeout_kind"], "opponent_timeout")
                opp_msg_id = fired_2[0]["timeout_message_id"]
                self.assertGreater(opp_msg_id, pickup_msg_id)

                # 3. Reviewer calls `progress` with `claim=False` and a new subtask (clears 4h silence, keeps 15m unclaimed!):
                now[0] += 10.0
                c.update_progress(
                    "p-dual-r1",
                    actor="reviewer",
                    expected_turn_seq=1,
                    claim=False,
                    subtask="Updated subtask without claiming turn",
                )
                r_after_noclaim = c.get_room("p-dual-r1")
                self.assertTrue(r_after_noclaim["opponent_timed_out"])
                self.assertEqual(r_after_noclaim["timeout_kind"], "pickup_timeout")
                self.assertEqual(r_after_noclaim["timeout_message_id"], pickup_msg_id)
                self.assertIn("progress", r_after_noclaim["timeout_message"])
                self.assertNotIn("4 ч", r_after_noclaim["timeout_message"])

                # `listen` prints `pickup_timeout` #1 (15m text and `pickup_msg_id`, NOT 4h text #2!):
                rc_l1, docs_l1 = self._run_cli(
                    harness,
                    state_dir,
                    ["listen", "--room", proj_url, "--role", "author"],
                )
                self.assertEqual(rc_l1, 0)
                self.assertEqual(docs_l1[0]["event"], "opponent_timeout")
                self.assertEqual(docs_l1[0]["timeout_kind"], "pickup_timeout")
                self.assertEqual(docs_l1[0]["timeout_message_id"], pickup_msg_id)
                self.assertIn("progress", docs_l1[0]["message"])
                self.assertNotIn("4 ч", docs_l1[0]["message"])

                # 4. Human operator posts message #3 -> `listen` STILL reports `pickup_timeout` #1 (never skips warning!):
                op3 = c.send_project_operator_message("p-dual", text="Оператор: проверь окно Codex")
                self.assertGreater(op3["message"]["id"], opp_msg_id)
                rc_l2, docs_l2 = self._run_cli(
                    harness,
                    state_dir,
                    ["listen", "--room", proj_url, "--role", "author"],
                )
                self.assertEqual(rc_l2, 0)
                self.assertEqual(docs_l2[0]["event"], "opponent_timeout")
                self.assertEqual(docs_l2[0]["timeout_kind"], "pickup_timeout")
                self.assertEqual(docs_l2[0]["timeout_message_id"], pickup_msg_id)
                self.assertIn("progress", docs_l2[0]["message"])

                # 5. Claiming via `progress` (`claim=True`) clears the active warning completely.
                claimed = c.update_progress(
                    "p-dual-r1",
                    actor="reviewer",
                    expected_turn_seq=1,
                    claim=True,
                    subtask="Claimed work",
                )
                self.assertFalse(claimed["room"]["opponent_timed_out"])
                self.assertIsNone(claimed["room"]["timeout_kind"])
                self.assertIsNone(claimed["room"]["timeout_message_id"])
            finally:
                harness.close()

    def test_sse_reconnect_after_server_restart_without_new_events_syncs_cleared_cli_presence(
        self,
    ) -> None:
        """Turn 8 P2 #4 (server): reconnecting SSE with `Last-Event-ID` after abrupt restart emits `presence_sync`."""
        with tempfile.TemporaryDirectory() as tmp:
            harness = SwappableServerHarness(
                Path(tmp) / "t8_p2_4.sqlite3",
                sse_keepalive_sec=0.2,
            )
            c = harness.client()
            try:
                c.create_project(
                    title="Restart Presence Sync",
                    goal="Clear stale cli_reviewer_connected on browser Last-Event-ID reconnect with zero new DB events",
                    remaining_items=["Task 1"],
                    project_id="p-rst",
                    reviewer_client="Codex",
                )

                stop_cli = threading.Event()
                cli_connected = threading.Event()

                def _hold_cli() -> None:
                    try:
                        with harness.client().stream_events(
                            project_id="p-rst",
                            role="reviewer",
                            client_kind="cli",
                            read_timeout=2.0,
                        ) as evs:
                            _ = next(evs)
                            cli_connected.set()
                            for _ in evs:
                                if stop_cli.is_set():
                                    break
                    except Exception:
                        pass

                t_cli = threading.Thread(target=_hold_cli, daemon=True)
                t_cli.start()
                self.assertTrue(cli_connected.wait(timeout=2.0))

                p_before = c.get_project("p-rst")
                self.assertTrue(p_before["cli_reviewer_connected"])
                last_seq = p_before["event_seq"]
                ver_before = p_before["state_version"]

                # Abrupt server restart (`store.close()` prevents `_unregister` from writing a final `cli_presence` row!):
                harness.restart()
                stop_cli.set()
                t_cli.join(timeout=2.0)

                # Verify zero new rows were written into `room_events` (`event_seq` is still `last_seq`):
                p_after = c.get_project("p-rst")
                self.assertFalse(p_after["cli_reviewer_connected"])
                self.assertEqual(p_after["event_seq"], last_seq)
                self.assertEqual(p_after["state_version"], ver_before)

                # Browser `/api/events` reconnecting with `Last-Event-ID: last_seq` immediately receives `presence_sync`!
                with c.stream_events(
                    after_seq=last_seq,
                    read_timeout=1.5,
                    deadline=time.monotonic() + 1.5,
                ) as global_evs:
                    sync_ev = next(global_evs)
                    self.assertEqual(sync_ev.event, "presence_sync")
                    self.assertEqual(
                        sync_ev.data["projects"],
                        [
                            {
                                "project_id": "p-rst",
                                "cli_author_connected": False,
                                "cli_reviewer_connected": False,
                            }
                        ],
                    )

                # Per-project `/api/projects/p-rst/events` reconnect also emits `presence_sync`:
                with c.stream_events(
                    project_id="p-rst",
                    after_seq=last_seq,
                    read_timeout=1.5,
                    deadline=time.monotonic() + 1.5,
                ) as proj_evs:
                    psync_ev = next(proj_evs)
                    self.assertEqual(psync_ev.event, "presence_sync")
                    self.assertFalse(psync_ev.data["projects"][0]["cli_reviewer_connected"])
            finally:
                harness.close()

    def test_dashboard_ui_presence_sync_after_reconnect_and_archive_tab_historical_recipient_names(
        self,
    ) -> None:
        """Turn 8 P2 #4 & #5 (UI): `presence_sync` updates indicator without losing draft, and archive tab uses `selRoom` names."""
        node_bin = shutil.which("node")
        if node_bin is None:
            self.skipTest("node is not installed")

        script_start = DASHBOARD_HTML.index("<script>") + len("<script>")
        script_end = DASHBOARD_HTML.rindex("</script>")
        ui_js = DASHBOARD_HTML[script_start:script_end]

        harness_js = r"""
const fs = require("fs");
const vm = require("vm");
const assert = require("assert");

const uiCode = fs.readFileSync(process.argv[2], "utf8");

class Element {
  constructor(tag) {
    this.tagName = tag.toUpperCase();
    this.className = "";
    this._text = "";
    this.children = [];
    this.dataset = {};
    this.style = {};
    this.listeners = {};
    this.open = false;
    this.value = "";
    this.id = "";
    this.disabled = false;
    this.readOnly = false;
    this.selectionStart = 0;
    this.selectionEnd = 0;
    const self = this;
    this.classList = {
      add(c) {
        const parts = new Set(self.className.split(/\s+/).filter(Boolean));
        parts.add(c);
        self.className = Array.from(parts).join(" ");
      },
      remove(c) {
        self.className = self.className.split(/\s+/).filter(x => x && x !== c).join(" ");
      }
    };
  }
  set textContent(v) { this._text = String(v ?? ""); this.children = []; }
  get textContent() {
    if (this.children.length === 0) return this._text;
    return this._text + this.children.map(c => c.textContent).join(" ");
  }
  append(...nodes) { for (const n of nodes) this.children.push(n); }
  appendChild(n) { this.children.push(n); return n; }
  replaceChildren(...nodes) { this.children = [...nodes]; this._text = ""; }
  addEventListener(ev, fn) { (this.listeners[ev] = this.listeners[ev] || []).push(fn); }
  trigger(ev, payload) {
    for (const fn of (this.listeners[ev] || [])) fn(Object.assign({ preventDefault() {} }, payload || {}));
  }
  click() { this.trigger("click"); }
  focus() { documentObj.activeElement = this; }
  setSelectionRange(s, e) { this.selectionStart = s; this.selectionEnd = e; }
  select() {}
}

const byId = {
  homeBtn: new Element("button"),
  topCountTag: new Element("span"),
  topRoomRoles: new Element("span"),
  ssePill: new Element("span"),
  sseText: new Element("span"),
  appRoot: new Element("main"),
};

let activeES = null;
class FakeEventSource {
  constructor(url) { this.url = url; this.handlers = {}; activeES = this; }
  addEventListener(type, fn) { (this.handlers[type] = this.handlers[type] || []).push(fn); }
  emit(type, obj) { for (const fn of (this.handlers[type] || [])) fn({ data: JSON.stringify(obj) }); }
  close() {}
}

const windowObj = {
  location: { pathname: "/", origin: "http://example.test:8765" },
  history: { pushState(_s, _t, url) { windowObj.location.pathname = url; } },
  listeners: {},
  addEventListener(ev, fn) { (this.listeners[ev] = this.listeners[ev] || []).push(fn); }
};

const documentObj = {
  title: "",
  body: new Element("body"),
  activeElement: null,
  createElement(tag) { return new Element(tag); },
  getElementById(id) {
    if (byId[id]) return byId[id];
    const stack = [byId.appRoot];
    while (stack.length > 0) {
      const cur = stack.pop();
      if (cur && cur.id === id) return cur;
      for (const ch of (cur && cur.children || [])) stack.push(ch);
    }
    return null;
  },
  querySelectorAll() { return []; },
  execCommand() {}
};
documentObj.body.removeChild = function() {};

const archRev1 = {
  room_id: "p8-r1",
  project_id: "p-ui8",
  review_number: 1,
  is_final_review: false,
  title: "Project 8 · Ревью № 1",
  subtask: "Этап 1",
  developer_client: "OldAuthor",
  reviewer_client: "OldName",
  ball: "done",
  work_state: "done",
  turn_count: 2,
  event_seq: 10,
  updated_at: 100,
  ball_updated_at: 100,
  latest_turn: {
    seq: 2, actor: "reviewer", client_name: "OldName", action: "done",
    ball_after: "done", summary_primary: "Одобрено OldName", summary_next: "К этапу 2", created_at: 100
  },
  turns: [
    {
      seq: 1, actor: "developer", client_name: "OldAuthor", action: "review",
      ball_after: "reviewer", summary_primary: "Шаг 1", summary_next: "Шаг 2", details: "D1", created_at: 90
    },
    {
      seq: 2, actor: "reviewer", client_name: "OldName", action: "done",
      ball_after: "done", summary_primary: "Одобрено OldName", summary_next: "К этапу 2", details: "D2", created_at: 100
    }
  ],
  operator_messages: [
    {
      id: 11,
      room_id: "p8-r1",
      project_id: "p-ui8",
      after_turn_seq: 1,
      after_review_number: 1,
      author_name: "Оператор",
      target_role: "reviewer",
      kind: "operator",
      text: "@OldName проверь схему индексов",
      created_at: 95
    }
  ]
};

const proj8 = {
  project_id: "p-ui8",
  title: "Project 8",
  goal: "Проверить presence_sync и исторические имена в архиве",
  current_stage: "Этап 2",
  developer_client: "Antigravity",
  reviewer_client: "NewName",
  status: "active",
  phase: "developing",
  completed_by: null,
  approved_by_reviewer: false,
  completion_summary: "",
  done_items: ["Этап 1"],
  remaining_items: ["Этап 2"],
  deferred_items: [],
  review_count: 1,
  active_room_id: null,
  state_version: 3,
  event_seq: 20,
  last_operator_msg_id: 11,
  latest_operator_message: archRev1.operator_messages[0],
  cli_author_connected: false,
  cli_reviewer_connected: true,
  created_at: 80,
  updated_at: 120,
  completed_at: null,
  active_room: null,
  latest_room: archRev1,
  reviews: [archRev1],
  operator_messages: archRev1.operator_messages
};

let fetchHandler = async (url) => {
  if (url === "/api/auth") {
    return { ok: true, status: 200, async json() { return { require_read_auth: false, authenticated: true }; } };
  }
  if (url === "/api/projects/p-ui8") {
    return { ok: true, status: 200, async json() { return { project: proj8 }; } };
  }
  throw new Error("unexpected fetch: " + url);
};

const sandbox = {
  window: windowObj,
  document: documentObj,
  navigator: { clipboard: { async writeText() {} } },
  EventSource: FakeEventSource,
  fetch: (url, opts) => fetchHandler(url, opts),
  setInterval: () => 1,
  setTimeout: () => 1,
  Date, Number, String, Boolean, Object, Array, Set, Map, Math, JSON, encodeURIComponent,
};

vm.createContext(sandbox);
vm.runInContext(uiCode, sandbox);

(async () => {
  await new Promise(r => setTimeout(r, 10));
  activeES.emit("snapshot", { event_seq: 20, rooms: [archRev1], projects: [proj8] });

  windowObj.location.pathname = "/p/p-ui8";
  windowObj.listeners.popstate[0]();
  await new Promise(r => setTimeout(r, 10));

  // 1. Before restart: CLI SSE indicator is shown, and archive #1 displays historical `OldName` (NOT `NewName`!)
  assert(byId.topRoomRoles.textContent.includes("NewName"), "top bar shows active project reviewer NewName");
  assert(byId.topRoomRoles.textContent.includes("SSE"), "top bar shows CLI SSE badge before restart");
  assert(byId.appRoot.textContent.includes("Открыто SSE-соединение CLI (NewName)"), "banner shows live CLI SSE hint");
  assert(byId.appRoot.textContent.includes("Оператор → Ревьюеру (OldName)"), "archive #1 message must show historical OldName");
  assert(!byId.appRoot.textContent.includes("Оператор → Ревьюеру (NewName)"), "archive #1 message must NOT rewrite to NewName");

  // Type an unsent draft directed to `@NewName` in the active project composer:
  let ta = documentObj.getElementById("operatorMsgInput");
  ta.value = "@NewName черновик переживает presence_sync";
  ta.trigger("input");
  assert.strictEqual(
    documentObj.getElementById("composerTargetTag").textContent,
    "Адресат: Ревьюер (NewName)",
    "active composer targets current project reviewer NewName"
  );

  // 2. Server restarted without new DB events; reconnect delivers `presence_sync` with `cli_reviewer_connected: false`:
  activeES.emit("presence_sync", {
    projects: [{ project_id: "p-ui8", cli_author_connected: false, cli_reviewer_connected: false }]
  });
  await new Promise(r => setTimeout(r, 5));

  assert(!byId.topRoomRoles.textContent.includes("SSE"), "stale SSE badge cleared after presence_sync");
  assert(byId.appRoot.textContent.includes("Пауза на разработку без тайм-аута"), "banner switches to offline dev hint");
  assert(byId.appRoot.textContent.includes("версия v3"), "roadmap state_version unchanged");
  ta = documentObj.getElementById("operatorMsgInput");
  assert.strictEqual(ta.value, "@NewName черновик переживает presence_sync", "unsent draft preserved intact");
  // 3. P3 #1: Archived review closed with empty `reviewer_client: ""` before `NewName` joined
  //    must show generic role `"Ревьюер"`, NOT `NewName`!
  const archEmptyRev = Object.assign({}, archRev1, {
    room_id: "p8-r0",
    review_number: 1,
    reviewer_client: "",
    operator_messages: [
      {
        id: 12,
        room_id: "p8-r0",
        project_id: "p-ui8",
        after_turn_seq: 1,
        after_review_number: 1,
        author_name: "Оператор",
        target_role: "reviewer",
        kind: "operator",
        text: "@reviewer замечание до подключения ревьюера",
        created_at: 96
      }
    ]
  });
  const activeRev2 = Object.assign({}, archRev1, {
    room_id: "p8-r2",
    review_number: 2,
    ball: "reviewer",
    work_state: "handed_off",
    reviewer_client: "NewName",
    operator_messages: []
  });
  Object.assign(proj8, {
    review_count: 2,
    active_room_id: "p8-r2",
    active_room: activeRev2,
    latest_room: activeRev2,
    reviews: [activeRev2, archEmptyRev],
    event_seq: 25
  });
  activeES.emit("room_update", { event_seq: 25, project: proj8 });
  await new Promise(r => setTimeout(r, 10));
  documentObj.getElementById("reviewTab_1").click();
  const emptyArchText = byId.appRoot.textContent;
  assert(emptyArchText.includes("Оператор → Ревьюеру (Ревьюер)"), "empty archive reviewer_client must render generic role");
  assert(!emptyArchText.includes("Оператор → Ревьюеру (NewName)"), "empty archive reviewer_client must NOT inherit later NewName");
})().catch(err => {
  console.error(err);
  process.exit(1);
});
"""
        with tempfile.TemporaryDirectory() as tmp:
            ui_path = Path(tmp) / "ui.js"
            harness_path = Path(tmp) / "harness_turn8.js"
            ui_path.write_text(ui_js, encoding="utf-8")
            harness_path.write_text(harness_js, encoding="utf-8")
            proc = subprocess.run(
                [node_bin, str(harness_path), str(ui_path)],
                capture_output=True,
                text=True,
                check=False,
            )
            self.assertEqual(
                proc.returncode,
                0,
                f"Node Turn 8 UI test failed:\nSTDOUT:\n{proc.stdout}\nSTDERR:\n{proc.stderr}",
            )

    def test_sse_reconnect_presence_sync_never_overwrites_cli_connect_or_disconnect_occurring_after_retry_frame(
        self,
    ) -> None:
        """Turn 10 P2: CLI connect or disconnect right after SSE `retry:` frame stays consistent across `room_update`, `presence_sync`, and subsequent updates."""
        from xreview.client import parse_sse_frames
        from xreview.server import SseStreamResponse

        def _parse_single_chunk(raw_chunk: bytes) -> Any:
            lines = iter(raw_chunk.splitlines(keepends=True))
            return next(parse_sse_frames(lines))

        with tempfile.TemporaryDirectory() as tmp:
            harness = SwappableServerHarness(
                Path(tmp) / "t10_race.sqlite3",
                sse_keepalive_sec=0.2,
            )
            c = harness.client()
            try:
                c.create_project(
                    title="Post-Retry Presence Race",
                    goal="Prevent pre-retry presence snapshot from clobbering fresh cli_presence events",
                    remaining_items=["Stage 1"],
                    project_id="p-r10",
                    reviewer_client="Codex",
                )

                for sse_path in ("/api/events", "/api/projects/p-r10/events"):
                    # --- Direction 1: CLI offline before `retry:`, connects right after `retry:` ---
                    seq0 = c.get_project("p-r10")["event_seq"]
                    self.assertFalse(c.get_project("p-r10")["cli_reviewer_connected"])

                    sse_res1 = harness.app.dispatch(
                        "GET",
                        sse_path,
                        headers={"Last-Event-ID": str(seq0)},
                    )
                    self.assertIsInstance(sse_res1, SseStreamResponse)
                    assert isinstance(sse_res1, SseStreamResponse)
                    try:
                        chunks1 = iter(sse_res1.chunks)
                        self.assertEqual(next(chunks1), b"retry: 2000\n\n")

                        # Right after `retry:` (before `events_since_or_reset` runs), connect CLI reviewer!
                        dl1 = time.monotonic() + 2.0
                        with harness.client().stream_events(
                            project_id="p-r10",
                            role="reviewer",
                            client_kind="cli",
                            read_timeout=1.5,
                            deadline=dl1,
                        ) as cli_evs:
                            _ = next(cli_evs)
                            ev_upd_on = _parse_single_chunk(next(chunks1))
                            self.assertEqual(ev_upd_on.event, "room_update")
                            self.assertTrue(ev_upd_on.data["project"]["cli_reviewer_connected"])

                            ev_sync_on = _parse_single_chunk(next(chunks1))
                            self.assertEqual(ev_sync_on.event, "presence_sync")
                            self.assertTrue(
                                ev_sync_on.data["projects"][0]["cli_reviewer_connected"],
                                f"presence_sync on {sse_path} must NOT clobber post-retry CLI connect with False",
                            )

                        # Exiting `cli_evs` disconnects CLI -> cursor must still deliver follow-up `False`!
                        ev_follow_off = _parse_single_chunk(next(chunks1))
                        self.assertEqual(ev_follow_off.event, "room_update")
                        self.assertFalse(ev_follow_off.data["project"]["cli_reviewer_connected"])
                    finally:
                        sse_res1.close()

                    # --- Direction 2: CLI online before `retry:`, disconnects right after `retry:` ---
                    dl2 = time.monotonic() + 2.0
                    cli_cm = harness.client().stream_events(
                        project_id="p-r10",
                        role="reviewer",
                        client_kind="cli",
                        read_timeout=1.5,
                        deadline=dl2,
                    )
                    cli_iter = cli_cm.__enter__()
                    try:
                        _ = next(cli_iter)
                        self.assertTrue(c.get_project("p-r10")["cli_reviewer_connected"])
                        seq1 = c.get_project("p-r10")["event_seq"]

                        sse_res2 = harness.app.dispatch(
                            "GET",
                            sse_path,
                            headers={"Last-Event-ID": str(seq1)},
                        )
                        self.assertIsInstance(sse_res2, SseStreamResponse)
                        assert isinstance(sse_res2, SseStreamResponse)
                        try:
                            chunks2 = iter(sse_res2.chunks)
                            self.assertEqual(next(chunks2), b"retry: 2000\n\n")

                            # Disconnect CLI right after `retry:`!
                            cli_cm.__exit__(None, None, None)
                            cli_cm = None  # type: ignore[assignment]

                            ev_upd_off = _parse_single_chunk(next(chunks2))
                            self.assertEqual(ev_upd_off.event, "room_update")
                            self.assertFalse(ev_upd_off.data["project"]["cli_reviewer_connected"])

                            ev_sync_off = _parse_single_chunk(next(chunks2))
                            self.assertEqual(ev_sync_off.event, "presence_sync")
                            self.assertFalse(
                                ev_sync_off.data["projects"][0]["cli_reviewer_connected"],
                                f"presence_sync on {sse_path} must NOT clobber post-retry CLI disconnect with True",
                            )

                            # Reconnect CLI -> cursor must still deliver follow-up `True`!
                            with harness.client().stream_events(
                                project_id="p-r10",
                                role="reviewer",
                                client_kind="cli",
                                read_timeout=1.5,
                                deadline=dl2,
                            ) as cli_evs_again:
                                _ = next(cli_evs_again)
                                ev_follow_on = _parse_single_chunk(next(chunks2))
                                self.assertEqual(ev_follow_on.event, "room_update")
                                self.assertTrue(ev_follow_on.data["project"]["cli_reviewer_connected"])
                        finally:
                            sse_res2.close()
                    finally:
                        if cli_cm is not None:
                            cli_cm.__exit__(None, None, None)
            finally:
                harness.close()

    def test_leading_dash_room_id_resume_hint_and_3e6cb48_pickup_migration_ignore_operator_prefix_collision(
        self,
    ) -> None:
        """Turn 10 P3 #2 & #3: `--room-id=-one` parses cleanly in `resume_listen_hint`, and migration filters `message_kind='opponent_timeout'`."""
        import shlex

        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            now = [300_000.0]
            harness = SwappableServerHarness(
                tmp_path / "t10_p3.sqlite3",
                clock=lambda: now[0],
                opponent_timeout_sec=14400.0,
                pickup_timeout_sec=900.0,
            )
            state_dir = tmp_path / "cli"
            c = harness.client()
            try:
                # 1. Leading-dash `room_id="-one"` in `resume_listen_hint`:
                c.create_project(
                    title="Dash Room ID Project",
                    goal="Ensure --room-id=-one works when room_id starts with '-'",
                    remaining_items=["A"],
                    project_id="p-dash",
                    room_id="-one",
                    reviewer_client="Codex",
                    initial_turn={
                        "action": "review",
                        "summary_primary": "Ready",
                        "summary_next": "Check",
                    },
                )
                now[0] += 901.0
                rc_t, docs_t = self._run_cli(
                    harness,
                    state_dir,
                    ["listen", "--room", "http://127.0.0.1:8765/p/p-dash", "--role", "author"],
                )
                self.assertEqual(rc_t, 0)
                hint = docs_t[0]["resume_listen_hint"]
                self.assertIn("--room-id=-one", hint)
                c.send_turn("-one", "reviewer", 1, "Approved", "Done", action="done")
                rc_res, docs_res = self._run_cli(harness, state_dir, shlex.split(hint)[1:])
                self.assertEqual(rc_res, 0)
                self.assertEqual(docs_res[0]["room"]["room_id"], "-one")
                self.assertEqual(docs_res[0]["room"]["ball"], "done")

                # 2. Simulate intermediate `3e6cb48` DB row (`pickup_timeout_message_id IS NULL` and `timeout_kind='opponent_timeout'`)
                #    followed by a human operator message whose custom `request_id` starts with `sys-pickup-`:
                c.create_project(
                    title="Migration Prefix Guard",
                    goal="Never pick human operator message with sys-pickup-* request_id as timeout notice",
                    remaining_items=["B"],
                    project_id="p-mig10",
                    room_id="r-mig10",
                    reviewer_client="Codex",
                    initial_turn={
                        "action": "review",
                        "summary_primary": "Ready",
                        "summary_next": "Check",
                    },
                )
                now[0] += 900.0
                fired_p = harness.store.check_expired_opponent_timeouts()
                true_pickup_id = fired_p[0]["timeout_message_id"]
                human_collision = c.send_project_operator_message(
                    "p-mig10",
                    text="Hello from human with colliding request_id",
                    request_id="sys-pickup-note",
                )
                self.assertGreater(human_collision["message"]["id"], true_pickup_id)

                # Clear `pickup_timeout_message_id` in SQLite to simulate a `3e6cb48` database before migration:
                raw_conn = sqlite3.connect(str(tmp_path / "t10_p3.sqlite3"))
                try:
                    raw_conn.execute(
                        """
                        UPDATE rooms
                        SET pickup_timeout_message_id = NULL, timeout_kind = 'opponent_timeout'
                        WHERE room_id = 'r-mig10'
                        """
                    )
                    raw_conn.commit()
                finally:
                    raw_conn.close()

                # Restart `ReviewStore` so `_init_schema` backfill runs:
                harness.restart(clock=lambda: now[0])
                room_after_mig = harness.client().get_room("r-mig10")
                self.assertTrue(room_after_mig["opponent_timed_out"])
                self.assertEqual(room_after_mig["timeout_kind"], "pickup_timeout")
                self.assertEqual(room_after_mig["timeout_message_id"], true_pickup_id)
                self.assertNotEqual(room_after_mig["timeout_message"], "Hello from human with colliding request_id")
            finally:
                harness.close()

    def test_operator_created_room_waits_for_both_participants_before_starting_four_hour_silence_timeout(
        self,
    ) -> None:
        """Start-page Review #1 #1: turn-0 operator room starts 4h clock only after BOTH participants join (either order, 48h gap)."""
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            now = [500_000.0]
            harness = SwappableServerHarness(
                tmp_path / "op_room_tmo.sqlite3",
                clock=lambda: now[0],
                opponent_timeout_sec=14400.0,
            )
            c = harness.client()
            try:
                # Order A: Reviewer joins first, 48h pass with no Author -> zero timeout; Author joins -> fires at +4h.
                r_a = harness.store.create_room(
                    {"created_by": "operator", "title": "Operator Room A", "room_id": "op-a"}
                )
                self.assertEqual(r_a["developer_client"], "")
                self.assertEqual(r_a["reviewer_client"], "")
                self.assertEqual(r_a["work_state"], "handed_off")

                now[0] += 10.0
                c.join_room("op-a", client_name="Codex", role="reviewer", claim=False)
                now[0] += 48 * 3600.0
                self.assertEqual(harness.store.check_expired_opponent_timeouts(), [])
                self.assertFalse(c.get_room("op-a")["opponent_timed_out"])

                c.join_room("op-a", client_name="Antigravity", role="author", claim=False)
                now[0] += 14_399.0
                self.assertEqual(harness.store.check_expired_opponent_timeouts(), [])
                now[0] += 1.0
                fired_a = harness.store.check_expired_opponent_timeouts()
                self.assertEqual([r["room_id"] for r in fired_a], ["op-a"])
                self.assertEqual(fired_a[0]["timeout_kind"], "opponent_timeout")

                # Order B: Author joins first, 48h pass with no Reviewer -> zero timeout; Reviewer joins -> fires at +4h.
                r_b = harness.store.create_room(
                    {"created_by": "operator", "title": "Operator Room B", "room_id": "op-b"}
                )
                now[0] += 10.0
                c.join_room("op-b", client_name="Antigravity", role="author", claim=True)
                self.assertEqual(c.get_room("op-b")["work_state"], "in_progress")
                now[0] += 48 * 3600.0
                self.assertEqual(harness.store.check_expired_opponent_timeouts(), [])

                c.join_room("op-b", client_name="Codex", role="reviewer", claim=False)
                now[0] += 14_399.0
                self.assertEqual(harness.store.check_expired_opponent_timeouts(), [])
                now[0] += 1.0
                fired_b = harness.store.check_expired_opponent_timeouts()
                self.assertEqual([r["room_id"] for r in fired_b], ["op-b"])

                # Legacy non-operator create_room without developer_client keeps "Author" and in_progress.
                r_leg = harness.store.create_room({"title": "Legacy Room", "room_id": "leg-r"})
                self.assertEqual(r_leg["developer_client"], "Author")
                self.assertEqual(r_leg["work_state"], "in_progress")
            finally:
                harness.close()

    def test_operator_created_empty_plan_project_requires_remaining_items_initialization_before_final_review_or_completion(
        self,
    ) -> None:
        """Start-page Review #1 #2: empty operator project allows join/stage edit, requires remaining_items on first plan init."""
        from xreview.store import ValidationError

        with tempfile.TemporaryDirectory() as tmp:
            harness = SwappableServerHarness(Path(tmp) / "empty_map.sqlite3")
            c = harness.client()
            try:
                # Non-operator create_project still rejects empty remaining_items.
                with self.assertRaises(ValidationError):
                    harness.store.create_project(
                        {"title": "CLI No Plan", "goal": "Must fail", "remaining_items": []}
                    )

                proj = harness.store.create_project(
                    {
                        "created_by": "operator",
                        "project_id": "p-empty",
                        "title": "Web Empty Plan Project",
                        "goal": "Author composes plan after joining",
                    }
                )
                self.assertEqual(proj["developer_client"], "")
                self.assertEqual(proj["done_items"], [])
                self.assertEqual(proj["remaining_items"], [])
                self.assertEqual(proj["state_version"], 1)

                # Join as author and update current_stage without map lists -> allowed.
                joined = c.join_project("p-empty", client_name="Antigravity", role="author")
                self.assertEqual(joined["project"]["developer_client"], "Antigravity")
                self.assertEqual(joined["project"]["state_version"], 1)

                stg = c.update_project_progress(
                    "p-empty",
                    actor="author",
                    expected_state_version=1,
                    current_stage="Изучаю кодовую базу и составляю план",
                )
                self.assertEqual(stg["project"]["state_version"], 2)

                # Bypassing plan initialization with done_items-only on progress, final_review, or complete_project -> rejected!
                with self.assertRaises(RemoteAPIError) as e_prog:
                    c.update_project_progress(
                        "p-empty",
                        actor="author",
                        expected_state_version=2,
                        done_items=["Сразу готово без плана"],
                        remaining_items=[],
                    )
                self.assertEqual(e_prog.exception.status, 400)

                with self.assertRaises(RemoteAPIError) as e_rev:
                    c.start_project_review(
                        "p-empty",
                        expected_state_version=2,
                        done_items=["Сразу готово без плана"],
                        remaining_items=[],
                        final_review=True,
                        summary_primary="Skip plan",
                        summary_next="Close",
                    )
                self.assertEqual(e_rev.exception.status, 400)

                with self.assertRaises(RemoteAPIError) as e_comp:
                    c.complete_project(
                        "p-empty",
                        actor="author",
                        expected_state_version=2,
                        summary_primary="Close without plan",
                        done_items=["Сразу готово без плана"],
                        remaining_items=[],
                    )
                self.assertEqual(e_comp.exception.status, 400)

                # Initialize plan with non-empty remaining_items -> succeeds!
                init_ok = c.update_project_progress(
                    "p-empty",
                    actor="author",
                    expected_state_version=2,
                    current_stage="Этап 1",
                    remaining_items=["Этап 1"],
                )
                self.assertEqual(init_ok["project"]["state_version"], 3)
                self.assertEqual(init_ok["project"]["remaining_items"], ["Этап 1"])

                # Once initialized, wiping all lists to empty is rejected, while final review with done_items & empty remaining works!
                with self.assertRaises(RemoteAPIError) as e_wipe:
                    c.update_project_progress(
                        "p-empty",
                        actor="author",
                        expected_state_version=3,
                        done_items=[],
                        remaining_items=[],
                    )
                self.assertEqual(e_wipe.exception.status, 400)

                fin = c.start_project_review(
                    "p-empty",
                    room_id="p-empty-r1",
                    expected_state_version=3,
                    done_items=["Этап 1"],
                    remaining_items=[],
                    final_review=True,
                    summary_primary="Этап 1 выполнен",
                    summary_next="Финальная проверка",
                )
                self.assertTrue(fin["room"]["is_final_review"])
                done_turn = c.send_turn(
                    "p-empty-r1",
                    "reviewer",
                    1,
                    "Проверено",
                    "Готово",
                    action="done",
                )
                self.assertEqual(done_turn["project"]["status"], "completed")
                self.assertTrue(done_turn["project"]["approved_by_reviewer"])
            finally:
                harness.close()

    def test_atomic_initial_operator_message_records_global_id_in_creation_snapshot_and_delivers_once_without_duplication(
        self,
    ) -> None:
        """Start-page Review #1 #3: initial_message gets global ID >= 2 before creation event, blocks unread close, no R2 duplicate."""
        with tempfile.TemporaryDirectory() as tmp:
            harness = SwappableServerHarness(Path(tmp) / "init_msg.sqlite3")
            c = harness.client()
            try:
                # Seed an earlier room message so the next global message_id is 2 (not 1).
                c.create_room(title="Seed Room", room_id="seed-r", developer_client="Antigravity")
                m1 = c.send_operator_message("seed-r", text="First global message")
                self.assertEqual(m1["message"]["id"], 1)
                seq_before = harness.store.current_event_seq()

                proj = harness.store.create_project(
                    {
                        "created_by": "operator",
                        "project_id": "p-msg2",
                        "title": "Project With Global Msg #2",
                        "goal": "Verify atomic initial message",
                        "remaining_items": ["Step 1", "Step 2"],
                        "initial_message": "Обязательно проверьте миграцию SQLite",
                        "request_id": "req-p-msg2",
                    }
                )
                self.assertEqual(proj["last_operator_msg_id"], 2)
                self.assertEqual(proj["latest_operator_message"]["id"], 2)
                self.assertIsNone(proj["operator_messages"][0]["room_id"])
                self.assertEqual(proj["operator_messages"][0]["after_review_number"], 0)
                self.assertEqual(proj["operator_messages"][0]["after_turn_seq"], 0)

                # Creation event snapshot in room_events must ALREADY carry last_operator_msg_id == 2!
                evs = harness.store.events_since(seq_before, project_id="p-msg2")
                self.assertEqual(len(evs), 1)
                self.assertEqual(evs[0]["event_type"], "project_created")
                self.assertEqual(evs[0]["project"]["last_operator_msg_id"], 2)
                self.assertEqual(evs[0]["project"]["latest_operator_message"]["id"], 2)

                # Idempotent replay returns exact same message #2 without duplicate; altered text raises 409.
                proj_rep = harness.store.create_project(
                    {
                        "created_by": "operator",
                        "project_id": "p-msg2",
                        "title": "Project With Global Msg #2",
                        "goal": "Verify atomic initial message",
                        "remaining_items": ["Step 1", "Step 2"],
                        "initial_message": "Обязательно проверьте миграцию SQLite",
                        "request_id": "req-p-msg2",
                    }
                )
                self.assertEqual(len(proj_rep["operator_messages"]), 1)
                self.assertEqual(proj_rep["last_operator_msg_id"], 2)

                from xreview.store import ConflictError

                with self.assertRaises(ConflictError) as cm_mis:
                    harness.store.create_project(
                        {
                            "created_by": "operator",
                            "project_id": "p-msg2",
                            "title": "Project With Global Msg #2",
                            "goal": "Verify atomic initial message",
                            "remaining_items": ["Step 1", "Step 2"],
                            "initial_message": "Другой текст",
                            "request_id": "req-p-msg2",
                        }
                    )
                self.assertEqual(cm_mis.exception.code, "idempotency_key_mismatch")

                # Join delivers message #2; Review #1 includes #2 and blocks close at seen_operator_msg_id=1.
                j_rev = c.join_project("p-msg2", client_name="Codex", role="reviewer", claim=False)
                self.assertEqual([m["id"] for m in j_rev["project"]["operator_messages"]], [2])

                r1 = c.start_project_review(
                    "p-msg2",
                    room_id="p-msg2-r1",
                    expected_state_version=1,
                    done_items=["Step 1"],
                    remaining_items=["Step 2"],
                    summary_primary="Step 1 ready",
                    summary_next="Step 2",
                    client_name="Antigravity",
                )
                self.assertEqual([m["id"] for m in r1["room"]["operator_messages"]], [2])

                with self.assertRaises(RemoteAPIError) as e_unread:
                    c.send_turn(
                        "p-msg2-r1",
                        "reviewer",
                        1,
                        "Try close with stale seen=1",
                        "Next",
                        action="done",
                        seen_operator_msg_id=1,
                    )
                self.assertEqual(e_unread.exception.status, 409)
                self.assertEqual(e_unread.exception.code, "unread_operator_message")

                c.send_turn(
                    "p-msg2-r1",
                    "reviewer",
                    1,
                    "Read msg #2 and approved",
                    "Proceed to Step 2",
                    action="done",
                    seen_operator_msg_id=2,
                )

                # Review #2 does NOT duplicate initial message #2 in room.operator_messages.
                r2 = c.start_project_review(
                    "p-msg2",
                    room_id="p-msg2-r2",
                    expected_state_version=3,
                    done_items=["Step 1", "Step 2"],
                    remaining_items=[],
                    final_review=True,
                    summary_primary="Step 2 ready",
                    summary_next="Final check",
                )
                self.assertEqual(r2["room"]["operator_messages"], [])
                self.assertEqual([m["id"] for m in r2["project"]["operator_messages"]], [2])

                # Standalone operator room also records global ID #3 before creation event.
                seq_r_before = harness.store.current_event_seq()
                op_room = harness.store.create_room(
                    {
                        "created_by": "operator",
                        "room_id": "r-msg3",
                        "title": "Standalone With Msg #3",
                        "initial_message": "Вводная для разовой сессии",
                        "request_id": "req-r-msg3",
                    }
                )
                self.assertEqual(op_room["last_operator_msg_id"], 3)
                r_evs = harness.store.events_since(seq_r_before, room_id="r-msg3")
                self.assertEqual(r_evs[0]["room"]["last_operator_msg_id"], 3)
            finally:
                harness.close()

    def test_browser_cookie_and_origin_enforcement_allows_operator_shell_creation_and_blocks_csrf_or_model_turns(
        self,
    ) -> None:
        """Start-page Review #1 #5: Origin is verified on room/project creation, and xreview_auth cookie only creates operator shells."""
        from http.cookies import SimpleCookie
        from xreview.server import HttpResponse

        with tempfile.TemporaryDirectory() as tmp:
            # 1. Even in tokenless LAN mode, cross-origin browser POST to /api/projects or /api/rooms is blocked (401).
            lan_harness = SwappableServerHarness(Path(tmp) / "lan.sqlite3")
            try:
                for path, body_obj in (
                    ("/api/projects", {"created_by": "operator", "title": "CSRF Proj", "goal": "G"}),
                    ("/api/rooms", {"created_by": "operator", "title": "CSRF Room"}),
                ):
                    csrf_res = lan_harness.app.dispatch(
                        "POST",
                        path,
                        headers={
                            "Host": "192.0.2.10:8765",
                            "Origin": "http://evil.example:8765",
                            "Content-Type": "application/json",
                        },
                        body=json.dumps(body_obj).encode("utf-8"),
                    )
                    assert isinstance(csrf_res, HttpResponse)
                    self.assertEqual(csrf_res.status, 401)
            finally:
                lan_harness.close()

            # 2. With require_write_auth=True & require_read_auth=True, logged-in cookie creates operator shells only.
            auth_harness = SwappableServerHarness(
                Path(tmp) / "auth.sqlite3",
                admin_token="secret-adm",
                require_write_auth=True,
                require_read_auth=True,
            )
            try:
                login_res = auth_harness.app.dispatch(
                    "POST",
                    "/api/auth",
                    headers={
                        "Host": "192.0.2.10:8765",
                        "Origin": "http://192.0.2.10:8765",
                        "Content-Type": "application/json",
                    },
                    body=b'{"token":"secret-adm"}',
                )
                assert isinstance(login_res, HttpResponse)
                self.assertEqual(login_res.status, 200)
                jar = SimpleCookie()
                jar.load(login_res.headers["Set-Cookie"])
                cookie_hdr = f"xreview_auth={jar['xreview_auth'].value}"
                same_origin_hdrs = {
                    "Host": "192.0.2.10:8765",
                    "Origin": "http://192.0.2.10:8765",
                    "Cookie": cookie_hdr,
                    "Content-Type": "application/json",
                }

                ok_proj = auth_harness.app.dispatch(
                    "POST",
                    "/api/projects",
                    headers=same_origin_hdrs,
                    body=json.dumps(
                        {"created_by": "operator", "project_id": "p-cook", "title": "Cookie Proj", "goal": "G"}
                    ).encode("utf-8"),
                )
                assert isinstance(ok_proj, HttpResponse)
                self.assertEqual(ok_proj.status, 201)

                ok_room = auth_harness.app.dispatch(
                    "POST",
                    "/api/rooms",
                    headers=same_origin_hdrs,
                    body=json.dumps(
                        {"created_by": "operator", "room_id": "r-cook", "title": "Cookie Room"}
                    ).encode("utf-8"),
                )
                assert isinstance(ok_room, HttpResponse)
                self.assertEqual(ok_room.status, 201)

                # Cookie trying to inject initial_turn or call model /turns endpoint is strictly rejected (401).
                bad_init_turn = auth_harness.app.dispatch(
                    "POST",
                    "/api/rooms",
                    headers=same_origin_hdrs,
                    body=json.dumps(
                        {
                            "created_by": "operator",
                            "title": "Fake Turn",
                            "initial_turn": {
                                "action": "review",
                                "summary_primary": "S",
                                "summary_next": "N",
                            },
                        }
                    ).encode("utf-8"),
                )
                assert isinstance(bad_init_turn, HttpResponse)
                self.assertEqual(bad_init_turn.status, 401)

                bad_turn_ep = auth_harness.app.dispatch(
                    "POST",
                    "/api/rooms/r-cook/turns",
                    headers=same_origin_hdrs,
                    body=json.dumps(
                        {
                            "actor": "author",
                            "expected_turn_seq": 0,
                            "summary_primary": "S",
                            "summary_next": "N",
                        }
                    ).encode("utf-8"),
                )
                assert isinstance(bad_turn_ep, HttpResponse)
                self.assertEqual(bad_turn_ep.status, 401)
            finally:
                auth_harness.close()

    def test_start_page_ui_two_zones_linked_session_navigation_per_mode_retry_sse_focus_and_login_recovery(
        self,
    ) -> None:
        """Start-page Review #1 #4, #5, #6, #7: 2 zones, linked session chips, delayed GET tab selection, per-mode retry & SSE focus."""
        node_bin = shutil.which("node")
        if node_bin is None:
            self.skipTest("node is not installed")

        script_start = DASHBOARD_HTML.index("<script>") + len("<script>")
        script_end = DASHBOARD_HTML.rindex("</script>")
        ui_js = DASHBOARD_HTML[script_start:script_end]

        harness_js = r"""
const fs = require("fs");
const vm = require("vm");
const assert = require("assert");

const uiCode = fs.readFileSync(process.argv[2], "utf8");

class Element {
  constructor(tag) {
    this.tagName = tag.toUpperCase();
    this.className = "";
    this._text = "";
    this.children = [];
    this.dataset = {};
    this.style = {};
    this.listeners = {};
    this.open = false;
    this.value = "";
    this.id = "";
    this.type = "";
    this.placeholder = "";
    this.disabled = false;
    this.readOnly = false;
    this.selectionStart = 0;
    this.selectionEnd = 0;
    const self = this;
    this.classList = {
      add(c) {
        const parts = new Set(self.className.split(/\s+/).filter(Boolean));
        parts.add(c);
        self.className = Array.from(parts).join(" ");
      },
      remove(c) {
        self.className = self.className.split(/\s+/).filter(x => x && x !== c).join(" ");
      }
    };
  }
  set textContent(v) { this._text = String(v ?? ""); this.children = []; }
  get textContent() {
    if (this.children.length === 0) return this._text;
    return this._text + this.children.map(c => c.textContent).join(" ");
  }
  append(...nodes) { for (const n of nodes) this.children.push(n); }
  appendChild(n) { this.children.push(n); return n; }
  replaceChildren(...nodes) { this.children = [...nodes]; this._text = ""; }
  addEventListener(ev, fn) { (this.listeners[ev] = this.listeners[ev] || []).push(fn); }
  trigger(ev, payload) {
    let stopped = false;
    const eventObj = Object.assign({
      preventDefault() {},
      stopPropagation() { stopped = true; }
    }, payload || {});
    for (const fn of (this.listeners[ev] || [])) {
      fn(eventObj);
    }
    return stopped;
  }
  click() {
    // Simulate real DOM bubbling to parent clickable card unless stopPropagation() was called!
    const parentChain = findAncestorPath(byId.appRoot, this);
    const stopped = this.trigger("click");
    if (!stopped && parentChain) {
      for (let i = parentChain.length - 1; i >= 0; i -= 1) {
        if (parentChain[i].trigger("click")) break;
      }
    }
  }
  submit() { this.trigger("submit"); }
  focus() { documentObj.activeElement = this; }
  setSelectionRange(s, e) { this.selectionStart = s; this.selectionEnd = e; }
  select() {}
}

function findAncestorPath(root, target) {
  const stack = [{ node: root, path: [] }];
  while (stack.length > 0) {
    const { node, path } = stack.pop();
    if (node === target) return path;
    for (const ch of (node && node.children || [])) {
      stack.push({ node: ch, path: path.concat([node]) });
    }
  }
  return null;
}

const byId = {
  homeBtn: new Element("button"),
  topCountTag: new Element("span"),
  topRoomRoles: new Element("span"),
  ssePill: new Element("span"),
  sseText: new Element("span"),
  appRoot: new Element("main"),
};

let copiedText = "";
let pushStateCalls = [];
let activeES = null;

class FakeEventSource {
  constructor(url) { this.url = url; this.handlers = {}; activeES = this; }
  addEventListener(type, fn) { (this.handlers[type] = this.handlers[type] || []).push(fn); }
  emit(type, obj) { for (const fn of (this.handlers[type] || [])) fn({ data: JSON.stringify(obj) }); }
  close() {}
}

const windowObj = {
  location: { pathname: "/", origin: "http://example.test:8765" },
  history: {
    pushState(_s, _t, url) {
      pushStateCalls.push(url);
      windowObj.location.pathname = url;
    }
  },
  listeners: {},
  addEventListener(ev, fn) { (this.listeners[ev] = this.listeners[ev] || []).push(fn); }
};

const documentObj = {
  title: "",
  body: new Element("body"),
  activeElement: null,
  createElement(tag) { return new Element(tag); },
  getElementById(id) {
    if (byId[id]) return byId[id];
    const stack = [byId.appRoot];
    while (stack.length > 0) {
      const cur = stack.pop();
      if (cur && cur.id === id) return cur;
      for (const ch of (cur && cur.children || [])) stack.push(ch);
    }
    return null;
  },
  querySelectorAll() { return []; },
  execCommand() {}
};
documentObj.body.removeChild = function() {};

const serverCreatedByReqId = new Map();
let createProjDropNext = false;
let requireWriteLogin = false;
let holdProjNavDetail = null;
let holdLateRoomPost = null;
let holdLateProjPost = null;

const rNav1 = {
  room_id: "r-nav-1",
  project_id: "p-nav",
  review_number: 1,
  is_final_review: false,
  title: "Session 1",
  subtask: "Design",
  developer_client: "Antigravity",
  reviewer_client: "Codex",
  ball: "done",
  work_state: "done",
  turn_count: 2,
  event_seq: 10,
  updated_at: 100,
  ball_updated_at: 100,
  latest_turn: {
    seq: 2, actor: "reviewer", client_name: "Codex", action: "done",
    ball_after: "done", summary_primary: "Design approved", summary_next: "Code", created_at: 100
  },
  turns: [{
    seq: 2, actor: "reviewer", client_name: "Codex", action: "done",
    ball_after: "done", summary_primary: "Design approved", summary_next: "Code", details: "ARCH_DETAILS_R1", created_at: 100
  }],
  operator_messages: []
};

const rNav2 = {
  room_id: "r-nav-2",
  project_id: "p-nav",
  review_number: 2,
  is_final_review: false,
  title: "Session 2",
  subtask: "Code review",
  developer_client: "Antigravity",
  reviewer_client: "Codex",
  ball: "reviewer",
  work_state: "in_progress",
  turn_count: 1,
  event_seq: 15,
  updated_at: 150,
  ball_updated_at: 150,
  ball_claimed_at: 150,
  latest_turn: {
    seq: 1, actor: "developer", client_name: "Antigravity", action: "review",
    ball_after: "reviewer", summary_primary: "Code ready", summary_next: "Verify", created_at: 150
  },
  turns: [{
    seq: 1, actor: "developer", client_name: "Antigravity", action: "review",
    ball_after: "reviewer", summary_primary: "Code ready", summary_next: "Verify", details: "ACTIVE_DETAILS_R2", created_at: 150
  }],
  operator_messages: []
};

const pNavOverview = {
  project_id: "p-nav",
  title: "Navigation Project",
  goal: "Test linked sessions",
  current_stage: "Code review",
  developer_client: "Antigravity",
  reviewer_client: "Codex",
  status: "active",
  phase: "in_review",
  done_items: ["Design"],
  remaining_items: ["Code review"],
  deferred_items: [],
  review_count: 2,
  active_room_id: "r-nav-2",
  state_version: 3,
  event_seq: 15,
  updated_at: 150,
  active_room: Object.assign({}, rNav2, { turns: undefined }),
  latest_room: Object.assign({}, rNav2, { turns: undefined })
};

const pUnassigned = {
  project_id: "p-unassigned",
  title: "Unassigned Empty Project",
  goal: "Wait for author",
  current_stage: "",
  developer_client: "",
  reviewer_client: "",
  status: "active",
  phase: "developing",
  done_items: [],
  remaining_items: [],
  deferred_items: [],
  review_count: 0,
  active_room_id: null,
  state_version: 1,
  event_seq: 16,
  updated_at: 160,
  active_room: null,
  latest_room: null
};

const rSolo = {
  room_id: "r-solo",
  project_id: null,
  title: "Standalone Session",
  subtask: "Quick PR check",
  developer_client: "Antigravity",
  reviewer_client: "Codex",
  ball: "reviewer",
  work_state: "in_progress",
  turn_count: 1,
  event_seq: 17,
  updated_at: 170,
  ball_updated_at: 170,
  ball_claimed_at: 170,
  latest_turn: {
    seq: 1, actor: "developer", client_name: "Antigravity", action: "review",
    ball_after: "reviewer", summary_primary: "PR checked", summary_next: "Approve", created_at: 170
  }
};

let fetchHandler = async (url, opts) => {
  if (url === "/api/auth" && (!opts || !opts.method || opts.method === "GET")) {
    return { ok: true, status: 200, async json() { return { require_read_auth: false, authenticated: true }; } };
  }
  if (url === "/api/auth" && opts && opts.method === "POST") {
    requireWriteLogin = false;
    return { ok: true, status: 200, async json() { return { authenticated: true }; } };
  }
  if (url === "/api/projects/p-nav") {
    if (holdProjNavDetail === "hold") {
      await new Promise((res) => { holdProjNavDetail = res; });
    }
    return {
      ok: true,
      status: 200,
      async json() {
        return {
          project: Object.assign({}, pNavOverview, {
            reviews: [rNav2, rNav1],
            operator_messages: []
          })
        };
      }
    };
  }
  if (url === "/api/projects" && opts && opts.method === "POST") {
    if (requireWriteLogin) {
      return { ok: false, status: 401, async json() { return { error: "unauthorized" }; } };
    }
    const body = JSON.parse(opts.body);
    assert.strictEqual(body.created_by, "operator");
    if (holdLateProjPost === "hold") {
      await new Promise((res) => { holdLateProjPost = res; });
    }
    let created = serverCreatedByReqId.get("p:" + body.request_id);
    if (!created) {
      created = {
        project_id: "p-created-" + (serverCreatedByReqId.size + 1),
        title: body.title,
        goal: body.goal,
        current_stage: (body.remaining_items && body.remaining_items[0]) || "",
        developer_client: "",
        reviewer_client: "",
        status: "active",
        phase: "developing",
        done_items: [],
        remaining_items: body.remaining_items || [],
        deferred_items: [],
        review_count: 0,
        active_room_id: null,
        state_version: 1,
        event_seq: 50 + serverCreatedByReqId.size,
        last_operator_msg_id: body.initial_message ? 7 : 0,
        latest_operator_message: body.initial_message
          ? { id: 7, text: body.initial_message, kind: "operator", target_role: "both", created_at: 200 }
          : null,
        operator_messages: body.initial_message
          ? [{ id: 7, text: body.initial_message, kind: "operator", target_role: "both", created_at: 200 }]
          : [],
        cli_author_connected: true, // even with SSE true, empty developer_client must still show onboarding!
        cli_reviewer_connected: false,
        updated_at: 200,
        reviews: []
      };
      serverCreatedByReqId.set("p:" + body.request_id, created);
    }
    if (createProjDropNext) {
      createProjDropNext = false;
      throw new Error("simulated dropped response after server commit");
    }
    return { ok: true, status: 201, async json() { return { project: created }; } };
  }
  if (url.startsWith("/api/projects/p-created-")) {
    const pid = url.split("/").pop();
    for (const [k, v] of serverCreatedByReqId.entries()) {
      if (k.startsWith("p:") && v.project_id === pid) {
        return { ok: true, status: 200, async json() { return { project: v }; } };
      }
    }
  }
  if (url === "/api/rooms" && opts && opts.method === "POST") {
    const body = JSON.parse(opts.body);
    assert.strictEqual(body.created_by, "operator");
    if (holdLateRoomPost === "hold") {
      await new Promise((res) => { holdLateRoomPost = res; });
    }
    let createdR = serverCreatedByReqId.get("r:" + body.request_id);
    if (!createdR) {
      createdR = {
        room_id: "r-created-" + (serverCreatedByReqId.size + 1),
        project_id: null,
        title: body.title,
        subtask: body.subtask || "",
        developer_client: "",
        reviewer_client: "",
        ball: "developer",
        work_state: "handed_off",
        turn_count: 0,
        event_seq: 60 + serverCreatedByReqId.size,
        last_operator_msg_id: body.initial_message ? 8 : 0,
        operator_messages: body.initial_message
          ? [{ id: 8, text: body.initial_message, kind: "operator", target_role: "both", after_turn_seq: 0, created_at: 210 }]
          : [],
        turns: [],
        updated_at: 210,
        ball_updated_at: 210
      };
      serverCreatedByReqId.set("r:" + body.request_id, createdR);
    }
    return { ok: true, status: 201, async json() { return { room: createdR }; } };
  }
  if (url.startsWith("/api/rooms/r-created-")) {
    const rid = url.split("/").pop();
    for (const [k, v] of serverCreatedByReqId.entries()) {
      if (k.startsWith("r:") && v.room_id === rid) {
        return { ok: true, status: 200, async json() { return { room: v }; } };
      }
    }
  }
  throw new Error("unexpected fetch: " + url);
};

const sandbox = {
  window: windowObj,
  document: documentObj,
  navigator: { clipboard: { async writeText(t) { copiedText = t; } } },
  EventSource: FakeEventSource,
  fetch: (url, opts) => fetchHandler(url, opts),
  setInterval: () => 1,
  setTimeout: () => 1,
  Date, Number, String, Boolean, Object, Array, Set, Map, Math, JSON, encodeURIComponent,
};

vm.createContext(sandbox);
vm.runInContext(uiCode, sandbox);

(async () => {
  await new Promise(r => setTimeout(r, 10));

  // 1. Separated screens: `/` shows Projects ONLY (`#overviewProjectsZone`), `/sessions` shows Standalone Sessions ONLY (`#overviewSessionsZone`).
  activeES.emit("snapshot", { event_seq: 1, rooms: [], projects: [] });
  assert(documentObj.getElementById("overviewProjectsZone"), "Projects zone visible on / when empty");
  assert.strictEqual(documentObj.getElementById("overviewSessionsZone"), null, "Standalone Sessions zone absent on /");
  assert(documentObj.getElementById("openCreateProjectBtn"), "+ Новый проект button visible on /");
  assert.strictEqual(documentObj.getElementById("openCreateRoomBtn"), null, "+ Разовая сессия button absent on /");

  documentObj.getElementById("screenSessionsBtn").click();
  assert.strictEqual(windowObj.location.pathname, "/sessions");
  assert(documentObj.getElementById("overviewSessionsZone"), "Standalone Sessions zone visible on /sessions");
  assert.strictEqual(documentObj.getElementById("overviewProjectsZone"), null, "Projects zone absent on /sessions");
  assert(documentObj.getElementById("openCreateRoomBtn"), "+ Разовая сессия button visible on /sessions");
  documentObj.getElementById("screenProjectsBtn").click();
  assert.strictEqual(windowObj.location.pathname, "/");

  // 2. Snapshot with active project (having closed #1 + active #2), unassigned empty-plan project, and 1 standalone room:
  activeES.emit("snapshot", {
    event_seq: 20,
    rooms: [
      Object.assign({}, rNav1, { turns: undefined }),
      Object.assign({}, rNav2, { turns: undefined }),
      rSolo
    ],
    projects: [pNavOverview, pUnassigned]
  });

  const projZoneText = documentObj.getElementById("overviewProjectsZone").textContent;
  assert(projZoneText.includes("Сессия № 2"), "active linked session #2 visible inside project card");
  assert(projZoneText.includes("Сессия № 1 · Одобрено ✓"), "archived linked session #1 visible inside open project under Active filter");
  assert(projZoneText.includes("Ждёт подключения автора"), "unassigned project shows honest waiting badge");
  assert(projZoneText.includes("План этапов ещё не составлен"), "empty-plan project shows consistent plan placeholder");
  assert(!projZoneText.includes("первый этап в работе"), "empty-plan project must NOT claim stage 1 is in progress");
  // On Projects screen `/`, unassigned project is counted in waiting pickup (1), active project in_progress (1):
  assert(byId.appRoot.textContent.includes("В работе: 1 · ожидает подхвата: 1"), "Projects screen stats count only projects");

  documentObj.getElementById("screenSessionsBtn").click();
  const sessZoneText = documentObj.getElementById("overviewSessionsZone").textContent;
  assert(sessZoneText.includes("активных: 1"), "standalone sessions counted once on /sessions");
  assert(!sessZoneText.includes("Session 1") && !sessZoneText.includes("Session 2"), "project sessions must never leak into standalone screen");
  documentObj.getElementById("screenProjectsBtn").click();

  // 3. Click linked session chip #1 while holding GET /api/projects/p-nav -> single pushState, immediate tab #1, survives SSE & GET!
  holdProjNavDetail = "hold";
  pushStateCalls = [];
  const chip1 = documentObj.getElementById("linkedSessionChip_p-nav_1");
  assert(chip1, "linkedSessionChip_p-nav_1 must render");
  chip1.click();
  assert.strictEqual(pushStateCalls.length, 1, "stopPropagation must prevent double navigation from project card");
  assert.strictEqual(pushStateCalls[0], "/p/p-nav");
  assert(byId.appRoot.textContent.includes("Просмотр архива Ревью № 1"), "Tab #1 selected immediately BEFORE GET /api/projects/p-nav finishes");

  // Emit SSE update while GET is still delayed -> Tab #1 stays selected!
  activeES.emit("room_update", { event_seq: 21, project: Object.assign({}, pNavOverview, { event_seq: 21 }) });
  assert(byId.appRoot.textContent.includes("Просмотр архива Ревью № 1"), "Tab #1 survives SSE update before GET");

  // Resolve GET /api/projects/p-nav -> full archive details render on Tab #1!
  const releaseNavGet = holdProjNavDetail;
  holdProjNavDetail = null;
  releaseNavGet();
  await new Promise(r => setTimeout(r, 10));
  assert(byId.appRoot.textContent.includes("ARCH_DETAILS_R1"), "Archive #1 details rendered");

  // Return to Home `/` and click the Project card itself -> opens active Session #2 (clears archive override)!
  byId.homeBtn.click();
  await new Promise(r => setTimeout(r, 5));
  documentObj.getElementById("projectCard_p-nav").click();
  await new Promise(r => setTimeout(r, 10));
  assert(byId.appRoot.textContent.includes("ACTIVE_DETAILS_R2"), "Clicking project card itself opens active Session #2");
  assert(!byId.appRoot.textContent.includes("Просмотр архива Ревью № 1"), "Archive banner gone when opening project card directly");

  // 4. Per-mode retry idempotency, SSE focus preservation, 401 login preservation, and cross-mode isolation:
  byId.homeBtn.click();
  documentObj.getElementById("openCreateProjectBtn").click();

  let titleIn = documentObj.getElementById("createProjTitleInput");
  let goalIn = documentObj.getElementById("createProjGoalInput");
  let msgIn = documentObj.getElementById("createProjMsgInput");
  titleIn.value = "Новый проект из браузера";
  titleIn.trigger("input");
  goalIn.value = "Проверить создание и повторы";
  goalIn.trigger("input");
  msgIn.value = "Вводное сообщение из формы";
  msgIn.trigger("input");

  // Focus goalIn with selection [2, 8] and emit SSE -> focus & selection preserved!
  goalIn.focus();
  goalIn.setSelectionRange(2, 8);
  activeES.emit("room_update", { event_seq: 22, room: Object.assign({}, rSolo, { event_seq: 22 }) });
  const goalAfterSse = documentObj.getElementById("createProjGoalInput");
  assert.strictEqual(documentObj.activeElement, goalAfterSse, "SSE must preserve focus in creation form");
  assert.strictEqual(goalAfterSse.selectionStart, 2);
  assert.strictEqual(goalAfterSse.selectionEnd, 8);

  // Trigger 401 on project submit -> login screen -> login -> form & draft preserved!
  requireWriteLogin = true;
  documentObj.getElementById("overviewCreatePanel").submit();
  await new Promise(r => setTimeout(r, 10));
  assert(byId.appRoot.textContent.includes("Вход для просмотра чатов"), "401 switches to login");
  // Simulate login form submit:
  const loginForm = byId.appRoot.children[0].children[2];
  loginForm.children[0].value = "secret-adm";
  loginForm.trigger("submit");
  await new Promise(r => setTimeout(r, 15));
  assert.strictEqual(documentObj.getElementById("createProjTitleInput").value, "Новый проект из браузера", "draft survives 401 login");

  // Drop network response after server commit on Project creation!
  createProjDropNext = true;
  documentObj.getElementById("overviewCreatePanel").submit();
  await new Promise(r => setTimeout(r, 10));
  const createdProjCountAfterDrop = Array.from(serverCreatedByReqId.keys()).filter(k => k.startsWith("p:")).length;
  assert.strictEqual(createdProjCountAfterDrop, 1, "server committed project once before response drop");

  // Switch to standalone Room tab, create a standalone session -> navigates to /r/r-created-2 & shows room invites!
  documentObj.getElementById("createModeRoomTab").click();
  const rTitleIn = documentObj.getElementById("createRoomTitleInput");
  rTitleIn.value = "Отдельная сессия из UI";
  rTitleIn.trigger("input");
  documentObj.getElementById("overviewCreatePanel").submit();
  await new Promise(r => setTimeout(r, 10));
  assert(windowObj.location.pathname.startsWith("/r/r-created-"), "navigated to created standalone session");
  documentObj.getElementById("copyAuthorInviteBtn").click();
  assert(copiedText.includes("--role author") && copiedText.includes(windowObj.location.pathname), "room author invite has role and room URL");
  documentObj.getElementById("copyReviewerInviteBtn").click();
  assert(copiedText.includes("--role reviewer") && copiedText.includes(windowObj.location.pathname), "room reviewer invite has role and room URL");

  // Return to Home `/`, open `+ Новый проект` -> untouched project draft is STILL there; retry reuses exact request_id!
  byId.homeBtn.click();
  documentObj.getElementById("openCreateProjectBtn").click();
  assert.strictEqual(documentObj.getElementById("createProjTitleInput").value, "Новый проект из браузера", "project draft preserved across room creation");
  documentObj.getElementById("overviewCreatePanel").submit();
  await new Promise(r => setTimeout(r, 10));
  const createdProjCountAfterRetry = Array.from(serverCreatedByReqId.keys()).filter(k => k.startsWith("p:")).length;
  assert.strictEqual(createdProjCountAfterRetry, 1, "retry with unchanged project fields reused saved request_id (zero duplicates!)");
  assert.strictEqual(windowObj.location.pathname, "/p/p-created-1", "navigated to single created project");

  // Verify onboarding card on /p/p-created-1 uses permanent /p/p-created-1 URL & stays visible even when cli_author_connected=true while developer_client=""!
  assert(documentObj.getElementById("onboardingInvitesCard"), "onboarding visible while developer_client/reviewer_client unassigned");
  documentObj.getElementById("copyAuthorInviteBtn").click();
  assert(copiedText.includes("--role author") && copiedText.includes("http://example.test:8765/p/p-created-1"));
  documentObj.getElementById("copyReviewerInviteBtn").click();
  assert(copiedText.includes("--role reviewer") && copiedText.includes("http://example.test:8765/p/p-created-1"));

  // Once BOTH developer_client and reviewer_client join, onboarding card disappears automatically!
  const createdProjObj = Array.from(serverCreatedByReqId.values())[0];
  createdProjObj.developer_client = "Antigravity";
  createdProjObj.reviewer_client = "Codex";
  createdProjObj.event_seq = 99;
  activeES.emit("room_update", { event_seq: 99, project: createdProjObj });
  await new Promise(r => setTimeout(r, 10));
  assert.strictEqual(documentObj.getElementById("onboardingInvitesCard"), null, "onboarding hides when both participants are assigned");

  // 5. Delayed response isolation: return to overview, submit a room on /sessions (held), switch to Project tab (/) and start typing a new draft -> late room response must NOT redirect or wipe project draft!
  byId.homeBtn.click();
  documentObj.getElementById("screenSessionsBtn").click();
  documentObj.getElementById("openCreateRoomBtn").click();
  const rLateIn = documentObj.getElementById("createRoomTitleInput");
  rLateIn.value = "Медленная сессия";
  rLateIn.trigger("input");
  holdLateRoomPost = "hold";
  documentObj.getElementById("overviewCreatePanel").submit();
  await new Promise(r => setTimeout(r, 5));

  documentObj.getElementById("createModeProjectTab").click();
  assert.strictEqual(windowObj.location.pathname, "/", "switching create tab to Project navigates to /");
  const pNextIn = documentObj.getElementById("createProjTitleInput");
  pNextIn.value = "Следующий черновик проекта";
  pNextIn.trigger("input");

  const releaseLateRoom = holdLateRoomPost;
  holdLateRoomPost = null;
  releaseLateRoom();
  await new Promise(r => setTimeout(r, 10));
  assert.strictEqual(windowObj.location.pathname, "/", "late room response must not hijack route while editing new project draft");
  assert.strictEqual(documentObj.getElementById("createProjTitleInput").value, "Следующий черновик проекта", "next project draft untouched");
  documentObj.getElementById("screenSessionsBtn").click();
  assert(documentObj.getElementById("overviewSessionsZone").textContent.includes("Медленная сессия"), "created room added to /sessions screen");
  documentObj.getElementById("screenProjectsBtn").click();

  // 6. Late project POST resolving after navigating to `/p/p-nav` must NOT clobber `activeProjectDetail` (`ACTIVE_DETAILS_R2`)!
  const pNextGoalIn = documentObj.getElementById("createProjGoalInput");
  pNextGoalIn.value = "Цель фонового проекта";
  pNextGoalIn.trigger("input");
  holdLateProjPost = "hold";
  documentObj.getElementById("overviewCreatePanel").submit();
  await new Promise(r => setTimeout(r, 5));

  documentObj.getElementById("projectCard_p-nav").click();
  await new Promise(r => setTimeout(r, 10));
  assert(byId.appRoot.textContent.includes("ACTIVE_DETAILS_R2"), "p-nav detail loaded before late POST resolves");

  const releaseLateProj = holdLateProjPost;
  holdLateProjPost = null;
  releaseLateProj();
  await new Promise(r => setTimeout(r, 10));
  assert.strictEqual(windowObj.location.pathname, "/p/p-nav", "late project POST must not hijack /p/p-nav route");
  assert(byId.appRoot.textContent.includes("ACTIVE_DETAILS_R2"), "late project POST must not overwrite activeProjectDetail of p-nav");
})().catch(err => {
  console.error(err);
  process.exit(1);
});
"""
        with tempfile.TemporaryDirectory() as tmp:
            ui_path = Path(tmp) / "ui.js"
            harness_path = Path(tmp) / "harness_start_page.js"
            ui_path.write_text(ui_js, encoding="utf-8")
            harness_path.write_text(harness_js, encoding="utf-8")
            proc = subprocess.run(
                [node_bin, str(harness_path), str(ui_path)],
                capture_output=True,
                text=True,
                check=False,
            )
            self.assertEqual(
                proc.returncode,
                0,
                f"Node Start Page UI test failed:\nSTDOUT:\n{proc.stdout}\nSTDERR:\n{proc.stderr}",
            )

    def test_create_room_rejects_done_initial_turn_with_unread_initial_message_and_preserves_done_without_message(
        self,
    ) -> None:
        """Session 2 P2 #5: reject closed room creation with unread initial_message; allow closed room without message."""
        from xreview.server import HttpResponse

        with tempfile.TemporaryDirectory() as tmp:
            harness = SwappableServerHarness(Path(tmp) / "done_init_msg.db")
            try:
                bad_res = harness.app.dispatch(
                    "POST",
                    "/api/rooms",
                    headers={"Content-Type": "application/json"},
                    body=json.dumps(
                        {
                            "title": "Test",
                            "initial_message": "Проверь",
                            "initial_turn": {
                                "action": "done",
                                "summary_primary": "S",
                                "summary_next": "N",
                            },
                        }
                    ).encode("utf-8"),
                )
                assert isinstance(bad_res, HttpResponse)
                bad_body = json.loads(bad_res.body)
                self.assertEqual(bad_res.status, 400)
                self.assertEqual(bad_body["code"], "bad_request")
                self.assertIn("initial_message", bad_body["error"])

                conn = sqlite3.connect(harness.store.db_path)
                try:
                    for table in ("rooms", "turns", "operator_messages", "room_events"):
                        cnt = conn.execute(f"SELECT COUNT(*) FROM {table}").fetchone()[0]
                        self.assertEqual(cnt, 0, f"expected 0 rows in {table} after rejected creation")
                finally:
                    conn.close()

                ok_res = harness.app.dispatch(
                    "POST",
                    "/api/rooms",
                    headers={"Content-Type": "application/json"},
                    body=json.dumps(
                        {
                            "title": "Closed Without Message",
                            "initial_turn": {
                                "action": "done",
                                "summary_primary": "S",
                                "summary_next": "N",
                            },
                        }
                    ).encode("utf-8"),
                )
                assert isinstance(ok_res, HttpResponse)
                self.assertEqual(ok_res.status, 201)
                ok_data = json.loads(ok_res.body)
                self.assertEqual(ok_data["room"]["ball"], "done")
                self.assertEqual(ok_data["room"]["turn_count"], 1)
            finally:
                harness.close()

    def test_initial_message_uses_independent_internal_idempotency_key_without_colliding_with_init_msg_prefix(
        self,
    ) -> None:
        """Session 2 P3 #2: initial_message internal request_id never collides with client request_id='init-msg-<key>'."""
        from xreview.server import HttpResponse

        def post_json(harness: SwappableServerHarness, path: str, obj: dict[str, Any]) -> tuple[int, dict[str, Any]]:
            res = harness.app.dispatch(
                "POST",
                path,
                headers={"Content-Type": "application/json"},
                body=json.dumps(obj).encode("utf-8"),
            )
            assert isinstance(res, HttpResponse)
            return res.status, json.loads(res.body)

        with tempfile.TemporaryDirectory() as tmp:
            harness = SwappableServerHarness(Path(tmp) / "init_msg_key.db")
            try:
                st_r1, r1 = post_json(
                    harness,
                    "/api/rooms",
                    {
                        "created_by": "operator",
                        "title": "Room Note",
                        "initial_message": "Первое примечание",
                        "request_id": "note",
                    },
                )
                self.assertEqual(st_r1, 201)
                rid = r1["room"]["room_id"]

                # Creation replay with same request_id still returns the single created room & message:
                st_r1_rep, r1_rep = post_json(
                    harness,
                    "/api/rooms",
                    {
                        "created_by": "operator",
                        "title": "Room Note",
                        "initial_message": "Первое примечание",
                        "request_id": "note",
                    },
                )
                self.assertEqual(st_r1_rep, 201)
                self.assertEqual(r1_rep["room"]["room_id"], rid)
                self.assertEqual(len(r1_rep["room"]["operator_messages"]), 1)

                # Separate message with request_id='init-msg-note' must NOT get 409 or false replay:
                st_m2, m2 = post_json(
                    harness,
                    f"/api/rooms/{rid}/messages",
                    {"text": "Второе сообщение", "request_id": "init-msg-note"},
                )
                self.assertEqual(st_m2, 200)
                self.assertFalse(m2["replayed"])
                self.assertEqual(len(m2["room"]["operator_messages"]), 2)

                # Same guarantee in project mode even when follow-up message text matches initial_message:
                st_p1, p1 = post_json(
                    harness,
                    "/api/projects",
                    {
                        "created_by": "operator",
                        "title": "Proj Note",
                        "goal": "Check key",
                        "initial_message": "Повторяемый текст",
                        "request_id": "pnote",
                    },
                )
                self.assertEqual(st_p1, 201)
                pid = p1["project"]["project_id"]

                st_pm2, pm2 = post_json(
                    harness,
                    f"/api/projects/{pid}/messages",
                    {"text": "Повторяемый текст", "request_id": "init-msg-pnote"},
                )
                self.assertEqual(st_pm2, 200)
                self.assertFalse(pm2["replayed"])
                self.assertEqual(len(pm2["project"]["operator_messages"]), 2)
            finally:
                harness.close()

    def test_b04bfc8_migration_turn_zero_reviewer_rename_fires_timeout_at_first_join_plus_four_hours(
        self,
    ) -> None:
        """Session 2 P3 #1: migrating a pre-ball_activity_at DB uses first reviewer_joined on silent turn 0."""
        with tempfile.TemporaryDirectory() as tmp:
            db_path = Path(tmp) / "legacy_b04bfc8.db"
            t0 = 1000.0
            t_join = 2000.0
            t_rename = t_join + 3 * 3600.0
            conn = sqlite3.connect(db_path)
            try:
                conn.executescript(
                    """
                    CREATE TABLE rooms (
                        room_id TEXT PRIMARY KEY,
                        title TEXT NOT NULL,
                        developer_client TEXT NOT NULL DEFAULT '',
                        reviewer_client TEXT NOT NULL DEFAULT '',
                        ball TEXT NOT NULL,
                        turn_count INTEGER NOT NULL DEFAULT 0,
                        ball_claimed_turn_seq INTEGER,
                        ball_claimed_at REAL,
                        event_seq INTEGER NOT NULL DEFAULT 0,
                        create_request_id TEXT UNIQUE,
                        create_payload_hash TEXT,
                        created_at REAL NOT NULL,
                        updated_at REAL NOT NULL,
                        ball_updated_at REAL NOT NULL
                    );
                    CREATE TABLE room_events (
                        event_seq INTEGER PRIMARY KEY AUTOINCREMENT,
                        room_id TEXT,
                        event_type TEXT NOT NULL,
                        turn_seq INTEGER,
                        created_at REAL NOT NULL
                    );
                    """
                )
                conn.execute(
                    """
                    INSERT INTO rooms (
                        room_id, title, developer_client, reviewer_client, ball, turn_count,
                        ball_claimed_turn_seq, ball_claimed_at, event_seq, created_at, updated_at, ball_updated_at
                    ) VALUES ('leg-r0', 'Legacy Turn 0', 'Antigravity', 'CodexRenamed', 'developer', 0, 0, ?, 3, ?, ?, ?)
                    """,
                    (t0, t0, t_rename, t0),
                )
                conn.execute(
                    "INSERT INTO room_events (room_id, event_type, turn_seq, created_at) VALUES ('leg-r0', 'room_created', NULL, ?)",
                    (t0,),
                )
                conn.execute(
                    "INSERT INTO room_events (room_id, event_type, turn_seq, created_at) VALUES ('leg-r0', 'reviewer_joined', NULL, ?)",
                    (t_join,),
                )
                conn.execute(
                    "INSERT INTO room_events (room_id, event_type, turn_seq, created_at) VALUES ('leg-r0', 'reviewer_joined', NULL, ?)",
                    (t_rename,),
                )
                conn.commit()
            finally:
                conn.close()

            now = [t_join + 4 * 3600.0 - 1.0]
            store = ReviewStore(db_path, clock=lambda: now[0])
            self.assertEqual(store.check_expired_opponent_timeouts(), [])
            room_before = store.get_room("leg-r0")
            assert room_before is not None
            self.assertFalse(room_before["opponent_timed_out"])

            now[0] = t_join + 4 * 3600.0
            fired = store.check_expired_opponent_timeouts()
            self.assertEqual([r["room_id"] for r in fired], ["leg-r0"])
            room_after = store.get_room("leg-r0")
            assert room_after is not None
            self.assertTrue(room_after["opponent_timed_out"])

    def _run_dashboard_node_harness(self, scenario_js: str) -> None:
        node_bin = shutil.which("node")
        if not node_bin:
            self.skipTest("node binary not installed")
        script_start = DASHBOARD_HTML.index("<script>") + len("<script>")
        script_end = DASHBOARD_HTML.rindex("</script>")
        ui_js = DASHBOARD_HTML[script_start:script_end]
        dom_prelude_js = r"""
const fs = require("fs");
const vm = require("vm");
const assert = require("assert");
const uiCode = fs.readFileSync(process.argv[2], "utf8");

function makeDom() {
  const roots = [];
  function makeEl(tag) {
    const el = {
      tagName: tag.toUpperCase(), id: "", className: "", value: "", type: "",
      placeholder: "", disabled: false, open: false, title: "", dataset: {}, style: {},
      children: [], parentNode: null, listeners: {}, selectionStart: 0, selectionEnd: 0,
      classList: {
        _set: new Set(),
        add(c) { this._set.add(c); },
        remove(c) { this._set.delete(c); },
        contains(c) { return this._set.has(c); }
      },
      appendChild(ch) {
        if (!ch) return ch;
        ch.parentNode = el;
        el.children.push(ch);
        return ch;
      },
      append(...ns) { ns.forEach(n => el.appendChild(n)); },
      replaceChildren(...ns) {
        el.children.forEach(c => { c.parentNode = null; });
        el.children = [];
        el._txt = "";
        ns.forEach(n => el.appendChild(n));
      },
      addEventListener(ev, fn) { (el.listeners[ev] = el.listeners[ev] || []).push(fn); },
      focus() { doc.activeElement = el; },
      setSelectionRange(s, e) { el.selectionStart = s; el.selectionEnd = e; },
      select() {},
      trigger(ev, obj) {
        let stopped = false;
        const evObj = Object.assign({
          preventDefault() {},
          stopPropagation() { stopped = true; }
        }, obj || {});
        (el.listeners[ev] || []).forEach(fn => fn(evObj));
        return stopped;
      },
      click() {
        if (el.disabled) return;
        let cur = el;
        while (cur) {
          if (cur.trigger("click")) break;
          cur = cur.parentNode;
        }
      },
      submit() { el.trigger("submit"); }
    };
    Object.defineProperty(el, "textContent", {
      get() {
        if (el.children.length === 0) return el._txt || "";
        return (el._txt || "") + el.children.map(c => c.textContent).join(" ");
      },
      set(v) {
        el.children.forEach(c => { c.parentNode = null; });
        el.children = [];
        el._txt = String(v ?? "");
      }
    });
    return el;
  }

  function findById(node, targetId) {
    if (!node) return null;
    if (node.id === targetId) return node;
    for (const ch of (node.children || [])) {
      const f = findById(ch, targetId);
      if (f) return f;
    }
    return null;
  }

  const byId = {};
  const doc = {
    title: "", activeElement: null,
    body: { appendChild() {}, removeChild() {} },
    createElement(t) { return makeEl(t); },
    getElementById(id) {
      for (const r of roots) {
        const f = findById(r, id);
        if (f) return f;
      }
      return null;
    },
    querySelectorAll() { return []; },
    execCommand() { return true; }
  };
  ["homeBtn", "navProjectsScreenBtn", "navSessionsScreenBtn", "topCountTag", "topRoomRoles", "ssePill", "sseText", "appRoot"].forEach(id => {
    const e = makeEl("div");
    e.id = id;
    roots.push(e);
    byId[id] = e;
  });
  return { doc, byId };
}

function findBtnByText(node, sub) {
  if (!node) return null;
  if (node.tagName === "BUTTON" && String(node.textContent || "").includes(sub)) return node;
  for (const ch of (node.children || [])) {
    const f = findBtnByText(ch, sub);
    if (f) return f;
  }
  return null;
}

function countOcc(hay, needle) {
  return String(hay || "").split(needle).length - 1;
}
"""
        with tempfile.TemporaryDirectory() as tmp:
            ui_path = Path(tmp) / "ui.js"
            harness_path = Path(tmp) / "harness.js"
            ui_path.write_text(ui_js, encoding="utf-8")
            harness_path.write_text(dom_prelude_js + "\n" + scenario_js, encoding="utf-8")
            proc = subprocess.run(
                [node_bin, str(harness_path), str(ui_path)],
                capture_output=True,
                text=True,
                check=False,
            )
            self.assertEqual(
                proc.returncode,
                0,
                f"Dashboard Node harness failed:\nSTDOUT:\n{proc.stdout}\nSTDERR:\n{proc.stderr}",
            )

    def test_ui_create_edit_revert_retry_reuses_request_id_and_mints_fresh_key_after_confirmed_success(
        self,
    ) -> None:
        """Session 2 P2 #1: edit-then-revert after dropped response reuses request_id; next creation gets fresh key."""
        self._run_dashboard_node_harness(
            r"""
const { doc, byId } = makeDom();
let activeES = null;
function FakeES() { this.listeners = {}; activeES = this; }
FakeES.prototype.addEventListener = function(ev, fn) { (this.listeners[ev] = this.listeners[ev] || []).push(fn); };
FakeES.prototype.close = function() {};

const win = {
  location: { pathname: "/", origin: "http://example.test:8765" },
  history: { pushState(_s, _t, u) { win.location.pathname = u; } },
  addEventListener() {}
};

const projByReq = new Map();
const roomByReq = new Map();
let dropNextProj = false;
let dropNextRoom = false;

async function fetchMock(url, opts) {
  if (url === "/api/auth") return { ok: true, status: 200, async json() { return { require_read_auth: false, authenticated: true }; } };
  if (url === "/api/projects" && opts && opts.method === "POST") {
    const b = JSON.parse(opts.body);
    let obj = projByReq.get(b.request_id);
    if (!obj) {
      obj = {
        project_id: "p-" + (projByReq.size + 1), title: b.title, goal: b.goal, current_stage: "",
        developer_client: "", reviewer_client: "", status: "active", phase: "developing",
        done_items: [], remaining_items: [], deferred_items: [], review_count: 0, active_room_id: null,
        state_version: 1, event_seq: 10 + projByReq.size, updated_at: 100, reviews: [],
        operator_messages: b.initial_message ? [{ id: 1, text: b.initial_message, kind: "operator", target_role: "both", created_at: 100 }] : []
      };
      projByReq.set(b.request_id, obj);
    }
    if (dropNextProj) { dropNextProj = false; throw new Error("dropped response"); }
    return { ok: true, status: 201, async json() { return { project: obj }; } };
  }
  if (url.startsWith("/api/projects/p-")) {
    const pid = url.split("/").pop();
    const found = Array.from(projByReq.values()).find(x => x.project_id === pid);
    return { ok: true, status: 200, async json() { return { project: found }; } };
  }
  if (url === "/api/rooms" && opts && opts.method === "POST") {
    const b = JSON.parse(opts.body);
    let obj = roomByReq.get(b.request_id);
    if (!obj) {
      obj = {
        room_id: "r-" + (roomByReq.size + 1), project_id: null, title: b.title, subtask: b.subtask || "",
        developer_client: "", reviewer_client: "", ball: "developer", work_state: "handed_off",
        turn_count: 0, event_seq: 20 + roomByReq.size, updated_at: 110, ball_updated_at: 110, turns: [],
        operator_messages: b.initial_message ? [{ id: 2, text: b.initial_message, kind: "operator", target_role: "both", after_turn_seq: 0, created_at: 110 }] : []
      };
      roomByReq.set(b.request_id, obj);
    }
    if (dropNextRoom) { dropNextRoom = false; throw new Error("dropped response"); }
    return { ok: true, status: 201, async json() { return { room: obj }; } };
  }
  if (url.startsWith("/api/rooms/r-")) {
    const rid = url.split("/").pop();
    const found = Array.from(roomByReq.values()).find(x => x.room_id === rid);
    return { ok: true, status: 200, async json() { return { room: found }; } };
  }
  throw new Error("unexpected fetch: " + url);
}

vm.runInNewContext(uiCode, {
  window: win, document: doc, navigator: {}, EventSource: FakeES, fetch: fetchMock,
  setInterval: () => 1, setTimeout: () => 1,
  Date, Number, String, Boolean, Object, Array, Set, Map, Math, JSON, encodeURIComponent
});

(async () => {
  await new Promise(r => setTimeout(r, 10));

  // Project mode: drop response -> edit title +1 char -> revert title -> retry -> still 1 project; then create same text again -> 2 projects!
  doc.getElementById("openCreateProjectBtn").click();
  let pt = doc.getElementById("createProjTitleInput");
  let pg = doc.getElementById("createProjGoalInput");
  let pm = doc.getElementById("createProjMsgInput");
  pt.value = "Биллинг"; pt.trigger("input");
  pg.value = "Цель"; pg.trigger("input");
  pm.value = "Примечание"; pm.trigger("input");

  dropNextProj = true;
  doc.getElementById("overviewCreatePanel").submit();
  await new Promise(r => setTimeout(r, 10));
  assert.strictEqual(projByReq.size, 1);

  pt = doc.getElementById("createProjTitleInput");
  pt.value = "Биллинг!"; pt.trigger("input");
  pt.value = "Биллинг"; pt.trigger("input");
  doc.getElementById("overviewCreatePanel").submit();
  await new Promise(r => setTimeout(r, 10));
  assert.strictEqual(projByReq.size, 1, "edit-then-revert in project mode must reuse request_id");
  assert.strictEqual(win.location.pathname, "/p/p-1");

  byId.homeBtn.click();
  doc.getElementById("openCreateProjectBtn").click();
  pt = doc.getElementById("createProjTitleInput");
  pg = doc.getElementById("createProjGoalInput");
  pm = doc.getElementById("createProjMsgInput");
  pt.value = "Биллинг"; pt.trigger("input");
  pg.value = "Цель"; pg.trigger("input");
  pm.value = "Примечание"; pm.trigger("input");
  doc.getElementById("overviewCreatePanel").submit();
  await new Promise(r => setTimeout(r, 10));
  assert.strictEqual(projByReq.size, 2, "next project creation with identical text after confirmed success must mint a new request_id");

  // Room mode on /sessions: drop response -> edit title +1 char -> revert title -> retry -> 1 room; then create same text again -> 2 rooms!
  byId.navSessionsScreenBtn.click();
  assert.strictEqual(win.location.pathname, "/sessions");
  doc.getElementById("openCreateRoomBtn").click();
  let rt = doc.getElementById("createRoomTitleInput");
  let rm = doc.getElementById("createRoomMsgInput");
  rt.value = "Ревью PR"; rt.trigger("input");
  rm.value = "Проверь SQL"; rm.trigger("input");

  dropNextRoom = true;
  doc.getElementById("overviewCreatePanel").submit();
  await new Promise(r => setTimeout(r, 10));
  assert.strictEqual(roomByReq.size, 1);

  rt = doc.getElementById("createRoomTitleInput");
  rt.value = "Ревью PR2"; rt.trigger("input");
  rt.value = "Ревью PR"; rt.trigger("input");
  doc.getElementById("overviewCreatePanel").submit();
  await new Promise(r => setTimeout(r, 10));
  assert.strictEqual(roomByReq.size, 1, "edit-then-revert in room mode must reuse request_id");
  assert.strictEqual(win.location.pathname, "/r/r-1");

  findBtnByText(byId.appRoot, "← К разовым сессиям").click();
  assert.strictEqual(win.location.pathname, "/sessions");
  doc.getElementById("openCreateRoomBtn").click();
  rt = doc.getElementById("createRoomTitleInput");
  rm = doc.getElementById("createRoomMsgInput");
  rt.value = "Ревью PR"; rt.trigger("input");
  rm.value = "Проверь SQL"; rm.trigger("input");
  doc.getElementById("overviewCreatePanel").submit();
  await new Promise(r => setTimeout(r, 10));
  assert.strictEqual(roomByReq.size, 2, "next room creation with identical text after confirmed success must mint a new request_id");
})().catch(err => { console.error(err); process.exit(1); });
"""
        )

    def test_ui_linked_project_session_room_page_uses_permanent_project_url_in_invites_and_hint(
        self,
    ) -> None:
        """Session 2 P2 #2: /r/<id> of a project-linked session invites models to /p/<project_id>; standalone keeps /r/<id>."""
        self._run_dashboard_node_harness(
            r"""
const { doc, byId } = makeDom();
let activeES = null;
function FakeES() { this.listeners = {}; activeES = this; }
FakeES.prototype.addEventListener = function(ev, fn) { (this.listeners[ev] = this.listeners[ev] || []).push(fn); };
FakeES.prototype.close = function() {};
FakeES.prototype.emit = function(ev, obj) { (this.listeners[ev] || []).forEach(fn => fn({ data: JSON.stringify(obj) })); };

const win = {
  location: { pathname: "/p/demo", origin: "http://example.test:8765" },
  history: { pushState(_s, _t, u) { win.location.pathname = u; } },
  addEventListener() {}
};

const rLinked = {
  room_id: "demo-1", project_id: "demo", review_number: 1, is_final_review: false,
  title: "Review 1", subtask: "Schema", developer_client: "Antigravity", reviewer_client: "",
  ball: "reviewer", work_state: "handed_off", turn_count: 1, event_seq: 5, updated_at: 100, ball_updated_at: 100,
  latest_turn: { seq: 1, actor: "developer", client_name: "Antigravity", action: "review", ball_after: "reviewer", summary_primary: "Ready", summary_next: "Check", created_at: 100 },
  turns: [{ seq: 1, actor: "developer", client_name: "Antigravity", action: "review", ball_after: "reviewer", summary_primary: "Ready", summary_next: "Check", created_at: 100 }],
  operator_messages: []
};
const pDemo = {
  project_id: "demo", title: "Demo Project", goal: "Goal", current_stage: "Schema",
  developer_client: "Antigravity", reviewer_client: "", status: "active", phase: "in_review",
  done_items: [], remaining_items: ["Schema"], deferred_items: [], review_count: 1,
  active_room_id: "demo-1", active_room: rLinked, latest_room: rLinked, reviews: [rLinked],
  operator_messages: [], state_version: 2, event_seq: 5, updated_at: 100
};
const rStandalone = {
  room_id: "solo-1", project_id: null, title: "Solo Room", subtask: "Check",
  developer_client: "Antigravity", reviewer_client: "", ball: "reviewer", work_state: "handed_off",
  turn_count: 1, event_seq: 6, updated_at: 105, ball_updated_at: 105,
  latest_turn: { seq: 1, actor: "developer", client_name: "Antigravity", action: "review", ball_after: "reviewer", summary_primary: "Solo", summary_next: "Check", created_at: 105 },
  turns: [{ seq: 1, actor: "developer", client_name: "Antigravity", action: "review", ball_after: "reviewer", summary_primary: "Solo", summary_next: "Check", created_at: 105 }],
  operator_messages: []
};

let copied = "";
async function fetchMock(url) {
  if (url === "/api/auth") return { ok: true, status: 200, async json() { return { require_read_auth: false, authenticated: true }; } };
  if (url === "/api/projects/demo") return { ok: true, status: 200, async json() { return { project: pDemo }; } };
  if (url === "/api/rooms/demo-1") return { ok: true, status: 200, async json() { return { room: rLinked }; } };
  if (url === "/api/rooms/solo-1") return { ok: true, status: 200, async json() { return { room: rStandalone }; } };
  throw new Error("unexpected fetch: " + url);
}

vm.runInNewContext(uiCode, {
  window: win, document: doc, navigator: { clipboard: { async writeText(t) { copied = t; } } },
  EventSource: FakeES, fetch: fetchMock, setInterval: () => 1, setTimeout: () => 1,
  Date, Number, String, Boolean, Object, Array, Set, Map, Math, JSON, encodeURIComponent
});

(async () => {
  await new Promise(r => setTimeout(r, 10));
  activeES.emit("snapshot", { event_seq: 6, rooms: [rLinked, rStandalone], projects: [pDemo] });
  await new Promise(r => setTimeout(r, 10));

  // Click direct room history link "Сессия /r/demo-1 →" from /p/demo:
  const directBtn = findBtnByText(byId.appRoot, "Сессия /r/demo-1");
  assert(directBtn, "direct room history link must stay available");
  directBtn.click();
  await new Promise(r => setTimeout(r, 10));
  assert.strictEqual(win.location.pathname, "/r/demo-1");

  // Hint and copied prompts on /r/demo-1 must invite to permanent /p/demo, NEVER /r/demo-1!
  assert(byId.appRoot.textContent.includes("/p/demo"), "banner hint on project-linked room must point to /p/demo");
  assert(!byId.appRoot.textContent.includes("ссылку этой страницы"), "project-linked room must not tell user to share /r/demo-1");
  doc.getElementById("copyReviewerInviteBtn").click();
  assert(copied.includes("http://example.test:8765/p/demo") && !copied.includes("/r/demo-1"), "reviewer invite must use /p/demo");
  assert(copied.includes("связанные сессии ревью"), "reviewer invite must use project role instructions");
  doc.getElementById("copyAuthorInviteBtn").click();
  assert(copied.includes("http://example.test:8765/p/demo") && !copied.includes("/r/demo-1"), "author invite must use /p/demo");

  // Navigate to standalone /r/solo-1 via /sessions screen -> invites and hint still use /r/solo-1!
  byId.navSessionsScreenBtn.click();
  assert.strictEqual(win.location.pathname, "/sessions");
  const sessZone = doc.getElementById("overviewSessionsZone");
  sessZone.children[1].children[0].click();
  await new Promise(r => setTimeout(r, 10));
  assert.strictEqual(win.location.pathname, "/r/solo-1");
  doc.getElementById("copyReviewerInviteBtn").click();
  assert(copied.includes("http://example.test:8765/r/solo-1"), "standalone room invite keeps /r/solo-1");
})().catch(err => { console.error(err); process.exit(1); });
"""
        )

    def test_ui_delayed_create_responses_and_login_screen_sse_do_not_interrupt_current_user_work(
        self,
    ) -> None:
        """Session 2 P2 #3: delayed create 201/401 respects current open form & mode, and SSE preserves login input."""
        self._run_dashboard_node_harness(
            r"""
const { doc, byId } = makeDom();
let activeES = null;
function FakeES() { this.listeners = {}; activeES = this; }
FakeES.prototype.addEventListener = function(ev, fn) { (this.listeners[ev] = this.listeners[ev] || []).push(fn); };
FakeES.prototype.close = function() {};
FakeES.prototype.emit = function(ev, obj) { (this.listeners[ev] || []).forEach(fn => fn({ data: JSON.stringify(obj) })); };

const win = {
  location: { pathname: "/", origin: "http://example.test:8765" },
  history: { pushState(_s, _t, u) { win.location.pathname = u; } },
  addEventListener() {}
};

const pRead = {
  project_id: "p-read", title: "Readable Project", goal: "Public read", current_stage: "Stage 1",
  developer_client: "Antigravity", reviewer_client: "Codex", status: "active", phase: "developing",
  done_items: [], remaining_items: ["Stage 1"], deferred_items: [], review_count: 0, active_room_id: null,
  reviews: [], operator_messages: [], state_version: 1, event_seq: 3, updated_at: 90
};

let holdRoomCreate = null;
let holdProj401 = null;
let returnWrite401 = false;
let roomSeq = 0;

async function fetchMock(url, opts) {
  if (url === "/api/auth" && (!opts || !opts.method || opts.method === "GET")) {
    return { ok: true, status: 200, async json() { return { require_read_auth: false, authenticated: false }; } };
  }
  if (url === "/api/projects/p-read") {
    return { ok: true, status: 200, async json() { return { project: pRead }; } };
  }
  if (url === "/api/rooms" && opts && opts.method === "POST") {
    const b = JSON.parse(opts.body);
    if (holdRoomCreate === "hold") {
      await new Promise(res => { holdRoomCreate = res; });
    }
    if (returnWrite401) {
      return { ok: false, status: 401, async json() { return { error: "unauthorized" }; } };
    }
    roomSeq += 1;
    const created = {
      room_id: "r-bg-" + roomSeq, project_id: null, title: b.title, subtask: "",
      developer_client: "", reviewer_client: "", ball: "developer", work_state: "handed_off",
      turn_count: 0, event_seq: 30 + roomSeq, updated_at: 120 + roomSeq, ball_updated_at: 120 + roomSeq
    };
    return { ok: true, status: 201, async json() { return { room: created }; } };
  }
  if (url === "/api/projects" && opts && opts.method === "POST") {
    if (holdProj401 === "hold") {
      await new Promise(res => { holdProj401 = res; });
    }
    return { ok: false, status: 401, async json() { return { error: "unauthorized" }; } };
  }
  throw new Error("unexpected fetch: " + url);
}

vm.runInNewContext(uiCode, {
  window: win, document: doc, navigator: {}, EventSource: FakeES, fetch: fetchMock,
  setInterval: () => 1, setTimeout: () => 1,
  Date, Number, String, Boolean, Object, Array, Set, Map, Math, JSON, encodeURIComponent
});

(async () => {
  await new Promise(r => setTimeout(r, 10));
  activeES.emit("snapshot", { event_seq: 5, rooms: [], projects: [pRead] });

  // 1. Submit delayed room on /sessions -> switch to Project tab (/) and focus empty createProjTitleInput (0 chars typed!) -> must NOT close or redirect!
  byId.navSessionsScreenBtn.click();
  doc.getElementById("openCreateRoomBtn").click();
  let rt = doc.getElementById("createRoomTitleInput");
  rt.value = "Фоновая комната 1"; rt.trigger("input");
  holdRoomCreate = "hold";
  doc.getElementById("overviewCreatePanel").submit();
  await new Promise(r => setTimeout(r, 5));

  doc.getElementById("createModeProjectTab").click();
  assert.strictEqual(win.location.pathname, "/");
  const emptyProjTitle = doc.getElementById("createProjTitleInput");
  emptyProjTitle.focus();
  assert.strictEqual(emptyProjTitle.value, "", "second draft is completely empty");

  let release = holdRoomCreate; holdRoomCreate = null; release();
  await new Promise(r => setTimeout(r, 10));
  assert.strictEqual(win.location.pathname, "/", "delayed room 201 must not redirect when user switched to empty project tab");
  assert(doc.getElementById("overviewCreatePanel"), "create panel must stay open on project mode");
  assert.strictEqual(doc.activeElement, doc.getElementById("createProjTitleInput"), "focus stays in project title input");

  // 2. Switch to Room tab (/sessions), submit delayed room -> click "Закрыть" -> delayed 201 updates /sessions list WITHOUT redirecting to /r/...!
  doc.getElementById("createModeRoomTab").click();
  assert.strictEqual(win.location.pathname, "/sessions");
  assert(doc.getElementById("overviewSessionsZone").textContent.includes("Фоновая комната 1"), "background room added to /sessions list");
  rt = doc.getElementById("createRoomTitleInput");
  rt.value = "Фоновая комната 2"; rt.trigger("input");
  holdRoomCreate = "hold";
  doc.getElementById("overviewCreatePanel").submit();
  await new Promise(r => setTimeout(r, 5));

  doc.getElementById("closeCreatePanelBtn").click();
  assert.strictEqual(doc.getElementById("overviewCreatePanel"), null);
  release = holdRoomCreate; holdRoomCreate = null; release();
  await new Promise(r => setTimeout(r, 10));
  assert.strictEqual(win.location.pathname, "/sessions", "delayed room 201 after closing panel must stay on /sessions");
  assert(doc.getElementById("overviewSessionsZone").textContent.includes("Фоновая комната 2"), "second background room added to list");

  // 3. Switch to Projects (/), submit delayed project (will 401) -> navigate to readable /p/p-read -> delayed 401 must NOT hijack /p/p-read with login screen!
  byId.navProjectsScreenBtn.click();
  doc.getElementById("openCreateProjectBtn").click();
  const pt = doc.getElementById("createProjTitleInput");
  const pg = doc.getElementById("createProjGoalInput");
  pt.value = "Черновик 401"; pt.trigger("input");
  pg.value = "Цель 401"; pg.trigger("input");
  holdProj401 = "hold";
  doc.getElementById("overviewCreatePanel").submit();
  await new Promise(r => setTimeout(r, 5));

  doc.getElementById("projectCard_p-read").click();
  await new Promise(r => setTimeout(r, 10));
  assert.strictEqual(win.location.pathname, "/p/p-read");

  release = holdProj401; holdProj401 = null; release();
  await new Promise(r => setTimeout(r, 10));
  assert.strictEqual(win.location.pathname, "/p/p-read");
  assert.strictEqual(doc.getElementById("authLoginCard"), null, "delayed 401 must not replace readable /p/p-read with login screen");
  assert(byId.appRoot.textContent.includes("Readable Project"));

  // 4. Normal 401 on open form shows login screen, preserves draft, and SSE room_update on login screen does NOT wipe typed token!
  byId.navSessionsScreenBtn.click();
  doc.getElementById("openCreateRoomBtn").click();
  rt = doc.getElementById("createRoomTitleInput");
  rt.value = "Сохраняемый черновик"; rt.trigger("input");
  returnWrite401 = true;
  doc.getElementById("overviewCreatePanel").submit();
  await new Promise(r => setTimeout(r, 10));

  const loginCardBefore = doc.getElementById("authLoginCard");
  const tokenInput = doc.getElementById("authTokenInput");
  assert(loginCardBefore && tokenInput, "normal 401 on active form opens login screen");
  tokenInput.focus();
  tokenInput.value = "typed-secret-halfway";
  tokenInput.trigger("input");

  activeES.emit("room_update", { event_seq: 99, project: Object.assign({}, pRead, { event_seq: 99 }) });
  assert.strictEqual(doc.getElementById("authLoginCard"), loginCardBefore, "SSE must not tear down open login card");
  assert.strictEqual(doc.getElementById("authTokenInput").value, "typed-secret-halfway", "SSE must not wipe typed login token");
  assert.strictEqual(doc.activeElement, tokenInput, "login input keeps focus across SSE");
})().catch(err => { console.error(err); process.exit(1); });
"""
        )

    def test_ui_project_summary_fallback_on_delayed_or_503_detail_and_history_tab_restoration(
        self,
    ) -> None:
        """Session 2 P2 #4 & P3 #3: summary fallback on 503 + deduplicated GET, and Back/Forward + '← К проекту' tab restore."""
        self._run_dashboard_node_harness(
            r"""
const { doc, byId } = makeDom();
function countOccurrences(haystack, needle) {
  return String(haystack || "").split(needle).length - 1;
}

let activeES = null;
function FakeES() { this.listeners = {}; activeES = this; }
FakeES.prototype.addEventListener = function(ev, fn) { (this.listeners[ev] = this.listeners[ev] || []).push(fn); };
FakeES.prototype.close = function() {};
FakeES.prototype.emit = function(ev, obj) { (this.listeners[ev] || []).forEach(fn => fn({ data: JSON.stringify(obj) })); };

const histEntries = [{ state: null, url: "/" }];
let histIdx = 0;
const winListeners = {};
const win = {
  location: { pathname: "/", origin: "http://example.test:8765" },
  history: {
    get state() { return histEntries[histIdx].state; },
    pushState(st, _t, u) {
      histEntries.splice(histIdx + 1);
      histEntries.push({ state: st, url: u });
      histIdx = histEntries.length - 1;
      win.location.pathname = u;
    },
    replaceState(st, _t, u) {
      histEntries[histIdx] = { state: st, url: u };
      win.location.pathname = u;
    },
    back() {
      assert(histIdx > 0, "cannot go back past start");
      histIdx -= 1;
      win.location.pathname = histEntries[histIdx].url;
      (winListeners.popstate || []).forEach(fn => fn({ state: histEntries[histIdx].state }));
    },
    forward() {
      assert(histIdx + 1 < histEntries.length, "cannot go forward past end");
      histIdx += 1;
      win.location.pathname = histEntries[histIdx].url;
      (winListeners.popstate || []).forEach(fn => fn({ state: histEntries[histIdx].state }));
    }
  },
  addEventListener(ev, fn) { (winListeners[ev] = winListeners[ev] || []).push(fn); }
};

const r1Summary = {
  room_id: "r-h1", project_id: "p-hist", review_number: 1, is_final_review: false,
  title: "Review 1", subtask: "Arch", developer_client: "Antigravity", reviewer_client: "Codex",
  ball: "done", work_state: "done", turn_count: 2, event_seq: 10, updated_at: 100, ball_updated_at: 100,
  latest_turn: { seq: 2, actor: "reviewer", client_name: "Codex", action: "done", ball_after: "done", summary_primary: "R1_LATEST_SUMMARY", summary_next: "Proceed", created_at: 100 },
  latest_operator_message: { id: 3, room_id: "r-h1", after_turn_seq: 1, kind: "operator", target_role: "both", author_name: "Оператор", text: "R1_OP_NOTE", created_at: 95 }
};
const r2Summary = {
  room_id: "r-h2", project_id: "p-hist", review_number: 2, is_final_review: false,
  title: "Review 2", subtask: "Impl", developer_client: "Antigravity", reviewer_client: "Codex",
  ball: "reviewer", work_state: "in_progress", turn_count: 1, event_seq: 15, updated_at: 150, ball_updated_at: 150, ball_claimed_at: 150,
  latest_turn: { seq: 1, actor: "developer", client_name: "Antigravity", action: "review", ball_after: "reviewer", summary_primary: "R2_TURN1_SUMMARY", summary_next: "Review", created_at: 150 },
  latest_operator_message: null
};
const pSummary = {
  project_id: "p-hist", title: "History Project", goal: "Test fallback & popstate", current_stage: "Impl",
  developer_client: "Antigravity", reviewer_client: "Codex", status: "active", phase: "in_review",
  done_items: ["Arch"], remaining_items: ["Impl"], deferred_items: [], review_count: 2,
  active_room_id: "r-h2", active_room: r2Summary, latest_room: r2Summary,
  state_version: 3, event_seq: 15, updated_at: 150
};

const r1Full = Object.assign({}, r1Summary, {
  turns: [
    { seq: 1, actor: "developer", client_name: "Antigravity", action: "review", ball_after: "reviewer", summary_primary: "R1_TURN1_FULL", summary_next: "Check", details: "R1_D1", created_at: 90 },
    { seq: 2, actor: "reviewer", client_name: "Codex", action: "done", ball_after: "done", summary_primary: "R1_LATEST_SUMMARY", summary_next: "Proceed", details: "R1_D2", created_at: 100 }
  ],
  operator_messages: [r1Summary.latest_operator_message]
});
const r2Full = Object.assign({}, r2Summary, {
  turns: [
    { seq: 1, actor: "developer", client_name: "Antigravity", action: "review", ball_after: "reviewer", summary_primary: "R2_TURN1_SUMMARY", summary_next: "Review", details: "R2_D1", created_at: 150 }
  ],
  operator_messages: []
});

let holdProjGet = "hold503";
async function fetchMock(url) {
  if (url === "/api/auth") return { ok: true, status: 200, async json() { return { require_read_auth: false, authenticated: true }; } };
  if (url === "/api/projects/p-hist") {
    if (holdProjGet === "hold503") {
      await new Promise(res => { holdProjGet = res; });
      return { ok: false, status: 503, async json() { return { error: "unavailable" }; } };
    }
    if (holdProjGet === "fail503") {
      return { ok: false, status: 503, async json() { return { error: "unavailable" }; } };
    }
    return {
      ok: true, status: 200,
      async json() {
        return { project: Object.assign({}, pSummary, { reviews: [r2Full, r1Full], operator_messages: [r1Summary.latest_operator_message] }) };
      }
    };
  }
  if (url === "/api/rooms/r-h1") {
    return { ok: true, status: 200, async json() { return { room: r1Full }; } };
  }
  throw new Error("unexpected fetch: " + url);
}

vm.runInNewContext(uiCode, {
  window: win, document: doc, navigator: {}, EventSource: FakeES, fetch: fetchMock,
  setInterval: () => 1, setTimeout: () => 1,
  Date, Number, String, Boolean, Object, Array, Set, Map, Math, JSON, encodeURIComponent
});

(async () => {
  await new Promise(r => setTimeout(r, 10));
  activeES.emit("snapshot", { event_seq: 15, rooms: [r1Summary, r2Summary], projects: [pSummary] });

  // 1. Click Session #1 chip while GET is held -> summary turn & operator message render immediately!
  doc.getElementById("linkedSessionChip_p-hist_1").click();
  assert(byId.appRoot.textContent.includes("R1_LATEST_SUMMARY"), "Session #1 latest_turn visible while GET is pending");
  assert(byId.appRoot.textContent.includes("R1_OP_NOTE"), "Session #1 latest_operator_message visible while GET is pending");

  // Release GET with 503 -> warning says "Показана актуальная сводка", and both #1 and #2 show their summary turns!
  const rel503 = holdProjGet; holdProjGet = "fail503"; rel503();
  await new Promise(r => setTimeout(r, 10));
  assert(byId.appRoot.textContent.includes("Показана актуальная сводка"), "503 fallback warning shown");
  assert(byId.appRoot.textContent.includes("R1_LATEST_SUMMARY"), "Session #1 summary stays visible after 503");
  assert(byId.appRoot.textContent.includes("R1_OP_NOTE"), "Session #1 operator note stays visible after 503");

  doc.getElementById("reviewTab_2").click();
  assert(byId.appRoot.textContent.includes("R2_TURN1_SUMMARY"), "Session #2 latest_turn visible after 503");

  // Now let GET succeed (200) -> full history loads with zero duplicates!
  holdProjGet = "ok200";
  doc.getElementById("reviewTab_1").click();
  activeES.emit("room_update", { event_seq: 15, project: pSummary });
  await new Promise(r => setTimeout(r, 10));
  assert(byId.appRoot.textContent.includes("R1_TURN1_FULL"), "full turn 1 loaded on 200");
  assert.strictEqual(countOccurrences(byId.appRoot.textContent, "R1_LATEST_SUMMARY"), 1, "turn 2 not duplicated after 200");
  assert.strictEqual(countOccurrences(byId.appRoot.textContent, "R1_OP_NOTE"), 1, "operator message not duplicated after 200");

  // Emit newer SSE turn #2 for Session #2 while subsequent GET returns 503 -> Session #2 shows BOTH R2_TURN1_SUMMARY and R2_TURN2_SSE!
  holdProjGet = "fail503";
  const r2Turn2Sse = Object.assign({}, r2Summary, {
    turn_count: 2, ball: "developer", work_state: "handed_off", event_seq: 20,
    latest_turn: { seq: 2, actor: "reviewer", client_name: "Codex", action: "return", ball_after: "developer", summary_primary: "R2_TURN2_SSE", summary_next: "Fix", created_at: 180 }
  });
  activeES.emit("room_update", {
    event_seq: 20,
    room: r2Turn2Sse,
    project: Object.assign({}, pSummary, { event_seq: 20, active_room: r2Turn2Sse, latest_room: r2Turn2Sse })
  });
  await new Promise(r => setTimeout(r, 10));
  doc.getElementById("reviewTab_2").click();
  assert(byId.appRoot.textContent.includes("R2_TURN1_SUMMARY") && byId.appRoot.textContent.includes("R2_TURN2_SSE"), "both prior turn and new SSE latest_turn preserved on Session #2");

  // 2. Navigation history & "← К проекту":
  holdProjGet = "ok200";
  byId.homeBtn.click();
  // Visit A: open Session #1 from Home
  doc.getElementById("linkedSessionChip_p-hist_1").click();
  await new Promise(r => setTimeout(r, 10));
  assert(byId.appRoot.textContent.includes("Просмотр архива Ревью № 1"), "Visit A is on Session #1");

  // Go Home, then Visit B: click Project card itself (opens Session #2)
  byId.homeBtn.click();
  doc.getElementById("projectCard_p-hist").click();
  await new Promise(r => setTimeout(r, 10));
  assert(byId.appRoot.textContent.includes("Ревью № 2 · переходы"), "Visit B is on active Session #2");

  // Two Browser Back presses -> back to Home, then back to Visit A (/p/p-hist on Session #1)!
  win.history.back();
  assert.strictEqual(win.location.pathname, "/");
  win.history.back();
  await new Promise(r => setTimeout(r, 10));
  assert.strictEqual(win.location.pathname, "/p/p-hist");
  assert(byId.appRoot.textContent.includes("Просмотр архива Ревью № 1"), "Browser Back x2 must restore Session #1");

  // Two Browser Forward presses -> restores Visit B (/p/p-hist on Session #2)!
  win.history.forward();
  win.history.forward();
  await new Promise(r => setTimeout(r, 10));
  assert(byId.appRoot.textContent.includes("Ревью № 2 · переходы"), "Browser Forward x2 must restore Session #2");

  // Switch to Session #1 tab, open direct room page /r/r-h1, and click "← К проекту" -> stays on Session #1!
  doc.getElementById("reviewTab_1").click();
  findBtnByText(byId.appRoot, "Сессия /r/r-h1").click();
  await new Promise(r => setTimeout(r, 10));
  assert.strictEqual(win.location.pathname, "/r/r-h1");
  findBtnByText(byId.appRoot, "← К проекту").click();
  await new Promise(r => setTimeout(r, 10));
  assert.strictEqual(win.location.pathname, "/p/p-hist");
  assert(byId.appRoot.textContent.includes("Просмотр архива Ревью № 1"), "'← К проекту' from /r/r-h1 must preserve Session #1 selection");
})().catch(err => { console.error(err); process.exit(1); });
"""
        )

    def test_ui_overview_done_filter_shows_only_completed_projects_and_standalone_sessions(
        self,
    ) -> None:
        """Start-page 'Только завершённые' filter shows only completed projects and closed standalone sessions."""
        self._run_dashboard_node_harness(
            r"""
const { doc, byId } = makeDom();
let activeES = null;
function FakeES() { this.listeners = {}; activeES = this; }
FakeES.prototype.addEventListener = function(ev, fn) { (this.listeners[ev] = this.listeners[ev] || []).push(fn); };
FakeES.prototype.close = function() {};
FakeES.prototype.emit = function(ev, obj) { (this.listeners[ev] || []).forEach(fn => fn({ data: JSON.stringify(obj) })); };

const win = {
  location: { pathname: "/", origin: "http://example.test:8765" },
  history: { pushState(_s, _t, u) { win.location.pathname = u; } },
  addEventListener() {}
};

async function fetchMock(url) {
  if (url === "/api/auth") return { ok: true, status: 200, async json() { return { require_read_auth: false, authenticated: true }; } };
  throw new Error("unexpected fetch: " + url);
}

vm.runInNewContext(uiCode, {
  window: win, document: doc, navigator: {}, EventSource: FakeES, fetch: fetchMock,
  setInterval: () => 1, setTimeout: () => 1,
  Date, Number, String, Boolean, Object, Array, Set, Map, Math, JSON, encodeURIComponent
});

const rActLinkedDone = {
  room_id: "r-act-1", project_id: "p-act", review_number: 1, is_final_review: false,
  title: "LINKED_DONE_IN_ACTIVE_PROJ", subtask: "Stage 1", developer_client: "Antigravity", reviewer_client: "Codex",
  ball: "done", work_state: "done", turn_count: 2, event_seq: 10, updated_at: 100, ball_updated_at: 100
};
const rActLinkedOpen = {
  room_id: "r-act-2", project_id: "p-act", review_number: 2, is_final_review: false,
  title: "LINKED_OPEN_IN_ACTIVE_PROJ", subtask: "Stage 2", developer_client: "Antigravity", reviewer_client: "Codex",
  ball: "reviewer", work_state: "in_progress", turn_count: 1, event_seq: 12, updated_at: 120, ball_updated_at: 120
};
const pActive = {
  project_id: "p-act", title: "ACTIVE_PROJECT_CARD", goal: "G1", current_stage: "Stage 2",
  developer_client: "Antigravity", reviewer_client: "Codex", status: "active", phase: "in_review",
  done_items: ["Stage 1"], remaining_items: ["Stage 2"], deferred_items: [], review_count: 2,
  active_room_id: "r-act-2", active_room: rActLinkedOpen, latest_room: rActLinkedOpen,
  state_version: 2, event_seq: 12, updated_at: 120
};

const rDoneLinked = {
  room_id: "r-done-1", project_id: "p-done", review_number: 1, is_final_review: true,
  title: "LINKED_IN_DONE_PROJ", subtask: "Final", developer_client: "Antigravity", reviewer_client: "Codex",
  ball: "done", work_state: "done", turn_count: 2, event_seq: 14, updated_at: 140, ball_updated_at: 140
};
const pDone = {
  project_id: "p-done", title: "COMPLETED_PROJECT_CARD", goal: "G2", current_stage: "",
  developer_client: "Antigravity", reviewer_client: "Codex", status: "completed", phase: "completed",
  completed_by: "reviewer", approved_by_reviewer: true, completion_summary: "Approved",
  done_items: ["All"], remaining_items: [], deferred_items: [], review_count: 1,
  active_room_id: null, active_room: null, latest_room: rDoneLinked,
  state_version: 3, event_seq: 14, updated_at: 140, completed_at: 140
};

const rSoloActive = {
  room_id: "r-solo-act", project_id: null, title: "ACTIVE_SOLO_CARD", subtask: "PR",
  developer_client: "Antigravity", reviewer_client: "Codex", ball: "reviewer", work_state: "in_progress",
  turn_count: 1, event_seq: 15, updated_at: 150, ball_updated_at: 150
};
const rSoloDone = {
  room_id: "r-solo-done", project_id: null, title: "COMPLETED_SOLO_CARD", subtask: "Done PR",
  developer_client: "Antigravity", reviewer_client: "Codex", ball: "done", work_state: "done",
  turn_count: 2, event_seq: 16, updated_at: 160, ball_updated_at: 160
};

(async () => {
  await new Promise(r => setTimeout(r, 10));

  // 1. Mixed active + completed items: Projects screen (/) counts and filters ONLY projects; Sessions screen (/sessions) counts and filters ONLY standalone sessions
  activeES.emit("snapshot", {
    event_seq: 20,
    rooms: [rActLinkedDone, rActLinkedOpen, rDoneLinked, rSoloActive, rSoloDone],
    projects: [pActive, pDone]
  });

  assert.strictEqual(doc.getElementById("filterActiveBtn").textContent, "Только активные (1)");
  assert.strictEqual(doc.getElementById("filterDoneBtn").textContent, "Только завершённые (1)");
  assert.strictEqual(doc.getElementById("filterAllBtn").textContent, "Все (2)");

  doc.getElementById("filterDoneBtn").click();
  assert(byId.appRoot.textContent.includes("Завершённые проекты"), "projects heading switches to completed projects");

  const projText = doc.getElementById("overviewProjectsZone").textContent;
  assert(projText.includes("COMPLETED_PROJECT_CARD"), "completed project shown");
  assert(projText.includes("завершено: 1 · активных: 1"), "project zone pill shows completed count first");
  assert(!projText.includes("ACTIVE_PROJECT_CARD"), "active project hidden under done filter");

  // Switch to /sessions: filter on /sessions starts independently on "active", then switches to "done"
  doc.getElementById("screenSessionsBtn").click();
  assert.strictEqual(doc.getElementById("filterActiveBtn").textContent, "Только активные (1)");
  assert.strictEqual(doc.getElementById("filterDoneBtn").textContent, "Только завершённые (1)");
  assert.strictEqual(doc.getElementById("filterAllBtn").textContent, "Все (2)");
  assert(doc.getElementById("overviewSessionsZone").textContent.includes("ACTIVE_SOLO_CARD"), "/sessions keeps its independent default active filter");

  doc.getElementById("filterDoneBtn").click();
  assert(byId.appRoot.textContent.includes("Завершённые разовые сессии"), "sessions heading switches to completed standalone sessions");
  const sessText = doc.getElementById("overviewSessionsZone").textContent;
  assert(sessText.includes("COMPLETED_SOLO_CARD"), "completed standalone session shown");
  assert(sessText.includes("завершено: 1 · активных: 1"), "sessions zone pill shows completed count first");
  assert(!sessText.includes("ACTIVE_SOLO_CARD"), "active standalone session hidden under done filter");
  assert(!sessText.includes("LINKED_DONE_IN_ACTIVE_PROJ") && !sessText.includes("LINKED_IN_DONE_PROJ"), "project-linked sessions never leak into standalone screen");

  // 2. Empty completed state when only active items exist -> honest message + "Показать активные (1)" on each screen
  const win2 = {
    location: { pathname: "/", origin: "http://example.test:8765" },
    history: { pushState(_s, _t, u) { win2.location.pathname = u; } },
    addEventListener() {}
  };
  const dom2 = makeDom();
  let es2 = null;
  function FakeES2() { this.listeners = {}; es2 = this; }
  FakeES2.prototype.addEventListener = function(ev, fn) { (this.listeners[ev] = this.listeners[ev] || []).push(fn); };
  FakeES2.prototype.close = function() {};
  FakeES2.prototype.emit = function(ev, obj) { (this.listeners[ev] || []).forEach(fn => fn({ data: JSON.stringify(obj) })); };
  vm.runInNewContext(uiCode, {
    window: win2, document: dom2.doc, navigator: {}, EventSource: FakeES2, fetch: fetchMock,
    setInterval: () => 1, setTimeout: () => 1,
    Date, Number, String, Boolean, Object, Array, Set, Map, Math, JSON, encodeURIComponent
  });
  await new Promise(r => setTimeout(r, 10));
  es2.emit("snapshot", { event_seq: 5, rooms: [rSoloActive], projects: [pActive] });

  dom2.doc.getElementById("filterDoneBtn").click();
  assert(dom2.doc.getElementById("overviewProjectsZone").textContent.includes("Завершённых проектов пока нет (активных: 1)."));
  findBtnByText(dom2.doc.getElementById("overviewProjectsZone"), "Показать активные (1)").click();
  assert(dom2.doc.getElementById("overviewProjectsZone").textContent.includes("ACTIVE_PROJECT_CARD"));

  dom2.doc.getElementById("screenSessionsBtn").click();
  dom2.doc.getElementById("filterDoneBtn").click();
  assert(dom2.doc.getElementById("overviewSessionsZone").textContent.includes("Завершённых разовых сессий пока нет (активных: 1)."));
  findBtnByText(dom2.doc.getElementById("overviewSessionsZone"), "Показать активные (1)").click();
  assert(dom2.doc.getElementById("overviewSessionsZone").textContent.includes("ACTIVE_SOLO_CARD"));

  // 3. When only completed items exist on default "active" filter, "Показать завершённые (1)" switches directly to "done" filter
  const win3 = {
    location: { pathname: "/", origin: "http://example.test:8765" },
    history: { pushState(_s, _t, u) { win3.location.pathname = u; } },
    addEventListener() {}
  };
  const dom3 = makeDom();
  let es3 = null;
  function FakeES3() { this.listeners = {}; es3 = this; }
  FakeES3.prototype.addEventListener = function(ev, fn) { (this.listeners[ev] = this.listeners[ev] || []).push(fn); };
  FakeES3.prototype.close = function() {};
  FakeES3.prototype.emit = function(ev, obj) { (this.listeners[ev] || []).forEach(fn => fn({ data: JSON.stringify(obj) })); };
  vm.runInNewContext(uiCode, {
    window: win3, document: dom3.doc, navigator: {}, EventSource: FakeES3, fetch: fetchMock,
    setInterval: () => 1, setTimeout: () => 1,
    Date, Number, String, Boolean, Object, Array, Set, Map, Math, JSON, encodeURIComponent
  });
  await new Promise(r => setTimeout(r, 10));
  es3.emit("snapshot", { event_seq: 6, rooms: [rDoneLinked], projects: [pDone] });
  findBtnByText(dom3.doc.getElementById("overviewProjectsZone"), "Показать завершённые (1)").click();
  assert(dom3.byId.appRoot.textContent.includes("Завершённые проекты"));
  assert(dom3.doc.getElementById("overviewProjectsZone").textContent.includes("COMPLETED_PROJECT_CARD"));
  dom3.doc.getElementById("screenSessionsBtn").click();
  dom3.doc.getElementById("filterDoneBtn").click();
  assert(dom3.doc.getElementById("overviewSessionsZone").textContent.includes("Завершённых разовых сессий пока нет."));
})().catch(err => { console.error(err); process.exit(1); });
"""
        )

    def test_ui_unified_project_feed_deduplicates_messages_and_attributes_historical_participants_per_chapter(
        self,
    ) -> None:
        """Unified 'Всё общение' deduplicates project/room operator_messages, preserves historical participants, and strips '· Ревью № k'."""
        with tempfile.TemporaryDirectory() as tmp:
            store = ReviewStore(Path(tmp) / "unified_dedup.db")
            store.create_project(
                {
                    "project_id": "p-dedup",
                    "title": "DemoProj",
                    "goal": "Unified feed check",
                    "developer_client": "Antigravity",
                    "reviewer_client": "RevOne",
                    "remaining_items": ["Stage 1", "Stage 2"],
                    "initial_message": "PRE_R1_MSG_FOR_REV1",
                    "initial_message_target": "reviewer",
                }
            )
            # Open Review #1 with default auto-title ("DemoProj · Ревью № 1") so we test trailing suffix deduplication!
            r1 = store.start_project_review(
                "p-dedup",
                {
                    "room_id": "r-d1",
                    "expected_state_version": 1,
                    "done_items": ["Stage 1"],
                    "remaining_items": ["Stage 2"],
                    "initial_turn": {
                        "summary_primary": "R1_T1_SUM",
                        "summary_next": "Check R1",
                        "details": "R1_T1_DET",
                    },
                },
            )["room"]
            self.assertTrue(r1["title"].endswith("· Ревью № 1"))
            store.add_project_operator_message(
                "p-dedup",
                {"text": "IN_R1_MSG_A", "target_role": "reviewer"},
            )
            store.add_project_operator_message(
                "p-dedup",
                {"text": "IN_R1_MSG_B", "target_role": "author"},
            )
            store.add_turn(
                "r-d1",
                {
                    "actor": "reviewer",
                    "client_name": "RevOne",
                    "expected_turn_seq": 1,
                    "seen_operator_msg_id": 3,
                    "action": "done",
                    "summary_primary": "R1_T2_APPROVED",
                    "summary_next": "Move to Stage 2",
                },
            )

            # Between Review #1 and Review #2: two messages before RevTwo joins and reviews Stage 2
            store.add_project_operator_message(
                "p-dedup",
                {"text": "BETWEEN_1_2_MSG_X", "target_role": "reviewer"},
            )
            store.add_project_operator_message(
                "p-dedup",
                {"text": "BETWEEN_1_2_MSG_Y", "target_role": "both"},
            )
            store.join_project("p-dedup", {"role": "reviewer", "client_name": "RevTwo"})
            store.start_project_review(
                "p-dedup",
                {
                    "room_id": "r-d2",
                    "expected_state_version": 3,
                    "title": "Сессия № 2 · Схема API",
                    "done_items": ["Stage 1", "Stage 2"],
                    "remaining_items": ["Polish"],
                    "initial_turn": {
                        "summary_primary": "R2_T1_SUM",
                        "summary_next": "Check R2",
                    },
                },
            )
            store.add_turn(
                "r-d2",
                {
                    "actor": "reviewer",
                    "client_name": "RevTwo",
                    "expected_turn_seq": 1,
                    "seen_operator_msg_id": 5,
                    "action": "done",
                    "summary_primary": "R2_T2_APPROVED",
                    "summary_next": "Polish next",
                },
            )

            # Open tail after Review #2 with reviewer renamed to RevThree
            store.join_project("p-dedup", {"role": "reviewer", "client_name": "RevThree"})
            store.add_project_operator_message(
                "p-dedup",
                {"text": "TAIL_AFTER_R2_MSG", "target_role": "reviewer"},
            )
            proj_full = store.get_project("p-dedup")
            assert proj_full is not None
            proj_json = json.dumps(proj_full, ensure_ascii=False)

        self._run_dashboard_node_harness(
            f"const PROJ_FULL = {proj_json};\n"
            + r"""
const { doc, byId } = makeDom();
function countOcc(hay, needle) { return String(hay || "").split(needle).length - 1; }
function findNodesByClass(node, cls, acc) {
  const out = acc || [];
  if (!node) return out;
  if (String(node.className || "").split(/\s+/).includes(cls)) out.push(node);
  (node.children || []).forEach(c => findNodesByClass(c, cls, out));
  return out;
}

let activeES = null;
function FakeES() { this.listeners = {}; activeES = this; }
FakeES.prototype.addEventListener = function(ev, fn) { (this.listeners[ev] = this.listeners[ev] || []).push(fn); };
FakeES.prototype.close = function() {};

const win = {
  location: { pathname: "/p/p-dedup", origin: "http://example.test:8765" },
  history: { pushState(_s, _t, u) { win.location.pathname = u; } },
  addEventListener() {}
};

async function fetchMock(url) {
  if (url === "/api/auth") return { ok: true, status: 200, async json() { return { require_read_auth: false, authenticated: true }; } };
  if (url === "/api/projects/p-dedup") return { ok: true, status: 200, async json() { return { project: PROJ_FULL }; } };
  throw new Error("unexpected fetch: " + url);
}

vm.runInNewContext(uiCode, {
  window: win, document: doc, navigator: {}, EventSource: FakeES, fetch: fetchMock,
  setInterval: () => 1, setTimeout: () => 1,
  Date, Number, String, Boolean, Object, Array, Set, Map, Math, JSON, encodeURIComponent
});

(async () => {
  await new Promise(r => setTimeout(r, 15));
  const txt = byId.appRoot.textContent;

  // 1. Default tab is "Всё общение" and renders both chapters + all messages ONCE each!
  assert(doc.getElementById("reviewTab_all").className.includes("active"), "reviewTab_all active by default");
  ["PRE_R1_MSG_FOR_REV1", "IN_R1_MSG_A", "IN_R1_MSG_B", "BETWEEN_1_2_MSG_X", "BETWEEN_1_2_MSG_Y", "TAIL_AFTER_R2_MSG", "R1_T1_SUM", "R2_T1_SUM"].forEach(tok => {
    assert.strictEqual(countOcc(txt, tok), 1, tok + " must appear exactly once in unified feed");
  });

  // 2. Historical recipient attribution per chapter / boundary / open tail:
  const userCards = findNodesByClass(doc.getElementById("projectUnifiedFeed"), "turn-user-msg");
  const cardFor = (tok) => userCards.find(c => c.textContent.includes(tok)).textContent;
  assert(cardFor("PRE_R1_MSG_FOR_REV1").includes("Ревьюеру (RevOne)"), "pre-R1 message attributed to R1 reviewer RevOne");
  assert(cardFor("IN_R1_MSG_A").includes("Ревьюеру (RevOne)"), "in-R1 message attributed to RevOne");
  assert(cardFor("BETWEEN_1_2_MSG_X").includes("Ревьюеру (RevTwo)"), "between-R1-R2 message attributed to next session R2 reviewer RevTwo");
  assert(cardFor("TAIL_AFTER_R2_MSG").includes("Ревьюеру (RevThree)"), "open tail message attributed to current project reviewer RevThree");

  // 3. Default title "DemoProj · Ревью № 1" and custom "Сессия № 2 · Схема API" do NOT repeat session numbers:
  const ch1Text = doc.getElementById("projectChapter_r-d1").children[0].textContent;
  const ch2Text = doc.getElementById("projectChapter_r-d2").children[0].textContent;
  assert.strictEqual(countOcc(ch1Text, "Ревью № 1"), 1, "default '· Ревью № 1' suffix must not repeat");
  assert(ch2Text.includes("Схема API") && !ch2Text.includes("Сессия № 2"), "leading 'Сессия № 2 ·' stripped cleanly");
})().catch(err => { console.error(err); process.exit(1); });
"""
        )

    def test_ui_unified_project_feed_order_toggle_reverses_chapters_and_same_timestamp_messages_keeping_headers_on_top(
        self,
    ) -> None:
        """Order toggle flips chapters, turns, and multiple same-timestamp messages while keeping headers above each chapter."""
        with tempfile.TemporaryDirectory() as tmp:
            # Freeze clock at identical timestamp 1000.0 for EVERY event so ordering relies purely on structural keys!
            store = ReviewStore(Path(tmp) / "same_ts.db", clock=lambda: 1000.0)
            store.create_project(
                {
                    "project_id": "p-ord",
                    "title": "OrderProj",
                    "goal": "Same timestamp order",
                    "developer_client": "Antigravity",
                    "reviewer_client": "Codex",
                    "remaining_items": ["S1", "S2"],
                }
            )
            store.add_project_operator_message("p-ord", {"text": "M_PRE_1"})
            store.add_project_operator_message("p-ord", {"text": "M_PRE_2"})
            store.start_project_review(
                "p-ord",
                {
                    "room_id": "r-o1",
                    "expected_state_version": 1,
                    "done_items": ["S1"],
                    "remaining_items": ["S2"],
                    "initial_turn": {
                        "summary_primary": "T_R1_1",
                        "summary_next": "N1",
                    },
                },
            )
            store.add_project_operator_message("p-ord", {"text": "M_R1_A"})
            store.add_project_operator_message("p-ord", {"text": "M_R1_B"})
            store.add_turn(
                "r-o1",
                {
                    "actor": "reviewer",
                    "client_name": "Codex",
                    "expected_turn_seq": 1,
                    "seen_operator_msg_id": 4,
                    "action": "done",
                    "summary_primary": "T_R1_2",
                    "summary_next": "Next",
                },
            )
            store.add_project_operator_message("p-ord", {"text": "M_MID_1"})
            store.add_project_operator_message("p-ord", {"text": "M_MID_2"})
            store.start_project_review(
                "p-ord",
                {
                    "room_id": "r-o2",
                    "expected_state_version": 3,
                    "done_items": ["S1", "S2"],
                    "remaining_items": ["S3"],
                    "initial_turn": {
                        "summary_primary": "T_R2_1",
                        "summary_next": "N2",
                    },
                },
            )
            store.add_turn(
                "r-o2",
                {
                    "actor": "reviewer",
                    "client_name": "Codex",
                    "expected_turn_seq": 1,
                    "seen_operator_msg_id": 6,
                    "action": "done",
                    "summary_primary": "T_R2_2",
                    "summary_next": "Next",
                },
            )
            store.add_project_operator_message("p-ord", {"text": "M_TAIL_1"})
            store.add_project_operator_message("p-ord", {"text": "M_TAIL_2"})
            proj_json = json.dumps(store.get_project("p-ord"), ensure_ascii=False)

        self._run_dashboard_node_harness(
            f"const PROJ_ORD = {proj_json};\n"
            + r"""
const { doc, byId } = makeDom();
function assertStrictlyOrdered(hay, tokens, label) {
  let prev = -1;
  tokens.forEach(tok => {
    const idx = hay.indexOf(tok);
    assert(idx >= 0, label + ": missing token " + tok);
    assert(idx > prev, label + ": token " + tok + " out of order (idx=" + idx + ", prev=" + prev + ")");
    prev = idx;
  });
}

function FakeES() { this.listeners = {}; }
FakeES.prototype.addEventListener = function() {};
FakeES.prototype.close = function() {};

const win = {
  location: { pathname: "/p/p-ord", origin: "http://example.test:8765" },
  history: { pushState(_s, _t, u) { win.location.pathname = u; } },
  addEventListener() {}
};

async function fetchMock(url) {
  if (url === "/api/auth") return { ok: true, status: 200, async json() { return { require_read_auth: false, authenticated: true }; } };
  if (url === "/api/projects/p-ord") return { ok: true, status: 200, async json() { return { project: PROJ_ORD }; } };
  throw new Error("unexpected fetch: " + url);
}

vm.runInNewContext(uiCode, {
  window: win, document: doc, navigator: {}, EventSource: FakeES, fetch: fetchMock,
  setInterval: () => 1, setTimeout: () => 1,
  Date, Number, String, Boolean, Object, Array, Set, Map, Math, JSON, encodeURIComponent
});

(async () => {
  await new Promise(r => setTimeout(r, 15));

  // Default "Свежие сверху" (desc): newest blocks & newest entries first, while chapter headers stay above their chapters!
  const descText = doc.getElementById("projectUnifiedFeed").textContent;
  assertStrictlyOrdered(descText, [
    "M_TAIL_2", "M_TAIL_1",
    "Ревью № 2 · переходы и сообщения", "T_R2_2", "T_R2_1",
    "M_MID_2", "M_MID_1",
    "Ревью № 1 · переходы и сообщения", "T_R1_2", "M_R1_B", "M_R1_A", "T_R1_1",
    "M_PRE_2", "M_PRE_1"
  ], "desc order");

  // Toggle to "Порядок: с начала" (asc): chronological top-to-bottom, headers STILL above their chapters!
  doc.getElementById("feedOrderToggleBtn").click();
  const ascText = doc.getElementById("projectUnifiedFeed").textContent;
  assertStrictlyOrdered(ascText, [
    "M_PRE_1", "M_PRE_2",
    "Ревью № 1 · переходы и сообщения", "T_R1_1", "M_R1_A", "M_R1_B", "T_R1_2",
    "M_MID_1", "M_MID_2",
    "Ревью № 2 · переходы и сообщения", "T_R2_1", "T_R2_2",
    "M_TAIL_1", "M_TAIL_2"
  ], "asc order");
})().catch(err => { console.error(err); process.exit(1); });
"""
        )

    def test_ui_project_accumulates_consecutive_sse_messages_during_503_and_deduplicates_on_200(
        self,
    ) -> None:
        """During 503 on GET /api/projects/<id>, consecutive pre-review SSE events retain all received messages and deduplicate on 200."""
        self._run_dashboard_node_harness(
            r"""
const { doc, byId } = makeDom();
function countOcc(hay, needle) { return String(hay || "").split(needle).length - 1; }

let activeES = null;
function FakeES() { this.listeners = {}; activeES = this; }
FakeES.prototype.addEventListener = function(ev, fn) { (this.listeners[ev] = this.listeners[ev] || []).push(fn); };
FakeES.prototype.close = function() {};
FakeES.prototype.emit = function(ev, obj) { (this.listeners[ev] || []).forEach(fn => fn({ data: JSON.stringify(obj) })); };

const win = {
  location: { pathname: "/p/p-503", origin: "http://example.test:8765" },
  history: { pushState(_s, _t, u) { win.location.pathname = u; } },
  addEventListener() {}
};

const msg1 = { id: 1, project_id: "p-503", room_id: null, after_review_number: 0, kind: "operator", target_role: "both", author_name: "Оператор", text: "SSE_PRE_MSG_1", created_at: 100 };
const msg2 = { id: 2, project_id: "p-503", room_id: null, after_review_number: 0, kind: "operator", target_role: "both", author_name: "Оператор", text: "SSE_PRE_MSG_2", created_at: 105 };
const baseSum = {
  project_id: "p-503", title: "PartialProj", goal: "503 accumulation", current_stage: "Init",
  developer_client: "Antigravity", reviewer_client: "Codex", status: "active", phase: "developing",
  done_items: [], remaining_items: ["Init"], deferred_items: [], review_count: 0,
  active_room_id: null, active_room: null, latest_room: null, state_version: 1, updated_at: 100
};

let serverOk = false;
async function fetchMock(url) {
  if (url === "/api/auth") return { ok: true, status: 200, async json() { return { require_read_auth: false, authenticated: true }; } };
  if (url === "/api/projects/p-503") {
    if (!serverOk) return { ok: false, status: 503, async json() { return { error: "busy" }; } };
    return {
      ok: true, status: 200,
      async json() {
        return { project: Object.assign({}, baseSum, { event_seq: 12, last_operator_msg_id: 2, latest_operator_message: msg2, reviews: [], operator_messages: [msg1, msg2] }) };
      }
    };
  }
  throw new Error("unexpected fetch: " + url);
}

vm.runInNewContext(uiCode, {
  window: win, document: doc, navigator: {}, EventSource: FakeES, fetch: fetchMock,
  setInterval: () => 1, setTimeout: () => 1,
  Date, Number, String, Boolean, Object, Array, Set, Map, Math, JSON, encodeURIComponent
});

(async () => {
  await new Promise(r => setTimeout(r, 10));
  // Event 1 (summary only, no operator_messages array) + GET returns 503:
  activeES.emit("snapshot", { event_seq: 10, rooms: [], projects: [Object.assign({}, baseSum, { event_seq: 10, last_operator_msg_id: 1, latest_operator_message: msg1 })] });
  await new Promise(r => setTimeout(r, 10));

  // Event 2 (summary only, latest_operator_message = msg2, GET STILL returns 503):
  activeES.emit("room_update", { event_seq: 11, project: Object.assign({}, baseSum, { event_seq: 11, last_operator_msg_id: 2, latest_operator_message: msg2 }) });
  await new Promise(r => setTimeout(r, 10));

  const during503 = byId.appRoot.textContent;
  assert(during503.includes("HTTP 503") && during503.includes("Показана актуальная сводка"), "incomplete history warning shown on 503");
  assert.strictEqual(countOcc(during503, "SSE_PRE_MSG_1"), 1, "first SSE message preserved across second SSE summary on 503");
  assert.strictEqual(countOcc(during503, "SSE_PRE_MSG_2"), 1, "second SSE message shown on 503");

  // Recovery: GET returns 200 with full operator_messages -> warning cleared, zero duplicates!
  serverOk = true;
  activeES.emit("room_update", { event_seq: 12, project: Object.assign({}, baseSum, { event_seq: 12, last_operator_msg_id: 2, latest_operator_message: msg2 }) });
  await new Promise(r => setTimeout(r, 10));
  const after200 = byId.appRoot.textContent;
  assert(!after200.includes("HTTP 503"), "warning cleared after 200");
  assert.strictEqual(countOcc(after200, "SSE_PRE_MSG_1"), 1, "msg1 deduplicated after 200");
  assert.strictEqual(countOcc(after200, "SSE_PRE_MSG_2"), 1, "msg2 deduplicated after 200");
})().catch(err => { console.error(err); process.exit(1); });
"""
        )

    def test_ui_project_completion_cards_cover_reviewer_and_author_between_session_close_without_duplicating_final_review(
        self,
    ) -> None:
        """Between-session complete_project (reviewer at 0 sessions or author after R1) shows role card; final review approval adds no duplicate."""
        with tempfile.TemporaryDirectory() as tmp:
            store = ReviewStore(Path(tmp) / "completions.db")

            # 1. Zero-session project completed by reviewer via complete_project:
            store.create_project(
                {
                    "project_id": "p-c-rev0",
                    "title": "ZeroSessionRevClose",
                    "goal": "G",
                    "developer_client": "Antigravity",
                    "reviewer_client": "Codex",
                    "remaining_items": ["All done offline"],
                }
            )
            store.update_project_progress(
                "p-c-rev0",
                {
                    "actor": "developer",
                    "expected_state_version": 1,
                    "done_items": ["All done offline"],
                    "remaining_items": [],
                },
            )
            store.complete_project(
                "p-c-rev0",
                {
                    "actor": "reviewer",
                    "client_name": "Codex",
                    "expected_state_version": 2,
                    "seen_operator_msg_id": 0,
                    "summary_primary": "REV_ZERO_SESSION_SUMMARY",
                },
            )

            # 2. Project with intermediate Review #1 completed between sessions by author via complete_project:
            store.create_project(
                {
                    "project_id": "p-c-dev1",
                    "title": "AfterR1AuthorClose",
                    "goal": "G",
                    "developer_client": "Antigravity",
                    "reviewer_client": "Codex",
                    "remaining_items": ["S1"],
                }
            )
            store.start_project_review(
                "p-c-dev1",
                {
                    "room_id": "r-c-1",
                    "expected_state_version": 1,
                    "done_items": ["S1"],
                    "remaining_items": [],
                    "final_review": False,
                    "initial_turn": {
                        "summary_primary": "R1_INTERMEDIATE",
                        "summary_next": "Check",
                    },
                },
            )
            store.add_turn(
                "r-c-1",
                {
                    "actor": "reviewer",
                    "client_name": "Codex",
                    "expected_turn_seq": 1,
                    "seen_operator_msg_id": 0,
                    "action": "done",
                    "summary_primary": "R1_OK",
                    "summary_next": "Done",
                },
            )
            store.complete_project(
                "p-c-dev1",
                {
                    "actor": "developer",
                    "client_name": "Antigravity",
                    "expected_state_version": 3,
                    "seen_operator_msg_id": 0,
                    "summary_primary": "DEV_BETWEEN_REVIEWS_SUMMARY",
                },
            )

            # 3. Project completed automatically via reviewer approving final_review=True:
            store.create_project(
                {
                    "project_id": "p-c-fin",
                    "title": "FinalRevAutoClose",
                    "goal": "G",
                    "developer_client": "Antigravity",
                    "reviewer_client": "Codex",
                    "remaining_items": ["S1"],
                }
            )
            store.start_project_review(
                "p-c-fin",
                {
                    "room_id": "r-c-fin",
                    "expected_state_version": 1,
                    "done_items": ["S1"],
                    "remaining_items": [],
                    "final_review": True,
                    "initial_turn": {
                        "summary_primary": "FINAL_SUBMIT",
                        "summary_next": "Approve",
                    },
                },
            )
            store.add_turn(
                "r-c-fin",
                {
                    "actor": "reviewer",
                    "client_name": "Codex",
                    "expected_turn_seq": 1,
                    "seen_operator_msg_id": 0,
                    "action": "done",
                    "summary_primary": "FINAL_AUTO_APPROVED_TURN_SUMMARY",
                    "summary_next": "Closed",
                },
            )

            data_json = json.dumps(
                {
                    "rev0": store.get_project("p-c-rev0"),
                    "dev1": store.get_project("p-c-dev1"),
                    "fin": store.get_project("p-c-fin"),
                },
                ensure_ascii=False,
            )

        self._run_dashboard_node_harness(
            f"const DATA = {data_json};\n"
            + r"""
const { doc, byId } = makeDom();
const winListeners = {};
const win = {
  location: { pathname: "/p/p-c-rev0", origin: "http://example.test:8765" },
  history: { pushState(_s, _t, u) { win.location.pathname = u; } },
  addEventListener(ev, fn) { (winListeners[ev] = winListeners[ev] || []).push(fn); }
};
function FakeES() { this.listeners = {}; }
FakeES.prototype.addEventListener = function() {};
FakeES.prototype.close = function() {};

async function fetchMock(url) {
  if (url === "/api/auth") return { ok: true, status: 200, async json() { return { require_read_auth: false, authenticated: true }; } };
  if (url === "/api/projects/p-c-rev0") return { ok: true, status: 200, async json() { return { project: DATA.rev0 }; } };
  if (url === "/api/projects/p-c-dev1") return { ok: true, status: 200, async json() { return { project: DATA.dev1 }; } };
  if (url === "/api/projects/p-c-fin") return { ok: true, status: 200, async json() { return { project: DATA.fin }; } };
  throw new Error("unexpected fetch: " + url);
}

vm.runInNewContext(uiCode, {
  window: win, document: doc, navigator: {}, EventSource: FakeES, fetch: fetchMock,
  setInterval: () => 1, setTimeout: () => 1,
  Date, Number, String, Boolean, Object, Array, Set, Map, Math, JSON, encodeURIComponent
});

(async () => {
  await new Promise(r => setTimeout(r, 15));

  // 1. Zero-session reviewer complete_project: shows reviewer role + summary, NO waiting-for-first-session card!
  const c1 = doc.getElementById("projectStandaloneCompletionCard");
  assert(c1 && c1.textContent.includes("Ревьюер (Codex) → Завершение проекта"), "reviewer role shown on 0-session close");
  assert(c1.textContent.includes("REV_ZERO_SESSION_SUMMARY"));
  assert(!byId.appRoot.textContent.includes("пока не открывались"), "waiting-for-first-session card suppressed on completed project");

  // 2. Author complete_project between reviews: shows both R1 chapter and author completion card
  win.location.pathname = "/p/p-c-dev1";
  winListeners.popstate[0]({ state: null });
  await new Promise(r => setTimeout(r, 15));
  const c2 = doc.getElementById("projectStandaloneCompletionCard");
  assert(c2 && c2.textContent.includes("Автор (Antigravity) → Завершение проекта"), "author role shown on between-session close");
  assert(c2.textContent.includes("DEV_BETWEEN_REVIEWS_SUMMARY"));
  assert(doc.getElementById("projectChapter_r-c-1"), "R1 chapter still visible alongside completion card");

  // 3. Final review approval: outcome is already in Turn #2 of final review, so NO duplicate standalone completion card!
  win.location.pathname = "/p/p-c-fin";
  winListeners.popstate[0]({ state: null });
  await new Promise(r => setTimeout(r, 15));
  assert.strictEqual(doc.getElementById("projectStandaloneCompletionCard"), null, "no duplicate completion card on final review approval");
  assert(byId.appRoot.textContent.includes("FINAL_AUTO_APPROVED_TURN_SUMMARY"), "final turn summary visible inside final chapter");
})().catch(err => { console.error(err); process.exit(1); });
"""
        )

    def test_ui_live_turn_strip_states_and_room_named_all_navigation_details_and_draft_isolation(
        self,
    ) -> None:
        """Live turn strip tracks handed_off/timeout/in_progress/paused; room_id='all' never collides with unified view; details & draft stay isolated."""
        self._run_dashboard_node_harness(
            r"""
const { doc, byId } = makeDom();
function findDetailsNodes(node, acc) {
  const out = acc || [];
  if (!node) return out;
  if (node.tagName === "DETAILS") out.push(node);
  (node.children || []).forEach(c => findDetailsNodes(c, out));
  return out;
}

let activeES = null;
function FakeES() { this.listeners = {}; activeES = this; }
FakeES.prototype.addEventListener = function(ev, fn) { (this.listeners[ev] = this.listeners[ev] || []).push(fn); };
FakeES.prototype.close = function() {};
FakeES.prototype.emit = function(ev, obj) { (this.listeners[ev] || []).forEach(fn => fn({ data: JSON.stringify(obj) })); };

const histEntries = [{ state: null, url: "/p/p-live" }];
let histIdx = 0;
const winListeners = {};
const win = {
  location: { pathname: "/p/p-live", origin: "http://example.test:8765" },
  history: {
    get state() { return histEntries[histIdx].state; },
    pushState(st, _t, u) { histEntries.splice(histIdx + 1); histEntries.push({ state: st, url: u }); histIdx = histEntries.length - 1; win.location.pathname = u; },
    replaceState(st, _t, u) { histEntries[histIdx] = { state: st, url: u }; win.location.pathname = u; },
    back() { histIdx -= 1; win.location.pathname = histEntries[histIdx].url; (winListeners.popstate || []).forEach(fn => fn({ state: histEntries[histIdx].state })); },
    forward() { histIdx += 1; win.location.pathname = histEntries[histIdx].url; (winListeners.popstate || []).forEach(fn => fn({ state: histEntries[histIdx].state })); }
  },
  addEventListener(ev, fn) { (winListeners[ev] = winListeners[ev] || []).push(fn); }
};

// Session #1 literally has room_id === "all"!
const rAll = {
  room_id: "all", project_id: "p-live", review_number: 1, is_final_review: false,
  title: "Room Literally Named All", subtask: "Done", developer_client: "Antigravity", reviewer_client: "Codex",
  ball: "done", work_state: "done", turn_count: 1, event_seq: 5, updated_at: 90, ball_updated_at: 90,
  turns: [{ seq: 1, actor: "reviewer", client_name: "Codex", action: "done", ball_after: "done", summary_primary: "R_ALL_TURN1", summary_next: "OK", details: "DET_IN_ROOM_ALL", created_at: 90 }],
  operator_messages: []
};
let rActive = {
  room_id: "r-act", project_id: "p-live", review_number: 2, is_final_review: false,
  title: "Active Review 2", subtask: "Авторская тема до подхвата", developer_client: "Antigravity", reviewer_client: "Codex",
  ball: "reviewer", work_state: "handed_off", turn_count: 1, event_seq: 10, updated_at: 100, ball_updated_at: 100,
  opponent_timed_out: false, timeout_kind: null,
  turns: [{ seq: 1, actor: "developer", client_name: "Antigravity", action: "review", ball_after: "reviewer", summary_primary: "R_ACT_TURN1", summary_next: "Check", details: "DET_IN_ROOM_ACT", created_at: 100 }],
  operator_messages: []
};
let curProj = {
  project_id: "p-live", title: "LiveProj", goal: "Live & room=all", current_stage: "S2",
  developer_client: "Antigravity", reviewer_client: "Codex", status: "active", phase: "in_review",
  done_items: ["S1"], remaining_items: ["S2"], deferred_items: [], review_count: 2,
  active_room_id: "r-act", active_room: rActive, latest_room: rActive, reviews: [rActive, rAll],
  operator_messages: [], state_version: 2, event_seq: 10, updated_at: 100
};

async function fetchMock(url) {
  if (url === "/api/auth") return { ok: true, status: 200, async json() { return { require_read_auth: false, authenticated: true }; } };
  if (url === "/api/projects/p-live") return { ok: true, status: 200, async json() { return { project: curProj }; } };
  if (url === "/api/rooms/all") return { ok: true, status: 200, async json() { return { room: rAll }; } };
  throw new Error("unexpected fetch: " + url);
}

vm.runInNewContext(uiCode, {
  window: win, document: doc, navigator: {}, EventSource: FakeES, fetch: fetchMock,
  setInterval: () => 1, setTimeout: () => 1,
  Date, Number, String, Boolean, Object, Array, Set, Map, Math, JSON, encodeURIComponent
});

(async () => {
  await new Promise(r => setTimeout(r, 15));

  // 1. Handed off with pre-filled subtask: must NOT claim "В работе" or "Текущая подзадача"!
  let strip = doc.getElementById("liveTurnStrip_r-act").textContent;
  assert(strip.includes("Передано · ожидает Codex") && strip.includes("Тема хода: «Авторская тема до подхвата»"));
  assert(!strip.includes("В работе") && !strip.includes("Текущая подзадача"));

  // Type a draft in composer and expand Turn #1 details ONLY in room "all":
  const ta = doc.getElementById("operatorMsgInput");
  ta.value = "Черновик сохраняется при всех обновлениях";
  ta.trigger("input");

  const detAllBefore = findDetailsNodes(doc.getElementById("projectChapter_all"))[0];
  const detActBefore = findDetailsNodes(doc.getElementById("projectChapter_r-act"))[0];
  detAllBefore.open = true;
  detAllBefore.trigger("toggle");
  assert.strictEqual(detActBefore.open, false, "Turn #1 in r-act must stay closed when Turn #1 in room 'all' opens");

  // 2. Pickup timeout fires (event_seq 11): live strip warns, timeout message recorded:
  const tmoMsg = { id: 9, project_id: "p-live", room_id: "r-act", after_turn_seq: 1, kind: "opponent_timeout", target_role: "author", text: "Ревью не взято за 15м", created_at: 115 };
  rActive = Object.assign({}, rActive, { event_seq: 11, opponent_timed_out: true, timeout_kind: "pickup_timeout", timeout_message_id: 9, operator_messages: [tmoMsg] });
  curProj = Object.assign({}, curProj, { event_seq: 11, active_room: rActive, latest_room: rActive, reviews: [rActive, rAll], operator_messages: [tmoMsg] });
  activeES.emit("room_update", { event_seq: 11, room: rActive, project: curProj });
  await new Promise(r => setTimeout(r, 15));
  strip = doc.getElementById("liveTurnStrip_r-act").textContent;
  assert(strip.includes("Задание ещё не взято в работу · нет progress от Codex"), "pickup_timeout shown in live strip");

  // 3. Codex calls `progress` (event_seq 12): timeout warning clears from live strip -> "В работе", historical timeout card stays in chapter!
  rActive = Object.assign({}, rActive, { event_seq: 12, work_state: "in_progress", subtask: "Проверяю граничные сценарии", opponent_timed_out: false, timeout_kind: null, ball_claimed_at: 120 });
  curProj = Object.assign({}, curProj, { event_seq: 12, active_room: rActive, latest_room: rActive, reviews: [rActive, rAll] });
  activeES.emit("room_update", { event_seq: 12, room: rActive, project: curProj });
  await new Promise(r => setTimeout(r, 15));
  strip = doc.getElementById("liveTurnStrip_r-act").textContent;
  assert(strip.includes("В работе · Codex") && strip.includes("Текущая подзадача: «Проверяю граничные сценарии»"));
  assert(!strip.includes("Задание ещё не взято"), "timeout cleared from live strip after progress");
  assert(doc.getElementById("projectChapter_r-act").textContent.includes("Ревью не взято за 15м"), "historical timeout message stays in chapter history");

  // 4. Pause on operator_rev (event_seq 13):
  rActive = Object.assign({}, rActive, { event_seq: 13, ball: "operator_rev", work_state: "paused" });
  curProj = Object.assign({}, curProj, { event_seq: 13, active_room: rActive, latest_room: rActive, reviews: [rActive, rAll] });
  activeES.emit("room_update", { event_seq: 13, room: rActive, project: curProj });
  await new Promise(r => setTimeout(r, 15));
  assert(doc.getElementById("liveTurnStrip_r-act").textContent.includes("Ждёт тебя в чате Codex"));

  // Check details independence & draft preservation survived all 3 SSE updates!
  assert.strictEqual(findDetailsNodes(doc.getElementById("projectChapter_all"))[0].open, true, "room 'all' Turn #1 stays open");
  assert.strictEqual(findDetailsNodes(doc.getElementById("projectChapter_r-act"))[0].open, false, "room 'r-act' Turn #1 stays closed");
  assert.strictEqual(doc.getElementById("operatorMsgInput").value, "Черновик сохраняется при всех обновлениях");

  // 5. Navigation with room_id === "all" + Back/Forward:
  // Navigate to /r/all, then click "← К проекту" -> opens single tab for room "all" (NOT unified view!), then click "Всё общение" -> unified view!
  findBtnByText(doc.getElementById("projectChapter_all"), "Сессия /r/all").click();
  await new Promise(r => setTimeout(r, 10));
  assert.strictEqual(win.location.pathname, "/r/all");

  findBtnByText(byId.appRoot, "← К проекту").click();
  await new Promise(r => setTimeout(r, 10));
  assert.strictEqual(win.location.pathname, "/p/p-live");
  assert(byId.appRoot.textContent.includes("Просмотр архива Ревью № 1"), "room_id='all' opens isolated single-session tab #1");
  assert(!byId.appRoot.textContent.includes("R_ACT_TURN1"), "active room hidden while room 'all' tab is selected");

  // Go Home and click Project card -> opens unified "Всё общение" (both R_ALL_TURN1 and R_ACT_TURN1 visible), Back x2 restores room "all" tab!
  byId.homeBtn.click();
  doc.getElementById("projectCard_p-live").click();
  await new Promise(r => setTimeout(r, 10));
  assert(byId.appRoot.textContent.includes("R_ALL_TURN1") && byId.appRoot.textContent.includes("R_ACT_TURN1"), "unified view shows both rooms");
  assert(!byId.appRoot.textContent.includes("Просмотр архива Ревью № 1"));

  win.history.back();
  win.history.back();
  await new Promise(r => setTimeout(r, 10));
  assert(byId.appRoot.textContent.includes("Просмотр архива Ревью № 1") && !byId.appRoot.textContent.includes("R_ACT_TURN1"), "Back x2 restores single tab for room_id='all'");
  assert.strictEqual(doc.getElementById("operatorMsgInput").value, "Черновик сохраняется при всех обновлениях", "composer draft still intact");
})().catch(err => { console.error(err); process.exit(1); });
"""
        )

    def test_ui_between_review_operator_message_renders_in_selected_session_tab_in_both_orders_without_unified_duplicates(
        self,
    ) -> None:
        """Between-session project messages appear in a separate post-session block on a selected session tab in both orders and once in unified view."""
        with tempfile.TemporaryDirectory() as tmp:
            store = ReviewStore(Path(tmp) / "between_tab.db")
            store.create_project(
                {
                    "project_id": "p-bt",
                    "title": "BetweenTabProj",
                    "goal": "G",
                    "developer_client": "Antigravity",
                    "reviewer_client": "Codex",
                    "remaining_items": ["S1", "S2"],
                }
            )
            store.start_project_review(
                "p-bt",
                {
                    "room_id": "r-bt-1",
                    "expected_state_version": 1,
                    "done_items": ["S1"],
                    "remaining_items": ["S2"],
                    "final_review": False,
                    "initial_turn": {
                        "summary_primary": "R1_TURN1_SUMMARY",
                        "summary_next": "Check",
                    },
                },
            )
            store.add_turn(
                "r-bt-1",
                {
                    "actor": "reviewer",
                    "client_name": "Codex",
                    "expected_turn_seq": 1,
                    "seen_operator_msg_id": 0,
                    "action": "done",
                    "summary_primary": "R1_TURN2_DONE",
                    "summary_next": "Next stage",
                },
            )
            init_proj = store.get_project("p-bt")
            m1_res = store.add_project_operator_message(
                "p-bt",
                {"text": "AFTER_R1_MSG_FIRST", "target_role": "both", "request_id": "req-m1"},
            )
            proj_after_m1 = store.get_project("p-bt")
            sum_after_m1 = store.list_projects()[0]
            m2_res = store.add_project_operator_message(
                "p-bt",
                {"text": "AFTER_R1_MSG_SECOND", "target_role": "author", "request_id": "req-m2"},
            )
            proj_after_m2 = store.get_project("p-bt")
            sum_after_m2 = store.list_projects()[0]
            data_json = json.dumps(
                {
                    "init": init_proj,
                    "m1": m1_res["message"],
                    "proj1": proj_after_m1,
                    "sum1": sum_after_m1,
                    "m2": m2_res["message"],
                    "proj2": proj_after_m2,
                    "sum2": sum_after_m2,
                },
                ensure_ascii=False,
            )

        self._run_dashboard_node_harness(
            f"const DATA = {data_json};\n"
            + r"""
const { doc, byId } = makeDom();
let activeES = null;
function FakeES() { this.listeners = {}; activeES = this; }
FakeES.prototype.addEventListener = function(ev, fn) { (this.listeners[ev] = this.listeners[ev] || []).push(fn); };
FakeES.prototype.close = function() {};
FakeES.prototype.emit = function(ev, obj) { (this.listeners[ev] || []).forEach(fn => fn({ data: JSON.stringify(obj) })); };

const win = {
  location: { pathname: "/p/p-bt", origin: "http://example.test:8765" },
  history: { replaceState() {}, pushState() {} },
  addEventListener() {}
};

let curGetProj = DATA.init;
let postCount = 0;
async function fetchMock(url, opts) {
  if (url === "/api/auth") return { ok: true, status: 200, async json() { return { require_read_auth: false, authenticated: true }; } };
  if (url === "/api/projects/p-bt") return { ok: true, status: 200, async json() { return { project: curGetProj }; } };
  if (url === "/api/projects/p-bt/messages" && opts && opts.method === "POST") {
    postCount += 1;
    if (postCount === 1) {
      curGetProj = DATA.proj1;
      return { ok: true, status: 200, async json() { return { ok: true, message: DATA.m1, project: DATA.proj1 }; } };
    }
    curGetProj = DATA.proj2;
    return { ok: true, status: 200, async json() { return { ok: true, message: DATA.m2, project: DATA.proj2 }; } };
  }
  throw new Error("unexpected fetch: " + url);
}

vm.runInNewContext(uiCode, {
  window: win, document: doc, navigator: {}, EventSource: FakeES, fetch: fetchMock,
  setInterval: () => 1, setTimeout: () => 1,
  Date, Number, String, Boolean, Object, Array, Set, Map, Math, JSON, encodeURIComponent
});

(async () => {
  await new Promise(r => setTimeout(r, 15));

  // Select closed Session #1 tab while project is between sessions (phase="developing", active_room_id=null):
  doc.getElementById("reviewTab_1").click();

  // Send first message while viewing reviewTab_1:
  let ta = doc.getElementById("operatorMsgInput");
  ta.value = "AFTER_R1_MSG_FIRST";
  ta.trigger("input");
  ta.trigger("keydown", { metaKey: true, key: "Enter" });
  await new Promise(r => setTimeout(r, 15));

  assert.strictEqual(doc.getElementById("operatorMsgInput").value, "", "composer cleared on 200");
  let txt = byId.appRoot.textContent;
  assert.strictEqual(countOcc(txt, "AFTER_R1_MSG_FIRST"), 1, "sent message immediately visible on selected reviewTab_1");
  assert(txt.includes("Сообщения в проект после сессии № 1"), "rendered in separate post-session block, not mixed with turns");
  assert(txt.indexOf("AFTER_R1_MSG_FIRST") < txt.indexOf("R1_TURN2_DONE"), "in desc order, post-session block sits above archive turns");

  // Send second message + emit duplicate SSE room_update:
  ta = doc.getElementById("operatorMsgInput");
  ta.value = "@Antigravity AFTER_R1_MSG_SECOND";
  ta.trigger("input");
  ta.trigger("keydown", { ctrlKey: true, key: "Enter" });
  await new Promise(r => setTimeout(r, 15));
  activeES.emit("room_update", { event_seq: DATA.sum1.event_seq, project: DATA.sum1 });
  activeES.emit("room_update", { event_seq: DATA.sum2.event_seq, project: DATA.sum2 });
  await new Promise(r => setTimeout(r, 15));

  txt = byId.appRoot.textContent;
  assert.strictEqual(countOcc(txt, "AFTER_R1_MSG_FIRST"), 1, "first message not duplicated after SSE");
  assert.strictEqual(countOcc(txt, "AFTER_R1_MSG_SECOND"), 1, "second message not duplicated after SSE");
  assert(txt.indexOf("AFTER_R1_MSG_SECOND") < txt.indexOf("AFTER_R1_MSG_FIRST"), "desc order: newer post-session message first");
  assert(txt.indexOf("AFTER_R1_MSG_FIRST") < txt.indexOf("R1_TURN2_DONE"), "desc order: post-session block remains above session timeline");

  // Switch to chronological reading order ("Порядок: с начала") while still on reviewTab_1:
  doc.getElementById("feedOrderToggleBtn").click();
  const ascTabTxt = byId.appRoot.textContent;
  assert(ascTabTxt.indexOf("R1_TURN1_SUMMARY") < ascTabTxt.indexOf("R1_TURN2_DONE"), "asc order: turn 1 before turn 2");
  assert(ascTabTxt.indexOf("R1_TURN2_DONE") < ascTabTxt.indexOf("Сообщения в проект после сессии № 1"), "asc order: separate post-session block sits below session turns");
  assert(ascTabTxt.indexOf("AFTER_R1_MSG_FIRST") < ascTabTxt.indexOf("AFTER_R1_MSG_SECOND"), "asc order: post-session messages ordered oldest-first");

  // Switch to unified "Всё общение" in both orders -> each message appears strictly once!
  doc.getElementById("reviewTab_all").click();
  const ascAllTxt = byId.appRoot.textContent;
  assert.strictEqual(countOcc(ascAllTxt, "AFTER_R1_MSG_FIRST"), 1, "unified asc: msg 1 appears once");
  assert.strictEqual(countOcc(ascAllTxt, "AFTER_R1_MSG_SECOND"), 1, "unified asc: msg 2 appears once");

  doc.getElementById("feedOrderToggleBtn").click();
  const descAllTxt = byId.appRoot.textContent;
  assert.strictEqual(countOcc(descAllTxt, "AFTER_R1_MSG_FIRST"), 1, "unified desc: msg 1 appears once");
  assert.strictEqual(countOcc(descAllTxt, "AFTER_R1_MSG_SECOND"), 1, "unified desc: msg 2 appears once");
})().catch(err => { console.error(err); process.exit(1); });
"""
        )

    def test_ui_closed_project_409_with_503_suppresses_false_completion_and_active_turn_timer_until_200_loads_final_approval(
        self,
    ) -> None:
        """On 409 project_closed + GET 503, UI hides unconfirmed completion card and stale live turn status/timer in both tabs until GET 200."""
        with tempfile.TemporaryDirectory() as tmp:
            store = ReviewStore(Path(tmp) / "race_409_503.db")
            store.create_project(
                {
                    "project_id": "p-409",
                    "title": "CloseRaceProj",
                    "goal": "G",
                    "developer_client": "Antigravity",
                    "reviewer_client": "Codex",
                    "remaining_items": ["S1"],
                }
            )
            store.start_project_review(
                "p-409",
                {
                    "room_id": "r-fin",
                    "expected_state_version": 1,
                    "done_items": ["S1"],
                    "remaining_items": [],
                    "final_review": True,
                    "initial_turn": {
                        "summary_primary": "FIN_TURN1_SUBMIT",
                        "summary_next": "Approve",
                    },
                },
            )
            open_proj = store.get_project("p-409")

            # Server closes final review while browser SSE has not yet delivered the update:
            store.add_turn(
                "r-fin",
                {
                    "actor": "reviewer",
                    "client_name": "Codex",
                    "expected_turn_seq": 1,
                    "seen_operator_msg_id": 0,
                    "action": "done",
                    "summary_primary": "FIN_TURN2_APPROVED_ONCE",
                    "summary_next": "Project complete",
                },
            )
            closed_proj = store.get_project("p-409")
            data_json = json.dumps({"open": open_proj, "closed": closed_proj}, ensure_ascii=False)

        self._run_dashboard_node_harness(
            f"const DATA = {data_json};\n"
            + r"""
const { doc, byId } = makeDom();
function hasElapsedTimer(node) {
  if (!node) return false;
  const cls = String(node.className || "");
  if (cls.split(/\s+/).includes("js-elapsed")) return true;
  return (node.children || []).some(hasElapsedTimer);
}
let activeES = null;
function FakeES() { this.listeners = {}; activeES = this; }
FakeES.prototype.addEventListener = function(ev, fn) { (this.listeners[ev] = this.listeners[ev] || []).push(fn); };
FakeES.prototype.close = function() {};
FakeES.prototype.emit = function(ev, obj) { (this.listeners[ev] || []).forEach(fn => fn({ data: JSON.stringify(obj) })); };

const win = {
  location: { pathname: "/p/p-409", origin: "http://example.test:8765" },
  history: {
    replaceState(_s, _t, u) { if (u) win.location.pathname = u; },
    pushState(_s, _t, u) { if (u) win.location.pathname = u; }
  },
  addEventListener() {}
};

let getMode = "open";
async function fetchMock(url, opts) {
  if (url === "/api/auth") return { ok: true, status: 200, async json() { return { require_read_auth: false, authenticated: true }; } };
  if (url === "/api/projects/p-409") {
    if (getMode === "open") return { ok: true, status: 200, async json() { return { project: DATA.open }; } };
    if (getMode === "503") return { ok: false, status: 503, async json() { return { error: "unavailable" }; } };
    return { ok: true, status: 200, async json() { return { project: DATA.closed }; } };
  }
  if (url === "/api/projects/p-409/messages" && opts && opts.method === "POST") {
    return { ok: false, status: 409, async json() { return { code: "project_closed", error: "project is completed" }; } };
  }
  throw new Error("unexpected fetch: " + url);
}

vm.runInNewContext(uiCode, {
  window: win, document: doc, navigator: {}, EventSource: FakeES, fetch: fetchMock,
  setInterval: () => 1, setTimeout: () => 1,
  Date, Number, String, Boolean, Object, Array, Set, Map, Math, JSON, encodeURIComponent
});

(async () => {
  await new Promise(r => setTimeout(r, 15));
  assert(doc.getElementById("liveTurnStrip_r-fin"), "active live strip visible while project is open");

  // User types message; POST returns 409 project_closed and follow-up GET fails with 503:
  const ta = doc.getElementById("operatorMsgInput");
  ta.value = "UNSENT_DRAFT_ON_CLOSE_RACE";
  ta.trigger("input");
  getMode = "503";
  ta.trigger("keydown", { metaKey: true, key: "Enter" });
  await new Promise(r => setTimeout(r, 15));

  // 1. Check unified "Всё общение" tab during 409 + 503:
  const unifiedDuring503 = byId.appRoot.textContent;
  assert.strictEqual(doc.getElementById("projectStandaloneCompletionCard"), null, "no false between-session completion card on 409+503");
  assert(!unifiedDuring503.includes("Проект завершён между сессиями ревью"), "no false between-session completion text");
  assert.strictEqual(doc.getElementById("liveTurnStrip_r-fin"), null, "no live turn strip in unified view on closed project");
  assert(!unifiedDuring503.includes("Передано · ожидает Codex"), "no stale handed-off status in unified view");
  assert(!doc.getElementById("reviewTab_1").textContent.includes("(активно)"), "tab no longer marked active on closed project");
  assert(!hasElapsedTimer(byId.appRoot), "zero live elapsed timers anywhere on closed project");
  assert.strictEqual(doc.getElementById("operatorMsgInput").value, "UNSENT_DRAFT_ON_CLOSE_RACE", "unsent draft preserved");
  assert.strictEqual(doc.getElementById("operatorMsgInput").readOnly, true, "unsent draft is read-only");

  // 2. Check single-session tab (reviewTab_1) during 409 + 503:
  doc.getElementById("reviewTab_1").click();
  const singleDuring503 = byId.appRoot.textContent;
  assert.strictEqual(doc.getElementById("liveTurnStrip_r-fin"), null, "no live turn strip in single-session tab on closed project");
  assert(!singleDuring503.includes("Передано · ожидает Codex"), "no stale handed-off status in single-session tab");
  assert(!hasElapsedTimer(byId.appRoot), "zero live elapsed timers in single-session tab on closed project");

  // 3. Check Home linked session chip during 409 + 503 (must NOT show active handed-off status either), then recover on GET 200:
  byId.homeBtn.click();
  doc.getElementById("filterAllBtn").click();
  assert(!doc.getElementById("linkedSessionChip_p-409_1").textContent.includes("Передано"), "Home linked session chip also closed on 409+503");

  getMode = "closed_200";
  doc.getElementById("projectCard_p-409").click();
  await new Promise(r => setTimeout(r, 15));

  const unifiedFeedAfter200 = doc.getElementById("projectUnifiedFeed").textContent;
  assert.strictEqual(doc.getElementById("projectStandaloneCompletionCard"), null, "still no duplicate standalone completion card after 200");
  assert.strictEqual(countOcc(unifiedFeedAfter200, "FIN_TURN2_APPROVED_ONCE"), 1, "final approval appears once in unified feed");
  assert(unifiedFeedAfter200.includes("Финал · Одобрено ревьюером ✓"), "chapter pill shows final reviewer approval");
  assert.strictEqual(doc.getElementById("operatorMsgInput").value, "UNSENT_DRAFT_ON_CLOSE_RACE", "unsent draft remains preserved after 200");

  doc.getElementById("reviewTab_1").click();
  assert.strictEqual(doc.getElementById("projectStandaloneCompletionCard"), null, "no standalone completion card on single-session tab");
  assert(!hasElapsedTimer(byId.appRoot), "still no live timers after 200 on closed project");
})().catch(err => { console.error(err); process.exit(1); });
"""
        )

    def test_ui_chapter_heading_strips_only_delimited_project_prefix_without_truncating_words_starting_with_project_title(
        self,
    ) -> None:
        """Project titled 'Go' keeps 'Google Drive' and 'Golang' intact while stripping delimited 'Go · Ревью № 1'."""
        with tempfile.TemporaryDirectory() as tmp:
            store = ReviewStore(Path(tmp) / "go_prefix.db")
            store.create_project(
                {
                    "project_id": "p-go",
                    "title": "Go",
                    "goal": "G",
                    "developer_client": "Antigravity",
                    "reviewer_client": "Codex",
                    "current_stage": "Go",
                    "remaining_items": ["Go", "Golang"],
                }
            )
            # Session #1 uses default title "Go · Ревью № 1" and stage "Go":
            store.start_project_review(
                "p-go",
                {
                    "room_id": "r-go-1",
                    "expected_state_version": 1,
                    "current_stage": "Go",
                    "done_items": ["Go"],
                    "remaining_items": ["Golang"],
                    "final_review": False,
                    "initial_turn": {
                        "summary_primary": "GO_R1",
                        "summary_next": "Check",
                    },
                },
            )
            store.add_turn(
                "r-go-1",
                {
                    "actor": "reviewer",
                    "client_name": "Codex",
                    "expected_turn_seq": 1,
                    "seen_operator_msg_id": 0,
                    "action": "done",
                    "summary_primary": "GO_R1_OK",
                    "summary_next": "Next",
                },
            )
            # Session #2 uses custom title "Google Drive" and stage "Golang":
            store.start_project_review(
                "p-go",
                {
                    "room_id": "r-go-2",
                    "expected_state_version": 3,
                    "title": "Google Drive",
                    "current_stage": "Golang",
                    "done_items": ["Go", "Golang"],
                    "remaining_items": [],
                    "final_review": False,
                    "initial_turn": {
                        "summary_primary": "GO_R2",
                        "summary_next": "Check",
                    },
                },
            )
            proj_json = json.dumps(store.get_project("p-go"), ensure_ascii=False)

        self._run_dashboard_node_harness(
            f"const PROJ = {proj_json};\n"
            + r"""
const { doc } = makeDom();
function FakeES() {}
FakeES.prototype.addEventListener = function() {};
FakeES.prototype.close = function() {};
const win = {
  location: { pathname: "/p/p-go", origin: "http://example.test:8765" },
  history: { replaceState() {}, pushState() {} },
  addEventListener() {}
};
async function fetchMock(url) {
  if (url === "/api/auth") return { ok: true, status: 200, async json() { return { require_read_auth: false, authenticated: true }; } };
  if (url === "/api/projects/p-go") return { ok: true, status: 200, async json() { return { project: PROJ }; } };
  throw new Error("unexpected fetch: " + url);
}

vm.runInNewContext(uiCode, {
  window: win, document: doc, navigator: {}, EventSource: FakeES, fetch: fetchMock,
  setInterval: () => 1, setTimeout: () => 1,
  Date, Number, String, Boolean, Object, Array, Set, Map, Math, JSON, encodeURIComponent
});

(async () => {
  await new Promise(r => setTimeout(r, 15));
  const ch1Text = doc.getElementById("projectChapter_r-go-1").textContent;
  const ch2Text = doc.getElementById("projectChapter_r-go-2").textContent;

  assert(!ch1Text.includes("Go · Ревью № 1"), "default 'Go · Ревью № 1' boilerplate stripped in Chapter 1");
  assert(ch2Text.includes("Google Drive · Этап: Golang"), "words starting with 'Go' preserved intact in Chapter 2: " + ch2Text);
  assert(!/(?:^|\s)ogle Drive/.test(ch2Text) && !/Этап:\s*lang\b/.test(ch2Text), "no prefix truncation on Google Drive or Golang");
})().catch(err => { console.error(err); process.exit(1); });
"""
        )

    def test_ui_project_counters_share_deduplicated_non_timeout_messages_and_mark_incomplete_history_from_delayed_get_through_503_to_200(
        self,
    ) -> None:
        """Header and unified tab count unique non-timeout messages across project+rooms and mark incomplete history on delayed GET -> 503 -> 200."""
        with tempfile.TemporaryDirectory() as tmp:
            now = [1_000.0]
            store = ReviewStore(
                Path(tmp) / "counters_503.db",
                clock=lambda: now[0],
                opponent_timeout_sec=14400.0,
                pickup_timeout_sec=900.0,
            )
            store.create_project(
                {
                    "project_id": "p-cnt",
                    "title": "CounterSyncProj",
                    "goal": "G",
                    "developer_client": "Antigravity",
                    "reviewer_client": "Codex",
                    "remaining_items": ["S1", "S2"],
                }
            )
            # Pre-session message #1 (only present in full GET, not in room summaries once later messages arrive):
            store.add_project_operator_message("p-cnt", {"text": "HIST_ONLY_MSG_0", "target_role": "both"})
            store.start_project_review(
                "p-cnt",
                {
                    "room_id": "r-cnt-1",
                    "expected_state_version": 1,
                    "done_items": ["S1"],
                    "remaining_items": ["S2"],
                    "final_review": False,
                    "initial_turn": {"summary_primary": "R1_T1", "summary_next": "N"},
                },
            )
            store.add_operator_message("r-cnt-1", {"text": "ROOM1_SUMMARY_MSG_1", "target_role": "reviewer"})
            store.add_turn(
                "r-cnt-1",
                {
                    "actor": "reviewer",
                    "client_name": "Codex",
                    "expected_turn_seq": 1,
                    "seen_operator_msg_id": 2,
                    "action": "return",
                    "summary_primary": "R1_T2",
                    "summary_next": "Fix",
                },
            )
            store.add_turn(
                "r-cnt-1",
                {
                    "actor": "developer",
                    "client_name": "Antigravity",
                    "expected_turn_seq": 2,
                    "seen_operator_msg_id": 2,
                    "action": "done",
                    "summary_primary": "R1_T3",
                    "summary_next": "Closed",
                },
            )
            store.start_project_review(
                "p-cnt",
                {
                    "room_id": "r-cnt-2",
                    "expected_state_version": 3,
                    "done_items": ["S1", "S2"],
                    "remaining_items": [],
                    "final_review": False,
                    "initial_turn": {"summary_primary": "R2_T1", "summary_next": "Check"},
                },
            )
            store.add_operator_message("r-cnt-2", {"text": "ROOM2_SUMMARY_MSG_2", "target_role": "both"})
            # Fire pickup_timeout on r-cnt-2 so latest_operator_message on project becomes opponent_timeout,
            # while we also keep r-cnt-2 summary with ROOM2_SUMMARY_MSG_2 vs timeout to verify timeout exclusion!
            snap_rooms_before_tmo = [r for r in store.list_rooms() if r.get("project_id") == "p-cnt"]
            now[0] = 2_000.0
            store.check_expired_opponent_timeouts()

            full_proj = store.get_project("p-cnt")
            proj_sum = store.list_projects()[0]
            rooms_sum_after_tmo = [r for r in store.list_rooms() if r.get("project_id") == "p-cnt"]
            # Merge ROOM2_SUMMARY_MSG_2 into r-cnt-2 summary's operator_messages as if SSE room_update preserved it alongside timeout:
            r2_msg2 = next(m for m in full_proj["operator_messages"] if m["text"] == "ROOM2_SUMMARY_MSG_2")
            for r_item in rooms_sum_after_tmo:
                if r_item["room_id"] == "r-cnt-2":
                    r_item["operator_messages"] = [r2_msg2]
            data_json = json.dumps(
                {
                    "full": full_proj,
                    "projSum": proj_sum,
                    "roomsSum": rooms_sum_after_tmo,
                    "snapBefore": snap_rooms_before_tmo,
                },
                ensure_ascii=False,
            )

        self._run_dashboard_node_harness(
            f"const DATA = {data_json};\n"
            + r"""
const { doc, byId } = makeDom();
let activeES = null;
function FakeES() { this.listeners = {}; activeES = this; }
FakeES.prototype.addEventListener = function(ev, fn) { (this.listeners[ev] = this.listeners[ev] || []).push(fn); };
FakeES.prototype.close = function() {};
FakeES.prototype.emit = function(ev, obj) { (this.listeners[ev] || []).forEach(fn => fn({ data: JSON.stringify(obj) })); };

const win = {
  location: { pathname: "/p/p-cnt", origin: "http://example.test:8765" },
  history: { replaceState() {}, pushState() {} },
  addEventListener() {}
};

let pendingProjResolvers = [];
async function fetchMock(url) {
  if (url === "/api/auth") return { ok: true, status: 200, async json() { return { require_read_auth: false, authenticated: true }; } };
  if (url === "/api/projects/p-cnt") {
    return new Promise(resolve => pendingProjResolvers.push(resolve));
  }
  throw new Error("unexpected fetch: " + url);
}

vm.runInNewContext(uiCode, {
  window: win, document: doc, navigator: {}, EventSource: FakeES, fetch: fetchMock,
  setInterval: () => 1, setTimeout: () => 1,
  Date, Number, String, Boolean, Object, Array, Set, Map, Math, JSON, encodeURIComponent
});

(async () => {
  await new Promise(r => setTimeout(r, 10));

  // 1. SSE snapshot arrives while initial GET /api/projects/p-cnt is still delayed (in-flight):
  activeES.emit("snapshot", { event_seq: DATA.projSum.event_seq, rooms: DATA.roomsSum, projects: [DATA.projSum] });
  await new Promise(r => setTimeout(r, 5));

  const delayedTxt = byId.appRoot.textContent;
  assert(delayedTxt.includes("ROOM1_SUMMARY_MSG_1") && delayedTxt.includes("ROOM2_SUMMARY_MSG_2"), "both room summary messages visible in feed");
  assert(delayedTxt.includes("Ревью: 2 · сообщений оператора: ≥2 (неполная история)"), "header counts both room messages (excluding timeout) and marks incomplete during delayed GET: " + delayedTxt);
  assert(doc.getElementById("reviewTab_all").textContent.includes("≥4 · неполная история"), "unified tab marks 2 summary turns + 2 human ops = ≥4 incomplete (timeout excluded)");

  // 2. Delayed initial GET fails with 503:
  while (pendingProjResolvers.length > 0) {
    pendingProjResolvers.shift()({ ok: false, status: 503, async json() { return { error: "busy" }; } });
  }
  await new Promise(r => setTimeout(r, 15));
  const err503Txt = byId.appRoot.textContent;
  assert(err503Txt.includes("HTTP 503"), "503 warning banner shown");
  assert(err503Txt.includes("Ревью: 2 · сообщений оператора: ≥2 (неполная история)"), "header still shows ≥2 incomplete on 503");
  assert(doc.getElementById("reviewTab_all").textContent.includes("≥4 · неполная история"), "unified tab still marks ≥4 incomplete on 503");

  // 3. Subsequent GET succeeds with 200 (triggered by SSE room_update at DATA.full.event_seq):
  activeES.emit("room_update", { event_seq: DATA.full.event_seq, project: DATA.projSum });
  while (pendingProjResolvers.length > 0) {
    pendingProjResolvers.shift()({ ok: true, status: 200, async json() { return { project: DATA.full }; } });
  }
  await new Promise(r => setTimeout(r, 15));

  const ok200Txt = byId.appRoot.textContent;
  assert(!ok200Txt.includes("HTTP 503") && !ok200Txt.includes("неполная история"), "incomplete markers and 503 warning cleared after 200");
  // Full history has 3 turns in R1 + 1 turn in R2 = 4 turns, plus 3 human operator messages (HIST_ONLY_MSG_0, ROOM1_SUMMARY_MSG_1, ROOM2_SUMMARY_MSG_2), plus 1 timeout notice (excluded from counts):
  assert(ok200Txt.includes("Ревью: 2 · сообщений оператора: 3"), "header shows exact 3 human operator messages after 200 (timeout excluded)");
  assert.strictEqual(doc.getElementById("reviewTab_all").textContent, "Всё общение (7)", "unified tab shows exact 4 turns + 3 human operator messages = 7 after 200");
})().catch(err => { console.error(err); process.exit(1); });
"""
        )

    def test_ui_fresher_snapshot_marks_counts_incomplete_when_messages_or_turns_advance_beyond_loaded_detail_while_cli_presence_stays_clean(
        self,
    ) -> None:
        """Fresher SSE snapshot ahead of loaded GET marks partial message/turn counts incomplete until 200, while cli_presence adds no false warning."""
        with tempfile.TemporaryDirectory() as tmp:
            now = [1_000.0]
            store = ReviewStore(Path(tmp) / "fresher_snap.db", clock=lambda: now[0])
            store.create_project(
                {
                    "project_id": "p-gap",
                    "title": "GapCheckProj",
                    "goal": "G",
                    "developer_client": "Antigravity",
                    "reviewer_client": "Codex",
                    "remaining_items": ["S1", "S2"],
                }
            )
            now[0] += 1.0
            store.start_project_review(
                "p-gap",
                {
                    "room_id": "r-gap-1",
                    "expected_state_version": 1,
                    "done_items": ["S1"],
                    "remaining_items": ["S2"],
                    "final_review": False,
                    "initial_turn": {"summary_primary": "GAP_R1_T1", "summary_next": "N"},
                },
            )
            now[0] += 1.0
            store.add_operator_message("r-gap-1", {"text": "GAP_MSG_1", "target_role": "both"})
            now[0] += 1.0
            store.add_turn(
                "r-gap-1",
                {
                    "actor": "reviewer",
                    "client_name": "Codex",
                    "expected_turn_seq": 1,
                    "seen_operator_msg_id": 1,
                    "action": "done",
                    "summary_primary": "GAP_R1_T2",
                    "summary_next": "OK",
                },
            )
            now[0] += 1.0
            store.add_project_operator_message("p-gap", {"text": "GAP_MSG_2", "target_role": "author"})
            now[0] += 1.0
            store.start_project_review(
                "p-gap",
                {
                    "room_id": "r-gap-2",
                    "expected_state_version": 3,
                    "done_items": ["S1", "S2"],
                    "remaining_items": [],
                    "final_review": False,
                    "initial_turn": {"summary_primary": "GAP_R2_T1", "summary_next": "Check"},
                },
            )
            now[0] += 1.0
            store.add_operator_message("r-gap-2", {"text": "GAP_MSG_3", "target_role": "reviewer"})

            # Initial full GET: 3 turns (2 in R1 + 1 in R2) and 3 operator messages:
            initial_full = store.get_project("p-gap")
            seq_after_init = int(initial_full["event_seq"])

            # Standalone cli_presence event (increments project.event_seq without changing history):
            now[0] += 1.0
            store._record_project_presence_event("p-gap")
            presence_ev = [
                e for e in store.events_since(seq_after_init) if e.get("event_type") == "cli_presence"
            ][0]

            # Add 2 messages (#4 and #5) AND 2 turns (#2 and #3) in active session r-gap-2:
            now[0] += 1.0
            store.add_operator_message("r-gap-2", {"text": "GAP_MSG_4_SKIPPED_IN_SUMMARY", "target_role": "both"})
            now[0] += 1.0
            store.add_operator_message("r-gap-2", {"text": "GAP_MSG_5_IN_SUMMARY", "target_role": "both"})
            now[0] += 1.0
            store.add_turn(
                "r-gap-2",
                {
                    "actor": "reviewer",
                    "client_name": "Codex",
                    "expected_turn_seq": 1,
                    "seen_operator_msg_id": 5,
                    "action": "return",
                    "summary_primary": "GAP_R2_T2_SKIPPED_IN_SUMMARY",
                    "summary_next": "Fix",
                },
            )
            now[0] += 1.0
            store.add_turn(
                "r-gap-2",
                {
                    "actor": "developer",
                    "client_name": "Antigravity",
                    "expected_turn_seq": 2,
                    "seen_operator_msg_id": 5,
                    "action": "review",
                    "summary_primary": "GAP_R2_T3_IN_SUMMARY",
                    "summary_next": "Recheck",
                },
            )
            snap_seq, snap_rooms, snap_projs = store.list_dashboard_snapshot()
            fresher_snap = {"event_seq": snap_seq, "rooms": snap_rooms, "projects": snap_projs}
            caught_up_full = store.get_project("p-gap")
            data_json = json.dumps(
                {
                    "initFull": initial_full,
                    "presenceEv": presence_ev,
                    "fresherSnap": fresher_snap,
                    "caughtUpFull": caught_up_full,
                },
                ensure_ascii=False,
            )

        self._run_dashboard_node_harness(
            f"const DATA = {data_json};\n"
            + r"""
const { doc, byId } = makeDom();
let activeES = null;
function FakeES() { this.listeners = {}; activeES = this; }
FakeES.prototype.addEventListener = function(ev, fn) { (this.listeners[ev] = this.listeners[ev] || []).push(fn); };
FakeES.prototype.close = function() {};
FakeES.prototype.emit = function(ev, obj) { (this.listeners[ev] || []).forEach(fn => fn({ data: JSON.stringify(obj) })); };

const win = {
  location: { pathname: "/p/p-gap", origin: "http://example.test:8765" },
  history: { replaceState() {}, pushState() {} },
  addEventListener() {}
};

let projGetCalls = 0;
let delayedResolvers = [];
async function fetchMock(url) {
  if (url === "/api/auth") return { ok: true, status: 200, async json() { return { require_read_auth: false, authenticated: true }; } };
  if (url === "/api/projects/p-gap") {
    projGetCalls += 1;
    if (projGetCalls === 1) {
      return { ok: true, status: 200, async json() { return { project: DATA.initFull }; } };
    }
    return new Promise(resolve => delayedResolvers.push(resolve));
  }
  throw new Error("unexpected fetch: " + url);
}

vm.runInNewContext(uiCode, {
  window: win, document: doc, navigator: {}, EventSource: FakeES, fetch: fetchMock,
  setInterval: () => 1, setTimeout: () => 1,
  Date, Number, String, Boolean, Object, Array, Set, Map, Math, JSON, encodeURIComponent
});

(async () => {
  await new Promise(r => setTimeout(r, 15));

  // 1. Initial GET loaded first (3 messages + 3 turns = 6 exact):
  assert(byId.appRoot.textContent.includes("Ревью: 2 · сообщений оператора: 3"), "initial exact 3 messages");
  assert.strictEqual(doc.getElementById("reviewTab_all").textContent, "Всё общение (6)", "initial exact 6 comm items");

  // 2. Standalone cli_presence event bumps project.event_seq without GET -> must NOT mark counts incomplete or trigger GET!
  activeES.emit("room_update", {
    event_seq: DATA.presenceEv.event_seq,
    event_type: "cli_presence",
    project: DATA.presenceEv.project
  });
  await new Promise(r => setTimeout(r, 10));
  assert.strictEqual(projGetCalls, 1, "cli_presence on caught-up detail does not trigger extra GET");
  assert(!byId.appRoot.textContent.includes("неполная история"), "cli_presence must not leave false incomplete-history marker");
  assert(byId.appRoot.textContent.includes("Ревью: 2 · сообщений оператора: 3"), "header stays exact after cli_presence");
  assert.strictEqual(doc.getElementById("reviewTab_all").textContent, "Всё общение (6)", "tab stays exact after cli_presence");

  // 3. Fresher SSE snapshot arrives after 2 new messages (#4, #5) and 2 new turns (#2, #3), while follow-up GET is delayed:
  activeES.emit("snapshot", DATA.fresherSnap);
  await new Promise(r => setTimeout(r, 10));
  const duringLagTxt = byId.appRoot.textContent;
  // Known history (GAP_MSG_1..3, GAP_R1_T1..2, GAP_R2_T1) + latest summary items (GAP_MSG_5_IN_SUMMARY, GAP_R2_T3_IN_SUMMARY) render right away:
  assert(duringLagTxt.includes("GAP_MSG_1") && duringLagTxt.includes("GAP_MSG_5_IN_SUMMARY") && duringLagTxt.includes("GAP_R2_T3_IN_SUMMARY"), "known + summary items shown immediately");
  assert(!duringLagTxt.includes("GAP_MSG_4_SKIPPED_IN_SUMMARY") && !duringLagTxt.includes("GAP_R2_T2_SKIPPED_IN_SUMMARY"), "skipped middle items not yet loaded");
  // Counts MUST be marked incomplete (≥4 messages, ≥8 items, показано переходов: 2 из 3) rather than pretending 4 and 8 are exact!
  assert(duringLagTxt.includes("Ревью: 2 · сообщений оператора: ≥4 (неполная история)"), "header marks ≥4 incomplete while snapshot leads GET: " + duringLagTxt);
  assert(doc.getElementById("reviewTab_all").textContent.includes("≥8 · неполная история"), "tab marks ≥8 incomplete while snapshot leads GET");
  assert(doc.getElementById("projectChapter_r-gap-2").textContent.includes("показано переходов: 2 из 3"), "active chapter marks 2 of 3 turns shown");

  // 4. Delayed GET resolves with 200 -> all 5 messages and 5 turns visible, exact 5 and 10 shown!
  while (delayedResolvers.length > 0) {
    delayedResolvers.shift()({ ok: true, status: 200, async json() { return { project: DATA.caughtUpFull }; } });
  }
  await new Promise(r => setTimeout(r, 15));
  const after200Txt = byId.appRoot.textContent;
  assert(!after200Txt.includes("неполная история"), "incomplete markers cleared once GET catches up");
  assert(after200Txt.includes("GAP_MSG_4_SKIPPED_IN_SUMMARY") && after200Txt.includes("GAP_R2_T2_SKIPPED_IN_SUMMARY"), "middle skipped items now visible");
  assert(after200Txt.includes("Ревью: 2 · сообщений оператора: 5"), "exact 5 messages after 200");
  assert.strictEqual(doc.getElementById("reviewTab_all").textContent, "Всё общение (10)", "exact 10 items after 200");
})().catch(err => { console.error(err); process.exit(1); });
"""
        )

    def test_ui_late_pre_close_sse_events_never_reopen_closed_project_or_unlock_composer_in_either_delivery_order(
        self,
    ) -> None:
        """Irreversible project completion survives delayed pre-close SSE progress_updated after 409+503 and out-of-order delivery while keeping draft."""
        with tempfile.TemporaryDirectory() as tmp:
            now = [5_000.0]
            store = ReviewStore(Path(tmp) / "irreversible_close.db", clock=lambda: now[0])
            for pid, rid in [("p-ord1", "r-ord1"), ("p-ord2", "r-ord2")]:
                store.create_project(
                    {
                        "project_id": pid,
                        "title": f"OrderProj_{pid}",
                        "goal": "G",
                        "developer_client": "Antigravity",
                        "reviewer_client": "Codex",
                        "remaining_items": ["S1"],
                    }
                )
                now[0] += 1.0
                store.start_project_review(
                    pid,
                    {
                        "room_id": rid,
                        "expected_state_version": 1,
                        "done_items": ["S1"],
                        "remaining_items": [],
                        "final_review": True,
                        "initial_turn": {"summary_primary": f"{pid}_T1", "summary_next": "Approve"},
                    },
                )

            open1 = store.get_project("p-ord1")
            open2 = store.get_project("p-ord2")
            seq1_before = int(open1["event_seq"])
            seq2_before = int(open2["event_seq"])

            # On server, reviewer calls progress (#8) then final done (#9) for both projects:
            now[0] += 1.0
            store.update_progress("r-ord1", {"actor": "reviewer", "expected_turn_seq": 1, "subtask": "Проверяю финал 1"})
            now[0] += 1.0
            store.add_turn(
                "r-ord1",
                {
                    "actor": "reviewer",
                    "client_name": "Codex",
                    "expected_turn_seq": 1,
                    "seen_operator_msg_id": 0,
                    "action": "done",
                    "summary_primary": "ORD1_FINAL_APPROVED",
                    "summary_next": "Done",
                },
            )
            evs1 = store.events_since(seq1_before, project_id="p-ord1")
            closed1 = store.get_project("p-ord1")

            now[0] += 1.0
            store.update_progress("r-ord2", {"actor": "reviewer", "expected_turn_seq": 1, "subtask": "Проверяю финал 2"})
            now[0] += 1.0
            store.add_turn(
                "r-ord2",
                {
                    "actor": "reviewer",
                    "client_name": "Codex",
                    "expected_turn_seq": 1,
                    "seen_operator_msg_id": 0,
                    "action": "done",
                    "summary_primary": "ORD2_FINAL_APPROVED",
                    "summary_next": "Done",
                },
            )
            evs2 = store.events_since(seq2_before, project_id="p-ord2")
            closed2 = store.get_project("p-ord2")

            data_json = json.dumps(
                {
                    "open1": open1,
                    "evs1": evs1,
                    "closed1": closed1,
                    "open2": open2,
                    "evs2": evs2,
                    "closed2": closed2,
                },
                ensure_ascii=False,
            )

        self._run_dashboard_node_harness(
            f"const DATA = {data_json};\n"
            + r"""
const { doc, byId } = makeDom();
function hasElapsedTimer(node) {
  if (!node) return false;
  const cls = String(node.className || "");
  if (cls.split(/\s+/).includes("js-elapsed")) return true;
  return (node.children || []).some(hasElapsedTimer);
}
let activeES = null;
function FakeES() { this.listeners = {}; activeES = this; }
FakeES.prototype.addEventListener = function(ev, fn) { (this.listeners[ev] = this.listeners[ev] || []).push(fn); };
FakeES.prototype.close = function() {};
FakeES.prototype.emit = function(ev, obj) { (this.listeners[ev] || []).forEach(fn => fn({ data: JSON.stringify(obj) })); };

const winListeners = {};
const win = {
  location: { pathname: "/p/p-ord1", origin: "http://example.test:8765" },
  history: {
    replaceState(_s, _t, u) { if (u) win.location.pathname = u; },
    pushState(_s, _t, u) { if (u) win.location.pathname = u; }
  },
  addEventListener(ev, fn) { (winListeners[ev] = winListeners[ev] || []).push(fn); }
};

let mode1 = "open";
let mode2 = "open";
async function fetchMock(url, opts) {
  if (url === "/api/auth") return { ok: true, status: 200, async json() { return { require_read_auth: false, authenticated: true }; } };
  if (url === "/api/projects/p-ord1") {
    if (mode1 === "open") return { ok: true, status: 200, async json() { return { project: DATA.open1 }; } };
    if (mode1 === "503") return { ok: false, status: 503, async json() { return { error: "down" }; } };
    return { ok: true, status: 200, async json() { return { project: DATA.closed1 }; } };
  }
  if (url === "/api/projects/p-ord2") {
    if (mode2 === "open") return { ok: true, status: 200, async json() { return { project: DATA.open2 }; } };
    return { ok: true, status: 200, async json() { return { project: DATA.closed2 }; } };
  }
  if ((url === "/api/projects/p-ord1/messages" || url === "/api/projects/p-ord2/messages") && opts && opts.method === "POST") {
    return { ok: false, status: 409, async json() { return { code: "project_closed", error: "closed" }; } };
  }
  throw new Error("unexpected fetch: " + url);
}

vm.runInNewContext(uiCode, {
  window: win, document: doc, navigator: {}, EventSource: FakeES, fetch: fetchMock,
  setInterval: () => 1, setTimeout: () => 1,
  Date, Number, String, Boolean, Object, Array, Set, Map, Math, JSON, encodeURIComponent
});

(async () => {
  await new Promise(r => setTimeout(r, 15));
  assert.strictEqual(DATA.evs1.length, 2, "expected progress_updated + project_approved events");

  // --- Order 1: 409 project_closed + GET 503 -> SSE progress_updated (#1) -> SSE project_approved (#2) -> GET 200 ---
  const ta1 = doc.getElementById("operatorMsgInput");
  ta1.value = "DRAFT_ORD1_MUST_STAY_READONLY";
  ta1.trigger("input");
  mode1 = "503";
  ta1.trigger("keydown", { metaKey: true, key: "Enter" });
  await new Promise(r => setTimeout(r, 15));

  assert.strictEqual(doc.getElementById("operatorMsgInput").readOnly, true, "draft locked read-only after 409");
  assert(!hasElapsedTimer(byId.appRoot), "timer extinguished after 409");

  // Deliver intermediate SSE event #1 (progress_updated, where project snapshot still had status='active') while GET is still 503:
  activeES.emit("room_update", DATA.evs1[0]);
  await new Promise(r => setTimeout(r, 15));

  assert(!byId.appRoot.textContent.includes("В работе"), "closed project MUST NOT revert to 'В работе' on late progress_updated");
  assert(!hasElapsedTimer(byId.appRoot), "timer MUST NOT reappear in unified view on late progress_updated");
  assert.strictEqual(doc.getElementById("projectStandaloneCompletionCard"), null, "still no false between-session completion card");
  assert.strictEqual(doc.getElementById("operatorMsgInput").readOnly, true, "composer MUST stay read-only on late progress_updated");
  assert.strictEqual(doc.getElementById("operatorMsgInput").value, "DRAFT_ORD1_MUST_STAY_READONLY", "draft intact after late progress_updated");
  assert.strictEqual(doc.getElementById("projectSendMsgBtn"), null, "send button MUST NOT reappear on closed project");

  doc.getElementById("reviewTab_1").click();
  assert(!hasElapsedTimer(byId.appRoot), "timer MUST NOT reappear in single-session tab on late progress_updated");
  doc.getElementById("reviewTab_all").click();

  // Now deliver SSE event #2 (project_approved) while GET recovers to 200:
  mode1 = "closed";
  activeES.emit("room_update", DATA.evs1[1]);
  await new Promise(r => setTimeout(r, 15));

  const feed1 = doc.getElementById("projectUnifiedFeed").textContent;
  assert.strictEqual(countOcc(feed1, "ORD1_FINAL_APPROVED"), 1, "final approval shown once in feed");
  assert.strictEqual(doc.getElementById("projectStandaloneCompletionCard"), null, "no duplicate completion card");
  assert.strictEqual(doc.getElementById("operatorMsgInput").readOnly, true, "draft remains read-only after project_approved");
  assert.strictEqual(doc.getElementById("operatorMsgInput").value, "DRAFT_ORD1_MUST_STAY_READONLY", "draft remains intact");
  assert(!byId.appRoot.textContent.includes("неполная история") && !byId.appRoot.textContent.includes("HTTP 503"), "history complete after 200");

  // --- Order 2: Navigate to /p/p-ord2, type draft, deliver project_approved FIRST, then out-of-order progress_updated SECOND ---
  win.location.pathname = "/p/p-ord2";
  winListeners.popstate[0]({ state: null });
  await new Promise(r => setTimeout(r, 15));

  const ta2 = doc.getElementById("operatorMsgInput");
  ta2.value = "DRAFT_ORD2_REVERSED_EVENTS";
  ta2.trigger("input");
  mode2 = "closed";

  activeES.emit("room_update", DATA.evs2[1]);
  activeES.emit("room_update", DATA.evs2[0]);
  await new Promise(r => setTimeout(r, 15));

  assert(!byId.appRoot.textContent.includes("В работе"), "out-of-order progress_updated after project_approved never reopens project");
  assert(!hasElapsedTimer(byId.appRoot), "zero timers after reversed events");
  assert.strictEqual(countOcc(doc.getElementById("projectUnifiedFeed").textContent, "ORD2_FINAL_APPROVED"), 1, "final approval shown once");
  assert.strictEqual(doc.getElementById("operatorMsgInput").readOnly, true, "draft read-only on p-ord2");
  assert.strictEqual(doc.getElementById("operatorMsgInput").value, "DRAFT_ORD2_REVERSED_EVENTS", "draft preserved on p-ord2");
})().catch(err => { console.error(err); process.exit(1); });
"""
        )

    def test_server_serves_dashboard_shell_and_version_header_on_projects_and_sessions_routes(
        self,
    ) -> None:
        from xreview.server import HttpResponse

        expected_sha = "a" * 40
        with tempfile.TemporaryDirectory() as tmp:
            harness = SwappableServerHarness(Path(tmp) / "routes.db", version=expected_sha)
            try:
                for route in ("/", "/projects", "/projects/", "/sessions", "/sessions/"):
                    res = harness.app.dispatch("GET", route, headers={"Accept": "text/html"})
                    assert isinstance(res, HttpResponse)
                    self.assertEqual(res.status, 200, route)
                    self.assertEqual(res.headers.get("X-XReview-Version"), expected_sha, route)
                    self.assertIn("text/html", res.headers.get("Content-Type", ""))
                    self.assertIn(b"Cross-Review", res.body)
            finally:
                harness.close()

    def test_ui_separates_projects_and_sessions_screens_with_contextual_back_and_popstate(
        self,
    ) -> None:
        self._run_dashboard_node_harness(
            r"""
const { doc, byId } = makeDom();
let activeES = null;
function FakeES() { this.listeners = {}; activeES = this; }
FakeES.prototype.addEventListener = function(ev, fn) { (this.listeners[ev] = this.listeners[ev] || []).push(fn); };
FakeES.prototype.close = function() {};
FakeES.prototype.emit = function(ev, obj) { (this.listeners[ev] || []).forEach(fn => fn({ data: JSON.stringify(obj) })); };

const winListeners = {};
const historyStack = [{ path: "/sessions", state: null }];
let histIdx = 0;
const win = {
  location: { pathname: "/sessions", origin: "http://example.test:8765" },
  history: {
    state: null,
    pushState(st, _t, u) {
      historyStack.splice(histIdx + 1);
      historyStack.push({ path: u, state: st });
      histIdx = historyStack.length - 1;
      win.location.pathname = u;
      win.history.state = st;
    }
  },
  addEventListener(ev, fn) { (winListeners[ev] = winListeners[ev] || []).push(fn); }
};

const pItem = {
  project_id: "p-screen", title: "PROJECT_ON_OWN_SCREEN", goal: "G", current_stage: "S1",
  developer_client: "Antigravity", reviewer_client: "Codex", status: "active", phase: "developing",
  done_items: [], remaining_items: ["S1"], deferred_items: [], review_count: 0, active_room_id: null,
  reviews: [], operator_messages: [], state_version: 1, event_seq: 3, updated_at: 100
};
const rSolo = {
  room_id: "r-screen", project_id: null, title: "SOLO_ON_OWN_SCREEN", subtask: "Audit",
  developer_client: "Antigravity", reviewer_client: "Codex", ball: "reviewer", work_state: "in_progress",
  turn_count: 1, event_seq: 4, updated_at: 110, ball_updated_at: 110,
  latest_turn: { seq: 1, actor: "developer", client_name: "Antigravity", action: "review", ball_after: "reviewer", summary_primary: "S", summary_next: "N", created_at: 110 },
  turns: [{ seq: 1, actor: "developer", client_name: "Antigravity", action: "review", ball_after: "reviewer", summary_primary: "S", summary_next: "N", details: "", created_at: 110 }],
  operator_messages: []
};

async function fetchMock(url) {
  if (url === "/api/auth") return { ok: true, status: 200, async json() { return { require_read_auth: false, authenticated: true }; } };
  if (url === "/api/projects/p-screen") return { ok: true, status: 200, async json() { return { project: pItem }; } };
  if (url === "/api/rooms/r-screen") return { ok: true, status: 200, async json() { return { room: rSolo }; } };
  throw new Error("unexpected fetch: " + url);
}

vm.runInNewContext(uiCode, {
  window: win, document: doc, navigator: {}, EventSource: FakeES, fetch: fetchMock,
  setInterval: () => 1, setTimeout: () => 1,
  Date, Number, String, Boolean, Object, Array, Set, Map, Math, JSON, encodeURIComponent
});

(async () => {
  await new Promise(r => setTimeout(r, 10));
  activeES.emit("snapshot", { event_seq: 5, rooms: [rSolo], projects: [pItem] });

  // Direct boot on /sessions renders Standalone Sessions screen ONLY
  assert(doc.getElementById("overviewSessionsZone"), "direct /sessions renders sessions zone");
  assert.strictEqual(doc.getElementById("overviewProjectsZone"), null, "direct /sessions omits projects zone");
  assert(byId.appRoot.textContent.includes("SOLO_ON_OWN_SCREEN"));
  assert(!byId.appRoot.textContent.includes("PROJECT_ON_OWN_SCREEN"));
  assert(byId.navSessionsScreenBtn.className.includes("active"));

  // Open standalone session -> back button says "← К разовым сессиям" and returns to /sessions
  doc.getElementById("overviewSessionsZone").children[1].children[0].click();
  await new Promise(r => setTimeout(r, 10));
  assert.strictEqual(win.location.pathname, "/r/r-screen");
  const backToSess = findBtnByText(byId.appRoot, "← К разовым сессиям");
  assert(backToSess, "standalone room back button points to standalone sessions");
  backToSess.click();
  assert.strictEqual(win.location.pathname, "/sessions");

  // Switch to Projects screen -> renders Projects ONLY; open project -> back button says "← К проектам" and returns to /
  doc.getElementById("screenProjectsBtn").click();
  assert.strictEqual(win.location.pathname, "/");
  assert(doc.getElementById("overviewProjectsZone"), "Projects screen renders projects zone");
  assert.strictEqual(doc.getElementById("overviewSessionsZone"), null, "Projects screen omits sessions zone");
  assert(byId.appRoot.textContent.includes("PROJECT_ON_OWN_SCREEN"));
  assert(!byId.appRoot.textContent.includes("SOLO_ON_OWN_SCREEN"));

  doc.getElementById("projectCard_p-screen").click();
  await new Promise(r => setTimeout(r, 10));
  assert.strictEqual(win.location.pathname, "/p/p-screen");
  const backToProj = findBtnByText(byId.appRoot, "← К проектам");
  assert(backToProj, "project back button points to projects");
  backToProj.click();
  assert.strictEqual(win.location.pathname, "/");

  // Browser Back (popstate) from / -> /p/p-screen -> / -> /sessions restores each screen accurately
  histIdx -= 2; // back to /
  win.location.pathname = historyStack[histIdx].path;
  winListeners.popstate[0]({ state: historyStack[histIdx].state });
  assert(doc.getElementById("overviewProjectsZone") && !doc.getElementById("overviewSessionsZone"));

  histIdx -= 1; // back to /sessions
  win.location.pathname = historyStack[histIdx].path;
  winListeners.popstate[0]({ state: historyStack[histIdx].state });
  assert(doc.getElementById("overviewSessionsZone") && !doc.getElementById("overviewProjectsZone"));
})().catch(err => { console.error(err); process.exit(1); });
"""
        )

    def test_legacy_projects_schema_migrates_goal_spec_artifacts_and_pause_columns(self) -> None:
        with tempfile.TemporaryDirectory() as tmp_str:
            db_path = Path(tmp_str) / "legacy_proj.db"
            conn = sqlite3.connect(str(db_path))
            conn.executescript(
                """
                CREATE TABLE projects (
                    project_id TEXT PRIMARY KEY,
                    title TEXT NOT NULL,
                    goal TEXT NOT NULL DEFAULT '',
                    current_stage TEXT NOT NULL DEFAULT '',
                    developer_client TEXT NOT NULL,
                    reviewer_client TEXT NOT NULL DEFAULT '',
                    status TEXT NOT NULL DEFAULT 'active',
                    completed_by TEXT,
                    completion_summary TEXT NOT NULL DEFAULT '',
                    done_items_json TEXT NOT NULL DEFAULT '[]',
                    remaining_items_json TEXT NOT NULL DEFAULT '[]',
                    deferred_items_json TEXT NOT NULL DEFAULT '[]',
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
                INSERT INTO projects (
                    project_id, title, goal, current_stage, developer_client, reviewer_client,
                    done_items_json, remaining_items_json, created_at, updated_at
                ) VALUES (
                    'leg-p1', 'Legacy Project', 'Original headline goal', 'Stage 1',
                    'Antigravity', 'Codex', '[]', '["Stage 1"]', 100.0, 100.0
                );
                """
            )
            conn.close()

            store = ReviewStore(db_path)
            try:
                proj = store.get_project("leg-p1")
                self.assertEqual(proj["goal"], "Original headline goal")
                self.assertEqual(proj["goal_spec"], "")
                self.assertEqual(proj["artifacts"], [])
                self.assertFalse(proj["operator_paused"])
                self.assertEqual(proj["pause_reason"], "")
                self.assertIsNone(proj["paused_at"])
                self.assertEqual(proj["phase"], "developing")
            finally:
                store.close()

    def test_artifact_updates_preserve_omitted_content_clear_empty_string_and_stabilize_updated_at(
        self,
    ) -> None:
        with tempfile.TemporaryDirectory() as tmp_str:
            now = [1_000.0]
            store = ReviewStore(Path(tmp_str) / "art_merge.db", clock=lambda: now[0])
            try:
                p0 = store.create_project(
                    {
                        "project_id": "p-art",
                        "title": "Artifact Merge",
                        "goal": "Keep artifacts accurate across stages",
                        "goal_spec": "## Outcome\n- Accurate live artifacts\n- Verified completion gate",
                        "developer_client": "Antigravity",
                        "remaining_items": ["Stage 1", "Stage 2"],
                        "artifacts": [
                            {
                                "key": "spec",
                                "title": "Formal Specification",
                                "status": "ready",
                                "summary": "Approved spec v1",
                                "location": "docs/spec.md",
                                "content": "## Spec v1\nAll invariants listed.",
                            },
                            {
                                "key": "api",
                                "title": "HTTP API",
                                "status": "in_progress",
                                "summary": "Endpoints in progress",
                                "content": "## API Draft\nWork in progress.",
                            },
                        ],
                    }
                )
                self.assertEqual(p0["goal_spec"], "## Outcome\n- Accurate live artifacts\n- Verified completion gate")
                self.assertEqual(p0["artifacts"][0]["updated_at"], 1_000.0)
                self.assertEqual(p0["artifacts"][1]["updated_at"], 1_000.0)

                # Omitting `content` preserves stored Markdown; untouched `spec` keeps `updated_at == 1000.0`.
                now[0] = 1_050.0
                p1 = store.update_project_progress(
                    "p-art",
                    {
                        "actor": "author",
                        "expected_state_version": p0["state_version"],
                        "artifacts": [
                            {
                                "key": "spec",
                                "title": "Formal Specification",
                                "status": "ready",
                                "summary": "Approved spec v1",
                                "location": "docs/spec.md",
                            },
                            {
                                "key": "api",
                                "title": "HTTP API",
                                "status": "ready",
                                "summary": "Endpoints ready for review",
                            },
                        ],
                    },
                )["project"]
                self.assertEqual(p1["artifacts"][0]["content"], "## Spec v1\nAll invariants listed.")
                self.assertEqual(p1["artifacts"][0]["updated_at"], 1_000.0)
                self.assertEqual(p1["artifacts"][1]["content"], "## API Draft\nWork in progress.")
                self.assertEqual(p1["artifacts"][1]["updated_at"], 1_050.0)

                # Explicit `"content": ""` clears content; deleting `spec` and re-adding it later does NOT resurrect old content.
                now[0] = 1_100.0
                p2 = store.update_project_progress(
                    "p-art",
                    {
                        "actor": "author",
                        "expected_state_version": p1["state_version"],
                        "artifacts": [
                            {
                                "key": "api",
                                "title": "HTTP API",
                                "status": "ready",
                                "summary": "Endpoints ready for review",
                                "content": "",
                            }
                        ],
                    },
                )["project"]
                self.assertEqual([a["key"] for a in p2["artifacts"]], ["api"])
                self.assertEqual(p2["artifacts"][0]["content"], "")
                self.assertFalse(p2["artifacts"][0]["has_content"])

                now[0] = 1_150.0
                p3 = store.update_project_progress(
                    "p-art",
                    {
                        "actor": "author",
                        "expected_state_version": p2["state_version"],
                        "artifacts": [
                            {
                                "key": "spec",
                                "title": "Formal Specification Recreated",
                                "status": "planned",
                                "summary": "Fresh spec placeholder",
                            }
                        ],
                    },
                )["project"]
                self.assertEqual(p3["artifacts"][0]["content"], "")
                self.assertFalse(p3["artifacts"][0]["has_content"])
            finally:
                store.close()

    def test_author_cannot_self_verify_artifact_and_editing_verified_artifact_resets_status_to_ready(
        self,
    ) -> None:
        with tempfile.TemporaryDirectory() as tmp_str:
            now = [2_000.0]
            harness = SwappableServerHarness(Path(tmp_str) / "art_ver.db", clock=lambda: now[0])
            try:
                client = harness.client()
                with self.assertRaises(RemoteAPIError) as bad_create:
                    client.create_project(
                        title="Bad Self Verify",
                        goal="Test author self-verify rejection",
                        remaining_items=["Stage 1"],
                        artifacts=[
                            {
                                "key": "spec",
                                "title": "Spec",
                                "status": "verified",
                                "summary": "Cannot self-verify",
                            }
                        ],
                    )
                self.assertEqual(bad_create.exception.status, 400)

                proj = client.create_project(
                    project_id="p-ver",
                    room_id="r-ver-1",
                    title="Verification Rules",
                    goal="Enforce reviewer verification",
                    remaining_items=["Stage 1", "Stage 2"],
                    artifacts=[
                        {
                            "key": "spec",
                            "title": "Architecture Spec",
                            "status": "ready",
                            "summary": "Spec ready",
                            "content": "v1 content",
                        },
                        {
                            "key": "ui",
                            "title": "Web UI",
                            "status": "planned",
                            "summary": "Planned for Stage 2",
                        },
                    ],
                    initial_turn={"summary_primary": "Opened Stage 1", "summary_next": "Verify spec"},
                )

                # Reviewer cannot verify a `planned` artifact (`ui`) or verify without `expected_state_version`.
                with self.assertRaises(RemoteAPIError) as missing_ver:
                    client.send_project_turn(
                        project_id="p-ver",
                        room_id="r-ver-1",
                        actor="reviewer",
                        expected_turn_seq=1,
                        action="return",
                        summary_primary="Missing version",
                        summary_next="Fix",
                        verified_artifact_keys=["spec"],
                    )
                self.assertEqual(missing_ver.exception.status, 400)

                with self.assertRaises(RemoteAPIError) as unfin_ver:
                    client.send_project_turn(
                        project_id="p-ver",
                        room_id="r-ver-1",
                        actor="reviewer",
                        expected_turn_seq=1,
                        expected_state_version=proj["state_version"],
                        action="return",
                        summary_primary="Cannot verify planned",
                        summary_next="Fix",
                        verified_artifact_keys=["ui"],
                    )
                self.assertEqual(unfin_ver.exception.status, 400)

                # Reviewer explicitly verifies `spec` while closing intermediate Review #1 (`done`).
                now[0] = 2_030.0
                rev_done = client.send_project_turn(
                    project_id="p-ver",
                    room_id="r-ver-1",
                    actor="reviewer",
                    expected_turn_seq=1,
                    expected_state_version=proj["state_version"],
                    seen_operator_msg_id=0,
                    action="done",
                    summary_primary="Spec verified",
                    summary_next="Build UI",
                    verified_artifact_keys=["spec"],
                )["project"]
                self.assertEqual(rev_done["phase"], "developing")
                art_by_key = {a["key"]: a for a in rev_done["artifacts"]}
                self.assertEqual(art_by_key["spec"]["status"], "verified")
                self.assertEqual(art_by_key["spec"]["updated_at"], 2_030.0)
                self.assertEqual(art_by_key["ui"]["status"], "planned")

                # Author re-sending unchanged `spec` as `verified` preserves `verified` and `updated_at`;
                # modifying `spec` while sending `status="verified"` automatically downgrades it to `ready`!
                now[0] = 2_060.0
                kept = client.update_project_progress(
                    project_id="p-ver",
                    actor="author",
                    expected_state_version=rev_done["state_version"],
                    artifacts=[
                        {
                            "key": "spec",
                            "title": "Architecture Spec",
                            "status": "verified",
                            "summary": "Spec ready",
                        },
                        {
                            "key": "ui",
                            "title": "Web UI",
                            "status": "in_progress",
                            "summary": "Building UI",
                        },
                    ],
                )["project"]
                kept_spec = {a["key"]: a for a in kept["artifacts"]}["spec"]
                self.assertEqual(kept_spec["status"], "verified")
                self.assertEqual(kept_spec["updated_at"], 2_030.0)

                now[0] = 2_090.0
                downgraded = client.update_project_progress(
                    project_id="p-ver",
                    actor="author",
                    expected_state_version=kept["state_version"],
                    artifacts=[
                        {
                            "key": "spec",
                            "title": "Architecture Spec",
                            "status": "verified",
                            "summary": "Spec edited in Stage 2",
                            "content": "v2 modified content",
                        },
                        {
                            "key": "ui",
                            "title": "Web UI",
                            "status": "ready",
                            "summary": "UI ready",
                        },
                    ],
                )["project"]
                down_spec = {a["key"]: a for a in downgraded["artifacts"]}["spec"]
                self.assertEqual(down_spec["status"], "ready")
                self.assertEqual(down_spec["updated_at"], 2_090.0)
            finally:
                harness.close()

    def test_unfinished_artifacts_block_final_review_and_project_completion_atomically(self) -> None:
        with tempfile.TemporaryDirectory() as tmp_str:
            harness = SwappableServerHarness(Path(tmp_str) / "art_gate.db")
            try:
                client = harness.client()
                p = client.create_project(
                    project_id="p-gate",
                    title="Completion Gate",
                    goal="Never close with unfinished artifacts",
                    remaining_items=["Stage 1"],
                    artifacts=[
                        {
                            "key": "code",
                            "title": "Implementation",
                            "status": "ready",
                            "summary": "Code ready",
                        },
                        {
                            "key": "tests",
                            "title": "Regression Suite",
                            "status": "in_progress",
                            "summary": "Still writing tests",
                        },
                    ],
                )

                # 1. Opening `final_review=True` while `tests` is `in_progress` fails atomically without creating a room.
                with self.assertRaises(RemoteAPIError) as err_final_open:
                    client.start_project_review(
                        project_id="p-gate",
                        expected_state_version=p["state_version"],
                        done_items=["Stage 1"],
                        remaining_items=[],
                        final_review=True,
                        summary_primary="Premature final review",
                        summary_next="Approve",
                    )
                self.assertEqual(err_final_open.exception.status, 400)
                self.assertEqual(client.get_project("p-gate")["review_count"], 0)

                # 2. `complete_project` while `tests` is `in_progress` fails atomically.
                p_map_done = client.update_project_progress(
                    project_id="p-gate",
                    actor="author",
                    expected_state_version=p["state_version"],
                    done_items=["Stage 1"],
                    remaining_items=[],
                )["project"]
                with self.assertRaises(RemoteAPIError) as err_comp:
                    client.complete_project(
                        project_id="p-gate",
                        actor="author",
                        expected_state_version=p_map_done["state_version"],
                        summary_primary="Premature close",
                    )
                self.assertEqual(err_comp.exception.status, 400)
                self.assertEqual(client.get_project("p-gate")["status"], "active")

                # 3. Once `tests` reaches `ready`, final review opens and final reviewer `done` promotes all `ready -> verified`!
                rev_opened = client.start_project_review(
                    project_id="p-gate",
                    room_id="r-gate-final",
                    expected_state_version=p_map_done["state_version"],
                    done_items=["Stage 1"],
                    remaining_items=[],
                    final_review=True,
                    artifacts=[
                        {
                            "key": "code",
                            "title": "Implementation",
                            "status": "ready",
                            "summary": "Code ready",
                        },
                        {
                            "key": "tests",
                            "title": "Regression Suite",
                            "status": "ready",
                            "summary": "All tests passing",
                        },
                    ],
                    summary_primary="Ready for final review",
                    summary_next="Verify and close",
                )
                done_res = client.send_project_turn(
                    project_id="p-gate",
                    room_id="r-gate-final",
                    actor="reviewer",
                    expected_turn_seq=1,
                    seen_operator_msg_id=0,
                    action="done",
                    summary_primary="All artifacts verified and goal achieved",
                    summary_next="Completed",
                )["project"]
                self.assertEqual(done_res["status"], "completed")
                self.assertTrue(done_res["approved_by_reviewer"])
                self.assertEqual(
                    [a["status"] for a in done_res["artifacts"]],
                    ["verified", "verified"],
                )
                # Closed final review's frozen `map_snapshot` also records `verified` statuses:
                self.assertEqual(
                    [a["status"] for a in done_res["latest_room"]["map_snapshot"]["artifacts"]],
                    ["verified", "verified"],
                )

                # 4. Separate check: author `complete_project` on ready artifacts leaves them `ready` (not `verified`).
                p_auth = client.create_project(
                    project_id="p-auth-close",
                    title="Author Close",
                    goal="Author closes without reviewer verification",
                    remaining_items=["Stage 1"],
                    artifacts=[
                        {
                            "key": "doc",
                            "title": "Doc",
                            "status": "ready",
                            "summary": "Ready doc",
                        }
                    ],
                )
                closed_by_auth = client.complete_project(
                    project_id="p-auth-close",
                    actor="author",
                    expected_state_version=p_auth["state_version"],
                    done_items=["Stage 1"],
                    remaining_items=[],
                    summary_primary="Closed by author",
                )["project"]
                self.assertEqual(closed_by_auth["status"], "completed")
                self.assertFalse(closed_by_auth["approved_by_reviewer"])
                self.assertEqual(closed_by_auth["artifacts"][0]["status"], "ready")
            finally:
                harness.close()

    def test_summary_views_omit_artifact_content_while_detail_views_include_content_and_freeze_closed_review_snapshots(
        self,
    ) -> None:
        with tempfile.TemporaryDirectory() as tmp_str:
            tmp = Path(tmp_str)
            harness = SwappableServerHarness(tmp / "views.db")
            state_dir = tmp / "cli-state"
            try:
                rc_start, docs_start = self._run_cli(
                    harness,
                    state_dir,
                    ["start"],
                    payload={
                        "project_id": "p-views",
                        "room_id": "r-views-1",
                        "title": "Views & Snapshots",
                        "goal": "Keep list payloads compact",
                        "goal_spec": "Spec v1",
                        "remaining_items": ["Stage 1", "Stage 2"],
                        "artifacts": [
                            {
                                "key": "report",
                                "title": "Audit Report",
                                "status": "ready",
                                "summary": "Stage 1 report",
                                "content": "FULL_MARKDOWN_REPORT_BODY_V1",
                            }
                        ],
                        "summary": "Opened Review 1",
                        "next": "Review Stage 1",
                    },
                )
                self.assertEqual(rc_start, 0)
                # Compact CLI mutation output omits `content` while keeping `has_content: True`:
                cli_art = docs_start[0]["project"]["artifacts"][0]
                self.assertNotIn("content", cli_art)
                self.assertTrue(cli_art["has_content"])

                # `bin/xreview status /p/p-views` returns full `content`:
                rc_st, docs_st = self._run_cli(
                    harness,
                    state_dir,
                    ["status", "http://127.0.0.1:8765/p/p-views"],
                )
                self.assertEqual(rc_st, 0)
                self.assertEqual(
                    docs_st[0]["project"]["artifacts"][0]["content"],
                    "FULL_MARKDOWN_REPORT_BODY_V1",
                )

                # `GET /api/projects` list omits `content` while keeping `has_content`:
                client = harness.client()
                listed = client.list_projects()
                self.assertEqual(len(listed), 1)
                self.assertNotIn("content", listed[0]["artifacts"][0])
                self.assertTrue(listed[0]["artifacts"][0]["has_content"])

                # Close Review 1, then modify `goal_spec` and `artifacts` in Stage 2 -> Review 1's `map_snapshot` stays frozen!
                client.send_project_turn(
                    project_id="p-views",
                    room_id="r-views-1",
                    actor="reviewer",
                    expected_turn_seq=1,
                    seen_operator_msg_id=0,
                    action="done",
                    summary_primary="Approved R1",
                    summary_next="Proceed to Stage 2",
                )
                p_after_r1 = client.get_project("p-views")
                client.update_project_progress(
                    project_id="p-views",
                    actor="author",
                    expected_state_version=p_after_r1["state_version"],
                    goal_spec="Spec v2 updated",
                    artifacts=[
                        {
                            "key": "report",
                            "title": "Audit Report v2",
                            "status": "in_progress",
                            "summary": "Rewriting report",
                            "content": "FULL_MARKDOWN_REPORT_BODY_V2",
                        }
                    ],
                )
                p_stage2 = client.get_project("p-views")
                self.assertEqual(p_stage2["goal_spec"], "Spec v2 updated")
                r1_snap = p_stage2["reviews"][0]["map_snapshot"]
                self.assertEqual(r1_snap["goal_spec"], "Spec v1")
                self.assertEqual(r1_snap["artifacts"][0]["title"], "Audit Report")
                self.assertNotIn("content", r1_snap["artifacts"][0])
            finally:
                harness.close()

    def test_large_cyrillic_multi_artifact_payload_succeeds_under_2mib_body_limit(self) -> None:
        with tempfile.TemporaryDirectory() as tmp_str:
            harness = SwappableServerHarness(Path(tmp_str) / "large_utf8.db")
            try:
                client = harness.client()
                cyrillic_block = ("Раздел спецификации и проверки инвариантов хранилища. " * 280)[:15_000]
                large_artifacts = [
                    {
                        "key": f"art-{idx}",
                        "title": f"Артефакт этапа № {idx}",
                        "status": "ready",
                        "summary": f"Подробный актуальный артефакт № {idx}",
                        "content": cyrillic_block,
                    }
                    for idx in range(12)
                ]
                # 12 * ~28 KB UTF-8 > 330 KB (exceeds the old 256 KiB limit, well within 2 MiB)
                created = client.create_project(
                    project_id="p-large",
                    title="Крупный пакет артефактов",
                    goal="Хранить до 30 актуальных артефактов на русском языке",
                    goal_spec="Формальное описание цели " * 120,
                    remaining_items=["Этап 1"],
                    artifacts=large_artifacts,
                )
                self.assertEqual(len(created["artifacts"]), 12)
                self.assertEqual(len(created["artifacts"][11]["content"]), len(cyrillic_block))
            finally:
                harness.close()

    def test_client_rejects_goal_spec_and_artifacts_before_creating_stripped_project_on_old_server(
        self,
    ) -> None:
        with tempfile.TemporaryDirectory() as tmp_str:
            tmp = Path(tmp_str)
            calls: list[tuple[str, str]] = []

            def _old_server_transport(
                method: str,
                path: str,
                headers: dict[str, str],
                body: bytes | None,
                timeout: float,
            ) -> tuple[int, bytes]:
                calls.append((method, path))
                if method == "GET" and path == "/api/health":
                    return 200, b'{"status":"ok","version":"old-1642649"}'
                raise AssertionError(f"POST must never be sent to an outdated server: {method} {path}")

            old_client: ReviewClient | None = None

            def _make_old_client(base_url: str = "http://127.0.0.1:8765", token: str | None = None) -> ReviewClient:
                nonlocal old_client
                c = ReviewClient(base_url=base_url, token=token)

                def _wrapped_transport(
                    method: str,
                    path: str,
                    headers: dict[str, str],
                    body: bytes | None,
                    timeout: float,
                ) -> tuple[int, bytes]:
                    # Simulate old HTTP server headers (X-XReview-Version present, X-XReview-Capabilities absent).
                    c._capture_response_headers({"X-XReview-Version": "1" * 40})
                    return _old_server_transport(method, path, headers, body, timeout)

                c._transport = _wrapped_transport
                old_client = c
                return c

            cfg_dir = tmp / "old-srv-cfg"
            cfg_dir.mkdir()
            pf = tmp / "start-new-fields.json"
            pf.write_text(
                json.dumps(
                    {
                        "server": "http://127.0.0.1:8765",
                        "title": "New Project on Old Server",
                        "goal": "Headline",
                        "goal_spec": "Detailed spec that old server would drop",
                        "remaining_items": ["Stage 1"],
                        "artifacts": [
                            {
                                "key": "spec",
                                "title": "Spec",
                                "status": "ready",
                                "summary": "Ready",
                            }
                        ],
                    }
                ),
                encoding="utf-8",
            )
            state_dir_for_old = cfg_dir / "state"
            with (
                patch.dict(
                    os.environ,
                    {
                        "XREVIEW_CONFIG_DIR": str(cfg_dir),
                        "XREVIEW_STATE_DIR": str(state_dir_for_old),
                    },
                    clear=False,
                ),
                patch.object(cli, "ReviewClient", side_effect=_make_old_client),
            ):
                with self.assertRaises(RemoteAPIError) as err:
                    cli.main(["start", "--payload-file", str(pf)])
            self.assertEqual(err.exception.status, 501)
            self.assertEqual(err.exception.code, "feature_not_supported")
            self.assertEqual(calls, [("GET", "/api/health")])
            self.assertIsNotNone(old_client)
            # Pending request journal was cleaned up on 501 so no stale request_id remains:
            state_files = list(state_dir_for_old.glob("pending-*.json"))
            self.assertEqual(state_files, [])

    def test_checkpoint_pause_finishes_open_review_parks_author_without_bumping_state_version_and_wakes_on_resume(
        self,
    ) -> None:
        with tempfile.TemporaryDirectory() as tmp_str:
            harness = SwappableServerHarness(Path(tmp_str) / "pause.db")
            try:
                author = harness.client()
                reviewer = harness.client()
                operator = harness.client()

                proj = author.create_project(
                    project_id="p-pause",
                    room_id="r-pause-1",
                    title="Checkpoint Pause",
                    goal="Reach checkpoint cleanly and hold until resumed",
                    remaining_items=["Stage 1", "Stage 2"],
                    artifacts=[
                        {
                            "key": "plan",
                            "title": "Stage Plan",
                            "status": "ready",
                            "summary": "Initial stage plan",
                        }
                    ],
                    initial_turn={"summary_primary": "Opened Review 1", "summary_next": "Approve plan"},
                )
                ver_before_pause = proj["state_version"]

                # 1. Operator requests pause while Review #1 is open:
                #    `state_version` MUST NOT change, `phase` remains `"in_review"` with `operator_paused=True`.
                paused_in_rev = operator.pause_project("p-pause", reason="Ждём подтверждения бюджета")["project"]
                self.assertEqual(paused_in_rev["state_version"], ver_before_pause)
                self.assertEqual(paused_in_rev["phase"], "in_review")
                self.assertTrue(paused_in_rev["operator_paused"])
                self.assertEqual(paused_in_rev["pause_reason"], "Ждём подтверждения бюджета")

                # Start author background listener watching `r-pause-1`:
                wake_holder: dict[str, Any] = {}
                listener_started = threading.Event()

                def _author_wait() -> None:
                    listener_started.set()
                    wake_holder["outcome"] = author.listen_for_project(
                        "p-pause",
                        role="author",
                        watched_room_id="r-pause-1",
                        overall_timeout_sec=4.0,
                    )

                wait_thread = threading.Thread(target=_author_wait, daemon=True)
                wait_thread.start()
                listener_started.wait(timeout=1.0)
                time.sleep(0.08)

                # 2. Active Review #1 is allowed to finish to its checkpoint (`done`):
                done_r1 = reviewer.send_project_turn(
                    project_id="p-pause",
                    room_id="r-pause-1",
                    actor="reviewer",
                    expected_turn_seq=1,
                    expected_state_version=ver_before_pause,
                    seen_operator_msg_id=0,
                    action="done",
                    summary_primary="Plan approved",
                    summary_next="Pause at checkpoint",
                    verified_artifact_keys=["plan"],
                )["project"]
                self.assertEqual(done_r1["phase"], "paused")
                self.assertTrue(done_r1["operator_paused"])
                self.assertIsNone(done_r1["active_room"])

                # Author listener MUST stay parked while `phase == "paused"`!
                time.sleep(0.15)
                self.assertTrue(wait_thread.is_alive())
                self.assertNotIn("outcome", wake_holder)

                # While paused at checkpoint: saving `progress` and `operator_messages` works,
                # whereas opening Review #2 or completing the project is blocked with `409 project_paused`!
                prog_while_paused = author.update_project_progress(
                    project_id="p-pause",
                    actor="author",
                    expected_state_version=done_r1["state_version"],
                    current_stage="На контрольной точке после Этапа 1",
                )["project"]
                self.assertEqual(prog_while_paused["phase"], "paused")
                operator.send_project_operator_message("p-pause", text="Бюджет согласован, продолжаем!")

                with self.assertRaises(RemoteAPIError) as blocked_rev:
                    author.start_project_review(
                        project_id="p-pause",
                        expected_state_version=prog_while_paused["state_version"],
                        done_items=["Stage 1"],
                        remaining_items=["Stage 2"],
                        summary_primary="Blocked while paused",
                        summary_next="Review",
                    )
                self.assertEqual(blocked_rev.exception.status, 409)
                self.assertEqual(blocked_rev.exception.code, "project_paused")

                # 3. Operator resumes project -> `phase` becomes `"developing"` and sleeping author wakes immediately!
                resumed = operator.resume_project("p-pause")["project"]
                self.assertEqual(resumed["phase"], "developing")
                self.assertFalse(resumed["operator_paused"])
                self.assertEqual(resumed["pause_reason"], "")

                wait_thread.join(timeout=2.0)
                self.assertFalse(wait_thread.is_alive())
                self.assertEqual(wake_holder["outcome"]["event"], "ball_ready")
                self.assertEqual(wake_holder["outcome"]["project"]["phase"], "developing")
                self.assertEqual(wake_holder["outcome"]["room"]["room_id"], "r-pause-1")
                self.assertEqual(wake_holder["outcome"]["room"]["ball"], "done")

                # 4. Also verify pause requested during `final_review=True`: final reviewer `done` closes the room
                #    and verifies artifacts, but parks the project at `phase == "paused"` instead of irreversible completion!
                rev2 = author.start_project_review(
                    project_id="p-pause",
                    room_id="r-pause-final",
                    expected_state_version=resumed["state_version"],
                    done_items=["Stage 1", "Stage 2"],
                    remaining_items=[],
                    final_review=True,
                    artifacts=[
                        {
                            "key": "plan",
                            "title": "Stage Plan",
                            "status": "verified",
                            "summary": "Initial stage plan",
                        },
                        {
                            "key": "release",
                            "title": "Release Package",
                            "status": "ready",
                            "summary": "Ready release",
                        },
                    ],
                    summary_primary="Final review",
                    summary_next="Verify release",
                )
                operator.pause_project("p-pause", reason="Не закрывать проект до финальной отмашки")
                held_final = reviewer.send_project_turn(
                    project_id="p-pause",
                    room_id="r-pause-final",
                    actor="reviewer",
                    expected_turn_seq=1,
                    seen_operator_msg_id=resumed["last_operator_msg_id"],
                    action="done",
                    summary_primary="Release verified",
                    summary_next="Parked before project close",
                )["project"]
                self.assertEqual(held_final["status"], "active")
                self.assertEqual(held_final["phase"], "paused")
                self.assertEqual(
                    [a["status"] for a in held_final["artifacts"]],
                    ["verified", "verified"],
                )
            finally:
                harness.close()

    def test_interrupted_start_preserves_request_id_across_transient_501_and_prevents_duplicate_project(
        self,
    ) -> None:
        with tempfile.TemporaryDirectory() as tmp_str:
            tmp = Path(tmp_str)
            harness = SwappableServerHarness(tmp / "dup_guard.db")
            cfg_dir = tmp / "dup-cfg"
            cfg_dir.mkdir()
            pf = tmp / "start-proj.json"
            pf.write_text(
                json.dumps(
                    {
                        "server": "http://127.0.0.1:8765",
                        "title": "No Duplicate After Transient 501",
                        "goal": "Preserve request_id journal",
                        "goal_spec": "## Formal Goal\nMust create only one project",
                        "remaining_items": ["Stage 1"],
                    }
                ),
                encoding="utf-8",
            )
            try:
                mode = ["drop_after_post"]

                def _make_flaky_client(base_url: str = "http://127.0.0.1:8765", token: str | None = None) -> ReviewClient:
                    real_c = harness.client(token=token)
                    real_c.base_url = base_url.rstrip("/")
                    real_transport = real_c._transport

                    def _flaky_transport(
                        method: str,
                        path: str,
                        headers: dict[str, str],
                        body: bytes | None,
                        timeout: float,
                    ) -> tuple[int, bytes]:
                        if mode[0] == "drop_after_post":
                            st, raw = real_transport(method, path, headers, body, timeout)
                            if method == "POST" and path == "/api/projects":
                                from xreview.client import NetworkTransportError

                                raise NetworkTransportError("simulated dropped HTTP response after commit")
                            return st, raw
                        if mode[0] == "old_server_501":
                            real_c._capture_response_headers({"X-XReview-Version": "1" * 40})
                            return 200, b'{"status":"ok","version":"old"}'
                        return real_transport(method, path, headers, body, timeout)

                    real_c._transport = _flaky_transport
                    return real_c

                # 1. Run 1 commits project on server, then drops network response -> journal saved on disk.
                from xreview.client import NetworkTransportError

                isolated_env = {
                    "XREVIEW_CONFIG_DIR": str(cfg_dir),
                    "XREVIEW_STATE_DIR": str(cfg_dir / "state"),
                }
                with (
                    patch.dict(os.environ, isolated_env, clear=False),
                    patch.object(cli, "ReviewClient", side_effect=_make_flaky_client),
                ):
                    with self.assertRaises(NetworkTransportError):
                        cli.main(["start", "--payload-file", str(pf)])
                self.assertEqual(len(harness.client().list_projects()), 1)
                journals_after_run1 = list((cfg_dir / "state").glob("pending-*.json"))
                self.assertEqual(len(journals_after_run1), 1)

                # 2. Run 2 hits a temporarily downgraded node (`501`) -> existing journal MUST NOT be deleted!
                mode[0] = "old_server_501"
                with (
                    patch.dict(os.environ, isolated_env, clear=False),
                    patch.object(cli, "ReviewClient", side_effect=_make_flaky_client),
                ):
                    with self.assertRaises(RemoteAPIError) as err501:
                        cli.main(["start", "--payload-file", str(pf)])
                self.assertEqual(err501.exception.status, 501)
                self.assertEqual(list((cfg_dir / "state").glob("pending-*.json")), journals_after_run1)

                # 3. Run 3 hits recovered V2 server -> replays original `request_id`, returns same 1 project, clears journal!
                mode[0] = "healthy"
                out_ok = io.StringIO()
                with (
                    patch.dict(os.environ, isolated_env, clear=False),
                    patch.object(cli, "ReviewClient", side_effect=_make_flaky_client),
                    patch("sys.stdout", out_ok),
                ):
                    rc = cli.main(["start", "--payload-file", str(pf)])
                self.assertEqual(rc, 0)
                self.assertEqual(len(harness.client().list_projects()), 1)
                self.assertEqual(list((cfg_dir / "state").glob("pending-*.json")), [])
            finally:
                harness.close()

    def test_post_response_capability_check_catches_mid_session_server_downgrade_and_headerless_transport(
        self,
    ) -> None:
        # Long-lived client sees capabilities on GET /api/health, then POST hits an old backend without goal_spec/artifacts.
        client = ReviewClient(base_url="http://127.0.0.1:8765")

        def _mixed_transport(
            method: str,
            path: str,
            headers: dict[str, str],
            body: bytes | None,
            timeout: float,
        ) -> tuple[int, bytes]:
            if method == "GET" and path == "/api/health":
                client._capture_response_headers(
                    {"X-XReview-Capabilities": "goal_spec,artifacts,project_pause,site_skill"}
                )
                return 200, b'{"status":"ok","version":"v2"}'
            # Downgraded backend omits X-XReview-Capabilities and returns stripped project JSON:
            client._capture_response_headers({"X-XReview-Version": "old"})
            return (
                201,
                json.dumps(
                    {
                        "project": {
                            "project_id": "p-downgraded",
                            "title": "T",
                            "goal": "G",
                            "phase": "developing",
                            "state_version": 1,
                        }
                    }
                ).encode("utf-8"),
            )

        client._transport = _mixed_transport
        client.health()
        with self.assertRaises(RemoteAPIError) as err_down:
            client.create_project(
                title="T",
                goal="G",
                remaining_items=["S1"],
                goal_spec="Detailed spec",
            )
        self.assertEqual(err_down.exception.status, 501)
        self.assertTrue(getattr(err_down.exception, "after_mutation", False))
        self.assertIn("p-downgraded", str(err_down.exception))
        self.assertIn("status http://127.0.0.1:8765/p/p-downgraded", str(err_down.exception))

        # Headerless transport returning room-only response (missing `project` completely) also raises 501 on `send_turn`:
        headerless = ReviewClient(base_url="http://127.0.0.1:8765")
        headerless._transport = lambda method, path, headers, body, timeout: (
            200,
            json.dumps({"room": {"room_id": "r-only"}, "turn": {"seq": 1, "action": "review"}}).encode("utf-8"),
        )
        with self.assertRaises(RemoteAPIError) as err_room_only:
            headerless.send_turn("r-only", "author", 0, "S", "N", goal_spec="Spec")
        self.assertEqual(err_room_only.exception.status, 501)
        self.assertIn("status http://127.0.0.1:8765/r/r-only", str(err_room_only.exception))

    def test_complete_project_rejects_unapplied_fields_and_client_preserves_positional_signatures(
        self,
    ) -> None:
        with tempfile.TemporaryDirectory() as tmp_str:
            tmp = Path(tmp_str)
            harness = SwappableServerHarness(tmp / "pos_and_comp.db")
            state_dir = tmp / "cli-state"
            try:
                client = harness.client()
                # 1. Legacy positional call signatures from `accc70b` preserve `current_stage` position!
                proj = client.create_project(
                    "Positional Project",
                    "Original Goal",
                    ["Stage 1", "Stage 2"],
                    [],
                    [],
                    "Positional Stage 1",
                )
                self.assertEqual(proj["goal"], "Original Goal")
                self.assertEqual(proj["goal_spec"], "")
                self.assertEqual(proj["current_stage"], "Positional Stage 1")

                rev1 = client.start_project_review(
                    proj["project_id"],
                    proj["state_version"],
                    ["Stage 1"],
                    ["Stage 2"],
                    "Stage 1 done",
                    "Review Stage 1",
                    "Details",
                    "review",
                    [],
                    "Positional Stage 2",
                )
                self.assertEqual(rev1["project"]["goal"], "Original Goal")
                self.assertEqual(rev1["project"]["current_stage"], "Positional Stage 2")

                client.send_project_turn(
                    proj["project_id"],
                    rev1["room"]["room_id"],
                    "reviewer",
                    1,
                    "Approved",
                    "Finish Stage 2",
                    "",
                    "done",
                )
                p_dev = client.get_project(proj["project_id"])
                p_ready = client.update_project_progress(
                    proj["project_id"],
                    "author",
                    p_dev["state_version"],
                    None,
                    None,
                    None,
                    "Ready to close",
                    ["Stage 1", "Stage 2"],
                    [],
                    [],
                    artifacts=[
                        {"key": "a1", "title": "A1", "status": "ready", "summary": "S1"},
                        {"key": "a2", "title": "A2", "status": "ready", "summary": "S2"},
                    ],
                )["project"]

                # 2. Both CLI `send --action complete_project` and direct `POST /complete` reject `goal_spec`,
                #    `artifacts`, and `verified_artifact_keys` instead of silently ignoring them!
                with self.assertRaises(ValueError):
                    self._run_cli(
                        harness,
                        state_dir,
                        ["send"],
                        payload={
                            "project": f"http://127.0.0.1:8765/p/{proj['project_id']}",
                            "role": "author",
                            "action": "complete_project",
                            "expected_state_version": p_ready["state_version"],
                            "seen_operator_msg_id": 0,
                            "summary": "Bad close with unapplied goal_spec",
                            "goal_spec": "Unapplied spec",
                        },
                    )
                with self.assertRaises(RemoteAPIError) as bad_api_comp:
                    client._request(
                        "POST",
                        f"/api/projects/{proj['project_id']}/complete",
                        payload={
                            "actor": "reviewer",
                            "expected_state_version": p_ready["state_version"],
                            "summary_primary": "Bad selective verify on complete",
                            "verified_artifact_keys": ["a1"],
                        },
                    )
                self.assertEqual(bad_api_comp.exception.status, 400)
                self.assertEqual(client.get_project(proj["project_id"])["status"], "active")
            finally:
                harness.close()

    def test_linked_room_listen_and_join_wait_for_resume_validate_room_id_check_reviewer_done_version_and_keep_sse_compact(
        self,
    ) -> None:
        with tempfile.TemporaryDirectory() as tmp_str:
            tmp = Path(tmp_str)
            harness = SwappableServerHarness(tmp / "linked_pause.db")
            state_dir = tmp / "cli-state"
            try:
                client = harness.client()
                other_proj = client.create_project(
                    project_id="p-other",
                    room_id="r-other-1",
                    title="Other Project",
                    goal="Other",
                    remaining_items=["S1"],
                    initial_turn={"summary_primary": "S", "summary_next": "N"},
                )
                self.assertEqual(other_proj["project_id"], "p-other")

                big_content = "Я" * 16_000
                proj = client.create_project(
                    project_id="p-lnk",
                    room_id="r-lnk-1",
                    title="Linked Room Pause & Compact SSE",
                    goal="Consistent pause across /p/ and /r/",
                    remaining_items=["Stage 1"],
                    final_review=False,
                    artifacts=[
                        {
                            "key": f"doc-{i}",
                            "title": f"Doc {i}",
                            "status": "ready",
                            "summary": f"Summary {i}",
                            "content": big_content,
                        }
                        for i in range(5)
                    ],
                    initial_turn={"summary_primary": "Opened R1", "summary_next": "Review"},
                )

                # 1. Project SSE initial `snapshot` and `history_reset` omit `content` while keeping `has_content=True`:
                with client.stream_events(project_id="p-lnk", max_events=1) as frames:
                    snap_ev = next(frames)
                self.assertEqual(snap_ev.event, "snapshot")
                for art in snap_ev.data["project"]["artifacts"]:
                    self.assertNotIn("content", art)
                    self.assertTrue(art["has_content"])

                # Force a legacy row without `project_snapshot_json` to trigger `history_reset` on `/api/projects/p-lnk/events`:
                conn = harness.store._connect()
                conn.execute(
                    "INSERT INTO room_events (room_id, project_id, event_type, created_at) VALUES (NULL, 'p-lnk', 'legacy', 1.0)"
                )
                conn.close()
                with client.stream_events(project_id="p-lnk", after_seq=0, max_events=1) as reset_frames:
                    reset_ev = next(reset_frames)
                self.assertTrue(reset_ev.data.get("history_reset"))
                for art in reset_ev.data["project"]["artifacts"]:
                    self.assertNotIn("content", art)
                    self.assertTrue(art["has_content"])

                # 2. Reviewer passing stale `expected_state_version` on `done` WITHOUT `verified_artifact_keys` gets 409!
                with self.assertRaises(RemoteAPIError) as stale_done:
                    client.send_project_turn(
                        "p-lnk",
                        "r-lnk-1",
                        "reviewer",
                        1,
                        "Done",
                        "Next",
                        action="done",
                        expected_state_version=999,
                    )
                self.assertEqual(stale_done.exception.status, 409)
                self.assertEqual(stale_done.exception.code, "project_version_mismatch")

                # 3. Pause project during open Review #1, then close Review #1 (`done`):
                client.pause_project("p-lnk", reason="Hold after Review 1")
                client.send_project_turn(
                    "p-lnk",
                    "r-lnk-1",
                    "reviewer",
                    1,
                    "Approved R1",
                    "Parked",
                    action="done",
                    expected_state_version=proj["state_version"],
                )

                # 4. Explicit `--room-id` validation runs BEFORE parking on pause (`404` for missing, `409` for wrong project):
                with self.assertRaises(RemoteAPIError) as err404:
                    client.listen_for_project("p-lnk", role="author", watched_room_id="no-such-room", overall_timeout_sec=1.0)
                self.assertEqual(err404.exception.status, 404)
                with self.assertRaises(RemoteAPIError) as err409:
                    client.listen_for_project("p-lnk", role="author", watched_room_id="r-other-1", overall_timeout_sec=1.0)
                self.assertEqual(err409.exception.status, 409)

                # 5. Short `--timeout` on `/p/p-lnk` while paused reports fresh closed room (`ball='done', turn_count=2`):
                rc_tmo, docs_tmo = self._run_cli(
                    harness,
                    state_dir,
                    ["listen", "--room", "http://127.0.0.1:8765/p/p-lnk", "--role", "author", "--timeout", "0.05"],
                )
                self.assertEqual(rc_tmo, 2)
                self.assertEqual(docs_tmo[0]["phase"], "paused")
                self.assertEqual(docs_tmo[0]["ball"], "done")
                self.assertEqual(docs_tmo[0]["turn_count"], 2)

                # 6. Both `listen --room /r/r-lnk-1 --role author` AND `join /r/r-lnk-1 --role author --listen`
                #    stay parked while paused and wake ONLY when resumed!
                rc_lnk_tmo, _ = self._run_cli(
                    harness,
                    state_dir,
                    ["listen", "--room", "http://127.0.0.1:8765/r/r-lnk-1", "--role", "author", "--no-claim", "--timeout", "0.05"],
                )
                self.assertEqual(rc_lnk_tmo, 2)

                def _delayed_resume() -> None:
                    time.sleep(0.12)
                    client.resume_project("p-lnk")

                resumer = threading.Thread(target=_delayed_resume, daemon=True)
                resumer.start()
                rc_join_lnk, docs_join_lnk = self._run_cli(
                    harness,
                    state_dir,
                    [
                        "join",
                        "http://127.0.0.1:8765/r/r-lnk-1",
                        "--role",
                        "author",
                        "--no-claim",
                        "--listen",
                        "--timeout",
                        "3.0",
                    ],
                )
                resumer.join(timeout=2.0)
                self.assertEqual(rc_join_lnk, 0)
                self.assertEqual([d["event"] for d in docs_join_lnk], ["joined_waiting_sse", "ball_ready"])
                self.assertEqual(docs_join_lnk[1]["phase"], "developing")
                self.assertEqual(docs_join_lnk[1]["room"]["ball"], "done")
            finally:
                harness.close()

    def test_interrupted_start_preserves_journal_across_preflight_429_and_409_idempotency_mismatch_until_fresh_request(
        self,
    ) -> None:
        from xreview.client import NetworkTransportError

        with tempfile.TemporaryDirectory() as tmp_str:
            tmp = Path(tmp_str)
            harness = SwappableServerHarness(tmp / "idemp_429_409.db")
            cfg_dir = tmp / "idemp-cfg"
            state_dir = cfg_dir / "state"
            cfg_dir.mkdir()
            isolated_env = {
                "XREVIEW_CONFIG_DIR": str(cfg_dir),
                "XREVIEW_STATE_DIR": str(state_dir),
            }
            try:
                # 0. Ordinary 400 validation failure BEFORE first write leaves zero pending journal:
                bad_pf = tmp / "bad-start.json"
                bad_pf.write_text(
                    json.dumps(
                        {
                            "server": "http://127.0.0.1:8765",
                            "project_id": "!",
                            "title": "Bad Slug",
                            "goal": "Rejected",
                            "remaining_items": ["S1"],
                        }
                    ),
                    encoding="utf-8",
                )

                def _healthy_client(base_url: str = "http://127.0.0.1:8765", token: str | None = None) -> ReviewClient:
                    c = harness.client(token=token)
                    c.base_url = base_url.rstrip("/")
                    return c

                with (
                    patch.dict(os.environ, isolated_env, clear=False),
                    patch.object(cli, "ReviewClient", side_effect=_healthy_client),
                ):
                    with self.assertRaises(RemoteAPIError) as bad400:
                        cli.main(["start", "--payload-file", str(bad_pf)])
                self.assertEqual(bad400.exception.status, 400)
                self.assertEqual(list(state_dir.glob("pending-*.json")), [])

                # 1. Scenario A: POST commits project with goal_spec, response drops, next GET /api/health returns 429 ->
                #    journal stays intact, and subsequent healthy retry returns the single project!
                pf_a = tmp / "start-429.json"
                pf_a.write_text(
                    json.dumps(
                        {
                            "server": "http://127.0.0.1:8765",
                            "title": "Survive Preflight 429",
                            "goal": "Keep request_id on 429",
                            "goal_spec": "Spec A",
                            "remaining_items": ["Stage 1"],
                        }
                    ),
                    encoding="utf-8",
                )
                mode = ["drop_after_post"]

                def _flaky_429_client(base_url: str = "http://127.0.0.1:8765", token: str | None = None) -> ReviewClient:
                    real_c = harness.client(token=token)
                    real_c.base_url = base_url.rstrip("/")
                    real_t = real_c._transport

                    def _tr(
                        method: str,
                        path: str,
                        headers: dict[str, str],
                        body: bytes | None,
                        timeout: float,
                    ) -> tuple[int, bytes]:
                        if mode[0] == "drop_after_post":
                            st, raw = real_t(method, path, headers, body, timeout)
                            if method == "POST" and path == "/api/projects":
                                raise NetworkTransportError("dropped after commit")
                            return st, raw
                        if mode[0] == "health_429" and method == "GET" and path == "/api/health":
                            return 429, b'{"code":"rate_limited","error":"Too Many Requests"}'
                        if mode[0] == "legacy_strip_fields_and_drop" and method == "POST" and path == "/api/projects":
                            assert body is not None
                            stripped = json.loads(body.decode("utf-8"))
                            stripped.pop("goal_spec", None)
                            stripped.pop("artifacts", None)
                            real_t(
                                method,
                                path,
                                headers,
                                json.dumps(stripped).encode("utf-8"),
                                timeout,
                            )
                            raise NetworkTransportError("dropped after legacy commit")
                        return real_t(method, path, headers, body, timeout)

                    real_c._transport = _tr
                    return real_c

                with (
                    patch.dict(os.environ, isolated_env, clear=False),
                    patch.object(cli, "ReviewClient", side_effect=_flaky_429_client),
                ):
                    with self.assertRaises(NetworkTransportError):
                        cli.main(["start", "--payload-file", str(pf_a)])
                self.assertEqual(len(harness.client().list_projects()), 1)
                self.assertEqual(len(list(state_dir.glob("pending-*.json"))), 1)

                mode[0] = "health_429"
                with (
                    patch.dict(os.environ, isolated_env, clear=False),
                    patch.object(cli, "ReviewClient", side_effect=_flaky_429_client),
                ):
                    with self.assertRaises(RemoteAPIError) as err429:
                        cli.main(["start", "--payload-file", str(pf_a)])
                self.assertEqual(err429.exception.status, 429)
                self.assertEqual(len(list(state_dir.glob("pending-*.json"))), 1)

                mode[0] = "healthy"
                out_a = io.StringIO()
                with (
                    patch.dict(os.environ, isolated_env, clear=False),
                    patch.object(cli, "ReviewClient", side_effect=_flaky_429_client),
                    patch("sys.stdout", out_a),
                ):
                    self.assertEqual(cli.main(["start", "--payload-file", str(pf_a)]), 0)
                self.assertEqual(len(harness.client().list_projects()), 1)
                self.assertEqual(list(state_dir.glob("pending-*.json")), [])

                # 2. Scenario B: GET /api/health hits V2, POST hits legacy node (strips goal_spec) and drops response.
                #    Retry on V2 raises 409 idempotency_key_mismatch naming `existing project_id=...` AND keeps journal
                #    so a 3rd retry STILL does not create a duplicate; explicit `--fresh-request` creates a separate project.
                pf_b = tmp / "start-409.json"
                pf_b.write_text(
                    json.dumps(
                        {
                            "server": "http://127.0.0.1:8765",
                            "title": "Survive Mixed Node 409",
                            "goal": "Keep request_id on 409 mismatch",
                            "goal_spec": "Spec B",
                            "remaining_items": ["Stage 1"],
                        }
                    ),
                    encoding="utf-8",
                )
                mode[0] = "legacy_strip_fields_and_drop"
                with (
                    patch.dict(os.environ, isolated_env, clear=False),
                    patch.object(cli, "ReviewClient", side_effect=_flaky_429_client),
                ):
                    with self.assertRaises(NetworkTransportError):
                        cli.main(["start", "--payload-file", str(pf_b)])
                projs_after_b1 = harness.client().list_projects()
                self.assertEqual(len(projs_after_b1), 2)
                legacy_pid = next(p["project_id"] for p in projs_after_b1 if p["title"] == "Survive Mixed Node 409")

                mode[0] = "healthy"
                for _ in range(2):
                    with (
                        patch.dict(os.environ, isolated_env, clear=False),
                        patch.object(cli, "ReviewClient", side_effect=_flaky_429_client),
                    ):
                        with self.assertRaises(RemoteAPIError) as err_mis:
                            cli.main(["start", "--payload-file", str(pf_b)])
                    self.assertEqual(err_mis.exception.status, 409)
                    self.assertEqual(err_mis.exception.code, "idempotency_key_mismatch")
                    self.assertIn(f"existing project_id={legacy_pid}", str(err_mis.exception))
                    self.assertIn("--fresh-request", str(err_mis.exception))
                # Still only 2 projects total (no duplicate created on 3rd attempt!):
                self.assertEqual(len(harness.client().list_projects()), 2)

                # Explicit `--fresh-request` discards the saved journal and starts a new operation cleanly:
                out_fresh = io.StringIO()
                with (
                    patch.dict(os.environ, isolated_env, clear=False),
                    patch.object(cli, "ReviewClient", side_effect=_flaky_429_client),
                    patch("sys.stdout", out_fresh),
                ):
                    self.assertEqual(
                        cli.main(["start", "--fresh-request", "--payload-file", str(pf_b)]),
                        0,
                    )
                self.assertEqual(len(harness.client().list_projects()), 3)
                self.assertEqual(list(state_dir.glob("pending-*.json")), [])
            finally:
                harness.close()

    def test_repause_between_linked_room_verify_and_cli_output_uses_consistent_verified_snapshot(
        self,
    ) -> None:
        with tempfile.TemporaryDirectory() as tmp_str:
            tmp = Path(tmp_str)
            harness = SwappableServerHarness(tmp / "repause.db")
            cfg_dir = tmp / "repause-cfg"
            cfg_dir.mkdir()
            isolated_env = {
                "XREVIEW_CONFIG_DIR": str(cfg_dir),
                "XREVIEW_STATE_DIR": str(cfg_dir / "state"),
            }
            try:
                client = harness.client()
                client.create_project(
                    project_id="p-repause",
                    room_id="r-repause-1",
                    title="Repause Consistency",
                    goal="Single snapshot for readiness and CLI output",
                    remaining_items=["Stage 1"],
                    final_review=False,
                    initial_turn={"summary_primary": "R1", "summary_next": "Review"},
                )
                client.pause_project("p-repause", reason="Pause 1")
                client.send_project_turn(
                    "p-repause",
                    "r-repause-1",
                    "reviewer",
                    1,
                    "Approved",
                    "Next",
                    action="done",
                )

                for subcmd_args in (
                    [
                        "listen",
                        "--room",
                        "http://127.0.0.1:8765/r/r-repause-1",
                        "--role",
                        "author",
                        "--no-claim",
                        "--timeout",
                        "3.0",
                    ],
                    [
                        "join",
                        "http://127.0.0.1:8765/r/r-repause-1",
                        "--role",
                        "author",
                        "--no-claim",
                        "--listen",
                        "--timeout",
                        "3.0",
                    ],
                ):
                    if not harness.client().get_project("p-repause")["operator_paused"]:
                        harness.client().pause_project("p-repause", reason="Pause again")

                    def _make_repausing_client(
                        base_url: str = "http://127.0.0.1:8765", token: str | None = None
                    ) -> ReviewClient:
                        c = harness.client(token=token)
                        c.base_url = base_url.rstrip("/")
                        orig_verify = c.verify_and_claim_ready_project

                        def _verify_then_repause(*args: Any, **kwargs: Any):
                            outcome, snap, bound = orig_verify(*args, **kwargs)
                            if outcome is not None:
                                # Operator immediately pauses again right after readiness check!
                                harness.client().pause_project("p-repause", reason="Instant repause")
                            return outcome, snap, bound

                        c.verify_and_claim_ready_project = _verify_then_repause  # type: ignore[method-assign]
                        return c

                    def _delayed_unpause() -> None:
                        time.sleep(0.08)
                        harness.client().resume_project("p-repause")

                    t = threading.Thread(target=_delayed_unpause, daemon=True)
                    t.start()
                    buf = io.StringIO()
                    with (
                        patch.dict(os.environ, isolated_env, clear=False),
                        patch.object(cli, "ReviewClient", side_effect=_make_repausing_client),
                        patch("sys.stdout", buf),
                    ):
                        rc = cli.main(subcmd_args)
                    t.join(timeout=2.0)
                    self.assertEqual(rc, 0)
                    raw_s = buf.getvalue().strip()
                    docs: list[dict[str, Any]] = []
                    dec = json.JSONDecoder()
                    pos = 0
                    while pos < len(raw_s):
                        while pos < len(raw_s) and raw_s[pos].isspace():
                            pos += 1
                        if pos >= len(raw_s):
                            break
                        obj_d, pos = dec.raw_decode(raw_s, pos)
                        docs.append(obj_d)
                    ready_doc = docs[-1]
                    self.assertEqual(ready_doc["event"], "ball_ready")
                    self.assertEqual(ready_doc["phase"], "developing")
                    self.assertFalse(ready_doc["operator_paused"])
                    self.assertEqual(ready_doc["project"]["phase"], "developing")
                    self.assertFalse(ready_doc["project"]["operator_paused"])
            finally:
                harness.close()

    def test_migrated_accc70b_turn_with_expected_state_version_replays_cleanly_while_checking_version_on_new_writes(
        self,
    ) -> None:
        from xreview.store import _payload_digest

        with tempfile.TemporaryDirectory() as tmp_str:
            db_path = Path(tmp_str) / "mig_turn_replay.db"
            harness = SwappableServerHarness(db_path)
            try:
                c = harness.client()
                c.create_project(
                    project_id="p-mig-turn",
                    room_id="r-mig-turn-1",
                    title="Turn Replay Across Migration",
                    goal="Replay accc70b reviewer.done with expected_state_version",
                    remaining_items=["Stage 1"],
                    final_review=False,
                    initial_turn={"summary_primary": "R1", "summary_next": "Review"},
                )
                c.send_project_turn(
                    "p-mig-turn",
                    "r-mig-turn-1",
                    "reviewer",
                    1,
                    "Approved on accc70b",
                    "Continue",
                    "",
                    "done",
                    expected_state_version=1,
                    request_id="turn-accc70b-1",
                )
                # Rewrite turns.payload_hash to exact `accc70b` digest (which omitted `expected_state_version` when no map edit):
                accc70b_hash = _payload_digest(
                    {
                        "actor": "reviewer",
                        "action": "done",
                        "summary_primary": "Approved on accc70b",
                        "summary_next": "Continue",
                        "details": "",
                    }
                )
                conn = harness.store._connect()
                conn.execute(
                    "UPDATE turns SET payload_hash = ? WHERE room_id = 'r-mig-turn-1' AND seq = 2",
                    (accc70b_hash,),
                )
                conn.commit()
                conn.close()

                # 1. Replaying the identical `accc70b` turn with `expected_state_version=1` succeeds!
                rep = c.send_project_turn(
                    "p-mig-turn",
                    "r-mig-turn-1",
                    "reviewer",
                    1,
                    "Approved on accc70b",
                    "Continue",
                    "",
                    "done",
                    expected_state_version=1,
                    request_id="turn-accc70b-1",
                )
                self.assertTrue(rep["replayed"])
                self.assertEqual(rep["turn"]["seq"], 2)

                # 2. A brand-new turn recorded on the new version checks `expected_state_version` strictly on both write & replay:
                p_cur = c.get_project("p-mig-turn")
                c.start_project_review(
                    "p-mig-turn",
                    p_cur["state_version"],
                    ["Stage 1"],
                    [],
                    "Final",
                    "Approve",
                    final_review=True,
                    room_id="r-mig-turn-2",
                )
                with self.assertRaises(RemoteAPIError) as bad_ver:
                    c.send_project_turn(
                        "p-mig-turn",
                        "r-mig-turn-2",
                        "reviewer",
                        1,
                        "Done",
                        "Close",
                        "",
                        "done",
                        expected_state_version=999,
                        request_id="turn-new-2",
                    )
                self.assertEqual(bad_ver.exception.status, 409)
                self.assertEqual(bad_ver.exception.code, "project_version_mismatch")
            finally:
                harness.close()

    def test_retry_post_413_or_401_keeps_existing_journal_and_fresh_request_in_second_session_preserves_legacy_journal(
        self,
    ) -> None:
        from xreview.client import NetworkTransportError

        with tempfile.TemporaryDirectory() as tmp_str:
            tmp = Path(tmp_str)
            harness = SwappableServerHarness(tmp / "retry_413_401.db")
            cfg_dir = tmp / "retry-cfg"
            state_dir = cfg_dir / "state"
            cfg_dir.mkdir()
            isolated_env = {
                "XREVIEW_CONFIG_DIR": str(cfg_dir),
                "XREVIEW_STATE_DIR": str(state_dir),
            }
            try:
                # 1. Start with goal_spec + 10 x 16,000-char Cyrillic artifacts commits on V2, drops response,
                #    then retry POST hits 413 (old body limit) and 401 (changed write auth) -> journal preserved!
                pf = tmp / "start-big.json"
                pf.write_text(
                    json.dumps(
                        {
                            "server": "http://127.0.0.1:8765",
                            "title": "Ten Cyrillic Artifacts",
                            "goal": "No duplicate after retry 413 or 401",
                            "goal_spec": "Полное описание цели",
                            "remaining_items": ["Этап 1"],
                            "artifacts": [
                                {
                                    "key": f"doc-{i}",
                                    "title": f"Документ {i}",
                                    "status": "ready",
                                    "summary": f"Сводка {i}",
                                    "content": "Ж" * 16_000,
                                }
                                for i in range(10)
                            ],
                        },
                        ensure_ascii=False,
                    ),
                    encoding="utf-8",
                )
                mode = ["drop_after_post"]

                def _make_client(base_url: str = "http://127.0.0.1:8765", token: str | None = None) -> ReviewClient:
                    c = harness.client(token=token)
                    c.base_url = base_url.rstrip("/")
                    real_t = c._transport

                    def _tr(
                        method: str,
                        path: str,
                        headers: dict[str, str],
                        body: bytes | None,
                        timeout: float,
                    ) -> tuple[int, bytes]:
                        if mode[0] == "drop_after_post":
                            st, raw = real_t(method, path, headers, body, timeout)
                            if method == "POST" and path == "/api/projects":
                                raise NetworkTransportError("dropped response after commit")
                            return st, raw
                        if mode[0] == "post_413" and method == "POST":
                            return 413, b'{"code":"payload_too_large","error":"old 256 KiB limit"}'
                        if mode[0] == "post_401" and method == "POST":
                            return 401, b'{"code":"unauthorized","error":"missing write token"}'
                        return real_t(method, path, headers, body, timeout)

                    c._transport = _tr
                    return c

                with (
                    patch.dict(os.environ, isolated_env, clear=False),
                    patch.object(cli, "ReviewClient", side_effect=_make_client),
                ):
                    with self.assertRaises(NetworkTransportError):
                        cli.main(["start", "--payload-file", str(pf)])
                self.assertEqual(len(harness.client().list_projects()), 1)
                self.assertEqual(len(list(state_dir.glob("pending-*.json"))), 1)

                for err_mode, exp_code in (("post_413", 413), ("post_401", 401)):
                    mode[0] = err_mode
                    with (
                        patch.dict(os.environ, isolated_env, clear=False),
                        patch.object(cli, "ReviewClient", side_effect=_make_client),
                    ):
                        with self.assertRaises(RemoteAPIError) as r_err:
                            cli.main(["start", "--payload-file", str(pf)])
                    self.assertEqual(r_err.exception.status, exp_code)
                    self.assertEqual(len(list(state_dir.glob("pending-*.json"))), 1)

                mode[0] = "healthy"
                out_replay = io.StringIO()
                with (
                    patch.dict(os.environ, isolated_env, clear=False),
                    patch.object(cli, "ReviewClient", side_effect=_make_client),
                    patch("sys.stdout", out_replay),
                ):
                    self.assertEqual(cli.main(["start", "--payload-file", str(pf)]), 0)
                self.assertEqual(len(harness.client().list_projects()), 1)
                self.assertEqual(list(state_dir.glob("pending-*.json")), [])

                # Also verify `status --server http://127.0.0.1:8765` and `status http://127.0.0.1:8765/p/<id>` both succeed:
                only_pid = harness.client().list_projects()[0]["project_id"]
                for st_args in (
                    ["status", "--server", "http://127.0.0.1:8765"],
                    ["status", f"http://127.0.0.1:8765/p/{only_pid}"],
                ):
                    st_buf = io.StringIO()
                    with (
                        patch.dict(os.environ, isolated_env, clear=False),
                        patch.object(cli, "ReviewClient", side_effect=_make_client),
                        patch("sys.stdout", st_buf),
                    ):
                        self.assertEqual(cli.main(st_args), 0)

                # 2. Chat 1 has an unfinished legacy session-less journal (`1cf5cb1` format without `"session"`):
                #    Chat 2 running `start --session s2 --fresh-request` MUST NOT delete Chat 1's legacy journal!
                room_pf = tmp / "start-room.json"
                room_pf.write_text(
                    json.dumps(
                        {
                            "server": "http://127.0.0.1:8765",
                            "title": "Shared Room Title",
                            "client": "Antigravity",
                        }
                    ),
                    encoding="utf-8",
                )
                # Chat 1 commits Room 1 and drops response; convert its journal to legacy session-less format:
                def _drop_room_once_client(base_url: str = "http://127.0.0.1:8765", token: str | None = None) -> ReviewClient:
                    c = harness.client(token=token)
                    c.base_url = base_url.rstrip("/")
                    real_t = c._transport

                    def _tr(method: str, path: str, headers: dict[str, str], body: bytes | None, timeout: float):
                        st, raw = real_t(method, path, headers, body, timeout)
                        if mode[0] == "drop_room" and method == "POST" and path == "/api/rooms":
                            raise NetworkTransportError("dropped room response")
                        return st, raw

                    c._transport = _tr
                    return c

                mode[0] = "drop_room"
                with (
                    patch.dict(os.environ, isolated_env, clear=False),
                    patch.object(cli, "ReviewClient", side_effect=_drop_room_once_client),
                ):
                    with self.assertRaises(NetworkTransportError):
                        cli.main(["start", "--payload-file", str(room_pf)])
                self.assertEqual(len(harness.client().list_rooms()), 1)
                cur_j = next(state_dir.glob("pending-*.json"))
                cur_j_data = json.loads(cur_j.read_text(encoding="utf-8"))
                cur_j.unlink()
                legacy_intent = dict(cur_j_data["intent"])
                legacy_intent.pop("session", None)
                legacy_digest = cli._intent_digest(legacy_intent)
                legacy_j_path = state_dir / f"pending-{legacy_digest[:32]}.json"
                legacy_j_path.write_text(
                    json.dumps(
                        {
                            "intent_digest": legacy_digest,
                            "request_id": cur_j_data["request_id"],
                            "intent": legacy_intent,
                        }
                    ),
                    encoding="utf-8",
                )

                mode[0] = "healthy"
                # Without `--fresh-request`, Chat 2 (`--session s2`) stops with AmbiguousPendingRequestError:
                with (
                    patch.dict(os.environ, isolated_env, clear=False),
                    patch.object(cli, "ReviewClient", side_effect=_drop_room_once_client),
                ):
                    with self.assertRaises(cli.AmbiguousPendingRequestError):
                        cli.main(["start", "--session", "s2", "--payload-file", str(room_pf)])

                # With `--fresh-request`, Chat 2 (`--session s2`) creates Room 2 WITHOUT deleting Chat 1's legacy journal:
                out_s2 = io.StringIO()
                with (
                    patch.dict(os.environ, isolated_env, clear=False),
                    patch.object(cli, "ReviewClient", side_effect=_drop_room_once_client),
                    patch("sys.stdout", out_s2),
                ):
                    self.assertEqual(
                        cli.main(["start", "--session", "s2", "--fresh-request", "--payload-file", str(room_pf)]),
                        0,
                    )
                self.assertTrue(legacy_j_path.is_file())
                self.assertEqual(len(harness.client().list_rooms()), 2)

                # Chat 1 retries its original `start` -> replays its preserved legacy journal and gets Room 1 (still 2 rooms!):
                out_s1 = io.StringIO()
                with (
                    patch.dict(os.environ, isolated_env, clear=False),
                    patch.object(cli, "ReviewClient", side_effect=_drop_room_once_client),
                    patch("sys.stdout", out_s1),
                ):
                    self.assertEqual(cli.main(["start", "--payload-file", str(room_pf)]), 0)
                self.assertEqual(len(harness.client().list_rooms()), 2)
                self.assertFalse(legacy_j_path.exists())
            finally:
                harness.close()

    def test_ui_renders_formal_goal_spec_and_live_artifacts_without_stale_content_on_delayed_or_failed_get(
        self,
    ) -> None:
        self._run_dashboard_node_harness(
            r"""
const { doc, byId } = makeDom();
let activeES = null;
function FakeES() { this.listeners = {}; activeES = this; }
FakeES.prototype.addEventListener = function(ev, fn) { (this.listeners[ev] = this.listeners[ev] || []).push(fn); };
FakeES.prototype.close = function() {};
FakeES.prototype.emit = function(ev, obj) { (this.listeners[ev] || []).forEach(fn => fn({ data: JSON.stringify(obj) })); };

const winListeners = {};
const win = {
  location: { pathname: "/", origin: "http://example.test:8765" },
  history: {
    replaceState(_s, _t, u) { if (u) win.location.pathname = u; },
    pushState(_s, _t, u) { if (u) win.location.pathname = u; }
  },
  addEventListener(ev, fn) { (winListeners[ev] = winListeners[ev] || []).push(fn); }
};

function makeProj(opts) {
  return Object.assign({
    project_id: "p-art",
    title: "Artifacts & Goal Spec",
    goal: "GOAL_HEADLINE_V1",
    goal_spec: "## Result\nFORMAL_GOAL_SPEC_V1",
    current_stage: "Stage 2",
    developer_client: "Antigravity",
    reviewer_client: "Codex",
    status: "active",
    phase: "developing",
    operator_paused: false,
    pause_reason: "",
    paused_at: null,
    done_items: ["Stage 1"],
    remaining_items: ["Stage 2"],
    deferred_items: [],
    review_count: 1,
    active_room_id: null,
    active_room: null,
    reviews: [],
    operator_messages: [],
    state_version: 2,
    event_seq: 10,
    updated_at: 1000
  }, opts || {});
}

const baseArtsFull = [
  { key: "plan", title: "Stage Plan", status: "verified", summary: "Verified plan", location: "docs/plan.md", has_content: true, content_sha256: "aaaa1111aaaa1111", content: "V1_PLAN_CONTENT", updated_at: 900 },
  { key: "spec", title: "API Spec", status: "ready", summary: "Ready spec", location: "docs/spec.md", has_content: true, content_sha256: "bbbb2222bbbb2222", content: "V1_SPEC_CONTENT", updated_at: 950 },
  { key: "ui", title: "Web UI", status: "in_progress", summary: "Building UI", location: "xreview/ui.py", has_content: false, content_sha256: "", content: "", updated_at: 960 },
  { key: "docs", title: "README", status: "planned", summary: "Showroom docs", location: "README.md", has_content: false, content_sha256: "", content: "", updated_at: 960 }
];
function stripContent(list) {
  return list.map(a => {
    const c = Object.assign({}, a);
    delete c.content;
    return c;
  });
}

let getMode = "v1";
let createdBodies = [];
let getCount = 0;

async function fetchMock(url, opts) {
  if (url === "/api/auth") return { ok: true, status: 200, async json() { return { require_read_auth: false, authenticated: true }; } };
  if (url === "/api/projects" && opts && opts.method === "POST") {
    const parsed = JSON.parse(opts.body);
    createdBodies.push(parsed);
    const pCreated = makeProj({
      project_id: "p-art",
      title: parsed.title,
      goal: parsed.goal,
      goal_spec: parsed.goal_spec || "",
      artifacts: baseArtsFull
    });
    return { ok: true, status: 201, async json() { return { project: pCreated }; } };
  }
  if (url === "/api/projects/p-art") {
    getCount += 1;
    if (getMode === "503") {
      return { ok: false, status: 503, async json() { return { error: "temporary outage" }; } };
    }
    if (getMode === "stale_then_v3") {
      // First GET returns stale seq=11 (old goal_spec + V1_SPEC_CONTENT) even though SSE already reached seq=14!
      getMode = "v3";
      return {
        ok: true,
        status: 200,
        async json() {
          return {
            project: makeProj({
              event_seq: 11,
              state_version: 3,
              goal_spec: "STALE_GOAL_SPEC_MUST_NOT_WIN",
              artifacts: baseArtsFull
            })
          };
        }
      };
    }
    if (getMode === "v3") {
      const v3Arts = baseArtsFull.map(a => a.key === "spec"
        ? Object.assign({}, a, { content_sha256: "dddd4444dddd4444", content: "V3_SPEC_FRESH_CONTENT", updated_at: 1200 })
        : a
      );
      return {
        ok: true,
        status: 200,
        async json() {
          return {
            project: makeProj({
              event_seq: 14,
              state_version: 5,
              goal_spec: "## Result\nFORMAL_GOAL_SPEC_V3_LATEST",
              artifacts: v3Arts
            })
          };
        }
      };
    }
    return { ok: true, status: 200, async json() { return { project: makeProj({ artifacts: baseArtsFull }) }; } };
  }
  throw new Error("unexpected fetch: " + url);
}

vm.runInNewContext(uiCode, {
  window: win, document: doc, navigator: {}, EventSource: FakeES, fetch: fetchMock,
  setInterval: () => 1, setTimeout: () => 1,
  Date, Number, String, Boolean, Object, Array, Set, Map, Math, JSON, encodeURIComponent
});

(async () => {
  await new Promise(r => setTimeout(r, 15));
  activeES.emit("snapshot", { event_seq: 10, rooms: [], projects: [] });

  // 1. Create project via form with `goal_spec`:
  doc.getElementById("openCreateProjectBtn").click();
  const tInp = doc.getElementById("createProjTitleInput");
  tInp.value = "Artifacts & Goal Spec"; tInp.trigger("input");
  const gInp = doc.getElementById("createProjGoalInput");
  gInp.value = "GOAL_HEADLINE_V1"; gInp.trigger("input");
  const gsInp = doc.getElementById("createProjGoalSpecInput");
  gsInp.value = "## Result\nFORMAL_GOAL_SPEC_V1"; gsInp.trigger("input");
  doc.getElementById("overviewCreatePanel").submit();
  await new Promise(r => setTimeout(r, 15));

  assert.strictEqual(createdBodies.length, 1);
  assert.strictEqual(createdBodies[0].goal_spec, "## Result\nFORMAL_GOAL_SPEC_V1");
  assert.strictEqual(win.location.pathname, "/p/p-art");

  // 2. Formal goal_spec & artifact status summary rendered on `/p/p-art`:
  assert(doc.getElementById("projectGoalBox").textContent.includes("GOAL_HEADLINE_V1"));
  assert(doc.getElementById("projectGoalSpecBody").textContent.includes("FORMAL_GOAL_SPEC_V1"));
  assert.strictEqual(doc.getElementById("projectGoalSpecDetails").open, true);
  assert(doc.getElementById("projectArtifactsSummaryPill").textContent.includes("Готово: 2 из 4 (проверено: 1) · осталось: 2"));

  // Collapse goal_spec and open both `plan` and `spec` artifact details -> open states persist across SSE:
  const gsDet = doc.getElementById("projectGoalSpecDetails");
  gsDet.open = false; gsDet.trigger("toggle");
  const planDet = doc.getElementById("artifactDetails_plan");
  planDet.open = true; planDet.trigger("toggle");
  const specDet = doc.getElementById("artifactDetails_spec");
  specDet.open = true; specDet.trigger("toggle");

  // SSE verifies `spec` (`ready` -> `verified`, updated_at bumped, same `content_sha256`):
  // `V1_SPEC_CONTENT` stays preserved without losing open state!
  const verifiedSseArts = stripContent(baseArtsFull).map(a =>
    a.key === "spec" ? Object.assign({}, a, { status: "verified", updated_at: 1050 }) : a
  );
  getMode = "503";
  activeES.emit("room_update", {
    event_type: "turn_added",
    project: makeProj({ event_seq: 11, state_version: 3, artifacts: verifiedSseArts })
  });
  await new Promise(r => setTimeout(r, 15));
  assert.strictEqual(doc.getElementById("projectGoalSpecDetails").open, false, "collapsed goal_spec preserved across SSE");
  assert.strictEqual(doc.getElementById("artifactDetails_spec").open, true, "expanded artifact preserved across SSE");
  assert(doc.getElementById("artifactContentBody_spec").textContent.includes("V1_SPEC_CONTENT"), "matching content_sha256 keeps cached content even when GET 503");

  // 3. Author edits `spec` content on SSE (`content_sha256` changes to V2) while GET still fails with 503 ->
  //    MUST NEVER show stale `V1_SPEC_CONTENT`, while unchanged `plan` STILL shows `V1_PLAN_CONTENT`!
  const editedSseArts = verifiedSseArts.map(a =>
    a.key === "spec" ? Object.assign({}, a, { status: "ready", content_sha256: "cccc3333cccc3333", updated_at: 1100 }) : a
  );
  activeES.emit("room_update", {
    event_type: "project_progress_updated",
    project: makeProj({ event_seq: 12, state_version: 4, artifacts: editedSseArts })
  });
  await new Promise(r => setTimeout(r, 15));
  assert(!doc.getElementById("artifactContentBody_spec").textContent.includes("V1_SPEC_CONTENT"), "NEVER show stale V1 content after content_sha256 changed");
  assert(doc.getElementById("artifactContentBody_spec").textContent.includes("HTTP 503"), "shows load error + retry button for updated artifact");
  assert(doc.getElementById("artifactContentBody_plan").textContent.includes("V1_PLAN_CONTENT"), "unchanged sibling artifact keeps its verified content");

  // 4. Delayed stale GET (`seq=11` with `STALE_GOAL_SPEC_MUST_NOT_WIN` and `V1_SPEC_CONTENT`) resolves AFTER SSE advanced to `seq=14` ->
  //    UI keeps `FORMAL_GOAL_SPEC_V3_LATEST`, never flashes `V1_SPEC_CONTENT`, and auto-triggers catch-up GET to load `V3_SPEC_FRESH_CONTENT`!
  getMode = "stale_then_v3";
  const v3SseArts = editedSseArts.map(a =>
    a.key === "spec" ? Object.assign({}, a, { content_sha256: "dddd4444dddd4444", updated_at: 1200 }) : a
  );
  const getsBefore = getCount;
  activeES.emit("room_update", {
    event_type: "project_progress_updated",
    project: makeProj({
      event_seq: 14,
      state_version: 5,
      goal_spec: "## Result\nFORMAL_GOAL_SPEC_V3_LATEST",
      artifacts: v3SseArts
    })
  });
  await new Promise(r => setTimeout(r, 25));
  assert(getCount >= getsBefore + 2, "stale GET automatically triggered catch-up GET");
  assert(doc.getElementById("projectGoalSpecBody").textContent.includes("FORMAL_GOAL_SPEC_V3_LATEST"));
  assert(!doc.getElementById("projectGoalSpecBody").textContent.includes("STALE_GOAL_SPEC_MUST_NOT_WIN"));
  assert(doc.getElementById("artifactContentBody_spec").textContent.includes("V3_SPEC_FRESH_CONTENT"));

  // 5. Clearing `spec` content (`has_content: false`) immediately removes `#artifactDetails_spec`:
  const clearedSseArts = v3SseArts.map(a =>
    a.key === "spec" ? Object.assign({}, a, { has_content: false, content_sha256: "", updated_at: 1300 }) : a
  );
  activeES.emit("room_update", {
    event_type: "project_progress_updated",
    project: makeProj({ event_seq: 15, state_version: 6, goal_spec: "## Result\nFORMAL_GOAL_SPEC_V3_LATEST", artifacts: clearedSseArts })
  });
  await new Promise(r => setTimeout(r, 15));
  assert.strictEqual(doc.getElementById("artifactDetails_spec"), null, "cleared artifact content removes <details>");
})().catch(err => { console.error(err); process.exit(1); });
"""
        )

    def test_ui_checkpoint_pause_and_resume_controls_and_zero_review_onboarding_flow(
        self,
    ) -> None:
        self._run_dashboard_node_harness(
            r"""
const { doc, byId } = makeDom();
let activeES = null;
function FakeES() { this.listeners = {}; activeES = this; }
FakeES.prototype.addEventListener = function(ev, fn) { (this.listeners[ev] = this.listeners[ev] || []).push(fn); };
FakeES.prototype.close = function() {};
FakeES.prototype.emit = function(ev, obj) { (this.listeners[ev] || []).forEach(fn => fn({ data: JSON.stringify(obj) })); };

const winListeners = {};
const win = {
  location: { pathname: "/p/p-pui", origin: "http://example.test:8765" },
  history: {
    replaceState(_s, _t, u) { if (u) win.location.pathname = u; },
    pushState(_s, _t, u) { if (u) win.location.pathname = u; }
  },
  addEventListener(ev, fn) { (winListeners[ev] = winListeners[ev] || []).push(fn); }
};

let copiedText = "";
const nav = { clipboard: { async writeText(t) { copiedText = t; } } };

let curProj = {
  project_id: "p-pui",
  title: "Pause UI Project",
  goal: "Test pause and zero-review onboarding",
  goal_spec: "Spec",
  current_stage: "Setup",
  developer_client: "Antigravity",
  reviewer_client: "",
  status: "active",
  phase: "developing",
  operator_paused: false,
  pause_reason: "",
  paused_at: null,
  done_items: [],
  remaining_items: ["Stage 1"],
  deferred_items: [],
  artifacts: [
    { key: "a1", title: "A1", status: "verified", summary: "S1", location: "", has_content: false, content_sha256: "", updated_at: 100 },
    { key: "a2", title: "A2", status: "ready", summary: "S2", location: "", has_content: false, content_sha256: "", updated_at: 100 }
  ],
  review_count: 0,
  active_room_id: null,
  active_room: null,
  reviews: [],
  operator_messages: [],
  state_version: 1,
  event_seq: 5,
  updated_at: 100
};

let pauseCalls = [];
let pauseAuth401 = false;

async function fetchMock(url, opts) {
  if (url === "/api/auth") return { ok: true, status: 200, async json() { return { require_read_auth: false, authenticated: true }; } };
  if (url === "/api/projects/p-pui") return { ok: true, status: 200, async json() { return { project: curProj }; } };
  if (url === "/api/projects/p-pui/pause" && opts && opts.method === "POST") {
    if (pauseAuth401) return { ok: false, status: 401, async json() { return { error: "unauthorized" }; } };
    const body = JSON.parse(opts.body);
    pauseCalls.push({ action: "pause", body });
    curProj = Object.assign({}, curProj, {
      operator_paused: true,
      pause_reason: body.reason || "",
      paused_at: 200,
      phase: curProj.active_room ? "in_review" : "paused",
      event_seq: curProj.event_seq + 1
    });
    return { ok: true, status: 200, async json() { return { project: curProj, changed: true }; } };
  }
  if (url === "/api/projects/p-pui/resume" && opts && opts.method === "POST") {
    pauseCalls.push({ action: "resume", body: JSON.parse(opts.body) });
    curProj = Object.assign({}, curProj, {
      operator_paused: false,
      pause_reason: "",
      paused_at: null,
      phase: curProj.active_room ? "in_review" : "developing",
      event_seq: curProj.event_seq + 1
    });
    return { ok: true, status: 200, async json() { return { project: curProj, changed: true }; } };
  }
  throw new Error("unexpected fetch: " + url);
}

vm.runInNewContext(uiCode, {
  window: win, document: doc, navigator: nav, EventSource: FakeES, fetch: fetchMock,
  setInterval: () => 1, setTimeout: () => 1,
  Date, Number, String, Boolean, Object, Array, Set, Map, Math, JSON, encodeURIComponent
});

(async () => {
  await new Promise(r => setTimeout(r, 15));
  activeES.emit("snapshot", { event_seq: 5, rooms: [], projects: [curProj] });
  await new Promise(r => setTimeout(r, 10));

  // 1. Zero-review project (`review_count == 0`): shows `Подготовка Сессии № 1` and `/SKILL.md` invite prompt!
  assert(byId.appRoot.textContent.includes("Подготовка Сессии № 1"), "zero-review banner invites immediate Session #1");
  assert(byId.appRoot.textContent.includes("Сессия № 1 ещё не открыта"));
  doc.getElementById("copyReviewerInviteBtn").click();
  await new Promise(r => setTimeout(r, 5));
  assert(copiedText.includes("http://example.test:8765/SKILL.md"), "invite prompt includes live /SKILL.md URL");

  // 2. Open Review #1 (`phase: "in_review"`), then click Pause with reason -> banner shows `пауза у контрольной точки`:
  const r1 = {
    room_id: "r-pui-1", project_id: "p-pui", review_number: 1, is_final_review: false,
    title: "R1", subtask: "Check plan", developer_client: "Antigravity", reviewer_client: "Codex",
    ball: "reviewer", work_state: "in_progress", turn_count: 1, event_seq: 6, updated_at: 150, ball_claimed_at: 150,
    turns: []
  };
  curProj = Object.assign({}, curProj, { reviewer_client: "Codex", review_count: 1, phase: "in_review", active_room_id: "r-pui-1", active_room: r1, reviews: [r1], event_seq: 6 });
  activeES.emit("room_update", { event_type: "review_started", project: curProj, room: r1 });
  await new Promise(r => setTimeout(r, 15));

  const reasonInp = doc.getElementById("projectPauseReasonInput");
  reasonInp.value = "Ждём согласования API";
  reasonInp.trigger("input");
  doc.getElementById("projectPauseToggleBtn").click();
  await new Promise(r => setTimeout(r, 15));

  assert.strictEqual(pauseCalls.length, 1);
  assert.strictEqual(pauseCalls[0].body.reason, "Ждём согласования API");
  assert(byId.appRoot.textContent.includes("пауза у контрольной точки"), "in_review pause shows checkpoint pending banner");
  assert.strictEqual(doc.getElementById("projectPauseToggleBtn").textContent, "▶ Продолжить проект");

  // 3. Review #1 finishes (`done` -> `phase: "paused"`):
  const r1Closed = Object.assign({}, r1, { ball: "done", work_state: "done", turn_count: 2, event_seq: 8 });
  curProj = Object.assign({}, curProj, { phase: "paused", active_room_id: null, active_room: null, latest_room: r1Closed, reviews: [r1Closed], event_seq: 8 });
  activeES.emit("room_update", { event_type: "turn_added", project: curProj, room: r1Closed });
  await new Promise(r => setTimeout(r, 15));
  assert(byId.appRoot.textContent.includes("Проект на паузе у контрольной точки"));
  assert(byId.appRoot.textContent.includes("Ждём согласования API"));

  // 4. Switch to `/` Overview -> shows `На паузе: 1`, `артефакты: 2/2 готово (1 пров.)`, and `▶ Продолжить` card button!
  findBtnByText(byId.appRoot, "← К проектам").click();
  await new Promise(r => setTimeout(r, 10));
  assert.strictEqual(win.location.pathname, "/");
  assert(byId.appRoot.textContent.includes("На паузе: 1"));
  assert(byId.appRoot.textContent.includes("артефакты: 2/2 готово (1 пров.)"));

  const cardResumeBtn = doc.getElementById("overviewPauseBtn_p-pui");
  assert.strictEqual(cardResumeBtn.textContent, "▶ Продолжить");
  cardResumeBtn.click();
  await new Promise(r => setTimeout(r, 15));
  assert.strictEqual(win.location.pathname, "/", "clicking overview pause/resume does not navigate away");
  assert.strictEqual(pauseCalls.length, 2);
  assert.strictEqual(pauseCalls[1].action, "resume");
  assert(!byId.appRoot.textContent.includes("На паузе: 1"));

  // 5. 401 on pause prompts `#authLoginCard`:
  pauseAuth401 = true;
  doc.getElementById("overviewPauseBtn_p-pui").click();
  await new Promise(r => setTimeout(r, 15));
  assert(doc.getElementById("authLoginCard"), "401 on pause opens login screen");
})().catch(err => { console.error(err); process.exit(1); });
"""
        )

    def test_ui_open_artifact_details_delayed_browser_toggle_never_loops_on_503_or_lagging_get_and_copy_checks_result(
        self,
    ) -> None:
        self._run_dashboard_node_harness(
            r"""
const { doc, byId } = makeDom();
// Emulate real Chromium `<details>` behavior: mutating `det.open` schedules an asynchronous `"toggle"` event task!
const origCreateElement = doc.createElement.bind(doc);
doc.createElement = function(tag) {
  const el = origCreateElement(tag);
  if (el.tagName === "DETAILS") {
    let isOpen = false;
    Object.defineProperty(el, "open", {
      get() { return isOpen; },
      set(v) {
        const next = Boolean(v);
        if (next !== isOpen) {
          isOpen = next;
          setTimeout(() => el.trigger("toggle"), 0);
        }
      }
    });
  }
  return el;
};

let activeES = null;
function FakeES() { this.listeners = {}; activeES = this; }
FakeES.prototype.addEventListener = function(ev, fn) { (this.listeners[ev] = this.listeners[ev] || []).push(fn); };
FakeES.prototype.close = function() {};
FakeES.prototype.emit = function(ev, obj) { (this.listeners[ev] || []).forEach(fn => fn({ data: JSON.stringify(obj) })); };

const win = {
  location: { pathname: "/p/p-loop", origin: "http://example.test:8765" },
  history: {
    replaceState(_s, _t, u) { if (u) win.location.pathname = u; },
    pushState(_s, _t, u) { if (u) win.location.pathname = u; }
  },
  addEventListener() {}
};

function makeProj(seq, sha, content) {
  const art = {
    key: "spec", title: "Spec", status: "ready", summary: "Summary", location: "docs/spec.md",
    has_content: true, content_sha256: sha, updated_at: 1000 + seq
  };
  if (content !== undefined) art.content = content;
  return {
    project_id: "p-loop", title: "Loop Guard", goal: "Goal", goal_spec: "## Spec\nV1",
    current_stage: "Stage 3", developer_client: "Antigravity", reviewer_client: "Codex",
    status: "active", phase: "developing", operator_paused: false, pause_reason: "", paused_at: null,
    done_items: [], remaining_items: ["Stage 3"], deferred_items: [],
    artifacts: [art], review_count: 1, active_room_id: null, active_room: null,
    reviews: [], operator_messages: [], state_version: seq, event_seq: seq, updated_at: 1000 + seq
  };
}

let mode = "v1";
let getCount = 0;
async function fetchMock(url) {
  if (url === "/api/auth") return { ok: true, status: 200, async json() { return { require_read_auth: false, authenticated: true }; } };
  if (url === "/api/projects/p-loop") {
    getCount += 1;
    if (mode === "503") {
      return { ok: false, status: 503, async json() { return { error: "backend unavailable" }; } };
    }
    if (mode === "lagging_200") {
      // Perpetually returns stale seq=10 even though SSE advanced to seq=12:
      return { ok: true, status: 200, async json() { return { project: makeProj(10, "1111aaaa1111aaaa", "V1_TEXT") }; } };
    }
    if (mode === "v2") {
      return { ok: true, status: 200, async json() { return { project: makeProj(12, "2222bbbb2222bbbb", "V2_FRESH_TEXT") }; } };
    }
    return { ok: true, status: 200, async json() { return { project: makeProj(10, "1111aaaa1111aaaa", "V1_TEXT") }; } };
  }
  throw new Error("unexpected fetch: " + url);
}

let execCopyResult = false;
doc.execCommand = () => execCopyResult;

vm.runInNewContext(uiCode, {
  window: win, document: doc, navigator: {}, EventSource: FakeES, fetch: fetchMock,
  setInterval: () => 1, setTimeout,
  Date, Number, String, Boolean, Object, Array, Set, Map, Math, JSON, encodeURIComponent
});

(async () => {
  await new Promise(r => setTimeout(r, 20));
  activeES.emit("snapshot", { event_seq: 10, rooms: [], projects: [makeProj(10, "1111aaaa1111aaaa")] });
  await new Promise(r => setTimeout(r, 25));

  // User opens `artifactDetails_spec` and checks clipboard fallback false vs true:
  const specDet = doc.getElementById("artifactDetails_spec");
  specDet.open = true;
  await new Promise(r => setTimeout(r, 15));
  assert(doc.getElementById("artifactContentBody_spec").textContent.includes("V1_TEXT"));

  // Non-blocking check: when fallback `execCommand("copy")` returns false, MUST NOT display "Скопировано ✓":
  execCopyResult = false;
  let copyBtn = doc.getElementById("copyArtifactBtn_spec");
  copyBtn.click();
  assert(!copyBtn.textContent.includes("Скопировано"), "failed fallback copy must NOT claim Скопировано");
  assert.strictEqual(copyBtn.textContent, "Не удалось скопировать");
  execCopyResult = true;
  copyBtn.click();
  assert.strictEqual(copyBtn.textContent, "Скопировано ✓");

  // 1. Single SSE update with new `content_sha256` while server returns 503 -> strictly 1 GET (ZERO toggle loop!):
  mode = "503";
  const before503 = getCount;
  activeES.emit("room_update", {
    event_type: "project_progress_updated",
    project: makeProj(12, "2222bbbb2222bbbb")
  });
  await new Promise(r => setTimeout(r, 60));
  assert.strictEqual(getCount - before503, 1, "503 with open <details> must make strictly 1 GET without looping");
  assert(doc.getElementById("retryArtifactLoadBtn_spec"), "shows manual retry button inside open artifact");
  assert(!doc.getElementById("artifactContentBody_spec").textContent.includes("V1_TEXT"), "never shows stale V1_TEXT");

  // 2. Perpetually lagging 200 (`seq=10 < latestSeq=12`): manual retry makes strictly 2 GETs (1 + 1 bounded catch-up) and stops with retry button!
  mode = "lagging_200";
  const beforeLag = getCount;
  doc.getElementById("retryArtifactLoadBtn_spec").click();
  await new Promise(r => setTimeout(r, 60));
  assert.strictEqual(getCount - beforeLag, 2, "perpetually lagging 200 must stop after 1 bounded catch-up GET");
  assert(doc.getElementById("artifactContentBody_spec").textContent.includes("ответ отстаёт от потока событий"));
  assert(doc.getElementById("retryArtifactLoadBtn_spec"), "shows manual retry button after bounded catch-up lags");
  assert(doc.getElementById("retryProjectDetailLoadBtn"), "shows header retry button too");

  // 3. Server catches up (`v2`, `seq=12`): clicking retry loads `V2_FRESH_TEXT` in 1 GET!
  mode = "v2";
  const beforeV2 = getCount;
  doc.getElementById("retryArtifactLoadBtn_spec").click();
  await new Promise(r => setTimeout(r, 40));
  assert.strictEqual(getCount - beforeV2, 1);
  assert(doc.getElementById("artifactContentBody_spec").textContent.includes("V2_FRESH_TEXT"));
})().catch(err => { console.error(err); process.exit(1); });
"""
        )

    def test_ui_create_project_preserves_goal_spec_on_old_server_and_blocks_duplicates_across_429_and_409_mismatch(
        self,
    ) -> None:
        self._run_dashboard_node_harness(
            r"""
function runScenario(modeName) {
  const { doc, byId } = makeDom();
  let activeES = null;
  function FakeES() { this.listeners = {}; activeES = this; }
  FakeES.prototype.addEventListener = function(ev, fn) { (this.listeners[ev] = this.listeners[ev] || []).push(fn); };
  FakeES.prototype.close = function() {};
  FakeES.prototype.emit = function(ev, obj) { (this.listeners[ev] || []).forEach(fn => fn({ data: JSON.stringify(obj) })); };

  const win = {
    location: { pathname: "/", origin: "http://example.test:8765" },
    history: {
      replaceState(_s, _t, u) { if (u) win.location.pathname = u; },
      pushState(_s, _t, u) { if (u) win.location.pathname = u; }
    },
    addEventListener() {}
  };

  // Simulated SQLite projects table keyed by project_id + request_id index:
  const dbProjects = [];
  const byReqId = new Map();
  let attemptNum = 0;

  async function fetchMock(url, opts) {
    if (url === "/api/auth") return { ok: true, status: 200, async json() { return { require_read_auth: false, authenticated: true }; } };
    if (url.startsWith("/api/projects/") && (!opts || !opts.method || opts.method === "GET")) {
      const pid = url.split("/").pop();
      const found = dbProjects.find(p => p.project_id === pid);
      return found
        ? { ok: true, status: 200, async json() { return { project: found }; } }
        : { ok: false, status: 404, async json() { return { error: "not found" }; } };
    }
    if (url === "/api/projects" && opts && opts.method === "POST") {
      attemptNum += 1;
      const body = JSON.parse(opts.body);
      const rid = body.request_id;

      if (modeName === "old_server_201_drops_goal_spec") {
        if (!byReqId.has(rid)) {
          const p = {
            project_id: "p-old1", title: body.title, goal: body.goal,
            // Pre-Stage-2 server omits `goal_spec`!
            status: "active", phase: "developing", done_items: [], remaining_items: [], deferred_items: [],
            review_count: 0, state_version: 1, event_seq: 1, updated_at: 100
          };
          dbProjects.push(p);
          byReqId.set(rid, { project: p });
        }
        return { ok: true, status: 201, async json() { return { project: byReqId.get(rid).project }; } };
      }

      if (modeName === "lost_old_201_then_upgrade_409_mismatch") {
        if (attemptNum === 1) {
          const p = {
            project_id: "p-upg1", title: body.title, goal: body.goal,
            status: "active", phase: "developing", done_items: [], remaining_items: [], deferred_items: [],
            review_count: 0, state_version: 1, event_seq: 1, updated_at: 100
          };
          dbProjects.push(p);
          byReqId.set(rid, { project: p, hashV1: true });
          throw new Error("network response lost after SQLite commit");
        }
        const existing = byReqId.get(rid);
        if (existing) {
          return {
            ok: false,
            status: 409,
            async json() {
              return {
                code: "idempotency_key_mismatch",
                error: "request_id was already used with different project parameters (existing project_id=" + existing.project.project_id + ")"
              };
            }
          };
        }
        // If UI minted a new request_id, a duplicate project would be inserted here!
        dbProjects.push({ project_id: "p-dup-" + attemptNum });
        return { ok: true, status: 201, async json() { return { project: dbProjects[dbProjects.length - 1] }; } };
      }

      if (modeName === "lost_201_then_429_then_replay") {
        if (attemptNum === 1) {
          const p = {
            project_id: "p-one", title: body.title, goal: body.goal, goal_spec: body.goal_spec || "",
            status: "active", phase: "developing", done_items: [], remaining_items: [], deferred_items: [],
            review_count: 0, state_version: 1, event_seq: 1, updated_at: 100
          };
          dbProjects.push(p);
          byReqId.set(rid, { project: p });
          throw new Error("network drop after write");
        }
        if (attemptNum === 2) {
          return { ok: false, status: 429, async json() { return { code: "rate_limited", error: "Too many requests" }; } };
        }
        if (byReqId.has(rid)) {
          return { ok: true, status: 200, async json() { return { project: byReqId.get(rid).project, replayed: true }; } };
        }
        dbProjects.push({ project_id: "p-dup-" + attemptNum, goal_spec: body.goal_spec || "" });
        return { ok: true, status: 201, async json() { return { project: dbProjects[dbProjects.length - 1] }; } };
      }
    }
    throw new Error("unexpected fetch: " + url);
  }

  vm.runInNewContext(uiCode, {
    window: win, document: doc, navigator: {}, EventSource: FakeES, fetch: fetchMock,
    setInterval: () => 1, setTimeout: () => 1,
    Date, Number, String, Boolean, Object, Array, Set, Map, Math, JSON, encodeURIComponent
  });

  return { doc, byId, win, getActiveES: () => activeES, dbProjects };
}

(async () => {
  // Branch 1: Older server returns 201 without `goal_spec` -> draft preserved, link shown, retry creates NO duplicate!
  {
    const s = runScenario("old_server_201_drops_goal_spec");
    await new Promise(r => setTimeout(r, 15));
    s.getActiveES().emit("snapshot", { event_seq: 1, rooms: [], projects: [] });
    s.doc.getElementById("openCreateProjectBtn").click();
    const t = s.doc.getElementById("createProjTitleInput"); t.value = "Proj"; t.trigger("input");
    const g = s.doc.getElementById("createProjGoalInput"); g.value = "Goal"; g.trigger("input");
    const gs = s.doc.getElementById("createProjGoalSpecInput"); gs.value = "## Spec\nKEEP_ME"; gs.trigger("input");
    s.doc.getElementById("overviewCreatePanel").submit();
    await new Promise(r => setTimeout(r, 15));

    assert.strictEqual(s.win.location.pathname, "/", "form stays open when server dropped goal_spec");
    assert.strictEqual(s.doc.getElementById("createProjGoalSpecInput").value, "## Spec\nKEEP_ME", "goal_spec draft preserved");
    assert(s.doc.getElementById("createFormError").textContent.includes("/p/p-old1"));
    assert(s.doc.getElementById("createFormError").textContent.includes("progress --goal-spec"));
    assert(s.doc.getElementById("openExistingCreatedObjBtn").textContent.includes("/p/p-old1"));

    // Second submit with unchanged form reuses request_id -> still strictly 1 project!
    s.doc.getElementById("overviewCreatePanel").submit();
    await new Promise(r => setTimeout(r, 15));
    assert.strictEqual(s.dbProjects.length, 1, "no second project created");
  }

  // Branch 2: Lost 201 on old server -> upgraded server returns 409 idempotency_key_mismatch -> 3rd click with unchanged form creates NO duplicate!
  {
    const s = runScenario("lost_old_201_then_upgrade_409_mismatch");
    await new Promise(r => setTimeout(r, 15));
    s.getActiveES().emit("snapshot", { event_seq: 1, rooms: [], projects: [] });
    s.doc.getElementById("openCreateProjectBtn").click();
    const t = s.doc.getElementById("createProjTitleInput"); t.value = "Proj"; t.trigger("input");
    const g = s.doc.getElementById("createProjGoalInput"); g.value = "Goal"; g.trigger("input");
    const gs = s.doc.getElementById("createProjGoalSpecInput"); gs.value = "## Spec\nKEEP_ME_409"; gs.trigger("input");

    // Click 1 (lost response):
    s.doc.getElementById("overviewCreatePanel").submit();
    await new Promise(r => setTimeout(r, 15));
    // Click 2 (409 idempotency_key_mismatch):
    s.doc.getElementById("overviewCreatePanel").submit();
    await new Promise(r => setTimeout(r, 15));
    assert(s.doc.getElementById("createFormError").textContent.includes("/p/p-upg1"), "409 names existing project");
    assert(s.doc.getElementById("openExistingCreatedObjBtn").textContent.includes("/p/p-upg1"));
    assert.strictEqual(s.doc.getElementById("createProjGoalSpecInput").value, "## Spec\nKEEP_ME_409");

    // Click 3 with unchanged form MUST NOT mint a fresh request_id or create a 2nd project!
    s.doc.getElementById("overviewCreatePanel").submit();
    await new Promise(r => setTimeout(r, 15));
    assert.strictEqual(s.dbProjects.length, 1, "3rd click after 409 mismatch must NOT create duplicate project");
  }

  // Branch 3: Lost 201 -> intermediate 429 -> 3rd click with unchanged form replays 1 project!
  {
    const s = runScenario("lost_201_then_429_then_replay");
    await new Promise(r => setTimeout(r, 15));
    s.getActiveES().emit("snapshot", { event_seq: 1, rooms: [], projects: [] });
    s.doc.getElementById("openCreateProjectBtn").click();
    const t = s.doc.getElementById("createProjTitleInput"); t.value = "Proj"; t.trigger("input");
    const g = s.doc.getElementById("createProjGoalInput"); g.value = "Goal"; g.trigger("input");
    const gs = s.doc.getElementById("createProjGoalSpecInput"); gs.value = "## Spec\nSAVED_V2"; gs.trigger("input");

    s.doc.getElementById("overviewCreatePanel").submit(); // 1: network drop
    await new Promise(r => setTimeout(r, 15));
    s.doc.getElementById("overviewCreatePanel").submit(); // 2: 429
    await new Promise(r => setTimeout(r, 15));
    s.doc.getElementById("overviewCreatePanel").submit(); // 3: 200 replay!
    await new Promise(r => setTimeout(r, 15));

    assert.strictEqual(s.dbProjects.length, 1, "3rd click after 429 replays existing project without duplicate");
    assert.strictEqual(s.win.location.pathname, "/p/p-one");
  }
})().catch(err => { console.error(err); process.exit(1); });
"""
        )

    def test_ui_pause_controls_isolate_overview_card_reason_hold_lock_during_json_and_handle_sse_confirmed_truncation_and_invites(
        self,
    ) -> None:
        self._run_dashboard_node_harness(
            r"""
const { doc, byId } = makeDom();
let activeES = null;
function FakeES() { this.listeners = {}; activeES = this; }
FakeES.prototype.addEventListener = function(ev, fn) { (this.listeners[ev] = this.listeners[ev] || []).push(fn); };
FakeES.prototype.close = function() {};
FakeES.prototype.emit = function(ev, obj) { (this.listeners[ev] || []).forEach(fn => fn({ data: JSON.stringify(obj) })); };

const win = {
  location: { pathname: "/p/p-iso", origin: "http://example.test:8765" },
  history: {
    replaceState(_s, _t, u) { if (u) win.location.pathname = u; },
    pushState(_s, _t, u) { if (u) win.location.pathname = u; }
  },
  addEventListener() {}
};

let copiedInvite = "";
const nav = { clipboard: { async writeText(t) { copiedInvite = t; } } };

let projIso = {
  project_id: "p-iso", title: "Pause Isolation", goal: "Goal", goal_spec: "Spec",
  current_stage: "Dev", developer_client: "Antigravity", reviewer_client: "",
  status: "active", phase: "developing", operator_paused: false, pause_reason: "", paused_at: null,
  done_items: [], remaining_items: ["S1"], deferred_items: [], artifacts: [],
  review_count: 0, active_room_id: null, active_room: null, reviews: [], operator_messages: [],
  state_version: 1, event_seq: 10, updated_at: 100
};
let otherProj = Object.assign({}, projIso, { project_id: "p-other", title: "Other", event_seq: 11 });

let pauseRequests = [];
let pauseMode = "503";
let releaseDelayedBody = null;

async function fetchMock(url, opts) {
  if (url === "/api/auth") return { ok: true, status: 200, async json() { return { require_read_auth: false, authenticated: true }; } };
  if (url === "/api/projects/p-iso") return { ok: true, status: 200, async json() { return { project: projIso }; } };
  if (url === "/api/projects/p-iso/pause" && opts && opts.method === "POST") {
    const body = JSON.parse(opts.body);
    pauseRequests.push(body);
    if (pauseMode === "503") {
      return { ok: false, status: 503, async json() { return { error: "pause backend 503" }; } };
    }
    if (pauseMode === "delayed_body_then_truncated_after_sse") {
      return {
        ok: true,
        status: 200,
        async json() {
          await new Promise(r => { releaseDelayedBody = r; });
          throw new SyntaxError("Unexpected end of JSON input");
        }
      };
    }
    projIso = Object.assign({}, projIso, { operator_paused: true, pause_reason: body.reason || "", phase: "paused", event_seq: projIso.event_seq + 1 });
    return { ok: true, status: 200, async json() { return { project: projIso, changed: true }; } };
  }
  throw new Error("unexpected fetch: " + url);
}

vm.runInNewContext(uiCode, {
  window: win, document: doc, navigator: nav, EventSource: FakeES, fetch: fetchMock,
  setInterval: () => 1, setTimeout,
  Date, Number, String, Boolean, Object, Array, Set, Map, Math, JSON, encodeURIComponent
});

(async () => {
  await new Promise(r => setTimeout(r, 15));
  activeES.emit("snapshot", { event_seq: 11, rooms: [], projects: [projIso, otherProj] });
  await new Promise(r => setTimeout(r, 15));

  // 1. Author invite when `developing` & `review_count == 0` prompts Session #1:
  doc.getElementById("copyAuthorInviteBtn").click();
  await new Promise(r => setTimeout(r, 5));
  assert(copiedInvite.includes("сразу открой Сессию № 1"));

  // Type an unsent pause reason on `/p/p-iso`, go back to `/`, and click `#overviewPauseBtn_p-iso` on 503:
  const rInp = doc.getElementById("projectPauseReasonInput");
  rInp.value = "Скрытый черновик из проекта";
  rInp.trigger("input");
  findBtnByText(byId.appRoot, "← К проектам").click();
  await new Promise(r => setTimeout(r, 10));
  assert.strictEqual(win.location.pathname, "/");

  pauseMode = "503";
  doc.getElementById("overviewPauseBtn_p-iso").click();
  await new Promise(r => setTimeout(r, 15));
  assert.strictEqual(pauseRequests.length, 1);
  assert.strictEqual(pauseRequests[0].reason, undefined, "overview card pause MUST NOT send hidden project reason draft");
  const cardErr = doc.getElementById("overviewPauseError_p-iso");
  assert(cardErr && cardErr.textContent.includes("pause backend 503"), "503 error shown directly next to overview card button");

  // 2. Navigate back to `/p/p-iso` -> open Review #1 (`in_review`, reviewer still empty) -> author invite must NOT prompt Session #1!
  const r1 = {
    room_id: "r-iso-1", project_id: "p-iso", review_number: 1, is_final_review: false,
    title: "R1", subtask: "Check", developer_client: "Antigravity", reviewer_client: "",
    ball: "reviewer", work_state: "handed_off", turn_count: 1, event_seq: 12, updated_at: 120, turns: []
  };
  projIso = Object.assign({}, projIso, { phase: "in_review", review_count: 1, active_room_id: "r-iso-1", active_room: r1, reviews: [r1], event_seq: 12 });
  doc.getElementById("projectCard_p-iso").click();
  await new Promise(r => setTimeout(r, 15));
  doc.getElementById("copyAuthorInviteBtn").click();
  await new Promise(r => setTimeout(r, 5));
  assert(copiedInvite.includes("продолжи открытую сессию ревью проекта"), "open review author invite tells author to continue open review");
  assert(!copiedInvite.includes("открой Сессию № 1"), "must NOT tell author to open Session #1 when review already open");

  // 3. Delayed response body after headers + SSE update of another project + second click -> lock held, strictly 1 POST;
  //    then SSE confirms `operator_paused: true` before JSON truncates -> NO misleading "повтори действие" next to "Продолжить проект"!
  pauseMode = "delayed_body_then_truncated_after_sse";
  const countBeforeLockTest = pauseRequests.length;
  doc.getElementById("projectPauseToggleBtn").click();
  await new Promise(r => setTimeout(r, 10));
  // SSE update for `p-other` re-renders while `resp.json()` is still pending:
  otherProj = Object.assign({}, otherProj, { event_seq: 20, updated_at: 200 });
  activeES.emit("room_update", { event_type: "project_progress_updated", project: otherProj });
  await new Promise(r => setTimeout(r, 10));
  assert.strictEqual(doc.getElementById("projectPauseToggleBtn").disabled, true, "button stays disabled until JSON finishes");
  doc.getElementById("projectPauseToggleBtn").click();
  assert.strictEqual(pauseRequests.length, countBeforeLockTest + 1, "second click during JSON streaming blocked");

  // Now SSE delivers `project_paused` (`operator_paused: true`), and THEN `resp.json()` truncates:
  projIso = Object.assign({}, projIso, { operator_paused: true, pause_reason: "Скрытый черновик из проекта", paused_at: 210, event_seq: 21 });
  activeES.emit("room_update", { event_type: "project_paused", project: projIso });
  releaseDelayedBody();
  await new Promise(r => setTimeout(r, 15));

  assert.strictEqual(doc.getElementById("projectPauseToggleBtn").textContent, "▶ Продолжить проект");
  assert.strictEqual(doc.getElementById("projectPauseError").textContent, "", "no misleading retry error when SSE already confirmed pause");

  // 4. Author invite when `phase: "paused"` tells author to wait on `listen` for `resume`:
  const r1Done = Object.assign({}, r1, { ball: "done", work_state: "done", event_seq: 22 });
  projIso = Object.assign({}, projIso, { phase: "paused", active_room_id: null, active_room: null, latest_room: r1Done, reviews: [r1Done], event_seq: 22 });
  activeES.emit("room_update", { event_type: "turn_added", project: projIso, room: r1Done });
  await new Promise(r => setTimeout(r, 15));
  doc.getElementById("copyAuthorInviteBtn").click();
  await new Promise(r => setTimeout(r, 5));
  assert(copiedInvite.includes("на паузе у контрольной точки") && copiedInvite.includes("resume"));
})().catch(err => { console.error(err); process.exit(1); });
"""
        )

    def test_ui_late_sse_or_get_pause_reconciles_interrupted_attempt_normalizes_multi_space_reason_and_preserves_new_or_overview_drafts(
        self,
    ) -> None:
        self._run_dashboard_node_harness(
            r"""
const { doc, byId } = makeDom();
let activeES = null;
function FakeES() { this.listeners = {}; activeES = this; }
FakeES.prototype.addEventListener = function(ev, fn) { (this.listeners[ev] = this.listeners[ev] || []).push(fn); };
FakeES.prototype.close = function() {};
FakeES.prototype.emit = function(ev, obj) { (this.listeners[ev] || []).forEach(fn => fn({ data: JSON.stringify(obj) })); };

const win = {
  location: { pathname: "/p/p-late", origin: "http://example.test:8765" },
  history: {
    replaceState(_s, _t, u) { if (u) win.location.pathname = u; },
    pushState(_s, _t, u) { if (u) win.location.pathname = u; }
  },
  addEventListener() {}
};

let projLate = {
  project_id: "p-late", title: "Late Pause Ack", goal: "Goal", goal_spec: "Spec",
  current_stage: "Stage 1", developer_client: "Antigravity", reviewer_client: "Codex",
  status: "active", phase: "developing", operator_paused: false, pause_reason: "", paused_at: null,
  done_items: [], remaining_items: ["S1"], deferred_items: [], artifacts: [],
  review_count: 0, active_room_id: null, active_room: null, reviews: [], operator_messages: [],
  state_version: 1, event_seq: 10, updated_at: 100
};

let pausePosts = [];
let resumePosts = [];
let postBehavior = "truncate_json";

async function fetchMock(url, opts) {
  if (url === "/api/auth") return { ok: true, status: 200, async json() { return { require_read_auth: false, authenticated: true }; } };
  if (url === "/api/projects/p-late") return { ok: true, status: 200, async json() { return { project: projLate }; } };
  if (url === "/api/projects/p-late/pause" && opts && opts.method === "POST") {
    const body = JSON.parse(opts.body);
    pausePosts.push(body);
    if (postBehavior === "truncate_json") {
      return { ok: true, status: 200, async json() { throw new SyntaxError("Unexpected end of JSON"); } };
    }
    if (postBehavior === "network_error") {
      throw new Error("socket hang up");
    }
    const normR = String(body.reason || "").trim().replace(/\s+/g, " ");
    projLate = Object.assign({}, projLate, {
      operator_paused: true, pause_reason: normR, paused_at: 200, phase: "paused", event_seq: projLate.event_seq + 1
    });
    return { ok: true, status: 200, async json() { return { project: projLate, changed: true }; } };
  }
  if (url === "/api/projects/p-late/resume" && opts && opts.method === "POST") {
    const body = JSON.parse(opts.body);
    resumePosts.push(body);
    if (postBehavior === "network_error") {
      throw new Error("socket hang up");
    }
    projLate = Object.assign({}, projLate, {
      operator_paused: false, pause_reason: "", paused_at: null, phase: "developing", event_seq: projLate.event_seq + 1
    });
    return { ok: true, status: 200, async json() { return { project: projLate, changed: true }; } };
  }
  throw new Error("unexpected fetch: " + url);
}

vm.runInNewContext(uiCode, {
  window: win, document: doc, navigator: {}, EventSource: FakeES, fetch: fetchMock,
  setInterval: () => 1, setTimeout,
  Date, Number, String, Boolean, Object, Array, Set, Map, Math, JSON, encodeURIComponent
});

(async () => {
  await new Promise(r => setTimeout(r, 15));
  activeES.emit("snapshot", { event_seq: 10, rooms: [], projects: [projLate] });
  await new Promise(r => setTimeout(r, 15));

  // 1. Order A: JSON truncates FIRST (with multi-space reason `"Ждём   согласования"`), THEN SSE + GET confirm normalized `"Ждём согласования"`!
  postBehavior = "truncate_json";
  let inp = doc.getElementById("projectPauseReasonInput");
  inp.value = "Ждём   согласования";
  inp.trigger("input");
  doc.getElementById("projectPauseToggleBtn").click();
  await new Promise(r => setTimeout(r, 15));

  assert.strictEqual(pausePosts.length, 1);
  assert.strictEqual(pausePosts[0].reason, "Ждём согласования", "client normalizes internal whitespace matching store.py");
  assert(doc.getElementById("projectPauseError").textContent.includes("Ответ сервера оборвался"), "temporary error shown before SSE arrives");

  // Now late SSE arrives with normalized `pause_reason: "Ждём согласования"` (followed by GET):
  projLate = Object.assign({}, projLate, {
    operator_paused: true, pause_reason: "Ждём согласования", paused_at: 150, phase: "paused", event_seq: 11
  });
  activeES.emit("room_update", { event_type: "project_paused", project: projLate });
  await new Promise(r => setTimeout(r, 20));
  assert.strictEqual(doc.getElementById("projectPauseToggleBtn").textContent, "▶ Продолжить проект");
  assert.strictEqual(doc.getElementById("projectPauseError").textContent, "", "late SSE confirmation clears error banner");

  // Check zero-review paused overview card text (`/`):
  findBtnByText(byId.appRoot, "← К проектам").click();
  await new Promise(r => setTimeout(r, 10));
  assert(byId.appRoot.textContent.includes("проект на паузе; после нажатия «Продолжить» автор откроет Сессию № 1"));
  doc.getElementById("projectCard_p-late").click();
  await new Promise(r => setTimeout(r, 15));

  // Resume (with network drop before late SSE!) -> late SSE reconciles resume, and `#projectPauseReasonInput` is EMPTY (old reason NOT retained!):
  postBehavior = "network_error";
  doc.getElementById("projectPauseToggleBtn").click();
  await new Promise(r => setTimeout(r, 15));
  assert(doc.getElementById("projectPauseError").textContent.includes("Ошибка сети"));
  projLate = Object.assign({}, projLate, {
    operator_paused: false, pause_reason: "", paused_at: null, phase: "developing", event_seq: 12
  });
  activeES.emit("room_update", { event_type: "project_resumed", project: projLate });
  await new Promise(r => setTimeout(r, 20));
  assert.strictEqual(doc.getElementById("projectPauseError").textContent, "", "late SSE resume clears error");
  assert.strictEqual(doc.getElementById("projectPauseReasonInput").value, "", "already-sent pause reason draft cleared");

  // Next pause without typing MUST NOT resend old `"Ждём согласования"`!
  postBehavior = "ok";
  doc.getElementById("projectPauseToggleBtn").click();
  await new Promise(r => setTimeout(r, 15));
  assert.strictEqual(pausePosts.length, 2);
  assert.strictEqual(pausePosts[1].reason, undefined, "subsequent pause without input sends NO stale reason");

  // Resume cleanly:
  doc.getElementById("projectPauseToggleBtn").click();
  await new Promise(r => setTimeout(r, 15));

  // 2. User edits `#projectPauseReasonInput` to a NEW reason AFTER network drop and BEFORE late SSE -> new draft preserved!
  postBehavior = "network_error";
  inp = doc.getElementById("projectPauseReasonInput");
  inp.value = "Отправленная  причина";
  inp.trigger("input");
  doc.getElementById("projectPauseToggleBtn").click();
  await new Promise(r => setTimeout(r, 15));
  // Before SSE arrives, user edits draft to something new:
  inp = doc.getElementById("projectPauseReasonInput");
  inp.value = "Новый несохранённый ввод";
  inp.trigger("input");
  projLate = Object.assign({}, projLate, {
    operator_paused: true, pause_reason: "Отправленная причина", paused_at: 250, phase: "paused", event_seq: 20
  });
  activeES.emit("room_update", { event_type: "project_paused", project: projLate });
  await new Promise(r => setTimeout(r, 20));
  assert.strictEqual(doc.getElementById("projectPauseError").textContent, "");
  postBehavior = "ok";
  doc.getElementById("projectPauseToggleBtn").click(); // resume
  await new Promise(r => setTimeout(r, 15));
  assert.strictEqual(doc.getElementById("projectPauseReasonInput").value, "Новый несохранённый ввод", "newly edited draft preserved");

  // 3. Pause from `/` overview card with network drop + late SSE preserves unsaved `/p/p-late` draft!
  findBtnByText(byId.appRoot, "← К проектам").click();
  await new Promise(r => setTimeout(r, 10));
  postBehavior = "network_error";
  doc.getElementById("overviewPauseBtn_p-late").click();
  await new Promise(r => setTimeout(r, 15));
  assert(doc.getElementById("overviewPauseError_p-late").textContent.includes("Ошибка сети"));
  projLate = Object.assign({}, projLate, { operator_paused: true, pause_reason: "", paused_at: 260, phase: "paused", event_seq: 22 });
  activeES.emit("room_update", { event_type: "project_paused", project: projLate });
  await new Promise(r => setTimeout(r, 20));
  assert.strictEqual(doc.getElementById("overviewPauseError_p-late"), null, "late SSE clears overview card pause error");
  postBehavior = "ok";
  doc.getElementById("overviewPauseBtn_p-late").click(); // resume from card
  await new Promise(r => setTimeout(r, 15));
  doc.getElementById("projectCard_p-late").click();
  await new Promise(r => setTimeout(r, 15));
  assert.strictEqual(doc.getElementById("projectPauseReasonInput").value, "Новый несохранённый ввод", "overview card pause preserved unsaved project draft");
})().catch(err => { console.error(err); process.exit(1); });
"""
        )


if __name__ == "__main__":
    unittest.main()
