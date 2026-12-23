"""Tests for network read-auth, same-Host Origin, Git remote sync, and GitHub auto-deploy."""

from __future__ import annotations

from pathlib import Path
import tempfile
import threading
from typing import Any
import unittest

from ops.github_auto_deploy import DeployError, run_deploy_cycle
from tests.helpers import SwappableServerHarness, commit_files, create_git_worktrees, run_git
from xreview.adapters import AdapterInvocation, CallableAdapter
from xreview.client import RemoteAPIError, ReviewClient, socketpair_http_transport
from xreview.git_ops import git_rev_parse
from xreview.launcher import RoleLauncher
from xreview.server import ReviewHTTPApp
from xreview.store import ReviewStore


class NetworkAndDeployTest(unittest.TestCase):
    def test_health_endpoint_returns_version_without_auth_when_read_auth_enabled(self) -> None:
        with tempfile.TemporaryDirectory() as tmp_str:
            store = ReviewStore(Path(tmp_str) / "xreview.db", admin_token="adm-tok")
            app = ReviewHTTPApp(store, require_read_auth=True, version="commit-abc123")
            client = ReviewClient(transport=socketpair_http_transport(lambda: app))
            health = client._request("GET", "/api/health")
            self.assertEqual(health, {"status": "ok", "version": "commit-abc123"})

    def test_require_read_auth_blocks_anonymous_and_scopes_session_token_listing(self) -> None:
        with tempfile.TemporaryDirectory() as tmp_str:
            tmp = Path(tmp_str)
            git_fx = create_git_worktrees(tmp, {"a.py": "A = 1\n"})
            store = ReviewStore(tmp / "xreview.db", admin_token="adm-tok")
            app = ReviewHTTPApp(store, require_read_auth=True)
            transport = socketpair_http_transport(lambda: app)

            anon_client = ReviewClient(transport=transport)
            with self.assertRaises(RemoteAPIError) as anon_err:
                anon_client._request("GET", "/api/sessions")
            self.assertEqual(anon_err.exception.status, 401)

            admin_client = ReviewClient(token="adm-tok", transport=transport)
            s1 = admin_client.create_session(
                {
                    "session_id": "s-one",
                    "title": "First",
                    "goal": "G1",
                    "repo_path": str(git_fx.origin_repo),
                    "base_sha": git_fx.base_sha,
                    "initial_head_sha": git_fx.base_sha,
                }
            )
            admin_client.create_session(
                {
                    "session_id": "s-two",
                    "title": "Second",
                    "goal": "G2",
                    "repo_path": str(git_fx.origin_repo),
                    "base_sha": git_fx.base_sha,
                    "initial_head_sha": git_fx.base_sha,
                }
            )

            all_listed = admin_client._request("GET", "/api/sessions")["sessions"]
            self.assertEqual(len(all_listed), 2)

            s1_human = ReviewClient(token=s1["tokens"]["human"], transport=transport)
            scoped = s1_human._request("GET", "/api/sessions")["sessions"]
            self.assertEqual([item["session_id"] for item in scoped], ["s-one"])

    def test_same_host_non_loopback_origin_is_allowed_while_foreign_origin_is_rejected(self) -> None:
        with tempfile.TemporaryDirectory() as tmp_str:
            tmp = Path(tmp_str)
            git_fx = create_git_worktrees(tmp, {"a.py": "A = 1\n"})
            harness = SwappableServerHarness(tmp / "xreview.db")
            created = harness.client(harness.admin_token).create_session(
                {
                    "session_id": "s-lan-origin",
                    "title": "LAN Origin check",
                    "goal": "Allow browser Origin matching Host header",
                    "repo_path": str(git_fx.origin_repo),
                    "base_sha": git_fx.base_sha,
                    "initial_head_sha": git_fx.base_sha,
                }
            )
            human_tok = created["tokens"]["human"]
            v0 = created["session"]["state_version"]

            resp_ok = harness.app.dispatch(
                "POST",
                "/api/sessions/s-lan-origin/control",
                headers={
                    "Host": "192.0.2.10:8765",
                    "Origin": "http://192.0.2.10:8765",
                    "Content-Type": "application/json",
                    "Authorization": f"Bearer {human_tok}",
                },
                body=f'{{"request_id":"r1","action":"pause","expected_state_version":{v0}}}'.encode(),
            )
            self.assertEqual(resp_ok.status, 200)

            resp_bad = harness.app.dispatch(
                "POST",
                "/api/sessions/s-lan-origin/control",
                headers={
                    "Host": "192.0.2.10:8765",
                    "Origin": "http://198.51.100.99:8765",
                    "Content-Type": "application/json",
                    "Authorization": f"Bearer {human_tok}",
                },
                body=f'{{"request_id":"r2","action":"unpause","expected_state_version":{v0 + 1}}}'.encode(),
            )
            self.assertEqual(resp_bad.status, 401)

    def test_auto_push_and_git_remote_fetch_transfer_commit_between_separate_clones(self) -> None:
        with tempfile.TemporaryDirectory() as tmp_str:
            tmp = Path(tmp_str)
            bare_remote = tmp / "remote.git"
            bare_remote.mkdir()
            run_git(bare_remote, "init", "--bare", "-b", "main")

            seed = tmp / "seed"
            seed.mkdir()
            run_git(seed, "init", "-b", "main")
            run_git(seed, "config", "user.name", "Seed")
            run_git(seed, "config", "user.email", "seed@example.local")
            (seed / "lib.py").write_text("V = 1\n", encoding="utf-8")
            run_git(seed, "add", "lib.py")
            run_git(seed, "commit", "-m", "base")
            base_sha = git_rev_parse(seed, "HEAD")
            run_git(seed, "remote", "add", "origin", str(bare_remote))
            run_git(seed, "push", "origin", "main")

            # Machine A clone (developer) and Machine B clone (reviewer) share only bare_remote.
            dev_clone = tmp / "machine-a-dev"
            rev_clone = tmp / "machine-b-rev"
            run_git(tmp, "clone", str(bare_remote), str(dev_clone))
            run_git(dev_clone, "config", "user.name", "Dev")
            run_git(dev_clone, "config", "user.email", "dev@example.local")
            run_git(dev_clone, "checkout", "-b", "feat/remote-sync")

            run_git(tmp, "clone", str(bare_remote), str(rev_clone))
            run_git(rev_clone, "switch", "--detach", base_sha)

            harness = SwappableServerHarness(tmp / "xreview.db")
            created = harness.client(harness.admin_token).create_session(
                {
                    "session_id": "s-remote-sync",
                    "title": "Cross-machine Git sync",
                    "goal": "Reviewer fetches developer auto-pushed commit",
                    "repo_path": "remote.git",
                    "base_sha": base_sha,
                    "initial_head_sha": base_sha,
                }
            )
            tokens = created["tokens"]

            def _dev_fn(inv: AdapterInvocation, cancel: threading.Event) -> dict[str, Any]:
                (inv.worktree / "lib.py").write_text("V = 2\n", encoding="utf-8")
                return {
                    "decision": "ready",
                    "summary": "Updated V = 2",
                    "checks": [],
                    "files": ["lib.py"],
                }

            def _rev_fn(inv: AdapterInvocation, cancel: threading.Event) -> dict[str, Any]:
                self.assertEqual((inv.worktree / "lib.py").read_text(encoding="utf-8"), "V = 2\n")
                return {
                    "decision": "accept",
                    "summary": "Fetched and verified V = 2",
                    "checks": ["diff verified"],
                    "findings": [],
                }

            dev_launcher = RoleLauncher(
                client=harness.client(tokens["developer"]),
                session_id="s-remote-sync",
                role="developer",
                worktree=dev_clone,
                state_dir=tmp / "state-dev",
                adapter=CallableAdapter(_dev_fn),
                auto_commit=True,
                auto_push=True,
                git_remote="origin",
            )
            rev_launcher = RoleLauncher(
                client=harness.client(tokens["reviewer"]),
                session_id="s-remote-sync",
                role="reviewer",
                worktree=rev_clone,
                state_dir=tmp / "state-rev",
                adapter=CallableAdapter(_rev_fn),
                git_remote="origin",
            )

            s_dev = dev_launcher.step(wait_if_idle=False)
            self.assertEqual(s_dev.session_status, "reviewer_turn")
            s_rev = rev_launcher.step(wait_if_idle=False)
            self.assertTrue(s_rev.done)
            self.assertEqual(s_rev.session_status, "accepted")

    def test_github_auto_deploy_waits_for_green_ci_before_activating_release(self) -> None:
        with tempfile.TemporaryDirectory() as tmp_str:
            tmp = Path(tmp_str)
            upstream = tmp / "upstream"
            upstream.mkdir()
            run_git(upstream, "init", "-b", "main")
            run_git(upstream, "config", "user.name", "Builder")
            run_git(upstream, "config", "user.email", "builder@example.local")

            sha_v1 = commit_files(
                upstream,
                {
                    "tests/__init__.py": "",
                    "tests/test_ok.py": (
                        "import unittest\n"
                        "class T(unittest.TestCase):\n"
                        "    def test_ok(self):\n"
                        "        self.assertTrue(True)\n"
                    ),
                    "app.txt": "v1\n",
                },
                "Release v1",
            )

            app_root = tmp / "opt-cross-review"
            live_version: dict[str, str | None] = {"v": None}
            ci_conclusion: dict[str, str] = {"state": "pending"}

            def _fake_github(url: str, token: str | None) -> dict[str, Any]:
                if "/check-runs" in url:
                    if ci_conclusion["state"] == "pending":
                        return {"check_runs": [{"name": "tests", "status": "in_progress", "conclusion": None}]}
                    return {
                        "check_runs": [
                            {"name": "tests", "status": "completed", "conclusion": ci_conclusion["state"]}
                        ]
                    }
                raise AssertionError(f"unexpected REST API URL {url}")

            def _fake_restart(service_name: str) -> None:
                live_version["v"] = (app_root / "current" / "BUILD_COMMIT").read_text(encoding="utf-8").strip()

            res_pending = run_deploy_cycle(
                app_root=app_root,
                github_repo="owner/cross-review",
                clone_url=str(upstream),
                github_fetcher=_fake_github,
                health_fetcher=lambda _: live_version["v"],
                service_restarter=_fake_restart,
            )
            self.assertEqual(res_pending.outcome, "ci_pending")
            self.assertFalse((app_root / "current").exists())

            ci_conclusion["state"] = "success"
            res_deployed = run_deploy_cycle(
                app_root=app_root,
                github_repo="owner/cross-review",
                clone_url=str(upstream),
                github_fetcher=_fake_github,
                health_fetcher=lambda _: live_version["v"],
                service_restarter=_fake_restart,
            )
            self.assertEqual(res_deployed.outcome, "deployed")
            self.assertEqual(live_version["v"], sha_v1)

    def test_github_auto_deploy_rolls_back_to_previous_release_and_records_failed_sha_on_bad_health(self) -> None:
        with tempfile.TemporaryDirectory() as tmp_str:
            tmp = Path(tmp_str)
            upstream = tmp / "upstream"
            upstream.mkdir()
            run_git(upstream, "init", "-b", "main")
            run_git(upstream, "config", "user.name", "Builder")
            run_git(upstream, "config", "user.email", "builder@example.local")

            sha_v1 = commit_files(
                upstream,
                {
                    "tests/__init__.py": "",
                    "tests/test_ok.py": (
                        "import unittest\n"
                        "class T(unittest.TestCase):\n"
                        "    def test_ok(self):\n"
                        "        self.assertTrue(True)\n"
                    ),
                    "app.txt": "v1\n",
                },
                "Release v1",
            )

            app_root = tmp / "opt-cross-review"
            live_version: dict[str, str | None] = {"v": None}

            def _fake_github(url: str, token: str | None) -> dict[str, Any]:
                if "/check-runs" in url:
                    return {
                        "check_runs": [
                            {"name": "tests", "status": "completed", "conclusion": "success"}
                        ]
                    }
                raise AssertionError(f"unexpected REST API URL {url}")

            def _restart_v1_works_v2_breaks(service_name: str) -> None:
                curr_sha = (app_root / "current" / "BUILD_COMMIT").read_text(encoding="utf-8").strip()
                live_version["v"] = sha_v1 if curr_sha == sha_v1 else None

            res_v1 = run_deploy_cycle(
                app_root=app_root,
                github_repo="owner/cross-review",
                clone_url=str(upstream),
                github_fetcher=_fake_github,
                health_fetcher=lambda _: live_version["v"],
                service_restarter=_restart_v1_works_v2_breaks,
            )
            self.assertEqual(res_v1.outcome, "deployed")

            sha_v2 = commit_files(upstream, {"app.txt": "v2\n"}, "Release v2")

            with self.assertRaises(DeployError):
                run_deploy_cycle(
                    app_root=app_root,
                    github_repo="owner/cross-review",
                    clone_url=str(upstream),
                    health_timeout_sec=0.3,
                    health_poll_interval_sec=0.05,
                    github_fetcher=_fake_github,
                    health_fetcher=lambda _: live_version["v"],
                    service_restarter=_restart_v1_works_v2_breaks,
                )

            self.assertEqual(live_version["v"], sha_v1)
            self.assertEqual(
                (app_root / "current" / "BUILD_COMMIT").read_text(encoding="utf-8").strip(),
                sha_v1,
            )
            self.assertEqual(
                (app_root / "failed-sha").read_text(encoding="utf-8").strip(),
                sha_v2,
            )

            res_skip = run_deploy_cycle(
                app_root=app_root,
                github_repo="owner/cross-review",
                clone_url=str(upstream),
                github_fetcher=_fake_github,
                health_fetcher=lambda _: live_version["v"],
                service_restarter=_restart_v1_works_v2_breaks,
            )
            self.assertEqual(res_skip.outcome, "skipped_failed_sha")


if __name__ == "__main__":
    unittest.main()
