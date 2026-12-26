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
  assert(projText.includes("Выполнено 1 из 3 (33%) · версия v5"), "roadmap progress & version visible");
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
  assert(afterTabSwitchText.includes("Выполнено 1 из 3 (33%) · версия v5"), "live project map must stay bound to project");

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


if __name__ == "__main__":
    unittest.main()
