"""Brief builder and CLI execution adapters (codex exec/resume and local scripts)."""

from __future__ import annotations

from dataclasses import dataclass
import json
import os
from pathlib import Path
import subprocess
import threading
import time
from typing import Any, Callable, Protocol

from .validation import CheckOutcome


class AdapterExecutionError(RuntimeError):
    """Raised when the CLI process fails, is cancelled, or emits incomplete output."""


class AdapterCancelledError(AdapterExecutionError):
    """Raised when execution is stopped by human revocation mid-run."""


@dataclass(frozen=True)
class AdapterInvocation:
    session_id: str
    role: str
    instance_id: str
    worktree: Path
    run_dir: Path
    schema_path: Path
    task_markdown: str


@dataclass(frozen=True)
class AdapterOutput:
    raw_result: dict[str, Any]
    thread_id: str | None = None


class TurnAdapter(Protocol):
    def execute(
        self,
        invocation: AdapterInvocation,
        cancel_event: threading.Event,
    ) -> AdapterOutput: ...


def sanitized_subprocess_env(extra: dict[str, str] | None = None) -> dict[str, str]:
    env = {
        key: value
        for key, value in os.environ.items()
        if "TOKEN" not in key.upper() and not key.upper().startswith("XREVIEW_SECRET")
    }
    if extra:
        env.update(extra)
    return env


def build_task_markdown(
    claim: dict[str, Any],
    check_outcomes: list[CheckOutcome] | None = None,
) -> str:
    role = claim["role"]
    session = claim["session"]
    role_title = "Ревьюер" if role == "reviewer" else "Разработчик"
    display_round = (
        session["round_number"]
        if role == "reviewer"
        else min(session["round_number"] + 1, session["max_rounds"])
    )
    lines: list[str] = [
        f"# {role_title} · раунд {display_round} из {session['max_rounds']}",
        f"Задача: {session['title']}",
        f"Цель: {session['goal']}",
        f"База: {claim['base_sha']}",
    ]
    if claim.get("previous_sha"):
        lines.append(f"Предыдущая версия: {claim['previous_sha']}")
    if role == "reviewer":
        lines.append(f"Проверяем: {claim['head_sha']}")
    else:
        lines.append(f"Исходный HEAD хода: {claim['start_sha']}")

    if session.get("human_note"):
        lines.append(f"Указание человека: {session['human_note']}")

    open_findings = session.get("open_findings") or []
    if open_findings:
        lines.append("")
        lines.append("## Открытые замечания")
        for item in open_findings:
            lines.append(
                f"- {item['id']} ({item['location']}): {item['problem']} "
                f"[Проверка: {item['verify']}]"
            )

    messages = session.get("messages") or []
    if messages:
        lines.append("")
        lines.append("## Последние сообщения")
        for msg in messages[-4:]:
            sha_part = f" ({msg['head_sha'][:12]})" if msg.get("head_sha") else ""
            lines.append(
                f"- Раунд {msg['round_number']} · {msg['actor']} · "
                f"{msg['decision']}{sha_part}: {msg['summary']}"
            )

    if check_outcomes is not None:
        passed = [c for c in check_outcomes if c.status == "passed"]
        failed = [c for c in check_outcomes if c.status == "failed"]
        not_run = [c for c in check_outcomes if c.status == "not_run"]
        lines.append("")
        lines.append("## Результаты локальных проверок")
        lines.append(
            f"Прошло: {', '.join(c.name for c in passed) if passed else 'нет'}"
        )
        lines.append(
            f"Упало: {', '.join(c.name for c in failed) if failed else 'нет'}"
        )
        lines.append(
            f"Не запускалось: {', '.join(c.name for c in not_run) if not_run else 'нет'}"
        )
        for c in check_outcomes:
            if c.log_path:
                lines.append(f"- Лог {c.name} ({c.status}): {c.log_path}")

    lines.append("")
    if role == "reviewer":
        lines.append(
            "Проверь открытые замечания в коде и тестах, затем просмотри весь diff от базы. "
            "Укажи, что проверил сам. Если нужно решение человека, задай конкретный вопрос."
        )
    else:
        lines.append(
            "Внеси нужные исправления, перечисли затронутые относительные пути в files и "
            "опиши по ID замечаний, что исправлено. Если нужен человек, верни needs_human."
        )
    return "\n".join(lines) + "\n"


