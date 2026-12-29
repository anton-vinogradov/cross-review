"""Offline unit tests for scripts/update.py, CLI config persistence, and skill files."""

from __future__ import annotations

import http.client
import importlib.util
import io
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from unittest.mock import patch

from tests.helpers import SwappableServerHarness, commit_files, run_git
from xreview import cli


REPO_ROOT = Path(__file__).resolve().parent.parent


def _setup_skill_clone_and_upstream(tmp: Path) -> tuple[Path, Path]:
    upstream = tmp / "upstream"
    upstream.mkdir()
    run_git(upstream, "init", "-b", "main")
    run_git(upstream, "config", "user.name", "Skill Author")
    run_git(upstream, "config", "user.email", "author@example.local")

    update_src = (REPO_ROOT / "scripts" / "update.py").read_text(encoding="utf-8")
    patched_update = update_src.replace(
        'UPSTREAM = "https://github.com/anton-vinogradov/cross-review.git"',
        f"UPSTREAM = {str(upstream)!r}",
    )
    commit_files(
        upstream,
        {
            "SKILL.md": "# Cross-Review v1\n",
            "scripts/update.py": patched_update,
            "xreview/cli.py": "# cli stub\n",
            "bin/xreview": "#!/usr/bin/env python3\n",
        },
        "Initial skill commit",
    )

    clone = tmp / "installed-skill"
    run_git(tmp, "clone", "--branch", "main", str(upstream), str(clone))
    return upstream, clone


def _run_updater(skill_dir: Path, *args: str, extra_env: dict[str, str] | None = None) -> dict:
    env = dict(os.environ)
    env.pop("XREVIEW_SERVER", None)
    env["XREVIEW_CONFIG_DIR"] = str(skill_dir.parent / "_isolated_xreview_cfg")
    env["XREVIEW_STATE_DIR"] = str(skill_dir.parent / "_isolated_xreview_cfg" / "state")
    if extra_env:
        env.update(extra_env)
    proc = subprocess.run(
        [sys.executable, str(skill_dir / "scripts" / "update.py"), *args],
        capture_output=True,
        text=True,
        env=env,
        check=True,
    )
    return json.loads(proc.stdout.strip())


