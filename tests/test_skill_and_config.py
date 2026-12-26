"""Offline unit tests for scripts/update.py, CLI config persistence, and skill files."""

from __future__ import annotations

import importlib.util
import io
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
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
                    patch.dict(os.environ, {"XREVIEW_CONFIG_DIR": str(cfg_dir)}, clear=False),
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
                    patch.dict(os.environ, {"XREVIEW_CONFIG_DIR": str(cfg_dir)}, clear=False),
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
            with patch.dict(os.environ, {"XREVIEW_CONFIG_DIR": str(cfg_dir)}, clear=False):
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
            with patch.dict(os.environ, {"XREVIEW_CONFIG_DIR": str(cfg_dir)}, clear=False):
                with patch("sys.stdout", buf2):
                    rc2 = cli.main(["show-config", "--server", "http://192.0.2.99:8765"])
            self.assertEqual(rc2, 0)
            self.assertEqual(json.loads(buf2.getvalue())["server"], "http://192.0.2.99:8765")

    def test_sandbox_permission_error_on_config_json_is_not_silently_swallowed(self) -> None:
        with tempfile.TemporaryDirectory() as tmp_str:
            cfg_dir = Path(tmp_str) / "xreview-cfg"
            cfg_dir.mkdir()
            with patch.dict(os.environ, {"XREVIEW_CONFIG_DIR": str(cfg_dir)}, clear=False):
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


if __name__ == "__main__":
    unittest.main()
