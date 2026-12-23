"""External role launcher with atomic claim, Git checks, heartbeats, and crash recovery."""

from __future__ import annotations

import argparse
from dataclasses import dataclass
import json
import logging
import os
from pathlib import Path
import shlex
import subprocess
import threading
import time
from typing import Any, Callable
import uuid

from .adapters import (
    AdapterCancelledError,
    AdapterInvocation,
    CodexExecAdapter,
    CommandScriptAdapter,
    TurnAdapter,
    build_task_markdown,
    sanitized_subprocess_env,
)
from .cli import default_config_dir, resolve_role_token_file, resolve_server_url
from .client import NetworkTransportError, RemoteAPIError, ReviewClient
from .git_ops import (
    DirtyWorktreeError,
    FileListMismatchError,
    GitOperationError,
    fetch_commit_if_missing,
    finalize_developer_worktree,
    git_rev_parse,
    prepare_reviewer_worktree,
    push_branch_commit,
    require_clean_worktree,
    verify_is_ancestor,
    worktree_status_lines,
)
from .validation import (
    CheckOutcome,
    ProtocolValidationError,
    ROLES,
    SemanticRuleError,
    validate_developer_result,
    validate_reviewer_result,
)

LOGGER = logging.getLogger("xreview.launcher")


@dataclass(frozen=True)
class LocalCheckSpec:
    name: str
    argv: tuple[str, ...]


@dataclass(frozen=True)
class StepResult:
    session_status: str
    done: bool
    claimed: bool = False
    recovered: bool = False
    submitted_decision: str | None = None
    attempt_id: str | None = None


def default_schema_path(role: str) -> Path:
    root = Path(__file__).resolve().parent.parent / "schemas"
    filename = (
        "reviewer_output.schema.json"
        if role == "reviewer"
        else "developer_output.schema.json"
    )
    return root / filename


