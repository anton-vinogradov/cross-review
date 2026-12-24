"""Tests for live Server-Sent Events (SSE) push delivery, Last-Event-ID replay, and CLI workflows."""

from __future__ import annotations

import io
import json
import os
from pathlib import Path
import tempfile
import threading
import time
from typing import Any
import unittest
from unittest.mock import patch

from tests.helpers import SwappableServerHarness
from xreview import cli


class SseAndCliTest(unittest.TestCase):
    def test_room_sse_stream_pushes_turn_immediately_to_waiting_listener(self) -> None:
        with tempfile.TemporaryDirectory() as tmp_str:
            harness = SwappableServerHarness(Path(tmp_str) / "xreview.db")
            try:
                client = harness.client(harness.admin_token)
                client.create_room(
                    title="Live SSE wakeup",
                    developer_client="Antigravity",
                    room_id="sse-live",
                )
                client.join_room("sse-live", client_name="Codex")

                received: dict[str, Any] = {}
                started = threading.Event()

                def _listen_reviewer() -> None:
                    started.set()
                    received["room"] = client.listen_for_ball(
                        "sse-live",
                        role="reviewer",
                        overall_timeout_sec=5.0,
                    )

                listener = threading.Thread(target=_listen_reviewer, daemon=True)
                listener.start()
                self.assertTrue(started.wait(timeout=2.0))
                time.sleep(0.08)

                client.send_turn(
                    room_id="sse-live",
                    actor="developer",
                    summary_primary="Prepared stage 1.",
                    summary_next="Stage 2 after review.",
                    details="Please inspect xreview/server.py.",
                )

                listener.join(timeout=3.0)
                self.assertFalse(listener.is_alive())
                self.assertEqual(received["room"]["ball"], "reviewer")
                self.assertEqual(received["room"]["turn_count"], 1)
                self.assertEqual(
                    received["room"]["latest_turn"]["details"],
                    "Please inspect xreview/server.py.",
                )
            finally:
                harness.close()

    def test_sse_reconnect_with_last_event_id_replays_missed_turns_in_order(self) -> None:
        with tempfile.TemporaryDirectory() as tmp_str:
            harness = SwappableServerHarness(Path(tmp_str) / "xreview.db")
            try:
                client = harness.client(harness.admin_token)
                created = client.create_room(
                    title="SSE replay",
                    developer_client="Antigravity",
                    room_id="replay",
                )
                seq_after_create = created["event_seq"]

                client.send_turn(
                    room_id="replay",
                    actor="developer",
                    summary_primary="Turn 1.",
                    summary_next="Wait for review.",
                )
                client.send_turn(
                    room_id="replay",
                    actor="reviewer",
                    client_name="Codex",
                    summary_primary="Turn 2.",
                    summary_next="Fix and resend.",
                )

                with client.stream_events(
                    room_id="replay",
                    after_seq=seq_after_create,
                    max_events=2,
                    read_timeout=3.0,
                ) as events:
                    collected = list(events)

                self.assertEqual([ev.event for ev in collected], ["room_update", "room_update"])
                self.assertGreater(collected[1].event_id or 0, collected[0].event_id or 0)
                self.assertEqual(collected[-1].data["room"]["turn_count"], 2)
                self.assertEqual(collected[-1].data["room"]["ball"], "developer")
            finally:
                harness.close()

    def test_global_sse_stream_emits_snapshot_and_subsequent_room_update(self) -> None:
        with tempfile.TemporaryDirectory() as tmp_str:
            harness = SwappableServerHarness(Path(tmp_str) / "xreview.db")
            try:
                client = harness.client(harness.admin_token)
                client.create_room(
                    title="Dashboard stream",
                    developer_client="Antigravity",
                    room_id="dash-1",
                )

                frames: list[Any] = []
                ready = threading.Event()

                def _consume_two() -> None:
                    with client.stream_events(max_events=2, read_timeout=4.0) as events:
                        for ev in events:
                            frames.append(ev)
                            if len(frames) == 1:
                                ready.set()

                reader = threading.Thread(target=_consume_two, daemon=True)
                reader.start()
                self.assertTrue(ready.wait(timeout=2.0))

                client.join_room("dash-1", client_name="Codex")
                reader.join(timeout=3.0)
                self.assertFalse(reader.is_alive())
                self.assertEqual(frames[0].event, "snapshot")
                self.assertEqual(len(frames[0].data["rooms"]), 1)
                self.assertEqual(frames[1].event, "room_update")
                self.assertEqual(frames[1].data["room"]["reviewer_client"], "Codex")
            finally:
                harness.close()

    def test_cli_parse_room_target_extracts_server_and_room_id_from_link(self) -> None:
        server, rid = cli.parse_room_target("http://192.0.2.25:8765/r/ws-mig")
        self.assertEqual(server, "http://192.0.2.25:8765")
        self.assertEqual(rid, "ws-mig")

    def test_cli_start_join_send_and_status_end_to_end_via_room_url(self) -> None:
        with tempfile.TemporaryDirectory() as tmp_str:
            tmp = Path(tmp_str)
            cfg_dir = tmp / "cfg"
            cfg_dir.mkdir()
            harness = SwappableServerHarness(tmp / "xreview.db", admin_token="tok-xyz")
            self.addCleanup(harness.close)
            (cfg_dir / "admin.token").write_text("tok-xyz\n", encoding="utf-8")

            def _make_client(base_url: str = "http://127.0.0.1:8765", token: str | None = None) -> Any:
                return harness.client(token)

            env = {
                "XREVIEW_CONFIG_DIR": str(cfg_dir),
                "XREVIEW_SERVER": "http://192.0.2.77:8765",
            }
            with patch.dict(os.environ, env, clear=False), patch(
                "xreview.cli.ReviewClient", side_effect=_make_client
            ):
                out_start = io.StringIO()
                with patch("sys.stdout", out_start):
                    rc = cli.main(["start", "--title", "CLI E2E", "--client", "Antigravity"])
                self.assertEqual(rc, 0)
                started = json.loads(out_start.getvalue())
                room_url = started["room_url"]
                self.assertTrue(room_url.startswith("http://192.0.2.77:8765/r/"))

                out_send = io.StringIO()
                with patch("sys.stdout", out_send), patch(
                    "sys.stdin", io.StringIO("Technical note for reviewer\n")
                ):
                    rc = cli.main(
                        [
                            "send",
                            "--room",
                            room_url,
                            "--role",
                            "author",
                            "--summary",
                            "Reviewed ticket conclusions and drafted findings.",
                            "--next",
                            "Confirm conclusions with reviewer.",
                            "--stdin",
                        ]
                    )
                self.assertEqual(rc, 0)
                sent = json.loads(out_send.getvalue())
                self.assertEqual(sent["ball"], "reviewer")

                out_join = io.StringIO()
                with patch("sys.stdout", out_join):
                    rc = cli.main(["join", room_url, "--client", "Codex", "--listen"])
                self.assertEqual(rc, 0)
                joined = json.loads(out_join.getvalue())
                self.assertEqual(joined["event"], "joined")
                self.assertEqual(joined["ball"], "reviewer")
                self.assertEqual(
                    joined["room"]["latest_turn"]["details"],
                    "Technical note for reviewer",
                )

                out_rev_send = io.StringIO()
                with patch("sys.stdout", out_rev_send):
                    rc = cli.main(
                        [
                            "send",
                            "--room",
                            room_url,
                            "--role",
                            "reviewer",
                            "--summary",
                            "Checked both conclusions.",
                            "--next",
                            "Clarify second race condition.",
                            "--details",
                            "Line 78 already holds lock.",
                        ]
                    )
                self.assertEqual(rc, 0)

                out_listen_author = io.StringIO()
                with patch("sys.stdout", out_listen_author):
                    rc = cli.main(
                        [
                            "listen",
                            "--room",
                            room_url,
                            "--role",
                            "author",
                            "--timeout",
                            "2.0",
                        ]
                    )
                self.assertEqual(rc, 0)
                woke = json.loads(out_listen_author.getvalue())
                self.assertEqual(woke["event"], "ball_ready")
                self.assertEqual(woke["room"]["ball"], "developer")

                out_status = io.StringIO()
                with patch("sys.stdout", out_status):
                    rc = cli.main(["status"])
                self.assertEqual(rc, 0)
                listed = json.loads(out_status.getvalue())
                self.assertEqual(len(listed["rooms"]), 1)


if __name__ == "__main__":
    unittest.main()