def _run_cancellable_process(
    argv: list[str],
    stdin_bytes: bytes,
    stdout_path: Path,
    stderr_path: Path,
    env: dict[str, str],
    cwd: Path,
    cancel_event: threading.Event,
) -> int:
    with stdout_path.open("wb") as out_f, stderr_path.open("wb") as err_f:
        proc = subprocess.Popen(
            argv,
            stdin=subprocess.PIPE,
            stdout=out_f,
            stderr=err_f,
            cwd=str(cwd),
            env=env,
        )
        assert proc.stdin is not None
        try:
            proc.stdin.write(stdin_bytes)
            proc.stdin.close()
        except BrokenPipeError:
            pass

        while True:
            rc = proc.poll()
            if rc is not None:
                return rc
            if cancel_event.is_set():
                proc.terminate()
                try:
                    proc.wait(timeout=3.0)
                except subprocess.TimeoutExpired:
                    proc.kill()
                    proc.wait(timeout=3.0)
                raise AdapterCancelledError("process terminated due to human stop/revocation")
            time.sleep(0.05)


class ThreadRegistry:
    """Stores Codex thread_id mapped by (session_id, role, instance_id)."""

    def __init__(self, path: Path) -> None:
        self.path = path

    def _key(self, session_id: str, role: str, instance_id: str) -> str:
        return f"{session_id}::{role}::{instance_id}"

    def get(self, session_id: str, role: str, instance_id: str) -> str | None:
        if not self.path.exists():
            return None
        data = json.loads(self.path.read_text(encoding="utf-8"))
        return data.get(self._key(session_id, role, instance_id))

    def set(self, session_id: str, role: str, instance_id: str, thread_id: str) -> None:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        data: dict[str, str] = {}
        if self.path.exists():
            data = json.loads(self.path.read_text(encoding="utf-8"))
        data[self._key(session_id, role, instance_id)] = thread_id
        tmp = self.path.with_suffix(".tmp")
        tmp.write_text(json.dumps(data, indent=2, ensure_ascii=False), encoding="utf-8")
        os.chmod(tmp, 0o600)
        tmp.replace(self.path)


class CodexExecAdapter:
    """Runs `codex exec` on the first turn and `codex exec ... resume <THREAD_ID>` subsequently."""

    def __init__(
        self,
        threads_file: Path,
        codex_bin: str = "codex",
        sandbox_override: str | None = None,
    ) -> None:
        self.registry = ThreadRegistry(threads_file)
        self.codex_bin = codex_bin
        self.sandbox_override = sandbox_override

    def execute(
        self,
        invocation: AdapterInvocation,
        cancel_event: threading.Event,
    ) -> AdapterOutput:
        task_path = invocation.run_dir / "task.md"
        result_path = invocation.run_dir / "result.json"
        events_path = invocation.run_dir / "events.jsonl"
        stderr_path = invocation.run_dir / "stderr.log"
        task_bytes = invocation.task_markdown.encode("utf-8")
        task_path.write_bytes(task_bytes)

        sandbox = self.sandbox_override or (
            "read-only" if invocation.role == "reviewer" else "workspace-write"
        )
        expected_thread = self.registry.get(
            invocation.session_id, invocation.role, invocation.instance_id
        )

        # Flags -C and --sandbox MUST appear before `resume` per Codex CLI rules.
        argv: list[str] = [
            self.codex_bin,
            "exec",
            "-C",
            str(invocation.worktree.resolve()),
            "--sandbox",
            sandbox,
        ]
        if expected_thread is not None:
            argv.extend(["resume", expected_thread])
        argv.extend(
            [
                "--json",
                "--output-schema",
                str(invocation.schema_path.resolve()),
                "-o",
                str(result_path.resolve()),
                "-",
            ]
        )

        tmp_dir = invocation.run_dir / "tmp"
        tmp_dir.mkdir(exist_ok=True)
        env = sanitized_subprocess_env(
            {
                "TMPDIR": str(tmp_dir),
                "PYTHONPYCACHEPREFIX": str(invocation.run_dir / "pycache"),
            }
        )
        rc = _run_cancellable_process(
            argv=argv,
            stdin_bytes=task_bytes,
            stdout_path=events_path,
            stderr_path=stderr_path,
            env=env,
            cwd=invocation.run_dir,
            cancel_event=cancel_event,
        )
        if rc != 0:
            err_tail = stderr_path.read_text(encoding="utf-8", errors="replace")[-500:]
            raise AdapterExecutionError(
                f"codex exec exited with code {rc} (run_dir={invocation.run_dir}): {err_tail}"
            )

        observed_thread: str | None = None
        turn_completed = False
        for raw_line in events_path.read_text(encoding="utf-8", errors="replace").splitlines():
            line = raw_line.strip()
            if not line:
                continue
            try:
                event = json.loads(line)
            except json.JSONDecodeError:
                continue
            if event.get("type") == "thread.started" and isinstance(event.get("thread_id"), str):
                observed_thread = event["thread_id"]
            elif event.get("type") == "turn.completed":
                turn_completed = True

        if not turn_completed:
            raise AdapterExecutionError(
                f"codex exec did not emit turn.completed (run_dir={invocation.run_dir})"
            )
        if observed_thread is None:
            raise AdapterExecutionError(
                f"codex exec did not emit thread.started (run_dir={invocation.run_dir})"
            )
        if expected_thread is not None and observed_thread != expected_thread:
            raise AdapterExecutionError(
                f"codex resume thread_id mismatch: expected {expected_thread}, got {observed_thread}"
            )
        if not result_path.exists():
            raise AdapterExecutionError(
                f"codex exec did not write output file {result_path}"
            )

        try:
            parsed_result = json.loads(result_path.read_text(encoding="utf-8"))
        except json.JSONDecodeError as exc:
            raise AdapterExecutionError(f"invalid JSON in {result_path}: {exc}") from exc
        if not isinstance(parsed_result, dict):
            raise AdapterExecutionError(f"result in {result_path} must be a JSON object")

        if expected_thread is None:
            self.registry.set(
                invocation.session_id,
                invocation.role,
                invocation.instance_id,
                observed_thread,
            )
        return AdapterOutput(raw_result=parsed_result, thread_id=observed_thread)


