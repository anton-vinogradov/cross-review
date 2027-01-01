"""Tests for post-commit outbound HTTP operator notifications (webhooks), retry/restart durability, and isolation."""

from __future__ import annotations

import contextlib
import http.client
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
from typing import Any, Callable
from unittest.mock import patch
import unittest

from tests.helpers import SwappableServerHarness
from xreview import server as xreview_server
from xreview.client import RemoteAPIError
from xreview.store import ReviewStore, _default_webhook_sender


def _isolated_server_env(**overrides: str) -> dict[str, str]:
    """Return a copy of os.environ without inherited XREVIEW_* service variables."""
    env = {k: v for k, v in os.environ.items() if not k.startswith("XREVIEW_")}
    env.update(overrides)
    return env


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

        with contextlib.ExitStack() as stack:
            tmp_str = stack.enter_context(tempfile.TemporaryDirectory())
            harness = SwappableServerHarness(
                Path(tmp_str) / "wh_filter.db",
                require_write_auth=True,
                notify_webhook_url="http://127.0.0.1:9999/hook",
                public_base_url="http://review.example.test:8765/",
                webhook_sender=fake_sender,
            )
            stack.callback(harness.close)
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

        with contextlib.ExitStack() as stack:
            tmp_str = stack.enter_context(tempfile.TemporaryDirectory())
            harness = SwappableServerHarness(
                Path(tmp_str) / "wh_timeouts.db",
                clock=lambda: now_box[0],
                pickup_timeout_sec=900.0,
                opponent_timeout_sec=14_400.0,
                notify_webhook_url="http://127.0.0.1:9999/hook",
                webhook_sender=fake_sender,
            )
            stack.callback(harness.close)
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

        with contextlib.ExitStack() as stack:
            tmp_str = stack.enter_context(tempfile.TemporaryDirectory())
            harness = SwappableServerHarness(
                Path(tmp_str) / "wh_complete.db",
                notify_webhook_url="http://127.0.0.1:9999/hook",
                webhook_sender=fake_sender,
            )
            stack.callback(harness.close)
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
        self.assertEqual((st_ok, snip_ok), (200, ""))
        raw_req_str = captured_req_bytes[0].decode("utf-8", errors="replace")
        self.assertIn("POST /notify HTTP/1.1\r\n", raw_req_str)
        self.assertIn("X-XReview-Event: ask_operator", raw_req_str)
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

        # 5. `xreview.server.main` rejects invalid webhook URL schemes cleanly with exit code 2 (even with blank env vars),
        #    and leaves any outer inherited `XREVIEW_ADMIN_TOKEN_FILE` untouched when isolated:
        with tempfile.TemporaryDirectory() as tmp_str:
            tmp_root = Path(tmp_str)
            outer_token = tmp_root / "outer_service_env" / "admin.token"
            err_buf = io.StringIO()
            with patch.dict(
                "os.environ",
                {
                    "XREVIEW_ADMIN_TOKEN_FILE": str(outer_token),
                    "XREVIEW_REQUIRE_AUTH": "true",
                },
                clear=False,
            ):
                with (
                    patch.dict(
                        "os.environ",
                        _isolated_server_env(
                            XREVIEW_NOTIFY_WEBHOOK_TIMEOUT="",
                            XREVIEW_NOTIFY_WEBHOOK_MAX_ATTEMPTS="",
                        ),
                        clear=True,
                    ),
                    patch("sys.stderr", err_buf),
                    self.assertRaises(SystemExit) as ctx_bad_url,
                ):
                    xreview_server.main(
                        [
                            "--db",
                            str(tmp_root / "bad.db"),
                            "--notify-webhook-url",
                            "ftp://invalid.example.test/hook",
                        ]
                    )
            self.assertEqual(ctx_bad_url.exception.code, 2)
            self.assertIn("notify_webhook_url", err_buf.getvalue())
            self.assertFalse(outer_token.exists())
            self.assertFalse(outer_token.parent.exists())

    def test_stale_lease_holder_cannot_overwrite_delivered_or_trigger_third_post(self) -> None:
        """Review #7 P1 #1: late 503 from expired attempt #1 must not revert attempt #2's 204 delivered state or fire #3."""
        now_box = [3_000_000.0]
        tmp_dir = tempfile.TemporaryDirectory()
        self.addCleanup(tmp_dir.cleanup)
        db_path = Path(tmp_dir.name) / "lease_race.db"

        s1_in_flight = threading.Event()
        s1_release = threading.Event()
        posts_by_store: list[str] = []

        def sender_store1(
            url: str,
            headers: dict[str, str],
            body: bytes,
            timeout: float,
        ) -> tuple[int, str]:
            posts_by_store.append("store1")
            s1_in_flight.set()
            s1_release.wait(timeout=3.0)
            return 503, "late failure from expired lease"

        def sender_store2(
            url: str,
            headers: dict[str, str],
            body: bytes,
            timeout: float,
        ) -> tuple[int, str]:
            posts_by_store.append("store2")
            return 204, ""

        store1 = ReviewStore(
            db_path,
            clock=lambda: now_box[0],
            notify_webhook_url="http://127.0.0.1:9100/hook",
            notify_webhook_timeout_sec=1.0,
            notify_webhook_max_attempts=2,
            notify_webhook_retry_base_sec=1.0,
            webhook_sender=sender_store1,
            start_webhook_worker=False,
        )
        store2 = ReviewStore(
            db_path,
            clock=lambda: now_box[0],
            notify_webhook_url="http://127.0.0.1:9100/hook",
            notify_webhook_timeout_sec=1.0,
            notify_webhook_max_attempts=2,
            notify_webhook_retry_base_sec=1.0,
            webhook_sender=sender_store2,
            start_webhook_worker=False,
        )
        self.addCleanup(store1.close)
        self.addCleanup(store2.close)

        store1.create_room(
            {
                "title": "Lease race room",
                "room_id": "r-lease",
                "initial_turn": {
                    "action": "ask_operator",
                    "summary_primary": "Need input",
                    "summary_next": "Reply",
                },
            }
        )
        t1 = threading.Thread(target=store1.flush_webhook_notifications, daemon=True)
        t1.start()
        self.assertTrue(s1_in_flight.wait(timeout=2.0))

        # Expire store1's lease (`lease_duration = max(5.0, 1.0 + 5.0) = 6.0`), let store2 reclaim and deliver 204:
        now_box[0] += 10.0
        self.assertEqual(store2.flush_webhook_notifications(), 1)
        row_after_s2 = store2.list_webhook_notifications()[0]
        self.assertEqual(row_after_s2["status"], "delivered")
        self.assertEqual(row_after_s2["attempts"], 2)
        delivered_ts = row_after_s2["delivered_at"]
        self.assertIsNotNone(delivered_ts)

        # Now release store1's late 503 response -> MUST NOT overwrite `delivered` or trigger a 3rd POST!
        s1_release.set()
        t1.join(timeout=2.0)
        now_box[0] += 30.0
        self.assertEqual(store1.flush_webhook_notifications(), 0)
        self.assertEqual(store2.flush_webhook_notifications(), 0)

        final_row = store2.list_webhook_notifications()[0]
        self.assertEqual(final_row["status"], "delivered")
        self.assertEqual(final_row["attempts"], 2)
        self.assertEqual(final_row["delivered_at"], delivered_ts)
        self.assertEqual(posts_by_store, ["store1", "store2"])

    def test_trickle_headers_and_body_obey_total_timeout_and_202_with_hanging_body_succeeds(self) -> None:
        """Review #7 P1 #2: trickling headers/body obey total 120ms deadline; timely 202 with stalled body succeeds without retry."""

        def call_wire(
            server_fn: Any,
            timeout: float = 0.12,
            url: str = "http://wh.local:9000/h?a=1&b=2",
            stop_server: threading.Event | None = None,
        ) -> tuple[int, str]:
            client_sock, server_sock = socket.socketpair()
            th = threading.Thread(target=server_fn, args=(server_sock,), daemon=True)
            th.start()

            def fake_connect(conn_self: http.client.HTTPConnection) -> None:
                conn_self.sock = client_sock

            try:
                with patch.object(http.client.HTTPConnection, "connect", fake_connect):
                    return _default_webhook_sender(
                        url,
                        {"Content-Type": "application/json", "Connection": "close"},
                        b'{"ok":true}',
                        timeout=timeout,
                    )
            finally:
                if stop_server is not None:
                    stop_server.set()
                try:
                    client_sock.close()
                except OSError:
                    pass
                th.join(timeout=1.0)

        # 1. Server trickles 10 header lines every 35ms (350ms total) against 120ms limit -> MUST time out in 100..280ms!
        def make_trickle_headers(
            stop_flag: threading.Event,
        ) -> Callable[[socket.socket], None]:
            def _serve(srv: socket.socket) -> None:
                try:
                    srv.settimeout(1.0)
                    srv.recv(4096)
                    srv.sendall(b"HTTP/1.1 200 OK\r\n")
                    for idx in range(10):
                        if stop_flag.wait(0.035):
                            break
                        srv.sendall(f"X-Pad-{idx}: slow\r\n".encode("ascii"))
                except OSError:
                    pass
                finally:
                    srv.close()

            return _serve

        stop_ev1 = threading.Event()
        t0 = time.monotonic()
        with self.assertRaises(TimeoutError):
            call_wire(make_trickle_headers(stop_ev1), timeout=0.12, stop_server=stop_ev1)
        elapsed_1 = time.monotonic() - t0
        self.assertGreaterEqual(elapsed_1, 0.10)
        self.assertLess(elapsed_1, 0.28)

        # 2. Timely 202 Accepted status + headers whose body hangs for 400ms -> MUST succeed immediately in < 100ms,
        #    and preserve both parentheses and matrix `;params` in the HTTP request target URI!
        for target_url, expected_request_line in (
            ("http://wh.local:9000/team(ops)?a=1&b=2", "POST /team(ops)?a=1&b=2 HTTP/1.1"),
            (
                "http://example.test/notify;channel=urgent?a=2&b=3",
                "POST /notify;channel=urgent?a=2&b=3 HTTP/1.1",
            ),
        ):
            stop_202 = threading.Event()
            seen_uri: list[str] = []

            def fast_202_stalled_body(
                srv: socket.socket,
                _stop: threading.Event = stop_202,
                _seen: list[str] = seen_uri,
            ) -> None:
                try:
                    srv.settimeout(1.0)
                    req_raw = srv.recv(4096).decode("iso-8859-1", errors="replace")
                    _seen.append(req_raw.splitlines()[0] if req_raw else "")
                    srv.sendall(b"HTTP/1.1 202 Accepted\r\nContent-Length: 100\r\n\r\n")
                    _stop.wait(0.4)
                except OSError:
                    pass
                finally:
                    srv.close()

            t0_202 = time.monotonic()
            st_202, _ = call_wire(
                fast_202_stalled_body,
                timeout=0.12,
                url=target_url,
                stop_server=stop_202,
            )
            self.assertEqual(st_202, 202)
            self.assertLess(time.monotonic() - t0_202, 0.10)
            self.assertEqual(seen_uri, [expected_request_line])

        # 3. 503 with trickling body every 35ms against 120ms limit -> returns 503 within < 280ms, and next event delivers!
        stop_503 = threading.Event()

        def trickle_503_body(srv: socket.socket) -> None:
            try:
                srv.settimeout(1.0)
                srv.recv(4096)
                srv.sendall(b"HTTP/1.1 503 Service Unavailable\r\nContent-Length: 200\r\n\r\n")
                for _ in range(10):
                    if stop_503.wait(0.035):
                        break
                    srv.sendall(b"slow-chunk-")
            except OSError:
                pass
            finally:
                srv.close()

        t0_503 = time.monotonic()
        st_503, _ = call_wire(trickle_503_body, timeout=0.12, stop_server=stop_503)
        self.assertEqual(st_503, 503)
        self.assertLess(time.monotonic() - t0_503, 0.28)

        # 4. End-to-end queue over two real socketpairs: event #1 genuinely times out (`TimeoutError` -> stays `pending`
        #    with `attempts == 1`), while event #2 delivers immediately (`delivered` with `attempts == 1`) preserving `;params`:
        with tempfile.TemporaryDirectory() as tmp_q:
            seen_fast_req_lines: list[str] = []
            req_idx = [0]

            def fast_204_peer(srv: socket.socket) -> None:
                try:
                    srv.settimeout(1.0)
                    req_raw = srv.recv(8192).decode("iso-8859-1", errors="replace")
                    seen_fast_req_lines.append(req_raw.splitlines()[0] if req_raw else "")
                    srv.sendall(b"HTTP/1.1 204 No Content\r\nConnection: close\r\n\r\n")
                except OSError:
                    pass
                finally:
                    srv.close()

            def slow_then_fast_wire_sender(
                url: str,
                headers: dict[str, str],
                body: bytes,
                timeout: float,
            ) -> tuple[int, str]:
                req_idx[0] += 1
                if req_idx[0] == 1:
                    se1 = threading.Event()
                    return call_wire(
                        make_trickle_headers(se1),
                        timeout=timeout,
                        url=url,
                        stop_server=se1,
                    )
                se2 = threading.Event()
                return call_wire(
                    fast_204_peer,
                    timeout=timeout,
                    url=url,
                    stop_server=se2,
                )

            st_q = ReviewStore(
                Path(tmp_q) / "q.db",
                notify_webhook_url="http://example.test/notify;channel=urgent?a=2&b=3",
                notify_webhook_timeout_sec=0.12,
                notify_webhook_retry_base_sec=30.0,
                webhook_sender=slow_then_fast_wire_sender,
                start_webhook_worker=False,
            )
            try:
                st_q.create_room(
                    {
                        "title": "Slow event 1",
                        "room_id": "r-q1",
                        "initial_turn": {"action": "ask_operator", "summary_primary": "Q1", "summary_next": "A1"},
                    }
                )
                st_q.create_room(
                    {
                        "title": "Fast event 2",
                        "room_id": "r-q2",
                        "initial_turn": {"action": "ask_operator", "summary_primary": "Q2", "summary_next": "A2"},
                    }
                )
                t0_q = time.monotonic()
                st_q.flush_webhook_notifications()
                elapsed_q = time.monotonic() - t0_q
                self.assertGreaterEqual(elapsed_q, 0.10)
                self.assertLess(elapsed_q, 0.40)
                self.assertEqual(
                    seen_fast_req_lines,
                    ["POST /notify;channel=urgent?a=2&b=3 HTTP/1.1"],
                )
                rows_by_room = {
                    row["room_id"]: row for row in st_q.list_webhook_notifications()
                }
                self.assertEqual(set(rows_by_room.keys()), {"r-q1", "r-q2"})
                self.assertEqual(rows_by_room["r-q1"]["status"], "pending")
                self.assertEqual(rows_by_room["r-q1"]["attempts"], 1)
                self.assertIsNone(rows_by_room["r-q1"]["delivered_at"])
                self.assertIn("TimeoutError", rows_by_room["r-q1"]["last_error"])

                self.assertEqual(rows_by_room["r-q2"]["status"], "delivered")
                self.assertEqual(rows_by_room["r-q2"]["attempts"], 1)
                self.assertIsNotNone(rows_by_room["r-q2"]["delivered_at"])
                self.assertEqual(rows_by_room["r-q2"]["last_error"], "")
            finally:
                st_q.close()

    def test_reduced_max_attempts_on_restart_and_expired_final_lease_transition_to_failed_with_error_log(
        self,
    ) -> None:
        """Review #7 P2 #3: lowering max_attempts prevents extra retry on pending rows; expired final sending logs error."""
        now_box = [4_000_000.0]
        tmp_dir = tempfile.TemporaryDirectory()
        self.addCleanup(tmp_dir.cleanup)
        db_path = Path(tmp_dir.name) / "max_att.db"

        calls = [0]

        def fail_sender(url: str, headers: dict[str, str], body: bytes, timeout: float) -> tuple[int, str]:
            calls[0] += 1
            return 503, "down"

        store_a = ReviewStore(
            db_path,
            clock=lambda: now_box[0],
            notify_webhook_url="http://127.0.0.1:9200/hook",
            notify_webhook_max_attempts=3,
            notify_webhook_retry_base_sec=5.0,
            webhook_sender=fail_sender,
            start_webhook_worker=False,
        )
        store_a.create_room(
            {
                "title": "Max attempts room",
                "room_id": "r-max1",
                "initial_turn": {"action": "ask_operator", "summary_primary": "Q", "summary_next": "A"},
            }
        )
        store_a.flush_webhook_notifications()
        self.assertEqual(calls[0], 1)
        self.assertEqual(store_a.list_webhook_notifications()[0]["status"], "pending")
        store_a.close()

        # Restart with `notify_webhook_max_attempts=1`: MUST NOT send a 2nd POST, MUST mark `failed` and log error!
        now_box[0] += 20.0
        store_b = ReviewStore(
            db_path,
            clock=lambda: now_box[0],
            notify_webhook_url="http://127.0.0.1:9200/hook",
            notify_webhook_max_attempts=1,
            webhook_sender=fail_sender,
            start_webhook_worker=False,
        )
        self.addCleanup(store_b.close)
        with self.assertLogs("xreview.store", level="ERROR") as cm_pending:
            store_b.flush_webhook_notifications()
        self.assertEqual(calls[0], 1)
        self.assertEqual(store_b.list_webhook_notifications()[0]["status"], "failed")
        self.assertTrue(any("webhook_delivery_failed" in line for line in cm_pending.output))

        # Simulate crash during final attempt (`status='sending'`, `attempts=1 == max_attempts`, expired `claiming_until`):
        store_b.create_room(
            {
                "title": "Crashed sending room",
                "room_id": "r-crash-send",
                "initial_turn": {"action": "ask_operator", "summary_primary": "Q2", "summary_next": "A2"},
            }
        )
        raw_conn = sqlite3.connect(str(db_path))
        raw_conn.execute(
            """
            UPDATE webhook_notifications
            SET status = 'sending', attempts = 1, claiming_until = ?, last_error = ''
            WHERE room_id = 'r-crash-send'
            """,
            (now_box[0] - 1.0,),
        )
        raw_conn.commit()
        raw_conn.close()

        with self.assertLogs("xreview.store", level="ERROR") as cm_sending:
            store_b.flush_webhook_notifications()
        self.assertEqual(calls[0], 1)
        crashed_row = [r for r in store_b.list_webhook_notifications() if r["room_id"] == "r-crash-send"][0]
        self.assertEqual(crashed_row["status"], "failed")
        self.assertIn("interrupted before delivery confirmation", crashed_row["last_error"])
        self.assertTrue(
            any(
                "webhook_delivery_failed" in line and "attempts=1" in line
                for line in cm_sending.output
            )
        )

    def test_failed_server_bind_does_not_drain_queue_and_close_while_db_locked_consumes_zero_attempts(
        self,
    ) -> None:
        """Review #7 P2 #4: failed port bind sends 0 queued webhooks; close() while BEGIN IMMEDIATE blocked sends 0 POSTs."""
        tmp_dir = tempfile.TemporaryDirectory()
        self.addCleanup(tmp_dir.cleanup)
        db_path = Path(tmp_dir.name) / "lifecycle.db"

        # Seed 1 pending webhook row without starting worker:
        seed = ReviewStore(
            db_path,
            notify_webhook_url="http://127.0.0.1:9300/old-hook",
            start_webhook_worker=False,
        )
        seed.create_room(
            {
                "title": "Queued before failed startup",
                "room_id": "r-pre",
                "initial_turn": {"action": "ask_operator", "summary_primary": "Q", "summary_next": "A"},
            }
        )
        seed.close()

        # 1. `xreview.server.main` fails in `create_http_server` (`Address already in use`) -> 0 HTTP sends,
        #    leaves outer `XREVIEW_ADMIN_TOKEN_FILE` untouched, and does not write a new `--admin-token-file` before bind succeeds!
        sent_on_failed_bind: list[str] = []
        outer_service_token = Path(tmp_dir.name) / "outer_service_dir" / "untouched.token"
        aborted_bind_token = Path(tmp_dir.name) / "aborted_bind_dir" / "aborted.token"

        def spy_sender(url: str, headers: dict[str, str], body: bytes, timeout: float) -> tuple[int, str]:
            sent_on_failed_bind.append(url)
            return 200, ""

        with patch.dict(
            "os.environ",
            {
                "XREVIEW_ADMIN_TOKEN_FILE": str(outer_service_token),
                "XREVIEW_REQUIRE_AUTH": "true",
            },
            clear=False,
        ):
            with (
                patch.dict("os.environ", _isolated_server_env(), clear=True),
                patch("xreview.store._default_webhook_sender", spy_sender),
                patch(
                    "xreview.server.create_http_server",
                    side_effect=OSError(48, "Address already in use"),
                ),
                self.assertRaises(OSError),
            ):
                xreview_server.main(
                    [
                        "--db",
                        str(db_path),
                        "--admin-token-file",
                        str(aborted_bind_token),
                        "--notify-webhook-url",
                        "http://127.0.0.1:9301/aborted-startup-hook",
                    ]
                )
        time.sleep(0.08)
        self.assertEqual(sent_on_failed_bind, [])
        self.assertFalse(outer_service_token.exists())
        self.assertFalse(outer_service_token.parent.exists())
        self.assertFalse(aborted_bind_token.exists())
        self.assertFalse(aborted_bind_token.parent.exists())

        # 2. Hold SQLite write lock (`BEGIN IMMEDIATE`), trigger drain + `store.close()`, then release DB lock -> 0 POSTs, 0 attempts!
        post_after_close: list[str] = []
        entered_sender_lock_test = threading.Event()

        def spy_after_close(url: str, headers: dict[str, str], body: bytes, timeout: float) -> tuple[int, str]:
            post_after_close.append(url)
            entered_sender_lock_test.set()
            return 200, ""

        store_lock_test = ReviewStore(
            db_path,
            notify_webhook_url="http://127.0.0.1:9302/live-hook",
            webhook_sender=spy_after_close,
            start_webhook_worker=False,
        )
        blocker_conn = sqlite3.connect(str(db_path), timeout=30.0, isolation_level=None)
        blocker_conn.execute("BEGIN IMMEDIATE")
        try:
            drain_th = threading.Thread(target=store_lock_test.flush_webhook_notifications, daemon=True)
            drain_th.start()
            time.sleep(0.08)
            store_lock_test.close()
        finally:
            blocker_conn.execute("ROLLBACK")
            blocker_conn.close()
        drain_th.join(timeout=2.0)
        self.assertFalse(entered_sender_lock_test.is_set())
        self.assertEqual(post_after_close, [])

        verify_store = ReviewStore(db_path, start_webhook_worker=False)
        self.addCleanup(verify_store.close)
        row_preserved = verify_store.list_webhook_notifications()[0]
        self.assertEqual(row_preserved["status"], "pending")
        self.assertEqual(row_preserved["attempts"], 0)

    def test_removing_public_base_url_clears_urls_on_retry_and_query_or_fragment_in_public_base_rejected(
        self,
    ) -> None:
        """Review #7 P2 #5: clearing public_base_url on restart sets *_url to None on retry; ?/# rejected in public_base_url."""
        now_box = [5_000_000.0]
        tmp_dir = tempfile.TemporaryDirectory()
        self.addCleanup(tmp_dir.cleanup)
        db_path = Path(tmp_dir.name) / "pub_base.db"

        for bad_base in (
            "https://example.test/xreview?lang=ru",
            "https://example.test/xreview#section",
            "https://example.test/xreview;param=1",
        ):
            with self.assertRaises(ValueError):
                ReviewStore(db_path, public_base_url=bad_base, start_webhook_worker=False)

        deliveries: list[dict[str, Any]] = []
        should_fail = [True]

        def toggle_sender(url: str, headers: dict[str, str], body: bytes, timeout: float) -> tuple[int, str]:
            payload = json.loads(body.decode("utf-8"))
            deliveries.append(payload)
            if should_fail[0]:
                return 503, "retry later"
            return 200, ""

        st1 = ReviewStore(
            db_path,
            clock=lambda: now_box[0],
            notify_webhook_url="https://alerts.example.test/team(ops)?token=1&chan=2",
            public_base_url="https://old-public.example.test/prefix/",
            notify_webhook_retry_base_sec=5.0,
            webhook_sender=toggle_sender,
            start_webhook_worker=False,
        )
        st1.create_project(
            {
                "title": "Public Base Removal",
                "goal": "Check URL clearing on retry",
                "remaining_items": ["S1"],
                "project_id": "p-url",
                "room_id": "r-url",
                "initial_turn": {"action": "ask_operator", "summary_primary": "Q", "summary_next": "A"},
            }
        )
        st1.flush_webhook_notifications()
        self.assertEqual(len(deliveries), 1)
        self.assertEqual(deliveries[0]["target_url"], "https://old-public.example.test/prefix/p/p-url")
        self.assertEqual(deliveries[0]["room_url"], "https://old-public.example.test/prefix/r/r-url")
        st1.close()

        # Remove `public_base_url` (`None`) and retry -> `target_url`, `project_url`, `room_url` MUST all become `None`!
        now_box[0] += 10.0
        should_fail[0] = False
        st2 = ReviewStore(
            db_path,
            clock=lambda: now_box[0],
            notify_webhook_url="https://alerts.example.test/team(ops)?token=1&chan=2",
            public_base_url=None,
            webhook_sender=toggle_sender,
            start_webhook_worker=False,
        )
        self.addCleanup(st2.close)
        st2.flush_webhook_notifications()
        self.assertEqual(len(deliveries), 2)
        self.assertIsNone(deliveries[1]["target_url"])
        self.assertIsNone(deliveries[1]["project_url"])
        self.assertIsNone(deliveries[1]["room_url"])
        self.assertEqual(deliveries[1]["target_path"], "/p/p-url")
        self.assertEqual(deliveries[1]["project_path"], "/p/p-url")
        self.assertEqual(deliveries[1]["room_path"], "/r/r-url")

    def test_installer_env_quoting_preserves_parentheses_and_ampersands_for_bash_and_systemd(self) -> None:
        """Review #7 P2 #6: install-server.sh quotes webhook URL with () and ?a=1&b=2 safely for both Bash and systemd."""
        repo_root = Path(__file__).resolve().parent.parent
        installer = (repo_root / "ops" / "install-server.sh").read_text(encoding="utf-8")
        self.assertEqual(
            subprocess.run(["bash", "-n", str(repo_root / "ops" / "install-server.sh")], check=False).returncode,
            0,
        )

        fn_start = installer.index("append_quoted_env_kv()")
        fn_end = installer.index("\n}\n", fn_start) + 3
        helper_fn = installer[fn_start:fn_end]

        tricky_url = "https://alerts.example.test/team(ops)?chan=dev&level=high"
        with tempfile.TemporaryDirectory() as tmp_str:
            env_file = Path(tmp_str) / "env"
            gen_script = (
                "set -euo pipefail\n"
                f"{helper_fn}\n"
                f'append_quoted_env_kv "{env_file}" "XREVIEW_NOTIFY_WEBHOOK_URL" \'{tricky_url}\'\n'
                f'append_quoted_env_kv "{env_file}" "XREVIEW_NOTIFY_WEBHOOK_TIMEOUT" "7.5"\n'
                f'append_quoted_env_kv "{env_file}" "XREVIEW_NOTIFY_WEBHOOK_MAX_ATTEMPTS" "4"\n'
                f'append_quoted_env_kv "{env_file}" "XREVIEW_PUBLIC_BASE_URL" "https://review.example.test:8765"\n'
            )
            subprocess.run(["bash", "-c", gen_script], check=True)
            self.assertEqual(subprocess.run(["bash", "-n", str(env_file)], check=False).returncode, 0)

            # 1. Verify Bash `. env_file` sourcing preserves exact literal values:
            probe = subprocess.run(
                [
                    "bash",
                    "-c",
                    (
                        f'set -euo pipefail; set -a; . "{env_file}"; set +a; '
                        'python3 -c \'import json, os; print(json.dumps({'
                        '"url": os.environ["XREVIEW_NOTIFY_WEBHOOK_URL"], '
                        '"tmo": os.environ["XREVIEW_NOTIFY_WEBHOOK_TIMEOUT"], '
                        '"att": os.environ["XREVIEW_NOTIFY_WEBHOOK_MAX_ATTEMPTS"], '
                        '"pub": os.environ["XREVIEW_PUBLIC_BASE_URL"]}))\''
                    ),
                ],
                capture_output=True,
                text=True,
                check=True,
            )
            loaded_bash = json.loads(probe.stdout)
            self.assertEqual(loaded_bash["url"], tricky_url)
            self.assertEqual(loaded_bash["tmo"], "7.5")
            self.assertEqual(loaded_bash["att"], "4")
            self.assertEqual(loaded_bash["pub"], "https://review.example.test:8765")

            # 2. Verify systemd EnvironmentFile double-quote parser unquoting yields the exact same values:
            parsed_systemd: dict[str, str] = {}
            for raw_line in env_file.read_text(encoding="utf-8").splitlines():
                key, raw_val = raw_line.split("=", 1)
                self.assertTrue(raw_val.startswith('"') and raw_val.endswith('"'), raw_line)
                inner = raw_val[1:-1]
                out_chars: list[str] = []
                idx = 0
                while idx < len(inner):
                    if inner[idx] == "\\" and idx + 1 < len(inner):
                        out_chars.append(inner[idx + 1])
                        idx += 2
                    else:
                        out_chars.append(inner[idx])
                        idx += 1
                parsed_systemd[key] = "".join(out_chars)
            self.assertEqual(parsed_systemd["XREVIEW_NOTIFY_WEBHOOK_URL"], tricky_url)
            self.assertEqual(parsed_systemd["XREVIEW_NOTIFY_WEBHOOK_TIMEOUT"], "7.5")
            self.assertEqual(parsed_systemd["XREVIEW_NOTIFY_WEBHOOK_MAX_ATTEMPTS"], "4")


if __name__ == "__main__":
    unittest.main()
