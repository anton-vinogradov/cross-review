"""Tests for atomic claim under concurrency and durable idempotency across restarts."""

from __future__ import annotations

from pathlib import Path
import tempfile
import threading
import unittest

from tests.helpers import SwappableServerHarness, commit_files, create_git_worktrees
from xreview.adapters import AdapterInvocation, CallableAdapter
from xreview.client import RemoteAPIError
from xreview.launcher import RoleLauncher


class ConcurrencyAndIdempotencyTest(unittest.TestCase):
    def test_concurrent_claim_allows_only_one_launcher_to_run_cli(self) -> None:
        with tempfile.TemporaryDirectory() as tmp_str:
            tmp = Path(tmp_str)
            git_fx = create_git_worktrees(tmp, {"app.py": "x = 1\n"})
            sha_v1 = commit_files(git_fx.dev_worktree, {"app.py": "x = 2\n"}, "v1")

            harness = SwappableServerHarness(tmp / "xreview.db")
            created = harness.client(harness.admin_token).create_session(
                {
                    "session_id": "sess-race",
                    "title": "Claim race test",
                    "goal": "Only one launcher claims turn 1",
                    "repo_path": str(git_fx.origin_repo),
                    "base_sha": git_fx.base_sha,
                    "initial_head_sha": sha_v1,
                }
            )
            dev_token = created["tokens"]["developer"]

            cli_invocations = 0
            inv_lock = threading.Lock()

            def _adapter_fn(inv: AdapterInvocation, cancel: threading.Event) -> dict:
                nonlocal cli_invocations
                with inv_lock:
                    cli_invocations += 1
                return {
                    "decision": "ready",
                    "summary": "Ready v1",
                    "checks": [],
                    "files": ["app.py"],
                }

            launcher_a = RoleLauncher(
                client=harness.client(dev_token),
                session_id="sess-race",
                role="developer",
                worktree=git_fx.dev_worktree,
                state_dir=tmp / "launcher-a",
                adapter=CallableAdapter(_adapter_fn),
                instance_id="a",
            )
            launcher_b = RoleLauncher(
                client=harness.client(dev_token),
                session_id="sess-race",
                role="developer",
                worktree=git_fx.dev_worktree,
                state_dir=tmp / "launcher-b",
                adapter=CallableAdapter(_adapter_fn),
                instance_id="b",
            )

            barrier = threading.Barrier(2)
            outcomes: list = []

            def _worker(launcher: RoleLauncher) -> None:
                barrier.wait(timeout=5.0)
                outcomes.append(launcher.step(wait_if_idle=False))

            t1 = threading.Thread(target=_worker, args=(launcher_a,))
            t2 = threading.Thread(target=_worker, args=(launcher_b,))
            t1.start()
            t2.start()
            t1.join(timeout=5.0)
            t2.join(timeout=5.0)

            self.assertEqual(cli_invocations, 1)
            claimed_flags = sorted(item.claimed for item in outcomes)
            self.assertEqual(claimed_flags, [False, True])

    def test_submit_replay_after_lost_response_and_server_restart_returns_original_receipt(self) -> None:
        with tempfile.TemporaryDirectory() as tmp_str:
            tmp = Path(tmp_str)
            git_fx = create_git_worktrees(tmp, {"app.py": "x = 1\n"})
            sha_v1 = commit_files(git_fx.dev_worktree, {"app.py": "x = 2\n"}, "v1")

            harness = SwappableServerHarness(tmp / "xreview.db")
            created = harness.client(harness.admin_token).create_session(
                {
                    "session_id": "sess-replay",
                    "title": "Idempotency across restart",
                    "goal": "Replayed submit returns original receipt without double transition",
                    "repo_path": str(git_fx.origin_repo),
                    "base_sha": git_fx.base_sha,
                    "initial_head_sha": sha_v1,
                }
            )
            dev_client = harness.client(created["tokens"]["developer"])

            claim = dev_client.claim("sess-replay", turn_number=1, request_id="claim-key-1")
            result_body = {
                "decision": "ready",
                "summary": "First submission",
                "checks": ["unit"],
                "files": ["app.py"],
            }
            first_receipt = dev_client.submit(
                session_id="sess-replay",
                turn_number=1,
                attempt_id=claim["attempt_id"],
                result=result_body,
                start_sha=sha_v1,
                head_sha=sha_v1,
                request_id="submit-key-1",
            )
            self.assertEqual(first_receipt["next_status"], "reviewer_turn")
            self.assertEqual(first_receipt["session"]["turn_number"], 2)
            self.assertEqual(first_receipt["session"]["round_number"], 1)

            # Restart server from SQLite file and replay exact same request_id even though turn is now 2.
            harness.restart()
            dev_client_after_restart = harness.client(created["tokens"]["developer"])
            replayed_receipt = dev_client_after_restart.submit(
                session_id="sess-replay",
                turn_number=1,
                attempt_id=claim["attempt_id"],
                result=result_body,
                start_sha=sha_v1,
                head_sha=sha_v1,
                request_id="submit-key-1",
            )
            self.assertEqual(replayed_receipt["attempt_id"], first_receipt["attempt_id"])
            self.assertEqual(replayed_receipt["submitted_turn"], 1)

            live = dev_client_after_restart.get_session("sess-replay")
            self.assertEqual(live["turn_number"], 2)
            self.assertEqual(live["round_number"], 1)
            self.assertEqual(len(live["messages"]), 1)

    def test_reusing_request_id_with_different_payload_is_rejected(self) -> None:
        with tempfile.TemporaryDirectory() as tmp_str:
            tmp = Path(tmp_str)
            git_fx = create_git_worktrees(tmp, {"app.py": "x = 1\n"})
            harness = SwappableServerHarness(tmp / "xreview.db")
            created = harness.client(harness.admin_token).create_session(
                {
                    "session_id": "sess-mismatch",
                    "title": "Idempotency mismatch",
                    "goal": "Reject changed payload under reused key",
                    "repo_path": str(git_fx.origin_repo),
                    "base_sha": git_fx.base_sha,
                    "initial_head_sha": git_fx.base_sha,
                }
            )
            dev_client = harness.client(created["tokens"]["developer"])
            dev_client.claim("sess-mismatch", turn_number=1, request_id="same-key")

            with self.assertRaises(RemoteAPIError) as ctx:
                dev_client.claim("sess-mismatch", turn_number=2, request_id="same-key")
            self.assertEqual(ctx.exception.status, 409)
            self.assertEqual(ctx.exception.code, "idempotency_key_mismatch")

    def test_replayed_claim_receipt_does_not_revive_revoked_attempt(self) -> None:
        with tempfile.TemporaryDirectory() as tmp_str:
            tmp = Path(tmp_str)
            git_fx = create_git_worktrees(tmp, {"app.py": "x = 1\n"})
            harness = SwappableServerHarness(tmp / "xreview.db")
            created = harness.client(harness.admin_token).create_session(
                {
                    "session_id": "sess-revoked-claim",
                    "title": "Revoked claim replay",
                    "goal": "Claim receipt replay never reactivates stopped session",
                    "repo_path": str(git_fx.origin_repo),
                    "base_sha": git_fx.base_sha,
                    "initial_head_sha": git_fx.base_sha,
                }
            )
            dev_client = harness.client(created["tokens"]["developer"])
            human_client = harness.client(created["tokens"]["human"])

            claim = dev_client.claim("sess-revoked-claim", turn_number=1, request_id="claim-r1")
            current = human_client.get_session("sess-revoked-claim")
            human_client.control(
                "sess-revoked-claim",
                action="stop",
                expected_state_version=current["state_version"],
            )

            replayed = dev_client.claim("sess-revoked-claim", turn_number=1, request_id="claim-r1")
            self.assertEqual(replayed["attempt_id"], claim["attempt_id"])

            after = human_client.get_session("sess-revoked-claim")
            self.assertEqual(after["status"], "stopped")
            self.assertIsNone(after["active_attempt_id"])


if __name__ == "__main__":
    unittest.main()