class SkillAndConfigTest(unittest.TestCase):
    def test_update_script_defaults_to_enabled_and_toggles_opt_out(self) -> None:
        with tempfile.TemporaryDirectory() as tmp_str:
            _, clone = _setup_skill_clone_and_upstream(Path(tmp_str))
            self.assertEqual(_run_updater(clone)["status"], "current")
            self.assertEqual(_run_updater(clone, "--disable")["status"], "disabled")
            self.assertEqual(_run_updater(clone)["status"], "disabled")
            self.assertEqual(_run_updater(clone, "--enable")["status"], "enabled")
            self.assertEqual(_run_updater(clone, "--force")["status"], "current")

    def test_update_script_bypasses_24h_throttle_when_server_deploys_new_commit(self) -> None:
        with tempfile.TemporaryDirectory() as tmp_str:
            tmp = Path(tmp_str)
            upstream, clone = _setup_skill_clone_and_upstream(tmp)

            # Initial check populates the 24-hour timestamp; immediate repeat without server change is throttled.
            self.assertEqual(_run_updater(clone)["status"], "current")
            self.assertEqual(_run_updater(clone)["status"], "skipped")

            update_src = (clone / "scripts" / "update.py").read_text(encoding="utf-8")
            sha_v2 = commit_files(
                upstream,
                {
                    "SKILL.md": "# Cross-Review v2\n",
                    "scripts/update.py": update_src,
                },
                "Deploy v2",
            )

            # Load the clone's update.py module and route urlopen to ReviewHTTPApp over socketpair transport.
            spec = importlib.util.spec_from_file_location(
                "cloned_update_mod",
                clone / "scripts" / "update.py",
            )
            assert spec is not None and spec.loader is not None
            update_mod = importlib.util.module_from_spec(spec)
            spec.loader.exec_module(update_mod)

            harness = SwappableServerHarness(tmp / "srv.db", version=sha_v2)
            try:
                class _FakeResp(io.BytesIO):
                    def __init__(self, status: int, raw: bytes) -> None:
                        super().__init__(raw)
                        self.status = status

                    def __enter__(self) -> "_FakeResp":
                        return self

                    def __exit__(self, *exc_info: object) -> None:
                        self.close()

                def _fake_urlopen(req: object, timeout: float = 3.0) -> _FakeResp:
                    full_url = getattr(req, "full_url", "")
                    assert full_url == "http://192.0.2.50:8765/api/health"
                    st, body = harness.transport(
                        "GET",
                        "/api/health",
                        {"Accept": "application/json"},
                        None,
                        timeout,
                    )
                    return _FakeResp(st, body)

                buf1 = io.StringIO()
                with (
                    patch.object(update_mod, "urlopen", side_effect=_fake_urlopen),
                    patch("sys.stdout", buf1),
                ):
                    update_mod.main(["--server", "http://192.0.2.50:8765"])
                updated = json.loads(buf1.getvalue().strip())
                self.assertEqual(updated["status"], "updated")
                self.assertEqual(updated["new"], sha_v2)
                self.assertEqual(updated["server_version"], sha_v2)
                self.assertEqual((clone / "SKILL.md").read_text(encoding="utf-8"), "# Cross-Review v2\n")

                # Subsequent check within 24h while server remains on sha_v2 stays throttled without re-fetching.
                buf2 = io.StringIO()
                with (
                    patch.object(update_mod, "urlopen", side_effect=_fake_urlopen),
                    patch("sys.stdout", buf2),
                ):
                    update_mod.main(["--server", "http://192.0.2.50:8765"])
                throttled_same_srv = json.loads(buf2.getvalue().strip())
                self.assertEqual(throttled_same_srv["status"], "skipped")
            finally:
                harness.close()

    def test_cli_auto_updates_standalone_skill_clone_from_server_version_header(self) -> None:
        with tempfile.TemporaryDirectory() as tmp_str:
            tmp = Path(tmp_str)
            upstream, clone = _setup_skill_clone_and_upstream(tmp)
            sha_v1 = run_git(clone, "rev-parse", "HEAD")

            update_src = (clone / "scripts" / "update.py").read_text(encoding="utf-8")
            sha_v2 = commit_files(
                upstream,
                {
                    "SKILL.md": "# Cross-Review v2 via X-XReview-Version\n",
                    "scripts/update.py": update_src,
                },
                "Server v2",
            )

            cfg_dir = tmp / "cli-cfg"
            cfg_dir.mkdir()
            harness = SwappableServerHarness(tmp / "cli_srv.db", version=sha_v2)
            try:
                def _make_harness_client(base_url: str = "http://127.0.0.1:8765", token: str | None = None):
                    c = harness.client(token=token)
                    c.base_url = base_url.rstrip("/")
                    return c

                out1 = io.StringIO()
                with (
                    patch.dict(os.environ, {"XREVIEW_CONFIG_DIR": str(cfg_dir), "XREVIEW_STATE_DIR": str(cfg_dir / "state")}, clear=False),
                    patch.object(cli, "SKILL_REPO_ROOT", clone),
                    patch.object(cli, "ReviewClient", side_effect=_make_harness_client),
                    patch("sys.stdout", out1),
                ):
                    rc1 = cli.main(["status", "--server", "http://127.0.0.1:8765"])
                self.assertEqual(rc1, 0)
                payload1 = json.loads(out1.getvalue())
                self.assertIn("skill_updated", payload1)
                self.assertEqual(payload1["skill_updated"]["old"], sha_v1)
                self.assertEqual(payload1["skill_updated"]["new"], sha_v2)
                self.assertEqual(payload1["skill_updated"]["server_version"], sha_v2)
                self.assertEqual(
                    (clone / "SKILL.md").read_text(encoding="utf-8"),
                    "# Cross-Review v2 via X-XReview-Version\n",
                )

                # Once local clone matches server_version, status completes with no skill_updated field.
                out2 = io.StringIO()
                with (
                    patch.dict(os.environ, {"XREVIEW_CONFIG_DIR": str(cfg_dir), "XREVIEW_STATE_DIR": str(cfg_dir / "state")}, clear=False),
                    patch.object(cli, "SKILL_REPO_ROOT", clone),
                    patch.object(cli, "ReviewClient", side_effect=_make_harness_client),
                    patch("sys.stdout", out2),
                ):
                    rc2 = cli.main(["status", "--server", "http://127.0.0.1:8765"])
                self.assertEqual(rc2, 0)
                self.assertNotIn("skill_updated", json.loads(out2.getvalue()))
            finally:
                harness.close()

    def test_update_script_fast_forwards_clean_clone_and_throttles_24h(self) -> None:
        with tempfile.TemporaryDirectory() as tmp_str:
            upstream, clone = _setup_skill_clone_and_upstream(Path(tmp_str))
            _run_updater(clone, "--enable")

            update_src = (clone / "scripts" / "update.py").read_text(encoding="utf-8")
            sha_v2 = commit_files(
                upstream,
                {
                    "SKILL.md": "# Cross-Review v2\n",
                    "scripts/update.py": update_src,
                },
                "Skill v2",
            )

            updated = _run_updater(clone)
            self.assertEqual(updated["status"], "updated")
            self.assertEqual(updated["new"], sha_v2)
            self.assertEqual((clone / "SKILL.md").read_text(encoding="utf-8"), "# Cross-Review v2\n")

            throttled = _run_updater(clone)
            self.assertEqual(throttled["status"], "skipped")
            self.assertIn("24 hours", throttled["reason"])

            forced = _run_updater(clone, "--force")
            self.assertEqual(forced["status"], "current")

    def test_update_script_preserves_local_edits_and_protects_parent_repository(self) -> None:
        with tempfile.TemporaryDirectory() as tmp_str:
            tmp = Path(tmp_str)
            upstream, clone = _setup_skill_clone_and_upstream(tmp)
            _run_updater(clone, "--enable")

            (clone / "local-note.txt").write_text("keep me", encoding="utf-8")
            commit_files(upstream, {"SKILL.md": "# Cross-Review v2\n"}, "v2")

            skipped_dirty = _run_updater(clone, "--force")
            self.assertEqual(skipped_dirty["status"], "skipped")
            self.assertEqual((clone / "local-note.txt").read_text(encoding="utf-8"), "keep me")
            self.assertEqual((clone / "SKILL.md").read_text(encoding="utf-8"), "# Cross-Review v1\n")

            # A skill copied inside another Git repo must never touch the parent repo even if GIT_DIR is set.
            parent_repo = tmp / "reviewed-project"
            parent_repo.mkdir()
            run_git(parent_repo, "init", "-b", "main")
            run_git(parent_repo, "config", "user.name", "User")
            run_git(parent_repo, "config", "user.email", "user@example.local")
            parent_sha = commit_files(parent_repo, {"main.py": "x = 1\n"}, "init")

            copied_skill = parent_repo / ".agents" / "skills" / "cross-review"
            copied_skill.parent.mkdir(parents=True)
            shutil.copytree(clone, copied_skill, ignore=shutil.ignore_patterns(".git"))

            res_copied = _run_updater(
                copied_skill,
                "--enable",
                extra_env={
                    "GIT_DIR": str(parent_repo / ".git"),
                    "GIT_WORK_TREE": str(parent_repo),
                },
            )
            self.assertEqual(res_copied["status"], "skipped")
            self.assertIn("standalone Git clone", res_copied["reason"])
            self.assertEqual(run_git(parent_repo, "rev-parse", "HEAD"), parent_sha)

    def test_update_script_ignores_generated_pycache_but_preserves_other_ignored_user_files(self) -> None:
        """Scenario 13: Python bytecode cache inside the skill clone must not block updates, while user ignored files stay protected."""
        with tempfile.TemporaryDirectory() as tmp_str:
            tmp = Path(tmp_str)
            upstream, clone = _setup_skill_clone_and_upstream(tmp)

            update_src = (clone / "scripts" / "update.py").read_text(encoding="utf-8")
            commit_files(
                upstream,
                {
                    ".gitignore": "__pycache__/\n*.py[cod]\n*.local\n",
                    "scripts/update.py": update_src,
                },
                "Add gitignore",
            )
            run_git(clone, "pull", "--ff-only")
            _run_updater(clone, "--enable")

            # Simulate bytecode created by running `python3 -m xreview.cli ...` without -B
            pycache = clone / "xreview" / "__pycache__"
            pycache.mkdir(parents=True, exist_ok=True)
            (pycache / "cli.cpython-312.pyc").write_bytes(b"\x00\x01bytecode")

            sha_v2 = commit_files(upstream, {"SKILL.md": "# Cross-Review v2\n"}, "v2")
            res_with_pycache = _run_updater(clone, "--force")
            self.assertEqual(res_with_pycache["status"], "updated")
            self.assertEqual(res_with_pycache["new"], sha_v2)

            # Now create a user-owned ignored file (`notes.local`) -> must skip update and preserve file!
            (clone / "notes.local").write_text("my local config", encoding="utf-8")
            commit_files(upstream, {"SKILL.md": "# Cross-Review v3\n"}, "v3")
            res_with_user_ignored = _run_updater(clone, "--force")
            self.assertEqual(res_with_user_ignored["status"], "skipped")
            self.assertEqual((clone / "notes.local").read_text(encoding="utf-8"), "my local config")
            self.assertEqual((clone / "SKILL.md").read_text(encoding="utf-8"), "# Cross-Review v2\n")

    def test_cli_configure_and_show_config_persist_server_url_without_exposing_token(self) -> None:
        with tempfile.TemporaryDirectory() as tmp_str:
            cfg_dir = Path(tmp_str) / "xreview-cfg"
            cfg_dir.mkdir()
            secret_value = "super-secret-admin-token-999"
            (cfg_dir / "admin.token").write_text(secret_value + "\n", encoding="utf-8")

            buf = io.StringIO()
            with patch.dict(os.environ, {"XREVIEW_CONFIG_DIR": str(cfg_dir), "XREVIEW_STATE_DIR": str(cfg_dir / "state")}, clear=False):
                os.environ.pop("XREVIEW_SERVER", None)
                with patch("sys.stdout", buf):
                    rc = cli.main(["configure", "--server", "http://192.0.2.50:8765/"])
            self.assertEqual(rc, 0)
            raw_out = buf.getvalue()
            self.assertNotIn(secret_value, raw_out)
            parsed = json.loads(raw_out)
            self.assertEqual(parsed["server"], "http://192.0.2.50:8765")
            self.assertTrue(parsed["admin_token_present"])

            mode = (cfg_dir / "config.json").stat().st_mode & 0o777
            self.assertEqual(mode, 0o600)

            buf2 = io.StringIO()
            with patch.dict(os.environ, {"XREVIEW_CONFIG_DIR": str(cfg_dir), "XREVIEW_STATE_DIR": str(cfg_dir / "state")}, clear=False):
                with patch("sys.stdout", buf2):
                    rc2 = cli.main(["show-config", "--server", "http://192.0.2.99:8765"])
            self.assertEqual(rc2, 0)
            self.assertEqual(json.loads(buf2.getvalue())["server"], "http://192.0.2.99:8765")

    def test_sandbox_permission_error_on_config_json_is_not_silently_swallowed(self) -> None:
        with tempfile.TemporaryDirectory() as tmp_str:
            cfg_dir = Path(tmp_str) / "xreview-cfg"
            cfg_dir.mkdir()
            with patch.dict(os.environ, {"XREVIEW_CONFIG_DIR": str(cfg_dir), "XREVIEW_STATE_DIR": str(cfg_dir / "state")}, clear=False):
                os.environ.pop("XREVIEW_SERVER", None)
                with patch.object(Path, "read_text", side_effect=PermissionError("Operation not permitted")):
                    with self.assertRaises(PermissionError) as err:
                        cli.resolve_server_url(None, cfg_dir)
                self.assertIn("outside the sandbox", str(err.exception))

    def test_skill_metadata_and_closing_lines_match_authoring_rules(self) -> None:
        en_lines = (REPO_ROOT / "SKILL.md").read_text(encoding="utf-8").strip().splitlines()
        ru_lines = (REPO_ROOT / "SKILL.ru.md").read_text(encoding="utf-8").strip().splitlines()
        openai_yaml = (REPO_ROOT / "agents" / "openai.yaml").read_text(encoding="utf-8")

        self.assertIn("name: cross-review", en_lines[:5])
        self.assertIn("name: cross-review", ru_lines[:5])
        self.assertEqual(
            en_lines[-1],
            "Thank you in advance for the careful review and fixes!",
        )
        self.assertEqual(
            ru_lines[-1],
            "Заранее спасибо за внимательную проверку и исправления!",
        )
        self.assertIn("$cross-review", openai_yaml)

    def test_skill_files_define_reviewer_quality_guarantee_and_upfront_checkpoints(self) -> None:
        en_text = (REPO_ROOT / "SKILL.md").read_text(encoding="utf-8")
        ru_text = (REPO_ROOT / "SKILL.ru.md").read_text(encoding="utf-8")

        self.assertIn("Reviewer Quality Guarantee and Accountability", en_text)
        self.assertIn("Upfront agreement on review checkpoints", en_text)
        self.assertIn("No project completion before achieving the goal", en_text)
        self.assertIn("resume_listen_hint", en_text)
        self.assertIn("skill_updated", en_text)

        self.assertIn("Гарантия качества и ответственность ревьюера", ru_text)
        self.assertIn("Предварительное согласование этапов ревью", ru_text)
        self.assertIn("Запрет закрывать проект до достижения цели", ru_text)
        self.assertIn("resume_listen_hint", ru_text)
        self.assertIn("skill_updated", ru_text)

        en_web_join_line = next(
            line
            for line in en_text.splitlines()
            if "Joining a project already created in the web UI:" in line
        )
        ru_web_join_line = next(
            line
            for line in ru_text.splitlines()
            if "Подключение к проекту, уже созданному человеком на сайте:" in line
        )
        self.assertIn("done_items", en_web_join_line)
        self.assertIn("done_items", ru_web_join_line)

    def test_cli_start_preserves_receipt_and_honors_opt_out_when_git_config_contains_latin1_bytes(
        self,
    ) -> None:
        with tempfile.TemporaryDirectory() as tmp_str:
            tmp = Path(tmp_str)
            upstream, clone = _setup_skill_clone_and_upstream(tmp)
            sha_v1 = run_git(clone, "rev-parse", "HEAD")
            _run_updater(clone, "--disable")

            # Prepend a Latin-1 comment (`# Café`) into `.git/config`, which Git accepts as valid syntax.
            git_cfg_path = clone / ".git" / "config"
            git_cfg_path.write_bytes(b"# Caf\xe9\n" + git_cfg_path.read_bytes())

            update_src = (clone / "scripts" / "update.py").read_text(encoding="utf-8")
            sha_v2 = commit_files(
                upstream,
                {"SKILL.md": "# Cross-Review v2\n", "scripts/update.py": update_src},
                "v2",
            )

            cfg_dir = tmp / "cli-latin1-cfg"
            cfg_dir.mkdir()
            harness = SwappableServerHarness(tmp / "latin1.db", version=sha_v2)
            try:
                def _make_harness_client(base_url: str = "http://127.0.0.1:8765", token: str | None = None):
                    c = harness.client(token=token)
                    c.base_url = base_url.rstrip("/")
                    return c

                out = io.StringIO()
                with (
                    patch.dict(os.environ, {"XREVIEW_CONFIG_DIR": str(cfg_dir), "XREVIEW_STATE_DIR": str(cfg_dir / "state")}, clear=False),
                    patch.object(cli, "SKILL_REPO_ROOT", clone),
                    patch.object(cli, "ReviewClient", side_effect=_make_harness_client),
                    patch("sys.stdout", out),
                ):
                    rc = cli.main(["start", "--title", "Latin1 Config Room", "--server", "http://127.0.0.1:8765"])
                self.assertEqual(rc, 0)
                receipt = json.loads(out.getvalue())
                self.assertEqual(receipt["event"], "room_created")
                self.assertNotIn("skill_updated", receipt)
                self.assertEqual(run_git(clone, "rev-parse", "HEAD"), sha_v1)
            finally:
                harness.close()

    def test_failed_fast_forward_due_to_index_lock_retries_and_succeeds_without_force_after_lock_clears(
        self,
    ) -> None:
        with tempfile.TemporaryDirectory() as tmp_str:
            tmp = Path(tmp_str)
            upstream, clone = _setup_skill_clone_and_upstream(tmp)
            sha_v1 = run_git(clone, "rev-parse", "HEAD")

            update_src = (clone / "scripts" / "update.py").read_text(encoding="utf-8")
            sha_v2 = commit_files(
                upstream,
                {"SKILL.md": "# Cross-Review v2\n", "scripts/update.py": update_src},
                "v2",
            )

            index_lock = clone / ".git" / "index.lock"
            index_lock.write_text("locked", encoding="utf-8")

            # Direct update.py run while index.lock is held skips without marking sha_v2 synced.
            failed_direct = _run_updater(clone, "--server-version", sha_v2)
            self.assertEqual(failed_direct["status"], "skipped")
            self.assertEqual(run_git(clone, "rev-parse", "HEAD"), sha_v1)

            # CLI run while index.lock is held records only a short retry stamp, not permanent last-server-sha.
            cfg_dir = tmp / "cli-lock-cfg"
            cfg_dir.mkdir()
            harness = SwappableServerHarness(tmp / "lock.db", version=sha_v2)
            try:
                def _make_harness_client(base_url: str = "http://127.0.0.1:8765", token: str | None = None):
                    c = harness.client(token=token)
                    c.base_url = base_url.rstrip("/")
                    return c

                out_locked = io.StringIO()
                with (
                    patch.dict(os.environ, {"XREVIEW_CONFIG_DIR": str(cfg_dir), "XREVIEW_STATE_DIR": str(cfg_dir / "state")}, clear=False),
                    patch.object(cli, "SKILL_REPO_ROOT", clone),
                    patch.object(cli, "ReviewClient", side_effect=_make_harness_client),
                    patch("sys.stdout", out_locked),
                ):
                    self.assertEqual(cli.main(["status", "--server", "http://127.0.0.1:8765"]), 0)
                self.assertNotIn("skill_updated", json.loads(out_locked.getvalue()))
                self.assertFalse((clone / ".git" / "cross-review-last-server-sha").exists())

                # Remove `.git/index.lock` -> direct update.py WITHOUT --force immediately fast-forwards to sha_v2!
                index_lock.unlink()
                recovered_direct = _run_updater(clone, "--server-version", sha_v2)
                self.assertEqual(recovered_direct["status"], "updated")
                self.assertEqual(recovered_direct["new"], sha_v2)
                self.assertEqual(run_git(clone, "rev-parse", "HEAD"), sha_v2)

                # Also verify CLI recovery from a temporary failure after retry window elapses for sha_v3:
                sha_v3 = commit_files(
                    upstream,
                    {"SKILL.md": "# Cross-Review v3\n", "scripts/update.py": update_src},
                    "v3",
                )
                harness.restart(version=sha_v3)
                index_lock.write_text("locked-again", encoding="utf-8")
                out_locked_v3 = io.StringIO()
                with (
                    patch.dict(os.environ, {"XREVIEW_CONFIG_DIR": str(cfg_dir), "XREVIEW_STATE_DIR": str(cfg_dir / "state")}, clear=False),
                    patch.object(cli, "SKILL_REPO_ROOT", clone),
                    patch.object(cli, "ReviewClient", side_effect=_make_harness_client),
                    patch("sys.stdout", out_locked_v3),
                ):
                    self.assertEqual(cli.main(["status", "--server", "http://127.0.0.1:8765"]), 0)
                self.assertNotIn("skill_updated", json.loads(out_locked_v3.getvalue()))

                index_lock.unlink()
                # Advance retry stamp back in time past CLI_AUTOSYNC_RETRY_INTERVAL:
                (clone / ".git" / "cross-review-cli-autosync").write_text(
                    f"{sha_v3} {time.time() - 700.0}\n",
                    encoding="utf-8",
                )
                out_recovered_v3 = io.StringIO()
                with (
                    patch.dict(os.environ, {"XREVIEW_CONFIG_DIR": str(cfg_dir), "XREVIEW_STATE_DIR": str(cfg_dir / "state")}, clear=False),
                    patch.object(cli, "SKILL_REPO_ROOT", clone),
                    patch.object(cli, "ReviewClient", side_effect=_make_harness_client),
                    patch("sys.stdout", out_recovered_v3),
                ):
                    self.assertEqual(cli.main(["status", "--server", "http://127.0.0.1:8765"]), 0)
                payload_v3 = json.loads(out_recovered_v3.getvalue())
                self.assertEqual(payload_v3["skill_updated"]["new"], sha_v3)
                self.assertEqual(run_git(clone, "rev-parse", "HEAD"), sha_v3)
            finally:
                harness.close()

    def test_join_listen_attaches_skill_updated_on_waiting_and_on_wakeup_when_server_updates_mid_wait(
        self,
    ) -> None:
        with tempfile.TemporaryDirectory() as tmp_str:
            tmp = Path(tmp_str)
            upstream, clone = _setup_skill_clone_and_upstream(tmp)
            update_src = (clone / "scripts" / "update.py").read_text(encoding="utf-8")
            sha_v2 = commit_files(
                upstream,
                {"SKILL.md": "# Cross-Review v2\n", "scripts/update.py": update_src},
                "v2",
            )
            sha_v3 = commit_files(
                upstream,
                {"SKILL.md": "# Cross-Review v3\n", "scripts/update.py": update_src},
                "v3",
            )
            # Reset upstream back to sha_v2 first so first auto-update lands on sha_v2.
            run_git(upstream, "reset", "--hard", sha_v2)

            cfg_dir = tmp / "cli-join-cfg"
            cfg_dir.mkdir()
            harness = SwappableServerHarness(tmp / "join_upd.db", version=sha_v2)
            try:
                api_client = harness.client()
                proj = api_client.create_project(
                    title="Join Listen Update",
                    goal="Auto-update on join --listen and wakeup",
                    remaining_items=["Stage 1"],
                )
                proj_url = f"http://127.0.0.1:8765/p/{proj['project_id']}"

                def _make_harness_client(base_url: str = "http://127.0.0.1:8765", token: str | None = None):
                    c = harness.client(token=token)
                    c.base_url = base_url.rstrip("/")
                    return c

                def _trigger_mid_wait_upgrade_and_review() -> None:
                    # Wait until reviewer connects to SSE, then deploy sha_v3 on upstream & server and open Review #1.
                    deadline = time.monotonic() + 3.0
                    while time.monotonic() < deadline:
                        p_now = api_client.get_project(proj["project_id"])
                        if p_now.get("cli_reviewer_connected"):
                            break
                        time.sleep(0.02)
                    commit_files(
                        upstream,
                        {"SKILL.md": "# Cross-Review v3\n", "scripts/update.py": update_src},
                        "v3-live",
                    )
                    sha_v3_live = run_git(upstream, "rev-parse", "HEAD")
                    harness.app.version = sha_v3_live
                    p_cur = api_client.get_project(proj["project_id"])
                    api_client.start_project_review(
                        project_id=proj["project_id"],
                        expected_state_version=int(p_cur["state_version"]),
                        done_items=[],
                        remaining_items=["Stage 1"],
                        summary_primary="Opened Session 1 after server upgrade",
                        summary_next="Review Session 1",
                    )

                helper = threading.Thread(target=_trigger_mid_wait_upgrade_and_review, daemon=True)
                helper.start()

                out = io.StringIO()
                with (
                    patch.dict(os.environ, {"XREVIEW_CONFIG_DIR": str(cfg_dir), "XREVIEW_STATE_DIR": str(cfg_dir / "state")}, clear=False),
                    patch.object(cli, "SKILL_REPO_ROOT", clone),
                    patch.object(cli, "ReviewClient", side_effect=_make_harness_client),
                    patch("sys.stdout", out),
                ):
                    rc = cli.main(
                        [
                            "join",
                            proj_url,
                            "--client",
                            "Codex",
                            "--role",
                            "reviewer",
                            "--no-claim",
                            "--listen",
                            "--timeout",
                            "4",
                        ]
                    )
                helper.join(timeout=3.0)
                self.assertEqual(rc, 0)

                decoder = json.JSONDecoder()
                raw = out.getvalue().strip()
                docs: list[dict] = []
                idx = 0
                while idx < len(raw):
                    while idx < len(raw) and raw[idx].isspace():
                        idx += 1
                    if idx >= len(raw):
                        break
                    obj, idx = decoder.raw_decode(raw, idx)
                    docs.append(obj)

                self.assertEqual(len(docs), 2)
                self.assertEqual(docs[0]["event"], "joined_waiting_sse")
                self.assertEqual(docs[0]["skill_updated"]["new"], sha_v2)
                self.assertEqual(docs[1]["event"], "ball_ready")
                self.assertIn("skill_updated", docs[1])
                self.assertEqual(docs[1]["skill_updated"]["old"], sha_v2)
                self.assertEqual(docs[1]["skill_updated"]["new"], harness.app.version)
                self.assertEqual(run_git(clone, "rev-parse", "HEAD"), harness.app.version)
            finally:
                harness.close()

    def test_update_script_accepts_standard_ssh_scheme_and_scp_origin_urls(self) -> None:
        spec = importlib.util.spec_from_file_location(
            "repo_update_mod",
            REPO_ROOT / "scripts" / "update.py",
        )
        assert spec is not None and spec.loader is not None
        update_mod = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(update_mod)

        def _fake_git_factory(origin_url: str, branch_name: str = "main"):
            def _fake_git(*args: str, check: bool = True):
                if args[:3] == ("remote", "get-url", "origin"):
                    return subprocess.CompletedProcess(args, 0, stdout=origin_url + "\n", stderr="")
                if args[:3] == ("symbolic-ref", "--quiet", "--short"):
                    return subprocess.CompletedProcess(args, 0, stdout=branch_name + "\n", stderr="")
                raise AssertionError(f"unexpected git args: {args}")

            return _fake_git

        for valid_origin in (
            "https://github.com/anton-vinogradov/cross-review.git",
            "https://github.com/anton-vinogradov/cross-review",
            "git@github.com:anton-vinogradov/cross-review.git",
            "git@github.com:anton-vinogradov/cross-review",
            "ssh://git@github.com/anton-vinogradov/cross-review.git",
            "ssh://git@github.com/anton-vinogradov/cross-review",
        ):
            with patch.object(update_mod, "git", side_effect=_fake_git_factory(valid_origin)):
                update_mod.check_source()

        for invalid_origin in (
            "ssh://git@github.com:anton-vinogradov/cross-review.git",
            "ssh://git@github.com/other-owner/cross-review.git",
        ):
            with patch.object(update_mod, "git", side_effect=_fake_git_factory(invalid_origin)):
                with self.assertRaises(ValueError):
                    update_mod.check_source()

    def test_update_script_continues_git_check_when_health_response_raises_incomplete_read(
        self,
    ) -> None:
        with tempfile.TemporaryDirectory() as tmp_str:
            tmp = Path(tmp_str)
            upstream, clone = _setup_skill_clone_and_upstream(tmp)
            update_src = (clone / "scripts" / "update.py").read_text(encoding="utf-8")
            sha_v2 = commit_files(
                upstream,
                {"SKILL.md": "# Cross-Review v2\n", "scripts/update.py": update_src},
                "v2",
            )

            spec = importlib.util.spec_from_file_location(
                "cloned_update_incomp",
                clone / "scripts" / "update.py",
            )
            assert spec is not None and spec.loader is not None
            update_mod = importlib.util.module_from_spec(spec)
            spec.loader.exec_module(update_mod)

            def _truncated_urlopen(req: object, timeout: float = 3.0):
                raise http.client.IncompleteRead(b'{"status":"ok', 30)

            buf = io.StringIO()
            with (
                patch.object(update_mod, "urlopen", side_effect=_truncated_urlopen),
                patch("sys.stdout", buf),
            ):
                update_mod.main(["--server", "http://192.0.2.50:8765"])
            res = json.loads(buf.getvalue().strip())
            self.assertEqual(res["status"], "updated")
            self.assertEqual(res["new"], sha_v2)

    def test_update_script_reports_updated_even_when_stamp_files_are_readonly(self) -> None:
        with tempfile.TemporaryDirectory() as tmp_str:
            tmp = Path(tmp_str)
            upstream, clone = _setup_skill_clone_and_upstream(tmp)
            sha_v1 = run_git(clone, "rev-parse", "HEAD")

            checked = clone / ".git" / "cross-review-last-check"
            last_srv = clone / ".git" / "cross-review-last-server-sha"
            checked.write_text("0", encoding="utf-8")
            last_srv.write_text(sha_v1, encoding="utf-8")
            checked.chmod(0o444)
            last_srv.chmod(0o444)
            try:
                update_src = (clone / "scripts" / "update.py").read_text(encoding="utf-8")
                sha_v2 = commit_files(
                    upstream,
                    {"SKILL.md": "# Cross-Review v2\n", "scripts/update.py": update_src},
                    "v2",
                )
                res = _run_updater(clone, "--server-version", sha_v2)
                self.assertEqual(res["status"], "updated")
                self.assertEqual(res["old"], sha_v1)
                self.assertEqual(res["new"], sha_v2)
                self.assertEqual(run_git(clone, "rev-parse", "HEAD"), sha_v2)
            finally:
                checked.chmod(0o644)
                last_srv.chmod(0o644)

    def test_site_hosted_skill_bootstrap_and_auto_update_on_cli_connection_while_preserving_local_edits(
        self,
    ) -> None:
        with tempfile.TemporaryDirectory() as tmp_str:
            tmp = Path(tmp_str)
            srv_skill_root = tmp / "server-skill-src"
            srv_skill_root.mkdir()
            for rel in (
                "SKILL.md",
                "SKILL.ru.md",
                "scripts/update.py",
                "bin/xreview",
                "xreview/__init__.py",
                "xreview/cli.py",
                "xreview/client.py",
                "xreview/store.py",
                "xreview/server.py",
                "xreview/ui.py",
            ):
                dst = srv_skill_root / rel
                dst.parent.mkdir(parents=True, exist_ok=True)
                shutil.copy2(REPO_ROOT / rel, dst)

            standalone_skill = tmp / "standalone-non-git-skill"
            standalone_skill.mkdir()
            (standalone_skill / "scripts").mkdir()
            shutil.copy2(REPO_ROOT / "scripts" / "update.py", standalone_skill / "scripts" / "update.py")

            harness = SwappableServerHarness(tmp / "site_sync.db", version="d" * 40)
            harness.app = type(harness.app)(
                harness.store,
                version="d" * 40,
                skill_root=srv_skill_root,
            )
            try:
                spec = importlib.util.spec_from_file_location(
                    "site_update_mod",
                    standalone_skill / "scripts" / "update.py",
                )
                assert spec is not None and spec.loader is not None
                site_update_mod = importlib.util.module_from_spec(spec)
                spec.loader.exec_module(site_update_mod)

                class _FakeResp(io.BytesIO):
                    def __init__(self, status: int, raw: bytes) -> None:
                        super().__init__(raw)
                        self.status = status

                    def __enter__(self) -> "_FakeResp":
                        return self

                    def __exit__(self, *exc_info: object) -> None:
                        self.close()

                def _fake_urlopen(req: object, timeout: float = 10.0) -> _FakeResp:
                    full_url = getattr(req, "full_url", "")
                    path_and_q = full_url.split("http://127.0.0.1:8765", 1)[1]
                    st, body = harness.transport(
                        "GET",
                        path_and_q,
                        {"Accept": "application/json"},
                        None,
                        timeout,
                    )
                    return _FakeResp(st, body)

                # 1. Bootstrap non-Git standalone skill directory from server `/api/skill?include_files=1`.
                buf_boot = io.StringIO()
                with (
                    patch.object(site_update_mod, "urlopen", side_effect=_fake_urlopen),
                    patch("sys.stdout", buf_boot),
                ):
                    site_update_mod.main(
                        ["--bootstrap-from-server", "--force", "--server", "http://127.0.0.1:8765"]
                    )
                boot_res = json.loads(buf_boot.getvalue().strip())
                self.assertEqual(boot_res["status"], "updated")
                hash_v1 = harness.app.skill_hash
                self.assertEqual(boot_res["skill_hash"], hash_v1)
                self.assertTrue((standalone_skill / ".xreview-skill-manifest.json").is_file())
                self.assertTrue(os.access(standalone_skill / "bin" / "xreview", os.X_OK))

                # 2. Deploy updated SKILL.md on server -> CLI connection detects X-XReview-Skill-Hash mismatch and updates!
                (srv_skill_root / "SKILL.md").write_text(
                    (srv_skill_root / "SKILL.md").read_text(encoding="utf-8")
                    + "\n<!-- site-bundle-v2 -->\n",
                    encoding="utf-8",
                )
                harness.app = type(harness.app)(
                    harness.store,
                    version="e" * 40,
                    skill_root=srv_skill_root,
                )
                hash_v2 = harness.app.skill_hash
                self.assertNotEqual(hash_v1, hash_v2)

                real_subproc_run = subprocess.run
                updater_path_str = str(standalone_skill / "scripts" / "update.py")

                def _fake_subproc_run(cmd: list[str], **kwargs: Any):
                    if updater_path_str not in cmd:
                        return real_subproc_run(cmd, **kwargs)
                    # Route subprocess update.py call inside cli._sync_site_skill_to_server_hash through site_update_mod.
                    argv_start = cmd.index(updater_path_str) + 1
                    sub_buf = io.StringIO()
                    with (
                        patch.object(site_update_mod, "urlopen", side_effect=_fake_urlopen),
                        patch("sys.stdout", sub_buf),
                    ):
                        site_update_mod.main(cmd[argv_start:])
                    return subprocess.CompletedProcess(cmd, 0, stdout=sub_buf.getvalue(), stderr="")

                cfg_dir = tmp / "site-cli-cfg"
                cfg_dir.mkdir()

                def _make_harness_client(base_url: str = "http://127.0.0.1:8765", token: str | None = None):
                    c = harness.client(token=token)
                    c.base_url = base_url.rstrip("/")
                    return c

                out_cli = io.StringIO()
                with (
                    patch.dict(os.environ, {"XREVIEW_CONFIG_DIR": str(cfg_dir), "XREVIEW_STATE_DIR": str(cfg_dir / "state")}, clear=False),
                    patch.object(cli, "SKILL_REPO_ROOT", standalone_skill),
                    patch.object(cli, "ReviewClient", side_effect=_make_harness_client),
                    patch.object(cli.subprocess, "run", side_effect=_fake_subproc_run),
                    patch("sys.stdout", out_cli),
                ):
                    rc = cli.main(["status", "--server", "http://127.0.0.1:8765"])
                self.assertEqual(rc, 0)
                cli_doc = json.loads(out_cli.getvalue())
                self.assertIn("skill_updated", cli_doc)
                self.assertEqual(cli_doc["skill_updated"]["old"], hash_v1)
                self.assertEqual(cli_doc["skill_updated"]["new"], hash_v2)
                self.assertIn(
                    "<!-- site-bundle-v2 -->",
                    (standalone_skill / "SKILL.md").read_text(encoding="utf-8"),
                )

                # 3. Local edit in standalone skill directory is preserved and never overwritten!
                (standalone_skill / "SKILL.md").write_text("# Local customization\n", encoding="utf-8")
                (srv_skill_root / "SKILL.md").write_text("# Server v3\n", encoding="utf-8")
                harness.app = type(harness.app)(
                    harness.store,
                    version="f" * 40,
                    skill_root=srv_skill_root,
                )
                buf_dirty = io.StringIO()
                with (
                    patch.object(site_update_mod, "urlopen", side_effect=_fake_urlopen),
                    patch("sys.stdout", buf_dirty),
                ):
                    site_update_mod.main(["--force", "--server", "http://127.0.0.1:8765"])
                dirty_res = json.loads(buf_dirty.getvalue().strip())
                self.assertEqual(dirty_res["status"], "skipped")
                self.assertIn("local changes", dirty_res["reason"])
                self.assertEqual(
                    (standalone_skill / "SKILL.md").read_text(encoding="utf-8"),
                    "# Local customization\n",
                )
            finally:
                harness.close()

    def test_sync_skill_without_bootstrap_and_bootstrap_preserve_modified_files_in_manual_copy(
        self,
    ) -> None:
        with tempfile.TemporaryDirectory() as tmp_str:
            tmp = Path(tmp_str)
            srv_skill_root = tmp / "srv-src"
            srv_skill_root.mkdir()
            for rel in (
                "SKILL.md",
                "SKILL.ru.md",
                "scripts/update.py",
                "bin/xreview",
                "xreview/__init__.py",
                "xreview/cli.py",
                "xreview/client.py",
                "xreview/store.py",
                "xreview/server.py",
                "xreview/ui.py",
            ):
                dst = srv_skill_root / rel
                dst.parent.mkdir(parents=True, exist_ok=True)
                shutil.copy2(REPO_ROOT / rel, dst)

            manual_copy = tmp / "manual-skill-copy"
            shutil.copytree(srv_skill_root, manual_copy)
            (manual_copy / "SKILL.md").write_text("# User edited SKILL.md\n", encoding="utf-8")

            harness = SwappableServerHarness(tmp / "manual_copy.db", version="a" * 40)
            harness.app = type(harness.app)(
                harness.store,
                version="a" * 40,
                skill_root=srv_skill_root,
            )
            try:
                spec = importlib.util.spec_from_file_location(
                    "manual_update_mod",
                    manual_copy / "scripts" / "update.py",
                )
                assert spec is not None and spec.loader is not None
                manual_update_mod = importlib.util.module_from_spec(spec)
                spec.loader.exec_module(manual_update_mod)

                class _FakeResp(io.BytesIO):
                    def __init__(self, status: int, raw: bytes) -> None:
                        super().__init__(raw)
                        self.status = status

                    def __enter__(self) -> "_FakeResp":
                        return self

                    def __exit__(self, *exc_info: object) -> None:
                        self.close()

                def _fake_urlopen(req: object, timeout: float = 10.0) -> _FakeResp:
                    full_url = getattr(req, "full_url", "")
                    path_and_q = full_url.split("http://127.0.0.1:8765", 1)[1]
                    st, body = harness.transport(
                        "GET",
                        path_and_q,
                        {"Accept": "application/json"},
                        None,
                        timeout,
                    )
                    return _FakeResp(st, body)

                real_subproc_run = subprocess.run
                updater_str = str(manual_copy / "scripts" / "update.py")

                def _fake_subproc_run(cmd: list[str], **kwargs: Any):
                    if updater_str not in cmd:
                        return real_subproc_run(cmd, **kwargs)
                    argv_start = cmd.index(updater_str) + 1
                    sub_buf = io.StringIO()
                    with (
                        patch.object(manual_update_mod, "urlopen", side_effect=_fake_urlopen),
                        patch("sys.stdout", sub_buf),
                    ):
                        manual_update_mod.main(cmd[argv_start:])
                    return subprocess.CompletedProcess(cmd, 0, stdout=sub_buf.getvalue(), stderr="")

                cfg_dir = tmp / "manual-cfg"
                cfg_dir.mkdir()

                # 1. Plain `sync-skill` without `--bootstrap` skips without touching modified SKILL.md.
                out_plain = io.StringIO()
                with (
                    patch.dict(os.environ, {"XREVIEW_CONFIG_DIR": str(cfg_dir), "XREVIEW_STATE_DIR": str(cfg_dir / "state")}, clear=False),
                    patch.object(cli, "SKILL_REPO_ROOT", manual_copy),
                    patch.object(cli.subprocess, "run", side_effect=_fake_subproc_run),
                    patch("sys.stdout", out_plain),
                ):
                    self.assertEqual(cli.main(["sync-skill", "--server", "http://127.0.0.1:8765"]), 0)
                plain_doc = json.loads(out_plain.getvalue())
                self.assertEqual(plain_doc["status"], "skipped")
                self.assertEqual(
                    (manual_copy / "SKILL.md").read_text(encoding="utf-8"),
                    "# User edited SKILL.md\n",
                )

                # 2. Even `sync-skill --bootstrap` refuses to overwrite modified SKILL.md!
                out_boot_dirty = io.StringIO()
                with (
                    patch.dict(os.environ, {"XREVIEW_CONFIG_DIR": str(cfg_dir), "XREVIEW_STATE_DIR": str(cfg_dir / "state")}, clear=False),
                    patch.object(cli, "SKILL_REPO_ROOT", manual_copy),
                    patch.object(cli.subprocess, "run", side_effect=_fake_subproc_run),
                    patch("sys.stdout", out_boot_dirty),
                ):
                    self.assertEqual(
                        cli.main(["sync-skill", "--bootstrap", "--server", "http://127.0.0.1:8765"]),
                        0,
                    )
                boot_dirty_doc = json.loads(out_boot_dirty.getvalue())
                self.assertEqual(boot_dirty_doc["status"], "skipped")
                self.assertIn("differs from server", boot_dirty_doc["reason"])
                self.assertEqual(
                    (manual_copy / "SKILL.md").read_text(encoding="utf-8"),
                    "# User edited SKILL.md\n",
                )

                # 3. Once SKILL.md matches the server's clean copy, `sync-skill --bootstrap` initializes the manifest.
                shutil.copy2(srv_skill_root / "SKILL.md", manual_copy / "SKILL.md")
                out_boot_clean = io.StringIO()
                with (
                    patch.dict(os.environ, {"XREVIEW_CONFIG_DIR": str(cfg_dir), "XREVIEW_STATE_DIR": str(cfg_dir / "state")}, clear=False),
                    patch.object(cli, "SKILL_REPO_ROOT", manual_copy),
                    patch.object(cli.subprocess, "run", side_effect=_fake_subproc_run),
                    patch("sys.stdout", out_boot_clean),
                ):
                    self.assertEqual(
                        cli.main(["sync-skill", "--bootstrap", "--server", "http://127.0.0.1:8765"]),
                        0,
                    )
                boot_clean_doc = json.loads(out_boot_clean.getvalue())
                self.assertEqual(boot_clean_doc["status"], "updated")
                self.assertTrue((manual_copy / ".xreview-skill-manifest.json").is_file())
            finally:
                harness.close()

    def test_interrupted_site_update_rolls_back_and_recovers_from_crash_journal(self) -> None:
        with tempfile.TemporaryDirectory() as tmp_str:
            raw_tmp = Path(tmp_str)
            tmp = raw_tmp.resolve()
            srv_skill_root = tmp / "srv-rb"
            srv_skill_root.mkdir()
            for rel in (
                "SKILL.md",
                "SKILL.ru.md",
                "scripts/update.py",
                "bin/xreview",
                "xreview/__init__.py",
                "xreview/cli.py",
                "xreview/client.py",
                "xreview/store.py",
                "xreview/server.py",
                "xreview/ui.py",
            ):
                dst = srv_skill_root / rel
                dst.parent.mkdir(parents=True, exist_ok=True)
                shutil.copy2(REPO_ROOT / rel, dst)

            real_site_dir = tmp / "site-rb-install"
            real_site_dir.mkdir()
            (real_site_dir / "scripts").mkdir()
            shutil.copy2(REPO_ROOT / "scripts" / "update.py", real_site_dir / "scripts" / "update.py")
            # Access `site_dir` via an explicit symlink so `site_dir != site_dir.resolve()` is always exercised
            # even when OS TMPDIR itself is not a symlink:
            via_symlink = tmp / "symlink-parent"
            via_symlink.symlink_to(tmp, target_is_directory=True)
            site_dir = via_symlink / "site-rb-install"

            harness = SwappableServerHarness(tmp / "rb.db", version="1" * 40)
            harness.app = type(harness.app)(harness.store, version="1" * 40, skill_root=srv_skill_root)
            try:
                spec = importlib.util.spec_from_file_location(
                    "rb_update_mod",
                    site_dir / "scripts" / "update.py",
                )
                assert spec is not None and spec.loader is not None
                rb_mod = importlib.util.module_from_spec(spec)
                spec.loader.exec_module(rb_mod)

                class _FakeResp(io.BytesIO):
                    def __init__(self, status: int, raw: bytes) -> None:
                        super().__init__(raw)
                        self.status = status

                    def __enter__(self) -> "_FakeResp":
                        return self

                    def __exit__(self, *exc_info: object) -> None:
                        self.close()

                def _fake_urlopen(req: object, timeout: float = 10.0) -> _FakeResp:
                    full_url = getattr(req, "full_url", "")
                    path_and_q = full_url.split("http://127.0.0.1:8765", 1)[1]
                    st, body = harness.transport("GET", path_and_q, {"Accept": "application/json"}, None, timeout)
                    return _FakeResp(st, body)

                # Bootstrap V1:
                buf1 = io.StringIO()
                with patch.object(rb_mod, "urlopen", side_effect=_fake_urlopen), patch("sys.stdout", buf1):
                    rb_mod.main(["--bootstrap-from-server", "--force", "--server", "http://127.0.0.1:8765"])
                self.assertEqual(json.loads(buf1.getvalue())["status"], "updated")
                v1_skill_md = (site_dir / "SKILL.md").read_text(encoding="utf-8")
                v1_manifest = json.loads((site_dir / ".xreview-skill-manifest.json").read_text(encoding="utf-8"))

                # Prepare V2 on server:
                v2_skill_md = v1_skill_md + "\n<!-- v2-marker -->\n"
                (srv_skill_root / "SKILL.md").write_text(v2_skill_md, encoding="utf-8")
                (srv_skill_root / "xreview" / "cli.py").write_text(
                    (srv_skill_root / "xreview" / "cli.py").read_text(encoding="utf-8") + "\n# v2-cli\n",
                    encoding="utf-8",
                )
                harness.app = type(harness.app)(harness.store, version="2" * 40, skill_root=srv_skill_root)

                # 1. Make `xreview/` directory read-only (0555) -> pre-flight `_probe_writable_directories`
                #    must deny the `.xreview-write-probe.` write before any live file is swapped!
                #    Resolve canonical `xreview` dir so symlinked TMPDIR + root CAP_DAC_OVERRIDE both hit the check.
                orig_write_bytes = Path.write_bytes
                canonical_xreview_dir = (site_dir / "xreview").resolve()
                probe_denied_paths: list[str] = []

                def _dac_aware_write_bytes(self_p: Path, data: bytes) -> int:
                    parent_resolved = self_p.parent.resolve()
                    if parent_resolved == canonical_xreview_dir and (parent_resolved.stat().st_mode & 0o222) == 0:
                        probe_denied_paths.append(self_p.name)
                        raise PermissionError(13, "Permission denied (read-only directory)", str(self_p))
                    try:
                        return orig_write_bytes(self_p, data)
                    except PermissionError:
                        if parent_resolved == canonical_xreview_dir:
                            probe_denied_paths.append(self_p.name)
                        raise

                (site_dir / "xreview").chmod(0o555)
                try:
                    buf_fail = io.StringIO()
                    with (
                        patch.object(rb_mod, "urlopen", side_effect=_fake_urlopen),
                        patch.object(Path, "write_bytes", _dac_aware_write_bytes),
                        patch("sys.stdout", buf_fail),
                    ):
                        rb_mod.main(["--force", "--server", "http://127.0.0.1:8765"])
                    fail_out = json.loads(buf_fail.getvalue())
                    self.assertEqual(fail_out["status"], "skipped")
                    self.assertEqual(
                        fail_out["reason"],
                        "installation unavailable, read-only, or busy; continue with the installed skill",
                    )
                    self.assertEqual(len(probe_denied_paths), 1)
                    self.assertIn(".xreview-write-probe.", probe_denied_paths[0])
                    self.assertEqual((site_dir / "SKILL.md").read_text(encoding="utf-8"), v1_skill_md)
                finally:
                    (site_dir / "xreview").chmod(0o755)

                # 2. Simulate a hard SIGKILL crash mid-swap (SKILL.md already V2, xreview/cli.py still V1, journal present):
                v2_bundle = harness.client().get_skill_bundle(include_files=True)
                (site_dir / ".xreview-update-journal.json").write_text(
                    json.dumps(
                        {
                            "old_manifest": v1_manifest,
                            "target_manifest": {
                                "skill_hash": v2_bundle["skill_hash"],
                                "files": v2_bundle["files"],
                            },
                        }
                    ),
                    encoding="utf-8",
                )
                (site_dir / "SKILL.md").write_text(v2_skill_md, encoding="utf-8")

                buf_rec = io.StringIO()
                with patch.object(rb_mod, "urlopen", side_effect=_fake_urlopen), patch("sys.stdout", buf_rec):
                    rb_mod.main(["--force", "--server", "http://127.0.0.1:8765"])
                rec_res = json.loads(buf_rec.getvalue())
                self.assertEqual(rec_res["status"], "updated")
                self.assertEqual(rec_res["old"], v1_manifest["skill_hash"])
                self.assertEqual(rec_res["skill_hash"], v2_bundle["skill_hash"])
                self.assertFalse((site_dir / ".xreview-update-journal.json").exists())
                self.assertIn("# v2-cli", (site_dir / "xreview" / "cli.py").read_text(encoding="utf-8"))
            finally:
                (site_dir / "xreview").chmod(0o755)
                harness.close()

    def test_incomplete_server_bundle_and_mid_download_disable_and_mid_sync_version_race(self) -> None:
        with tempfile.TemporaryDirectory() as tmp_str:
            tmp = Path(tmp_str)
            srv_skill_root = tmp / "srv-inc"
            srv_skill_root.mkdir()
            for rel in (
                "SKILL.md",
                "SKILL.ru.md",
                "scripts/update.py",
                "bin/xreview",
                "xreview/__init__.py",
                "xreview/cli.py",
                "xreview/client.py",
                "xreview/store.py",
                "xreview/server.py",
                "xreview/ui.py",
            ):
                dst = srv_skill_root / rel
                dst.parent.mkdir(parents=True, exist_ok=True)
                shutil.copy2(REPO_ROOT / rel, dst)

            site_dir = tmp / "site-inc-install"
            site_dir.mkdir()
            (site_dir / "scripts").mkdir()
            shutil.copy2(REPO_ROOT / "scripts" / "update.py", site_dir / "scripts" / "update.py")

            harness = SwappableServerHarness(tmp / "inc.db", version="1" * 40)
            harness.app = type(harness.app)(harness.store, version="1" * 40, skill_root=srv_skill_root)
            try:
                spec = importlib.util.spec_from_file_location(
                    "inc_update_mod",
                    site_dir / "scripts" / "update.py",
                )
                assert spec is not None and spec.loader is not None
                inc_mod = importlib.util.module_from_spec(spec)
                spec.loader.exec_module(inc_mod)

                class _FakeResp(io.BytesIO):
                    def __init__(self, status: int, raw: bytes) -> None:
                        super().__init__(raw)
                        self.status = status

                    def __enter__(self) -> "_FakeResp":
                        return self

                    def __exit__(self, *exc_info: object) -> None:
                        self.close()

                on_fetch_hook: list[Any] = []

                def _fake_urlopen(req: object, timeout: float = 10.0) -> _FakeResp:
                    full_url = getattr(req, "full_url", "")
                    path_and_q = full_url.split("http://127.0.0.1:8765", 1)[1]
                    if "include_files=1" in path_and_q and on_fetch_hook:
                        on_fetch_hook[0]()
                    st, body = harness.transport("GET", path_and_q, {"Accept": "application/json"}, None, timeout)
                    return _FakeResp(st, body)

                # Bootstrap clean V1:
                buf1 = io.StringIO()
                with patch.object(inc_mod, "urlopen", side_effect=_fake_urlopen), patch("sys.stdout", buf1):
                    inc_mod.main(["--bootstrap-from-server", "--force", "--server", "http://127.0.0.1:8765"])
                self.assertEqual(json.loads(buf1.getvalue())["status"], "updated")

                # 1. Server missing `xreview/client.py` returns 503 and updater preserves working `xreview/client.py`!
                saved_client_py = (srv_skill_root / "xreview" / "client.py").read_bytes()
                (srv_skill_root / "xreview" / "client.py").unlink()
                harness.app = type(harness.app)(harness.store, version="2" * 40, skill_root=srv_skill_root)
                resp_503 = harness.app.dispatch("GET", "/api/skill?include_files=1", headers={})
                self.assertEqual(resp_503.status, 503)

                buf_inc = io.StringIO()
                with patch.object(inc_mod, "urlopen", side_effect=_fake_urlopen), patch("sys.stdout", buf_inc):
                    inc_mod.main(["--force", "--server", "http://127.0.0.1:8765"])
                self.assertEqual(json.loads(buf_inc.getvalue())["status"], "skipped")
                self.assertTrue((site_dir / "xreview" / "client.py").is_file())
                help_proc = subprocess.run(
                    [sys.executable, "-B", str(site_dir / "bin" / "xreview"), "--help"],
                    capture_output=True,
                    text=True,
                    check=False,
                )
                self.assertEqual(help_proc.returncode, 0)

                # Restore `client.py` and prepare V2:
                (srv_skill_root / "xreview" / "client.py").write_bytes(saved_client_py)
                v1_md = (site_dir / "SKILL.md").read_text(encoding="utf-8")
                (srv_skill_root / "SKILL.md").write_text(v1_md + "\n<!-- v2 -->\n", encoding="utf-8")
                harness.app = type(harness.app)(harness.store, version="2" * 40, skill_root=srv_skill_root)

                # 2. User runs `--disable` mid-download -> update aborts without replacing files!
                on_fetch_hook.append(
                    lambda: (site_dir / ".xreview-skill-config.json").write_text(
                        '{"auto_update": false}\n', encoding="utf-8"
                    )
                )
                buf_dis = io.StringIO()
                with patch.object(inc_mod, "urlopen", side_effect=_fake_urlopen), patch("sys.stdout", buf_dis):
                    inc_mod.main(["--force", "--server", "http://127.0.0.1:8765"])
                self.assertEqual(json.loads(buf_dis.getvalue())["status"], "disabled")
                self.assertEqual((site_dir / "SKILL.md").read_text(encoding="utf-8"), v1_md)
                on_fetch_hook.clear()
                (site_dir / ".xreview-skill-config.json").write_text(
                    '{"auto_update": true}\n', encoding="utf-8"
                )

                # 3. Server switches from V2 to V3 between `status` headers and `update.py` bundle fetch ->
                #    `skill_updated` reports actual V3 `skill_hash` and `server_version` ("3" * 40)!
                real_subproc_run = subprocess.run
                updater_str = str(site_dir / "scripts" / "update.py")

                def _upgrade_to_v3_and_run_updater(cmd: list[str], **kwargs: Any):
                    if updater_str not in cmd:
                        return real_subproc_run(cmd, **kwargs)
                    (srv_skill_root / "SKILL.md").write_text(v1_md + "\n<!-- v3 -->\n", encoding="utf-8")
                    harness.app = type(harness.app)(harness.store, version="3" * 40, skill_root=srv_skill_root)
                    argv_start = cmd.index(updater_str) + 1
                    sub_buf = io.StringIO()
                    with patch.object(inc_mod, "urlopen", side_effect=_fake_urlopen), patch("sys.stdout", sub_buf):
                        inc_mod.main(cmd[argv_start:])
                    return subprocess.CompletedProcess(cmd, 0, stdout=sub_buf.getvalue(), stderr="")

                cfg_dir = tmp / "v3-race-cfg"
                cfg_dir.mkdir()

                def _make_harness_client(base_url: str = "http://127.0.0.1:8765", token: str | None = None):
                    c = harness.client(token=token)
                    c.base_url = base_url.rstrip("/")
                    return c

                out_v3 = io.StringIO()
                with (
                    patch.dict(os.environ, {"XREVIEW_CONFIG_DIR": str(cfg_dir), "XREVIEW_STATE_DIR": str(cfg_dir / "state")}, clear=False),
                    patch.object(cli, "SKILL_REPO_ROOT", site_dir),
                    patch.object(cli, "ReviewClient", side_effect=_make_harness_client),
                    patch.object(cli.subprocess, "run", side_effect=_upgrade_to_v3_and_run_updater),
                    patch("sys.stdout", out_v3),
                ):
                    self.assertEqual(cli.main(["status", "--server", "http://127.0.0.1:8765"]), 0)
                doc_v3 = json.loads(out_v3.getvalue())
                v3_expected_hash = harness.app.skill_hash
                self.assertEqual(doc_v3["skill_updated"]["new"], v3_expected_hash)
                self.assertEqual(doc_v3["skill_updated"]["skill_hash"], v3_expected_hash)
                self.assertEqual(doc_v3["skill_updated"]["server_version"], "3" * 40)
            finally:
                harness.close()

    def test_mid_smoke_check_local_edit_and_disable_and_double_interrupt_preserve_files_and_clean_stage_dirs(
        self,
    ) -> None:
        with tempfile.TemporaryDirectory() as tmp_str:
            tmp = Path(tmp_str)
            srv_skill_root = tmp / "srv-race"
            srv_skill_root.mkdir()
            for rel in (
                "SKILL.md",
                "SKILL.ru.md",
                "scripts/update.py",
                "bin/xreview",
                "xreview/__init__.py",
                "xreview/cli.py",
                "xreview/client.py",
                "xreview/store.py",
                "xreview/server.py",
                "xreview/ui.py",
            ):
                dst = srv_skill_root / rel
                dst.parent.mkdir(parents=True, exist_ok=True)
                shutil.copy2(REPO_ROOT / rel, dst)

            site_dir = tmp / "site-race-install"
            site_dir.mkdir()
            (site_dir / "scripts").mkdir()
            shutil.copy2(REPO_ROOT / "scripts" / "update.py", site_dir / "scripts" / "update.py")

            harness = SwappableServerHarness(tmp / "race.db", version="1" * 40)
            harness.app = type(harness.app)(harness.store, version="1" * 40, skill_root=srv_skill_root)
            try:
                spec = importlib.util.spec_from_file_location(
                    "race_update_mod",
                    site_dir / "scripts" / "update.py",
                )
                assert spec is not None and spec.loader is not None
                race_mod = importlib.util.module_from_spec(spec)
                spec.loader.exec_module(race_mod)

                class _FakeResp(io.BytesIO):
                    def __init__(self, status: int, raw: bytes) -> None:
                        super().__init__(raw)
                        self.status = status

                    def __enter__(self) -> "_FakeResp":
                        return self

                    def __exit__(self, *exc_info: object) -> None:
                        self.close()

                def _fake_urlopen(req: object, timeout: float = 10.0) -> _FakeResp:
                    full_url = getattr(req, "full_url", "")
                    path_and_q = full_url.split("http://127.0.0.1:8765", 1)[1]
                    st, body = harness.transport("GET", path_and_q, {"Accept": "application/json"}, None, timeout)
                    return _FakeResp(st, body)

                orig_smoke = race_mod._smoke_check_staged_bundle

                # 1. During initial `--bootstrap-from-server`, user saves a local SKILL.md right inside `_smoke_check_staged_bundle`:
                def _edit_during_bootstrap_smoke(stage_dir: Path) -> None:
                    orig_smoke(stage_dir)
                    (site_dir / "SKILL.md").write_text("# Edited during bootstrap smoke\n", encoding="utf-8")

                buf_b_edit = io.StringIO()
                with (
                    patch.object(race_mod, "urlopen", side_effect=_fake_urlopen),
                    patch.object(race_mod, "_smoke_check_staged_bundle", side_effect=_edit_during_bootstrap_smoke),
                    patch("sys.stdout", buf_b_edit),
                ):
                    race_mod.main(["--bootstrap-from-server", "--force", "--server", "http://127.0.0.1:8765"])
                self.assertEqual(json.loads(buf_b_edit.getvalue())["status"], "skipped")
                self.assertEqual(
                    (site_dir / "SKILL.md").read_text(encoding="utf-8"),
                    "# Edited during bootstrap smoke\n",
                )
                (site_dir / "SKILL.md").unlink()

                # Clean bootstrap V1:
                buf_v1 = io.StringIO()
                with patch.object(race_mod, "urlopen", side_effect=_fake_urlopen), patch("sys.stdout", buf_v1):
                    race_mod.main(["--bootstrap-from-server", "--force", "--server", "http://127.0.0.1:8765"])
                self.assertEqual(json.loads(buf_v1.getvalue())["status"], "updated")
                v1_md = (site_dir / "SKILL.md").read_text(encoding="utf-8")
                v1_man = json.loads((site_dir / ".xreview-skill-manifest.json").read_text(encoding="utf-8"))

                # Prepare V2 on server:
                v2_md = v1_md + "\n<!-- v2-race -->\n"
                (srv_skill_root / "SKILL.md").write_text(v2_md, encoding="utf-8")
                harness.app = type(harness.app)(harness.store, version="2" * 40, skill_root=srv_skill_root)

                # 2. During normal update `_smoke_check_staged_bundle`, user edits SKILL.md -> preserved, not overwritten!
                def _edit_during_update_smoke(stage_dir: Path) -> None:
                    orig_smoke(stage_dir)
                    (site_dir / "SKILL.md").write_text(v1_md + "\n# User edit mid-smoke\n", encoding="utf-8")

                buf_u_edit = io.StringIO()
                with (
                    patch.object(race_mod, "urlopen", side_effect=_fake_urlopen),
                    patch.object(race_mod, "_smoke_check_staged_bundle", side_effect=_edit_during_update_smoke),
                    patch("sys.stdout", buf_u_edit),
                ):
                    race_mod.main(["--force", "--server", "http://127.0.0.1:8765"])
                self.assertEqual(json.loads(buf_u_edit.getvalue())["status"], "skipped")
                self.assertIn("# User edit mid-smoke", (site_dir / "SKILL.md").read_text(encoding="utf-8"))

                # Restore V1 SKILL.md and test `--disable` mid-smoke-check:
                (site_dir / "SKILL.md").write_text(v1_md, encoding="utf-8")

                def _disable_during_smoke(stage_dir: Path) -> None:
                    orig_smoke(stage_dir)
                    (site_dir / ".xreview-skill-config.json").write_text('{"auto_update": false}\n', encoding="utf-8")

                buf_u_dis = io.StringIO()
                with (
                    patch.object(race_mod, "urlopen", side_effect=_fake_urlopen),
                    patch.object(race_mod, "_smoke_check_staged_bundle", side_effect=_disable_during_smoke),
                    patch("sys.stdout", buf_u_dis),
                ):
                    race_mod.main(["--force", "--server", "http://127.0.0.1:8765"])
                self.assertEqual(json.loads(buf_u_dis.getvalue())["status"], "disabled")
                self.assertEqual((site_dir / "SKILL.md").read_text(encoding="utf-8"), v1_md)
                (site_dir / ".xreview-skill-config.json").write_text('{"auto_update": true}\n', encoding="utf-8")

                # 3. Leftover truncated temp journal (`.xreview-update-journal.json.tmp.99999`) + two leftover
                #    `.xreview-stage.*` dirs + two consecutive interrupted swaps preserve `old == v1_man["skill_hash"]`
                #    and clean up all stale `.xreview-stage.*` dirs!
                (site_dir / "..xreview-update-journal.json.tmp.99999").write_text("", encoding="utf-8")
                (site_dir / ".xreview-stage.11111").mkdir()
                (site_dir / ".xreview-stage.22222").mkdir()
                v2_bundle = harness.client().get_skill_bundle(include_files=True)
                (site_dir / ".xreview-update-journal.json").write_text(
                    json.dumps(
                        {
                            "old_manifest": v1_man,
                            "target_manifest": {
                                "skill_hash": v2_bundle["skill_hash"],
                                "files": v2_bundle["files"],
                            },
                        }
                    ),
                    encoding="utf-8",
                )
                (site_dir / "SKILL.md").write_text(v2_md, encoding="utf-8")

                # First recovery attempt ALSO edits SKILL.md mid-smoke -> aborts recovery preserving user's edit!
                def _edit_during_recovery_smoke(stage_dir: Path) -> None:
                    orig_smoke(stage_dir)
                    (site_dir / "SKILL.md").write_text("# Edited mid-recovery\n", encoding="utf-8")

                buf_rec_edit = io.StringIO()
                with (
                    patch.object(race_mod, "urlopen", side_effect=_fake_urlopen),
                    patch.object(race_mod, "_smoke_check_staged_bundle", side_effect=_edit_during_recovery_smoke),
                    patch("sys.stdout", buf_rec_edit),
                ):
                    race_mod.main(["--force", "--server", "http://127.0.0.1:8765"])
                self.assertEqual(json.loads(buf_rec_edit.getvalue())["status"], "skipped")
                self.assertEqual((site_dir / "SKILL.md").read_text(encoding="utf-8"), "# Edited mid-recovery\n")

                # Restore V2 SKILL.md (simulating interrupted state), simulate a second interrupted recovery rewriting journal,
                # then let recovery complete -> `old` is STILL `v1_man["skill_hash"]` and zero `.xreview-stage.*` dirs remain!
                (site_dir / "SKILL.md").write_text(v2_md, encoding="utf-8")
                real_json_dumps = race_mod.json.dumps
                crash_on_manifest = [True]

                def _crash_before_final_manifest(obj: Any, **kw: Any) -> str:
                    if crash_on_manifest[0] and isinstance(obj, dict) and "server" in obj and "skill_hash" in obj:
                        crash_on_manifest[0] = False
                        raise SystemExit("simulated SIGKILL after journal rewrite during recovery #1")
                    return real_json_dumps(obj, **kw)

                with (
                    patch.object(race_mod, "urlopen", side_effect=_fake_urlopen),
                    patch.object(race_mod.json, "dumps", side_effect=_crash_before_final_manifest),
                ):
                    with self.assertRaises(SystemExit):
                        race_mod.main(["--force", "--server", "http://127.0.0.1:8765"])
                # Even if rollback didn't run (or simulating SIGKILL leaving rewritten journal on disk), verify rewritten journal:
                (site_dir / ".xreview-update-journal.json").write_text(
                    json.dumps(
                        {
                            "old_manifest": {"skill_hash": v1_man["skill_hash"], "files": v1_man["files"]},
                            "target_manifest": {"skill_hash": v2_bundle["skill_hash"], "files": v2_bundle["files"]},
                        }
                    ),
                    encoding="utf-8",
                )
                (site_dir / "SKILL.md").write_text(v2_md, encoding="utf-8")
                # Now interrupt inside file swap (after `tmp_journal.replace(journal_path)`) without rollback:
                orig_unlink = Path.unlink
                crash_once = [True]

                def _sigkill_after_first_swap(self_p: Path, *a: Any, **k: Any) -> None:
                    if crash_once[0] and self_p.name == ".xreview-update-journal.json":
                        crash_once[0] = False
                        # Leave journal on disk as if SIGKILL struck right before journal.unlink() and before manifest replace!
                        (site_dir / ".xreview-skill-manifest.json").write_text(json.dumps(v1_man), encoding="utf-8")
                        return
                    orig_unlink(self_p, *a, **k)

                buf_mid = io.StringIO()
                with (
                    patch.object(race_mod, "urlopen", side_effect=_fake_urlopen),
                    patch.object(Path, "unlink", _sigkill_after_first_swap),
                    patch("sys.stdout", buf_mid),
                ):
                    race_mod.main(["--force", "--server", "http://127.0.0.1:8765"])
                rewritten_j = json.loads((site_dir / ".xreview-update-journal.json").read_text(encoding="utf-8"))
                self.assertEqual(rewritten_j["old_manifest"]["skill_hash"], v1_man["skill_hash"])

                buf_rec_done = io.StringIO()
                with patch.object(race_mod, "urlopen", side_effect=_fake_urlopen), patch("sys.stdout", buf_rec_done):
                    race_mod.main(["--force", "--server", "http://127.0.0.1:8765"])
                rec_done = json.loads(buf_rec_done.getvalue())
                self.assertEqual(rec_done["status"], "updated")
                self.assertEqual(rec_done["old"], v1_man["skill_hash"])
                self.assertEqual(list(site_dir.glob(".xreview-stage.*")), [])
                self.assertEqual(list(site_dir.glob("..xreview-update-journal.json.tmp.*")), [])
            finally:
                harness.close()

    def test_updater_preserves_foreign_rb_and_stage_files_and_recovers_across_v1_v2_v3_and_failed_recovery_rollback(
        self,
    ) -> None:
        with tempfile.TemporaryDirectory() as tmp_str:
            tmp = Path(tmp_str).resolve()
            srv_skill_root = tmp / "srv-multi"
            srv_skill_root.mkdir()
            for rel in (
                "SKILL.md",
                "SKILL.ru.md",
                "scripts/update.py",
                "bin/xreview",
                "xreview/__init__.py",
                "xreview/cli.py",
                "xreview/client.py",
                "xreview/store.py",
                "xreview/server.py",
                "xreview/ui.py",
            ):
                dst = srv_skill_root / rel
                dst.parent.mkdir(parents=True, exist_ok=True)
                shutil.copy2(REPO_ROOT / rel, dst)

            site_dir = tmp / "site-multi-install"
            site_dir.mkdir()
            (site_dir / "scripts").mkdir()
            shutil.copy2(REPO_ROOT / "scripts" / "update.py", site_dir / "scripts" / "update.py")

            harness = SwappableServerHarness(tmp / "multi.db", version="1" * 40)
            harness.app = type(harness.app)(harness.store, version="1" * 40, skill_root=srv_skill_root)
            try:
                spec = importlib.util.spec_from_file_location(
                    "multi_update_mod",
                    site_dir / "scripts" / "update.py",
                )
                assert spec is not None and spec.loader is not None
                multi_mod = importlib.util.module_from_spec(spec)
                spec.loader.exec_module(multi_mod)

                class _FakeResp(io.BytesIO):
                    def __init__(self, status: int, raw: bytes) -> None:
                        super().__init__(raw)
                        self.status = status

                    def __enter__(self) -> "_FakeResp":
                        return self

                    def __exit__(self, *exc_info: object) -> None:
                        self.close()

                def _fake_urlopen(req: object, timeout: float = 10.0) -> _FakeResp:
                    full_url = getattr(req, "full_url", "")
                    path_and_q = full_url.split("http://127.0.0.1:8765", 1)[1]
                    st, body = harness.transport("GET", path_and_q, {"Accept": "application/json"}, None, timeout)
                    return _FakeResp(st, body)

                # Bootstrap V1:
                buf_b = io.StringIO()
                with patch.object(multi_mod, "urlopen", side_effect=_fake_urlopen), patch("sys.stdout", buf_b):
                    multi_mod.main(["--bootstrap-from-server", "--force", "--server", "http://127.0.0.1:8765"])
                self.assertEqual(json.loads(buf_b.getvalue())["status"], "updated")
                v1_man = json.loads((site_dir / ".xreview-skill-manifest.json").read_text(encoding="utf-8"))
                v1_md = (site_dir / "SKILL.md").read_text(encoding="utf-8")
                v1_cli = (site_dir / "xreview" / "cli.py").read_text(encoding="utf-8")

                # 1. Foreign user files (`xreview/.build.rb.swp`, `.local.rb.bak`, `.xreview-stage.backup/my-notes.md`,
                #    and `.xreview-stage.12345/my-notes.md`) MUST NOT be deleted on same-version check or `skipped`!
                foreign_1 = site_dir / "xreview" / ".build.rb.swp"
                foreign_2 = site_dir / ".local.rb.bak"
                foreign_3 = site_dir / ".xreview-stage.backup" / "my-notes.md"
                foreign_4 = site_dir / ".xreview-stage.12345" / "my-notes.md"
                foreign_3.parent.mkdir(parents=True, exist_ok=True)
                foreign_4.parent.mkdir(parents=True, exist_ok=True)
                for fp in (foreign_1, foreign_2, foreign_3, foreign_4):
                    fp.write_text("user-owned", encoding="utf-8")

                for add_keep in (False, True):
                    if add_keep:
                        (site_dir / "keep.txt").write_text("keep", encoding="utf-8")
                    buf_f = io.StringIO()
                    with patch.object(multi_mod, "urlopen", side_effect=_fake_urlopen), patch("sys.stdout", buf_f):
                        multi_mod.main(["--force", "--server", "http://127.0.0.1:8765"])
                    self.assertEqual(json.loads(buf_f.getvalue())["status"], "skipped")
                    for fp in (foreign_1, foreign_2, foreign_3, foreign_4):
                        self.assertTrue(fp.is_file(), f"foreign file deleted: {fp}")

                # Remove foreign files, leave genuine numeric-PID updater leftovers -> cleaned up on clean run!
                for fp in (foreign_1, foreign_2, site_dir / "keep.txt"):
                    fp.unlink()
                shutil.rmtree(foreign_3.parent)
                shutil.rmtree(foreign_4.parent)
                real_stage = site_dir / ".xreview-stage.54321"
                real_stage.mkdir()
                (real_stage / "SKILL.md").write_text(v1_md, encoding="utf-8")
                real_rb = site_dir / "xreview" / ".cli.py.rb.54321"
                real_rb.write_text(v1_cli, encoding="utf-8")
                real_probe = site_dir / ".xreview-write-probe.54321"
                real_probe.write_text("ok", encoding="utf-8")

                buf_clean = io.StringIO()
                with patch.object(multi_mod, "urlopen", side_effect=_fake_urlopen), patch("sys.stdout", buf_clean):
                    multi_mod.main(["--force", "--server", "http://127.0.0.1:8765"])
                self.assertEqual(json.loads(buf_clean.getvalue())["status"], "current")
                self.assertFalse(real_stage.exists())
                self.assertFalse(real_rb.exists())
                self.assertFalse(real_probe.exists())

                # 2. Multi-version double interruption:
                #    Start on V1 -> interrupt V2 install after replacing `xreview/cli.py` ->
                #    switch server to V3 -> interrupt recovery after replacing `SKILL.md` ->
                #    next `--force` recovers cleanly to V3 with `old == v1_man["skill_hash"]`!
                v2_cli = v1_cli + "\n# v2-cli-marker\n"
                (srv_skill_root / "xreview" / "cli.py").write_text(v2_cli, encoding="utf-8")
                harness.app = type(harness.app)(harness.store, version="2" * 40, skill_root=srv_skill_root)
                v2_bundle = harness.client().get_skill_bundle(include_files=True)

                # Simulate interrupted V1 -> V2 after `xreview/cli.py` swapped:
                (site_dir / ".xreview-update-journal.json").write_text(
                    json.dumps(
                        {
                            "old_manifest": v1_man,
                            "target_manifest": {"skill_hash": v2_bundle["skill_hash"], "files": v2_bundle["files"]},
                        }
                    ),
                    encoding="utf-8",
                )
                (site_dir / "xreview" / "cli.py").write_text(v2_cli, encoding="utf-8")

                # Switch server to V3 and simulate SIGKILL right after journal rewrite + `SKILL.md` swap (before `cli.py` swap!):
                v3_md = v1_md + "\n<!-- v3-md-marker -->\n"
                v3_cli = v1_cli + "\n# v3-cli-marker\n"
                (srv_skill_root / "SKILL.md").write_text(v3_md, encoding="utf-8")
                (srv_skill_root / "xreview" / "cli.py").write_text(v3_cli, encoding="utf-8")
                harness.app = type(harness.app)(harness.store, version="3" * 40, skill_root=srv_skill_root)

                orig_replace = Path.replace
                v3_bundle = harness.client().get_skill_bundle(include_files=True)
                captured_journal_bytes: list[bytes] = []

                def _capture_journal_and_abort(self_p: Path, target_p: Path) -> Path:
                    if target_p == (site_dir / "SKILL.ru.md") and ".xreview-stage." in str(self_p):
                        captured_journal_bytes.append((site_dir / ".xreview-update-journal.json").read_bytes())
                        raise OSError("simulated transient write failure on SKILL.ru.md")
                    return orig_replace(self_p, target_p)

                buf_int2 = io.StringIO()
                with (
                    patch.object(multi_mod, "urlopen", side_effect=_fake_urlopen),
                    patch.object(Path, "replace", _capture_journal_and_abort),
                    patch("sys.stdout", buf_int2),
                ):
                    multi_mod.main(["--force", "--server", "http://127.0.0.1:8765"])
                # Notice! Even on the Python exception path above (Scenario 4b: failed write during recovery!),
                # rollback restored pre-attempt state AND kept `.xreview-update-journal.json` so recovery is NOT stuck!
                self.assertTrue((site_dir / ".xreview-update-journal.json").is_file())
                self.assertEqual((site_dir / "xreview" / "cli.py").read_text(encoding="utf-8"), v2_cli)

                # Now ALSO test true SIGKILL state after 2nd interruption (`SKILL.md` = V3, `cli.py` = V2, rest = V1, journal = captured_journal_bytes[0]):
                self.assertEqual(len(captured_journal_bytes), 1)
                (site_dir / ".xreview-update-journal.json").write_bytes(captured_journal_bytes[0])
                (site_dir / "SKILL.md").write_text(v3_md, encoding="utf-8")

                # Next `--force` succeeds to V3 (and would fail if user edited a file by hand):
                buf_v3_ok = io.StringIO()
                with patch.object(multi_mod, "urlopen", side_effect=_fake_urlopen), patch("sys.stdout", buf_v3_ok):
                    multi_mod.main(["--force", "--server", "http://127.0.0.1:8765"])
                res_v3 = json.loads(buf_v3_ok.getvalue())
                self.assertEqual(res_v3["status"], "updated")
                self.assertEqual(res_v3["old"], v1_man["skill_hash"])
                self.assertEqual(res_v3["skill_hash"], v3_bundle["skill_hash"])
                self.assertEqual((site_dir / "SKILL.md").read_text(encoding="utf-8"), v3_md)
                self.assertEqual((site_dir / "xreview" / "cli.py").read_text(encoding="utf-8"), v3_cli)
                self.assertFalse((site_dir / ".xreview-update-journal.json").exists())
            finally:
                harness.close()

    def test_skill_docs_cover_autonomy_goal_spec_artifacts_pause_site_sync_and_fresh_request_retry_rule(
        self,
    ) -> None:
        en_text = (REPO_ROOT / "SKILL.md").read_text(encoding="utf-8")
        ru_text = (REPO_ROOT / "SKILL.ru.md").read_text(encoding="utf-8")

        for doc_name, text in (("SKILL.md", en_text), ("SKILL.ru.md", ru_text)):
            for token in (
                "goal_spec",
                "artifacts",
                "verified_artifact_keys",
                "--empty-artifacts",
                "sync-skill --bootstrap",
                "--bootstrap-from-server",
                "/api/skill?include_files=1",
                "/SKILL.md",
                "/SKILL.ru.md",
                "X-XReview-Skill-Hash",
                "operator_paused",
                '"paused"',
                "bin/xreview pause",
                "bin/xreview resume",
                "status --server",
                "--fresh-request",
                '"fresh_request": true',
                "complete_project",
            ):
                self.assertIn(token, text, f"{doc_name} missing required Stage 3 documentation token: {token!r}")

        # Author autonomy + one-shot --fresh-request retry warning + intermediate/final done & full-list rules in both languages:
        self.assertIn("autonomously", en_text.lower())
        self.assertIn("without `--fresh-request`", en_text.lower())
        self.assertIn("complete new list and order", en_text.lower())
        self.assertIn('leaves `"ready"` artifacts as `"ready"`', en_text)
        self.assertIn("never on a closed room", en_text.lower())

        self.assertIn("автономно", ru_text)
        self.assertIn("без `--fresh-request`", ru_text.lower())
        self.assertIn("полный новый список и порядок", ru_text.lower())
        self.assertIn('оставляет `"ready"` артефакты в статусе `"ready"`', ru_text)
        self.assertIn("никогда не отправляй `progress` в закрытую комнату", ru_text.lower())

        # Anti-premature-closure rules & sync-skill --bootstrap "skipped" guidance in both languages:
        self.assertIn('"status": "skipped"', en_text)
        self.assertIn("non-empty `summary`", en_text)
        self.assertIn("completed, tested change", en_text)
        self.assertIn("option a vs option b", en_text.lower())
        self.assertIn("--not-final-review", en_text)

        self.assertIn('"status": "skipped"', ru_text)
        self.assertIn("непустой `summary`", ru_text)
        self.assertIn("готовое и проверенное изменение", ru_text)
        self.assertIn("вариант а или вариант б", ru_text.lower())
        self.assertIn("--not-final-review", ru_text)

        # Mechanically execute the Project Mode `start` -> intermediate `done` (no verified_artifact_keys) -> `progress`
        # JSON examples directly from BOTH SKILL.md and SKILL.ru.md against a live server!
        import re

        for idx, (doc_name, text) in enumerate((("SKILL.md", en_text), ("SKILL.ru.md", ru_text))):
            json_blocks = [json.loads(m.group(1)) for m in re.finditer(r" *```json\n(.*?)\n *```", text, re.S)]
            start_proj_ex = next(b for b in json_blocks if "goal_spec" in b and "artifacts" in b)
            prog_art_ex = next(b for b in json_blocks if "expected_state_version" in b and "artifacts" in b)
            with tempfile.TemporaryDirectory() as ex_tmp_str:
                ex_tmp = Path(ex_tmp_str).resolve()
                ex_h = SwappableServerHarness(ex_tmp / f"ex_{idx}.db", version="1" * 40)
                try:
                    c = ex_h.client()
                    start_pf = ex_tmp / "start-project.json"
                    start_pf.write_text(json.dumps(start_proj_ex, ensure_ascii=False), encoding="utf-8")
                    start_out = io.StringIO()
                    with (
                        patch.dict(
                            os.environ,
                            {
                                "XREVIEW_SERVER": "http://127.0.0.1:8765",
                                "XREVIEW_CONFIG_DIR": str(ex_tmp / "cfg"),
                                "XREVIEW_STATE_DIR": str(ex_tmp / "state"),
                            },
                            clear=False,
                        ),
                        patch("xreview.cli.ReviewClient", side_effect=lambda *a, **kw: ex_h.client()),
                        patch("sys.stdout", start_out),
                    ):
                        self.assertEqual(cli.main(["start", "--payload-file", str(start_pf)]), 0, doc_name)
                    created = json.loads(start_out.getvalue())
                    pid = created["project_id"]
                    r1_id = created["active_room"]["room_id"]
                    # Reviewer closes Session #1 with intermediate `done` WITHOUT `verified_artifact_keys`:
                    done_pf = ex_tmp / "reviewer-done.json"
                    done_pf.write_text(
                        json.dumps(
                            {
                                "room": f"http://127.0.0.1:8765/r/{r1_id}",
                                "role": "reviewer",
                                "action": "done",
                                "expected_seq": 1,
                                "seen_operator_msg_id": 0,
                                "summary": "Approved Stage 1.",
                                "next": "Proceed to Stage 2.",
                            }
                        ),
                        encoding="utf-8",
                    )
                    with (
                        patch.dict(
                            os.environ,
                            {
                                "XREVIEW_SERVER": "http://127.0.0.1:8765",
                                "XREVIEW_CONFIG_DIR": str(ex_tmp / "cfg"),
                                "XREVIEW_STATE_DIR": str(ex_tmp / "state"),
                            },
                            clear=False,
                        ),
                        patch("xreview.cli.ReviewClient", side_effect=lambda *a, **kw: ex_h.client()),
                        patch("sys.stdout", io.StringIO()),
                    ):
                        self.assertEqual(cli.main(["send", "--payload-file", str(done_pf)]), 0, doc_name)
                    # Now run the documented `progress` artifact update payload verbatim via `cli.main`:
                    prog_payload = dict(prog_art_ex, project=f"http://127.0.0.1:8765/p/{pid}")
                    prog_pf = ex_tmp / "prog-artifacts.json"
                    prog_pf.write_text(json.dumps(prog_payload, ensure_ascii=False), encoding="utf-8")
                    prog_out = io.StringIO()
                    with (
                        patch.dict(
                            os.environ,
                            {
                                "XREVIEW_SERVER": "http://127.0.0.1:8765",
                                "XREVIEW_CONFIG_DIR": str(ex_tmp / "cfg"),
                                "XREVIEW_STATE_DIR": str(ex_tmp / "state"),
                            },
                            clear=False,
                        ),
                        patch("xreview.cli.ReviewClient", side_effect=lambda *a, **kw: ex_h.client()),
                        patch("sys.stdout", prog_out),
                    ):
                        self.assertEqual(cli.main(["progress", "--payload-file", str(prog_pf)]), 0, doc_name)
                    updated_res = json.loads(prog_out.getvalue())
                    arts_by_key = {a["key"]: a for a in updated_res["project"]["artifacts"]}
                    self.assertEqual(len(arts_by_key), 2, doc_name)
                    self.assertEqual(arts_by_key["goal-and-plan"]["status"], "ready", doc_name)
                    self.assertTrue(arts_by_key["goal-and-plan"]["has_content"], doc_name)
                    self.assertEqual(arts_by_key["sqlite-store"]["status"], "ready", doc_name)

                    # Also verify the documented `final_review: true -> return -> progress(final_review: false) -> intermediate done -> developing` transition:
                    env_patch = patch.dict(
                        os.environ,
                        {
                            "XREVIEW_SERVER": "http://127.0.0.1:8765",
                            "XREVIEW_CONFIG_DIR": str(ex_tmp / "cfg"),
                            "XREVIEW_STATE_DIR": str(ex_tmp / "state"),
                        },
                        clear=False,
                    )
                    r2_pf = ex_tmp / "start-final.json"
                    r2_pf.write_text(
                        json.dumps(
                            {
                                "project": f"http://127.0.0.1:8765/p/{pid}",
                                "expected_state_version": 3,
                                "done_items": ["Stage 1", "Stage 2"],
                                "remaining_items": [],
                                "final_review": True,
                                "fresh_request": True,
                                "summary": "Ready for final check.",
                                "next": "Approve project.",
                            }
                        ),
                        encoding="utf-8",
                    )
                    r2_out = io.StringIO()
                    with env_patch, patch("xreview.cli.ReviewClient", side_effect=lambda *a, **kw: ex_h.client()), patch("sys.stdout", r2_out):
                        self.assertEqual(cli.main(["start", "--payload-file", str(r2_pf)]), 0)
                    r2_id = json.loads(r2_out.getvalue())["active_room"]["room_id"]
                    c.send_project_operator_message(pid, text="Добавьте реальную правку PR и автотест", request_id=f"op-{idx}")
                    c.send_turn(
                        room_id=r2_id,
                        actor="reviewer",
                        client_name="Codex",
                        action="return",
                        expected_turn_seq=1,
                        seen_operator_msg_id=1,
                        summary_primary="User expanded goal to PR implementation.",
                        summary_next="Rebuild roadmap with final_review=false.",
                        request_id=f"ret-{idx}",
                    )
                    replan_pf = ex_tmp / "replan.json"
                    replan_pf.write_text(
                        json.dumps(
                            {
                                "room": f"http://127.0.0.1:8765/r/{r2_id}",
                                "role": "author",
                                "expected_seq": 2,
                                "expected_state_version": 4,
                                "subtask": "Rebuilding plan for PR implementation",
                                "goal": "Implement and verify PR simplification.",
                                "remaining_items": ["Implement PR fix and tests"],
                                "final_review": False,
                                "artifacts": [
                                    *prog_art_ex["artifacts"],
                                    {
                                        "key": "pr-fix",
                                        "title": "PR Implementation",
                                        "status": "planned",
                                        "summary": "Code change and unit tests.",
                                    },
                                ],
                            }
                        ),
                        encoding="utf-8",
                    )
                    with env_patch, patch("xreview.cli.ReviewClient", side_effect=lambda *a, **kw: ex_h.client()), patch("sys.stdout", io.StringIO()):
                        self.assertEqual(cli.main(["progress", "--payload-file", str(replan_pf)]), 0)
                    c.send_turn(
                        room_id=r2_id,
                        actor="developer",
                        client_name="Antigravity",
                        action="review",
                        expected_turn_seq=2,
                        seen_operator_msg_id=1,
                        summary_primary="Updated goal, roadmap, and artifacts with final_review=false.",
                        summary_next="Confirm revised plan.",
                        request_id=f"rev-{idx}",
                    )
                    done_inter = c.send_turn(
                        room_id=r2_id,
                        actor="reviewer",
                        client_name="Codex",
                        action="done",
                        expected_turn_seq=3,
                        seen_operator_msg_id=1,
                        summary_primary="Aligned revised plan.",
                        summary_next="Implement PR fix.",
                        request_id=f"done2-{idx}",
                    )
                    self.assertEqual(done_inter["project"]["phase"], "developing")
                    self.assertEqual(done_inter["project"]["remaining_items"], ["Implement PR fix and tests"])
                finally:
                    ex_h.close()

        # Execute the documented empty-folder non-Git bootstrap flow (`contents["scripts/update.py"]` -> `--bootstrap-from-server` -> `bin/xreview --help`):
        with tempfile.TemporaryDirectory() as tmp_str:
            tmp = Path(tmp_str).resolve()
            harness = SwappableServerHarness(tmp / "boot.db", version="1" * 40)
            try:
                bundle_json = harness.client().get_skill_bundle(include_files=True)
                target_skill_dir = tmp / "fresh-standalone-skill"
                (target_skill_dir / "scripts").mkdir(parents=True, exist_ok=True)
                (target_skill_dir / "scripts" / "update.py").write_text(
                    bundle_json["contents"]["scripts/update.py"],
                    encoding="utf-8",
                )
                spec = importlib.util.spec_from_file_location(
                    "doc_boot_update_mod",
                    target_skill_dir / "scripts" / "update.py",
                )
                assert spec is not None and spec.loader is not None
                boot_mod = importlib.util.module_from_spec(spec)
                spec.loader.exec_module(boot_mod)

                class _FakeResp(io.BytesIO):
                    def __init__(self, status: int, raw: bytes) -> None:
                        super().__init__(raw)
                        self.status = status

                    def __enter__(self) -> "_FakeResp":
                        return self

                    def __exit__(self, *exc_info: object) -> None:
                        self.close()

                def _fake_urlopen(req: object, timeout: float = 10.0) -> _FakeResp:
                    full_url = getattr(req, "full_url", "")
                    path_and_q = full_url.split("http://127.0.0.1:8765", 1)[1]
                    st, body = harness.transport("GET", path_and_q, {"Accept": "application/json"}, None, timeout)
                    return _FakeResp(st, body)

                boot_buf = io.StringIO()
                with (
                    patch.object(boot_mod, "urlopen", side_effect=_fake_urlopen),
                    patch("sys.stdout", boot_buf),
                ):
                    boot_mod.main(["--bootstrap-from-server", "--server", "http://127.0.0.1:8765"])
                self.assertEqual(json.loads(boot_buf.getvalue())["status"], "updated")
                help_proc = subprocess.run(
                    [str(target_skill_dir / "bin" / "xreview"), "--help"],
                    capture_output=True,
                    text=True,
                    check=False,
                )
                self.assertEqual(help_proc.returncode, 0, help_proc.stderr)
                self.assertIn("sync-skill", help_proc.stdout)
            finally:
                harness.close()

        # Verify every CLI subcommand documented in SKILL*.md exists and accepts its documented flags:
        expected_flags_by_subcmd = {
            "start": ("--payload-file", "--goal-spec", "--artifacts-file", "--empty-artifacts", "--fresh-request"),
            "progress": ("--payload-file", "--goal-spec", "--artifacts-file", "--empty-artifacts", "--expected-state-version", "--not-final-review"),
            "send": ("--payload-file", "--verify-artifact", "--fresh-request", "--expected-state-version", "--not-final-review"),
            "status": ("--server", "--payload-file"),
            "pause": ("--reason", "--payload-file"),
            "resume": ("--payload-file",),
            "sync-skill": ("--bootstrap", "--payload-file"),
            "listen": ("--room", "--room-id", "--role", "--no-claim", "--after-timeout-id"),
            "join": ("--client", "--role", "--no-claim", "--listen"),
        }
        for subcmd, req_flags in expected_flags_by_subcmd.items():
            help_buf = io.StringIO()
            with patch("sys.stdout", help_buf):
                with self.assertRaises(SystemExit) as ex:
                    cli.main([subcmd, "--help"])
            self.assertEqual(ex.exception.code, 0, subcmd)
            help_out = help_buf.getvalue()
            for fl in req_flags:
                self.assertIn(fl, help_out, f"CLI '{subcmd} --help' missing documented flag {fl!r}")

    def test_replan_during_final_review_updates_goal_spec_and_preserves_all_four_artifact_statuses(
        self,
    ) -> None:
        with tempfile.TemporaryDirectory() as tmp_str:
            tmp = Path(tmp_str).resolve()
            harness = SwappableServerHarness(tmp / "replan4.db", version="1" * 40)
            try:
                c = harness.client()
                created_proj = c.create_project(
                    title="Four-status replan check",
                    goal="Deliver initial two modules.",
                    goal_spec="Outcome: M1 and M2 tested.",
                    done_items=[],
                    remaining_items=["Stage 1", "Stage 2"],
                    artifacts=[
                        {"key": "m1", "title": "Module 1", "status": "ready", "summary": "Done M1"},
                        {"key": "m2", "title": "Module 2", "status": "ready", "summary": "Done M2"},
                        {"key": "m3", "title": "Module 3", "status": "in_progress", "summary": "WIP M3"},
                    ],
                    developer_client="Antigravity",
                    initial_turn={
                        "summary_primary": "Initial plan.",
                        "summary_next": "Verify M1 and plan.",
                    },
                    request_id="mk-p4",
                )
                pid = created_proj["project_id"]
                r1_id = created_proj["active_room_id"]
                # Reviewer selectively verifies only `m1` on Session #1 close (`m2` stays `ready`, `m3` stays `in_progress`):
                c.send_turn(
                    room_id=r1_id,
                    actor="reviewer",
                    client_name="Codex",
                    action="done",
                    expected_turn_seq=1,
                    seen_operator_msg_id=0,
                    expected_state_version=1,
                    verified_artifact_keys=["m1"],
                    summary_primary="Verified m1.",
                    summary_next="Finish m3.",
                    request_id="r1-done",
                )
                # Author finishes m3 (`ready`, preserving `m1` as `verified` and `m2` as `ready`) and opens Final Review #2:
                c.update_project_progress(
                    project_id=pid,
                    actor="developer",
                    client_name="Antigravity",
                    expected_state_version=2,
                    artifacts=[
                        {"key": "m1", "title": "Module 1", "status": "verified", "summary": "Done M1"},
                        {"key": "m2", "title": "Module 2", "status": "ready", "summary": "Done M2"},
                        {"key": "m3", "title": "Module 3", "status": "ready", "summary": "Done M3"},
                    ],
                )
                r2 = c.start_project_review(
                    project_id=pid,
                    client_name="Antigravity",
                    expected_state_version=3,
                    done_items=["Stage 1", "Stage 2"],
                    remaining_items=[],
                    final_review=True,
                    summary_primary="All 3 modules ready.",
                    summary_next="Final check.",
                    request_id="r2-open",
                )
                r2_id = r2["room"]["room_id"]
                c.send_project_operator_message(pid, text="Expand M3 and add M4 benchmark", request_id="op-m4")
                c.send_turn(
                    room_id=r2_id,
                    actor="reviewer",
                    client_name="Codex",
                    action="return",
                    expected_turn_seq=1,
                    seen_operator_msg_id=1,
                    summary_primary="Operator added M4 and expanded M3.",
                    summary_next="Replan with final_review=false.",
                    request_id="r2-ret",
                )
                replan_pf = tmp / "replan4.json"
                replan_pf.write_text(
                    json.dumps(
                        {
                            "room": f"http://127.0.0.1:8765/r/{r2_id}",
                            "role": "author",
                            "expected_seq": 2,
                            "expected_state_version": 4,
                            "subtask": "Replanning goal_spec and 4 artifact statuses",
                            "goal": "Deliver M1-M4 with benchmark.",
                            "goal_spec": "Outcome: M1-M4 tested and benchmarked.",
                            "remaining_items": ["Expand M3 and add M4"],
                            "final_review": False,
                            "artifacts": [
                                {"key": "m1", "title": "Module 1", "status": "verified", "summary": "Done M1"},
                                {"key": "m2", "title": "Module 2", "status": "ready", "summary": "Done M2"},
                                {"key": "m3", "title": "Module 3", "status": "in_progress", "summary": "Reworking M3"},
                                {"key": "m4", "title": "Module 4", "status": "planned", "summary": "Planned M4"},
                            ],
                        }
                    ),
                    encoding="utf-8",
                )
                with (
                    patch.dict(
                        os.environ,
                        {
                            "XREVIEW_SERVER": "http://127.0.0.1:8765",
                            "XREVIEW_CONFIG_DIR": str(tmp / "cfg"),
                            "XREVIEW_STATE_DIR": str(tmp / "state"),
                        },
                        clear=False,
                    ),
                    patch("xreview.cli.ReviewClient", side_effect=lambda *a, **kw: harness.client()),
                    patch("sys.stdout", io.StringIO()),
                ):
                    self.assertEqual(cli.main(["progress", "--payload-file", str(replan_pf)]), 0)
                c.send_turn(
                    room_id=r2_id,
                    actor="developer",
                    client_name="Antigravity",
                    action="review",
                    expected_turn_seq=2,
                    seen_operator_msg_id=1,
                    summary_primary="Replanned goal_spec and 4 artifacts.",
                    summary_next="Confirm revised plan.",
                    request_id="r2-rev",
                )
                closed = c.send_turn(
                    room_id=r2_id,
                    actor="reviewer",
                    client_name="Codex",
                    action="done",
                    expected_turn_seq=3,
                    seen_operator_msg_id=1,
                    summary_primary="Plan aligned.",
                    summary_next="Proceed with M3/M4.",
                    request_id="r2-done",
                )
                proj = closed["project"]
                self.assertEqual(proj["phase"], "developing")
                self.assertEqual(proj["goal_spec"], "Outcome: M1-M4 tested and benchmarked.")
                statuses = {a["key"]: a["status"] for a in proj["artifacts"]}
                self.assertEqual(
                    statuses,
                    {"m1": "verified", "m2": "ready", "m3": "in_progress", "m4": "planned"},
                )
            finally:
                harness.close()

    def test_standalone_room_rejects_project_fields_and_developing_project_supports_start_ask_operator(
        self,
    ) -> None:
        from xreview.client import RemoteAPIError

        with tempfile.TemporaryDirectory() as tmp_str:
            tmp = Path(tmp_str).resolve()
            harness = SwappableServerHarness(tmp / "standalone_and_pause.db", version="1" * 40)
            try:
                c = harness.client()
                # 1. Standalone `/r/<id>` rejects project map/artifact fields on `progress` (author turn)
                #    and `send` (reviewer turn with expected_state_version) specifically with the standalone-room 400 error:
                st_author = c.create_room(
                    title="Standalone framing check",
                    developer_client="Antigravity",
                    subtask="Initial framing",
                    request_id="st-create-dev",
                )
                with self.assertRaises(RemoteAPIError) as e_prog:
                    c.update_progress(
                        room_id=st_author["room_id"],
                        actor="developer",
                        client_name="Antigravity",
                        expected_turn_seq=0,
                        expected_state_version=1,
                        subtask="Framing",
                        goal_spec="Not allowed on standalone room",
                    )
                self.assertEqual(e_prog.exception.status, 400)
                self.assertIn(
                    "project map and artifact fields can only be updated on a project review room",
                    str(e_prog.exception),
                )

                standalone = c.create_room(
                    title="Standalone PR check",
                    developer_client="Antigravity",
                    subtask="Checking diff",
                    initial_turn={
                        "summary_primary": "Initial PR review request.",
                        "summary_next": "Inspect SQLite lock handling.",
                    },
                    request_id="st-create",
                )
                st_id = standalone["room_id"]
                with self.assertRaises(RemoteAPIError) as e_send:
                    c.send_turn(
                        room_id=st_id,
                        actor="reviewer",
                        client_name="Codex",
                        action="done",
                        expected_turn_seq=1,
                        seen_operator_msg_id=0,
                        expected_state_version=1,
                        verified_artifact_keys=["anything"],
                        summary_primary="Done.",
                        summary_next="None.",
                        request_id="st-bad-verify",
                    )
                self.assertEqual(e_send.exception.status, 400)
                self.assertIn(
                    "project map and artifact fields can only be updated on a project review room",
                    str(e_send.exception),
                )

                # 2. Between project reviews (`phase == "developing"`), `start` with `"action": "ask_operator"`
                #    opens a linked session directly in `operator_dev` pause and resumes via `send` (`action: "review"`):
                created_p = c.create_project(
                    title="Pause between reviews check",
                    goal="Ship feature cleanly.",
                    done_items=[],
                    remaining_items=["Stage 1", "Stage 2"],
                    developer_client="Antigravity",
                    initial_turn={
                        "summary_primary": "Plan.",
                        "summary_next": "Approve Stage 1.",
                    },
                    request_id="p-ask-1",
                )
                pid = created_p["project_id"]
                r1_id = created_p["active_room_id"]
                c.send_turn(
                    room_id=r1_id,
                    actor="reviewer",
                    client_name="Codex",
                    action="done",
                    expected_turn_seq=1,
                    seen_operator_msg_id=0,
                    summary_primary="Stage 1 aligned.",
                    summary_next="Develop Stage 2.",
                    request_id="p-ask-r1-done",
                )

                env_patch = patch.dict(
                    os.environ,
                    {
                        "XREVIEW_SERVER": "http://127.0.0.1:8765",
                        "XREVIEW_CONFIG_DIR": str(tmp / "cfg"),
                        "XREVIEW_STATE_DIR": str(tmp / "state"),
                    },
                    clear=False,
                )
                ask_pf = tmp / "start-ask-op.json"
                ask_pf.write_text(
                    json.dumps(
                        {
                            "project": f"http://127.0.0.1:8765/p/{pid}",
                            "action": "ask_operator",
                            "expected_state_version": 2,
                            "done_items": ["Stage 1"],
                            "remaining_items": ["Stage 2"],
                            "summary": "Need product decision on retention TTL.",
                            "next": "Answer in author chat to resume.",
                        }
                    ),
                    encoding="utf-8",
                )
                ask_out = io.StringIO()
                with env_patch, patch("xreview.cli.ReviewClient", side_effect=lambda *a, **kw: harness.client()), patch("sys.stdout", ask_out):
                    self.assertEqual(cli.main(["start", "--payload-file", str(ask_pf)]), 0)
                opened_ask = json.loads(ask_out.getvalue())
                self.assertEqual(opened_ask["active_room"]["ball"], "operator_dev")
                r2_id = opened_ask["active_room"]["room_id"]

                resume_pf = tmp / "resume-from-ask.json"
                resume_pf.write_text(
                    json.dumps(
                        {
                            "room": f"http://127.0.0.1:8765/r/{r2_id}",
                            "role": "author",
                            "action": "review",
                            "expected_seq": 1,
                            "seen_operator_msg_id": 0,
                            "summary": "User chose 30-day retention; implemented Stage 2.",
                            "next": "Review Stage 2 implementation.",
                        }
                    ),
                    encoding="utf-8",
                )
                res_out = io.StringIO()
                with env_patch, patch("xreview.cli.ReviewClient", side_effect=lambda *a, **kw: harness.client()), patch("sys.stdout", res_out):
                    self.assertEqual(cli.main(["send", "--payload-file", str(resume_pf)]), 0)
                resumed = json.loads(res_out.getvalue())
                self.assertEqual(resumed["room"]["ball"], "reviewer")
                self.assertEqual(resumed["room"]["turn_count"], 2)
            finally:
                harness.close()

    def test_skill_docs_cover_outcome_roadmap_and_execute_documented_roadmap_examples(
        self,
    ) -> None:
        """Stage 3: SKILL.md & SKILL.ru.md document outcomes+steps, flat-list migration, CLI flags, and runnable JSON payloads."""
        import re

        en_text = (REPO_ROOT / "SKILL.md").read_text(encoding="utf-8")
        ru_text = (REPO_ROOT / "SKILL.ru.md").read_text(encoding="utf-8")

        for doc_name, text in (("SKILL.md", en_text), ("SKILL.ru.md", ru_text)):
            for token in (
                "project_roadmap",
                "outcomes",
                "steps",
                "step_updates",
                "--roadmap-file",
                "--empty-roadmap",
                "--step-status",
                "--step-done",
                "--step-defer",
                "structured_plan_active",
                "awaiting_artifact",
                '"sketch"',
                "evidence",
                "defer_reason",
                "depends_on",
                "requires_artifacts",
                "produces_artifacts",
                "`start`, `progress`, `send`",
            ):
                self.assertIn(token, text, f"{doc_name} missing roadmap documentation token: {token!r}")

        self.assertIn("1-to-1", en_text)
        self.assertIn("1-к-1", ru_text)
        self.assertIn("400 bad_request", en_text)
        self.assertIn("400 bad_request", ru_text)
        self.assertIn("409 artifact_in_use_by_steps", en_text)
        self.assertIn("409 artifact_in_use_by_steps", ru_text)
        self.assertIn("including on deferred steps", en_text)
        self.assertIn("в том числе у отложенных шагов", ru_text)

        # Verify CLI --help exposes all documented roadmap and progress-idempotency flags:
        for subcmd in ("start", "progress", "send"):
            help_buf = io.StringIO()
            with patch("sys.stdout", help_buf):
                with self.assertRaises(SystemExit) as ex:
                    cli.main([subcmd, "--help"])
            self.assertEqual(ex.exception.code, 0, subcmd)
            help_out = help_buf.getvalue()
            for fl in ("--roadmap-file", "--empty-roadmap", "--step-status", "--step-done", "--step-defer", "--fresh-request"):
                self.assertIn(fl, help_out, f"CLI '{subcmd} --help' missing roadmap flag {fl!r}")
            if subcmd == "progress":
                self.assertIn("--request-id", help_out)

        # Mechanically execute the documented structured roadmap initialization + incremental `step_updates` JSON payloads
        # from BOTH SKILL.md and SKILL.ru.md against a real server, substituting ONLY the `project` URL!
        for idx, (doc_name, text) in enumerate((("SKILL.md", en_text), ("SKILL.ru.md", ru_text))):
            json_blocks = [json.loads(m.group(1)) for m in re.finditer(r" *```json\n(.*?)\n *```", text, re.S)]
            start_proj_ex = next(b for b in json_blocks if "goal_spec" in b and "artifacts" in b)
            prog_art_ex = next(b for b in json_blocks if "expected_state_version" in b and "artifacts" in b)
            roadmap_init_ex = next(b for b in json_blocks if "outcomes" in b and "steps" in b)
            step_upd_ex = next(b for b in json_blocks if "step_updates" in b)

            with tempfile.TemporaryDirectory() as tmp_str:
                tmp = Path(tmp_str).resolve()
                harness = SwappableServerHarness(tmp / f"roadmap_doc_{idx}.db", version="1" * 40)
                try:
                    env_patch = patch.dict(
                        os.environ,
                        {
                            "XREVIEW_SERVER": "http://127.0.0.1:8765",
                            "XREVIEW_CONFIG_DIR": str(tmp / "cfg"),
                            "XREVIEW_STATE_DIR": str(tmp / "state"),
                        },
                        clear=False,
                    )
                    start_pf = tmp / "start-project.json"
                    start_pf.write_text(json.dumps(start_proj_ex, ensure_ascii=False), encoding="utf-8")
                    start_out = io.StringIO()
                    with env_patch, patch("xreview.cli.ReviewClient", side_effect=lambda *a, **kw: harness.client()), patch("sys.stdout", start_out):
                        self.assertEqual(cli.main(["start", "--payload-file", str(start_pf)]), 0, doc_name)
                    created = json.loads(start_out.getvalue())
                    pid = created["project_id"]
                    r1_id = created["active_room"]["room_id"]

                    harness.client().send_turn(
                        room_id=r1_id,
                        actor="reviewer",
                        client_name="Codex",
                        action="done",
                        expected_turn_seq=1,
                        seen_operator_msg_id=0,
                        summary_primary="Stage 1 aligned.",
                        summary_next="Proceed to structured roadmap.",
                        request_id=f"rm-r1-done-{idx}",
                    )

                    # Execute the three documented `progress` payloads in sequence, substituting ONLY `project` URL:
                    art_pf = tmp / "prog-art.json"
                    art_pf.write_text(
                        json.dumps(dict(prog_art_ex, project=f"http://127.0.0.1:8765/p/{pid}"), ensure_ascii=False),
                        encoding="utf-8",
                    )
                    with env_patch, patch("xreview.cli.ReviewClient", side_effect=lambda *a, **kw: harness.client()), patch("sys.stdout", io.StringIO()):
                        self.assertEqual(cli.main(["progress", "--payload-file", str(art_pf)]), 0, doc_name)

                    rm_payload = dict(roadmap_init_ex, project=f"http://127.0.0.1:8765/p/{pid}")
                    rm_pf = tmp / "prog-rm.json"
                    rm_pf.write_text(json.dumps(rm_payload, ensure_ascii=False), encoding="utf-8")
                    rm_out = io.StringIO()
                    with env_patch, patch("xreview.cli.ReviewClient", side_effect=lambda *a, **kw: harness.client()), patch("sys.stdout", rm_out):
                        self.assertEqual(cli.main(["progress", "--payload-file", str(rm_pf)]), 0, doc_name)
                    rm_proj = json.loads(rm_out.getvalue())["project"]
                    self.assertTrue(rm_proj["roadmap_summary"]["has_roadmap"], doc_name)
                    self.assertEqual(rm_proj["outcomes"][0]["status"], "in_progress", doc_name)
                    self.assertEqual(rm_proj["outcomes"][1]["status"], "blocked", doc_name)
                    self.assertEqual(rm_proj["steps"][2]["effective_status"], "blocked", doc_name)

                    upd_payload = dict(step_upd_ex, project=f"http://127.0.0.1:8765/p/{pid}")
                    upd_pf = tmp / "prog-step-upd.json"
                    upd_pf.write_text(json.dumps(upd_payload, ensure_ascii=False), encoding="utf-8")
                    upd_out = io.StringIO()
                    with env_patch, patch("xreview.cli.ReviewClient", side_effect=lambda *a, **kw: harness.client()), patch("sys.stdout", upd_out):
                        self.assertEqual(cli.main(["progress", "--payload-file", str(upd_pf)]), 0, doc_name)
                    upd_proj = json.loads(upd_out.getvalue())["project"]
                    self.assertEqual(upd_proj["outcomes"][0]["status"], "done", doc_name)
                    self.assertEqual(upd_proj["steps"][1]["status"], "done", doc_name)
                    self.assertEqual(upd_proj["steps"][2]["status"], "in_progress", doc_name)
                    self.assertEqual(upd_proj["steps"][2]["detail"], "detailed", doc_name)
                    self.assertEqual(upd_proj["state_version"], 5, doc_name)

                    # Verify documented structured-mode `complete_project` sequence: save final step via `progress` (v5 -> v6),
                    # then run `send` (`action: "complete_project"`) at `expected_state_version: 6` with NO roadmap/flat-list fields (v6 -> v7):
                    fin_step_pf = tmp / "prog-finish-step.json"
                    fin_step_pf.write_text(
                        json.dumps(
                            {
                                "project": f"http://127.0.0.1:8765/p/{pid}",
                                "role": "author",
                                "expected_state_version": 5,
                                "step_updates": [
                                    {
                                        "key": "race-bench",
                                        "status": "done",
                                        "evidence": "50 workers yielded 1 write and 49 replays (R5).",
                                    }
                                ],
                            },
                            ensure_ascii=False,
                        ),
                        encoding="utf-8",
                    )
                    with env_patch, patch("xreview.cli.ReviewClient", side_effect=lambda *a, **kw: harness.client()), patch("sys.stdout", io.StringIO()):
                        self.assertEqual(cli.main(["progress", "--payload-file", str(fin_step_pf)]), 0, doc_name)

                    comp_pf = tmp / "send-complete-proj.json"
                    comp_pf.write_text(
                        json.dumps(
                            {
                                "project": f"http://127.0.0.1:8765/p/{pid}",
                                "role": "author",
                                "action": "complete_project",
                                "expected_state_version": 6,
                                "seen_operator_msg_id": 0,
                                "summary": "All outcomes and artifacts verified and delivered.",
                            },
                            ensure_ascii=False,
                        ),
                        encoding="utf-8",
                    )
                    comp_out = io.StringIO()
                    with env_patch, patch("xreview.cli.ReviewClient", side_effect=lambda *a, **kw: harness.client()), patch("sys.stdout", comp_out):
                        self.assertEqual(cli.main(["send", "--payload-file", str(comp_pf)]), 0, doc_name)
                    comp_proj = json.loads(comp_out.getvalue())["project"]
                    self.assertEqual(comp_proj["status"], "completed", doc_name)
                    self.assertEqual(comp_proj["state_version"], 7, doc_name)
                finally:
                    harness.close()


if __name__ == "__main__":
    unittest.main()
