"""Tests for room lifecycle, expected_turn_seq fencing, role-scoped pause, idempotency, and DB migration."""

from __future__ import annotations

from pathlib import Path
import sqlite3
import tempfile
import threading
import time
import unittest

from tests.helpers import SwappableServerHarness
from xreview.client import ListenTimeoutError, RemoteAPIError


class RoomsAndTurnsTest(unittest.TestCase):
    def test_start_room_and_join_registers_reviewer_without_stealing_ball(self) -> None:
        with tempfile.TemporaryDirectory() as tmp_str:
            harness = SwappableServerHarness(Path(tmp_str) / "xreview.db")
            self.addCleanup(harness.close)
            client = harness.client(harness.admin_token)

            created = client.create_room(
                title="WebSocket reconnect",
                developer_client="Antigravity",
                room_id="ws-mig",
            )
            self.assertEqual(created["room_id"], "ws-mig")
            self.assertEqual(created["ball"], "developer")
            self.assertEqual(created["reviewer_client"], "")
            self.assertEqual(created["turn_count"], 0)

            joined = client.join_room("ws-mig", client_name="Codex")
            self.assertEqual(joined["role"], "reviewer")
            self.assertEqual(joined["room"]["reviewer_client"], "Codex")
            self.assertEqual(joined["room"]["ball"], "developer")

    def test_multi_turn_rally_passes_ball_with_summaries_and_sorts_done_rooms_last(self) -> None:
        with tempfile.TemporaryDirectory() as tmp_str:
            harness = SwappableServerHarness(Path(tmp_str) / "xreview.db")
            self.addCleanup(harness.close)
            client = harness.client(harness.admin_token)

            client.create_room(title="Finished task", developer_client="Antigravity", room_id="done-room")
            client.send_turn(
                room_id="done-room",
                actor="developer",
                expected_turn_seq=0,
                summary_primary="Built feature.",
                summary_next="Final review.",
            )
            client.send_turn(
                room_id="done-room",
                actor="reviewer",
                expected_turn_seq=1,
                action="done",
                client_name="Codex",
                summary_primary="Reviewed all endpoints.",
                summary_next="No findings remain.",
            )

            client.create_room(title="Active task", developer_client="Antigravity", room_id="active-room")
            client.join_room("active-room", client_name="Codex")

            t1 = client.send_turn(
                room_id="active-room",
                actor="developer",
                expected_turn_seq=0,
                summary_primary="Created SQLite schema.",
                summary_next="Write HTTP handlers after schema check.",
                details="Check xreview/store.py commit 88b56dd.",
            )
            self.assertEqual(t1["room"]["ball"], "reviewer")
            self.assertEqual(t1["turn"]["seq"], 1)

            t2 = client.send_turn(
                room_id="active-room",
                actor="reviewer",
                expected_turn_seq=1,
                summary_primary="Checked tables and concurrent writes; 1 index remark.",
                summary_next="Send next review once HTTP handlers and tests are ready.",
                details="Add UNIQUE(room_id, seq) on turns.",
            )
            self.assertEqual(t2["room"]["ball"], "developer")
            self.assertEqual(t2["turn"]["seq"], 2)

            overview = client.list_rooms()
            self.assertEqual([r["room_id"] for r in overview], ["active-room", "done-room"])
            self.assertNotIn("turns", overview[0])
            self.assertTrue(overview[0]["latest_turn"]["has_details"])

            full_active = client.get_room("active-room")
            self.assertEqual(len(full_active["turns"]), 2)
            self.assertEqual(full_active["turns"][1]["details"], "Add UNIQUE(room_id, seq) on turns.")

    def test_stale_reviewer_reply_to_old_turn_is_rejected_and_preserves_new_turn(self) -> None:
        """Scenario 1: late `done` answering Turn A must fail with 409 and leave Turn B open for review."""
        with tempfile.TemporaryDirectory() as tmp_str:
            harness = SwappableServerHarness(Path(tmp_str) / "xreview.db")
            self.addCleanup(harness.close)
            client = harness.client(harness.admin_token)
            client.create_room(title="Fenced turns", developer_client="Antigravity", room_id="fence")
            client.join_room("fence", client_name="Codex")

            # Author submits version A (seq=1). Two reviewer instances observe seq=1.
            client.send_turn(
                room_id="fence",
                actor="author",
                expected_turn_seq=0,
                summary_primary="Submitted version A.",
                summary_next="Await review of A.",
            )
            observed_by_both_reviewers = client.get_room("fence")["turn_count"]
            self.assertEqual(observed_by_both_reviewers, 1)

            # Reviewer 1 returns findings (seq=2), and Author submits version B (seq=3).
            client.send_turn(
                room_id="fence",
                actor="reviewer",
                expected_turn_seq=observed_by_both_reviewers,
                action="return",
                summary_primary="Found issue in A.",
                summary_next="Fix issue and send B.",
            )
            client.send_turn(
                room_id="fence",
                actor="author",
                expected_turn_seq=2,
                summary_primary="Fixed issue in version B.",
                summary_next="Verify B.",
            )

            # Reviewer 2 now tries to send a late `done` answering seq=1 ("Verified A").
            with self.assertRaises(RemoteAPIError) as stale_err:
                client.send_turn(
                    room_id="fence",
                    actor="reviewer",
                    expected_turn_seq=observed_by_both_reviewers,
                    action="done",
                    summary_primary="Verified A.",
                    summary_next="Closed.",
                )
            self.assertEqual(stale_err.exception.status, 409)
            self.assertEqual(stale_err.exception.code, "turn_seq_mismatch")

            after = client.get_room("fence")
            self.assertEqual(after["ball"], "reviewer")
            self.assertEqual(after["turn_count"], 3)
            self.assertEqual(after["latest_turn"]["summary_primary"], "Fixed issue in version B.")

    def test_role_scoped_operator_pause_blocks_partner_writes_and_keeps_partner_listening(self) -> None:
        """Scenario 2: reviewer's ask_operator does not wake author early or allow author to close room."""
        with tempfile.TemporaryDirectory() as tmp_str:
            harness = SwappableServerHarness(Path(tmp_str) / "xreview.db")
            try:
                client = harness.client(harness.admin_token)
                client.create_room(title="Webhook retries", developer_client="Antigravity", room_id="pay")
                client.join_room("pay", client_name="Codex")

                client.send_turn(
                    room_id="pay",
                    actor="author",
                    expected_turn_seq=0,
                    summary_primary="Implemented retry loop.",
                    summary_next="Add metrics.",
                )

                author_woke_room: dict[str, dict] = {}
                listener_started = threading.Event()

                def _author_listener() -> None:
                    listener_started.set()
                    author_woke_room["room"] = client.listen_for_ball(
                        "pay", role="author", overall_timeout_sec=5.0
                    )

                author_thread = threading.Thread(target=_author_listener, daemon=True)
                author_thread.start()
                self.assertTrue(listener_started.wait(timeout=2.0))
                time.sleep(0.06)

                # Reviewer pauses for human decision (ball -> operator_rev, unanswered yet).
                paused = client.send_turn(
                    room_id="pay",
                    actor="reviewer",
                    expected_turn_seq=1,
                    action="ask_operator",
                    summary_primary="Unsure whether to cap retries at 5.",
                    summary_next="Waiting for answer.",
                )
                self.assertEqual(paused["room"]["ball"], "operator_rev")
                self.assertFalse(paused["room"]["operator_answered"])

                # Author listener must keep listening while reviewer awaits human.
                time.sleep(0.12)
                self.assertTrue(author_thread.is_alive())

                # Author cannot write or close the room during reviewer's operator pause.
                with self.assertRaises(RemoteAPIError) as blocked_author:
                    client.send_turn(
                        room_id="pay",
                        actor="author",
                        expected_turn_seq=2,
                        action="done",
                        summary_primary="Premature close.",
                        summary_next="Closed.",
                    )
                self.assertEqual(blocked_author.exception.status, 409)
                self.assertEqual(blocked_author.exception.code, "paused_for_operator")

                # Unanswered operator_rev holds reviewer's listen until an operator message for reviewer/both arrives.
                with self.assertRaises(ListenTimeoutError):
                    client.listen_for_ball("pay", role="reviewer", overall_timeout_sec=0.12)

                client.send_operator_message(
                    room_id="pay",
                    text="Use 24-hour retry TTL.",
                    target_role="reviewer",
                )
                rev_snap = client.listen_for_ball("pay", role="reviewer", overall_timeout_sec=1.0)
                self.assertEqual(rev_snap["ball"], "operator_rev")
                self.assertTrue(rev_snap["operator_answered"])
                self.assertTrue(author_thread.is_alive())

                # Reviewer resumes after human answer and returns ball to author.
                client.send_turn(
                    room_id="pay",
                    actor="reviewer",
                    expected_turn_seq=2,
                    action="return",
                    summary_primary="Operator confirmed 24-hour retry TTL.",
                    summary_next="Implement 24-hour cutoff.",
                )

                author_thread.join(timeout=3.0)
                self.assertFalse(author_thread.is_alive())
                self.assertEqual(author_woke_room["room"]["ball"], "developer")
                self.assertEqual(author_woke_room["room"]["turn_count"], 3)
            finally:
                harness.close()

    def test_empty_human_summary_is_rejected_with_400(self) -> None:
        with tempfile.TemporaryDirectory() as tmp_str:
            harness = SwappableServerHarness(Path(tmp_str) / "xreview.db")
            self.addCleanup(harness.close)
            client = harness.client(harness.admin_token)
            client.create_room(title="Parser", developer_client="Antigravity", room_id="csv")

            with self.assertRaises(RemoteAPIError) as err:
                client.send_turn(
                    room_id="csv",
                    actor="developer",
                    expected_turn_seq=0,
                    summary_primary="   ",
                    summary_next="Write tests.",
                )
            self.assertEqual(err.exception.status, 400)

    def test_sending_out_of_turn_or_after_done_is_rejected_with_409(self) -> None:
        with tempfile.TemporaryDirectory() as tmp_str:
            harness = SwappableServerHarness(Path(tmp_str) / "xreview.db")
            self.addCleanup(harness.close)
            client = harness.client(harness.admin_token)
            client.create_room(title="Auth", developer_client="Antigravity", room_id="auth")

            with self.assertRaises(RemoteAPIError) as rev_early:
                client.send_turn(
                    room_id="auth",
                    actor="reviewer",
                    expected_turn_seq=0,
                    summary_primary="Premature review.",
                    summary_next="Wait.",
                )
            self.assertEqual(rev_early.exception.status, 409)
            self.assertEqual(rev_early.exception.code, "not_your_turn")

            client.send_turn(
                room_id="auth",
                actor="developer",
                expected_turn_seq=0,
                summary_primary="Ready for review.",
                summary_next="Close if clean.",
            )

            with self.assertRaises(RemoteAPIError) as dev_twice:
                client.send_turn(
                    room_id="auth",
                    actor="developer",
                    expected_turn_seq=1,
                    summary_primary="Second send while reviewer holds ball.",
                    summary_next="Close.",
                )
            self.assertEqual(dev_twice.exception.status, 409)
            self.assertEqual(dev_twice.exception.code, "not_your_turn")

            client.send_turn(
                room_id="auth",
                actor="reviewer",
                expected_turn_seq=1,
                action="done",
                summary_primary="Verified.",
                summary_next="Closed.",
            )

            with self.assertRaises(RemoteAPIError) as after_done:
                client.send_turn(
                    room_id="auth",
                    actor="developer",
                    expected_turn_seq=2,
                    summary_primary="Late message.",
                    summary_next="None.",
                )
            self.assertEqual(after_done.exception.status, 409)
            self.assertEqual(after_done.exception.code, "room_closed")

    def test_duplicate_request_id_replays_receipt_across_restart_for_room_and_turn(self) -> None:
        """Scenarios 3 & 7: exact retries on create_room and send_turn return saved receipts."""
        with tempfile.TemporaryDirectory() as tmp_str:
            harness = SwappableServerHarness(Path(tmp_str) / "xreview.db")
            self.addCleanup(harness.close)
            client = harness.client(harness.admin_token)

            r1 = client.create_room(
                title="Idempotent create",
                developer_client="Antigravity",
                request_id="create-key-1",
            )
            r2 = client.create_room(
                title="Idempotent create",
                developer_client="Antigravity",
                request_id="create-key-1",
            )
            self.assertEqual(r1["room_id"], r2["room_id"])

            with self.assertRaises(RemoteAPIError) as create_mismatch:
                client.create_room(
                    title="Different title under same key",
                    developer_client="Antigravity",
                    request_id="create-key-1",
                )
            self.assertEqual(create_mismatch.exception.status, 409)
            self.assertEqual(create_mismatch.exception.code, "idempotency_key_mismatch")

            rid = r1["room_id"]
            first = client.send_turn(
                room_id=rid,
                actor="developer",
                expected_turn_seq=0,
                summary_primary="Step 1 done.",
                summary_next="Step 2 left.",
                request_id="req-fixed-1",
            )
            self.assertFalse(first["replayed"])
            self.assertEqual(first["turn"]["seq"], 1)

            harness.restart()
            client = harness.client(harness.admin_token)

            # Even though room is now at turn_count=1 and ball=reviewer, exact retry with expected_turn_seq=0 replays!
            replayed = client.send_turn(
                room_id=rid,
                actor="developer",
                expected_turn_seq=0,
                summary_primary="Step 1 done.",
                summary_next="Step 2 left.",
                request_id="req-fixed-1",
            )
            self.assertTrue(replayed["replayed"])
            self.assertEqual(replayed["turn"]["seq"], 1)
            self.assertEqual(replayed["room"]["turn_count"], 1)

            with self.assertRaises(RemoteAPIError) as mismatch:
                client.send_turn(
                    room_id=rid,
                    actor="developer",
                    expected_turn_seq=0,
                    summary_primary="Different text under same request_id.",
                    summary_next="Step 2 left.",
                    request_id="req-fixed-1",
                )
            self.assertEqual(mismatch.exception.status, 409)
            self.assertEqual(mismatch.exception.code, "idempotency_key_mismatch")

    def test_in_place_upgrade_of_pre_snapshot_v2_database_preserves_active_room(self) -> None:
        """Scenario 8 & live server upgrade: upgrading an existing DB without new columns keeps live rooms intact."""
        with tempfile.TemporaryDirectory() as tmp_str:
            db_path = Path(tmp_str) / "xreview.db"
            conn = sqlite3.connect(str(db_path))
            conn.executescript(
                """
                CREATE TABLE sessions (session_id TEXT PRIMARY KEY, title TEXT NOT NULL);
                CREATE TABLE rooms (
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
                CREATE TABLE turns (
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
                CREATE TABLE room_events (
                    event_seq INTEGER PRIMARY KEY AUTOINCREMENT,
                    room_id TEXT NOT NULL REFERENCES rooms(room_id),
                    event_type TEXT NOT NULL,
                    created_at REAL NOT NULL
                );
                INSERT INTO rooms VALUES ('room-mig', 'Live room', 'Antigravity', 'Codex', 'developer', 2, 3, 100.0, 200.0, 200.0);
                INSERT INTO turns VALUES (1, 'room-mig', 1, 'developer', 'Antigravity', 'review', 'reviewer', 'S1', 'N1', 'D1', 'r1', 'h1', 100.0);
                INSERT INTO turns VALUES (2, 'room-mig', 2, 'reviewer', 'Codex', 'return', 'developer', 'S2', 'N2', 'D2', 'r2', 'h2', 200.0);
                INSERT INTO room_events VALUES (1, 'room-mig', 'room_created', 100.0);
                INSERT INTO room_events VALUES (2, 'room-mig', 'reviewer_joined', 150.0);
                INSERT INTO room_events VALUES (3, 'room-mig', 'turn_return', 200.0);
                """
            )
            conn.commit()
            conn.close()

            harness = SwappableServerHarness(db_path)
            self.addCleanup(harness.close)
            client = harness.client(harness.admin_token)

            loaded = client.get_room("room-mig")
            self.assertEqual(loaded["turn_count"], 2)
            self.assertEqual(loaded["ball"], "developer")

            sent = client.send_turn(
                room_id="room-mig",
                actor="author",
                expected_turn_seq=2,
                summary_primary="Addressed all 16 findings.",
                summary_next="Re-review updated commit.",
            )
            self.assertEqual(sent["turn"]["seq"], 3)
            self.assertEqual(sent["room"]["ball"], "reviewer")

    def test_consistent_read_snapshot_under_concurrent_turn_appends(self) -> None:
        """Scenario 8: concurrent get_room calls never mix turn_count=N with turns of length N+1."""
        with tempfile.TemporaryDirectory() as tmp_str:
            harness = SwappableServerHarness(Path(tmp_str) / "xreview.db")
            self.addCleanup(harness.close)
            store = harness.store
            store.create_room({"title": "MVCC consistency", "room_id": "mvcc"})

            inconsistencies: list[str] = []
            stop_readers = threading.Event()

            def _reader() -> None:
                while not stop_readers.is_set():
                    view = store.get_room("mvcc")
                    turns = view["turns"]
                    latest = view["latest_turn"]
                    if view["turn_count"] != len(turns):
                        inconsistencies.append(f"turn_count={view['turn_count']} vs len={len(turns)}")
                    if latest is not None and view["ball"] != latest["ball_after"]:
                        inconsistencies.append(f"ball={view['ball']} vs latest={latest['ball_after']}")

            readers = [threading.Thread(target=_reader, daemon=True) for _ in range(3)]
            for t in readers:
                t.start()

            try:
                for step in range(24):
                    actor = "developer" if step % 2 == 0 else "reviewer"
                    store.add_turn(
                        "mvcc",
                        {
                            "actor": actor,
                            "expected_turn_seq": step,
                            "summary_primary": f"Step {step + 1}",
                            "summary_next": "Next",
                        },
                    )
            finally:
                stop_readers.set()
                for t in readers:
                    t.join(timeout=2.0)

            self.assertEqual(inconsistencies, [])

    def test_operator_message_preserves_in_flight_return_turn_while_blocking_done_until_read(self) -> None:
        """Shared operator messages do not break in-flight turns, but block closing until read."""
        with tempfile.TemporaryDirectory() as tmp_str:
            harness = SwappableServerHarness(Path(tmp_str) / "xreview.db")
            self.addCleanup(harness.close)
            client = harness.client(harness.admin_token)

            client.create_room(title="Shared operator notes", developer_client="Antigravity", room_id="op-room")
            client.join_room("op-room", client_name="Codex")

            client.send_turn(
                room_id="op-room",
                actor="author",
                expected_turn_seq=0,
                summary_primary="Implemented initial parser.",
                summary_next="Check edge cases.",
            )

            posted = client.send_operator_message(
                room_id="op-room",
                text="Обратите внимание на пустые строки и BOM в UTF-8.",
                request_id="op-msg-1",
            )
            self.assertFalse(posted["replayed"])
            self.assertEqual(posted["message"]["id"], 1)
            self.assertEqual(posted["message"]["after_turn_seq"], 1)
            self.assertEqual(posted["room"]["turn_count"], 1)
            self.assertEqual(posted["room"]["last_operator_msg_id"], 1)

            # Idempotent retry returns the same message without duplicating; mismatched text under same key -> 409.
            replayed = client.send_operator_message(
                room_id="op-room",
                text="Обратите внимание на пустые строки и BOM в UTF-8.",
                request_id="op-msg-1",
            )
            self.assertTrue(replayed["replayed"])
            self.assertEqual(replayed["message"]["id"], 1)

            with self.assertRaises(RemoteAPIError) as key_mismatch:
                client.send_operator_message(
                    room_id="op-room",
                    text="Другой текст под тем же ключом.",
                    request_id="op-msg-1",
                )
            self.assertEqual(key_mismatch.exception.status, 409)
            self.assertEqual(key_mismatch.exception.code, "idempotency_key_mismatch")

            # Reviewer cannot close the room before reading operator message #1.
            with self.assertRaises(RemoteAPIError) as unread_close:
                client.send_turn(
                    room_id="op-room",
                    actor="reviewer",
                    expected_turn_seq=1,
                    seen_operator_msg_id=0,
                    action="done",
                    summary_primary="Looks fine.",
                    summary_next="Done.",
                )
            self.assertEqual(unread_close.exception.status, 409)
            self.assertEqual(unread_close.exception.code, "unread_operator_message")

            # In-flight `return` turn answering expected_turn_seq=1 still succeeds without losing work!
            returned = client.send_turn(
                room_id="op-room",
                actor="reviewer",
                expected_turn_seq=1,
                seen_operator_msg_id=0,
                action="return",
                summary_primary="Need UTF-8 BOM handling.",
                summary_next="Re-check after BOM test.",
            )
            self.assertEqual(returned["turn"]["seq"], 2)
            self.assertEqual(returned["room"]["ball"], "developer")

            client.send_turn(
                room_id="op-room",
                actor="author",
                expected_turn_seq=2,
                seen_operator_msg_id=1,
                summary_primary="Added UTF-8 BOM and blank-line tests.",
                summary_next="Final check.",
            )

            closed = client.send_turn(
                room_id="op-room",
                actor="reviewer",
                expected_turn_seq=3,
                seen_operator_msg_id=1,
                action="done",
                summary_primary="Verified UTF-8 BOM and blank lines.",
                summary_next="Closed.",
            )
            self.assertEqual(closed["room"]["ball"], "done")

            with self.assertRaises(RemoteAPIError) as closed_msg:
                client.send_operator_message(room_id="op-room", text="Late note after close")
            self.assertEqual(closed_msg.exception.status, 409)
            self.assertEqual(closed_msg.exception.code, "room_closed")

    def test_operator_message_enforces_token_and_browser_origin_when_write_auth_is_enabled(self) -> None:
        with tempfile.TemporaryDirectory() as tmp_str:
            harness = SwappableServerHarness(
                Path(tmp_str) / "xreview.db",
                require_write_auth=True,
                require_read_auth=False,
            )
            self.addCleanup(harness.close)
            admin_client = harness.client(harness.admin_token)
            admin_client.create_room(title="Protected messages", developer_client="Antigravity", room_id="prot")

            anon_client = harness.client(None)
            with self.assertRaises(RemoteAPIError) as anon_err:
                anon_client.send_operator_message(room_id="prot", text="Anonymous attempt")
            self.assertEqual(anon_err.exception.status, 401)

            browser_client = harness.client(harness.store.browser_read_token)
            ok = browser_client.send_operator_message(room_id="prot", text="Authenticated browser operator")
            self.assertEqual(ok["message"]["id"], 1)

            bad_origin_resp = harness.app.dispatch(
                "POST",
                "/api/rooms/prot/messages",
                {
                    "Host": "127.0.0.1:8765",
                    "Origin": "http://evil.example",
                    "Content-Type": "application/json",
                    "Authorization": f"Bearer {harness.admin_token}",
                },
                b'{"text": "Cross-site attempt"}',
            )
            self.assertEqual(bad_origin_resp.status, 401)

    def test_work_state_separates_handed_off_from_in_progress_and_updates_subtask_without_bumping_turn(self) -> None:
        """User Req 1 & 3: registered participant name alone does not mean in_progress; progress updates subtask cleanly."""
        with tempfile.TemporaryDirectory() as tmp_str:
            harness = SwappableServerHarness(Path(tmp_str) / "xreview.db")
            self.addCleanup(harness.close)
            client = harness.client(harness.admin_token)

            created = client.create_room(
                title="Cross-Review",
                developer_client="Antigravity",
                subtask="Готовлю схему хранения подзадачи",
                room_id="sub-1",
            )
            self.assertEqual(created["work_state"], "in_progress")
            self.assertEqual(created["subtask"], "Готовлю схему хранения подзадачи")
            self.assertEqual(created["turn_count"], 0)

            # Reviewer joins early while author works: reviewer_client is registered, work_state stays author's in_progress.
            client.join_room("sub-1", client_name="Codex")

            # Reviewer cannot hijack subtask while ball belongs to author.
            with self.assertRaises(RemoteAPIError) as out_of_turn_prog:
                client.update_progress(
                    room_id="sub-1",
                    actor="reviewer",
                    expected_turn_seq=0,
                    subtask="Чужая подзадача",
                )
            self.assertEqual(out_of_turn_prog.exception.status, 409)
            self.assertEqual(out_of_turn_prog.exception.code, "not_your_turn")

            # Author updates subtask without passing the ball: turn_count stays 0.
            prog_author = client.update_progress(
                room_id="sub-1",
                actor="author",
                expected_turn_seq=0,
                subtask="Прогоняю миграцию SQLite",
            )
            self.assertEqual(prog_author["room"]["turn_count"], 0)
            self.assertEqual(prog_author["room"]["subtask"], "Прогоняю миграцию SQLite")
            self.assertEqual(prog_author["room"]["work_state"], "in_progress")

            # Author hands off Turn #1 to already-registered Codex: work_state MUST be handed_off until Codex claims it!
            sent = client.send_turn(
                room_id="sub-1",
                actor="author",
                expected_turn_seq=0,
                subtask="Проверка миграции и гонок SSE",
                summary_primary="Миграция готова.",
                summary_next="Проверить граничные случаи.",
            )
            self.assertEqual(sent["room"]["ball"], "reviewer")
            self.assertEqual(sent["room"]["reviewer_client"], "Codex")
            self.assertEqual(sent["room"]["work_state"], "handed_off")
            self.assertIsNone(sent["room"]["ball_claimed_at"])

            # Plain read-only status checks (get_room / list_rooms) MUST NOT change work_state!
            self.assertEqual(client.get_room("sub-1")["work_state"], "handed_off")
            self.assertEqual(client.list_rooms()[0]["work_state"], "handed_off")

            # Codex explicitly claims Turn #1 and sets concrete review subtask without incrementing turn_count.
            claimed = client.update_progress(
                room_id="sub-1",
                actor="reviewer",
                expected_turn_seq=1,
                subtask="Проверяю восстановление после разрыва связи",
            )
            self.assertEqual(claimed["room"]["turn_count"], 1)
            self.assertEqual(claimed["room"]["work_state"], "in_progress")
            self.assertIsNotNone(claimed["room"]["ball_claimed_at"])
            self.assertEqual(
                claimed["room"]["subtask"],
                "Проверяю восстановление после разрыва связи",
            )

            # Subtask and work_state survive server restart identically in overview and detail endpoints.
            harness.restart()
            client = harness.client(harness.admin_token)
            reloaded = client.get_room("sub-1")
            self.assertEqual(reloaded["work_state"], "in_progress")
            self.assertEqual(reloaded["subtask"], "Проверяю восстановление после разрыва связи")
            self.assertEqual(
                client.list_rooms()[0]["subtask"],
                "Проверяю восстановление после разрыва связи",
            )

    def test_reusing_request_id_on_different_expected_turn_seq_is_rejected_with_409(self) -> None:
        """Finding 6 (P2): request_id K used on turn 1 cannot silently replay turn 2 when reused on turn 3."""
        with tempfile.TemporaryDirectory() as tmp_str:
            harness = SwappableServerHarness(Path(tmp_str) / "xreview.db")
            self.addCleanup(harness.close)
            client = harness.client(harness.admin_token)
            client.create_room(title="Key reuse guard", developer_client="Antigravity", room_id="key-seq")
            client.join_room("key-seq", client_name="Codex")

            client.send_turn(
                room_id="key-seq",
                actor="author",
                expected_turn_seq=0,
                summary_primary="Draft 1",
                summary_next="Review 1",
            )
            t2 = client.send_turn(
                room_id="key-seq",
                actor="reviewer",
                expected_turn_seq=1,
                action="return",
                summary_primary="Need tests",
                summary_next="Add unit tests",
                request_id="K",
            )
            self.assertFalse(t2["replayed"])
            self.assertEqual(t2["turn"]["seq"], 2)

            client.send_turn(
                room_id="key-seq",
                actor="author",
                expected_turn_seq=2,
                summary_primary="Draft 2",
                summary_next="Review 2",
            )

            # Exact retry for expected_turn_seq=1 still replays turn 2 cleanly.
            exact_replay = client.send_turn(
                room_id="key-seq",
                actor="reviewer",
                expected_turn_seq=1,
                action="return",
                summary_primary="Need tests",
                summary_next="Add unit tests",
                request_id="K",
            )
            self.assertTrue(exact_replay["replayed"])
            self.assertEqual(exact_replay["turn"]["seq"], 2)

            # Reusing key K for expected_turn_seq=3 with identical text MUST fail with 409 idempotency_key_mismatch!
            with self.assertRaises(RemoteAPIError) as seq_mismatch:
                client.send_turn(
                    room_id="key-seq",
                    actor="reviewer",
                    expected_turn_seq=3,
                    action="return",
                    summary_primary="Need tests",
                    summary_next="Add unit tests",
                    request_id="K",
                )
            self.assertEqual(seq_mismatch.exception.status, 409)
            self.assertEqual(seq_mismatch.exception.code, "idempotency_key_mismatch")
            self.assertEqual(client.get_room("key-seq")["turn_count"], 3)
            self.assertEqual(client.get_room("key-seq")["ball"], "reviewer")

    def test_operator_message_infers_target_role_from_at_mentions(self) -> None:
        """User Req 5: @Antigravity / @author targets author, @Codex / @reviewer targets reviewer, @all targets both."""
        with tempfile.TemporaryDirectory() as tmp_str:
            harness = SwappableServerHarness(Path(tmp_str) / "xreview.db")
            self.addCleanup(harness.close)
            client = harness.client(harness.admin_token)
            client.create_room(title="Mentions", developer_client="Antigravity", room_id="ment")
            client.join_room("ment", client_name="Codex")

            m_author = client.send_operator_message("ment", text="@Antigravity добавь фильтр активных чатов")
            self.assertEqual(m_author["message"]["target_role"], "author")

            m_rev = client.send_operator_message("ment", text="@Codex проверь миграцию колонки target_role")
            self.assertEqual(m_rev["message"]["target_role"], "reviewer")

            m_both = client.send_operator_message("ment", text="@Antigravity @Codex синхронизируйте формулировку")
            self.assertEqual(m_both["message"]["target_role"], "both")

            m_all = client.send_operator_message("ment", text="@all держите фокус на простоте")
            self.assertEqual(m_all["message"]["target_role"], "both")

    def test_idempotent_replay_across_2f650c5_upgrade_and_pre_join_at_mention_preserves_receipts(self) -> None:
        """Turn 6 P2 #6: 2f650c5 hashes and @Codex message retried after Codex joins must replay cleanly without 409."""
        from xreview.store import _payload_digest

        with tempfile.TemporaryDirectory() as tmp_str:
            db_path = Path(tmp_str) / "upgrade-idem.db"
            harness = SwappableServerHarness(db_path)
            self.addCleanup(harness.close)
            client = harness.client(harness.admin_token)

            # 1. Pre-join @Codex message retried AFTER Codex joins must replay with original target_role ('both')!
            client.create_room(title="Pre-join mention", developer_client="Antigravity", room_id="pj")
            first_msg = client.send_operator_message(
                "pj",
                text="@Codex check edge cases",
                request_id="msg-before-join",
            )
            self.assertFalse(first_msg["replayed"])
            self.assertEqual(first_msg["message"]["target_role"], "both")

            client.join_room("pj", client_name="Codex")

            retried_msg = client.send_operator_message(
                "pj",
                text="@Codex check edge cases",
                request_id="msg-before-join",
            )
            self.assertTrue(retried_msg["replayed"])
            self.assertEqual(retried_msg["message"]["id"], first_msg["message"]["id"])
            self.assertEqual(retried_msg["message"]["target_role"], "both")
            self.assertEqual(len(client.get_room("pj")["operator_messages"]), 1)

            # 2. Legacy 2f650c5 create_payload_hash (without subtask) and operator_messages payload_hash (without target_role).
            legacy_create_hash = _payload_digest(
                {
                    "room_id": "leg-r",
                    "title": "Legacy room",
                    "developer_client": "Antigravity",
                    "reviewer_client": "",
                    "initial_turn": None,
                }
            )
            legacy_op_hash = _payload_digest({"author_name": "Оператор", "text": "Legacy note"})
            conn = sqlite3.connect(str(db_path))
            conn.execute(
                """
                INSERT INTO rooms (
                    room_id, title, subtask, developer_client, reviewer_client,
                    ball, turn_count, event_seq, create_request_id, create_payload_hash,
                    created_at, updated_at, ball_updated_at
                ) VALUES ('leg-r', 'Legacy room', '', 'Antigravity', '', 'developer', 0, 1, 'leg-create-1', ?, 10.0, 10.0, 10.0)
                """,
                (legacy_create_hash,),
            )
            conn.execute(
                """
                INSERT INTO operator_messages (
                    room_id, after_turn_seq, author_name, target_role, text, request_id, payload_hash, created_at
                ) VALUES ('leg-r', 0, 'Оператор', 'both', 'Legacy note', 'leg-op-1', ?, 11.0)
                """,
                (legacy_op_hash,),
            )
            conn.commit()
            conn.close()

            replayed_room = client.create_room(
                title="Legacy room",
                developer_client="Antigravity",
                room_id="leg-r",
                request_id="leg-create-1",
            )
            self.assertEqual(replayed_room["room_id"], "leg-r")

            replayed_legacy_op = client.send_operator_message(
                "leg-r",
                text="Legacy note",
                request_id="leg-op-1",
            )
            self.assertTrue(replayed_legacy_op["replayed"])

    def test_operator_message_rejects_target_role_change_under_same_request_id(self) -> None:
        """Turn 8 P2 #2: reusing request_id K with altered explicit target_role (or implicit vs explicit) must return 409."""
        from xreview.store import _payload_digest

        with tempfile.TemporaryDirectory() as tmp_str:
            db_path = Path(tmp_str) / "op-target-idem.db"
            harness = SwappableServerHarness(db_path)
            self.addCleanup(harness.close)
            client = harness.client(harness.admin_token)

            client.create_room(title="Target idempotency", developer_client="Antigravity", room_id="tgt")
            client.join_room("tgt", client_name="Codex")

            # 1. Implicit "@Codex check" with key K resolves to reviewer; exact retry replays, but explicit target_role='both' fails 409!
            first = client.send_operator_message("tgt", text="@Codex check", request_id="K")
            self.assertFalse(first["replayed"])
            self.assertEqual(first["message"]["target_role"], "reviewer")

            exact = client.send_operator_message("tgt", text="@Codex check", request_id="K")
            self.assertTrue(exact["replayed"])
            self.assertEqual(exact["message"]["target_role"], "reviewer")

            for changed_target in ("both", "author", "reviewer"):
                with self.assertRaises(RemoteAPIError) as err_ctx:
                    client.send_operator_message(
                        "tgt",
                        text="@Codex check",
                        target_role=changed_target,
                        request_id="K",
                    )
                self.assertEqual(err_ctx.exception.status, 409)
                self.assertEqual(err_ctx.exception.code, "idempotency_key_mismatch")

            # 2. Reverse: explicit target_role='both' with key K2 rejects implicit retry or target_role='reviewer' with 409!
            second = client.send_operator_message(
                "tgt",
                text="@Codex check",
                target_role="both",
                request_id="K2",
            )
            self.assertFalse(second["replayed"])
            self.assertEqual(second["message"]["target_role"], "both")

            exact_k2 = client.send_operator_message(
                "tgt",
                text="@Codex check",
                target_role="all",
                request_id="K2",
            )
            self.assertTrue(exact_k2["replayed"])

            for bad_target in (None, "reviewer", "author"):
                with self.assertRaises(RemoteAPIError) as err2:
                    client.send_operator_message(
                        "tgt",
                        text="@Codex check",
                        target_role=bad_target,
                        request_id="K2",
                    )
                self.assertEqual(err2.exception.status, 409)
                self.assertEqual(err2.exception.code, "idempotency_key_mismatch")

            # 3. Pre-existing f83eb51 row (hashed with resolved target_role='reviewer') replays without --to, rejects target_role='both'!
            f83_hash = _payload_digest(
                {"author_name": "Оператор", "target_role": "reviewer", "text": "@Codex f83"}
            )
            conn = sqlite3.connect(str(db_path))
            conn.execute(
                """
                INSERT INTO operator_messages (
                    room_id, after_turn_seq, author_name, target_role, text, request_id, payload_hash, created_at
                ) VALUES ('tgt', 0, 'Оператор', 'reviewer', '@Codex f83', 'K-f83', ?, 20.0)
                """,
                (f83_hash,),
            )
            conn.commit()
            conn.close()

            rep_f83 = client.send_operator_message("tgt", text="@Codex f83", request_id="K-f83")
            self.assertTrue(rep_f83["replayed"])
            self.assertEqual(rep_f83["message"]["target_role"], "reviewer")

            with self.assertRaises(RemoteAPIError) as f83_mismatch:
                client.send_operator_message(
                    "tgt",
                    text="@Codex f83",
                    target_role="both",
                    request_id="K-f83",
                )
            self.assertEqual(f83_mismatch.exception.status, 409)
            self.assertEqual(f83_mismatch.exception.code, "idempotency_key_mismatch")


if __name__ == "__main__":
    unittest.main()