class RoleLauncher:
    """Supervises one role (developer or reviewer) for a session."""

    def __init__(
        self,
        client: ReviewClient,
        session_id: str,
        role: str,
        worktree: Path,
        state_dir: Path,
        adapter: TurnAdapter,
        instance_id: str = "default",
        auto_commit: bool = False,
        auto_push: bool = False,
        git_remote: str | None = None,
        checks: list[LocalCheckSpec] | None = None,
        isolated_check_worktree: bool = False,
        heartbeat_interval_sec: float = 4.0,
        wait_timeout_sec: float = 25.0,
        schema_path: Path | None = None,
        after_commit_hook: Callable[[str], None] | None = None,
    ) -> None:
        if role not in ROLES:
            raise ValueError(f"role must be one of {sorted(ROLES)}")
        self.client = client
        self.session_id = session_id
        self.role = role
        self.worktree = worktree.resolve()
        self.state_dir = state_dir.resolve()
        self.state_dir.mkdir(parents=True, exist_ok=True)
        os.chmod(self.state_dir, 0o700)
        self.runs_dir = self.state_dir / "runs"
        self.runs_dir.mkdir(parents=True, exist_ok=True)
        self.journal_path = self.state_dir / "attempt_journal.json"
        self.adapter = adapter
        self.instance_id = instance_id
        self.auto_commit = auto_commit
        self.auto_push = auto_push
        self.git_remote = git_remote or ("origin" if auto_push else None)
        self.checks = list(checks or [])
        self.isolated_check_worktree = isolated_check_worktree
        self.heartbeat_interval_sec = heartbeat_interval_sec
        self.wait_timeout_sec = wait_timeout_sec
        self.schema_path = (schema_path or default_schema_path(role)).resolve()
        self.after_commit_hook = after_commit_hook
        self._last_seen_version = 0

    def _write_journal(self, data: dict[str, Any]) -> None:
        tmp = self.journal_path.with_suffix(".tmp")
        encoded = json.dumps(data, indent=2, ensure_ascii=False).encode("utf-8")
        with tmp.open("wb") as handle:
            handle.write(encoded)
            handle.flush()
            os.fsync(handle.fileno())
        os.chmod(tmp, 0o600)
        tmp.replace(self.journal_path)

    def _read_journal(self) -> dict[str, Any] | None:
        if not self.journal_path.exists():
            return None
        return json.loads(self.journal_path.read_text(encoding="utf-8"))

    def _clear_journal(self) -> None:
        if self.journal_path.exists():
            self.journal_path.unlink()

    def recover_if_needed(self) -> StepResult | None:
        journal = self._read_journal()
        if journal is None:
            return None

        session = self.client.get_session(self.session_id)
        attempt_id = journal.get("attempt_id")
        turn_number = journal.get("turn_number")

        if attempt_id and session.get("stop_ack_attempt_id") == attempt_id:
            self.client.ack_stop(self.session_id, attempt_id)
            self._clear_journal()
            refreshed = self.client.get_session(self.session_id)
            return StepResult(
                session_status=refreshed["status"],
                done=refreshed["status"] in ("accepted", "stopped"),
                recovered=True,
                attempt_id=attempt_id,
            )

        stage = journal.get("stage")
        if stage == "ready_to_submit":
            sub_payload = journal["submit_payload"]
            try:
                receipt = self.client.submit(
                    session_id=self.session_id,
                    turn_number=sub_payload["turn_number"],
                    attempt_id=sub_payload["attempt_id"],
                    result=sub_payload["result"],
                    start_sha=sub_payload.get("start_sha"),
                    head_sha=sub_payload.get("head_sha"),
                    check_outcomes=sub_payload.get("check_outcomes"),
                    request_id=journal["submit_request_id"],
                )
                self._clear_journal()
                next_st = receipt["session"]["status"]
                LOGGER.info(
                    "recovered_submit_replayed session_id=%s role=%s attempt_id=%s next_status=%s",
                    self.session_id,
                    self.role,
                    attempt_id,
                    next_st,
                )
                return StepResult(
                    session_status=next_st,
                    done=next_st in ("accepted", "stopped"),
                    recovered=True,
                    submitted_decision=receipt["decision"],
                    attempt_id=attempt_id,
                )
            except RemoteAPIError as exc:
                if exc.status == 409 and exc.code in (
                    "session_closed",
                    "attempt_not_active",
                    "turn_mismatch",
                ):
                    self._clear_journal()
                    latest = self.client.get_session(self.session_id)
                    return StepResult(
                        session_status=latest["status"],
                        done=latest["status"] in ("accepted", "stopped"),
                        recovered=True,
                        attempt_id=attempt_id,
                    )
                raise

        # Crash happened after claim, before a verified submit_payload was persisted.
        if self.role == "reviewer":
            # Never erase leftover edits in reviewer worktree; halt if dirty.
            require_clean_worktree(self.worktree)

        if self.role == "developer" and attempt_id:
            start_sha = journal["start_sha"]
            actual_head = git_rev_parse(self.worktree, "HEAD")
            dirty = worktree_status_lines(self.worktree)
            if actual_head != start_sha or dirty:
                # Commit or file modification occurred before crash without saved response.
                if (
                    session["status"] == "developer_turn"
                    and session.get("active_attempt_id") == attempt_id
                ):
                    details = []
                    if actual_head != start_sha:
                        details.append(f"найден незарегистрированный коммит {actual_head}")
                    if dirty:
                        details.append(f"незафиксированные файлы ({len(dirty)})")
                    summary = (
                        "Восстановление после сбоя: "
                        + ", ".join(details)
                        + ". Автоматический повтор остановлен; выберите, продолжить от этой версии или откатить вручную."
                    )
                    esc_req_id = journal.get("recovery_request_id") or f"rec-{uuid.uuid4().hex}"
                    journal["recovery_request_id"] = esc_req_id
                    self._write_journal(journal)
                    receipt = self.client.submit(
                        session_id=self.session_id,
                        turn_number=turn_number,
                        attempt_id=attempt_id,
                        result={
                            "decision": "needs_human",
                            "summary": summary,
                            "checks": [],
                            "files": [],
                        },
                        head_sha=actual_head,
                        request_id=esc_req_id,
                    )
                    self._clear_journal()
                    next_st = receipt["session"]["status"]
                    return StepResult(
                        session_status=next_st,
                        done=False,
                        recovered=True,
                        submitted_decision="needs_human",
                        attempt_id=attempt_id,
                    )
                raise GitOperationError(
                    f"developer worktree modified during interrupted attempt {attempt_id} (HEAD={actual_head})"
                )

        # If attempt is no longer active on server and worktree is clean, clear stale journal.
        if session.get("active_attempt_id") != attempt_id:
            self._clear_journal()
        return None

    def step(self, wait_if_idle: bool = True) -> StepResult:
        recovered = self.recover_if_needed()
        if recovered is not None:
            return recovered

        timeout = self.wait_timeout_sec if wait_if_idle else 0.0
        session = self.client.wait(
            self.session_id,
            after_version=self._last_seen_version,
            timeout_sec=timeout,
        )
        self._last_seen_version = int(session["state_version"])

        if session["status"] in ("accepted", "stopped"):
            return StepResult(session_status=session["status"], done=True)

        expected_status = f"{self.role}_turn"
        if (
            session["status"] != expected_status
            or session["paused"]
            or session.get("active_attempt_id") is not None
        ):
            return StepResult(session_status=session["status"], done=False, claimed=False)

        claim_req_id = f"claim-{uuid.uuid4().hex}"
        try:
            claim = self.client.claim(
                self.session_id,
                turn_number=int(session["turn_number"]),
                request_id=claim_req_id,
            )
        except RemoteAPIError as exc:
            if exc.status == 409 and exc.code in (
                "already_claimed",
                "not_your_turn",
                "turn_mismatch",
                "session_paused",
            ):
                latest = self.client.get_session(self.session_id)
                self._last_seen_version = int(latest["state_version"])
                return StepResult(
                    session_status=latest["status"],
                    done=latest["status"] in ("accepted", "stopped"),
                    claimed=False,
                )
            raise

        attempt_id = claim["attempt_id"]
        turn_number = int(claim["turn_number"])

        # Re-verify current state before launching CLI (revoked claim replay protection).
        live = self.client.get_session(self.session_id)
        self._last_seen_version = int(live["state_version"])
        if (
            live.get("active_attempt_id") != attempt_id
            or live["status"] != expected_status
        ):
            if live.get("stop_ack_attempt_id") == attempt_id:
                self.client.ack_stop(self.session_id, attempt_id)
            return StepResult(
                session_status=live["status"],
                done=live["status"] in ("accepted", "stopped"),
                claimed=False,
                attempt_id=attempt_id,
            )

        self._write_journal(
            {
                "stage": "claimed",
                "attempt_id": attempt_id,
                "turn_number": turn_number,
                "start_sha": claim["start_sha"],
            }
        )

        run_dir = self.runs_dir / f"turn-{turn_number}-{attempt_id}"
        run_dir.mkdir(parents=True, exist_ok=True)
        os.chmod(run_dir, 0o700)

        if self.role == "reviewer":
            return self._execute_reviewer_turn(claim, run_dir)
        return self._execute_developer_turn(claim, run_dir)

    def run_until_done(self, backoff_sec: float = 1.0) -> StepResult:
        while True:
            try:
                outcome = self.step(wait_if_idle=True)
                if outcome.done:
                    return outcome
            except NetworkTransportError as exc:
                LOGGER.warning(
                    "launcher_network_retry session_id=%s role=%s error=%s",
                    self.session_id,
                    self.role,
                    exc,
                )
                time.sleep(backoff_sec)

    def _start_heartbeat_loop(
        self, attempt_id: str, cancel_event: threading.Event
    ) -> tuple[threading.Event, threading.Thread]:
        stop_loop = threading.Event()

        def _beat() -> None:
            while not stop_loop.wait(timeout=self.heartbeat_interval_sec):
                try:
                    hb = self.client.heartbeat(self.session_id, attempt_id)
                    if hb.get("stop_requested"):
                        cancel_event.set()
                        return
                except Exception:
                    continue

        thread = threading.Thread(target=_beat, daemon=True)
        thread.start()
        return stop_loop, thread

    def _run_local_checks(
        self,
        target_sha: str,
        run_dir: Path,
        required_checks: list[str] | None = None,
    ) -> list[CheckOutcome]:
        configured_names = {spec.name for spec in self.checks}
        missing_required = [
            CheckOutcome(
                name=req_name,
                status="not_run",
                summary="not configured in local launcher",
            )
            for req_name in (required_checks or [])
            if req_name not in configured_names
        ]
        if not self.checks:
            return missing_required

        check_cwd = self.worktree
        temp_wt: Path | None = None
        if self.isolated_check_worktree:
            temp_wt = run_dir / "check-worktree"
            proc = subprocess.run(
                [
                    "git",
                    "-C",
                    str(self.worktree),
                    "worktree",
                    "add",
                    "--detach",
                    str(temp_wt),
                    target_sha,
                ],
                capture_output=True,
                check=False,
            )
            if proc.returncode != 0:
                stderr = proc.stderr.decode("utf-8", errors="replace").strip()
                raise GitOperationError(f"failed to create isolated check worktree: {stderr}")
            check_cwd = temp_wt

        outcomes: list[CheckOutcome] = []
        tmp_dir = run_dir / "checks-tmp"
        tmp_dir.mkdir(exist_ok=True)
        env = sanitized_subprocess_env(
            {
                "TMPDIR": str(tmp_dir),
                "PYTHONPYCACHEPREFIX": str(run_dir / "checks-pycache"),
            }
        )
        try:
            for spec in self.checks:
                log_path = run_dir / f"check-{spec.name}.log"
                with log_path.open("wb") as log_f:
                    completed = subprocess.run(
                        list(spec.argv),
                        cwd=str(check_cwd),
                        env=env,
                        stdout=log_f,
                        stderr=subprocess.STDOUT,
                        check=False,
                    )
                status = "passed" if completed.returncode == 0 else "failed"
                outcomes.append(
                    CheckOutcome(
                        name=spec.name,
                        status=status,
                        summary=f"exit_code={completed.returncode}",
                        exit_code=completed.returncode,
                        log_path=str(log_path),
                    )
                )
        finally:
            if temp_wt is not None and temp_wt.exists():
                subprocess.run(
                    [
                        "git",
                        "-C",
                        str(self.worktree),
                        "worktree",
                        "remove",
                        "--force",
                        str(temp_wt),
                    ],
                    capture_output=True,
                    check=False,
                )
        return outcomes + missing_required

    def _execute_reviewer_turn(
        self, claim: dict[str, Any], run_dir: Path
    ) -> StepResult:
        attempt_id = claim["attempt_id"]
        turn_number = int(claim["turn_number"])
        head_sha = claim["head_sha"]

        prepare_reviewer_worktree(
            worktree=self.worktree,
            base_sha=claim["base_sha"],
            head_sha=head_sha,
            previous_sha=claim.get("previous_sha"),
            git_remote=self.git_remote,
        )
        required_checks = claim["session"].get("required_checks") or []
        check_outcomes = self._run_local_checks(head_sha, run_dir, required_checks)
        require_clean_worktree(self.worktree)
        if self.auto_push and self.git_remote:
            push_branch_commit(self.worktree, self.git_remote, head_sha)

        task_md = build_task_markdown(claim, check_outcomes=check_outcomes)
        cancel_event = threading.Event()
        stop_hb, hb_thread = self._start_heartbeat_loop(attempt_id, cancel_event)
        try:
            output = self.adapter.execute(
                AdapterInvocation(
                    session_id=self.session_id,
                    role="reviewer",
                    instance_id=self.instance_id,
                    worktree=self.worktree,
                    run_dir=run_dir,
                    schema_path=self.schema_path,
                    task_markdown=task_md,
                ),
                cancel_event=cancel_event,
            )
        except AdapterCancelledError:
            self.client.ack_stop(self.session_id, attempt_id)
            self._clear_journal()
            latest = self.client.get_session(self.session_id)
            return StepResult(
                session_status=latest["status"],
                done=latest["status"] in ("accepted", "stopped"),
                claimed=True,
                attempt_id=attempt_id,
            )
        finally:
            stop_hb.set()
            hb_thread.join(timeout=2.0)

        # Verify reviewer worktree stayed clean after tests and CLI; never erase files.
        require_clean_worktree(self.worktree)

        try:
            validated = validate_reviewer_result(output.raw_result)
            result_dict = validated.to_dict()
        except (ProtocolValidationError, SemanticRuleError) as exc:
            result_dict = {
                "decision": "needs_human",
                "summary": (
                    f"Ответ ревьюера противоречит правилам схемы ({exc}). "
                    f"Сырой ответ: {json.dumps(output.raw_result, ensure_ascii=False)}"
                ),
                "checks": [],
                "findings": [],
            }

        return self._persist_and_submit(
            turn_number=turn_number,
            attempt_id=attempt_id,
            result_dict=result_dict,
            start_sha=None,
            head_sha=head_sha,
            check_outcomes=check_outcomes,
        )

    def _execute_developer_turn(
        self, claim: dict[str, Any], run_dir: Path
    ) -> StepResult:
        attempt_id = claim["attempt_id"]
        turn_number = int(claim["turn_number"])
        start_sha = claim["start_sha"]

        if self.git_remote:
            fetch_commit_if_missing(self.worktree, self.git_remote, claim["base_sha"])
            fetch_commit_if_missing(self.worktree, self.git_remote, start_sha)
        actual_head = git_rev_parse(self.worktree, "HEAD")
        verify_is_ancestor(self.worktree, start_sha, actual_head)

        task_md = build_task_markdown(claim, check_outcomes=None)
        cancel_event = threading.Event()
        stop_hb, hb_thread = self._start_heartbeat_loop(attempt_id, cancel_event)
        try:
            output = self.adapter.execute(
                AdapterInvocation(
                    session_id=self.session_id,
                    role="developer",
                    instance_id=self.instance_id,
                    worktree=self.worktree,
                    run_dir=run_dir,
                    schema_path=self.schema_path,
                    task_markdown=task_md,
                ),
                cancel_event=cancel_event,
            )
        except AdapterCancelledError:
            self.client.ack_stop(self.session_id, attempt_id)
            self._clear_journal()
            latest = self.client.get_session(self.session_id)
            return StepResult(
                session_status=latest["status"],
                done=latest["status"] in ("accepted", "stopped"),
                claimed=True,
                attempt_id=attempt_id,
            )
        finally:
            stop_hb.set()
            hb_thread.join(timeout=2.0)

        try:
            dev_result = validate_developer_result(output.raw_result)
        except (ProtocolValidationError, SemanticRuleError) as exc:
            return self._persist_and_submit(
                turn_number=turn_number,
                attempt_id=attempt_id,
                result_dict={
                    "decision": "needs_human",
                    "summary": (
                        f"Ответ разработчика противоречит правилам схемы ({exc}). "
                        f"Сырой ответ: {json.dumps(output.raw_result, ensure_ascii=False)}"
                    ),
                    "checks": [],
                    "files": [],
                },
                start_sha=None,
                head_sha=git_rev_parse(self.worktree, "HEAD"),
                check_outcomes=[],
            )

        if dev_result.decision == "needs_human":
            return self._persist_and_submit(
                turn_number=turn_number,
                attempt_id=attempt_id,
                result_dict=dev_result.to_dict(),
                start_sha=None,
                head_sha=git_rev_parse(self.worktree, "HEAD"),
                check_outcomes=[],
            )

        # decision == "ready"
        try:
            head_sha = finalize_developer_worktree(
                worktree=self.worktree,
                base_sha=claim["base_sha"],
                start_sha=start_sha,
                previous_sha=claim.get("previous_sha"),
                declared_files=dev_result.files,
                auto_commit=self.auto_commit,
                commit_message=f"xreview round {claim['round_number'] + 1}: {dev_result.summary[:72]}",
            )
        except (FileListMismatchError, DirtyWorktreeError, GitOperationError) as exc:
            return self._persist_and_submit(
                turn_number=turn_number,
                attempt_id=attempt_id,
                result_dict={
                    "decision": "needs_human",
                    "summary": f"Не удалось подтвердить состояние Git после хода разработчика: {exc}",
                    "checks": list(dev_result.checks),
                    "files": list(dev_result.files),
                },
                start_sha=None,
                head_sha=git_rev_parse(self.worktree, "HEAD"),
                check_outcomes=[],
            )

        if self.after_commit_hook is not None:
            self.after_commit_hook(head_sha)

        required_checks = claim["session"].get("required_checks") or []
        check_outcomes = self._run_local_checks(head_sha, run_dir, required_checks)
        require_clean_worktree(self.worktree)
        if self.auto_push and self.git_remote:
            push_branch_commit(self.worktree, self.git_remote, head_sha)

        return self._persist_and_submit(
            turn_number=turn_number,
            attempt_id=attempt_id,
            result_dict=dev_result.to_dict(),
            start_sha=start_sha,
            head_sha=head_sha,
            check_outcomes=check_outcomes,
        )

    def _persist_and_submit(
        self,
        turn_number: int,
        attempt_id: str,
        result_dict: dict[str, Any],
        start_sha: str | None,
        head_sha: str | None,
        check_outcomes: list[CheckOutcome],
    ) -> StepResult:
        submit_req_id = f"sub-{uuid.uuid4().hex}"
        outcomes_dicts = [item.to_dict() for item in check_outcomes]
        self._write_journal(
            {
                "stage": "ready_to_submit",
                "attempt_id": attempt_id,
                "turn_number": turn_number,
                "submit_request_id": submit_req_id,
                "submit_payload": {
                    "turn_number": turn_number,
                    "attempt_id": attempt_id,
                    "result": result_dict,
                    "start_sha": start_sha,
                    "head_sha": head_sha,
                    "check_outcomes": outcomes_dicts,
                },
            }
        )
        try:
            receipt = self.client.submit(
                session_id=self.session_id,
                turn_number=turn_number,
                attempt_id=attempt_id,
                result=result_dict,
                start_sha=start_sha,
                head_sha=head_sha,
                check_outcomes=outcomes_dicts,
                request_id=submit_req_id,
            )
        except RemoteAPIError as exc:
            if exc.status == 409 and exc.code in ("session_closed", "attempt_not_active"):
                self._clear_journal()
                latest = self.client.get_session(self.session_id)
                if latest.get("stop_ack_attempt_id") == attempt_id:
                    self.client.ack_stop(self.session_id, attempt_id)
                    latest = self.client.get_session(self.session_id)
                return StepResult(
                    session_status=latest["status"],
                    done=latest["status"] in ("accepted", "stopped"),
                    claimed=True,
                    attempt_id=attempt_id,
                )
            raise

        self._clear_journal()
        next_status = receipt["session"]["status"]
        self._last_seen_version = int(receipt["session"]["state_version"])
        return StepResult(
            session_status=next_status,
            done=next_status in ("accepted", "stopped"),
            claimed=True,
            submitted_decision=receipt["decision"],
            attempt_id=attempt_id,
        )


