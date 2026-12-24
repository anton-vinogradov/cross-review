"""Tests for SSE historical snapshots, timeout enforcement, socket cleanup, idle DB quietness, and CLI recovery."""

from __future__ import annotations

import io
import json
import os
from pathlib import Path
import socket
import subprocess
import tempfile
import threading
import time
from typing import Any
import unittest
from unittest.mock import patch

from tests.helpers import SwappableServerHarness
from xreview import cli
from xreview.client import ListenTimeoutError, NetworkTransportError, RemoteAPIError
from xreview.server import _is_peer_disconnected


class SseAndCliTest(unittest.TestCase):
    def test_room_sse_stream_pushes_turn_immediately_to_waiting_listener(self) -> None:
        with tempfile.TemporaryDirectory() as tmp_str:
            harness = SwappableServerHarness(Path(tmp_str) / "xreview.db")
            self.addCleanup(harness.close)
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
            time.sleep(0.06)

            client.send_turn(
                room_id="sse-live",
                actor="developer",
                expected_turn_seq=0,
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

    def test_sse_reconnect_replays_exact_historical_snapshots_for_each_event(self) -> None:
        """Scenario 4: Last-Event-ID replay must return each event's point-in-time turn and ball, not the latest state."""
        with tempfile.TemporaryDirectory() as tmp_str:
            harness = SwappableServerHarness(Path(tmp_str) / "xreview.db")
            self.addCleanup(harness.close)
            client = harness.client(harness.admin_token)
            created = client.create_room(
                title="SSE replay",
                developer_client="Antigravity",
                room_id="replay",
            )
            seq_after_create = created["event_seq"]

            client.join_room("replay", client_name="Codex")
            client.send_turn(
                room_id="replay",
                actor="developer",
                expected_turn_seq=0,
                summary_primary="Request A",
                summary_next="Wait for review.",
                details="Details A",
            )
            client.send_turn(
                room_id="replay",
                actor="reviewer",
                expected_turn_seq=1,
                summary_primary="Fix A",
                summary_next="Resend B.",
                details="Details Fix A",
            )

            # 1. Per-room SSE stream replay
            with client.stream_events(
                room_id="replay",
                after_seq=seq_after_create,
                max_events=3,
                read_timeout=3.0,
            ) as room_events:
                room_frames = list(room_events)

            self.assertEqual(
                [ev.data["event_type"] for ev in room_frames],
                ["reviewer_joined", "turn_review", "turn_return"],
            )
            # Event 1 after create: join
            self.assertEqual(room_frames[0].data["room"]["reviewer_client"], "Codex")
            self.assertEqual(room_frames[0].data["room"]["turn_count"], 0)
            self.assertEqual(room_frames[0].data["room"]["ball"], "developer")
            # Event 2 after create: turn_review (Request A)
            self.assertEqual(room_frames[1].data["room"]["turn_count"], 1)
            self.assertEqual(room_frames[1].data["room"]["ball"], "reviewer")
            self.assertEqual(room_frames[1].data["room"]["latest_turn"]["summary_primary"], "Request A")
            self.assertEqual(room_frames[1].data["room"]["latest_turn"]["details"], "Details A")
            self.assertEqual(len(room_frames[1].data["room"]["turns"]), 1)
            # Event 3 after create: turn_return (Fix A)
            self.assertEqual(room_frames[2].data["room"]["turn_count"], 2)
            self.assertEqual(room_frames[2].data["room"]["ball"], "developer")
            self.assertEqual(room_frames[2].data["room"]["latest_turn"]["summary_primary"], "Fix A")
            self.assertEqual(len(room_frames[2].data["room"]["turns"]), 2)

            # 2. Global SSE stream replay
            with client.stream_events(
                after_seq=seq_after_create,
                max_events=3,
                read_timeout=3.0,
            ) as global_events:
                global_frames = list(global_events)

            self.assertEqual(global_frames[1].data["room"]["turn_count"], 1)
            self.assertEqual(global_frames[1].data["room"]["ball"], "reviewer")
            self.assertEqual(global_frames[1].data["room"]["latest_turn"]["summary_primary"], "Request A")
            self.assertEqual(global_frames[2].data["room"]["turn_count"], 2)
            self.assertEqual(global_frames[2].data["room"]["ball"], "developer")
            self.assertEqual(global_frames[2].data["room"]["latest_turn"]["summary_primary"], "Fix A")

    def test_full_cycle_a_remarks_b_late_reply_pause_reconnect_and_done(self) -> None:
        """Integrated E2E cycle: A -> remarks -> pause/resume -> B -> late reply to A rejected -> verify B -> done."""
        with tempfile.TemporaryDirectory() as tmp_str:
            harness = SwappableServerHarness(Path(tmp_str) / "xreview.db")
            self.addCleanup(harness.close)
            client = harness.client(harness.admin_token)

            created = client.create_room(title="Full cycle", developer_client="Antigravity", room_id="cycle")
            anchor_event_seq = created["event_seq"]
            client.join_room("cycle", client_name="Codex")

            # 1. Author sends A (seq=1)
            client.send_turn(
                room_id="cycle",
                actor="author",
                expected_turn_seq=0,
                summary_primary="Version A",
                summary_next="Review A",
            )
            # 2. Reviewer returns remarks on A (seq=2)
            client.send_turn(
                room_id="cycle",
                actor="reviewer",
                expected_turn_seq=1,
                action="return",
                summary_primary="Remarks on A",
                summary_next="Send version B",
            )
            # 3. Author pauses for human in author chat (seq=3), then resumes with B (seq=4)
            client.send_turn(
                room_id="cycle",
                actor="author",
                expected_turn_seq=2,
                action="ask_operator",
                summary_primary="Clarifying trade-off with human",
                summary_next="Waiting in Antigravity chat",
            )
            client.send_turn(
                room_id="cycle",
                actor="author",
                expected_turn_seq=3,
                action="review",
                summary_primary="Version B after human answer",
                summary_next="Final check of B",
            )

            # 4. Stale reviewer attempting to accept A (expected_turn_seq=1) is rejected with 409!
            with self.assertRaises(RemoteAPIError) as late_err:
                client.send_turn(
                    room_id="cycle",
                    actor="reviewer",
                    expected_turn_seq=1,
                    action="done",
                    summary_primary="Late accept of A",
                    summary_next="Done",
                )
            self.assertEqual(late_err.exception.status, 409)
            self.assertEqual(late_err.exception.code, "turn_seq_mismatch")

            # 5. Reconnecting SSE consumer from anchor_event_seq sees every step in exact order.
            with client.stream_events(
                room_id="cycle",
                after_seq=anchor_event_seq,
                max_events=5,
                read_timeout=3.0,
            ) as stream:
                replayed = list(stream)
            self.assertEqual(
                [ev.data["event_type"] for ev in replayed],
                ["reviewer_joined", "turn_review", "turn_return", "turn_ask_operator", "turn_review"],
            )
            self.assertEqual(replayed[-1].data["room"]["latest_turn"]["summary_primary"], "Version B after human answer")

            # 6. Active reviewer verifies B (expected_turn_seq=4) and closes the room.
            closed = client.send_turn(
                room_id="cycle",
                actor="reviewer",
                expected_turn_seq=4,
                action="done",
                summary_primary="Verified version B.",
                summary_next="No findings remain.",
            )
            self.assertEqual(closed["room"]["ball"], "done")
            self.assertEqual(closed["turn"]["seq"], 5)

    def test_overall_timeout_bounds_keepalive_stream_and_zero_timeout_never_fakes_ball_ready(self) -> None:
        """Scenario 9: `--timeout` limits total wait across keepalive comments and returns `listen_timeout`."""
        with tempfile.TemporaryDirectory() as tmp_str:
            tmp = Path(tmp_str)
            harness = SwappableServerHarness(tmp / "xreview.db", sse_keepalive_sec=0.05)
            self.addCleanup(harness.close)
            client = harness.client(harness.admin_token)
            client.create_room(title="Timeout check", developer_client="Antigravity", room_id="tmo")
            client.send_turn(
                room_id="tmo",
                actor="author",
                expected_turn_seq=0,
                summary_primary="Sent for review",
                summary_next="Wait",
            )

            # 0s timeout while ball=reviewer must raise ListenTimeoutError immediately.
            with self.assertRaises(ListenTimeoutError):
                client.listen_for_ball("tmo", role="author", overall_timeout_sec=0.0)

            # 0.2s timeout with keepalive every 0.05s must still time out promptly without hanging!
            t0 = time.monotonic()
            with self.assertRaises(ListenTimeoutError):
                client.listen_for_ball("tmo", role="author", overall_timeout_sec=0.2)
            elapsed = time.monotonic() - t0
            self.assertLess(elapsed, 0.55)

            # CLI listen --timeout 0 prints listen_timeout (not ball_ready!) and returns exit code 2.
            cfg_dir = tmp / "cfg"
            cfg_dir.mkdir()
            env = {"XREVIEW_CONFIG_DIR": str(cfg_dir), "XREVIEW_STATE_DIR": str(tmp / "state")}
            out = io.StringIO()
            with patch.dict(os.environ, env, clear=False), patch(
                "xreview.cli.ReviewClient", side_effect=lambda base_url="", token=None: client
            ), patch("sys.stdout", out):
                rc = cli.main(
                    ["listen", "--room", "http://192.0.2.1:8765/r/tmo", "--role", "author", "--timeout", "0"]
                )
            self.assertEqual(rc, 2)
            parsed = json.loads(out.getvalue())
            self.assertEqual(parsed["event"], "listen_timeout")
            self.assertEqual(parsed["ball"], "reviewer")

    def test_exiting_stream_events_closes_underlying_response_even_with_retained_iterator(self) -> None:
        """Scenario 10: retaining a reference to the SSE iterator after `with` must still close the socket."""
        client_sock, server_sock = socket.socketpair()
        try:
            def _fake_server() -> None:
                req_buf = b""
                while b"\r\n\r\n" not in req_buf:
                    chunk = server_sock.recv(4096)
                    if not chunk:
                        return
                    req_buf += chunk
                server_sock.sendall(
                    b"HTTP/1.1 200 OK\r\n"
                    b"Content-Type: text/event-stream; charset=utf-8\r\n"
                    b"Connection: close\r\n\r\n"
                    b"event: snapshot\nid: 1\ndata: {\"event_seq\":1,\"rooms\":[]}\n\n"
                )

            srv_thread = threading.Thread(target=_fake_server, daemon=True)
            srv_thread.start()

            import http.client as hc
            from xreview.client import ReviewClient, http_sse_opener

            class _PreconnectedHTTP(hc.HTTPConnection):
                def connect(self) -> None:
                    self.sock = client_sock

            retained_iter = None
            with patch("xreview.client.http.client.HTTPConnection", _PreconnectedHTTP):
                rc = ReviewClient(
                    base_url="http://127.0.0.1:8765",
                    sse_opener=http_sse_opener("http://127.0.0.1:8765"),
                )
                with rc.stream_events(read_timeout=2.0) as events:
                    retained_iter = events
                    first = next(events)
                    self.assertEqual(first.event, "snapshot")

            srv_thread.join(timeout=2.0)
            self.assertIsNotNone(retained_iter)
            self.assertEqual(client_sock.fileno(), -1)
            self.assertTrue(_is_peer_disconnected(server_sock))
        finally:
            for s in (client_sock, server_sock):
                try:
                    s.close()
                except OSError:
                    pass

    def test_idle_wait_for_events_does_not_poll_sqlite_repeatedly(self) -> None:
        """Scenario 11: an idle SSE wait checks socket state without reopening/querying SQLite on every tick."""
        with tempfile.TemporaryDirectory() as tmp_str:
            harness = SwappableServerHarness(Path(tmp_str) / "xreview.db")
            self.addCleanup(harness.close)
            store = harness.store
            store.create_room({"title": "Quiet idle", "room_id": "quiet"})
            seq = store.current_event_seq()

            connect_calls = 0
            orig_connect = store._connect

            def _counted_connect() -> Any:
                nonlocal connect_calls
                connect_calls += 1
                return orig_connect()

            with patch.object(store, "_connect", side_effect=_counted_connect):
                res = store.wait_for_events(after_seq=seq, timeout_sec=1.15)

            self.assertEqual(res, [])
            self.assertEqual(connect_calls, 1)

            # Separate store instance writing to the same DB file is detected via WAL stat signature.
            second_process_store = type(store)(Path(tmp_str) / "xreview.db")
            try:
                def _external_write() -> None:
                    time.sleep(0.12)
                    second_process_store.add_turn(
                        "quiet",
                        {
                            "actor": "author",
                            "expected_turn_seq": 0,
                            "summary_primary": "From second process",
                            "summary_next": "Check",
                        },
                    )

                writer = threading.Thread(target=_external_write, daemon=True)
                writer.start()
                found = store.wait_for_events(after_seq=seq, timeout_sec=2.0)
                writer.join(timeout=2.0)
                self.assertEqual(len(found), 1)
                self.assertEqual(found[0]["room"]["latest_turn"]["summary_primary"], "From second process")
            finally:
                second_process_store.close()

    def test_cli_retries_interrupted_start_and_send_without_duplicates_and_emits_ready_reply(self) -> None:
        """Scenarios 3 & 7: repeating `start` or `send --listen` after lost response reuses persisted request_id."""
        with tempfile.TemporaryDirectory() as tmp_str:
            tmp = Path(tmp_str)
            cfg_dir = tmp / "cfg"
            state_dir = tmp / "state"
            cfg_dir.mkdir()
            state_dir.mkdir()
            harness = SwappableServerHarness(tmp / "xreview.db")
            self.addCleanup(harness.close)
            real_client = harness.client()

            drop_once = {"start": True, "send": True}

            class _FlakyClientProxy:
                def __init__(self, base_url: str = "", token: str | None = None) -> None:
                    self._inner = real_client

                def create_room(self, **kwargs: Any) -> dict[str, Any]:
                    room = self._inner.create_room(**kwargs)
                    if drop_once["start"]:
                        drop_once["start"] = False
                        raise NetworkTransportError("simulated connection reset after server commit")
                    return room

                def send_turn(self, **kwargs: Any) -> dict[str, Any]:
                    res = self._inner.send_turn(**kwargs)
                    if drop_once["send"]:
                        drop_once["send"] = False
                        raise NetworkTransportError("simulated connection reset after turn commit")
                    return res

                def __getattr__(self, name: str) -> Any:
                    return getattr(self._inner, name)

            env = {
                "XREVIEW_CONFIG_DIR": str(cfg_dir),
                "XREVIEW_STATE_DIR": str(state_dir),
                "XREVIEW_SERVER": "http://192.0.2.77:8765",
            }
            with patch.dict(os.environ, env, clear=False), patch(
                "xreview.cli.ReviewClient", _FlakyClientProxy
            ):
                # 1. Interrupted `start`, then exact rerun -> only ONE room exists on server!
                with self.assertRaises(NetworkTransportError):
                    cli.main(["start", "--title", "Retry start", "--client", "Antigravity"])

                out_start = io.StringIO()
                with patch("sys.stdout", out_start):
                    rc = cli.main(["start", "--title", "Retry start", "--client", "Antigravity"])
                self.assertEqual(rc, 0)
                self.assertEqual(len(real_client.list_rooms()), 1)
                started = json.loads(out_start.getvalue())
                room_id = started["room_id"]
                room_url = started["room_url"]

                # 2. Interrupted `send` of Turn A (committed on server, response lost).
                send_argv = [
                    "send",
                    "--room",
                    room_url,
                    "--role",
                    "author",
                    "--summary",
                    "Draft A",
                    "--next",
                    "Review A",
                    "--details",
                    "Body A",
                    "--listen",
                ]
                with self.assertRaises(NetworkTransportError):
                    cli.main(send_argv)

                # Meanwhile reviewer reads Turn A and returns remarks (seq=2, ball -> developer)!
                real_client.join_room(room_id, client_name="Codex")
                real_client.send_turn(
                    room_id=room_id,
                    actor="reviewer",
                    expected_turn_seq=1,
                    action="return",
                    summary_primary="Remarks on A",
                    summary_next="Fix A",
                    details="Detailed remark on A",
                )

                # Author reruns the EXACT same `send --listen` command without `--request-id`!
                out_retry = io.StringIO()
                with patch("sys.stdout", out_retry):
                    rc = cli.main(send_argv)
                self.assertEqual(rc, 0)

                # No duplicate 3rd turn was created, AND output includes `ball_ready` with Reviewer's reply!
                final_room = real_client.get_room(room_id)
                self.assertEqual(final_room["turn_count"], 2)
                raw_output = out_retry.getvalue()
                first_line, rest = raw_output.split("\n", 1)
                sent_ev = json.loads(first_line)
                ready_ev = json.loads(rest)
                self.assertTrue(sent_ev["replayed"])
                self.assertEqual(ready_ev["event"], "ball_ready")
                self.assertEqual(ready_ev["room"]["turn_count"], 2)
                self.assertEqual(ready_ev["room"]["latest_turn"]["details"], "Detailed remark on A")

    def test_sse_replay_preserves_point_in_time_operator_messages(self) -> None:
        with tempfile.TemporaryDirectory() as tmp_str:
            harness = SwappableServerHarness(Path(tmp_str) / "xreview.db")
            self.addCleanup(harness.close)
            client = harness.client(harness.admin_token)
            created = client.create_room(title="Op SSE replay", developer_client="Antigravity", room_id="op-sse")
            seq0 = created["event_seq"]

            client.send_turn(
                room_id="op-sse",
                actor="author",
                expected_turn_seq=0,
                summary_primary="Turn 1",
                summary_next="Wait",
            )
            client.send_operator_message(room_id="op-sse", text="Note after turn 1")
            client.send_turn(
                room_id="op-sse",
                actor="reviewer",
                expected_turn_seq=1,
                action="return",
                summary_primary="Turn 2",
                summary_next="Address note",
            )
            client.send_operator_message(room_id="op-sse", text="Note after turn 2")

            with client.stream_events(
                room_id="op-sse",
                after_seq=seq0,
                max_events=4,
                read_timeout=3.0,
            ) as stream:
                frames = list(stream)

            self.assertEqual(
                [f.data["event_type"] for f in frames],
                ["turn_review", "operator_message", "turn_return", "operator_message"],
            )
            self.assertEqual([m["text"] for m in frames[0].data["room"]["operator_messages"]], [])
            self.assertEqual(
                [m["text"] for m in frames[1].data["room"]["operator_messages"]],
                ["Note after turn 1"],
            )
            self.assertEqual(
                [m["text"] for m in frames[2].data["room"]["operator_messages"]],
                ["Note after turn 1"],
            )
            self.assertEqual(
                [m["text"] for m in frames[3].data["room"]["operator_messages"]],
                ["Note after turn 1", "Note after turn 2"],
            )

    def test_bin_xreview_executable_and_payload_file_workflow_with_unread_operator_guard(self) -> None:
        repo_root = Path(__file__).resolve().parent.parent
        bin_path = repo_root / "bin" / "xreview"
        self.assertTrue(os.access(bin_path, os.X_OK), "bin/xreview must be executable")

        help_proc = subprocess.run(
            [str(bin_path), "send", "--help"],
            capture_output=True,
            text=True,
            check=True,
        )
        self.assertIn("--payload-file", help_proc.stdout)

        with tempfile.TemporaryDirectory() as tmp_str:
            tmp = Path(tmp_str)
            cfg_dir = tmp / "cfg"
            state_dir = tmp / "state"
            cfg_dir.mkdir()
            state_dir.mkdir()
            harness = SwappableServerHarness(tmp / "xreview.db")
            self.addCleanup(harness.close)
            real_client = harness.client()

            env = {
                "XREVIEW_CONFIG_DIR": str(cfg_dir),
                "XREVIEW_STATE_DIR": str(state_dir),
                "XREVIEW_SERVER": "http://192.0.2.88:8765",
            }
            with patch.dict(os.environ, env, clear=False), patch(
                "xreview.cli.ReviewClient", side_effect=lambda base_url="", token=None: real_client
            ):
                start_pf = tmp / "start.json"
                start_pf.write_text(
                    json.dumps({"title": "Автономное ревью (без промптов)", "client": "Antigravity"}),
                    encoding="utf-8",
                )
                out_start = io.StringIO()
                with patch("sys.stdout", out_start):
                    self.assertEqual(cli.main(["start", "--payload-file", str(start_pf)]), 0)
                started = json.loads(out_start.getvalue())
                room_id = started["room_id"]
                room_url = started["room_url"]

                send1_pf = tmp / "send1.json"
                send1_pf.write_text(
                    json.dumps(
                        {
                            "room": room_url,
                            "role": "author",
                            "summary": "Подготовил бинарник bin/xreview (35 тестов).",
                            "next": "Проверка со стороны Codex.",
                            "details": "Подробности в JSON без heredoc и кавычек.",
                        }
                    ),
                    encoding="utf-8",
                )
                out_send1 = io.StringIO()
                with patch("sys.stdout", out_send1):
                    self.assertEqual(cli.main(["send", "--payload-file", str(send1_pf)]), 0)

                # Reviewer joins and observes turn_count=1, last_operator_msg_id=0.
                join_pf = tmp / "join.json"
                join_pf.write_text(
                    json.dumps({"room": room_url, "client": "Codex", "role": "reviewer"}),
                    encoding="utf-8",
                )
                with patch("sys.stdout", io.StringIO()):
                    self.assertEqual(cli.main(["join", "--payload-file", str(join_pf)]), 0)

                # Operator posts a shared message while Reviewer is working.
                msg_pf = tmp / "msg.json"
                msg_pf.write_text(
                    json.dumps({"room": room_url, "text": "Проверьте также сохранение черновика в UI."}),
                    encoding="utf-8",
                )
                with patch("sys.stdout", io.StringIO()):
                    self.assertEqual(cli.main(["message", "--payload-file", str(msg_pf)]), 0)

                # Read-only `status <room_url>` (without --role) on the same machine must NOT mark message read for reviewer!
                with patch("sys.stdout", io.StringIO()):
                    self.assertEqual(cli.main(["status", room_url]), 0)

                done_pf = tmp / "done.json"
                done_pf.write_text(
                    json.dumps(
                        {
                            "room": room_url,
                            "role": "reviewer",
                            "action": "done",
                            "summary": "Замечаний нет.",
                            "next": "Закрыто.",
                        }
                    ),
                    encoding="utf-8",
                )
                with self.assertRaises(RemoteAPIError) as blocked_done:
                    cli.main(["send", "--payload-file", str(done_pf)])
                self.assertEqual(blocked_done.exception.status, 409)
                self.assertEqual(blocked_done.exception.code, "unread_operator_message")

                # Reviewer reads `status <room_url> --role reviewer`, advancing reviewer's observed_operator_msg_id to 1.
                out_status = io.StringIO()
                with patch("sys.stdout", out_status):
                    self.assertEqual(cli.main(["status", room_url, "--role", "reviewer"]), 0)
                status_data = json.loads(out_status.getvalue())
                self.assertEqual(len(status_data["room"]["operator_messages"]), 1)

                out_done = io.StringIO()
                with patch("sys.stdout", out_done):
                    self.assertEqual(cli.main(["send", "--payload-file", str(done_pf)]), 0)
                done_ev = json.loads(out_done.getvalue())
                self.assertEqual(done_ev["ball"], "done")


if __name__ == "__main__":
    unittest.main()
