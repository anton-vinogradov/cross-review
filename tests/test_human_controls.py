"""Tests for human pause, stop, round-limit extension, and browser state-version guards."""

from __future__ import annotations

from pathlib import Path
import tempfile
import unittest

from tests.helpers import SwappableServerHarness, commit_files, create_git_worktrees
from xreview.client import RemoteAPIError


class HumanControlsTest(unittest.TestCase):
    def test_pause_while_reviewer_runs_accept_leaves_final_decision_to_human(self) -> None:
        with tempfile.TemporaryDirectory() as tmp_str:
            tmp = Path(tmp_str)
            git_fx = create_git_worktrees(tmp, {"mod.py": "X = 1\n"})
            sha_v1 = commit_files(git_fx.dev_worktree, {"mod.py": "X = 2\n"}, "v1")

            harness = SwappableServerHarness(tmp / "xreview.db")
            created = harness.client(harness.admin_token).create_session(
                {
                    "session_id": "sess-pause-accept",
                    "title": "Pause before accept",
                    "goal": "Human retains decision when paused during active review",
                    "repo_path": str(git_fx.origin_repo),
                    "base_sha": git_fx.base_sha,
                    "initial_head_sha": sha_v1,
                }
            )
            tokens = created["tokens"]
            dev_client = harness.client(tokens["developer"])
            rev_client = harness.client(tokens["reviewer"])
            human_client = harness.client(tokens["human"])

            c1 = dev_client.claim("sess-pause-accept", turn_number=1)
            dev_client.submit(
                session_id="sess-pause-accept",
                turn_number=1,
                attempt_id=c1["attempt_id"],
                start_sha=sha_v1,
                head_sha=sha_v1,
                result={
                    "decision": "ready",
                    "summary": "v1 ready",
                    "checks": [],
                    "files": ["mod.py"],
                },
            )

            # Reviewer claims turn 2, then human clicks Pause before reviewer submits accept.
            c2 = rev_client.claim("sess-pause-accept", turn_number=2)
            live = human_client.get_session("sess-pause-accept")
            human_client.control(
                "sess-pause-accept",
                action="pause",
                expected_state_version=live["state_version"],
            )

            sub = rev_client.submit(
                session_id="sess-pause-accept",
                turn_number=2,
                attempt_id=c2["attempt_id"],
                head_sha=sha_v1,
                result={
                    "decision": "accept",
                    "summary": "All good",
                    "checks": ["diff checked"],
                    "findings": [],
                },
            )
            self.assertEqual(sub["next_status"], "needs_human")
            after = human_client.get_session("sess-pause-accept")
            self.assertEqual(after["status"], "needs_human")
            self.assertEqual(after["status_reason"], "paused_by_human")
            self.assertIsNone(after["accepted_sha"])
            self.assertEqual(after["messages"][-1]["decision"], "accept")

    def test_late_submit_after_human_stop_does_not_reopen_session_and_stop_ack_clears_pending(self) -> None:
        with tempfile.TemporaryDirectory() as tmp_str:
            tmp = Path(tmp_str)
            git_fx = create_git_worktrees(tmp, {"mod.py": "X = 1\n"})
            sha_v1 = commit_files(git_fx.dev_worktree, {"mod.py": "X = 2\n"}, "v1")

            harness = SwappableServerHarness(tmp / "xreview.db")
            created = harness.client(harness.admin_token).create_session(
                {
                    "session_id": "sess-stop-late",
                    "title": "Stop priority",
                    "goal": "Late submit cannot reopen stopped session",
                    "repo_path": str(git_fx.origin_repo),
                    "base_sha": git_fx.base_sha,
                    "initial_head_sha": sha_v1,
                }
            )
            dev_client = harness.client(created["tokens"]["developer"])
            human_client = harness.client(created["tokens"]["human"])

            claim = dev_client.claim("sess-stop-late", turn_number=1)
            live = human_client.get_session("sess-stop-late")
            stopped = human_client.control(
                "sess-stop-late",
                action="stop",
                expected_state_version=live["state_version"],
            )["session"]
            self.assertEqual(stopped["status"], "stopped")
            self.assertEqual(stopped["display_status"], "stop_requested")
            self.assertTrue(stopped["stop_ack_pending"])

            with self.assertRaises(RemoteAPIError) as ctx:
                dev_client.submit(
                    session_id="sess-stop-late",
                    turn_number=1,
                    attempt_id=claim["attempt_id"],
                    start_sha=sha_v1,
                    head_sha=sha_v1,
                    result={
                        "decision": "ready",
                        "summary": "Late result",
                        "checks": [],
                        "files": ["mod.py"],
                    },
                )
            self.assertEqual(ctx.exception.status, 409)
            self.assertEqual(ctx.exception.code, "session_closed")

            acked = dev_client.ack_stop("sess-stop-late", attempt_id=claim["attempt_id"])["session"]
            self.assertEqual(acked["status"], "stopped")
            self.assertEqual(acked["display_status"], "stopped")
            self.assertFalse(acked["stop_ack_pending"])

    def test_one_round_limit_preserves_findings_and_allows_human_to_add_round_and_continue(self) -> None:
        with tempfile.TemporaryDirectory() as tmp_str:
            tmp = Path(tmp_str)
            git_fx = create_git_worktrees(tmp, {"mod.py": "X = 1\n"})
            sha_v1 = commit_files(git_fx.dev_worktree, {"mod.py": "X = 2\n"}, "v1")

            harness = SwappableServerHarness(tmp / "xreview.db")
            created = harness.client(harness.admin_token).create_session(
                {
                    "session_id": "sess-limit-1",
                    "title": "Round limit extension",
                    "goal": "Extend 1-round session preserving open findings",
                    "repo_path": str(git_fx.origin_repo),
                    "base_sha": git_fx.base_sha,
                    "initial_head_sha": sha_v1,
                    "max_rounds": 1,
                }
            )
            tokens = created["tokens"]
            dev_client = harness.client(tokens["developer"])
            rev_client = harness.client(tokens["reviewer"])
            human_client = harness.client(tokens["human"])

            c1 = dev_client.claim("sess-limit-1", turn_number=1)
            dev_client.submit(
                session_id="sess-limit-1",
                turn_number=1,
                attempt_id=c1["attempt_id"],
                start_sha=sha_v1,
                head_sha=sha_v1,
                result={
                    "decision": "ready",
                    "summary": "v1",
                    "checks": [],
                    "files": ["mod.py"],
                },
            )

            c2 = rev_client.claim("sess-limit-1", turn_number=2)
            sub = rev_client.submit(
                session_id="sess-limit-1",
                turn_number=2,
                attempt_id=c2["attempt_id"],
                head_sha=sha_v1,
                result={
                    "decision": "changes_requested",
                    "summary": "F1 open",
                    "checks": ["checked"],
                    "findings": [
                        {
                            "id": "F1",
                            "location": "mod.py:1",
                            "problem": "X must be 3",
                            "verify": "Check X == 3",
                        }
                    ],
                },
            )
            self.assertEqual(sub["next_status"], "needs_human")
            at_limit = human_client.get_session("sess-limit-1")
            self.assertEqual(at_limit["status_reason"], "round_limit_reached")
            self.assertEqual(len(at_limit["open_findings"]), 1)

            resumed = human_client.control(
                "sess-limit-1",
                action="resolve",
                expected_state_version=at_limit["state_version"],
                next_role="developer",
                add_rounds=1,
                note="Исправь F1 во втором раунде",
            )["session"]
            self.assertEqual(resumed["status"], "developer_turn")
            self.assertEqual(resumed["max_rounds"], 2)
            self.assertEqual(len(resumed["open_findings"]), 1)
            self.assertEqual(resumed["open_findings"][0]["id"], "F1")
            self.assertEqual(resumed["human_note"], "Исправь F1 во втором раунде")

    def test_role_token_is_rejected_on_human_controls(self) -> None:
        with tempfile.TemporaryDirectory() as tmp_str:
            tmp = Path(tmp_str)
            git_fx = create_git_worktrees(tmp, {"mod.py": "X = 1\n"})
            harness = SwappableServerHarness(tmp / "xreview.db")
            created = harness.client(harness.admin_token).create_session(
                {
                    "session_id": "sess-role-auth",
                    "title": "Role token guard",
                    "goal": "Developer token cannot invoke human control endpoint",
                    "repo_path": str(git_fx.origin_repo),
                    "base_sha": git_fx.base_sha,
                    "initial_head_sha": git_fx.base_sha,
                }
            )
            dev_client = harness.client(created["tokens"]["developer"])
            initial = dev_client.get_session("sess-role-auth")
            with self.assertRaises(RemoteAPIError) as auth_ctx:
                dev_client.control(
                    "sess-role-auth",
                    action="pause",
                    expected_state_version=initial["state_version"],
                )
            self.assertEqual(auth_ctx.exception.status, 401)

    def test_non_loopback_browser_origin_is_rejected_on_human_controls(self) -> None:
        with tempfile.TemporaryDirectory() as tmp_str:
            tmp = Path(tmp_str)
            git_fx = create_git_worktrees(tmp, {"mod.py": "X = 1\n"})
            harness = SwappableServerHarness(tmp / "xreview.db")
            created = harness.client(harness.admin_token).create_session(
                {
                    "session_id": "sess-origin-guard",
                    "title": "Origin header guard",
                    "goal": "External web origin cannot trigger human control actions",
                    "repo_path": str(git_fx.origin_repo),
                    "base_sha": git_fx.base_sha,
                    "initial_head_sha": git_fx.base_sha,
                }
            )
            human_client = harness.client(created["tokens"]["human"])
            initial = human_client.get_session("sess-origin-guard")
            with self.assertRaises(RemoteAPIError) as origin_ctx:
                human_client.control(
                    "sess-origin-guard",
                    action="pause",
                    expected_state_version=initial["state_version"],
                    origin="https://evil.example",
                )
            self.assertEqual(origin_ctx.exception.status, 401)

    def test_stale_browser_tab_cannot_accept_after_state_advances(self) -> None:
        with tempfile.TemporaryDirectory() as tmp_str:
            tmp = Path(tmp_str)
            git_fx = create_git_worktrees(tmp, {"mod.py": "X = 1\n"})
            sha_v1 = commit_files(git_fx.dev_worktree, {"mod.py": "X = 2\n"}, "v1")

            harness = SwappableServerHarness(tmp / "xreview.db")
            created = harness.client(harness.admin_token).create_session(
                {
                    "session_id": "sess-stale-ui",
                    "title": "Browser version guard",
                    "goal": "Prevent stale tab from accepting after version changes",
                    "repo_path": str(git_fx.origin_repo),
                    "base_sha": git_fx.base_sha,
                    "initial_head_sha": sha_v1,
                }
            )
            tokens = created["tokens"]
            dev_client = harness.client(tokens["developer"])
            human_client = harness.client(tokens["human"])

            initial = human_client.get_session("sess-stale-ui")
            c1 = dev_client.claim("sess-stale-ui", turn_number=1)
            dev_client.submit(
                session_id="sess-stale-ui",
                turn_number=1,
                attempt_id=c1["attempt_id"],
                start_sha=sha_v1,
                head_sha=sha_v1,
                result={
                    "decision": "ready",
                    "summary": "v1",
                    "checks": [],
                    "files": ["mod.py"],
                },
            )
            with self.assertRaises(RemoteAPIError) as stale_ctx:
                human_client.control(
                    "sess-stale-ui",
                    action="accept",
                    expected_state_version=initial["state_version"],
                    expected_head_sha=sha_v1,
                )
            self.assertEqual(stale_ctx.exception.status, 409)
            self.assertEqual(stale_ctx.exception.code, "stale_state_version")

    def test_boolean_turn_number_is_rejected(self) -> None:
        with tempfile.TemporaryDirectory() as tmp_str:
            tmp = Path(tmp_str)
            git_fx = create_git_worktrees(tmp, {"mod.py": "X = 1\n"})
            harness = SwappableServerHarness(tmp / "xreview.db")
            created = harness.client(harness.admin_token).create_session(
                {
                    "session_id": "sess-bool-guard",
                    "title": "Strict integer validation",
                    "goal": "Reject JSON boolean where integer turn_number is required",
                    "repo_path": str(git_fx.origin_repo),
                    "base_sha": git_fx.base_sha,
                    "initial_head_sha": git_fx.base_sha,
                }
            )
            dev_client = harness.client(created["tokens"]["developer"])
            with self.assertRaises(RemoteAPIError) as bool_ctx:
                dev_client._request(
                    "POST",
                    "/api/sessions/sess-bool-guard/claim",
                    payload={"request_id": "bad-bool", "turn_number": True},
                )
            self.assertEqual(bool_ctx.exception.status, 400)

    def test_resolve_is_rejected_while_attempt_is_running(self) -> None:
        with tempfile.TemporaryDirectory() as tmp_str:
            tmp = Path(tmp_str)
            git_fx = create_git_worktrees(tmp, {"mod.py": "X = 1\n"})
            harness = SwappableServerHarness(tmp / "xreview.db")
            created = harness.client(harness.admin_token).create_session(
                {
                    "session_id": "sess-running-guard",
                    "title": "Active attempt guard",
                    "goal": "Prevent reassigning turn while process is still running",
                    "repo_path": str(git_fx.origin_repo),
                    "base_sha": git_fx.base_sha,
                    "initial_head_sha": git_fx.base_sha,
                }
            )
            dev_client = harness.client(created["tokens"]["developer"])
            human_client = harness.client(created["tokens"]["human"])

            dev_client.claim("sess-running-guard", turn_number=1)
            live = human_client.get_session("sess-running-guard")
            with self.assertRaises(RemoteAPIError) as resolve_ctx:
                human_client.control(
                    "sess-running-guard",
                    action="resolve",
                    expected_state_version=live["state_version"],
                    next_role="developer",
                    note="Reassign mid-flight",
                )
            self.assertEqual(resolve_ctx.exception.status, 409)
            self.assertEqual(resolve_ctx.exception.code, "attempt_still_running")


if __name__ == "__main__":
    unittest.main()
