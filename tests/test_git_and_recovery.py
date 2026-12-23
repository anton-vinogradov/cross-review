"""Tests for crash recovery right after Git commit and dirty worktree protection."""

from __future__ import annotations

from pathlib import Path
import tempfile
import threading
import unittest

from tests.helpers import SwappableServerHarness, commit_files, create_git_worktrees, run_git
from xreview.adapters import AdapterInvocation, CallableAdapter
from xreview.git_ops import DirtyWorktreeError
from xreview.launcher import RoleLauncher


class SimulatedCrashError(RuntimeError):
    """Injected crash right after developer auto-commit."""


class GitAndRecoveryTest(unittest.TestCase):
    def test_crash_immediately_after_developer_commit_leaves_single_commit_and_requests_human(self) -> None:
        with tempfile.TemporaryDirectory() as tmp_str:
            tmp = Path(tmp_str)
            git_fx = create_git_worktrees(tmp, {"service.py": "VALUE = 1\n"})
            harness = SwappableServerHarness(tmp / "xreview.db")
            created = harness.client(harness.admin_token).create_session(
                {
                    "session_id": "sess-crash-commit",
                    "title": "Crash after commit recovery",
                    "goal": "Do not duplicate commit or rerun CLI after mid-turn crash",
                    "repo_path": str(git_fx.origin_repo),
                    "base_sha": git_fx.base_sha,
                    "initial_head_sha": git_fx.base_sha,
                }
            )
            dev_token = created["tokens"]["developer"]
            cli_runs = 0

            def _dev_edit(inv: AdapterInvocation, cancel: threading.Event) -> dict:
                nonlocal cli_runs
                cli_runs += 1
                (inv.worktree / "service.py").write_text("VALUE = 2\n", encoding="utf-8")
                return {
                    "decision": "ready",
                    "summary": "Set VALUE = 2",
                    "checks": [],
                    "files": ["service.py"],
                }

            committed_shas: list[str] = []

            def _crash_after_commit(new_sha: str) -> None:
                committed_shas.append(new_sha)
                raise SimulatedCrashError("power lost right after git commit")

            crashing_launcher = RoleLauncher(
                client=harness.client(dev_token),
                session_id="sess-crash-commit",
                role="developer",
                worktree=git_fx.dev_worktree,
                state_dir=tmp / "state-dev",
                adapter=CallableAdapter(_dev_edit),
                auto_commit=True,
                after_commit_hook=_crash_after_commit,
            )

            with self.assertRaises(SimulatedCrashError):
                crashing_launcher.step(wait_if_idle=False)

            self.assertEqual(cli_runs, 1)
            self.assertEqual(len(committed_shas), 1)

            # Restart launcher on the same state_dir without crash hook.
            restarted_launcher = RoleLauncher(
                client=harness.client(dev_token),
                session_id="sess-crash-commit",
                role="developer",
                worktree=git_fx.dev_worktree,
                state_dir=tmp / "state-dev",
                adapter=CallableAdapter(_dev_edit),
                auto_commit=True,
            )
            rec_outcome = restarted_launcher.step(wait_if_idle=False)
            self.assertTrue(rec_outcome.recovered)
            self.assertEqual(rec_outcome.submitted_decision, "needs_human")
            self.assertEqual(rec_outcome.session_status, "needs_human")
            self.assertEqual(cli_runs, 1)

            commit_count = int(
                run_git(
                    git_fx.dev_worktree,
                    "rev-list",
                    "--count",
                    f"{git_fx.base_sha}..HEAD",
                )
            )
            self.assertEqual(commit_count, 1)

            session = harness.client(dev_token).get_session("sess-crash-commit")
            self.assertEqual(session["status"], "needs_human")
            self.assertIn(committed_shas[0], session["messages"][-1]["summary"])

    def test_dirty_reviewer_worktree_after_cli_preserves_files_and_stops_launcher(self) -> None:
        with tempfile.TemporaryDirectory() as tmp_str:
            tmp = Path(tmp_str)
            git_fx = create_git_worktrees(tmp, {"service.py": "VALUE = 1\n"})
            sha_v1 = commit_files(git_fx.dev_worktree, {"service.py": "VALUE = 2\n"}, "v1")

            harness = SwappableServerHarness(tmp / "xreview.db")
            created = harness.client(harness.admin_token).create_session(
                {
                    "session_id": "sess-dirty-rev",
                    "title": "Reviewer dirty copy protection",
                    "goal": "Preserve unexpected edits in reviewer worktree and stop",
                    "repo_path": str(git_fx.origin_repo),
                    "base_sha": git_fx.base_sha,
                    "initial_head_sha": sha_v1,
                }
            )
            tokens = created["tokens"]

            # Move session to reviewer_turn.
            dev_client = harness.client(tokens["developer"])
            c1 = dev_client.claim("sess-dirty-rev", turn_number=1)
            dev_client.submit(
                session_id="sess-dirty-rev",
                turn_number=1,
                attempt_id=c1["attempt_id"],
                start_sha=sha_v1,
                head_sha=sha_v1,
                result={
                    "decision": "ready",
                    "summary": "Submit v1",
                    "checks": [],
                    "files": ["service.py"],
                },
            )

            def _dirty_reviewer(inv: AdapterInvocation, cancel: threading.Event) -> dict:
                (inv.worktree / "unexpected_note.txt").write_text(
                    "important local note", encoding="utf-8"
                )
                return {
                    "decision": "accept",
                    "summary": "Looks good",
                    "checks": [],
                    "findings": [],
                }

            rev_launcher = RoleLauncher(
                client=harness.client(tokens["reviewer"]),
                session_id="sess-dirty-rev",
                role="reviewer",
                worktree=git_fx.rev_worktree,
                state_dir=tmp / "state-rev",
                adapter=CallableAdapter(_dirty_reviewer),
            )

            with self.assertRaises(DirtyWorktreeError):
                rev_launcher.step(wait_if_idle=False)

            leftover = git_fx.rev_worktree / "unexpected_note.txt"
            self.assertTrue(leftover.exists())
            self.assertEqual(leftover.read_text(encoding="utf-8"), "important local note")
            session = dev_client.get_session("sess-dirty-rev")
            self.assertEqual(session["status"], "reviewer_turn")
            self.assertIsNone(session["accepted_sha"])

    def test_developer_file_list_mismatch_preserves_edits_and_escalates_to_human(self) -> None:
        with tempfile.TemporaryDirectory() as tmp_str:
            tmp = Path(tmp_str)
            git_fx = create_git_worktrees(tmp, {"a.py": "A = 1\n", "b.py": "B = 1\n"})
            harness = SwappableServerHarness(tmp / "xreview.db")
            created = harness.client(harness.admin_token).create_session(
                {
                    "session_id": "sess-mismatch-files",
                    "title": "File list verification",
                    "goal": "Do not auto-commit undeclared files",
                    "repo_path": str(git_fx.origin_repo),
                    "base_sha": git_fx.base_sha,
                    "initial_head_sha": git_fx.base_sha,
                }
            )

            def _edit_two_declare_one(inv: AdapterInvocation, cancel: threading.Event) -> dict:
                (inv.worktree / "a.py").write_text("A = 2\n", encoding="utf-8")
                (inv.worktree / "b.py").write_text("B = 2\n", encoding="utf-8")
                return {
                    "decision": "ready",
                    "summary": "Updated a.py only",
                    "checks": [],
                    "files": ["a.py"],
                }

            dev_launcher = RoleLauncher(
                client=harness.client(created["tokens"]["developer"]),
                session_id="sess-mismatch-files",
                role="developer",
                worktree=git_fx.dev_worktree,
                state_dir=tmp / "state-dev",
                adapter=CallableAdapter(_edit_two_declare_one),
                auto_commit=True,
            )
            step = dev_launcher.step(wait_if_idle=False)
            self.assertEqual(step.session_status, "needs_human")
            self.assertEqual((git_fx.dev_worktree / "b.py").read_text(encoding="utf-8"), "B = 2\n")
            commit_count = int(
                run_git(
                    git_fx.dev_worktree,
                    "rev-list",
                    "--count",
                    f"{git_fx.base_sha}..HEAD",
                )
            )
            self.assertEqual(commit_count, 0)

    def test_round_two_crash_after_commit_resumes_cleanly_when_human_assigns_developer(self) -> None:
        with tempfile.TemporaryDirectory() as tmp_str:
            tmp = Path(tmp_str)
            git_fx = create_git_worktrees(tmp, {"service.py": "VALUE = 1\n"})
            sha_v1 = commit_files(git_fx.dev_worktree, {"service.py": "VALUE = 2\n"}, "round1")

            harness = SwappableServerHarness(tmp / "xreview.db")
            created = harness.client(harness.admin_token).create_session(
                {
                    "session_id": "sess-r2-crash",
                    "title": "Round 2 crash recovery",
                    "goal": "Continue from single recovered commit in round 2",
                    "repo_path": str(git_fx.origin_repo),
                    "base_sha": git_fx.base_sha,
                    "initial_head_sha": sha_v1,
                }
            )
            tokens = created["tokens"]
            dev_client = harness.client(tokens["developer"])
            rev_client = harness.client(tokens["reviewer"])
            human_client = harness.client(tokens["human"])

            # Complete Round 1 with changes_requested.
            c1 = dev_client.claim("sess-r2-crash", turn_number=1)
            dev_client.submit(
                session_id="sess-r2-crash",
                turn_number=1,
                attempt_id=c1["attempt_id"],
                start_sha=sha_v1,
                head_sha=sha_v1,
                result={"decision": "ready", "summary": "v1", "checks": [], "files": ["service.py"]},
            )
            c2 = rev_client.claim("sess-r2-crash", turn_number=2)
            rev_client.submit(
                session_id="sess-r2-crash",
                turn_number=2,
                attempt_id=c2["attempt_id"],
                head_sha=sha_v1,
                result={
                    "decision": "changes_requested",
                    "summary": "Need VALUE = 3",
                    "checks": ["checked"],
                    "findings": [
                        {"id": "F1", "location": "service.py:1", "problem": "2 != 3", "verify": "check 3"}
                    ],
                },
            )

            # Round 2: Developer edits and auto-commits sha_v2, then crashes before persisting submit.
            def _dev_r2_edit(inv: AdapterInvocation, cancel: threading.Event) -> dict:
                if (inv.worktree / "service.py").read_text(encoding="utf-8") != "VALUE = 3\n":
                    (inv.worktree / "service.py").write_text("VALUE = 3\n", encoding="utf-8")
                return {
                    "decision": "ready",
                    "summary": "Fixed F1 to VALUE = 3",
                    "checks": [],
                    "files": ["service.py"],
                }

            def _boom(new_sha: str) -> None:
                raise SimulatedCrashError(f"crashed after {new_sha}")

            crashing = RoleLauncher(
                client=dev_client,
                session_id="sess-r2-crash",
                role="developer",
                worktree=git_fx.dev_worktree,
                state_dir=tmp / "state-dev-r2",
                adapter=CallableAdapter(_dev_r2_edit),
                auto_commit=True,
                after_commit_hook=_boom,
            )
            with self.assertRaises(SimulatedCrashError):
                crashing.step(wait_if_idle=False)

            restarted = RoleLauncher(
                client=dev_client,
                session_id="sess-r2-crash",
                role="developer",
                worktree=git_fx.dev_worktree,
                state_dir=tmp / "state-dev-r2",
                adapter=CallableAdapter(_dev_r2_edit),
                auto_commit=True,
            )
            rec = restarted.step(wait_if_idle=False)
            self.assertEqual(rec.session_status, "needs_human")

            # Human approves continuing on developer from the recovered commit.
            paused_view = human_client.get_session("sess-r2-crash")
            human_client.control(
                "sess-r2-crash",
                action="resolve",
                expected_state_version=paused_view["state_version"],
                next_role="developer",
                note="Продолжай с найденным коммитом",
            )

            resumed_step = restarted.step(wait_if_idle=False)
            self.assertEqual(resumed_step.submitted_decision, "ready")
            self.assertEqual(resumed_step.session_status, "reviewer_turn")

            total_commits = int(
                run_git(git_fx.dev_worktree, "rev-list", "--count", f"{git_fx.base_sha}..HEAD")
            )
            self.assertEqual(total_commits, 2)


if __name__ == "__main__":
    unittest.main()
