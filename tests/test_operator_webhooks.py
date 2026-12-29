"""Tests for post-commit outbound HTTP operator notifications (webhooks), retry/restart durability, and isolation."""

from __future__ import annotations

import http.client
import io
import json
from pathlib import Path
import socket
import sqlite3
import tempfile
import threading
import time
from typing import Any
from unittest.mock import patch
import unittest

from tests.helpers import SwappableServerHarness
from xreview import server as xreview_server
from xreview.client import RemoteAPIError
from xreview.store import _default_webhook_sender


class OperatorWebhookNotificationsTest(unittest.TestCase):
    def test_all_four_ask_operator_entry_points_fire_webhook_and_exclude_non_alert_events(self) -> None:
        """Turn #1 and mid-review ask_operator fire; normal turns, standalone/intermediate done, and pause/resume do not."""
        received: list[tuple[str, dict[str, str], dict[str, Any]]] = []

        def fake_sender(
            url: str,
            headers: dict[str, str],
            body: bytes,
            timeout: float,
        ) -> tuple[int, str]:
            received.append((url, dict(headers), json.loads(body.decode("utf-8"))))
            return 204, ""

        with tempfile.TemporaryDirectory() as tmp_str:
            harness = SwappableServerHarness(
                Path(tmp_str) / "wh_filter.db",
                require_write_auth=True,
                notify_webhook_url="http://127.0.0.1:9999/hook",
                public_base_url="http://review.example.test:8765/",
                webhook_sender=fake_sender,
            )
            self.addCleanup(harness.close)
            c = harness.client(harness.admin_token)

            # 1. Non-alert events: normal standalone room, progress, operator message, return, and standalone `done` -> 0 alerts!
            c.create_room(
                title="Normal Room",
                room_id="r-norm",
                initial_turn={
                    "action": "review",
                    "summary_primary": "Initial code",
                    "summary_next": "Review",
                    "details": "SECRET_LONG_DETAILS_SHOULD_NEVER_LEAVE",
                },
            )
            c.update_progress("r-norm", "reviewer", 1, subtask="Checking code")
            op_msg = c.send_operator_message("r-norm", "Keep going!")
            c.send_turn(
                "r-norm",
                "reviewer",
                1,
                "Looks fine, one question",
                "Confirm",
                action="return",
                seen_operator_msg_id=int(op_msg["message"]["id"]),
            )
            c.send_turn(
                "r-norm",
                "author",
                2,
                "Confirmed",
                "Close",
                action="review",
                seen_operator_msg_id=int(op_msg["message"]["id"]),
            )
            c.send_turn(
                "r-norm",
                "reviewer",
                3,
                "Approved standalone",
                "Done",
                action="done",
                seen_operator_msg_id=int(op_msg["message"]["id"]),
            )
            c.create_room(
                title="Immediate standalone done",
                room_id="r-imm-done",
                initial_turn={"action": "done", "summary_primary": "Self-checked", "summary_next": "Done"},
            )
            harness.store.flush_webhook_notifications()
            self.assertEqual(len(received), 0)

            # 2. Entry point #1: `create_room` with Turn #1 `action="ask_operator"` -> fires `ask_operator`!
            c.create_room(
                title="Standalone Question on Turn 1",
                room_id="r-ask-t1",
                initial_turn={
                    "action": "ask_operator",
                    "summary_primary": "Need DB engine choice",
                    "summary_next": "Reply in author chat",
                    "details": "PRIVATE_TURN_DETAILS_DO_NOT_LEAK",
                },
            )
            harness.store.flush_webhook_notifications()
            self.assertEqual(len(received), 1)
            _, hdr1, body1 = received[0]
            self.assertEqual(hdr1["X-XReview-Event"], "ask_operator")
            self.assertEqual(hdr1["X-XReview-Delivery-Seq"], str(body1["event_seq"]))
            self.assertEqual(body1["notification_type"], "ask_operator")
            self.assertEqual(body1["event_type"], "room_created")
            self.assertEqual(body1["room_id"], "r-ask-t1")
            self.assertIsNone(body1["project_id"])
            self.assertEqual(body1["target_path"], "/r/r-ask-t1")
            self.assertEqual(body1["target_url"], "http://review.example.test:8765/r/r-ask-t1")
            self.assertEqual(body1["actor_role"], "author")
            self.assertEqual(body1["ball"], "operator_dev")
            self.assertEqual(body1["summary"], "Need DB engine choice")
            self.assertEqual(body1["next"], "Reply in author chat")
            raw_dump1 = json.dumps(body1)
            self.assertNotIn("PRIVATE_TURN_DETAILS_DO_NOT_LEAK", raw_dump1)
            self.assertNotIn(harness.admin_token, raw_dump1)

            # Updating progress while paused in `operator_dev` MUST NOT re-fire `ask_operator`!
            c.update_progress("r-ask-t1", "author", 1, subtask="Waiting for operator reply")
            harness.store.flush_webhook_notifications()
            self.assertEqual(len(received), 1)

            # 3. Entry point #2: `create_project` with Turn #1 `action="ask_operator"` -> fires `ask_operator`!
            p_ask = c.create_project(
                title="Project Question on Create",
                goal="Deliver feature",
                remaining_items=["Stage 1", "Stage 2"],
                project_id="p-ask",
                room_id="r-p-ask-1",
                artifacts=[
                    {
                        "key": "spec",
                        "title": "Spec",
                        "status": "ready",
                        "summary": "Spec summary",
                        "content": "PRIVATE_ARTIFACT_CONTENT_DO_NOT_LEAK",
                    }
                ],
                initial_turn={
                    "action": "ask_operator",
                    "summary_primary": "Clarify target OS",
                    "summary_next": "Answer in chat",
                },
            )
            harness.store.flush_webhook_notifications()
            self.assertEqual(len(received), 2)
            body2 = received[1][2]
            self.assertEqual(body2["notification_type"], "ask_operator")
            self.assertEqual(body2["event_type"], "review_started")
            self.assertEqual(body2["project_id"], "p-ask")
            self.assertEqual(body2["room_id"], "r-p-ask-1")
            self.assertEqual(body2["target_url"], "http://review.example.test:8765/p/p-ask")
            self.assertEqual(body2["room_url"], "http://review.example.test:8765/r/r-p-ask-1")
            self.assertNotIn("PRIVATE_ARTIFACT_CONTENT_DO_NOT_LEAK", json.dumps(body2))

            # Author resumes from `operator_dev` -> Reviewer triggers Entry point #3 (`add_turn` `ask_operator`),
            # then intermediate `done` (`final_review: false`) and project `pause` / `resume` -> ONLY the `ask_operator` fires!
            c.send_project_turn("p-ask", "r-p-ask-1", "author", 1, "Linux confirmed", "Review Stage 1", action="review")
            c.send_project_turn(
                "p-ask",
                "r-p-ask-1",
                "reviewer",
                2,
                "Reviewer needs API compatibility decision",
                "Reply in reviewer chat",
                action="ask_operator",
            )
            harness.store.flush_webhook_notifications()
            self.assertEqual(len(received), 3)
            self.assertEqual(received[2][2]["actor_role"], "reviewer")
            self.assertEqual(received[2][2]["ball"], "operator_rev")
            self.assertEqual(received[2][2]["event_type"], "turn_ask_operator")

            # Intermediate `done` (`final_review: false`) MUST NOT fire `project_completed`!
            p_mid = c.send_project_turn(
                "p-ask",
                "r-p-ask-1",
                "reviewer",
                3,
                "Stage 1 approved",
                "Build Stage 2",
                action="done",
            )
            self.assertEqual(p_mid["project"]["phase"], "developing")
            # `pause` and `resume` MUST NOT fire webhooks!
            c.pause_project("p-ask", reason="Maintenance window")
            c.resume_project("p-ask")
            harness.store.flush_webhook_notifications()
            self.assertEqual(len(received), 3)

            # 4. Entry point #4: `start_project_review` with `action="ask_operator"` -> fires `ask_operator`!
            sv_now = int(c.get_project("p-ask")["state_version"])
            c.start_project_review(
                "p-ask",
                expected_state_version=sv_now,
                done_items=["Stage 1"],
                remaining_items=[],
                final_review=True,
                room_id="r-p-ask-2",
                action="ask_operator",
                summary_primary="Confirm rollout window before final review",
                summary_next="Answer in author chat",
            )
            harness.store.flush_webhook_notifications()
            self.assertEqual(len(received), 4)
            self.assertEqual(received[3][2]["notification_type"], "ask_operator")
            self.assertEqual(received[3][2]["review_number"], 2)

            # Closing a `final_review: true` room WHILE `operator_paused: true` parks in `paused` (NOT completed!) -> MUST NOT fire!
            c.send_project_turn("p-ask", "r-p-ask-2", "author", 1, "Window confirmed", "Final review", action="review")
            c.pause_project("p-ask", reason="Hold final completion")
            paused_done = c.send_project_turn(
                "p-ask",
                "r-p-ask-2",
                "reviewer",
                2,
                "Code approved while paused",
                "Complete after resume",
                action="done",
            )
            self.assertEqual(paused_done["project"]["phase"], "paused")
            self.assertEqual(paused_done["project"]["status"], "active")
            harness.store.flush_webhook_notifications()
            self.assertEqual(len(received), 4)

    def test_pickup_timeout_and_opponent_timeout_emit_distinct_webhook_events(self) -> None:
        """15m pickup_timeout and 4h opponent_timeout emit distinct notification_type and event_seq values once each."""
        now_box = [1_000_000.0]
        received: list[dict[str, Any]] = []

        def fake_sender(
            url: str,
            headers: dict[str, str],
            body: bytes,
            timeout: float,
        ) -> tuple[int, str]:
            payload = json.loads(body.decode("utf-8"))
            self.assertEqual(headers["X-XReview-Event"], payload["notification_type"])
            received.append(payload)
            return 200, "ok"

        with tempfile.TemporaryDirectory() as tmp_str:
            harness = SwappableServerHarness(
                Path(tmp_str) / "wh_timeouts.db",
                clock=lambda: now_box[0],
                pickup_timeout_sec=900.0,
                opponent_timeout_sec=14_400.0,
                notify_webhook_url="http://127.0.0.1:9999/hook",
                webhook_sender=fake_sender,
            )
            self.addCleanup(harness.close)
            c = harness.client(harness.admin_token)

            c.create_project(
                title="Timeout Project",
                goal="Check both timeouts",
                remaining_items=["Stage 1"],
                project_id="p-tmo",
                room_id="r-tmo-1",
                initial_turn={"action": "review", "summary_primary": "Ready", "summary_next": "Review"},
            )

            # Advance 15m + 1s without reviewer claiming -> `pickup_timeout` fires once!
            now_box[0] += 901.0
            harness.store.check_expired_opponent_timeouts()
            harness.store.check_expired_opponent_timeouts()
            harness.store.flush_webhook_notifications()
            self.assertEqual(len(received), 1)
            self.assertEqual(received[0]["notification_type"], "pickup_timeout")
            self.assertEqual(received[0]["event_type"], "pickup_timeout")
            self.assertEqual(received[0]["waiting_role"], "author")
            self.assertEqual(received[0]["silent_role"], "reviewer")
            self.assertIn("15 мин", received[0]["summary"])

            # Advance past 4h -> `opponent_timeout` fires once with a higher `event_seq`!
            now_box[0] += 14_400.0
            harness.store.check_expired_opponent_timeouts()
            harness.store.check_expired_opponent_timeouts()
            harness.store.flush_webhook_notifications()
            self.assertEqual(len(received), 2)
            self.assertEqual(received[1]["notification_type"], "opponent_timeout")
            self.assertEqual(received[1]["event_type"], "opponent_timeout")
            self.assertGreater(received[1]["event_seq"], received[0]["event_seq"])
            self.assertIn("4 ч", received[1]["summary"])

    def test_project_completion_by_reviewer_and_by_author_fire_once_and_idempotent_replays_do_not_duplicate(
        self,
    ) -> None:
        """Both project_approved and project_closed_by_author fire once; request_id replays and rolled-back turns emit 0 duplicates."""
        received: list[dict[str, Any]] = []

        def fake_sender(
            url: str,
            headers: dict[str, str],
            body: bytes,
            timeout: float,
        ) -> tuple[int, str]:
            received.append(json.loads(body.decode("utf-8")))
            return 200, "ok"

        with tempfile.TemporaryDirectory() as tmp_str:
            harness = SwappableServerHarness(
                Path(tmp_str) / "wh_complete.db",
                notify_webhook_url="http://127.0.0.1:9999/hook",
                webhook_sender=fake_sender,
            )
            self.addCleanup(harness.close)
            c = harness.client(harness.admin_token)

            sha_a = "aaaa111122223333444455556666777788889999"
            sha_b = "bbbb999988887777666655554444333322221111"

            # 1. Project completed by reviewer (`project_approved`), preceded by a rolled-back `409 commit_mismatch`:
            c.create_project(
                title="Reviewer Approved Project",
                goal="Ship verified release",
                done_items=["Impl"],
                remaining_items=[],
                final_review=True,
                project_id="p-rev-fin",
                room_id="r-rev-fin",
                head_commit=sha_b,
                artifacts=[{"key": "bin", "title": "Binary", "status": "ready", "summary": "Ready."}],
                initial_turn={"action": "review", "summary_primary": "Shipped B", "summary_next": "Approve"},
            )
            with self.assertRaises(RemoteAPIError) as ctx_409:
                c.send_project_turn(
                    "p-rev-fin",
                    "r-rev-fin",
                    "reviewer",
                    1,
                    "Wrong SHA",
                    "Done",
                    action="done",
                    reviewed_commit=sha_a,
                )
            self.assertEqual(ctx_409.exception.status, 409)
            harness.store.flush_webhook_notifications()
            self.assertEqual(len(received), 0)
            self.assertEqual(harness.store.list_webhook_notifications(), [])

            for _ in range(2):
                c.send_project_turn(
                    "p-rev-fin",
                    "r-rev-fin",
                    "reviewer",
                    1,
                    "Verified and approved on B",
                    "Completed",
                    action="done",
                    reviewed_commit=sha_b,
                    request_id="req-rev-final-done",
                )
            harness.store.flush_webhook_notifications()
            self.assertEqual(len(received), 1)
            self.assertEqual(received[0]["notification_type"], "project_completed")
            self.assertEqual(received[0]["event_type"], "project_approved")
            self.assertEqual(received[0]["actor_role"], "reviewer")
            self.assertEqual(received[0]["completed_by"], "reviewer")
            self.assertTrue(received[0]["approved_by_reviewer"])
            self.assertEqual(received[0]["summary"], "Verified and approved on B")

            # 2. Project completed by author between reviews (`project_closed_by_author`) + idempotent replay:
            p_auth = c.create_project(
                title="Author Closed Project",
                goal="Close after review",
                remaining_items=["Stage 1"],
                project_id="p-auth-fin",
            )
            sv_auth = int(p_auth["state_version"])
            for _ in range(2):
                c.complete_project(
                    "p-auth-fin",
                    actor="author",
                    expected_state_version=sv_auth,
                    summary_primary="Closed cleanly by author",
                    done_items=["Stage 1"],
                    remaining_items=[],
                    request_id="req-auth-complete",
                )
            harness.store.flush_webhook_notifications()
            self.assertEqual(len(received), 2)
            self.assertEqual(received[1]["notification_type"], "project_completed")
            self.assertEqual(received[1]["event_type"], "project_closed_by_author")
            self.assertEqual(received[1]["actor_role"], "author")
            self.assertEqual(received[1]["completed_by"], "developer")
            self.assertFalse(received[1]["approved_by_reviewer"])
            self.assertEqual(received[1]["summary"], "Closed cleanly by author")

    def test_post_commit_isolation_retries_restart_persistence_and_exhaustion(self) -> None:
        """Delivery runs outside SQLite tx without blocking API; retries survive restart; permanent failures cap at max_attempts."""
        now_box = [2_000_000.0]
        db_dir_tmp = tempfile.TemporaryDirectory()
        self.addCleanup(db_dir_tmp.cleanup)
        db_path = Path(db_dir_tmp.name) / "wh_retry.db"

        in_sender_event = threading.Event()
        release_sender_event = threading.Event()
        saw_committed_turn_in_separate_conn: list[bool] = []
        attempts_log: list[tuple[str, int]] = []

        def flaky_sender_phase1(
            url: str,
            headers: dict[str, str],
            body: bytes,
            timeout: float,
        ) -> tuple[int, str]:
            payload = json.loads(body.decode("utf-8"))
            ev_seq = int(payload["event_seq"])
            attempts_log.append((url, ev_seq))
            # Prove the SQLite transaction is ALREADY committed before `webhook_sender` runs:
            probe_conn = sqlite3.connect(str(db_path))
            try:
                row = probe_conn.execute(
                    "SELECT ball FROM rooms WHERE room_id = 'r-iso'"
                ).fetchone()
                saw_committed_turn_in_separate_conn.append(
                    row is not None and row[0] == "operator_dev"
                )
            finally:
                probe_conn.close()
            in_sender_event.set()
            release_sender_event.wait(timeout=2.0)
            return 503, "temporary outage before restart"

        harness = SwappableServerHarness(
            db_path,
            clock=lambda: now_box[0],
            notify_webhook_url="http://127.0.0.1:9001/down",
            notify_webhook_max_attempts=3,
            notify_webhook_retry_base_sec=10.0,
            webhook_sender=flaky_sender_phase1,
        )
        self.addCleanup(harness.close)
        c = harness.client(harness.admin_token)

        # `create_room` with `ask_operator` MUST return immediately even while `flaky_sender_phase1` is blocked!
        t0 = time.monotonic()
        c.create_room(
            title="Non-blocking post-commit room",
            room_id="r-iso",
            initial_turn={
                "action": "ask_operator",
                "summary_primary": "Question 1",
                "summary_next": "Answer",
            },
        )
        elapsed_api = time.monotonic() - t0
        self.assertLess(elapsed_api, 0.5)
        self.assertTrue(in_sender_event.wait(timeout=2.0))
        self.assertEqual(saw_committed_turn_in_separate_conn, [True])

        # Unblock attempt #1 (returns 503 -> scheduled for `now + 10.0`, status='pending', attempts=1):
        release_sender_event.set()
        deadline_wait = time.monotonic() + 2.0
        while time.monotonic() < deadline_wait:
            rows_now = harness.store.list_webhook_notifications()
            if rows_now and rows_now[0]["attempts"] == 1 and rows_now[0]["status"] == "pending":
                break
            time.sleep(0.02)
        rows_mid = harness.store.list_webhook_notifications()
        self.assertEqual(len(rows_mid), 1)
        self.assertEqual(rows_mid[0]["status"], "pending")
        self.assertEqual(rows_mid[0]["attempts"], 1)
        self.assertIn("HTTP 503", rows_mid[0]["last_error"])

        # Simulate server restart onto a healthy receiver URL after backoff expires:
        now_box[0] += 15.0
        delivered_after_restart: list[tuple[str, dict[str, Any]]] = []

        def healthy_sender_phase2(
            url: str,
            headers: dict[str, str],
            body: bytes,
            timeout: float,
        ) -> tuple[int, str]:
            delivered_after_restart.append((url, json.loads(body.decode("utf-8"))))
            return 200, "ok"

        harness.restart(
            clock=lambda: now_box[0],
            notify_webhook_url="http://127.0.0.1:9002/healthy",
            public_base_url="http://new-host.example.test:8765",
            webhook_sender=healthy_sender_phase2,
        )
        harness.store.flush_webhook_notifications()
        self.assertEqual(len(delivered_after_restart), 1)
        self.assertEqual(delivered_after_restart[0][0], "http://127.0.0.1:9002/healthy")
        self.assertEqual(
            delivered_after_restart[0][1]["target_url"],
            "http://new-host.example.test:8765/r/r-iso",
        )
        rows_delivered = harness.store.list_webhook_notifications()
        self.assertEqual(rows_delivered[0]["status"], "delivered")
        self.assertEqual(rows_delivered[0]["attempts"], 2)

        # Second restart MUST NOT re-send already-`delivered` notification!
        harness.restart(clock=lambda: now_box[0], webhook_sender=healthy_sender_phase2)
        harness.store.flush_webhook_notifications()
        self.assertEqual(len(delivered_after_restart), 1)

        # Now test permanent receiver outage (`ConnectionRefusedError` across all 3 attempts -> `failed`, room still works!):
        dead_calls = [0]

        def dead_sender(
            url: str,
            headers: dict[str, str],
            body: bytes,
            timeout: float,
        ) -> tuple[int, str]:
            dead_calls[0] += 1
            raise ConnectionRefusedError("receiver unreachable")

        harness.restart(clock=lambda: now_box[0], webhook_sender=dead_sender)
        c2 = harness.client(harness.admin_token)
        c2.create_room(
            title="Dead receiver room",
            room_id="r-dead-wh",
            initial_turn={
                "action": "ask_operator",
                "summary_primary": "Question while webhook down",
                "summary_next": "Still works",
            },
        )
        for step in range(4):
            harness.store.flush_webhook_notifications()
            now_box[0] += 120.0
        self.assertEqual(dead_calls[0], 3)
        rows_all = harness.store.list_webhook_notifications()
        dead_row = [r for r in rows_all if r["room_id"] == "r-dead-wh"][0]
        self.assertEqual(dead_row["status"], "failed")
        self.assertEqual(dead_row["attempts"], 3)
        self.assertIn("ConnectionRefusedError", dead_row["last_error"])

        # Restarting again does not re-attempt exhausted `failed` row, and normal turns on `r-dead-wh` succeed:
        harness.restart(clock=lambda: now_box[0], webhook_sender=dead_sender)
        harness.store.flush_webhook_notifications()
        self.assertEqual(dead_calls[0], 3)
        resumed = harness.client(harness.admin_token).send_turn(
            "r-dead-wh",
            "author",
            1,
            "Operator answered in chat",
            "Proceed to review",
            action="review",
        )
        self.assertEqual(resumed["room"]["ball"], "reviewer")

    def test_default_http_webhook_sender_wire_protocol_redirect_rejection_and_timeout_over_socketpair(
        self,
    ) -> None:
        """Exercise real `_default_webhook_sender` HTTP/1.1 wire bytes over AF_UNIX socketpair (200, 302 redirect, 503, timeout)."""

        def run_wire_case(server_handler: Any, timeout: float = 1.0) -> tuple[int, str]:
            client_sock, server_sock = socket.socketpair()
            t = threading.Thread(target=server_handler, args=(server_sock,), daemon=True)
            t.start()

            def fake_connect(conn_self: http.client.HTTPConnection) -> None:
                if conn_self.timeout is not None:
                    client_sock.settimeout(conn_self.timeout)
                conn_self.sock = client_sock

            try:
                with (
                    patch.dict("os.environ", {"NO_PROXY": "*", "no_proxy": "*"}, clear=False),
                    patch.object(http.client.HTTPConnection, "connect", fake_connect),
                ):
                    return _default_webhook_sender(
                        "http://webhook.local.test:9000/notify",
                        {
                            "Content-Type": "application/json; charset=utf-8",
                            "X-XReview-Event": "ask_operator",
                            "X-XReview-Delivery-Seq": "7",
                            "Connection": "close",
                        },
                        b'{"event_seq":7}',
                        timeout=timeout,
                    )
            finally:
                try:
                    client_sock.close()
                except OSError:
                    pass
                t.join(timeout=1.0)

        def read_full_http_request(srv: socket.socket) -> bytes:
            buf = bytearray()
            while b"\r\n\r\n" not in buf:
                chunk = srv.recv(4096)
                if not chunk:
                    break
                buf.extend(chunk)
            if b"\r\n\r\n" in buf:
                head_raw, rest = bytes(buf).split(b"\r\n\r\n", 1)
                clen = 0
                for line in head_raw.decode("iso-8859-1").split("\r\n")[1:]:
                    if line.lower().startswith("content-length:"):
                        clen = int(line.split(":", 1)[1].strip())
                while len(rest) < clen:
                    chunk = srv.recv(4096)
                    if not chunk:
                        break
                    buf.extend(chunk)
                    rest += chunk
            return bytes(buf)

        # 1. 200 OK wire request inspection:
        captured_req_bytes: list[bytes] = []

        def handle_200(srv: socket.socket) -> None:
            try:
                srv.settimeout(1.0)
                captured_req_bytes.append(read_full_http_request(srv))
                srv.sendall(b"HTTP/1.1 200 OK\r\nContent-Length: 2\r\nConnection: close\r\n\r\nok")
            finally:
                srv.close()

        st_ok, snip_ok = run_wire_case(handle_200)
        self.assertEqual((st_ok, snip_ok), (200, "ok"))
        raw_req_str = captured_req_bytes[0].decode("utf-8", errors="replace")
        self.assertIn("POST /notify HTTP/1.1\r\n", raw_req_str)
        self.assertIn("X-Xreview-Event: ask_operator", raw_req_str)
        self.assertIn('{"event_seq":7}', raw_req_str)

        # 2. 302 redirect MUST NOT be followed (returns status 302 directly):
        def handle_302(srv: socket.socket) -> None:
            try:
                srv.settimeout(1.0)
                read_full_http_request(srv)
                srv.sendall(
                    b"HTTP/1.1 302 Found\r\n"
                    b"Location: http://127.0.0.1:8765/api/rooms\r\n"
                    b"Content-Length: 8\r\n"
                    b"Connection: close\r\n\r\nredirect"
                )
            finally:
                srv.close()

        st_302, snip_302 = run_wire_case(handle_302)
        self.assertEqual(st_302, 302)
        self.assertEqual(snip_302, "redirect")

        # 3. 503 error returns status + body snippet cleanly without unclosed socket warnings:
        def handle_503(srv: socket.socket) -> None:
            try:
                srv.settimeout(1.0)
                read_full_http_request(srv)
                srv.sendall(
                    b"HTTP/1.1 503 Service Unavailable\r\n"
                    b"Content-Length: 19\r\n"
                    b"Connection: close\r\n\r\nupstream overloaded"
                )
            finally:
                srv.close()

        self.assertEqual(run_wire_case(handle_503), (503, "upstream overloaded"))

        # 4. Hanging server times out promptly at `timeout=0.08`:
        stop_hang = threading.Event()

        def handle_hang(srv: socket.socket) -> None:
            try:
                srv.settimeout(1.0)
                srv.recv(4096)
                stop_hang.wait(timeout=0.5)
            except OSError:
                pass
            finally:
                srv.close()

        try:
            with self.assertRaises((TimeoutError, OSError)):
                run_wire_case(handle_hang, timeout=0.08)
        finally:
            stop_hang.set()

        # 5. `xreview.server.main` rejects invalid webhook URL schemes cleanly with exit code 2 (even with blank env vars):
        with tempfile.TemporaryDirectory() as tmp_str:
            err_buf = io.StringIO()
            with (
                patch.dict(
                    "os.environ",
                    {
                        "XREVIEW_NOTIFY_WEBHOOK_TIMEOUT": "",
                        "XREVIEW_NOTIFY_WEBHOOK_MAX_ATTEMPTS": "",
                    },
                    clear=False,
                ),
                patch("sys.stderr", err_buf),
                self.assertRaises(SystemExit) as ctx_bad_url,
            ):
                xreview_server.main(
                    [
                        "--db",
                        str(Path(tmp_str) / "bad.db"),
                        "--notify-webhook-url",
                        "ftp://invalid.example.test/hook",
                    ]
                )
            self.assertEqual(ctx_bad_url.exception.code, 2)
            self.assertIn("notify_webhook_url", err_buf.getvalue())


if __name__ == "__main__":
    unittest.main()
