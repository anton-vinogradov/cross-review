"""Offline unit tests for scripts/update.py, CLI config persistence, and skill files."""

from __future__ import annotations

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

from tests.helpers import commit_files, run_git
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
    def test_update_script_defaults_to_disabled_and_toggles_consent(self) -> None:
        with tempfile.TemporaryDirectory() as tmp_str:
            _, clone = _setup_skill_clone_and_upstream(Path(tmp_str))
            self.assertEqual(_run_updater(clone)["status"], "disabled")
            self.assertEqual(_run_updater(clone, "--enable")["status"], "enabled")
            self.assertEqual(_run_updater(clone, "--disable")["status"], "disabled")
            self.assertEqual(_run_updater(clone)["status"], "disabled")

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


if __name__ == "__main__":
    unittest.main()
