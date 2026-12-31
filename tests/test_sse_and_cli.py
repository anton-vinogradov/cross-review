"""Tests for SSE historical snapshots, timeout enforcement, socket cleanup, idle DB quietness, and CLI recovery."""

from __future__ import annotations

from contextlib import redirect_stdout
import io
import json
import os
from pathlib import Path
import socket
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
                    "--expected-seq",
                    "0",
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
                            "expected_seq": 0,
                            "subtask": "Проверка бинарника bin/xreview и payload-file",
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

                # Reviewer joins without auto-claiming (`handed_off` / `waiting_pickup`), then confirms `progress`.
                join_pf = tmp / "join.json"
                join_pf.write_text(
                    json.dumps({"room": room_url, "client": "Codex", "role": "reviewer"}),
                    encoding="utf-8",
                )
                with patch("sys.stdout", io.StringIO()):
                    self.assertEqual(cli.main(["join", "--payload-file", str(join_pf)]), 0)
                self.assertEqual(real_client.get_room(room_id)["work_state"], "handed_off")
                self.assertEqual(real_client.get_room(room_id)["activity_state"], "waiting_pickup")

                prog_pf = tmp / "prog1.json"
                prog_pf.write_text(
                    json.dumps(
                        {
                            "room": room_url,
                            "role": "reviewer",
                            "expected_seq": 1,
                            "subtask": "Проверяю блокировку закрытия при непрочитанном сообщении",
                        }
                    ),
                    encoding="utf-8",
                )
                with patch("sys.stdout", io.StringIO()):
                    self.assertEqual(cli.main(["progress", "--payload-file", str(prog_pf)]), 0)
                self.assertEqual(real_client.get_room(room_id)["work_state"], "in_progress")
                self.assertEqual(real_client.get_room(room_id)["activity_state"], "working")

                # Operator posts a shared message while Reviewer is working.
                msg_pf = tmp / "msg.json"
                msg_pf.write_text(
                    json.dumps({"room": room_url, "text": "Проверьте также сохранение черновика в UI."}),
                    encoding="utf-8",
                )
                with patch("sys.stdout", io.StringIO()):
                    self.assertEqual(cli.main(["message", "--payload-file", str(msg_pf)]), 0)

                # Even `status <room_url> --role reviewer` by another chat without seen_operator_msg_id must NOT unblock done!
                with patch("sys.stdout", io.StringIO()):
                    self.assertEqual(cli.main(["status", room_url, "--role", "reviewer"]), 0)

                done_unread_pf = tmp / "done_unread.json"
                done_unread_pf.write_text(
                    json.dumps(
                        {
                            "room": room_url,
                            "role": "reviewer",
                            "expected_seq": 1,
                            "action": "done",
                            "summary": "Замечаний нет.",
                            "next": "Закрыто.",
                        }
                    ),
                    encoding="utf-8",
                )
                with self.assertRaises(RemoteAPIError) as blocked_done:
                    cli.main(["send", "--payload-file", str(done_unread_pf)])
                self.assertEqual(blocked_done.exception.status, 409)
                self.assertEqual(blocked_done.exception.code, "unread_operator_message")

                # Reviewer reads `status <room_url>` and passes `seen_operator_msg_id: 1` from the read payload.
                out_status = io.StringIO()
                with patch("sys.stdout", out_status):
                    self.assertEqual(cli.main(["status", room_url]), 0)
                status_data = json.loads(out_status.getvalue())
                self.assertEqual(len(status_data["room"]["operator_messages"]), 1)
                seen_id = status_data["room"]["last_operator_msg_id"]

                done_read_pf = tmp / "done_read.json"
                done_read_pf.write_text(
                    json.dumps(
                        {
                            "room": room_url,
                            "role": "reviewer",
                            "expected_seq": 1,
                            "seen_operator_msg_id": seen_id,
                            "action": "done",
                            "summary": "Замечаний нет, черновик UI проверен.",
                            "next": "Закрыто.",
                        }
                    ),
                    encoding="utf-8",
                )
                out_done = io.StringIO()
                with patch("sys.stdout", out_done):
                    self.assertEqual(cli.main(["send", "--payload-file", str(done_read_pf)]), 0)
                done_ev = json.loads(out_done.getvalue())
                self.assertEqual(done_ev["ball"], "done")

    def test_two_chats_sharing_state_dir_cannot_close_unread_turn_or_skip_operator_message(self) -> None:
        """Finding 1 (P1): shared XREVIEW_STATE_DIR never lets stale Chat 2 inherit Chat 1's turn_seq or seen_operator_msg_id."""
        with tempfile.TemporaryDirectory() as tmp_str:
            tmp = Path(tmp_str)
            cfg_dir = tmp / "cfg"
            state_dir = tmp / "shared-state"
            cfg_dir.mkdir()
            state_dir.mkdir()
            harness = SwappableServerHarness(tmp / "xreview.db")
            self.addCleanup(harness.close)
            real_client = harness.client()

            real_client.create_room(title="Shared machine", developer_client="Antigravity", room_id="shared-1")
            real_client.send_turn(
                room_id="shared-1",
                actor="author",
                expected_turn_seq=0,
                summary_primary="Version A",
                summary_next="Review A",
            )
            room_url = "http://192.0.2.91:8765/r/shared-1"
            env = {
                "XREVIEW_CONFIG_DIR": str(cfg_dir),
                "XREVIEW_STATE_DIR": str(state_dir),
                "XREVIEW_SERVER": "http://192.0.2.91:8765",
            }

            with patch.dict(os.environ, env, clear=False), patch(
                "xreview.cli.ReviewClient", side_effect=lambda base_url="", token=None: real_client
            ), patch("sys.stdin", io.StringIO("")):
                # Chat 1 & Chat 2 both join and read Version A (seq=1) using their own session IDs (or without session).
                with patch("sys.stdout", io.StringIO()):
                    cli.main(["join", room_url, "--client", "Codex-1", "--session", "chat-1"])
                    cli.main(["join", room_url, "--client", "Codex-2", "--session", "chat-2"])

                # Chat 1 returns remarks on A (seq=2), Author sends Version B (seq=3), and Chat 1 reads B!
                with patch("sys.stdout", io.StringIO()):
                    cli.main(
                        [
                            "send",
                            "--room",
                            room_url,
                            "--role",
                            "reviewer",
                            "--session",
                            "chat-1",
                            "--action",
                            "return",
                            "--summary",
                            "Fix A",
                            "--next",
                            "Send B",
                        ]
                    )
                real_client.send_turn(
                    room_id="shared-1",
                    actor="author",
                    expected_turn_seq=2,
                    summary_primary="Version B",
                    summary_next="Review B",
                )
                with patch("sys.stdout", io.StringIO()):
                    cli.main(["status", room_url, "--role", "reviewer", "--session", "chat-1"])
                    cli.main(["status", room_url, "--role", "reviewer"])

                # Stale Chat 2 (without --expected-seq) uses its OWN session cursor (1) or fails without session — NEVER 3!
                with self.assertRaises(ValueError):
                    cli.main(
                        [
                            "send",
                            "--room",
                            room_url,
                            "--role",
                            "reviewer",
                            "--action",
                            "done",
                            "--summary",
                            "Stale close of A without session",
                            "--next",
                            "Done",
                        ]
                    )
                with self.assertRaises(RemoteAPIError) as stale_chat2:
                    cli.main(
                        [
                            "send",
                            "--room",
                            room_url,
                            "--role",
                            "reviewer",
                            "--session",
                            "chat-2",
                            "--action",
                            "done",
                            "--summary",
                            "Stale close of A from chat-2",
                            "--next",
                            "Done",
                        ]
                    )
                self.assertEqual(stale_chat2.exception.status, 409)
                self.assertEqual(stale_chat2.exception.code, "turn_seq_mismatch")
                self.assertEqual(real_client.get_room("shared-1")["ball"], "reviewer")

                # Now Operator posts a message at seq=3, and Chat 1 runs `status --role reviewer` (both with and without session).
                real_client.send_operator_message(room_id="shared-1", text="Do not close before checking C")
                with patch("sys.stdout", io.StringIO()):
                    cli.main(["status", room_url, "--role", "reviewer"])
                    cli.main(["status", room_url, "--role", "reviewer", "--session", "chat-1"])

                # Chat 2 (even passing --expected-seq 3) did NOT read the operator message -> MUST get 409 unread_operator_message!
                with self.assertRaises(RemoteAPIError) as unread_chat2:
                    cli.main(
                        [
                            "send",
                            "--room",
                            room_url,
                            "--role",
                            "reviewer",
                            "--expected-seq",
                            "3",
                            "--action",
                            "done",
                            "--summary",
                            "Closing B without reading operator msg",
                            "--next",
                            "Done",
                        ]
                    )
                self.assertEqual(unread_chat2.exception.status, 409)
                self.assertEqual(unread_chat2.exception.code, "unread_operator_message")
                self.assertEqual(real_client.get_room("shared-1")["ball"], "reviewer")

    def test_listen_for_ball_on_reconnect_returns_latest_turn_and_operator_notes_and_skips_stale_ball(self) -> None:
        """Finding 2 (P1): reconnecting with Last-Event-ID=1 must not return stale Turn A #1 or miss operator notes."""
        with tempfile.TemporaryDirectory() as tmp_str:
            harness = SwappableServerHarness(Path(tmp_str) / "xreview.db")
            self.addCleanup(harness.close)
            client = harness.client(harness.admin_token)

            created = client.create_room(title="Reconnect freshness", developer_client="Antigravity", room_id="rec-1")
            seq_empty = created["event_seq"]
            client.join_room("rec-1", client_name="Codex")

            # While listener was offline after seq_empty: A (#1) -> remarks (#2) -> B (#3) + Operator Note #1!
            client.send_turn(
                room_id="rec-1",
                actor="author",
                expected_turn_seq=0,
                summary_primary="Turn A",
                summary_next="Check A",
            )
            client.send_turn(
                room_id="rec-1",
                actor="reviewer",
                expected_turn_seq=1,
                action="return",
                summary_primary="Remarks on A",
                summary_next="Send B",
            )
            client.send_turn(
                room_id="rec-1",
                actor="author",
                expected_turn_seq=2,
                summary_primary="Turn B",
                summary_next="Check B",
            )
            client.send_operator_message(room_id="rec-1", text="Уточнение оператора после B")

            ready = client.listen_for_ball(
                "rec-1",
                role="reviewer",
                after_seq=seq_empty,
                overall_timeout_sec=2.0,
            )
            self.assertEqual(ready["turn_count"], 3)
            self.assertEqual(ready["latest_turn"]["summary_primary"], "Turn B")
            self.assertEqual(ready["last_operator_msg_id"], 1)
            self.assertEqual(ready["operator_messages"][0]["text"], "Уточнение оператора после B")
            self.assertEqual(ready["work_state"], "in_progress")

            # Now reviewer returns remarks (#4, ball -> developer). Reconnecting reviewer from seq_empty must NOT wake on historical A/B!
            client.send_turn(
                room_id="rec-1",
                actor="reviewer",
                expected_turn_seq=3,
                action="return",
                summary_primary="Remarks on B",
                summary_next="Send C",
            )
            with self.assertRaises(ListenTimeoutError) as not_reviewer_turn:
                client.listen_for_ball(
                    "rec-1",
                    role="reviewer",
                    after_seq=seq_empty,
                    overall_timeout_sec=0.15,
                )
            self.assertEqual(not_reviewer_turn.exception.room["ball"], "developer")

    def test_legacy_null_snapshot_events_emit_single_fresh_snapshot_reset(self) -> None:
        """Finding 4 (P2): pre-snapshot room_events rows with NULL snapshot_json trigger one fresh snapshot frame."""
        with tempfile.TemporaryDirectory() as tmp_str:
            db_path = Path(tmp_str) / "legacy.db"
            conn = sqlite3.connect(str(db_path))
            conn.executescript(
                """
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
                INSERT INTO rooms VALUES ('leg-1', 'Legacy SSE', 'Antigravity', 'Codex', 'developer', 2, 3, 10.0, 20.0, 20.0);
                INSERT INTO turns VALUES (1, 'leg-1', 1, 'developer', 'Antigravity', 'review', 'reviewer', 'A', 'N1', '', 'r1', 'h1', 10.0);
                INSERT INTO turns VALUES (2, 'leg-1', 2, 'reviewer', 'Codex', 'return', 'developer', 'Remarks', 'N2', '', 'r2', 'h2', 20.0);
                INSERT INTO room_events VALUES (1, 'leg-1', 'room_created', 10.0);
                INSERT INTO room_events VALUES (2, 'leg-1', 'turn_review', 15.0);
                INSERT INTO room_events VALUES (3, 'leg-1', 'turn_return', 20.0);
                """
            )
            conn.commit()
            conn.close()

            harness = SwappableServerHarness(db_path)
            self.addCleanup(harness.close)
            client = harness.client()
            client.send_turn(
                room_id="leg-1",
                actor="author",
                expected_turn_seq=2,
                summary_primary="B",
                summary_next="Check B",
            )

            with client.stream_events(room_id="leg-1", after_seq=1, max_events=1, read_timeout=2.0) as rs:
                r_frames = list(rs)
            self.assertEqual(len(r_frames), 1)
            self.assertEqual(r_frames[0].event, "snapshot")
            self.assertTrue(r_frames[0].data["history_reset"])
            self.assertEqual(r_frames[0].event_id, 4)
            self.assertEqual(r_frames[0].data["room"]["turn_count"], 3)

            with client.stream_events(after_seq=1, max_events=1, read_timeout=2.0) as gs:
                g_frames = list(gs)
            self.assertEqual(len(g_frames), 1)
            self.assertEqual(g_frames[0].event, "snapshot")
            self.assertTrue(g_frames[0].data["history_reset"])
            self.assertEqual(g_frames[0].event_id, 4)

    def test_interrupted_same_title_starts_and_broken_pipe_before_stdout_preserve_idempotency_and_cursors(self) -> None:
        """Finding 5 (P2): content-addressed pending journal + clear-after-flush prevent duplicates and premature cursor writes."""
        with tempfile.TemporaryDirectory() as tmp_str:
            tmp = Path(tmp_str)
            cfg_dir = tmp / "cfg"
            state_dir = tmp / "state"
            cfg_dir.mkdir()
            state_dir.mkdir()
            harness = SwappableServerHarness(tmp / "xreview.db")
            self.addCleanup(harness.close)
            real_client = harness.client()

            class _BrokenStdout:
                def write(self, _s: str) -> int:
                    raise BrokenPipeError("broken stdout pipe")

                def flush(self) -> None:
                    raise BrokenPipeError("broken stdout pipe")

            env = {
                "XREVIEW_CONFIG_DIR": str(cfg_dir),
                "XREVIEW_STATE_DIR": str(state_dir),
                "XREVIEW_SERVER": "http://192.0.2.95:8765",
            }
            with patch.dict(os.environ, env, clear=False), patch(
                "xreview.cli.ReviewClient", side_effect=lambda base_url="", token=None: real_client
            ), patch("sys.stdin", io.StringIO("")):
                # 1. Start A commits on server, then BrokenPipeError before stdout!
                with patch("sys.stdout", _BrokenStdout()):
                    with self.assertRaises(BrokenPipeError):
                        cli.main(["start", "--title", "Same Title", "--subtask", "Task A"])

                # 2. Start B with the EXACT SAME title runs meanwhile and succeeds!
                out_b = io.StringIO()
                with patch("sys.stdout", out_b):
                    cli.main(["start", "--title", "Same Title", "--subtask", "Task B"])

                # 3. Retry original Start A -> reuses A's content-addressed request_id; total rooms MUST be 2, not 3!
                out_a = io.StringIO()
                with patch("sys.stdout", out_a):
                    cli.main(["start", "--title", "Same Title", "--subtask", "Task A"])
                self.assertEqual(len(real_client.list_rooms()), 2)
                room_a_url = json.loads(out_a.getvalue())["room_url"]
                room_a_id = json.loads(out_a.getvalue())["room_id"]

                # 4. `send --expected-seq 0` commits on server, then BrokenPipeError before stdout -> retry replays turn_sent!
                send_cmd = [
                    "send",
                    "--room",
                    room_a_url,
                    "--role",
                    "author",
                    "--expected-seq",
                    "0",
                    "--summary",
                    "Step 1",
                    "--next",
                    "Review",
                ]
                with patch("sys.stdout", _BrokenStdout()):
                    with self.assertRaises(BrokenPipeError):
                        cli.main(send_cmd)

                out_send_retry = io.StringIO()
                with patch("sys.stdout", out_send_retry):
                    self.assertEqual(cli.main(send_cmd), 0)
                self.assertTrue(json.loads(out_send_retry.getvalue())["replayed"])
                self.assertEqual(real_client.get_room(room_a_id)["turn_count"], 1)

                # 5. `status --role reviewer --session rev-s` with BrokenPipeError before stdout must NOT mark operator msg read!
                real_client.send_operator_message(room_id=room_a_id, text="Must actually print before marking read")
                with patch("sys.stdout", _BrokenStdout()):
                    with self.assertRaises(BrokenPipeError):
                        cli.main(["status", room_a_url, "--role", "reviewer", "--session", "rev-s"])

                self.assertEqual(
                    cli.load_observed_operator_msg_id(
                        "http://192.0.2.95:8765", room_a_id, "reviewer", cfg_dir, session_id="rev-s"
                    ),
                    0,
                )

    def test_slow_fragmented_sse_line_respects_overall_timeout(self) -> None:
        """Finding 7 (P2): a single long SSE data line dripped in 25ms fragments must abort promptly at 0.1s timeout."""
        client_sock, server_sock = socket.socketpair()
        stop_drip = threading.Event()
        try:
            def _slow_drip_server() -> None:
                try:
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
                        b"data: "
                    )
                    for _ in range(20):
                        if stop_drip.wait(timeout=0.025):
                            return
                        server_sock.sendall(b"x" * 512)
                    server_sock.sendall(b"\n\n")
                except OSError:
                    pass

            srv_thread = threading.Thread(target=_slow_drip_server, daemon=True)
            srv_thread.start()

            import http.client as hc
            from xreview.client import ReviewClient, http_sse_opener

            class _PreconnectedHTTP(hc.HTTPConnection):
                def connect(self) -> None:
                    self.sock = client_sock

            with patch("xreview.client.http.client.HTTPConnection", _PreconnectedHTTP):
                rc = ReviewClient(
                    base_url="http://127.0.0.1:8765",
                    sse_opener=http_sse_opener("http://127.0.0.1:8765"),
                )
                t0 = time.monotonic()
                with self.assertRaises(ListenTimeoutError):
                    rc.listen_for_ball("any-room", role="author", overall_timeout_sec=0.1)
                elapsed = time.monotonic() - t0

            stop_drip.set()
            srv_thread.join(timeout=1.0)
            self.assertLess(elapsed, 0.28)
        finally:
            stop_drip.set()
            for s in (client_sock, server_sock):
                try:
                    s.close()
                except OSError:
                    pass

    def test_listen_recovers_turn_without_new_events_when_get_or_claim_drops_after_sse_frame(self) -> None:
        """Turn 6 P1 #1: transient failure of GET /rooms/<id> or POST /progress after SSE event must not skip the turn."""
        for fail_mode in ("get", "progress"):
            with self.subTest(fail_mode=fail_mode), tempfile.TemporaryDirectory() as tmp_str:
                harness = SwappableServerHarness(Path(tmp_str) / "xreview.db")
                self.addCleanup(harness.close)
                writer = harness.client(harness.admin_token)
                listener_client = harness.client(harness.admin_token)

                writer.create_room(title="Drop between SSE and GET/POST", developer_client="Antigravity", room_id="drop-1")
                writer.join_room("drop-1", client_name="Codex")

                fail_once = {"armed": True}
                orig_get = listener_client.get_room
                orig_prog = listener_client.update_progress

                def _flaky_get(room_id: str, timeout: float = 30.0) -> dict[str, Any]:
                    if fail_mode == "get" and fail_once["armed"]:
                        fail_once["armed"] = False
                        raise NetworkTransportError("simulated GET drop right after SSE frame")
                    return orig_get(room_id, timeout=timeout)

                def _flaky_prog(*args: Any, **kwargs: Any) -> dict[str, Any]:
                    if fail_mode == "progress" and fail_once["armed"]:
                        fail_once["armed"] = False
                        raise NetworkTransportError("simulated POST /progress drop before write")
                    return orig_prog(*args, **kwargs)

                got: dict[str, Any] = {}
                started = threading.Event()

                def _run_listener() -> None:
                    started.set()
                    with patch.object(listener_client, "get_room", side_effect=_flaky_get), patch.object(
                        listener_client, "update_progress", side_effect=_flaky_prog
                    ):
                        got["room"] = listener_client.listen_for_ball(
                            "drop-1",
                            role="reviewer",
                            overall_timeout_sec=2.0,
                            reconnect_delay_sec=0.04,
                        )

                th = threading.Thread(target=_run_listener, daemon=True)
                th.start()
                self.assertTrue(started.wait(timeout=1.0))
                time.sleep(0.05)

                # Send Turn A once — NO further events are ever emitted!
                writer.send_turn(
                    room_id="drop-1",
                    actor="author",
                    expected_turn_seq=0,
                    summary_primary="Turn A",
                    summary_next="Review A",
                )

                th.join(timeout=2.5)
                self.assertFalse(th.is_alive(), f"listener hung after {fail_mode} failure")
                self.assertFalse(fail_once["armed"])
                self.assertEqual(got["room"]["turn_count"], 1)
                self.assertEqual(got["room"]["work_state"], "in_progress")

    def test_replayed_send_receipt_never_marks_unread_newer_turn_in_session_cursor(self) -> None:
        """Turn 6 P1 #2: replaying turn_sent #2 when room is already at Turn B #3 must not write 3 into session cursor."""
        class _BrokenOnSecondWrite:
            def __init__(self) -> None:
                self.lines = 0

            def write(self, s: str) -> int:
                if "\n" in s:
                    self.lines += 1
                if self.lines > 1 or "ball_ready" in s:
                    raise BrokenPipeError("broken stdout before ball_ready")
                return len(s)

            def flush(self) -> None:
                pass

        for with_listen in (False, True):
            with self.subTest(with_listen=with_listen), tempfile.TemporaryDirectory() as tmp_str:
                tmp = Path(tmp_str)
                cfg_dir = tmp / "cfg"
                state_dir = tmp / "state"
                cfg_dir.mkdir()
                state_dir.mkdir()
                harness = SwappableServerHarness(tmp / "xreview.db")
                self.addCleanup(harness.close)
                real_client = harness.client()

                real_client.create_room(title="Replay cursor guard", developer_client="Antigravity", room_id="rcg")
                real_client.send_turn(
                    room_id="rcg",
                    actor="author",
                    expected_turn_seq=0,
                    summary_primary="Version A",
                    summary_next="Review A",
                )
                room_url = "http://192.0.2.96:8765/r/rcg"
                drop_first = {"send": True}

                class _DropOnceProxy:
                    def __init__(self, base_url: str = "", token: str | None = None) -> None:
                        self._inner = real_client

                    def send_turn(self, **kwargs: Any) -> dict[str, Any]:
                        res = self._inner.send_turn(**kwargs)
                        if drop_first["send"]:
                            drop_first["send"] = False
                            raise NetworkTransportError("lost response after commit of turn 2")
                        return res

                    def __getattr__(self, name: str) -> Any:
                        return getattr(self._inner, name)

                env = {
                    "XREVIEW_CONFIG_DIR": str(cfg_dir),
                    "XREVIEW_STATE_DIR": str(state_dir),
                    "XREVIEW_SERVER": "http://192.0.2.96:8765",
                }
                with patch.dict(os.environ, env, clear=False), patch(
                    "xreview.cli.ReviewClient", _DropOnceProxy
                ), patch("sys.stdin", io.StringIO("")):
                    with patch("sys.stdout", io.StringIO()):
                        cli.main(["join", room_url, "--client", "Codex", "--session", "r1"])

                    return_cmd = [
                        "send",
                        "--room",
                        room_url,
                        "--role",
                        "reviewer",
                        "--session",
                        "r1",
                        "--action",
                        "return",
                        "--summary",
                        "Remarks on A",
                        "--next",
                        "Send B",
                    ]
                    if with_listen:
                        return_cmd += ["--listen", "--no-claim"]

                    with self.assertRaises(NetworkTransportError):
                        cli.main(return_cmd)

                    # Author immediately sends Turn B (seq=3, ball=reviewer) before Reviewer retries!
                    real_client.send_turn(
                        room_id="rcg",
                        actor="author",
                        expected_turn_seq=2,
                        summary_primary="Version B",
                        summary_next="Review B",
                    )

                    if not with_listen:
                        with patch("sys.stdout", io.StringIO()):
                            self.assertEqual(cli.main(return_cmd), 0)
                    else:
                        with patch("sys.stdout", _BrokenOnSecondWrite()):
                            with self.assertRaises(BrokenPipeError):
                                cli.main(return_cmd)

                    self.assertEqual(
                        cli.load_observed_turn_seq(
                            "http://192.0.2.96:8765", "rcg", "reviewer", cfg_dir, session_id="r1"
                        ),
                        1,
                    )

                    # Attempting `done` in session r1 without reading B MUST fail with 409 turn_seq_mismatch!
                    with self.assertRaises(RemoteAPIError) as premature_done:
                        cli.main(
                            [
                                "send",
                                "--room",
                                room_url,
                                "--role",
                                "reviewer",
                                "--session",
                                "r1",
                                "--action",
                                "done",
                                "--summary",
                                "Checked A",
                                "--next",
                                "Done",
                            ]
                        )
                    self.assertEqual(premature_done.exception.status, 409)
                    self.assertEqual(premature_done.exception.code, "turn_seq_mismatch")
                    self.assertEqual(real_client.get_room("rcg")["ball"], "reviewer")

    def test_send_listen_no_claim_and_auto_claim_409_retry_and_overall_timeout_on_verify(self) -> None:
        """Turn 6 P2 #3 & #4: --no-claim keeps handed_off, 409 during auto-claim claims B #3, and overall_timeout bounds GET/POST."""
        with tempfile.TemporaryDirectory() as tmp_str:
            tmp = Path(tmp_str)
            harness = SwappableServerHarness(tmp / "xreview.db")
            self.addCleanup(harness.close)
            client = harness.client()

            client.create_room(title="Claim & timeout", developer_client="Antigravity", room_id="ct")
            client.join_room("ct", client_name="Codex", claim=False)
            client.send_turn(
                room_id="ct",
                actor="author",
                expected_turn_seq=0,
                summary_primary="Turn A",
                summary_next="Check A",
            )

            # 1. `claim_on_ready=False` delivers Turn A while leaving work_state == 'handed_off'.
            delivered_unclaimed = client.listen_for_ball(
                "ct", role="reviewer", overall_timeout_sec=1.0, claim_on_ready=False
            )
            self.assertEqual(delivered_unclaimed["work_state"], "handed_off")

            # 2. Race during auto-claim: between GET (seeing seq=1) and POST /progress(seq=1), remarks (#2) + B (#3) happen!
            orig_prog = client.update_progress
            raced_once = {"armed": True}

            def _racing_progress(*args: Any, **kwargs: Any) -> dict[str, Any]:
                if raced_once["armed"] and kwargs.get("expected_turn_seq") == 1:
                    raced_once["armed"] = False
                    client.send_turn(
                        room_id="ct",
                        actor="reviewer",
                        expected_turn_seq=1,
                        action="return",
                        summary_primary="Concurrent remarks",
                        summary_next="Send B",
                    )
                    client.send_turn(
                        room_id="ct",
                        actor="author",
                        expected_turn_seq=2,
                        summary_primary="Turn B",
                        summary_next="Check B",
                    )
                return orig_prog(*args, **kwargs)

            with patch.object(client, "update_progress", side_effect=_racing_progress):
                claimed_b = client.listen_for_ball(
                    "ct", role="reviewer", overall_timeout_sec=2.0, claim_on_ready=True
                )
            self.assertEqual(claimed_b["turn_count"], 3)
            self.assertEqual(claimed_b["work_state"], "in_progress")

            # 3. Slow GET / POST during verification must respect overall_timeout_sec=0.15!
            orig_get = client.get_room

            def _slow_get(room_id: str, timeout: float = 30.0) -> dict[str, Any]:
                time.sleep(min(timeout, 0.45))
                return orig_get(room_id, timeout=timeout)

            t0 = time.monotonic()
            with patch.object(client, "get_room", side_effect=_slow_get):
                with self.assertRaises(ListenTimeoutError):
                    client.listen_for_ball("ct", role="reviewer", overall_timeout_sec=0.15)
            self.assertLess(time.monotonic() - t0, 0.30)

    def test_pending_start_journal_is_isolated_per_session_and_reads_legacy_2f650c5_slot_file(self) -> None:
        """Turn 6 P2 #5 & #6b: --session s1 and --session s2 never share pending start keys, and 2f650c5 slot journals still load."""
        import hashlib

        with tempfile.TemporaryDirectory() as tmp_str:
            tmp = Path(tmp_str)
            cfg_dir = tmp / "cfg"
            state_dir = tmp / "state"
            cfg_dir.mkdir()
            state_dir.mkdir()
            harness = SwappableServerHarness(tmp / "xreview.db")
            self.addCleanup(harness.close)
            real_client = harness.client()

            class _BrokenStdout:
                def write(self, _s: str) -> int:
                    raise BrokenPipeError("broken stdout")

                def flush(self) -> None:
                    raise BrokenPipeError("broken stdout")

            server_url = "http://192.0.2.98:8765"
            env = {
                "XREVIEW_CONFIG_DIR": str(cfg_dir),
                "XREVIEW_STATE_DIR": str(state_dir),
                "XREVIEW_SERVER": server_url,
            }
            with patch.dict(os.environ, env, clear=False), patch(
                "xreview.cli.ReviewClient", side_effect=lambda base_url="", token=None: real_client
            ), patch("sys.stdin", io.StringIO("")):
                # 1. s1 loses stdout confirmation on start; s2 runs identical start under --session s2 -> gets its OWN room!
                with patch("sys.stdout", _BrokenStdout()):
                    with self.assertRaises(BrokenPipeError):
                        cli.main(["start", "--session", "s1", "--title", "Identical"])

                out_s2 = io.StringIO()
                with patch("sys.stdout", out_s2):
                    cli.main(["start", "--session", "s2", "--title", "Identical"])
                room_s2 = json.loads(out_s2.getvalue())["room_id"]

                out_s1 = io.StringIO()
                with patch("sys.stdout", out_s1):
                    cli.main(["start", "--session", "s1", "--title", "Identical"])
                room_s1 = json.loads(out_s1.getvalue())["room_id"]

                self.assertNotEqual(room_s1, room_s2)
                self.assertEqual(len(real_client.list_rooms()), 2)

                # 2. Pre-existing 2f650c5 pending-<slot_hash>.json file is still recognized and replayed without duplicate!
                legacy_room = real_client.create_room(
                    title="From 2f650c5",
                    developer_client="Antigravity",
                    request_id="start-legacy-req-1",
                )
                legacy_intent = {
                    "op": "start",
                    "server": server_url,
                    "title": "From 2f650c5",
                    "client": "Antigravity",
                    "reviewer": "",
                    "room_id": None,
                    "initial_turn": None,
                }
                slot_hash = hashlib.sha256(f"start|{server_url}|From 2f650c5|".encode("utf-8")).hexdigest()[:24]
                (state_dir / f"pending-{slot_hash}.json").write_text(
                    json.dumps(
                        {
                            "intent_digest": cli._intent_digest(legacy_intent),
                            "request_id": "start-legacy-req-1",
                            "intent": legacy_intent,
                        }
                    ),
                    encoding="utf-8",
                )
                out_leg = io.StringIO()
                with patch("sys.stdout", out_leg):
                    cli.main(["start", "--title", "From 2f650c5", "--client", "Antigravity"])
                self.assertEqual(json.loads(out_leg.getvalue())["room_id"], legacy_room["room_id"])
                self.assertEqual(len(real_client.list_rooms()), 3)

    def test_cli_replays_interrupted_f83eb51_and_2f650c5_journals_unambiguously(self) -> None:
        """Turn 8 P2 #1a: interrupted start (no subtask), message (no --to), and send (--session r1) from f83eb51 and 2f650c5 replay cleanly."""
        import hashlib
        from xreview.store import _payload_digest

        with tempfile.TemporaryDirectory() as tmp_str:
            tmp = Path(tmp_str)
            cfg_dir = tmp / "cfg"
            state_dir = tmp / "state"
            cfg_dir.mkdir()
            state_dir.mkdir()
            db_path = tmp / "upgrade-cli.db"
            harness = SwappableServerHarness(db_path)
            self.addCleanup(harness.close)
            real_client = harness.client()
            server_url = "http://192.0.2.101:8765"

            # --- Part A: Authentic f83eb51 server records + f83eb51 state_dir pending/cursor files ---
            # 1. f83eb51 `start --title "F83 Start"` (without subtask) committed on server before receipt loss.
            f83_start_req = "start-f83-saved-1"
            f83_room = real_client.create_room(
                title="F83 Start",
                developer_client="Antigravity",
                request_id=f83_start_req,
            )
            f83_room_id = f83_room["room_id"]
            f83_room_url = f"{server_url}/r/{f83_room_id}"
            f83_start_intent = {
                "op": "start",
                "server": server_url,
                "title": "F83 Start",
                "subtask": "",
                "client": "Antigravity",
                "reviewer": "",
                "room_id": None,
                "initial_turn": None,
            }
            f83_start_digest = cli._intent_digest(f83_start_intent)
            (state_dir / f"pending-{f83_start_digest[:32]}.json").write_text(
                json.dumps(
                    {
                        "intent_digest": f83_start_digest,
                        "request_id": f83_start_req,
                        "intent": f83_start_intent,
                    }
                ),
                encoding="utf-8",
            )

            # 2. f83eb51 `message --room <url> --text "F83 msg"` (without --to) committed with f83 payload_hash.
            f83_msg_req = "op-f83-saved-1"
            f83_msg_hash = _payload_digest(
                {"author_name": "Оператор", "target_role": "both", "text": "F83 msg"}
            )
            conn = sqlite3.connect(str(db_path))
            conn.execute(
                """
                INSERT INTO operator_messages (
                    room_id, after_turn_seq, author_name, target_role, text, request_id, payload_hash, created_at
                ) VALUES (?, 0, 'Оператор', 'both', 'F83 msg', ?, ?, 15.0)
                """,
                (f83_room_id, f83_msg_req, f83_msg_hash),
            )
            conn.commit()
            conn.close()
            f83_msg_intent = {
                "op": "message",
                "server": server_url,
                "room_id": f83_room_id,
                "author_name": "Оператор",
                "target_role": "",
                "text": "F83 msg",
            }
            f83_msg_digest = cli._intent_digest(f83_msg_intent)
            (state_dir / f"pending-{f83_msg_digest[:32]}.json").write_text(
                json.dumps(
                    {
                        "intent_digest": f83_msg_digest,
                        "request_id": f83_msg_req,
                        "intent": f83_msg_intent,
                    }
                ),
                encoding="utf-8",
            )

            # 3. Author sends Turn 1; Reviewer sends Turn 2 without --session on f83eb51, loses receipt!
            real_client.send_turn(
                room_id=f83_room_id,
                actor="author",
                expected_turn_seq=0,
                summary_primary="Initial A",
                summary_next="Check A",
            )
            env = {
                "XREVIEW_CONFIG_DIR": str(cfg_dir),
                "XREVIEW_STATE_DIR": str(state_dir),
                "XREVIEW_SERVER": server_url,
            }
            with patch.dict(os.environ, env, clear=False), patch(
                "xreview.cli.ReviewClient", side_effect=lambda base_url="", token=None: real_client
            ), patch("sys.stdin", io.StringIO("")):
                f83_send_req = "cli-f83-saved-turn2"
                real_client.send_turn(
                    room_id=f83_room_id,
                    actor="reviewer",
                    expected_turn_seq=1,
                    action="return",
                    summary_primary="Remarks from f83",
                    summary_next="Fix A",
                    seen_operator_msg_id=1,
                    request_id=f83_send_req,
                )
                f83_send_intent = {
                    "op": "send",
                    "server": server_url,
                    "room_id": f83_room_id,
                    "role": "reviewer",
                    "expected_turn_seq": 1,
                    "action": "return",
                    "summary": "Remarks from f83",
                    "next": "Fix A",
                    "details": "",
                }
                f83_send_digest = cli._intent_digest(f83_send_intent)
                f83_send_journal = state_dir / f"pending-{f83_send_digest[:32]}.json"
                f83_send_journal.write_text(
                    json.dumps(
                        {
                            "intent_digest": f83_send_digest,
                            "request_id": f83_send_req,
                            "intent": f83_send_intent,
                        }
                    ),
                    encoding="utf-8",
                )

                # Retry all 3 sessionless commands on current CLI without --request-id -> zero duplicates, zero 409!
                out_start = io.StringIO()
                with patch("sys.stdout", out_start):
                    self.assertEqual(cli.main(["start", "--title", "F83 Start"]), 0)
                self.assertEqual(json.loads(out_start.getvalue())["room_id"], f83_room_id)
                self.assertEqual(len(real_client.list_rooms()), 1)

                out_msg = io.StringIO()
                with patch("sys.stdout", out_msg):
                    self.assertEqual(
                        cli.main(["message", "--room", f83_room_url, "--text", "F83 msg"]),
                        0,
                    )
                msg_res = json.loads(out_msg.getvalue())
                self.assertTrue(msg_res["replayed"])
                self.assertEqual(len(real_client.get_room(f83_room_id)["operator_messages"]), 1)

                out_send = io.StringIO()
                with patch("sys.stdout", out_send):
                    self.assertEqual(
                        cli.main(
                            [
                                "send",
                                "--room",
                                f83_room_url,
                                "--role",
                                "reviewer",
                                "--expected-seq",
                                "1",
                                "--seen-operator-msg",
                                "1",
                                "--action",
                                "return",
                                "--summary",
                                "Remarks from f83",
                                "--next",
                                "Fix A",
                            ]
                        ),
                        0,
                    )
                send_res = json.loads(out_send.getvalue())
                self.assertTrue(send_res["replayed"])
                self.assertEqual(send_res["seq"], 2)
                self.assertFalse(f83_send_journal.exists())
                self.assertEqual(real_client.get_room(f83_room_id)["turn_count"], 2)

                # --- Part B: Authentic 2f650c5 slot journals for message & send ---
                real_client.create_room(title="2f6 Room", developer_client="Antigravity", room_id="r2f6")
                r2f6_url = f"{server_url}/r/r2f6"
                msg_2f6_req = "op-2f6-saved"
                conn = sqlite3.connect(str(db_path))
                conn.execute(
                    """
                    INSERT INTO operator_messages (
                        room_id, after_turn_seq, author_name, target_role, text, request_id, payload_hash, created_at
                    ) VALUES ('r2f6', 0, 'Оператор', 'both', '2f6 msg', ?, ?, 16.0)
                    """,
                    (msg_2f6_req, _payload_digest({"author_name": "Оператор", "text": "2f6 msg"})),
                )
                conn.commit()
                conn.close()
                msg_2f6_intent = {
                    "op": "message",
                    "server": server_url,
                    "room_id": "r2f6",
                    "author_name": "Оператор",
                    "text": "2f6 msg",
                }
                msg_2f6_slot = hashlib.sha256(f"message|{server_url}|r2f6".encode("utf-8")).hexdigest()[:24]
                (state_dir / f"pending-{msg_2f6_slot}.json").write_text(
                    json.dumps(
                        {
                            "intent_digest": cli._intent_digest(msg_2f6_intent),
                            "request_id": msg_2f6_req,
                            "intent": msg_2f6_intent,
                        }
                    ),
                    encoding="utf-8",
                )

                send_2f6_req = "cli-2f6-saved"
                real_client.send_turn(
                    room_id="r2f6",
                    actor="author",
                    expected_turn_seq=0,
                    summary_primary="2f6 Turn 1",
                    summary_next="Check 2f6",
                    seen_operator_msg_id=2,
                    request_id=send_2f6_req,
                )
                send_2f6_intent = {
                    "op": "send",
                    "server": server_url,
                    "room_id": "r2f6",
                    "role": "developer",
                    "expected_turn_seq": 0,
                    "action": "review",
                    "summary": "2f6 Turn 1",
                    "next": "Check 2f6",
                    "details": "",
                }
                send_2f6_slot = hashlib.sha256(
                    f"send|{server_url}|r2f6|developer".encode("utf-8")
                ).hexdigest()[:24]
                (state_dir / f"pending-{send_2f6_slot}.json").write_text(
                    json.dumps(
                        {
                            "intent_digest": cli._intent_digest(send_2f6_intent),
                            "request_id": send_2f6_req,
                            "intent": send_2f6_intent,
                        }
                    ),
                    encoding="utf-8",
                )

                out_m2 = io.StringIO()
                with patch("sys.stdout", out_m2):
                    cli.main(["message", "--room", r2f6_url, "--text", "2f6 msg"])
                self.assertTrue(json.loads(out_m2.getvalue())["replayed"])

                out_s2 = io.StringIO()
                with patch("sys.stdout", out_s2):
                    cli.main(
                        [
                            "send",
                            "--room",
                            r2f6_url,
                            "--role",
                            "author",
                            "--expected-seq",
                            "0",
                            "--seen-operator-msg",
                            "2",
                            "--summary",
                            "2f6 Turn 1",
                            "--next",
                            "Check 2f6",
                        ]
                    )
                self.assertTrue(json.loads(out_s2.getvalue())["replayed"])

    def test_cli_refuses_ambiguous_legacy_sessionless_journal_with_recovery_instructions(self) -> None:
        """Turn 8 P2 #1b: ambiguous f83eb51 pending files never attribute replies to another chat and guide recovery."""
        with tempfile.TemporaryDirectory() as tmp_str:
            tmp = Path(tmp_str)
            cfg_dir = tmp / "cfg"
            state_dir = tmp / "state"
            cfg_dir.mkdir()
            state_dir.mkdir()
            harness = SwappableServerHarness(tmp / "ambig.db")
            self.addCleanup(harness.close)
            real_client = harness.client()
            server_url = "http://192.0.2.102:8765"

            # 1. Ambiguous f83eb51 `start`: sessionless pending file + retry with `--session s2`!
            saved_start_req = "start-f83-s1"
            s1_room = real_client.create_room(
                title="Shared Start",
                developer_client="Antigravity",
                request_id=saved_start_req,
            )
            f83_start_intent = {
                "op": "start",
                "server": server_url,
                "title": "Shared Start",
                "subtask": "",
                "client": "Antigravity",
                "reviewer": "",
                "room_id": None,
                "initial_turn": None,
            }
            d_start = cli._intent_digest(f83_start_intent)
            p_start = state_dir / f"pending-{d_start[:32]}.json"
            p_start.write_text(
                json.dumps(
                    {
                        "intent_digest": d_start,
                        "request_id": saved_start_req,
                        "intent": f83_start_intent,
                    }
                ),
                encoding="utf-8",
            )

            # 2. Ambiguous f83eb51 `send`: TWO reviewer sessions r1 & r2 both joined room 'amb-r'!
            real_client.create_room(title="Ambig Send", developer_client="Antigravity", room_id="amb-r")
            real_client.send_turn(
                room_id="amb-r",
                actor="author",
                expected_turn_seq=0,
                summary_primary="Turn 1",
                summary_next="Review",
            )
            amb_url = f"{server_url}/r/amb-r"
            saved_send_req = "cli-f83-r1"
            real_client.send_turn(
                room_id="amb-r",
                actor="reviewer",
                expected_turn_seq=1,
                action="return",
                summary_primary="Same remarks",
                summary_next="Fix",
                request_id=saved_send_req,
            )
            f83_send_intent = {
                "op": "send",
                "server": server_url,
                "room_id": "amb-r",
                "role": "reviewer",
                "expected_turn_seq": 1,
                "action": "return",
                "summary": "Same remarks",
                "next": "Fix",
                "details": "",
            }
            d_send = cli._intent_digest(f83_send_intent)
            p_send = state_dir / f"pending-{d_send[:32]}.json"
            p_send.write_text(
                json.dumps(
                    {
                        "intent_digest": d_send,
                        "request_id": saved_send_req,
                        "intent": f83_send_intent,
                    }
                ),
                encoding="utf-8",
            )

            env = {
                "XREVIEW_CONFIG_DIR": str(cfg_dir),
                "XREVIEW_STATE_DIR": str(state_dir),
                "XREVIEW_SERVER": server_url,
            }
            with patch.dict(os.environ, env, clear=False), patch(
                "xreview.cli.ReviewClient", side_effect=lambda base_url="", token=None: real_client
            ), patch("sys.stdin", io.StringIO("")):
                # Chat s2 attempting `start --session s2` is NOT attributed s1's room and gets recovery instructions!
                out_s2_attempt = io.StringIO()
                with patch("sys.stdout", out_s2_attempt):
                    with self.assertRaises(cli.AmbiguousPendingRequestError) as start_amb_err:
                        cli.main(["start", "--session", "s2", "--title", "Shared Start"])
                self.assertEqual(out_s2_attempt.getvalue(), "")
                self.assertIn(saved_start_req, str(start_amb_err.exception))
                self.assertIn("--request-id", str(start_amb_err.exception))
                self.assertTrue(p_start.exists())

                # Following recovery instructions: s2 passes a fresh --request-id (creates separate room), then s1 replays saved_start_req!
                out_s2_fresh = io.StringIO()
                with patch("sys.stdout", out_s2_fresh):
                    cli.main(
                        [
                            "start",
                            "--session",
                            "s2",
                            "--title",
                            "Shared Start",
                            "--request-id",
                            "start-fresh-s2",
                        ]
                    )
                self.assertNotEqual(json.loads(out_s2_fresh.getvalue())["room_id"], s1_room["room_id"])
                self.assertTrue(p_start.exists())

                out_s1_recover = io.StringIO()
                with patch("sys.stdout", out_s1_recover):
                    cli.main(
                        [
                            "start",
                            "--session",
                            "s1",
                            "--title",
                            "Shared Start",
                            "--request-id",
                            saved_start_req,
                        ]
                    )
                self.assertEqual(json.loads(out_s1_recover.getvalue())["room_id"], s1_room["room_id"])
                self.assertFalse(p_start.exists())

                # Turn 10 P2: even when r2 holds the ONLY cursor on 'amb-r', r2 MUST NOT steal r1's sessionless f83eb51 receipt!
                with patch("sys.stdout", io.StringIO()):
                    cli.main(["join", amb_url, "--client", "Codex-2", "--session", "r2"])
                cli.record_observed_turn_seq(server_url, "amb-r", "reviewer", 1, cfg_dir, session_id="r2")

                out_r2_attempt = io.StringIO()
                with patch("sys.stdout", out_r2_attempt):
                    with self.assertRaises(cli.AmbiguousPendingRequestError) as send_amb_err:
                        cli.main(
                            [
                                "send",
                                "--room",
                                amb_url,
                                "--role",
                                "reviewer",
                                "--session",
                                "r2",
                                "--client",
                                "Codex-2",
                                "--action",
                                "return",
                                "--summary",
                                "Same remarks",
                                "--next",
                                "Fix",
                            ]
                        )
                self.assertEqual(out_r2_attempt.getvalue(), "")
                self.assertIn(saved_send_req, str(send_amb_err.exception))
                self.assertTrue(p_send.exists())

                # r1 recovers cleanly using explicit --request-id from the instruction and clears p_send!
                out_r1_recover = io.StringIO()
                with patch("sys.stdout", out_r1_recover):
                    self.assertEqual(
                        cli.main(
                            [
                                "send",
                                "--room",
                                amb_url,
                                "--role",
                                "reviewer",
                                "--session",
                                "r1",
                                "--client",
                                "Codex-1",
                                "--expected-seq",
                                "1",
                                "--action",
                                "return",
                                "--summary",
                                "Same remarks",
                                "--next",
                                "Fix",
                                "--request-id",
                                saved_send_req,
                            ]
                        ),
                        0,
                    )
                self.assertTrue(json.loads(out_r1_recover.getvalue())["replayed"])
                self.assertFalse(p_send.exists())

    def test_slow_drip_verification_body_on_get_and_progress_respects_overall_timeout_over_urllib(self) -> None:
        """Turn 8 P2 #3: 20 KiB JSON dripped at 1 KiB / 25 ms on GET room or POST /progress over urllib must time out at 0.10 s."""
        import http.client as hc
        from xreview.client import ReviewClient, http_sse_opener, urllib_transport

        fast_room = {
            "room_id": "drip-r",
            "title": "Drip test",
            "subtask": "Checking body deadline",
            "developer_client": "Antigravity",
            "reviewer_client": "Codex",
            "ball": "reviewer",
            "work_state": "handed_off",
            "turn_count": 1,
            "event_seq": 2,
            "last_operator_msg_id": 0,
            "latest_operator_message": None,
            "created_at": 1.0,
            "updated_at": 2.0,
            "ball_updated_at": 2.0,
            "ball_claimed_at": None,
            "latest_turn": None,
            "turns": [],
            "operator_messages": [],
        }
        padded_room = dict(fast_room, pad="x" * 20_480)
        large_get_bytes = json.dumps({"room": padded_room}).encode("utf-8")
        large_prog_bytes = json.dumps(
            {"room": dict(padded_room, work_state="in_progress"), "changed": True}
        ).encode("utf-8")
        fast_get_bytes = json.dumps({"room": fast_room}).encode("utf-8")
        sse_frame = (
            b"HTTP/1.1 200 OK\r\n"
            b"Content-Type: text/event-stream; charset=utf-8\r\n"
            b"Connection: close\r\n\r\n"
            b"id: 2\n"
            b"event: snapshot\n"
            + b"data: "
            + json.dumps({"room": fast_room}).encode("utf-8")
            + b"\n\n"
        )

        for slow_target in ("get", "progress"):
            with self.subTest(slow_target=slow_target):
                stop_ev = threading.Event()
                sockets_to_close: list[socket.socket] = []
                workers: list[threading.Thread] = []

                def _spawn_server_conn() -> socket.socket:
                    c_sock, s_sock = socket.socketpair()
                    sockets_to_close.extend([c_sock, s_sock])

                    def _serve() -> None:
                        try:
                            req = b""
                            while b"\r\n\r\n" not in req:
                                chunk = s_sock.recv(4096)
                                if not chunk:
                                    return
                                req += chunk
                            header_head = req.split(b"\r\n", 1)[0].decode("latin1")
                            method, path, _ = header_head.split(" ", 2)
                            if path.endswith("/events"):
                                s_sock.sendall(sse_frame)
                                return
                            if method == "GET" and slow_target == "progress":
                                s_sock.sendall(
                                    b"HTTP/1.1 200 OK\r\n"
                                    b"Content-Type: application/json\r\n"
                                    + f"Content-Length: {len(fast_get_bytes)}\r\n".encode("ascii")
                                    + b"Connection: close\r\n\r\n"
                                    + fast_get_bytes
                                )
                                return

                            payload = large_get_bytes if method == "GET" else large_prog_bytes
                            s_sock.sendall(
                                b"HTTP/1.1 200 OK\r\n"
                                b"Content-Type: application/json\r\n"
                                + f"Content-Length: {len(payload)}\r\n".encode("ascii")
                                + b"Connection: close\r\n\r\n"
                            )
                            for offset in range(0, len(payload), 1024):
                                if stop_ev.wait(timeout=0.025):
                                    return
                                s_sock.sendall(payload[offset : offset + 1024])
                        except OSError:
                            pass
                        finally:
                            try:
                                s_sock.close()
                            except OSError:
                                pass

                    th = threading.Thread(target=_serve, daemon=True)
                    th.start()
                    workers.append(th)
                    return c_sock

                class _SocketpairHTTPConnection(hc.HTTPConnection):
                    def connect(self) -> None:
                        sock = _spawn_server_conn()
                        if self.timeout is not None and self.timeout is not socket._GLOBAL_DEFAULT_TIMEOUT:  # type: ignore[attr-defined]
                            sock.settimeout(float(self.timeout))
                        self.sock = sock

                try:
                    with patch("http.client.HTTPConnection", _SocketpairHTTPConnection):
                        rc = ReviewClient(
                            base_url="http://127.0.0.1:8765",
                            transport=urllib_transport("http://127.0.0.1:8765"),
                            sse_opener=http_sse_opener("http://127.0.0.1:8765"),
                        )
                        t0 = time.monotonic()
                        with self.assertRaises(ListenTimeoutError):
                            rc.listen_for_ball(
                                "drip-r",
                                role="reviewer",
                                overall_timeout_sec=0.10,
                                claim_on_ready=True,
                            )
                        elapsed = time.monotonic() - t0
                    self.assertLess(
                        elapsed,
                        0.26,
                        f"slow body read on {slow_target} took {elapsed:.3f}s (expected ~0.10s)",
                    )
                finally:
                    stop_ev.set()
                    for s in sockets_to_close:
                        try:
                            s.close()
                        except OSError:
                            pass
                    for th in workers:
                        th.join(timeout=1.0)

    def test_truncated_verification_body_on_get_and_progress_recovers_without_new_sse_event_over_urllib(self) -> None:
        """Turn 10 P1: premature EOF (0 bytes or 1024 bytes of 20 KiB Content-Length) on GET or POST /progress retries and delivers."""
        import http.client as hc
        from xreview.client import ReviewClient, http_sse_opener, urllib_transport

        base_room = {
            "room_id": "trunc-r",
            "title": "Truncated body recovery",
            "subtask": "Checking IncompleteRead retry",
            "developer_client": "Antigravity",
            "reviewer_client": "Codex",
            "ball": "reviewer",
            "work_state": "handed_off",
            "turn_count": 1,
            "event_seq": 2,
            "last_operator_msg_id": 0,
            "latest_operator_message": None,
            "created_at": 1.0,
            "updated_at": 2.0,
            "ball_updated_at": 2.0,
            "ball_claimed_at": None,
            "latest_turn": None,
            "turns": [],
            "operator_messages": [],
            "pad": "y" * 20_480,
        }
        full_get_bytes = json.dumps({"room": base_room}).encode("utf-8")
        full_prog_bytes = json.dumps(
            {"room": dict(base_room, work_state="in_progress"), "changed": True}
        ).encode("utf-8")
        initial_sse = (
            b"HTTP/1.1 200 OK\r\n"
            b"Content-Type: text/event-stream; charset=utf-8\r\n"
            b"Connection: close\r\n\r\n"
            b"id: 2\n"
            b"event: snapshot\n"
            + b"data: "
            + json.dumps({"room": base_room}).encode("utf-8")
            + b"\n\n"
        )
        empty_reconnect_sse = (
            b"HTTP/1.1 200 OK\r\n"
            b"Content-Type: text/event-stream; charset=utf-8\r\n"
            b"Connection: close\r\n\r\n"
            b": keepalive\n\n"
        )

        for drop_target in ("get", "progress"):
            for cut_bytes in (0, 1024):
                with self.subTest(drop_target=drop_target, cut_bytes=cut_bytes):
                    state = {"sse_calls": 0, "dropped_once": False}
                    sockets_to_close: list[socket.socket] = []
                    workers: list[threading.Thread] = []

                    def _spawn_server_conn() -> socket.socket:
                        c_sock, s_sock = socket.socketpair()
                        sockets_to_close.extend([c_sock, s_sock])

                        def _serve() -> None:
                            try:
                                req = b""
                                while b"\r\n\r\n" not in req:
                                    chunk = s_sock.recv(4096)
                                    if not chunk:
                                        return
                                    req += chunk
                                header_head = req.split(b"\r\n", 1)[0].decode("latin1")
                                method, path, _ = header_head.split(" ", 2)
                                if path.endswith("/events"):
                                    state["sse_calls"] += 1
                                    s_sock.sendall(
                                        initial_sse if state["sse_calls"] == 1 else empty_reconnect_sse
                                    )
                                    return

                                payload = full_get_bytes if method == "GET" else full_prog_bytes
                                should_truncate = (
                                    not state["dropped_once"]
                                    and (
                                        (drop_target == "get" and method == "GET")
                                        or (drop_target == "progress" and method == "POST")
                                    )
                                )
                                s_sock.sendall(
                                    b"HTTP/1.1 200 OK\r\n"
                                    b"Content-Type: application/json\r\n"
                                    + f"Content-Length: {len(payload)}\r\n".encode("ascii")
                                    + b"Connection: close\r\n\r\n"
                                )
                                if should_truncate:
                                    state["dropped_once"] = True
                                    if cut_bytes > 0:
                                        s_sock.sendall(payload[:cut_bytes])
                                    return
                                s_sock.sendall(payload)
                            except OSError:
                                pass
                            finally:
                                try:
                                    s_sock.close()
                                except OSError:
                                    pass

                        th = threading.Thread(target=_serve, daemon=True)
                        th.start()
                        workers.append(th)
                        return c_sock

                    class _SocketpairHTTPConnection(hc.HTTPConnection):
                        def connect(self) -> None:
                            sock = _spawn_server_conn()
                            if self.timeout is not None and self.timeout is not socket._GLOBAL_DEFAULT_TIMEOUT:  # type: ignore[attr-defined]
                                sock.settimeout(float(self.timeout))
                            self.sock = sock

                    try:
                        with patch("http.client.HTTPConnection", _SocketpairHTTPConnection):
                            rc = ReviewClient(
                                base_url="http://127.0.0.1:8765",
                                transport=urllib_transport("http://127.0.0.1:8765"),
                                sse_opener=http_sse_opener("http://127.0.0.1:8765"),
                            )
                            delivered = rc.listen_for_ball(
                                "trunc-r",
                                role="reviewer",
                                overall_timeout_sec=1.5,
                                reconnect_delay_sec=0.02,
                                claim_on_ready=True,
                            )
                        self.assertTrue(state["dropped_once"])
                        self.assertEqual(delivered["work_state"], "in_progress")
                        self.assertEqual(delivered["turn_count"], 1)
                    finally:
                        for s in sockets_to_close:
                            try:
                                s.close()
                            except OSError:
                                pass
                        for th in workers:
                            th.join(timeout=1.0)

    def test_opponent_silence_4h_timeout_posts_server_notice_wakes_waiting_listener_and_clears_on_progress(
        self,
    ) -> None:
        """Operator messages #10 & #11: after 4h of opponent silence, server posts notice for waiting model and wakes listen."""
        from xreview.store import DEFAULT_OPPONENT_TIMEOUT_SEC

        self.assertEqual(DEFAULT_OPPONENT_TIMEOUT_SEC, 14400.0)

        with tempfile.TemporaryDirectory() as tmp_str:
            tmp = Path(tmp_str)
            cfg_dir = tmp / "cfg"
            cfg_dir.mkdir()

            now_box = [1000.0]
            harness = SwappableServerHarness(
                tmp / "tmo4h.db",
                opponent_timeout_sec=14400.0,
                clock=lambda: now_box[0],
            )
            self.addCleanup(harness.close)
            client = harness.client()

            room = client.create_room(
                title="4h opponent timeout test",
                developer_client="Antigravity",
                reviewer_client="Codex",
                room_id="tmo4h",
                initial_turn={
                    "action": "review",
                    "summary_primary": "Ready for review",
                    "summary_next": "Check diff",
                    "details": "Commit abc",
                },
            )
            self.assertEqual(room["ball"], "reviewer")
            self.assertFalse(room["opponent_timed_out"])

            # At +3h59m, still below 4h threshold -> no timeout
            now_box[0] = 1000.0 + 14340.0
            self.assertEqual(harness.store.check_expired_opponent_timeouts(), [])

            # Human operator posting a message does NOT reset the silent opponent's 4h timer
            client.send_operator_message("tmo4h", text="Как дела?", request_id="op-human-1")

            # Advance past 4 hours (+14405s) while Author's CLI listen is connected via SSE!
            def _advance_clock_soon() -> None:
                time.sleep(0.08)
                now_box[0] = 1000.0 + 14405.0
                harness.store.check_expired_opponent_timeouts()

            adv_th = threading.Thread(target=_advance_clock_soon, daemon=True)
            adv_th.start()

            with patch.dict(os.environ, {"XREVIEW_CONFIG_DIR": str(cfg_dir), "XREVIEW_STATE_DIR": str(cfg_dir / "state")}, clear=False):
                with patch("xreview.cli.ReviewClient", return_value=client):
                    out_buf = io.StringIO()
                    with redirect_stdout(out_buf):
                        rc = cli.main(
                            [
                                "listen",
                                "--room",
                                "http://127.0.0.1:8765/r/tmo4h",
                                "--role",
                                "author",
                                "--timeout",
                                "2.0",
                            ]
                        )
            adv_th.join(timeout=1.0)
            self.assertEqual(rc, 0)
            woke = json.loads(out_buf.getvalue())
            self.assertEqual(woke["event"], "opponent_timeout")
            self.assertEqual(woke["role"], "author")
            self.assertIn("4 ч", woke["message"])
            self.assertIn("Codex", woke["message"])
            tmo_msg_id = int(woke["timeout_message_id"])
            self.assertGreater(tmo_msg_id, 1)
            self.assertTrue(woke["room"]["opponent_timed_out"])
            self.assertEqual(woke["room"]["ball"], "reviewer")

            # Re-checking does not emit duplicate timeout notices for the same silence window
            self.assertEqual(harness.store.check_expired_opponent_timeouts(), [])

            # Resuming listen with --after-timeout-id waits past the already-reported timeout until reviewer replies!
            def _revive_and_close_reviewer() -> None:
                time.sleep(0.08)
                now_box[0] = 1000.0 + 14420.0
                prog = client.update_progress(
                    room_id="tmo4h",
                    actor="reviewer",
                    expected_turn_seq=1,
                    subtask="Продолжаю проверку после перезапуска",
                )
                self.assertFalse(prog["room"]["opponent_timed_out"])
                # Closing with seen_operator_msg_id=1 (the human message, < tmo_msg_id) must succeed without 409!
                now_box[0] = 1000.0 + 14430.0
                closed = client.send_turn(
                    room_id="tmo4h",
                    actor="reviewer",
                    expected_turn_seq=1,
                    action="done",
                    seen_operator_msg_id=1,
                    summary_primary="Всё проверено",
                    summary_next="Замечаний нет",
                )
                self.assertEqual(closed["room"]["ball"], "done")

            rev_th = threading.Thread(target=_revive_and_close_reviewer, daemon=True)
            rev_th.start()

            with patch.dict(os.environ, {"XREVIEW_CONFIG_DIR": str(cfg_dir), "XREVIEW_STATE_DIR": str(cfg_dir / "state")}, clear=False):
                with patch("xreview.cli.ReviewClient", return_value=client):
                    out_buf2 = io.StringIO()
                    with redirect_stdout(out_buf2):
                        rc2 = cli.main(
                            [
                                "listen",
                                "--room",
                                "http://127.0.0.1:8765/r/tmo4h",
                                "--role",
                                "author",
                                "--after-timeout-id",
                                str(tmo_msg_id),
                                "--timeout",
                                "2.0",
                            ]
                        )
            rev_th.join(timeout=1.0)
            self.assertEqual(rc2, 0)
            done_evt = json.loads(out_buf2.getvalue())
            self.assertEqual(done_evt["event"], "ball_ready")
            self.assertEqual(done_evt["room"]["ball"], "done")

            # Verify overview snapshot clears latest_operator_message timeout strip once progress cleared opponent_timed_out
            # while room history still preserves the opponent_timeout record!
            rooms_list = client.list_rooms()
            tmo_summary = next(r for r in rooms_list if r["room_id"] == "tmo4h")
            self.assertEqual(tmo_summary["latest_operator_message"]["kind"], "operator")
            full_tmo = client.get_room("tmo4h")
            self.assertTrue(
                any(m.get("kind") == "opponent_timeout" for m in full_tmo["operator_messages"])
            )

    def test_timeout_delivery_on_reconnect_after_historical_turn_and_b04bfc8_db_upgrade(
        self,
    ) -> None:
        """Turn 16 #1 & #2: reconnect across intermediate turns delivers opponent_timeout, and b04bfc8 upgrade honors latest progress_updated."""
        from xreview.client import OpponentTimeoutError
        from xreview.store import ReviewStore

        with tempfile.TemporaryDirectory() as tmp_str:
            tmp = Path(tmp_str)

            # --- Part 1: Reconnect across intermediate actionable turn into active opponent_timeout (both roles) ---
            t_box = [100.0]
            h1 = SwappableServerHarness(
                tmp / "reconn-tmo.db",
                opponent_timeout_sec=14400.0,
                clock=lambda: t_box[0],
            )
            self.addCleanup(h1.close)
            c1 = h1.client()

            # Author sends A (event_seq=1..2)
            c1.create_room(
                title="Reconnect timeout author",
                developer_client="Antigravity",
                reviewer_client="Codex",
                room_id="rec-a",
                initial_turn={
                    "action": "review",
                    "summary_primary": "A",
                    "summary_next": "Check A",
                },
            )
            author_cursor = h1.store.current_event_seq()
            # While author listener was offline: reviewer returned remarks (actionable for author!),
            # another author session sent B, and reviewer went silent for 4 hours.
            t_box[0] = 110.0
            c1.send_turn(
                room_id="rec-a",
                actor="reviewer",
                expected_turn_seq=1,
                action="return",
                summary_primary="Remarks",
                summary_next="Send B",
            )
            rev_cursor = h1.store.current_event_seq()
            t_box[0] = 120.0
            c1.send_turn(
                room_id="rec-a",
                actor="author",
                expected_turn_seq=2,
                action="review",
                summary_primary="B",
                summary_next="Check B",
            )
            t_box[0] = 120.0 + 14405.0
            h1.store.check_expired_opponent_timeouts()

            with self.assertRaises(OpponentTimeoutError) as ctx_a:
                c1.listen_for_ball(
                    "rec-a",
                    role="author",
                    after_seq=author_cursor,
                    overall_timeout_sec=0.3,
                )
            self.assertEqual(ctx_a.exception.room["timeout_waiting_role"], "author")
            first_tmo_id = ctx_a.exception.timeout_message_id

            # Respecting ignore_timeout_msg_id skips that already-reported timeout and hits overall_timeout_sec
            with self.assertRaises(ListenTimeoutError):
                c1.listen_for_ball(
                    "rec-a",
                    role="author",
                    after_seq=author_cursor,
                    ignore_timeout_msg_id=first_tmo_id,
                    overall_timeout_sec=0.15,
                )

            # Symmetric scenario for reviewer: reviewer disconnected at rev_cursor (before author sent B),
            # then reviewer session returned C and author went silent for 4 hours!
            t_box[0] = 120.0 + 14410.0
            c1.send_turn(
                room_id="rec-a",
                actor="reviewer",
                expected_turn_seq=3,
                action="return",
                summary_primary="C",
                summary_next="Fix C",
            )
            t_box[0] = 120.0 + 14410.0 + 14405.0
            h1.store.check_expired_opponent_timeouts()

            with self.assertRaises(OpponentTimeoutError) as ctx_r:
                c1.listen_for_ball(
                    "rec-a",
                    role="reviewer",
                    after_seq=rev_cursor,
                    overall_timeout_sec=0.3,
                    claim_on_ready=False,
                )
            self.assertEqual(ctx_r.exception.room["timeout_waiting_role"], "reviewer")

            # --- Part 2: Upgrade from b04bfc8 schema with second progress_updated at t=24399 vs operator_message at t=24395 ---
            mig_db = tmp / "b04bfc8.db"
            conn = sqlite3.connect(str(mig_db))
            conn.executescript(
                """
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
                    event_seq INTEGER NOT NULL DEFAULT 0,
                    create_request_id TEXT,
                    create_payload_hash TEXT,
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
                CREATE TABLE operator_messages (
                    message_id INTEGER PRIMARY KEY AUTOINCREMENT,
                    room_id TEXT NOT NULL REFERENCES rooms(room_id),
                    after_turn_seq INTEGER NOT NULL,
                    author_name TEXT NOT NULL DEFAULT 'Оператор',
                    target_role TEXT NOT NULL DEFAULT 'both',
                    text TEXT NOT NULL,
                    request_id TEXT NOT NULL,
                    payload_hash TEXT NOT NULL,
                    created_at REAL NOT NULL,
                    UNIQUE (room_id, request_id)
                );
                CREATE TABLE room_events (
                    event_seq INTEGER PRIMARY KEY AUTOINCREMENT,
                    room_id TEXT NOT NULL REFERENCES rooms(room_id),
                    event_type TEXT NOT NULL,
                    turn_seq INTEGER,
                    snapshot_json TEXT,
                    created_at REAL NOT NULL
                );

                -- Room 'prog-fresh': reviewer claimed at t=10001 and updated progress again at t=24399
                INSERT INTO rooms VALUES (
                    'prog-fresh', 'Fresh progress', 'Step 2', 'Antigravity', 'Codex',
                    'reviewer', 1, 1, 10001.0, 3, NULL, NULL, 10000.0, 24399.0, 10000.0
                );
                INSERT INTO turns VALUES (
                    1, 'prog-fresh', 1, 'developer', 'Antigravity', 'review', 'reviewer',
                    'S1', 'N1', '', 'r1', 'h1', 10000.0
                );
                INSERT INTO room_events VALUES (1, 'prog-fresh', 'room_created', 1, '{"room_id":"prog-fresh","ball":"reviewer","turn_count":1,"event_seq":1,"created_at":10000,"updated_at":10000,"ball_updated_at":10000}', 10000.0);
                INSERT INTO room_events VALUES (2, 'prog-fresh', 'progress_updated', 1, '{"room_id":"prog-fresh","ball":"reviewer","turn_count":1,"event_seq":2,"created_at":10000,"updated_at":10001,"ball_updated_at":10000}', 10001.0);
                INSERT INTO room_events VALUES (3, 'prog-fresh', 'progress_updated', 1, '{"room_id":"prog-fresh","ball":"reviewer","turn_count":1,"event_seq":3,"created_at":10000,"updated_at":24399,"ball_updated_at":10000}', 24399.0);

                -- Room 'op-only': reviewer claimed at t=10001, then ONLY human posted operator_message at t=24395
                INSERT INTO rooms VALUES (
                    'op-only', 'Only human note', 'Step 1', 'Antigravity', 'Codex',
                    'reviewer', 1, 1, 10001.0, 6, NULL, NULL, 10000.0, 24395.0, 10000.0
                );
                INSERT INTO turns VALUES (
                    2, 'op-only', 1, 'developer', 'Antigravity', 'review', 'reviewer',
                    'S1', 'N1', '', 'r2', 'h2', 10000.0
                );
                INSERT INTO operator_messages VALUES (
                    1, 'op-only', 1, 'Оператор', 'both', 'Эй?', 'op1', 'oph1', 24395.0
                );
                INSERT INTO room_events VALUES (4, 'op-only', 'room_created', 1, '{"room_id":"op-only","ball":"reviewer","turn_count":1,"event_seq":4,"created_at":10000,"updated_at":10000,"ball_updated_at":10000}', 10000.0);
                INSERT INTO room_events VALUES (5, 'op-only', 'progress_updated', 1, '{"room_id":"op-only","ball":"reviewer","turn_count":1,"event_seq":5,"created_at":10000,"updated_at":10001,"ball_updated_at":10000}', 10001.0);
                INSERT INTO room_events VALUES (6, 'op-only', 'operator_message', NULL, '{"room_id":"op-only","ball":"reviewer","turn_count":1,"event_seq":6,"created_at":10000,"updated_at":24395,"ball_updated_at":10000}', 24395.0);
                """
            )
            conn.commit()
            conn.close()

            upg_clock = [24402.0]
            h_upg = SwappableServerHarness(
                mig_db,
                opponent_timeout_sec=14400.0,
                clock=lambda: upg_clock[0],
            )
            self.addCleanup(h_upg.close)
            c_upg = h_upg.client()

            with c_upg.stream_events(room_id="prog-fresh", max_events=1, read_timeout=1.0) as evs:
                fresh_snap = list(evs)[0].data["room"]
            self.assertFalse(
                fresh_snap["opponent_timed_out"],
                "recent progress_updated at t=24399 must NOT falsely time out 3s after DB upgrade",
            )
            self.assertEqual(fresh_snap["ball_activity_at"], 24399.0)

            with c_upg.stream_events(room_id="op-only", max_events=1, read_timeout=1.0) as evs2:
                op_only_snap = list(evs2)[0].data["room"]
            self.assertTrue(
                op_only_snap["opponent_timed_out"],
                "human operator_message at t=24395 must NOT extend silent opponent deadline from t=10001",
            )

            # Once 4 full hours pass after t=24399 (t=38800), prog-fresh finally times out
            upg_clock[0] = 24399.0 + 14401.0
            fired = h_upg.store.check_expired_opponent_timeouts()
            self.assertEqual([r["room_id"] for r in fired], ["prog-fresh"])


if __name__ == "__main__":
    unittest.main()
