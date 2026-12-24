"""Unit and wire tests for room lifecycle, mandatory human summaries, anti-looping pause, and idempotency."""

from __future__ import annotations

from pathlib import Path
import sqlite3
import tempfile
import unittest

from tests.helpers import SwappableServerHarness
from xreview.client import RemoteAPIError


class RoomsAndTurnsTest(unittest.TestCase):
    def test_start_room_and_join_registers_reviewer_without_stealing_ball(self) -> None:
        with tempfile.TemporaryDirectory() as tmp_str:
            harness = SwappableServerHarness(Path(tmp_str) / "xreview.db")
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
            client = harness.client(harness.admin_token)

            client.create_room(title="Finished task", developer_client="Antigravity", room_id="done-room")
            client.send_turn(
                room_id="done-room",
                actor="developer",
                summary_primary="Built feature.",
                summary_next="Final review.",
            )
            client.send_turn(
                room_id="done-room",
                actor="reviewer",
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
                summary_primary="Created SQLite schema.",
                summary_next="Write HTTP handlers after schema check.",
                details="Check xreview/store.py commit 88b56dd.",
            )
            self.assertEqual(t1["room"]["ball"], "reviewer")
            self.assertEqual(t1["turn"]["seq"], 1)

            t2 = client.send_turn(
                room_id="active-room",
                actor="reviewer",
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

    def test_empty_human_summary_is_rejected_with_400(self) -> None:
        with tempfile.TemporaryDirectory() as tmp_str:
            harness = SwappableServerHarness(Path(tmp_str) / "xreview.db")
            client = harness.client(harness.admin_token)
            client.create_room(title="Parser", developer_client="Antigravity", room_id="csv")

            with self.assertRaises(RemoteAPIError) as err:
                client.send_turn(
                    room_id="csv",
                    actor="developer",
                    summary_primary="   ",
                    summary_next="Write tests.",
                )
            self.assertEqual(err.exception.status, 400)

    def test_sending_out_of_turn_or_after_done_is_rejected_with_409(self) -> None:
        with tempfile.TemporaryDirectory() as tmp_str:
            harness = SwappableServerHarness(Path(tmp_str) / "xreview.db")
            client = harness.client(harness.admin_token)
            client.create_room(title="Auth", developer_client="Antigravity", room_id="auth")

            with self.assertRaises(RemoteAPIError) as rev_early:
                client.send_turn(
                    room_id="auth",
                    actor="reviewer",
                    summary_primary="Premature review.",
                    summary_next="Wait.",
                )
            self.assertEqual(rev_early.exception.status, 409)
            self.assertEqual(rev_early.exception.code, "not_your_turn")

            client.send_turn(
                room_id="auth",
                actor="developer",
                summary_primary="Ready for review.",
                summary_next="Close if clean.",
            )

            with self.assertRaises(RemoteAPIError) as dev_twice:
                client.send_turn(
                    room_id="auth",
                    actor="developer",
                    summary_primary="Second send while reviewer holds ball.",
                    summary_next="Close.",
                )
            self.assertEqual(dev_twice.exception.status, 409)
            self.assertEqual(dev_twice.exception.code, "not_your_turn")

            client.send_turn(
                room_id="auth",
                actor="reviewer",
                action="done",
                summary_primary="Verified.",
                summary_next="Closed.",
            )

            with self.assertRaises(RemoteAPIError) as after_done:
                client.send_turn(
                    room_id="auth",
                    actor="developer",
                    summary_primary="Late message.",
                    summary_next="None.",
                )
            self.assertEqual(after_done.exception.status, 409)
            self.assertEqual(after_done.exception.code, "room_closed")

    def test_ask_operator_pauses_rally_and_resumes_after_chat_decision(self) -> None:
        with tempfile.TemporaryDirectory() as tmp_str:
            harness = SwappableServerHarness(Path(tmp_str) / "xreview.db")
            client = harness.client(harness.admin_token)
            client.create_room(title="Webhook retries", developer_client="Antigravity", room_id="pay")
            client.join_room("pay", client_name="Codex")

            client.send_turn(
                room_id="pay",
                actor="developer",
                summary_primary="Implemented exponential retry loop.",
                summary_next="Add metrics.",
            )
            client.send_turn(
                room_id="pay",
                actor="reviewer",
                summary_primary="Missing timeout test and question on retry cap.",
                summary_next="Add timeout test and cap at 5 attempts.",
            )

            paused = client.send_turn(
                room_id="pay",
                actor="developer",
                action="ask_operator",
                summary_primary="Added timeout test; disagree on 5-attempt cap during bank outage.",
                summary_next="Waiting for decision in Antigravity chat.",
            )
            self.assertEqual(paused["room"]["ball"], "operator_dev")

            resumed = client.send_turn(
                room_id="pay",
                actor="developer",
                action="review",
                summary_primary="User chose 24-hour retry window; implemented TTL cutoff.",
                summary_next="Final review by Codex.",
            )
            self.assertEqual(resumed["room"]["ball"], "reviewer")
            self.assertEqual(resumed["turn"]["seq"], 4)

    def test_duplicate_request_id_replays_receipt_across_restart_and_rejects_mismatched_payload(self) -> None:
        with tempfile.TemporaryDirectory() as tmp_str:
            harness = SwappableServerHarness(Path(tmp_str) / "xreview.db")
            client = harness.client(harness.admin_token)
            client.create_room(title="Idempotency", developer_client="Antigravity", room_id="idem")

            first = client.send_turn(
                room_id="idem",
                actor="developer",
                summary_primary="Step 1 done.",
                summary_next="Step 2 left.",
                request_id="req-fixed-1",
            )
            self.assertFalse(first["replayed"])
            self.assertEqual(first["turn"]["seq"], 1)

            harness.restart()
            client = harness.client(harness.admin_token)

            replayed = client.send_turn(
                room_id="idem",
                actor="developer",
                summary_primary="Step 1 done.",
                summary_next="Step 2 left.",
                request_id="req-fixed-1",
            )
            self.assertTrue(replayed["replayed"])
            self.assertEqual(replayed["turn"]["seq"], 1)
            self.assertEqual(replayed["room"]["turn_count"], 1)

            with self.assertRaises(RemoteAPIError) as mismatch:
                client.send_turn(
                    room_id="idem",
                    actor="developer",
                    summary_primary="Different text under same request_id.",
                    summary_next="Step 2 left.",
                    request_id="req-fixed-1",
                )
            self.assertEqual(mismatch.exception.status, 409)
            self.assertEqual(mismatch.exception.code, "idempotency_key_mismatch")

    def test_existing_legacy_sqlite_file_accepts_new_rooms_table_cleanly(self) -> None:
        with tempfile.TemporaryDirectory() as tmp_str:
            db_path = Path(tmp_str) / "xreview.db"
            conn = sqlite3.connect(str(db_path))
            conn.execute("CREATE TABLE sessions (session_id TEXT PRIMARY KEY, title TEXT NOT NULL)")
            conn.execute("INSERT INTO sessions VALUES ('old-1', 'Legacy session')")
            conn.commit()
            conn.close()

            harness = SwappableServerHarness(db_path)
            room = harness.client(harness.admin_token).create_room(
                title="Coexists with legacy tables",
                developer_client="Antigravity",
            )
            self.assertEqual(room["ball"], "developer")


if __name__ == "__main__":
    unittest.main()
