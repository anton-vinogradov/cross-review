"""End-to-end tests for two-round defect detection, fix verification, and role swapping."""

from __future__ import annotations

import json
import os
from pathlib import Path
import sys
import tempfile
import textwrap
import unittest

from tests.helpers import SwappableServerHarness, commit_files, create_git_worktrees
from xreview.adapters import CodexExecAdapter, CommandScriptAdapter
from xreview.launcher import LocalCheckSpec, RoleLauncher


BUGGY_RECEIPT_CACHE = """\
class ReceiptStore:
    def __init__(self, path):
        self.path = path
        self._mem = {}

    def put(self, key, value):
        self._mem[key] = value

    def get(self, key):
        return self._mem.get(key)
"""

FIXED_RECEIPT_CACHE = """\
import json
from pathlib import Path


class ReceiptStore:
    def __init__(self, path):
        self.path = Path(path)

    def put(self, key, value):
        data = self._load()
        data[key] = value
        self.path.write_text(json.dumps(data), encoding="utf-8")

    def get(self, key):
        return self._load().get(key)

    def _load(self):
        if not self.path.exists():
            return {}
        return json.loads(self.path.read_text(encoding="utf-8"))
"""

UNIT_TEST_FILE = """\
import tempfile
import unittest
from receipt_store import ReceiptStore


class ReceiptStoreTest(unittest.TestCase):
    def test_receipt_survives_restart(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = f"{tmp}/receipts.json"
            ReceiptStore(path).put("req-1", "ok-1")
            reopened = ReceiptStore(path)
            self.assertEqual(reopened.get("req-1"), "ok-1")


if __name__ == "__main__":
    unittest.main()
"""


def _write_executable(path: Path, body: str) -> Path:
    path.write_text(body, encoding="utf-8")
    os.chmod(path, 0o755)
    return path


