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


if __name__ == "__main__":
    unittest.main()