class CommandScriptAdapter:
    """Runs a local command/script receiving task.md via stdin and writing result.json."""

    def __init__(self, argv: list[str]) -> None:
        if not argv:
            raise ValueError("argv must not be empty")
        self.argv = list(argv)

    def execute(
        self,
        invocation: AdapterInvocation,
        cancel_event: threading.Event,
    ) -> AdapterOutput:
        task_path = invocation.run_dir / "task.md"
        result_path = invocation.run_dir / "result.json"
        stdout_path = invocation.run_dir / "stdout.log"
        stderr_path = invocation.run_dir / "stderr.log"
        task_bytes = invocation.task_markdown.encode("utf-8")
        task_path.write_bytes(task_bytes)

        tmp_dir = invocation.run_dir / "tmp"
        tmp_dir.mkdir(exist_ok=True)
        env = sanitized_subprocess_env(
            {
                "XREVIEW_RUN_DIR": str(invocation.run_dir.resolve()),
                "XREVIEW_RESULT_FILE": str(result_path.resolve()),
                "XREVIEW_WORKTREE": str(invocation.worktree.resolve()),
                "XREVIEW_ROLE": invocation.role,
                "XREVIEW_SCHEMA_FILE": str(invocation.schema_path.resolve()),
                "TMPDIR": str(tmp_dir),
                "PYTHONPYCACHEPREFIX": str(invocation.run_dir / "pycache"),
            }
        )
        rc = _run_cancellable_process(
            argv=self.argv,
            stdin_bytes=task_bytes,
            stdout_path=stdout_path,
            stderr_path=stderr_path,
            env=env,
            cwd=invocation.worktree,
            cancel_event=cancel_event,
        )
        if rc != 0:
            err_tail = stderr_path.read_text(encoding="utf-8", errors="replace")[-500:]
            raise AdapterExecutionError(
                f"script adapter exited with code {rc}: {err_tail}"
            )

        if result_path.exists():
            raw_text = result_path.read_text(encoding="utf-8")
        else:
            raw_text = stdout_path.read_text(encoding="utf-8")

        try:
            parsed = json.loads(raw_text)
        except json.JSONDecodeError as exc:
            raise AdapterExecutionError(f"script adapter wrote invalid JSON: {exc}") from exc
        if not isinstance(parsed, dict):
            raise AdapterExecutionError("script adapter output must be a JSON object")
        return AdapterOutput(raw_result=parsed)


class CallableAdapter:
    """In-process adapter callable for fast deterministic protocol unit tests."""

    def __init__(
        self, fn: Callable[[AdapterInvocation, threading.Event], dict[str, Any]]
    ) -> None:
        self._fn = fn

    def execute(
        self,
        invocation: AdapterInvocation,
        cancel_event: threading.Event,
    ) -> AdapterOutput:
        (invocation.run_dir / "task.md").write_text(
            invocation.task_markdown, encoding="utf-8"
        )
        result = self._fn(invocation, cancel_event)
        (invocation.run_dir / "result.json").write_text(
            json.dumps(result, ensure_ascii=False, indent=2),
            encoding="utf-8",
        )
        return AdapterOutput(raw_result=result)