def _parse_check_spec(raw: str) -> LocalCheckSpec:
    if "::" not in raw:
        raise ValueError(f"check spec must have format 'name::command': {raw!r}")
    name, cmd = raw.split("::", 1)
    argv = tuple(shlex.split(cmd))
    if not name.strip() or not argv:
        raise ValueError(f"invalid check spec: {raw!r}")
    return LocalCheckSpec(name=name.strip(), argv=argv)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Run external cross-review role launcher")
    parser.add_argument("--server", default=None, help="Server base URL (or saved ~/.config/xreview/config.json)")
    parser.add_argument("--session", required=True, help="Session ID")
    parser.add_argument("--role", required=True, choices=sorted(ROLES))
    parser.add_argument("--token-file", help="Defaults to ~/.config/xreview/sessions/<session>/<role>.token")
    parser.add_argument("--worktree", required=True, help="Path to role git worktree")
    parser.add_argument("--state-dir", help="Defaults to ~/.config/xreview/state/<session>-<role>-<instance>")
    parser.add_argument("--instance-id", default="default", help="Client instance identifier")
    parser.add_argument("--adapter", choices=["codex", "script"], default="codex")
    parser.add_argument("--codex-bin", default="codex", help="Codex CLI binary name or path")
    parser.add_argument("--script-cmd", help="Command string when --adapter=script")
    parser.add_argument("--auto-commit", action="store_true", help="Allow single auto-commit on developer branch")
    parser.add_argument("--auto-push", action="store_true", help="Push developer branch commit to remote before submit")
    parser.add_argument("--git-remote", help="Git remote for fetching/pushing commits across machines (e.g. origin)")
    parser.add_argument("--check", action="append", default=[], help="Local check 'name::command'")
    parser.add_argument("--isolated-check-worktree", action="store_true")
    parser.add_argument("--once", action="store_true", help="Run a single step instead of looping")
    args = parser.parse_args(argv)

    logging.basicConfig(
        level=logging.INFO,
        format="%(asctime)s %(levelname)s %(name)s %(message)s",
    )
    cfg_dir = default_config_dir()
    server_url = resolve_server_url(args.server, cfg_dir)
    tok_path = resolve_role_token_file(args.token_file, args.session, args.role, cfg_dir)
    token = tok_path.read_text(encoding="utf-8").strip()
    client = ReviewClient(base_url=server_url, token=token)
    state_dir = (
        Path(args.state_dir).expanduser().resolve()
        if args.state_dir
        else (cfg_dir / "state" / f"{args.session}-{args.role}-{args.instance_id}").resolve()
    )

    adapter: TurnAdapter
    if args.adapter == "codex":
        adapter = CodexExecAdapter(
            threads_file=state_dir / "threads.json",
            codex_bin=args.codex_bin,
        )
    else:
        if not args.script_cmd:
            parser.error("--script-cmd is required when --adapter=script")
        adapter = CommandScriptAdapter(shlex.split(args.script_cmd))

    checks = [_parse_check_spec(item) for item in args.check]
    launcher = RoleLauncher(
        client=client,
        session_id=args.session,
        role=args.role,
        worktree=Path(args.worktree),
        state_dir=state_dir,
        adapter=adapter,
        instance_id=args.instance_id,
        auto_commit=args.auto_commit,
        auto_push=args.auto_push,
        git_remote=args.git_remote,
        checks=checks,
        isolated_check_worktree=args.isolated_check_worktree,
    )
    if args.once:
        res = launcher.step(wait_if_idle=False)
    else:
        res = launcher.run_until_done()
    print(json.dumps(res.__dict__, ensure_ascii=False))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
