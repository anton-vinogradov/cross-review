"""Tests for structured room findings ledger, blocker closure gates, code version binding, CLI flags, and UI rendering."""

from __future__ import annotations

import io
import json
import os
from pathlib import Path
import shutil
import sqlite3
import subprocess
import tempfile
from unittest.mock import patch
import unittest

from tests.helpers import SwappableServerHarness
from xreview import cli
from xreview.client import RemoteAPIError, ReviewClient
from xreview.ui import DASHBOARD_HTML


class FindingsAndVersionBindingTest(unittest.TestCase):
    def test_two_blockers_version_progression_and_single_turn_verify_done(self) -> None:
        """Reviewer opens 2 blockers on sha_v1 -> author addresses #1 on sha_v2 -> done blocked -> #2 on sha_v3 -> verify+done in 1 turn."""
        sha_v0 = "0000000111111122222223333333444444455555"
        sha_v1 = "1111111aaaaaaa2222222bbbbbbb3333333ccccc"
        sha_v2 = "2222222bbbbbbb3333333ccccccc4444444ddddd"
        sha_v3 = "3333333ccccccc4444444ddddddd5555555eeeee"

        with tempfile.TemporaryDirectory() as tmp_str:
            harness = SwappableServerHarness(Path(tmp_str) / "xreview.db")
            self.addCleanup(harness.close)
            client = harness.client(harness.admin_token)

            proj = client.create_project(
                title="Findings & SHA binding",
                goal="Deliver verified Stage A",
                remaining_items=["Stage A", "Stage B"],
                developer_client="Antigravity",
                reviewer_client="Codex",
                project_id="p-find",
                room_id="r-find-1",
                base_commit=sha_v0,
                head_commit=sha_v1,
                verification="150/150 unit tests OK",
                initial_turn={
                    "action": "review",
                    "summary_primary": "Implemented initial Stage A draft.",
                    "summary_next": "Review schema and blocker checks.",
                    "details": "Initial draft on sha_v1.",
                },
            )
            r1 = proj["active_room"]
            self.assertEqual(r1["version_binding"]["base_commit"], sha_v0)
            self.assertEqual(r1["version_binding"]["head_commit"], sha_v1)
            self.assertEqual(r1["version_binding"]["author_verification"], "150/150 unit tests OK")
            self.assertEqual(r1["version_binding"]["reviewed_commit"], "")
            self.assertFalse(r1["version_binding"]["head_verified"])

            # Turn 2: Reviewer opens 2 blocking findings and 1 non-blocking finding on sha_v1.
            t2 = client.send_project_turn(
                project_id="p-find",
                room_id="r-find-1",
                actor="reviewer",
                expected_turn_seq=1,
                action="return",
                reviewed_commit=sha_v1,
                verification="Ran tests on sha_v1; found 2 blockers",
                findings=[
                    {
                        "key": "blk-tx-order",
                        "severity": "blocking",
                        "title": "Check unresolved blockers before updating project state",
                        "location": "xreview/store.py:3240",
                    },
                    {
                        "key": "blk-author-close",
                        "severity": "blocking",
                        "title": "Block author standalone done when blockers exist",
                        "location": "xreview/store.py:2950",
                    },
                    {
                        "key": "nit-short-sha",
                        "severity": "non_blocking",
                        "title": "Display 12-char short SHA in tooltip badge",
                        "location": "xreview/ui.py:6100",
                    },
                ],
                summary_primary="Reviewed sha_v1; opened 2 blockers and 1 non-blocking note.",
                summary_next="Fix both blockers and send new commit.",
            )
            room_t2 = t2["room"]
            self.assertEqual(room_t2["findings_summary"]["open_blocking"], 2)
            self.assertEqual(room_t2["findings_summary"]["addressed_blocking"], 0)
            self.assertEqual(room_t2["findings_summary"]["unresolved_blocking"], 2)
            self.assertEqual(room_t2["findings_summary"]["open_non_blocking"], 1)
            self.assertTrue(room_t2["version_binding"]["head_verified"])
            self.assertEqual(room_t2["version_binding"]["reviewed_commit"], sha_v1)

            # Turn 3: Author fixes ONLY blocker #1 and pushes sha_v2 (omitting blocker #2 and nit-short-sha).
            t3 = client.send_project_turn(
                project_id="p-find",
                room_id="r-find-1",
                actor="author",
                expected_turn_seq=2,
                action="review",
                head_commit=sha_v2,
                verification="151/151 unit tests OK",
                findings=[
                    {
                        "key": "blk-tx-order",
                        "status": "addressed",
                        "resolution": "Moved blocker check ahead of project map and turn writes.",
                    }
                ],
                summary_primary="Fixed transaction ordering blocker on sha_v2.",
                summary_next="Check partial progress.",
            )
            room_t3 = t3["room"]
            by_key_t3 = {f["key"]: f for f in room_t3["findings"]}
            self.assertEqual(by_key_t3["blk-tx-order"]["status"], "addressed")
            self.assertEqual(by_key_t3["blk-tx-order"]["addressed_commit"], sha_v2)
            self.assertEqual(by_key_t3["blk-tx-order"]["location"], "xreview/store.py:3240")
            self.assertEqual(by_key_t3["blk-author-close"]["status"], "open")
            self.assertEqual(by_key_t3["nit-short-sha"]["status"], "open")
            self.assertEqual(room_t3["findings_summary"]["open_blocking"], 1)
            self.assertEqual(room_t3["findings_summary"]["addressed_blocking"], 1)
            self.assertEqual(room_t3["version_binding"]["base_commit"], sha_v0)
            self.assertEqual(room_t3["version_binding"]["head_commit"], sha_v2)
            self.assertEqual(room_t3["version_binding"]["reviewed_commit"], sha_v1)
            self.assertFalse(room_t3["version_binding"]["head_verified"])

            # Reviewer attempts `done` verifying only blocker #1 while blocker #2 is still open -> 409!
            with self.assertRaises(RemoteAPIError) as ctx_open:
                client.send_project_turn(
                    project_id="p-find",
                    room_id="r-find-1",
                    actor="reviewer",
                    expected_turn_seq=3,
                    action="done",
                    reviewed_commit=sha_v2,
                    findings=[{"key": "blk-tx-order", "status": "verified"}],
                    summary_primary="Trying premature close.",
                    summary_next="None.",
                )
            self.assertEqual(ctx_open.exception.status, 409)
            self.assertEqual(ctx_open.exception.code, "unresolved_blocking_findings")
            self.assertIn("blk-author-close (open)", ctx_open.exception.message)
            # Failed `done` rolled back cleanly without advancing turn_count or mutating blk-tx-order:
            room_after_reject = client.get_room("r-find-1")
            self.assertEqual(room_after_reject["turn_count"], 3)
            self.assertEqual(
                {f["key"]: f["status"] for f in room_after_reject["findings"]}["blk-tx-order"],
                "addressed",
            )

            # Turn 4: Reviewer verifies blocker #1 on sha_v2 and returns turn for blocker #2.
            client.send_project_turn(
                project_id="p-find",
                room_id="r-find-1",
                actor="reviewer",
                expected_turn_seq=3,
                action="return",
                reviewed_commit=sha_v2,
                verification="Verified blk-tx-order on sha_v2",
                findings=[{"key": "blk-tx-order", "status": "verified"}],
                summary_primary="Confirmed blocker #1 on sha_v2; blocker #2 still open.",
                summary_next="Fix blk-author-close.",
            )

            # Turn 5: Author addresses blocker #2 on sha_v3.
            client.send_project_turn(
                project_id="p-find",
                room_id="r-find-1",
                actor="author",
                expected_turn_seq=4,
                action="review",
                head_commit=sha_v3,
                verification="153/153 OK",
                findings=[
                    {
                        "key": "blk-author-close",
                        "status": "addressed",
                        "resolution": "Enforced blocker gate across developer and create_room done paths.",
                    }
                ],
                summary_primary="Addressed blocker #2 on sha_v3.",
                summary_next="Re-verify on sha_v3.",
            )

            # Even though blocker #2 is 'addressed' by author, reviewer `done` without verifying it MUST fail!
            with self.assertRaises(RemoteAPIError) as ctx_addr:
                client.send_project_turn(
                    project_id="p-find",
                    room_id="r-find-1",
                    actor="reviewer",
                    expected_turn_seq=5,
                    action="done",
                    reviewed_commit=sha_v3,
                    summary_primary="Forgot to verify blk-author-close.",
                    summary_next="None.",
                )
            self.assertEqual(ctx_addr.exception.status, 409)
            self.assertEqual(ctx_addr.exception.code, "unresolved_blocking_findings")
            self.assertIn(
                "blk-author-close (addressed, awaiting reviewer verification)",
                ctx_addr.exception.message,
            )

            # Turn 6: Reviewer verifies both blockers on sha_v3 AND closes the room (`action="done"`) in the SAME turn!
            t6 = client.send_project_turn(
                project_id="p-find",
                room_id="r-find-1",
                actor="reviewer",
                expected_turn_seq=5,
                action="done",
                reviewed_commit=sha_v3,
                verification="153/153 OK on sha_v3",
                findings=[
                    {"key": "blk-tx-order", "status": "verified"},
                    {"key": "blk-author-close", "status": "verified"},
                ],
                summary_primary="Verified both blockers on sha_v3.",
                summary_next="Proceed to Stage B.",
                request_id="req-final-verify-done",
            )
            closed_room = t6["room"]
            self.assertEqual(closed_room["ball"], "done")
            self.assertEqual(closed_room["findings_summary"]["unresolved_blocking"], 0)
            self.assertEqual(closed_room["findings_summary"]["verified_blocking"], 2)
            self.assertEqual(closed_room["findings_summary"]["open_non_blocking"], 1)
            self.assertTrue(closed_room["version_binding"]["head_verified"])
            self.assertEqual(closed_room["version_binding"]["reviewed_commit"], sha_v3)
            self.assertEqual(closed_room["version_binding"]["reviewer_verification"], "153/153 OK on sha_v3")
            by_key_t6 = {f["key"]: f for f in closed_room["findings"]}
            self.assertEqual(by_key_t6["blk-tx-order"]["verified_commit"], sha_v3)
            self.assertEqual(by_key_t6["blk-author-close"]["verified_commit"], sha_v3)
            self.assertEqual(by_key_t6["nit-short-sha"]["status"], "open")

    def test_all_room_closure_paths_block_on_unresolved_blockers(self) -> None:
        """Standalone author `done`, project author `done`, and `create_room(action='done')` all reject unresolved blockers."""
        with tempfile.TemporaryDirectory() as tmp_str:
            harness = SwappableServerHarness(Path(tmp_str) / "xreview.db")
            self.addCleanup(harness.close)
            client = harness.client(harness.admin_token)

            # 1. `create_room` with `initial_turn.action == "done"` and a blocking finding -> 409, room not created:
            with self.assertRaises(RemoteAPIError) as ctx_cr:
                client.create_room(
                    title="Premature done on create",
                    room_id="r-never",
                    findings=[{"key": "b1", "title": "Unresolved self-review blocker"}],
                    initial_turn={
                        "action": "done",
                        "summary_primary": "Closed immediately.",
                        "summary_next": "None.",
                    },
                )
            self.assertEqual(ctx_cr.exception.status, 409)
            self.assertEqual(ctx_cr.exception.code, "unresolved_blocking_findings")
            with self.assertRaises(RemoteAPIError) as ctx_404:
                client.get_room("r-never")
            self.assertEqual(ctx_404.exception.status, 404)

            # `create_room` with `action == "done"` and ONLY `non_blocking` findings (or zero findings) succeeds:
            ok_nb = client.create_room(
                title="Non-blocking note only",
                room_id="r-nb-done",
                findings=[{"key": "nb1", "severity": "non_blocking", "title": "Optional follow-up"}],
                initial_turn={
                    "action": "done",
                    "summary_primary": "Completed self-check.",
                    "summary_next": "Done.",
                },
            )
            self.assertEqual(ok_nb["ball"], "done")

            # 2. Standalone room: reviewer opens a blocker -> author marks it 'addressed' and tries `action="done"` -> 409!
            client.create_room(
                title="Standalone blocker gate",
                room_id="r-stand",
                initial_turn={
                    "action": "review",
                    "summary_primary": "Draft PR.",
                    "summary_next": "Review.",
                },
            )
            client.send_turn(
                room_id="r-stand",
                actor="reviewer",
                expected_turn_seq=1,
                action="return",
                findings=[{"key": "sec-1", "title": "Escape SQL parameter"}],
                summary_primary="Found SQL injection blocker.",
                summary_next="Fix sec-1.",
            )
            with self.assertRaises(RemoteAPIError) as ctx_auth_done:
                client.send_turn(
                    room_id="r-stand",
                    actor="author",
                    expected_turn_seq=2,
                    action="done",
                    findings=[
                        {
                            "key": "sec-1",
                            "status": "addressed",
                            "resolution": "Switched to parameterized query.",
                        }
                    ],
                    summary_primary="Fixed sec-1 and tried closing room unilaterally.",
                    summary_next="Done.",
                )
            self.assertEqual(ctx_auth_done.exception.status, 409)
            self.assertEqual(ctx_auth_done.exception.code, "unresolved_blocking_findings")
            self.assertEqual(client.get_room("r-stand")["ball"], "developer")

    def test_role_permissions_dismiss_reason_and_author_verification_reset_on_new_commit(self) -> None:
        """Verify role boundaries, dismissal reason requirement, older-author open->verified path, and commit verification reset."""
        with tempfile.TemporaryDirectory() as tmp_str:
            harness = SwappableServerHarness(Path(tmp_str) / "xreview.db")
            self.addCleanup(harness.close)
            client = harness.client(harness.admin_token)

            client.create_room(
                title="Role rules",
                room_id="r-roles",
                head_commit="aaaa1111bbbb2222",
                verification="10/10 passed",
                initial_turn={
                    "action": "review",
                    "summary_primary": "Turn 1",
                    "summary_next": "Review",
                },
            )

            # Reviewer cannot pass base_commit or head_commit:
            with self.assertRaises(RemoteAPIError) as ctx_rev_hc:
                client.send_turn(
                    room_id="r-roles",
                    actor="reviewer",
                    expected_turn_seq=1,
                    head_commit="cccc3333dddd4444",
                    summary_primary="Bad field",
                    summary_next="Fix",
                )
            self.assertEqual(ctx_rev_hc.exception.status, 400)

            # Reviewer opens 2 blockers (`b-open`, `b-dismiss`):
            client.send_turn(
                room_id="r-roles",
                actor="reviewer",
                expected_turn_seq=1,
                action="return",
                reviewed_commit="aaaa1111bbbb2222",
                findings=[
                    {"key": "b-open", "title": "Fix timeout"},
                    {"key": "b-dismiss", "title": "Check Windows path"},
                ],
                summary_primary="2 blockers",
                summary_next="Fix",
            )

            # Author cannot verify, dismiss, downgrade severity, or mark addressed without resolution:
            for bad_patch in (
                [{"key": "b-open", "status": "verified"}],
                [{"key": "b-open", "status": "dismissed", "resolution": "Not needed"}],
                [{"key": "b-open", "severity": "non_blocking"}],
                [{"key": "b-open", "status": "addressed"}],
            ):
                with self.assertRaises(RemoteAPIError) as ctx_bad:
                    client.send_turn(
                        room_id="r-roles",
                        actor="author",
                        expected_turn_seq=2,
                        findings=bad_patch,
                        summary_primary="Invalid author finding edit",
                        summary_next="Review",
                    )
                self.assertEqual(ctx_bad.exception.status, 400)

            # Author cannot pass reviewed_commit:
            with self.assertRaises(RemoteAPIError) as ctx_auth_rc:
                client.send_turn(
                    room_id="r-roles",
                    actor="author",
                    expected_turn_seq=2,
                    reviewed_commit="aaaa1111bbbb2222",
                    summary_primary="Bad field",
                    summary_next="Review",
                )
            self.assertEqual(ctx_auth_rc.exception.status, 400)

            # Older-author simulation: author pushes a NEW head_commit WITHOUT findings and WITHOUT verification!
            t3 = client.send_turn(
                room_id="r-roles",
                actor="author",
                expected_turn_seq=2,
                head_commit="eeee5555ffff6666",
                summary_primary="Fixed timeout in code without passing findings patch.",
                summary_next="Re-review.",
            )
            # Stale '10/10 passed' from aaaa1111bbbb2222 MUST reset to '' on new head_commit without verification!
            self.assertEqual(t3["room"]["version_binding"]["head_commit"], "eeee5555ffff6666")
            self.assertEqual(t3["room"]["version_binding"]["author_verification"], "")

            # Reviewer cannot dismiss without a resolution reason:
            with self.assertRaises(RemoteAPIError) as ctx_dis_empty:
                client.send_turn(
                    room_id="r-roles",
                    actor="reviewer",
                    expected_turn_seq=3,
                    action="done",
                    findings=[
                        {"key": "b-open", "status": "verified"},
                        {"key": "b-dismiss", "status": "dismissed"},
                    ],
                    summary_primary="Missing dismiss reason",
                    summary_next="Done",
                )
            self.assertEqual(ctx_dis_empty.exception.status, 400)

            # Reviewer CAN verify 'open' -> 'verified' directly AND dismiss with resolution + close in 1 turn:
            t4 = client.send_turn(
                room_id="r-roles",
                actor="reviewer",
                expected_turn_seq=3,
                action="done",
                reviewed_commit="eeee5555ffff6666",
                verification="12/12 passed",
                findings=[
                    {"key": "b-open", "status": "verified"},
                    {
                        "key": "b-dismiss",
                        "status": "dismissed",
                        "resolution": "Service targets POSIX Linux/macOS only per goal_spec.",
                    },
                ],
                summary_primary="Verified fix and dismissed out-of-scope Windows item.",
                summary_next="Done.",
            )
            self.assertEqual(t4["room"]["ball"], "done")
            self.assertEqual(t4["room"]["findings_summary"]["verified_blocking"], 1)
            self.assertEqual(t4["room"]["findings_summary"]["dismissed_blocking"], 1)
            self.assertEqual(t4["room"]["findings_summary"]["unresolved_blocking"], 0)

    def test_idempotent_replay_and_stale_turn_seq_preserve_findings(self) -> None:
        """Replaying request_id duplicates nothing; mismatched payload raises 409; stale expected_turn_seq mutates nothing."""
        with tempfile.TemporaryDirectory() as tmp_str:
            harness = SwappableServerHarness(Path(tmp_str) / "xreview.db")
            self.addCleanup(harness.close)
            client = harness.client(harness.admin_token)

            client.create_room(
                title="Idempotency & fencing",
                room_id="r-idem",
                initial_turn={
                    "action": "review",
                    "summary_primary": "Initial",
                    "summary_next": "Review",
                },
            )
            findings_patch = [{"key": "b1", "title": "Race condition in worker"}]
            first = client.send_turn(
                room_id="r-idem",
                actor="reviewer",
                expected_turn_seq=1,
                action="return",
                reviewed_commit="1234567abcdef0",
                findings=findings_patch,
                summary_primary="Opened b1.",
                summary_next="Fix b1.",
                request_id="req-rev-1",
            )
            self.assertFalse(first["replayed"])

            # Exact replay of `req-rev-1` returns `replayed=True` without duplicating findings or turns:
            replay = client.send_turn(
                room_id="r-idem",
                actor="reviewer",
                expected_turn_seq=1,
                action="return",
                reviewed_commit="1234567abcdef0",
                findings=findings_patch,
                summary_primary="Opened b1.",
                summary_next="Fix b1.",
                request_id="req-rev-1",
            )
            self.assertTrue(replay["replayed"])
            self.assertEqual(replay["room"]["turn_count"], 2)
            self.assertEqual(len(replay["room"]["findings"]), 1)

            # Mismatched findings under the same `request_id` raises 409 `idempotency_key_mismatch`:
            with self.assertRaises(RemoteAPIError) as ctx_mis:
                client.send_turn(
                    room_id="r-idem",
                    actor="reviewer",
                    expected_turn_seq=1,
                    action="return",
                    reviewed_commit="1234567abcdef0",
                    findings=[{"key": "b2", "title": "Different finding"}],
                    summary_primary="Opened b1.",
                    summary_next="Fix b1.",
                    request_id="req-rev-1",
                )
            self.assertEqual(ctx_mis.exception.status, 409)
            self.assertEqual(ctx_mis.exception.code, "idempotency_key_mismatch")

            # Stale `expected_turn_seq` on `send_turn` or `update_progress` raises 409 `turn_seq_mismatch` and mutates no status:
            with self.assertRaises(RemoteAPIError) as ctx_stale_send:
                client.send_turn(
                    room_id="r-idem",
                    actor="author",
                    expected_turn_seq=0,
                    findings=[{"key": "b1", "status": "addressed", "resolution": "Stale fix"}],
                    summary_primary="Stale turn",
                    summary_next="Review",
                )
            self.assertEqual(ctx_stale_send.exception.status, 409)
            self.assertEqual(ctx_stale_send.exception.code, "turn_seq_mismatch")

            with self.assertRaises(RemoteAPIError) as ctx_stale_prog:
                client.update_progress(
                    room_id="r-idem",
                    actor="author",
                    expected_turn_seq=1,
                    findings=[{"key": "b1", "status": "addressed", "resolution": "Stale progress"}],
                )
            self.assertEqual(ctx_stale_prog.exception.status, 409)
            self.assertEqual(ctx_stale_prog.exception.code, "turn_seq_mismatch")
            self.assertEqual(client.get_room("r-idem")["findings"][0]["status"], "open")

    def test_progress_finding_updates_stamp_commit_on_send_and_legacy_sqlite_migration(self) -> None:
        """Findings updated during `progress` inherit `head_commit`/`reviewed_commit` on `send`; old DBs migrate cleanly."""
        with tempfile.TemporaryDirectory() as tmp_str:
            db_path = Path(tmp_str) / "legacy.db"
            # Build a pre-Stage-A SQLite schema lacking `rooms.findings_json` and `turns.*_commit/verification`:
            raw_conn = sqlite3.connect(str(db_path))
            raw_conn.executescript(
                """
                CREATE TABLE rooms (
                    room_id TEXT PRIMARY KEY,
                    title TEXT NOT NULL,
                    subtask TEXT NOT NULL DEFAULT '',
                    developer_client TEXT NOT NULL,
                    reviewer_client TEXT NOT NULL DEFAULT '',
                    ball TEXT NOT NULL,
                    turn_count INTEGER NOT NULL DEFAULT 1,
                    event_seq INTEGER NOT NULL DEFAULT 1,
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
                    created_at REAL NOT NULL
                );
                CREATE TABLE room_events (
                    event_seq INTEGER PRIMARY KEY AUTOINCREMENT,
                    room_id TEXT,
                    project_id TEXT,
                    event_type TEXT NOT NULL,
                    turn_seq INTEGER,
                    snapshot_json TEXT,
                    project_snapshot_json TEXT,
                    created_at REAL NOT NULL
                );
                INSERT INTO rooms VALUES ('leg-1', 'Legacy Room', '', 'Antigravity', 'Codex', 'reviewer', 1, 1, 100.0, 100.0, 100.0);
                INSERT INTO turns VALUES (1, 'leg-1', 1, 'developer', 'Antigravity', 'review', 'reviewer', 'Old turn', 'Review', '', 'req-old', 'hash-old', 100.0);
                INSERT INTO room_events VALUES (
                    1, 'leg-1', NULL, 'room_created', 1,
                    '{"room_id":"leg-1","title":"Legacy Room","developer_client":"Antigravity","reviewer_client":"Codex","ball":"reviewer","turn_count":1,"event_seq":1,"created_at":100.0,"updated_at":100.0,"ball_updated_at":100.0}',
                    NULL, 100.0
                );
                """
            )
            raw_conn.commit()
            raw_conn.close()

            harness = SwappableServerHarness(db_path)
            self.addCleanup(harness.close)
            client = harness.client(harness.admin_token)

            migrated = client.get_room("leg-1")
            self.assertEqual(migrated["findings"], [])
            self.assertEqual(migrated["findings_summary"]["total"], 0)
            self.assertFalse(migrated["version_binding"]["has_version_info"])
            self.assertEqual(migrated["turns"][0]["head_commit"], "")

            # Reviewer opens finding during `progress`, then returns turn:
            client.update_progress(
                room_id="leg-1",
                actor="reviewer",
                expected_turn_seq=1,
                subtask="Auditing migrated room",
                findings=[{"key": "mig-b1", "title": "Add index check"}],
            )
            client.send_turn(
                room_id="leg-1",
                actor="reviewer",
                expected_turn_seq=1,
                action="return",
                reviewed_commit="1111aaaa2222bbbb",
                summary_primary="Returned mig-b1.",
                summary_next="Fix mig-b1.",
            )

            # Author marks `mig-b1` addressed during `progress`, then sends turn with `head_commit`:
            client.update_progress(
                room_id="leg-1",
                actor="author",
                expected_turn_seq=2,
                subtask="Fixing mig-b1",
                findings=[{"key": "mig-b1", "status": "addressed", "resolution": "Added index check"}],
            )
            t3 = client.send_turn(
                room_id="leg-1",
                actor="author",
                expected_turn_seq=2,
                action="review",
                head_commit="3333cccc4444dddd",
                summary_primary="Sent fix.",
                summary_next="Verify.",
            )
            self.assertEqual(t3["room"]["findings"][0]["addressed_commit"], "3333cccc4444dddd")

            # Reviewer marks `mig-b1` verified during `progress`, then sends `done` with `reviewed_commit`:
            client.update_progress(
                room_id="leg-1",
                actor="reviewer",
                expected_turn_seq=3,
                findings=[{"key": "mig-b1", "status": "verified"}],
            )
            t4 = client.send_turn(
                room_id="leg-1",
                actor="reviewer",
                expected_turn_seq=3,
                action="done",
                reviewed_commit="3333cccc4444dddd",
                verification="All migrated checks pass",
                summary_primary="Verified mig-b1.",
                summary_next="Done.",
            )
            self.assertEqual(t4["room"]["ball"], "done")
            self.assertEqual(t4["room"]["findings"][0]["verified_commit"], "3333cccc4444dddd")

    def test_cli_flags_cpp_colons_and_old_server_capability_guard(self) -> None:
        """Exercise CLI flags (`--finding` with `std::vector`, `--address-finding`, `--verify-finding`, commits) and 501 guard."""
        with tempfile.TemporaryDirectory() as tmp_str:
            tmp_path = Path(tmp_str)
            harness = SwappableServerHarness(tmp_path / "cli.db")
            self.addCleanup(harness.close)

            env_patch = patch.dict(
                os.environ,
                {
                    "XREVIEW_CONFIG_DIR": str(tmp_path / "cfg"),
                    "XREVIEW_STATE_DIR": str(tmp_path / "state"),
                    "XREVIEW_DISABLE_AUTO_UPDATE": "1",
                },
                clear=False,
            )

            def run_cli(argv: list[str]) -> dict[str, object]:
                buf = io.StringIO()
                with (
                    env_patch,
                    patch("xreview.cli.ReviewClient", side_effect=lambda *a, **kw: harness.client(harness.admin_token)),
                    patch("sys.stdout", buf),
                ):
                    rc = cli.main(argv)
                self.assertEqual(rc, 0)
                return json.loads(buf.getvalue())

            started = run_cli(
                [
                    "start",
                    "--title",
                    "C++ bounds check",
                    "--room-id",
                    "cpp-room",
                    "--base-commit",
                    "aaaa00001111",
                    "--head-commit",
                    "bbbb22223333",
                    "--verification",
                    "ctest 42/42 OK",
                    "--summary",
                    "Submitted parser.",
                    "--next",
                    "Review bounds.",
                ]
            )
            self.assertEqual(started["room"]["version_binding"]["head_commit"], "bbbb22223333")

            # `--finding` with `std::vector::at` inside title preserves `::` when 2nd segment is not severity!
            run_cli(
                [
                    "send",
                    "--room",
                    "http://127.0.0.1:8765/r/cpp-room",
                    "--role",
                    "reviewer",
                    "--expected-seq",
                    "1",
                    "--action",
                    "return",
                    "--reviewed-commit",
                    "bbbb22223333",
                    "--finding",
                    "vec-bounds::Use std::vector::at instead of unchecked operator[]",
                    "--finding",
                    "doc-note::non_blocking::Document std::span lifetime",
                    "--summary",
                    "Opened C++ bounds blocker.",
                    "--next",
                    "Fix vec-bounds.",
                ]
            )
            room_mid = harness.client().get_room("cpp-room")
            by_k = {f["key"]: f for f in room_mid["findings"]}
            self.assertEqual(
                by_k["vec-bounds"]["title"],
                "Use std::vector::at instead of unchecked operator[]",
            )
            self.assertEqual(by_k["vec-bounds"]["severity"], "blocking")
            self.assertEqual(by_k["doc-note"]["severity"], "non_blocking")
            self.assertEqual(by_k["doc-note"]["title"], "Document std::span lifetime")

            run_cli(
                [
                    "send",
                    "--room",
                    "http://127.0.0.1:8765/r/cpp-room",
                    "--role",
                    "author",
                    "--expected-seq",
                    "2",
                    "--head-commit",
                    "cccc44445555",
                    "--verification",
                    "ctest 44/44 OK",
                    "--address-finding",
                    "vec-bounds::Switched to std::vector::at with range guard",
                    "--summary",
                    "Fixed vec-bounds.",
                    "--next",
                    "Verify on cccc44445555.",
                ]
            )
            closed_out = run_cli(
                [
                    "send",
                    "--room",
                    "http://127.0.0.1:8765/r/cpp-room",
                    "--role",
                    "reviewer",
                    "--expected-seq",
                    "3",
                    "--action",
                    "done",
                    "--reviewed-commit",
                    "cccc44445555",
                    "--verification",
                    "ctest 44/44 verified",
                    "--verify-finding",
                    "vec-bounds",
                    "--summary",
                    "Verified C++ fix.",
                    "--next",
                    "Complete.",
                ]
            )
            self.assertEqual(closed_out["ball"], "done")
            self.assertTrue(closed_out["version_binding"]["head_verified"])
            self.assertEqual(closed_out["findings_summary"]["unresolved_blocking"], 0)

            # Old server capability guard: client talking to server without `room_findings` or `version_binding`
            # fails fast with 501 `feature_not_supported` BEFORE sending any mutating POST!
            calls: list[tuple[str, str]] = []

            def fake_old_server_transport(
                method: str,
                path: str,
                headers: dict[str, str],
                body: bytes | None,
                timeout: float,
            ) -> tuple[int, bytes]:
                calls.append((method, path))
                old_cli._capture_response_headers(
                    {"X-XReview-Capabilities": "goal_spec,artifacts,project_pause,site_skill"}
                )
                return 200, b'{"status":"ok","version":"old"}'

            old_cli = ReviewClient(
                base_url="http://127.0.0.1:8765",
                transport=fake_old_server_transport,
            )
            with self.assertRaises(RemoteAPIError) as ctx_501:
                old_cli.send_turn(
                    room_id="cpp-room",
                    actor="reviewer",
                    expected_turn_seq=1,
                    findings=[{"key": "b1", "title": "Test"}],
                    summary_primary="S",
                    summary_next="N",
                )
            self.assertEqual(ctx_501.exception.status, 501)
            self.assertEqual(ctx_501.exception.code, "feature_not_supported")
            self.assertEqual(calls, [("GET", "/api/health")])

    def test_dashboard_ui_renders_addressed_vs_verified_findings_and_commit_mismatch_in_node_vm(self) -> None:
        """Run actual DASHBOARD_HTML script in Node.js VM to verify addressed vs verified badges and version binding strip."""
        node_bin = shutil.which("node")
        if node_bin is None:
            self.skipTest("node is not installed")

        script_start = DASHBOARD_HTML.index("<script>") + len("<script>")
        script_end = DASHBOARD_HTML.rindex("</script>")
        ui_js = DASHBOARD_HTML[script_start:script_end]

        with tempfile.TemporaryDirectory() as tmp_str:
            tmp_path = Path(tmp_str)
            harness = SwappableServerHarness(tmp_path / "ui.db")
            self.addCleanup(harness.close)
            c = harness.client(harness.admin_token)

            sha_v1 = "111111111111aaaaaaaabbbbbbbbccccccccdddd"
            sha_v2 = "222222222222bbbbbbbbccccccccddddddddeeee"
            sha_v3 = "333333333333ccccccccddddddddeeeeeeeeffff"

            c.create_project(
                title="UI Findings Project",
                goal="Verify UI separation of addressed vs verified",
                remaining_items=["Stage A"],
                project_id="p-ui",
                room_id="r-ui-1",
                base_commit="0000000000009999999988888888777777776666",
                head_commit=sha_v1,
                verification="100/100 OK",
                initial_turn={
                    "action": "review",
                    "summary_primary": "Initial commit",
                    "summary_next": "Review",
                },
            )
            c.send_project_turn(
                "p-ui",
                "r-ui-1",
                "reviewer",
                1,
                "Found 2 blockers",
                "Fix both",
                action="return",
                reviewed_commit=sha_v1,
                findings=[
                    {"key": "f-one", "title": "First blocker", "location": "xreview/store.py:10"},
                    {"key": "f-two", "title": "Second blocker", "location": "xreview/ui.py:20"},
                ],
            )
            c.send_project_turn(
                "p-ui",
                "r-ui-1",
                "author",
                2,
                "Fixed first blocker only",
                "Check partial state",
                action="review",
                head_commit=sha_v2,
                verification="101/101 OK",
                findings=[
                    {
                        "key": "f-one",
                        "status": "addressed",
                        "resolution": "Added guard in store.py",
                    }
                ],
            )
            proj_mid = c.get_project("p-ui")

            # Also create a plain non-Git standalone room without findings to prove zero UI clutter:
            plain_room = c.create_room(
                title="Plain Architecture Discussion",
                room_id="r-plain",
                initial_turn={
                    "action": "review",
                    "summary_primary": "Proposed architecture.",
                    "summary_next": "Discuss trade-offs.",
                },
            )

            # Now verify both blockers on sha_v3 and capture final project snapshot:
            c.send_project_turn(
                "p-ui",
                "r-ui-1",
                "reviewer",
                3,
                "Still need f-two",
                "Fix f-two",
                action="return",
                reviewed_commit=sha_v2,
                findings=[{"key": "f-one", "status": "verified"}],
            )
            c.send_project_turn(
                "p-ui",
                "r-ui-1",
                "author",
                4,
                "Fixed f-two on sha_v3",
                "Final check",
                action="review",
                head_commit=sha_v3,
                findings=[{"key": "f-two", "status": "addressed", "resolution": "Fixed UI badge"}],
            )
            c.send_project_turn(
                "p-ui",
                "r-ui-1",
                "reviewer",
                5,
                "Verified all on sha_v3",
                "Stage done",
                action="done",
                reviewed_commit=sha_v3,
                verification="105/105 OK",
                findings=[
                    {"key": "f-one", "status": "verified"},
                    {"key": "f-two", "status": "verified"},
                ],
            )
            proj_done = c.get_project("p-ui")

            ui_js_file = tmp_path / "ui.js"
            ui_js_file.write_text(ui_js, encoding="utf-8")
            data_file = tmp_path / "fixtures.json"
            data_file.write_text(
                json.dumps(
                    {
                        "proj_mid": proj_mid,
                        "proj_done": proj_done,
                        "plain_room": plain_room,
                    },
                    ensure_ascii=False,
                ),
                encoding="utf-8",
            )

            driver_js = tmp_path / "driver.js"
            driver_js.write_text(
                r"""
const fs = require("fs");
const vm = require("vm");
const assert = require("assert");

const uiCode = fs.readFileSync(process.argv[2], "utf8");
const fixtures = JSON.parse(fs.readFileSync(process.argv[3], "utf8"));

const idIndex = new Map();

class Element {
  constructor(tag) {
    this.tagName = tag.toUpperCase();
    this.className = "";
    this._text = "";
    this._id = "";
    this.title = "";
    this.children = [];
    this.dataset = {};
    this.style = {};
    this.listeners = {};
    this.open = false;
    this.value = "";
    this.disabled = false;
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
  set id(v) {
    this._id = String(v || "");
    if (this._id) idIndex.set(this._id, this);
  }
  get id() { return this._id; }
  set textContent(v) {
    this._text = String(v ?? "");
    this.children = [];
  }
  get textContent() {
    if (this.children.length === 0) return this._text;
    return this._text + this.children.map(c => c.textContent).join(" ");
  }
  append(...nodes) { for (const n of nodes) if (n) this.children.push(n); }
  appendChild(n) { if (n) this.children.push(n); return n; }
  replaceChildren(...nodes) { this.children = [...nodes]; this._text = ""; }
  addEventListener(ev, fn) { (this.listeners[ev] = this.listeners[ev] || []).push(fn); }
  click() { for (const fn of (this.listeners.click || [])) fn({ preventDefault() {}, stopPropagation() {} }); }
  focus() {}
}

function findInTree(node, targetId) {
  if (!node) return null;
  if (node.id === targetId) return node;
  for (const ch of (node.children || [])) {
    const hit = findInTree(ch, targetId);
    if (hit) return hit;
  }
  return null;
}

const rootHandles = {
  homeBtn: new Element("button"),
  navProjectsScreenBtn: new Element("button"),
  navSessionsScreenBtn: new Element("button"),
  topCountTag: new Element("span"),
  topRoomRoles: new Element("span"),
  ssePill: new Element("span"),
  sseText: new Element("span"),
  appRoot: new Element("main"),
};

let activeES = null;
let curProjFixture = fixtures.proj_mid;
let curRoomFixture = fixtures.plain_room;
const winLoc = { pathname: "/p/p-ui", origin: "http://127.0.0.1:8765" };

class FakeEventSource {
  constructor(url) { this.url = url; this.handlers = {}; activeES = this; }
  addEventListener(type, fn) { (this.handlers[type] = this.handlers[type] || []).push(fn); }
  emit(type, obj) { for (const fn of (this.handlers[type] || [])) fn({ data: JSON.stringify(obj) }); }
  close() {}
}

const documentObj = {
  title: "",
  activeElement: null,
  createElement: (t) => new Element(t),
  getElementById: (id) => rootHandles[id] || findInTree(rootHandles.appRoot, id) || null,
  querySelectorAll: () => [],
};

const ctx = vm.createContext({
  window: {
    location: winLoc,
    history: {
      state: null,
      pushState(st, _t, url) { this.state = st; winLoc.pathname = url; },
      replaceState(st, _t, url) { this.state = st; winLoc.pathname = url; },
    },
    addEventListener() {},
  },
  document: documentObj,
  navigator: {},
  EventSource: FakeEventSource,
  setInterval: () => 1,
  clearInterval: () => {},
  setTimeout: () => 1,
  fetch: async (url) => {
    if (url === "/api/auth") {
      return { ok: true, status: 200, json: async () => ({ require_read_auth: false, authenticated: true }) };
    }
    if (url === "/api/projects/p-ui") {
      return { ok: true, status: 200, json: async () => ({ project: curProjFixture }) };
    }
    if (url === "/api/rooms/r-plain") {
      return { ok: true, status: 200, json: async () => ({ room: curRoomFixture }) };
    }
    return { ok: false, status: 404, json: async () => ({}) };
  },
});

vm.runInContext(uiCode, ctx);

(async () => {
  await new Promise(r => setImmediate(r));
  activeES.emit("snapshot", { event_seq: 10, rooms: [curRoomFixture], projects: [curProjFixture] });
  await new Promise(r => setImmediate(r));
  await new Promise(r => setImmediate(r));

  // 1. Mid-review state: f-one is "Исправлено автором · ждёт проверки", f-two is "Открыто · блокер",
  //    and version strip warns that new version 222222222222 awaits review (last reviewed 111111111111)!
  const fOneMid = findInTree(rootHandles.appRoot, "roomFinding_r-ui-1_f-one");
  const fTwoMid = findInTree(rootHandles.appRoot, "roomFinding_r-ui-1_f-two");
  const verStripMid = findInTree(rootHandles.appRoot, "roomVersionStrip_r-ui-1");
  assert(fOneMid, "f-one finding card should render");
  assert(fTwoMid, "f-two finding card should render");
  assert(verStripMid, "version strip should render");
  assert(fOneMid.textContent.includes("Исправлено автором · ждёт проверки"), fOneMid.textContent);
  assert(fOneMid.textContent.includes("@ 222222222222"), fOneMid.textContent);
  assert(fOneMid.textContent.includes("Added guard in store.py"), fOneMid.textContent);
  assert(fTwoMid.textContent.includes("Открыто · блокер"), fTwoMid.textContent);
  assert(verStripMid.textContent.includes("222222222222"), verStripMid.textContent);
  assert(verStripMid.textContent.includes("Новая версия ждёт проверки (ревьюер проверял 111111111111)"), verStripMid.textContent);
  assert(verStripMid.textContent.includes("Проверки автора: 101/101 OK"), verStripMid.textContent);

  // 2. Final verified state: both findings show "Проверено ревьюером ✓" @ 333333333333 and version strip shows verified!
  curProjFixture = fixtures.proj_done;
  activeES.emit("room_update", { event_seq: 99, project: curProjFixture, room: curProjFixture.latest_room });
  await new Promise(r => setImmediate(r));
  await new Promise(r => setImmediate(r));

  const fOneDone = findInTree(rootHandles.appRoot, "roomFinding_r-ui-1_f-one");
  const fTwoDone = findInTree(rootHandles.appRoot, "roomFinding_r-ui-1_f-two");
  const verStripDone = findInTree(rootHandles.appRoot, "roomVersionStrip_r-ui-1");
  assert(fOneDone.textContent.includes("Проверено ревьюером ✓"), fOneDone.textContent);
  assert(fTwoDone.textContent.includes("Проверено ревьюером ✓"), fTwoDone.textContent);
  assert(fTwoDone.textContent.includes("@ 333333333333"), fTwoDone.textContent);
  assert(verStripDone.textContent.includes("Проверено ревьюером: 333333333333 ✓"), verStripDone.textContent);
  assert(verStripDone.textContent.includes("Проверки ревьюера: 105/105 OK"), verStripDone.textContent);

  // 3. Plain non-Git standalone room without findings renders zero version strip and zero findings box:
  ctx.navigateTo("r-plain");
  await new Promise(r => setImmediate(r));
  await new Promise(r => setImmediate(r));
  assert.strictEqual(findInTree(rootHandles.appRoot, "roomVersionStrip_r-plain"), null);
  assert.strictEqual(findInTree(rootHandles.appRoot, "roomFindingsCard_r-plain"), null);
})().catch((err) => {
  console.error(err);
  process.exit(1);
});
""",
                encoding="utf-8",
            )

            proc = subprocess.run(
                [node_bin, str(driver_js), str(ui_js_file), str(data_file)],
                capture_output=True,
                text=True,
                check=False,
            )
            self.assertEqual(proc.returncode, 0, msg=f"STDOUT:\n{proc.stdout}\nSTDERR:\n{proc.stderr}")

    def test_reviewer_cannot_verify_or_approve_on_mismatched_sha_but_can_return_remarks_and_short_sha_matches(
        self,
    ) -> None:
        """Review #6 P1 #1: block verified/done when reviewer SHA mismatches author head_commit; allow return & short-vs-full SHA."""
        sha_a = "aaaaaaaaaaaa1111111111112222222222223333"
        sha_b = "bbbbbbbbbbbb4444444444445555555555556666"

        with tempfile.TemporaryDirectory() as tmp_str:
            harness = SwappableServerHarness(Path(tmp_str) / "mismatch.db")
            self.addCleanup(harness.close)
            c = harness.client(harness.admin_token)

            c.create_project(
                title="Final SHA gate",
                goal="Prevent stale-SHA project approval",
                done_items=["Stage 1"],
                remaining_items=[],
                final_review=True,
                project_id="p-sha",
                room_id="r-sha-1",
                artifacts=[
                    {
                        "key": "core-art",
                        "title": "Core deliverable",
                        "status": "ready",
                        "summary": "Ready for final verification.",
                    }
                ],
                head_commit=sha_a,
                verification="158/158 OK on A",
                initial_turn={
                    "action": "review",
                    "summary_primary": "Submitted A.",
                    "summary_next": "Final review.",
                },
            )
            c.send_project_turn(
                "p-sha",
                "r-sha-1",
                "reviewer",
                1,
                "Found blocker on A",
                "Fix on B",
                action="return",
                reviewed_commit=sha_a,
                findings=[{"key": "blk-1", "title": "Check commit match before closing"}],
            )
            c.send_project_turn(
                "p-sha",
                "r-sha-1",
                "author",
                2,
                "Fixed on B",
                "Re-verify on B",
                action="review",
                head_commit=sha_b,
                verification="160/160 OK on B",
                findings=[
                    {
                        "key": "blk-1",
                        "status": "addressed",
                        "resolution": "Added commit_mismatch check inside add_turn transaction.",
                    }
                ],
            )

            # 1. Reviewer sends stale `reviewed_commit=sha_a` with `verified` and `done` -> 409 commit_mismatch, zero side effects!
            with self.assertRaises(RemoteAPIError) as ctx_stale_sha:
                c.send_project_turn(
                    "p-sha",
                    "r-sha-1",
                    "reviewer",
                    3,
                    "Premature approval on A",
                    "Done",
                    action="done",
                    reviewed_commit=sha_a,
                    findings=[{"key": "blk-1", "status": "verified"}],
                )
            self.assertEqual(ctx_stale_sha.exception.status, 409)
            self.assertEqual(ctx_stale_sha.exception.code, "commit_mismatch")
            self.assertIn(sha_a, ctx_stale_sha.exception.message)
            self.assertIn(sha_b, ctx_stale_sha.exception.message)

            proj_after_reject = c.get_project("p-sha")
            self.assertEqual(proj_after_reject["status"], "active")
            self.assertFalse(proj_after_reject["approved_by_reviewer"])
            self.assertEqual(proj_after_reject["artifacts"][0]["status"], "ready")
            self.assertEqual(proj_after_reject["active_room"]["turn_count"], 3)
            self.assertEqual(proj_after_reject["active_room"]["findings"][0]["status"], "addressed")

            # 2. Reviewer omits `reviewed_commit` while prior `reviewed_commit=sha_a` mismatches `head_commit=sha_b` -> 409!
            with self.assertRaises(RemoteAPIError) as ctx_omitted_stale:
                c.send_project_turn(
                    "p-sha",
                    "r-sha-1",
                    "reviewer",
                    3,
                    "Omitted reviewed_commit after new head_commit",
                    "Done",
                    action="done",
                    findings=[{"key": "blk-1", "status": "verified"}],
                )
            self.assertEqual(ctx_omitted_stale.exception.status, 409)
            self.assertEqual(ctx_omitted_stale.exception.code, "commit_mismatch")
            self.assertIn(sha_a, ctx_omitted_stale.exception.message)
            self.assertIn(sha_b, ctx_omitted_stale.exception.message)

            # 3. Reviewer ALSO cannot confirm `status='verified'` on `action='return'` with stale `reviewed_commit=sha_a`:
            with self.assertRaises(RemoteAPIError) as ctx_ver_return:
                c.send_project_turn(
                    "p-sha",
                    "r-sha-1",
                    "reviewer",
                    3,
                    "Verify on wrong SHA",
                    "Return",
                    action="return",
                    reviewed_commit=sha_a,
                    findings=[{"key": "blk-1", "status": "verified"}],
                )
            self.assertEqual(ctx_ver_return.exception.status, 409)
            self.assertEqual(ctx_ver_return.exception.code, "commit_mismatch")

            # 4. Returning remarks on an older SHA WITHOUT `verified` or `done` remains allowed:
            r_old_note = c.send_project_turn(
                "p-sha",
                "r-sha-1",
                "reviewer",
                3,
                "Additional remark spotted while re-reading A",
                "Confirm on B",
                action="return",
                reviewed_commit=sha_a,
                findings=[{"key": "blk-2", "title": "Also cover standalone rooms"}],
            )
            self.assertEqual(r_old_note["room"]["ball"], "developer")

            c.send_project_turn(
                "p-sha",
                "r-sha-1",
                "author",
                4,
                "Covered standalone rooms on B",
                "Approve on B",
                action="review",
                head_commit=sha_b,
                findings=[
                    {"key": "blk-2", "status": "addressed", "resolution": "Added standalone test."}
                ],
            )

            # 5. Abbreviated 12-char SHA prefix of `sha_b` matches full 40-char `sha_b` and approves cleanly!
            approved = c.send_project_turn(
                "p-sha",
                "r-sha-1",
                "reviewer",
                5,
                "Verified both fixes on B",
                "Completed",
                action="done",
                reviewed_commit=sha_b[:12],
                verification="162/162 OK on B",
                findings=[
                    {"key": "blk-1", "status": "verified"},
                    {"key": "blk-2", "status": "verified"},
                ],
            )
            self.assertEqual(approved["project"]["status"], "completed")
            self.assertTrue(approved["project"]["approved_by_reviewer"])
            self.assertEqual(approved["project"]["artifacts"][0]["status"], "verified")
            self.assertTrue(approved["room"]["version_binding"]["head_verified"])

            # 6. Standalone room also rejects `done` on mismatched SHA:
            c.create_room(
                title="Standalone SHA mismatch",
                room_id="r-stand-sha",
                head_commit=sha_b,
                initial_turn={
                    "action": "review",
                    "summary_primary": "Submitted B",
                    "summary_next": "Review",
                },
            )
            with self.assertRaises(RemoteAPIError) as ctx_stand_sha:
                c.send_turn(
                    room_id="r-stand-sha",
                    actor="reviewer",
                    expected_turn_seq=1,
                    action="done",
                    reviewed_commit=sha_a,
                    summary_primary="Wrong SHA",
                    summary_next="Done",
                )
            self.assertEqual(ctx_stand_sha.exception.status, 409)
            self.assertEqual(ctx_stand_sha.exception.code, "commit_mismatch")
            self.assertEqual(c.get_room("r-stand-sha")["ball"], "reviewer")

    def test_client_preserves_conflicting_initial_fields_and_blocks_author_reviewed_commit_on_old_server(
        self,
    ) -> None:
        """Review #6 P1 #2: ReviewClient must not clobber initial_turn.findings/commits and must block initial_turn.reviewed_commit."""
        with tempfile.TemporaryDirectory() as tmp_str:
            harness = SwappableServerHarness(Path(tmp_str) / "client_conflict.db")
            self.addCleanup(harness.close)
            c = harness.client(harness.admin_token)

            # 1. Conflicting `initial_turn.findings` (blocker) vs `findings` (non-blocking) in `create_room(action='done')` -> 400!
            with self.assertRaises(RemoteAPIError) as ctx_cr_conf:
                c.create_room(
                    title="Conflict room",
                    room_id="r-conf-never",
                    findings=[{"key": "n1", "severity": "non_blocking", "title": "Nit"}],
                    initial_turn={
                        "action": "done",
                        "summary_primary": "Done",
                        "summary_next": "None",
                        "findings": [{"key": "b1", "severity": "blocking", "title": "Hidden blocker"}],
                    },
                )
            self.assertEqual(ctx_cr_conf.exception.status, 400)
            self.assertIn("conflicting findings", ctx_cr_conf.exception.message)
            with self.assertRaises(RemoteAPIError) as ctx_404:
                c.get_room("r-conf-never")
            self.assertEqual(ctx_404.exception.status, 404)

            # 2. Conflicting `initial_turn.findings` and `initial_turn.head_commit` in `create_project` -> 400!
            with self.assertRaises(RemoteAPIError) as ctx_cp_conf:
                c.create_project(
                    title="Conflict project",
                    goal="Goal",
                    remaining_items=["Step 1"],
                    project_id="p-conf-never",
                    findings=[{"key": "n1", "severity": "non_blocking", "title": "Nit"}],
                    initial_turn={
                        "action": "review",
                        "summary_primary": "S",
                        "summary_next": "N",
                        "findings": [{"key": "b1", "severity": "blocking", "title": "Blocker"}],
                    },
                )
            self.assertEqual(ctx_cp_conf.exception.status, 400)
            self.assertIn("conflicting findings", ctx_cp_conf.exception.message)

            with self.assertRaises(RemoteAPIError) as ctx_hc_conf:
                c.create_room(
                    title="Conflict commit",
                    room_id="r-hc-never",
                    head_commit="aaaa1111bbbb2222",
                    initial_turn={
                        "action": "review",
                        "summary_primary": "S",
                        "summary_next": "N",
                        "head_commit": "cccc3333dddd4444",
                    },
                )
            self.assertEqual(ctx_hc_conf.exception.status, 400)
            self.assertIn("conflicting head_commit", ctx_hc_conf.exception.message)

            # Identical values on both `initial_turn` and keyword args remain allowed:
            same_findings = [{"key": "b-same", "severity": "blocking", "title": "Same blocker"}]
            ok_room = c.create_room(
                title="Identical fields",
                room_id="r-same-ok",
                head_commit="aaaa1111bbbb2222",
                findings=same_findings,
                initial_turn={
                    "action": "review",
                    "summary_primary": "S",
                    "summary_next": "N",
                    "head_commit": "aaaa1111bbbb2222",
                    "findings": same_findings,
                },
            )
            self.assertEqual(len(ok_room["findings"]), 1)

            # 3. `initial_turn.reviewed_commit` against an OLD pre-Stage-A server fails BEFORE POST (`GET /api/health` only):
            old_calls: list[tuple[str, str]] = []

            def fake_old_transport(
                method: str,
                path: str,
                headers: dict[str, str],
                body: bytes | None,
                timeout: float,
            ) -> tuple[int, bytes]:
                old_calls.append((method, path))
                old_client._capture_response_headers(
                    {"X-XReview-Capabilities": "goal_spec,artifacts,project_pause,site_skill"}
                )
                return 200, b'{"status":"ok","version":"395f2b7"}'

            old_client = ReviewClient(base_url="http://127.0.0.1:8765", transport=fake_old_transport)
            with self.assertRaises(RemoteAPIError) as ctx_old_rc:
                old_client.create_room(
                    title="Old server reviewed_commit leak",
                    initial_turn={
                        "action": "review",
                        "summary_primary": "S",
                        "summary_next": "N",
                        "reviewed_commit": "aaaa1111bbbb2222",
                    },
                )
            self.assertEqual(ctx_old_rc.exception.status, 501)
            self.assertEqual(old_calls, [("GET", "/api/health")])

    def test_addressed_and_dismissed_require_fresh_resolution_in_current_patch(self) -> None:
        """Review #6 P2 #3: transitioning to addressed or dismissed cannot inherit the partner's previous resolution."""
        with tempfile.TemporaryDirectory() as tmp_str:
            harness = SwappableServerHarness(Path(tmp_str) / "res_inherit.db")
            self.addCleanup(harness.close)
            c = harness.client(harness.admin_token)

            c.create_room(
                title="Resolution ownership",
                room_id="r-res",
                initial_turn={"action": "review", "summary_primary": "S", "summary_next": "N"},
            )
            c.send_turn(
                room_id="r-res",
                actor="reviewer",
                expected_turn_seq=1,
                action="return",
                findings=[{"key": "b1", "title": "Fix retry loop"}],
                summary_primary="Opened b1",
                summary_next="Fix",
            )
            c.send_turn(
                room_id="r-res",
                actor="author",
                expected_turn_seq=2,
                action="review",
                findings=[
                    {"key": "b1", "status": "addressed", "resolution": "Author fix description"}
                ],
                summary_primary="Addressed b1",
                summary_next="Verify",
            )

            # Reviewer cannot transition `addressed -> dismissed` without passing a dismissal reason in THIS update:
            with self.assertRaises(RemoteAPIError) as ctx_dis_prog:
                c.update_progress(
                    room_id="r-res",
                    actor="reviewer",
                    expected_turn_seq=3,
                    findings=[{"key": "b1", "status": "dismissed"}],
                )
            self.assertEqual(ctx_dis_prog.exception.status, 400)

            with self.assertRaises(RemoteAPIError) as ctx_dis_send:
                c.send_turn(
                    room_id="r-res",
                    actor="reviewer",
                    expected_turn_seq=3,
                    action="done",
                    findings=[{"key": "b1", "status": "dismissed"}],
                    summary_primary="Dismissed without reason",
                    summary_next="Done",
                )
            self.assertEqual(ctx_dis_send.exception.status, 400)

            # Reviewer reopens with a failure comment -> Author cannot mark `open -> addressed` without a new fix resolution!
            c.send_turn(
                room_id="r-res",
                actor="reviewer",
                expected_turn_seq=3,
                action="return",
                findings=[
                    {"key": "b1", "status": "open", "resolution": "Всё ещё падает при тайм-ауте"}
                ],
                summary_primary="Reopened b1",
                summary_next="Fix timeout",
            )
            with self.assertRaises(RemoteAPIError) as ctx_addr_prog:
                c.update_progress(
                    room_id="r-res",
                    actor="author",
                    expected_turn_seq=4,
                    findings=[{"key": "b1", "status": "addressed"}],
                )
            self.assertEqual(ctx_addr_prog.exception.status, 400)

            with self.assertRaises(RemoteAPIError) as ctx_addr_send:
                c.send_turn(
                    room_id="r-res",
                    actor="author",
                    expected_turn_seq=4,
                    action="review",
                    findings=[{"key": "b1", "status": "addressed"}],
                    summary_primary="Addressed without resolution",
                    summary_next="Verify",
                )
            self.assertEqual(ctx_addr_send.exception.status, 400)

            # Author provides fresh resolution, then updates `location` without losing stored resolution:
            c.update_progress(
                room_id="r-res",
                actor="author",
                expected_turn_seq=4,
                findings=[
                    {
                        "key": "b1",
                        "status": "addressed",
                        "resolution": "Added monotonic deadline guard",
                    }
                ],
            )
            prog_loc = c.update_progress(
                room_id="r-res",
                actor="author",
                expected_turn_seq=4,
                findings=[{"key": "b1", "location": "xreview/client.py:210"}],
            )
            self.assertEqual(prog_loc["room"]["findings"][0]["status"], "addressed")
            self.assertEqual(
                prog_loc["room"]["findings"][0]["resolution"],
                "Added monotonic deadline guard",
            )
            self.assertEqual(
                prog_loc["room"]["findings"][0]["location"],
                "xreview/client.py:210",
            )

    def test_readdressed_and_reverified_via_progress_bind_new_commit_and_symbolic_refs_rejected(
        self,
    ) -> None:
        """Review #6 P2 #4 + migration note: progress+send rebinds new commit, SHA-less verification stays unbound, refs rejected."""
        sha_a = "11111111aaaaaaaabbbbbbbbccccccccdddddddd"
        sha_b = "22222222bbbbbbbbccccccccddddddddeeeeeeee"
        sha_c = "33333333ccccccccddddddddeeeeeeeeffffffff"
        sha_d = "44444444ddddddddeeeeeeeeffffffff00000000"

        with tempfile.TemporaryDirectory() as tmp_str:
            db_path = Path(tmp_str) / "rebind.db"
            harness = SwappableServerHarness(db_path)
            self.addCleanup(harness.close)
            c = harness.client(harness.admin_token)

            # Symbolic branch/HEAD names are rejected as mutable non-SHA identifiers (#4c):
            for bad_ref in ("HEAD", "main", "origin/main", "v1.2.0"):
                with self.assertRaises(RemoteAPIError) as ctx_ref:
                    c.create_room(
                        title="Symbolic ref check",
                        head_commit=bad_ref,
                        initial_turn={"action": "review", "summary_primary": "S", "summary_next": "N"},
                    )
                self.assertEqual(ctx_ref.exception.status, 400)

            c.create_room(
                title="Rebind commits",
                room_id="r-rebind",
                head_commit=sha_a,
                initial_turn={"action": "review", "summary_primary": "Turn 1", "summary_next": "Review"},
            )
            c.send_turn(
                room_id="r-rebind",
                actor="reviewer",
                expected_turn_seq=1,
                action="return",
                reviewed_commit=sha_a,
                verification="tests A",
                findings=[
                    {"key": "b-keep", "title": "Keep B commit when omitted"},
                    {"key": "b-reopen", "title": "Reopen and re-address on C"},
                ],
                summary_primary="Opened 2 findings",
                summary_next="Fix",
            )
            c.send_turn(
                room_id="r-rebind",
                actor="author",
                expected_turn_seq=2,
                action="review",
                head_commit=sha_b,
                findings=[
                    {"key": "b-keep", "status": "addressed", "resolution": "Fixed on B"},
                    {"key": "b-reopen", "status": "addressed", "resolution": "First attempt on B"},
                ],
                summary_primary="Addressed on B",
                summary_next="Review B",
            )

            # Turn 4 (#4b): Reviewer verifies `b-keep` on B, reopens `b-reopen`:
            c.send_turn(
                room_id="r-rebind",
                actor="reviewer",
                expected_turn_seq=3,
                action="return",
                reviewed_commit=sha_b,
                verification="tests B",
                findings=[
                    {"key": "b-keep", "status": "verified"},
                    {"key": "b-reopen", "status": "open", "resolution": "Incomplete on B"},
                ],
                summary_primary="Verified b-keep on B; reopened b-reopen",
                summary_next="Fix b-reopen on C",
            )

            # Turn 5 (#4a): Author marks `b-reopen` addressed via `progress`, then sends `head_commit=sha_c`:
            c.update_progress(
                room_id="r-rebind",
                actor="author",
                expected_turn_seq=4,
                findings=[
                    {
                        "key": "b-reopen",
                        "status": "addressed",
                        "resolution": "Second complete fix on C",
                    }
                ],
            )
            t5 = c.send_turn(
                room_id="r-rebind",
                actor="author",
                expected_turn_seq=4,
                action="review",
                head_commit=sha_c,
                summary_primary="Fixed b-reopen on C",
                summary_next="Review C",
            )
            by_k_t5 = {f["key"]: f for f in t5["room"]["findings"]}
            self.assertEqual(by_k_t5["b-reopen"]["addressed_commit"], sha_c)
            self.assertNotIn("pending_commit_seq", by_k_t5["b-reopen"])

            # Turn 6 (#4b): Reviewer sends `verification="lint on C"` WITHOUT `reviewed_commit`:
            # `version_binding.reviewer_verification` MUST remain "tests B" (bound to `reviewed_commit=sha_b`),
            # while Turn 6 itself stores `verification="lint on C"`!
            t6 = c.send_turn(
                room_id="r-rebind",
                actor="reviewer",
                expected_turn_seq=5,
                action="return",
                verification="lint on C",
                summary_primary="Need one minor tweak on D",
                summary_next="Send D",
            )
            self.assertEqual(t6["turn"]["verification"], "lint on C")
            self.assertEqual(t6["room"]["version_binding"]["reviewed_commit"], sha_b)
            self.assertEqual(t6["room"]["version_binding"]["reviewer_verification"], "tests B")

            # Turn 7 & 8 (#4a): Author sends `sha_d`; Reviewer explicitly re-verifies `b-reopen` via `progress`
            # (omitting `b-keep`), then sends `reviewed_commit=sha_d` -> `b-reopen` binds `sha_d`, `b-keep` keeps `sha_b`!
            c.send_turn(
                room_id="r-rebind",
                actor="author",
                expected_turn_seq=6,
                action="review",
                head_commit=sha_d,
                summary_primary="Pushed D",
                summary_next="Final check on D",
            )
            c.update_progress(
                room_id="r-rebind",
                actor="reviewer",
                expected_turn_seq=7,
                findings=[{"key": "b-reopen", "status": "verified"}],
            )
            t8 = c.send_turn(
                room_id="r-rebind",
                actor="reviewer",
                expected_turn_seq=7,
                action="done",
                reviewed_commit=sha_d,
                verification="tests D",
                summary_primary="Verified on D",
                summary_next="Done",
            )
            by_k_t8 = {f["key"]: f for f in t8["room"]["findings"]}
            self.assertEqual(by_k_t8["b-reopen"]["verified_commit"], sha_d)
            self.assertEqual(by_k_t8["b-keep"]["verified_commit"], sha_b)

            # Now re-verify an ALREADY-verified finding via `progress` + `send` on a new room to prove explicit re-verify updates commit:
            c.create_room(
                title="Explicit re-verify",
                room_id="r-rever",
                head_commit=sha_a,
                initial_turn={"action": "review", "summary_primary": "S", "summary_next": "N"},
            )
            c.send_turn(
                room_id="r-rever",
                actor="reviewer",
                expected_turn_seq=1,
                action="return",
                reviewed_commit=sha_a,
                findings=[{"key": "b1", "title": "Item 1"}, {"key": "b2", "title": "Item 2"}],
                summary_primary="2 items",
                summary_next="Fix",
            )
            c.send_turn(
                room_id="r-rever",
                actor="author",
                expected_turn_seq=2,
                action="review",
                head_commit=sha_b,
                findings=[{"key": "b1", "status": "addressed", "resolution": "Fixed b1"}],
                summary_primary="Fixed b1",
                summary_next="Check",
            )
            c.send_turn(
                room_id="r-rever",
                actor="reviewer",
                expected_turn_seq=3,
                action="return",
                reviewed_commit=sha_b,
                findings=[{"key": "b1", "status": "verified"}],
                summary_primary="Verified b1 on B",
                summary_next="Fix b2",
            )
            c.send_turn(
                room_id="r-rever",
                actor="author",
                expected_turn_seq=4,
                action="review",
                head_commit=sha_c,
                findings=[{"key": "b2", "status": "addressed", "resolution": "Fixed b2 on C"}],
                summary_primary="Fixed b2 on C",
                summary_next="Verify both on C",
            )
            # Explicitly re-verify `b1` (already verified on B) + `b2` via `progress`, then `send(reviewed_commit=sha_c)`:
            c.update_progress(
                room_id="r-rever",
                actor="reviewer",
                expected_turn_seq=5,
                findings=[
                    {"key": "b1", "status": "verified"},
                    {"key": "b2", "status": "verified"},
                ],
            )
            rev_c_out = c.send_turn(
                room_id="r-rever",
                actor="reviewer",
                expected_turn_seq=5,
                action="done",
                reviewed_commit=sha_c,
                summary_primary="Re-verified both on C",
                summary_next="Done",
            )
            for f_item in rev_c_out["room"]["findings"]:
                self.assertEqual(f_item["verified_commit"], sha_c)

            # Migration note: inject a pre-Stage-A `project_snapshot_json` lacking `findings`/`version_binding` on `active_room` & `latest_room`
            # and replay global `/api/events` (`include_turns=False`) to confirm alignment with `event.room`!
            c.create_project(
                title="Legacy SSE Replay Project",
                goal="Check global SSE replay hydration",
                remaining_items=["Step 1"],
                project_id="p-leg-sse",
                room_id="r-leg-sse",
                initial_turn={"action": "review", "summary_primary": "S", "summary_next": "N"},
            )
            raw_conn = sqlite3.connect(str(db_path))
            ev_row = raw_conn.execute(
                "SELECT event_seq, snapshot_json, project_snapshot_json FROM room_events WHERE project_id = 'p-leg-sse' ORDER BY event_seq DESC LIMIT 1"
            ).fetchone()
            assert ev_row is not None
            ev_seq_leg = int(ev_row[0])
            r_snap = json.loads(ev_row[1])
            p_snap = json.loads(ev_row[2])
            for k_drop in ("findings", "findings_summary", "version_binding"):
                r_snap.pop(k_drop, None)
                if isinstance(p_snap.get("active_room"), dict):
                    p_snap["active_room"].pop(k_drop, None)
                if isinstance(p_snap.get("latest_room"), dict):
                    p_snap["latest_room"].pop(k_drop, None)
            raw_conn.execute(
                "UPDATE room_events SET snapshot_json = ?, project_snapshot_json = ? WHERE event_seq = ?",
                (json.dumps(r_snap), json.dumps(p_snap), ev_seq_leg),
            )
            raw_conn.commit()
            raw_conn.close()

            with c.stream_events(after_seq=ev_seq_leg - 1, max_events=1) as events_iter:
                replayed_events = list(events_iter)
            self.assertEqual(len(replayed_events), 1)
            ev_data = replayed_events[0].data
            for nested_name in ("active_room", "latest_room"):
                nested_r = ev_data["project"][nested_name]
                self.assertEqual(nested_r["findings"], [])
                self.assertEqual(nested_r["findings_summary"]["total"], 0)
                self.assertEqual(nested_r["version_binding"], ev_data["room"]["version_binding"])

    def test_dashboard_ui_open_non_blocking_done_wording_and_dismissed_vs_verified_counts_in_node_vm(
        self,
    ) -> None:
        """Review #6 P2 #5: closed room with open non-blocking finding must not say 'замечаний нет'; separate verified vs dismissed."""
        node_bin = shutil.which("node")
        if node_bin is None:
            self.skipTest("node is not installed")

        script_start = DASHBOARD_HTML.index("<script>") + len("<script>")
        script_end = DASHBOARD_HTML.rindex("</script>")
        ui_js = DASHBOARD_HTML[script_start:script_end]

        with tempfile.TemporaryDirectory() as tmp_str:
            tmp_path = Path(tmp_str)
            harness = SwappableServerHarness(tmp_path / "ui_p2_5.db")
            self.addCleanup(harness.close)
            c = harness.client(harness.admin_token)

            sha = "abcdef0123456789abcdef0123456789abcdef01"
            c.create_room(
                title="Mixed findings close",
                room_id="r-mixed",
                head_commit=sha,
                initial_turn={"action": "review", "summary_primary": "Draft", "summary_next": "Review"},
            )
            c.send_turn(
                room_id="r-mixed",
                actor="reviewer",
                expected_turn_seq=1,
                action="return",
                reviewed_commit=sha,
                findings=[
                    {"key": "b-ver", "severity": "blocking", "title": "Blocker to verify"},
                    {"key": "b-dis", "severity": "blocking", "title": "Blocker to dismiss"},
                    {"key": "nb-open", "severity": "non_blocking", "title": "Open non-blocking suggestion"},
                ],
                summary_primary="Opened 2 blockers and 1 non-blocking suggestion.",
                summary_next="Handle blockers.",
            )
            c.send_turn(
                room_id="r-mixed",
                actor="author",
                expected_turn_seq=2,
                action="review",
                head_commit=sha,
                findings=[{"key": "b-ver", "status": "addressed", "resolution": "Fixed b-ver"}],
                summary_primary="Fixed b-ver.",
                summary_next="Approve.",
            )
            c.send_turn(
                room_id="r-mixed",
                actor="reviewer",
                expected_turn_seq=3,
                action="done",
                reviewed_commit=sha,
                findings=[
                    {"key": "b-ver", "status": "verified"},
                    {"key": "b-dis", "status": "dismissed", "resolution": "Not applicable to SQLite WAL"},
                ],
                summary_primary="Approved with 1 open non-blocking note.",
                summary_next="Done.",
            )
            mixed_room = c.get_room("r-mixed")

            ui_js_file = tmp_path / "ui.js"
            ui_js_file.write_text(ui_js, encoding="utf-8")
            fixture_file = tmp_path / "mixed.json"
            fixture_file.write_text(json.dumps({"mixed_room": mixed_room}, ensure_ascii=False), encoding="utf-8")

            driver_js = tmp_path / "driver_p2_5.js"
            driver_js.write_text(
                r"""
const fs = require("fs");
const vm = require("vm");
const assert = require("assert");

const uiCode = fs.readFileSync(process.argv[2], "utf8");
const { mixed_room } = JSON.parse(fs.readFileSync(process.argv[3], "utf8"));

class Element {
  constructor(tag) {
    this.tagName = tag.toUpperCase();
    this.className = "";
    this._text = "";
    this.id = "";
    this.title = "";
    this.children = [];
    this.dataset = {};
    this.style = {};
    this.listeners = {};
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
  append(...nodes) { for (const n of nodes) if (n) this.children.push(n); }
  appendChild(n) { if (n) this.children.push(n); return n; }
  replaceChildren(...nodes) { this.children = [...nodes]; this._text = ""; }
  addEventListener(ev, fn) { (this.listeners[ev] = this.listeners[ev] || []).push(fn); }
  click() { for (const fn of (this.listeners.click || [])) fn({ preventDefault() {}, stopPropagation() {} }); }
}

const handles = {
  homeBtn: new Element("button"),
  navProjectsScreenBtn: new Element("button"),
  navSessionsScreenBtn: new Element("button"),
  topCountTag: new Element("span"),
  topRoomRoles: new Element("span"),
  ssePill: new Element("span"),
  sseText: new Element("span"),
  appRoot: new Element("main"),
};

let activeES = null;
const winLoc = { pathname: "/r/r-mixed", origin: "http://127.0.0.1:8765" };
class FakeEventSource {
  constructor() { this.handlers = {}; activeES = this; }
  addEventListener(t, fn) { (this.handlers[t] = this.handlers[t] || []).push(fn); }
  emit(t, obj) { for (const fn of (this.handlers[t] || [])) fn({ data: JSON.stringify(obj) }); }
  close() {}
}

const ctx = vm.createContext({
  window: {
    location: winLoc,
    history: { state: null, pushState(_s, _t, u) { winLoc.pathname = u; }, replaceState(_s, _t, u) { winLoc.pathname = u; } },
    addEventListener() {},
  },
  document: {
    title: "",
    activeElement: null,
    createElement: (t) => new Element(t),
    getElementById: (id) => handles[id] || null,
    querySelectorAll: () => [],
  },
  navigator: {},
  EventSource: FakeEventSource,
  setInterval: () => 1,
  clearInterval: () => {},
  setTimeout: () => 1,
  fetch: async (url) => {
    if (url === "/api/auth") return { ok: true, status: 200, json: async () => ({ require_read_auth: false, authenticated: true }) };
    if (url === "/api/rooms/r-mixed") return { ok: true, status: 200, json: async () => ({ room: mixed_room }) };
    return { ok: false, status: 404, json: async () => ({}) };
  },
});

vm.runInContext(uiCode, ctx);

(async () => {
  await new Promise(r => setImmediate(r));
  activeES.emit("snapshot", { event_seq: 5, rooms: [mixed_room], projects: [] });
  await new Promise(r => setImmediate(r));
  await new Promise(r => setImmediate(r));

  const pageText = handles.appRoot.textContent;
  assert(!pageText.includes("Завершено · замечаний нет"), pageText);
  assert(!pageText.includes("Ревью закрыто без замечаний"), pageText);
  assert(!pageText.includes("2 из 2 ✓"), pageText);
  assert(pageText.includes("Завершено · открытых блокеров нет"), pageText);
  assert(pageText.includes("Ревью одобрено · открытых блокеров нет"), pageText);
  assert(pageText.includes("Закрыто блокеров: 2 из 2 (пров.: 1, снято: 1) ✓"), pageText);
  assert(pageText.includes("Открыто · неблокер"), pageText);

  // Sessions overview footer also separates verified vs dismissed instead of "2/2 проверено ✓":
  vm.runInContext('navigateToScreen("sessions"); overviewFilterByScreen.sessions = "done"; render();', ctx);
  const ovText = handles.appRoot.textContent;
  assert(!ovText.includes("2/2 проверено"), ovText);
  assert(ovText.includes("блокеры закрыты: 2/2 (пров.: 1, снято: 1) ✓"), ovText);
  assert(ovText.includes("Одобрено · открытых блокеров нет"), ovText);
})().catch((err) => {
  console.error(err);
  process.exit(1);
});
""",
                encoding="utf-8",
            )
            proc = subprocess.run(
                [node_bin, str(driver_js), str(ui_js_file), str(fixture_file)],
                capture_output=True,
                text=True,
                check=False,
            )
            self.assertEqual(proc.returncode, 0, msg=f"STDOUT:\n{proc.stdout}\nSTDERR:\n{proc.stderr}")

    def test_pending_progress_confirmations_stay_bound_through_field_refinements_and_cancel_on_reopen_or_dismiss(
        self,
    ) -> None:
        """Review #6 Turn #4 P1: progress verify/address followed by location/title/key-only edit in send enforces & stamps SHA."""
        sha_a = "aaaa11111111aaaa11111111aaaa11111111aaaa"
        sha_b = "bbbb22222222bbbb22222222bbbb22222222bbbb"

        with tempfile.TemporaryDirectory() as tmp_str:
            harness = SwappableServerHarness(Path(tmp_str) / "pending_refine.db")
            self.addCleanup(harness.close)
            c = harness.client(harness.admin_token)

            c.create_room(
                title="Pending SHA binding",
                room_id="r-pend",
                head_commit=sha_a,
                initial_turn={"action": "review", "summary_primary": "Turn 1", "summary_next": "Review"},
            )
            c.send_turn(
                room_id="r-pend",
                actor="reviewer",
                expected_turn_seq=1,
                action="return",
                reviewed_commit=sha_a,
                findings=[
                    {"key": "b1", "title": "Original b1 title", "location": "orig.py:1"},
                    {"key": "b2", "title": "Original b2 title", "location": "orig.py:2"},
                ],
                summary_primary="Returned 2 blockers on A",
                summary_next="Fix on B",
            )

            # Author marks b1 addressed in `progress`, then refines `location` in `send` with `head_commit=sha_b`:
            c.update_progress(
                room_id="r-pend",
                actor="author",
                expected_turn_seq=2,
                findings=[{"key": "b1", "status": "addressed", "resolution": "Fixed b1 on B"}],
            )
            t3 = c.send_turn(
                room_id="r-pend",
                actor="author",
                expected_turn_seq=2,
                action="review",
                head_commit=sha_b,
                findings=[{"key": "b1", "location": "fixed.py:18"}],
                summary_primary="Fixed b1 on B with refined location",
                summary_next="Verify b1 on B",
            )
            by_k_t3 = {f["key"]: f for f in t3["room"]["findings"]}
            self.assertEqual(by_k_t3["b1"]["status"], "addressed")
            self.assertEqual(by_k_t3["b1"]["location"], "fixed.py:18")
            self.assertEqual(by_k_t3["b1"]["addressed_commit"], sha_b)

            # Reviewer marks `b1` verified in `progress`, then tries `send(action='return', reviewed_commit=sha_a)`
            # while passing location-only, key-only, or title-only patch for `b1` -> ALL must reject with 409 and zero state mutation!
            c.update_progress(
                room_id="r-pend",
                actor="reviewer",
                expected_turn_seq=3,
                findings=[{"key": "b1", "status": "verified"}],
            )
            for sneaky_patch in (
                [{"key": "b1", "location": "test.py:18"}],
                [{"key": "b1"}],
                [{"key": "b1", "title": "Sneaky title edit"}],
            ):
                with self.assertRaises(RemoteAPIError) as ctx_sneaky:
                    c.send_turn(
                        room_id="r-pend",
                        actor="reviewer",
                        expected_turn_seq=3,
                        action="return",
                        reviewed_commit=sha_a,
                        findings=sneaky_patch,
                        summary_primary="Trying stale SHA after progress verify",
                        summary_next="Should fail",
                    )
                self.assertEqual(ctx_sneaky.exception.status, 409)
                self.assertEqual(ctx_sneaky.exception.code, "commit_mismatch")
                snap_after_fail = c.get_room("r-pend")
                self.assertEqual(snap_after_fail["turn_count"], 3)
                self.assertEqual(snap_after_fail["ball"], "reviewer")
                b1_snap = {f["key"]: f for f in snap_after_fail["findings"]}["b1"]
                self.assertEqual(b1_snap["location"], "fixed.py:18")
                self.assertEqual(b1_snap["title"], "Original b1 title")

            # Retry with matching `reviewed_commit=sha_b` and location/title refinement succeeds and stamps `verified_commit=sha_b`:
            t4 = c.send_turn(
                room_id="r-pend",
                actor="reviewer",
                expected_turn_seq=3,
                action="return",
                reviewed_commit=sha_b,
                findings=[{"key": "b1", "location": "verified.py:22", "title": "Verified b1 title"}],
                summary_primary="Verified b1 on B; b2 still open",
                summary_next="Fix b2",
            )
            b1_t4 = {f["key"]: f for f in t4["room"]["findings"]}["b1"]
            self.assertEqual(b1_t4["status"], "verified")
            self.assertEqual(b1_t4["verified_commit"], sha_b)
            self.assertEqual(b1_t4["location"], "verified.py:22")
            self.assertEqual(b1_t4["title"], "Verified b1 title")
            self.assertTrue(t4["room"]["version_binding"]["head_verified"])

            # Cancelling a pending `progress --verify-finding` via `open` or `dismissed` allows `return` on an older SHA:
            sha_c = "cccc33333333cccc33333333cccc33333333cccc"
            c.send_turn(
                room_id="r-pend",
                actor="author",
                expected_turn_seq=4,
                action="review",
                head_commit=sha_c,
                findings=[{"key": "b2", "status": "addressed", "resolution": "Attempted b2 on C"}],
                summary_primary="Pushed C",
                summary_next="Review C",
            )
            c.update_progress(
                room_id="r-pend",
                actor="reviewer",
                expected_turn_seq=5,
                findings=[{"key": "b2", "status": "verified"}],
            )
            t6_cancel = c.send_turn(
                room_id="r-pend",
                actor="reviewer",
                expected_turn_seq=5,
                action="return",
                reviewed_commit=sha_b,
                findings=[{"key": "b2", "status": "open", "resolution": "Cancelled premature verify"}],
                summary_primary="Reopened b2",
                summary_next="Fix b2",
            )
            b2_t6 = {f["key"]: f for f in t6_cancel["room"]["findings"]}["b2"]
            self.assertEqual(b2_t6["status"], "open")
            self.assertEqual(b2_t6["verified_commit"], "")

    def test_selective_verified_artifact_keys_reject_mismatched_reviewed_commit(self) -> None:
        """Review #6 Turn #4 P2: non-empty verified_artifact_keys rejects mismatched reviewed_commit; non-Git & plain return work."""
        sha_a = "aaaa111122223333444455556666777788889999"
        sha_b = "bbbb999988887777666655554444333322221111"

        with tempfile.TemporaryDirectory() as tmp_str:
            harness = SwappableServerHarness(Path(tmp_str) / "art_sha.db")
            self.addCleanup(harness.close)
            c = harness.client(harness.admin_token)

            p = c.create_project(
                title="Artifact SHA gate",
                goal="Ensure code artifact verification matches head_commit",
                remaining_items=["Stage A", "Stage B"],
                project_id="p-art-sha",
                room_id="r-art-sha",
                artifacts=[
                    {
                        "key": "pkg",
                        "title": "Code package",
                        "status": "ready",
                        "summary": "Package ready for review.",
                    }
                ],
                head_commit=sha_a,
                initial_turn={"action": "review", "summary_primary": "Submitted A", "summary_next": "Review"},
            )
            c.send_project_turn(
                "p-art-sha",
                "r-art-sha",
                "reviewer",
                1,
                "Found issue on A",
                "Fix on B",
                action="return",
                reviewed_commit=sha_a,
            )
            t3 = c.send_project_turn(
                "p-art-sha",
                "r-art-sha",
                "author",
                2,
                "Fixed on B",
                "Verify pkg on B",
                action="review",
                head_commit=sha_b,
            )
            sv = int(t3["project"]["state_version"])

            # Mismatched `reviewed_commit=sha_a` (and omitted `reviewed_commit` with stale `prior_reviewed_commit=sha_a`)
            # MUST reject `verified_artifact_keys=["pkg"]` with 409 `commit_mismatch` and keep `pkg` in `ready`!
            for bad_rc in (sha_a, None):
                with self.assertRaises(RemoteAPIError) as ctx_art_sha:
                    c.send_project_turn(
                        "p-art-sha",
                        "r-art-sha",
                        "reviewer",
                        3,
                        "Verifying pkg on wrong SHA",
                        "Return",
                        action="return",
                        reviewed_commit=bad_rc,
                        verified_artifact_keys=["pkg"],
                        expected_state_version=sv,
                    )
                self.assertEqual(ctx_art_sha.exception.status, 409)
                self.assertEqual(ctx_art_sha.exception.code, "commit_mismatch")
                self.assertIn(sha_a, ctx_art_sha.exception.message)
                self.assertIn(sha_b, ctx_art_sha.exception.message)

            p_after = c.get_project("p-art-sha")
            self.assertEqual(p_after["artifacts"][0]["status"], "ready")
            self.assertEqual(p_after["state_version"], sv)
            self.assertEqual(p_after["active_room"]["turn_count"], 3)

            # Ordinary `return` on `sha_a` without `verified_artifact_keys` remains allowed:
            c.send_project_turn(
                "p-art-sha",
                "r-art-sha",
                "reviewer",
                3,
                "Note on A",
                "Confirm B",
                action="return",
                reviewed_commit=sha_a,
            )
            c.send_project_turn(
                "p-art-sha",
                "r-art-sha",
                "author",
                4,
                "Still on B",
                "Verify pkg on B",
                action="review",
                head_commit=sha_b,
            )

            # Matching `reviewed_commit=sha_b` promotes `pkg` to `verified`!
            ok_ver = c.send_project_turn(
                "p-art-sha",
                "r-art-sha",
                "reviewer",
                5,
                "Verified pkg on B",
                "Proceed to Stage B",
                action="return",
                reviewed_commit=sha_b,
                verified_artifact_keys=["pkg"],
                expected_state_version=sv,
            )
            self.assertEqual(ok_ver["project"]["artifacts"][0]["status"], "verified")

            # Non-Git project without `head_commit` promotes `verified_artifact_keys` unchanged:
            p_doc = c.create_project(
                title="Non-Git Doc Project",
                goal="Doc review",
                remaining_items=["Draft", "Final"],
                project_id="p-doc-only",
                room_id="r-doc-only",
                artifacts=[
                    {"key": "doc", "title": "Spec", "status": "ready", "summary": "Spec ready."}
                ],
                initial_turn={"action": "review", "summary_primary": "Draft", "summary_next": "Review"},
            )
            doc_ver = c.send_project_turn(
                "p-doc-only",
                "r-doc-only",
                "reviewer",
                1,
                "Spec verified",
                "Next stage",
                action="return",
                verified_artifact_keys=["doc"],
                expected_state_version=int(p_doc["state_version"]),
            )
            self.assertEqual(doc_ver["project"]["artifacts"][0]["status"], "verified")

    def test_cli_rejects_conflicting_findings_and_findings_file_sources_and_documents_hex_sha_help(
        self,
    ) -> None:
        """Review #6 Turn #4 P2: reject simultaneous findings & findings_file in start/progress/send; check hex SHA help."""
        with tempfile.TemporaryDirectory() as tmp_str:
            tmp_path = Path(tmp_str)
            harness = SwappableServerHarness(tmp_path / "cli_conf.db")
            self.addCleanup(harness.close)

            env_patch = patch.dict(
                os.environ,
                {
                    "XREVIEW_CONFIG_DIR": str(tmp_path / "cfg"),
                    "XREVIEW_STATE_DIR": str(tmp_path / "state"),
                    "XREVIEW_DISABLE_AUTO_UPDATE": "1",
                },
                clear=False,
            )

            file_findings = tmp_path / "blocker.json"
            file_findings.write_text(
                json.dumps([{"key": "b-file", "severity": "blocking", "title": "Blocker in file"}]),
                encoding="utf-8",
            )

            # 1. `start` payload with both `findings` (non-blocking) and `findings_file` (blocker) + `action='done'` MUST fail before creating room:
            start_pf = tmp_path / "start_conflict.json"
            start_pf.write_text(
                json.dumps(
                    {
                        "title": "Should not create",
                        "room_id": "r-cli-never",
                        "action": "done",
                        "summary": "Done",
                        "next": "None",
                        "findings": [{"key": "n-inline", "severity": "non_blocking", "title": "Nit"}],
                        "findings_file": str(file_findings),
                    }
                ),
                encoding="utf-8",
            )
            with (
                env_patch,
                patch("xreview.cli.ReviewClient", side_effect=lambda *a, **kw: harness.client(harness.admin_token)),
                self.assertRaises(ValueError) as ctx_start_conf,
            ):
                cli.main(["start", "--payload-file", str(start_pf)])
            self.assertIn("conflicting findings sources", str(ctx_start_conf.exception))
            with self.assertRaises(RemoteAPIError) as ctx_no_room:
                harness.client().get_room("r-cli-never")
            self.assertEqual(ctx_no_room.exception.status, 404)

            # Create a valid room using `findings_file` + additive `--finding` flag (distinct keys allowed):
            valid_start_pf = tmp_path / "start_valid.json"
            valid_start_pf.write_text(
                json.dumps(
                    {
                        "title": "Additive findings",
                        "room_id": "r-cli-ok",
                        "summary": "S",
                        "next": "N",
                        "findings_file": str(file_findings),
                    }
                ),
                encoding="utf-8",
            )
            buf_ok = io.StringIO()
            with (
                env_patch,
                patch("xreview.cli.ReviewClient", side_effect=lambda *a, **kw: harness.client(harness.admin_token)),
                patch("sys.stdout", buf_ok),
            ):
                cli.main(
                    [
                        "start",
                        "--payload-file",
                        str(valid_start_pf),
                        "--finding",
                        "n-flag::non_blocking::Added via flag",
                    ]
                )
            created_r = harness.client().get_room("r-cli-ok")
            self.assertEqual([f["key"] for f in created_r["findings"]], ["b-file", "n-flag"])

            # 2. `progress` and `send` also reject simultaneous `findings` + `findings_file` and `--findings-file` + `findings`:
            prog_pf = tmp_path / "prog_conflict.json"
            prog_pf.write_text(
                json.dumps(
                    {
                        "room": "http://127.0.0.1:8765/r/r-cli-ok",
                        "role": "reviewer",
                        "expected_seq": 1,
                        "findings": [{"key": "n-flag", "status": "verified"}],
                        "findings_file": str(file_findings),
                    }
                ),
                encoding="utf-8",
            )
            with (
                env_patch,
                patch("xreview.cli.ReviewClient", side_effect=lambda *a, **kw: harness.client(harness.admin_token)),
                self.assertRaises(ValueError),
            ):
                cli.main(["progress", "--payload-file", str(prog_pf)])

            send_pf = tmp_path / "send_conflict.json"
            send_pf.write_text(
                json.dumps(
                    {
                        "room": "http://127.0.0.1:8765/r/r-cli-ok",
                        "role": "reviewer",
                        "expected_seq": 1,
                        "action": "return",
                        "summary": "S",
                        "next": "N",
                        "findings": [{"key": "n-flag", "status": "verified"}],
                    }
                ),
                encoding="utf-8",
            )
            with (
                env_patch,
                patch("xreview.cli.ReviewClient", side_effect=lambda *a, **kw: harness.client(harness.admin_token)),
                self.assertRaises(ValueError),
            ):
                cli.main(
                    [
                        "send",
                        "--payload-file",
                        str(send_pf),
                        "--findings-file",
                        str(file_findings),
                    ]
                )

            # 2b. Repeating `--findings-file` twice on `start`, `progress`, or `send` MUST fail instead of dropping file #1:
            second_file = tmp_path / "notes.json"
            second_file.write_text(
                json.dumps([{"key": "n-second", "severity": "non_blocking", "title": "Note only"}]),
                encoding="utf-8",
            )
            with (
                env_patch,
                patch("xreview.cli.ReviewClient", side_effect=lambda *a, **kw: harness.client(harness.admin_token)),
                self.assertRaises(ValueError) as ctx_dup_start,
            ):
                cli.main(
                    [
                        "start",
                        "--title",
                        "Duplicate findings-file start",
                        "--room-id",
                        "r-dup-ff-never",
                        "--action",
                        "done",
                        "--summary",
                        "Done",
                        "--next",
                        "None",
                        "--findings-file",
                        str(file_findings),
                        "--findings-file",
                        str(second_file),
                    ]
                )
            self.assertIn("more than once", str(ctx_dup_start.exception))
            with self.assertRaises(RemoteAPIError) as ctx_no_dup_room:
                harness.client().get_room("r-dup-ff-never")
            self.assertEqual(ctx_no_dup_room.exception.status, 404)

            with (
                env_patch,
                patch("xreview.cli.ReviewClient", side_effect=lambda *a, **kw: harness.client(harness.admin_token)),
                self.assertRaises(ValueError),
            ):
                cli.main(
                    [
                        "progress",
                        "--room",
                        "http://127.0.0.1:8765/r/r-cli-ok",
                        "--role",
                        "reviewer",
                        "--expected-seq",
                        "1",
                        "--findings-file",
                        str(file_findings),
                        "--findings-file",
                        str(second_file),
                    ]
                )

            with (
                env_patch,
                patch("xreview.cli.ReviewClient", side_effect=lambda *a, **kw: harness.client(harness.admin_token)),
                self.assertRaises(ValueError),
            ):
                cli.main(
                    [
                        "send",
                        "--room",
                        "http://127.0.0.1:8765/r/r-cli-ok",
                        "--role",
                        "reviewer",
                        "--expected-seq",
                        "1",
                        "--action",
                        "done",
                        "--summary",
                        "S",
                        "--next",
                        "N",
                        "--findings-file",
                        str(file_findings),
                        "--findings-file",
                        str(second_file),
                    ]
                )

            # 3. `start --help` and `send --help` advertise hex SHA format without stale 'SHA or ref':
            for subcmd in ("start", "send"):
                help_buf = io.StringIO()
                with patch("sys.stdout", help_buf), self.assertRaises(SystemExit) as ctx_help:
                    cli.main([subcmd, "--help"])
                self.assertEqual(ctx_help.exception.code, 0)
                help_txt = help_buf.getvalue()
                self.assertNotIn("SHA or ref", help_txt)
                self.assertIn("hex SHA", help_txt)


if __name__ == "__main__":
    unittest.main()