class TwoRoundsEndToEndTest(unittest.TestCase):
    def test_two_rounds_bug_f1_detected_fixed_and_accepted_over_http(self) -> None:
        with tempfile.TemporaryDirectory() as tmp_str:
            tmp = Path(tmp_str)
            git_fx = create_git_worktrees(
                tmp,
                {
                    "receipt_store.py": "# base placeholder\n",
                    "test_receipt_store.py": UNIT_TEST_FILE,
                },
            )
            # Round 1 initial commit prepared on developer feature branch (has F1 bug).
            sha_round1 = commit_files(
                git_fx.dev_worktree,
                {"receipt_store.py": BUGGY_RECEIPT_CACHE},
                "Add in-memory ReceiptStore",
            )

            harness = SwappableServerHarness(tmp / "state" / "xreview.db")
            admin_client = harness.client(harness.admin_token)
            created = admin_client.create_session(
                {
                    "session_id": "sess-two-rounds",
                    "title": "Idempotency receipt persistence",
                    "goal": "ReceiptStore preserves receipts across process restarts",
                    "repo_path": str(git_fx.origin_repo),
                    "base_sha": git_fx.base_sha,
                    "initial_head_sha": sha_round1,
                    "developer_client": "antigravity",
                    "reviewer_client": "codex",
                    "max_rounds": 3,
                    "required_checks": ["unit_tests"],
                }
            )
            tokens = created["tokens"]

            # Developer script adapter: round 1 submits pre-committed branch; round 2 writes fix.
            dev_script = _write_executable(
                tmp / "dev_agent.py",
                f"#!{sys.executable}\n"
                + textwrap.dedent(
                    f"""\
                    import json, os, sys
                    from pathlib import Path

                    task_md = sys.stdin.read()
                    wt = Path(os.environ["XREVIEW_WORKTREE"])
                    out = Path(os.environ["XREVIEW_RESULT_FILE"])

                    if "F1" not in task_md:
                        res = {{
                            "decision": "ready",
                            "summary": "Передаю первую версию ReceiptStore на проверку.",
                            "checks": ["Локальный запуск подготовлен"],
                            "files": ["receipt_store.py"],
                        }}
                    else:
                        (wt / "receipt_store.py").write_text({FIXED_RECEIPT_CACHE!r}, encoding="utf-8")
                        res = {{
                            "decision": "ready",
                            "summary": "Исправил F1: сохраняю квитанции на диск в JSON.",
                            "checks": ["test_receipt_survives_restart прошёл"],
                            "files": ["receipt_store.py"],
                        }}
                    out.write_text(json.dumps(res, ensure_ascii=False), encoding="utf-8")
                    """
                ),
            )

            # Fake `codex` binary verifying exact CLI flags for initial exec and resume.
            codex_calls_log = tmp / "codex_invocations.jsonl"
            fake_codex = _write_executable(
                tmp / "fake_codex",
                f"#!{sys.executable}\n"
                + textwrap.dedent(
                    f"""\
                    import json, sys
                    from pathlib import Path

                    argv = sys.argv[1:]
                    task_md = sys.stdin.read()
                    assert argv[0] == "exec", argv
                    assert argv[1] == "-C", argv
                    wt = Path(argv[2])
                    assert argv[3] == "--sandbox" and argv[4] == "read-only", argv

                    is_resume = (argv[5] == "resume")
                    if is_resume:
                        thread_id = argv[6]
                        rest = argv[7:]
                    else:
                        thread_id = "thread-codex-77"
                        rest = argv[5:]

                    assert "--last" not in argv and "--ephemeral" not in argv
                    out_idx = rest.index("-o")
                    out_file = Path(rest[out_idx + 1])
                    assert rest[-1] == "-"

                    with Path({str(codex_calls_log)!r}).open("a", encoding="utf-8") as log_f:
                        log_f.write(json.dumps({{"is_resume": is_resume, "thread_id": thread_id, "argv": argv}}) + "\\n")

                    code_text = (wt / "receipt_store.py").read_text(encoding="utf-8")
                    if "self._mem = {{}}" in code_text:
                        result = {{
                            "decision": "changes_requested",
                            "summary": "Обнаружен дефект F1: квитанции теряются при перезапуске.",
                            "checks": ["Проверил провал unit_tests и код ReceiptStore"],
                            "findings": [
                                {{
                                    "id": "F1",
                                    "location": "receipt_store.py:4",
                                    "problem": "Квитанции хранятся только в памяти self._mem.",
                                    "verify": "Запустить python3 -m unittest test_receipt_store.py",
                                }}
                            ],
                        }}
                    else:
                        assert "F1" in task_md, "Round 2 brief must include F1 context"
                        result = {{
                            "decision": "accept",
                            "summary": "F1 закрыт: квитанции читаются с диска, unit_tests зелёные.",
                            "checks": ["Проверил полный diff от базы и прохождение unit_tests"],
                            "findings": [],
                        }}

                    out_file.write_text(json.dumps(result, ensure_ascii=False), encoding="utf-8")
                    print(json.dumps({{"type": "thread.started", "thread_id": thread_id}}))
                    print(json.dumps({{"type": "turn.completed"}}))
                    """
                ),
            )

            check_spec = LocalCheckSpec(
                name="unit_tests",
                argv=(sys.executable, "-m", "unittest", "test_receipt_store.py"),
            )

            dev_launcher = RoleLauncher(
                client=harness.client(tokens["developer"]),
                session_id="sess-two-rounds",
                role="developer",
                worktree=git_fx.dev_worktree,
                state_dir=tmp / "state-dev",
                adapter=CommandScriptAdapter([sys.executable, str(dev_script)]),
                auto_commit=True,
                checks=[check_spec],
            )
            rev_launcher = RoleLauncher(
                client=harness.client(tokens["reviewer"]),
                session_id="sess-two-rounds",
                role="reviewer",
                worktree=git_fx.rev_worktree,
                state_dir=tmp / "state-rev",
                adapter=CodexExecAdapter(
                    threads_file=tmp / "state-rev" / "threads.json",
                    codex_bin=str(fake_codex),
                ),
                checks=[check_spec],
            )

            # Round 1: Developer submits sha_round1 -> Reviewer detects F1.
            s1 = dev_launcher.step(wait_if_idle=False)
            self.assertEqual(s1.submitted_decision, "ready")
            self.assertEqual(s1.session_status, "reviewer_turn")

            r1 = rev_launcher.step(wait_if_idle=False)
            self.assertEqual(r1.submitted_decision, "changes_requested")
            self.assertEqual(r1.session_status, "developer_turn")

            mid_session = admin_client.get_session("sess-two-rounds")
            self.assertEqual(mid_session["round_number"], 1)
            self.assertEqual(len(mid_session["open_findings"]), 1)
            self.assertEqual(mid_session["open_findings"][0]["id"], "F1")

            # Round 2: Developer fixes F1 and auto-commits -> Reviewer resumes thread and accepts.
            s2 = dev_launcher.step(wait_if_idle=False)
            self.assertEqual(s2.submitted_decision, "ready")
            self.assertEqual(s2.session_status, "reviewer_turn")

            r2 = rev_launcher.step(wait_if_idle=False)
            self.assertTrue(r2.done)
            self.assertEqual(r2.submitted_decision, "accept")
            self.assertEqual(r2.session_status, "accepted")

            final_session = admin_client.get_session("sess-two-rounds")
            sha_round2 = final_session["submitted_head_sha"]
            self.assertNotEqual(sha_round1, sha_round2)
            self.assertEqual(final_session["accepted_sha"], sha_round2)
            self.assertEqual(final_session["previous_reviewed_sha"], sha_round1)
            self.assertEqual(final_session["round_number"], 2)
            self.assertEqual(final_session["open_findings"], [])

            # Verify F1 ledger fate (opened in round 1 on sha_round1, resolved in round 2 on sha_round2).
            self.assertEqual(len(final_session["findings"]), 1)
            f1 = final_session["findings"][0]
            self.assertEqual(f1["id"], "F1")
            self.assertEqual(f1["status"], "resolved")
            self.assertEqual(f1["opened_round"], 1)
            self.assertEqual(f1["opened_sha"], sha_round1)
            self.assertEqual(f1["resolved_round"], 2)
            self.assertEqual(f1["resolved_sha"], sha_round2)

            # Verify checks recorded as passed for accepted SHA.
            self.assertEqual(len(final_session["version_checks"]), 1)
            self.assertEqual(final_session["version_checks"][0]["status"], "passed")

            # Verify Codex CLI was invoked without resume in Round 1 and WITH resume in Round 2.
            calls = [
                json.loads(line)
                for line in codex_calls_log.read_text(encoding="utf-8").splitlines()
            ]
            self.assertEqual(len(calls), 2)
            self.assertFalse(calls[0]["is_resume"])
            self.assertTrue(calls[1]["is_resume"])
            self.assertEqual(calls[1]["thread_id"], "thread-codex-77")

            # Verify dashboard HTML endpoint renders cleanly over HTTP.
            html_status, html_bytes = harness.transport("GET", "/", {}, None, 5.0)
            self.assertEqual(html_status, 200)
            self.assertIn("Кросс-ревью моделей", html_bytes.decode("utf-8"))

    def test_swapping_client_roles_uses_same_protocol(self) -> None:
        """Codex acts as developer via launcher while Antigravity acts as reviewer."""
        with tempfile.TemporaryDirectory() as tmp_str:
            tmp = Path(tmp_str)
            git_fx = create_git_worktrees(tmp, {"calc.py": "def add(a, b):\n    return a - b\n"})
            harness = SwappableServerHarness(tmp / "state" / "xreview.db")
            created = harness.client(harness.admin_token).create_session(
                {
                    "session_id": "sess-swapped",
                    "title": "Fix addition operator",
                    "goal": "add(a, b) returns a + b",
                    "repo_path": str(git_fx.origin_repo),
                    "base_sha": git_fx.base_sha,
                    "initial_head_sha": git_fx.base_sha,
                    "developer_client": "codex",
                    "reviewer_client": "antigravity",
                    "max_rounds": 2,
                }
            )
            tokens = created["tokens"]

            fake_codex_dev = _write_executable(
                tmp / "fake_codex_dev",
                f"#!{sys.executable}\n"
                + textwrap.dedent(
                    """\
                    import json, sys
                    from pathlib import Path

                    argv = sys.argv[1:]
                    _ = sys.stdin.read()
                    assert argv[3] == "--sandbox" and argv[4] == "workspace-write", argv
                    wt = Path(argv[2])
                    out_file = Path(argv[argv.index("-o") + 1])
                    (wt / "calc.py").write_text("def add(a, b):\\n    return a + b\\n", encoding="utf-8")
                    out_file.write_text(json.dumps({
                        "decision": "ready",
                        "summary": "Заменил вычитание на сложение.",
                        "checks": ["Проверил calc.py"],
                        "files": ["calc.py"],
                    }), encoding="utf-8")
                    print(json.dumps({"type": "thread.started", "thread_id": "thread-dev-1"}))
                    print(json.dumps({"type": "turn.completed"}))
                    """
                ),
            )

            codex_dev_launcher = RoleLauncher(
                client=harness.client(tokens["developer"]),
                session_id="sess-swapped",
                role="developer",
                worktree=git_fx.dev_worktree,
                state_dir=tmp / "state-codex-dev",
                adapter=CodexExecAdapter(
                    threads_file=tmp / "state-codex-dev" / "threads.json",
                    codex_bin=str(fake_codex_dev),
                ),
                auto_commit=True,
            )
            step_dev = codex_dev_launcher.step(wait_if_idle=False)
            self.assertEqual(step_dev.session_status, "reviewer_turn")

            # Antigravity reviewer claims and submits directly via client API (Mode A).
            ag_rev_client = harness.client(tokens["reviewer"])
            session = ag_rev_client.get_session("sess-swapped")
            claim = ag_rev_client.claim("sess-swapped", turn_number=session["turn_number"])
            receipt = ag_rev_client.submit(
                session_id="sess-swapped",
                turn_number=claim["turn_number"],
                attempt_id=claim["attempt_id"],
                head_sha=claim["head_sha"],
                result={
                    "decision": "accept",
                    "summary": "Сложение исправлено корректно.",
                    "checks": ["Прочитал diff от базы"],
                    "findings": [],
                },
            )
            self.assertEqual(receipt["next_status"], "accepted")
            self.assertEqual(receipt["session"]["developer_client"], "codex")
            self.assertEqual(receipt["session"]["reviewer_client"], "antigravity")

    def test_unconfigured_required_check_recorded_as_not_run_and_blocks_auto_accept(self) -> None:
        with tempfile.TemporaryDirectory() as tmp_str:
            tmp = Path(tmp_str)
            git_fx = create_git_worktrees(tmp, {"app.py": "OK = True\n"})
            sha_v1 = commit_files(git_fx.dev_worktree, {"app.py": "OK = 1\n"}, "v1")

            harness = SwappableServerHarness(tmp / "state" / "xreview.db")
            created = harness.client(harness.admin_token).create_session(
                {
                    "session_id": "sess-req-checks",
                    "title": "Mandatory check gate",
                    "goal": "Do not auto-accept when a required check did not run",
                    "repo_path": str(git_fx.origin_repo),
                    "base_sha": git_fx.base_sha,
                    "initial_head_sha": sha_v1,
                    "required_checks": ["smoke_check"],
                }
            )
            tokens = created["tokens"]
            dev_client = harness.client(tokens["developer"])
            c1 = dev_client.claim("sess-req-checks", turn_number=1)
            dev_client.submit(
                session_id="sess-req-checks",
                turn_number=1,
                attempt_id=c1["attempt_id"],
                start_sha=sha_v1,
                head_sha=sha_v1,
                result={
                    "decision": "ready",
                    "summary": "v1",
                    "checks": [],
                    "files": ["app.py"],
                },
            )

            rev_script = _write_executable(
                tmp / "rev_accept.py",
                f"#!{sys.executable}\n"
                + textwrap.dedent(
                    """\
                    import json, os, sys
                    from pathlib import Path
                    task_md = sys.stdin.read()
                    assert "Не запускалось: smoke_check" in task_md, task_md
                    Path(os.environ["XREVIEW_RESULT_FILE"]).write_text(json.dumps({
                        "decision": "accept",
                        "summary": "Code looks fine",
                        "checks": ["read diff"],
                        "findings": [],
                    }), encoding="utf-8")
                    """
                ),
            )
            rev_launcher = RoleLauncher(
                client=harness.client(tokens["reviewer"]),
                session_id="sess-req-checks",
                role="reviewer",
                worktree=git_fx.rev_worktree,
                state_dir=tmp / "state-rev",
                adapter=CommandScriptAdapter([sys.executable, str(rev_script)]),
                checks=[],
            )
            step = rev_launcher.step(wait_if_idle=False)
            self.assertEqual(step.session_status, "needs_human")

            view = dev_client.get_session("sess-req-checks")
            self.assertIsNone(view["accepted_sha"])
            self.assertEqual(view["status_reason"], "required_checks_not_passed:smoke_check")
            self.assertEqual(view["version_checks"][0]["name"], "smoke_check")
            self.assertEqual(view["version_checks"][0]["status"], "not_run")


if __name__ == "__main__":
    unittest.main()
