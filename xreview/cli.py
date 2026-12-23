"""CLI helper for creating sessions and participating from an interactive chat (Mode A)."""

from __future__ import annotations

import argparse
import json
import os
from pathlib import Path
import sys
import time
from typing import Any
import uuid

from .adapters import build_task_markdown
from .client import NetworkTransportError, ReviewClient
from .git_ops import (
    git_rev_parse,
    push_branch_commit,
    require_clean_worktree,
    verify_is_ancestor,
)
from .validation import ROLES, validate_developer_result, validate_reviewer_result


def _write_private_json(path: Path, payload: dict[str, Any]) -> None:
    resolved = path.resolve()
    resolved.parent.mkdir(parents=True, exist_ok=True)
    resolved.write_text(
        json.dumps(payload, ensure_ascii=False, indent=2) + "\n",
        encoding="utf-8",
    )
    os.chmod(resolved, 0o600)
def _write_secret_file(path: Path, secret: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(secret + "\n", encoding="utf-8")
    os.chmod(path, 0o600)


def cmd_create_session(args: argparse.Namespace) -> int:
    admin_token = Path(args.admin_token_file).read_text(encoding="utf-8").strip()
    repo_path = Path(args.repo).resolve()
    base_sha = git_rev_parse(repo_path, args.base_rev)
    initial_head_sha = git_rev_parse(repo_path, args.head_rev)
    verify_is_ancestor(repo_path, base_sha, initial_head_sha)

    client = ReviewClient(base_url=args.server)
    created = client.create_session(
        payload={
            "session_id": args.session_id,
            "title": args.title,
            "goal": args.goal,
            "repo_path": str(repo_path),
            "base_sha": base_sha,
            "initial_head_sha": initial_head_sha,
            "developer_client": args.developer_client,
            "reviewer_client": args.reviewer_client,
            "max_rounds": args.max_rounds,
            "required_checks": args.required_check or [],
        },
        admin_token=admin_token,
    )
    session = created["session"]
    tokens = created["tokens"]
    out_dir = Path(args.secrets_dir).resolve() / session["session_id"]
    out_dir.mkdir(parents=True, exist_ok=True)
    os.chmod(out_dir, 0o700)

    dev_tok_file = out_dir / "developer.token"
    rev_tok_file = out_dir / "reviewer.token"
    hum_tok_file = out_dir / "human.token"
    _write_secret_file(dev_tok_file, tokens["developer"])
    _write_secret_file(rev_tok_file, tokens["reviewer"])
    _write_secret_file(hum_tok_file, tokens["human"])

    summary = {
        "session_id": session["session_id"],
        "status": session["status"],
        "base_sha": base_sha,
        "initial_head_sha": initial_head_sha,
        "dashboard_url": f"{args.server.rstrip('/')}/#session={session['session_id']}",
        "token_files": {
            "developer": str(dev_tok_file),
            "reviewer": str(rev_tok_file),
            "human": str(hum_tok_file),
        },
    }
    print(json.dumps(summary, ensure_ascii=False, indent=2))
    return 0


def wait_for_role_or_terminal(
    client: ReviewClient,
    session_id: str,
    role: str,
    timeout_per_poll_sec: float = 25.0,
) -> dict[str, Any]:
    last_version = 0
    expected_status = f"{role}_turn"
    while True:
        try:
            session = client.wait(
                session_id,
                after_version=last_version,
                timeout_sec=timeout_per_poll_sec,
            )
            last_version = int(session["state_version"])
            if session["status"] in ("accepted", "stopped"):
                return session
            if session["status"] == expected_status and not session["paused"]:
                return session
        except NetworkTransportError:
            time.sleep(1.0)


def cmd_wait(args: argparse.Namespace) -> int:
    token = Path(args.token_file).read_text(encoding="utf-8").strip()
    client = ReviewClient(base_url=args.server, token=token)
    session = wait_for_role_or_terminal(client, args.session, args.role)
    if args.claim and session["status"] == f"{args.role}_turn":
        claim = client.claim(args.session, turn_number=int(session["turn_number"]))
        if args.receipt_file:
            _write_private_json(Path(args.receipt_file), claim)
        print(build_task_markdown(claim), end="")
        return 0
    print(json.dumps(session, ensure_ascii=False, indent=2))
    return 0


def cmd_submit(args: argparse.Namespace) -> int:
    """Submit a turn from an open chat, durably confirming submit BEFORE optional waiting."""
    token = Path(args.token_file).read_text(encoding="utf-8").strip()
    client = ReviewClient(base_url=args.server, token=token)
    worktree = Path(args.worktree).resolve()

    raw_input = (
        Path(args.result_file).read_text(encoding="utf-8")
        if args.result_file
        else sys.stdin.read()
    )
    parsed_result = json.loads(raw_input)

    session = client.get_session(args.session)
    if args.claim_file and Path(args.claim_file).exists():
        claim = json.loads(Path(args.claim_file).read_text(encoding="utf-8"))
    else:
        claim = client.claim(args.session, turn_number=int(session["turn_number"]))

    if args.role == "developer":
        dev_res = validate_developer_result(parsed_result)
        head_sha = git_rev_parse(worktree, "HEAD")
        start_sha: str | None = None
        if dev_res.decision == "ready":
            require_clean_worktree(worktree)
            verify_is_ancestor(worktree, claim["base_sha"], head_sha)
            verify_is_ancestor(worktree, claim["start_sha"], head_sha)
            if head_sha == claim["base_sha"] or (
                claim.get("previous_sha") is not None and head_sha == claim["start_sha"]
            ):
                raise ValueError("ready submission requires a new commit beyond previous round")
            if args.auto_push:
                push_branch_commit(worktree, args.git_remote, head_sha)
            start_sha = claim["start_sha"]
        payload_result = dev_res.to_dict()
    else:
        rev_res = validate_reviewer_result(parsed_result)
        require_clean_worktree(worktree)
        head_sha = claim["head_sha"]
        start_sha = None
        payload_result = rev_res.to_dict()

    submit_req_id = args.request_id or f"cli-sub-{uuid.uuid4().hex}"
    receipt = client.submit(
        session_id=args.session,
        turn_number=int(claim["turn_number"]),
        attempt_id=claim["attempt_id"],
        result=payload_result,
        start_sha=start_sha,
        head_sha=head_sha,
        request_id=submit_req_id,
    )

    # Confirm submit separately and durably BEFORE starting any wait loop.
    if args.receipt_file:
        _write_private_json(Path(args.receipt_file), receipt)
    print(
        json.dumps(
            {
                "event": "submit_confirmed",
                "session_id": args.session,
                "submitted_turn": receipt["submitted_turn"],
                "decision": receipt["decision"],
                "head_sha": receipt["head_sha"],
                "next_status": receipt["next_status"],
                "request_id": submit_req_id,
            },
            ensure_ascii=False,
        ),
        flush=True,
    )

    if not args.wait or receipt["next_status"] in ("accepted", "stopped"):
        return 0

    next_session = wait_for_role_or_terminal(client, args.session, args.role)
    print(json.dumps({"event": "turn_ready", "session": next_session}, ensure_ascii=False))
    return 0


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Cross-review CLI helper")
    parser.add_argument("--server", default="http://127.0.0.1:8765")
    sub = parser.add_subparsers(dest="cmd", required=True)

    p_create = sub.add_parser("create-session")
    p_create.add_argument("--admin-token-file", required=True)
    p_create.add_argument("--secrets-dir", required=True)
    p_create.add_argument("--session-id")
    p_create.add_argument("--title", required=True)
    p_create.add_argument("--goal", required=True)
    p_create.add_argument("--repo", required=True)
    p_create.add_argument("--base-rev", required=True)
    p_create.add_argument("--head-rev", default="HEAD")
    p_create.add_argument("--developer-client", default="antigravity")
    p_create.add_argument("--reviewer-client", default="codex")
    p_create.add_argument("--max-rounds", type=int, default=3)
    p_create.add_argument("--required-check", action="append")

    p_wait = sub.add_parser("wait")
    p_wait.add_argument("--session", required=True)
    p_wait.add_argument("--role", required=True, choices=sorted(ROLES))
    p_wait.add_argument("--token-file", required=True)
    p_wait.add_argument("--claim", action="store_true")
    p_wait.add_argument("--receipt-file")

    p_sub = sub.add_parser("submit")
    p_sub.add_argument("--session", required=True)
    p_sub.add_argument("--role", required=True, choices=sorted(ROLES))
    p_sub.add_argument("--token-file", required=True)
    p_sub.add_argument("--worktree", required=True)
    p_sub.add_argument("--result-file", help="Read JSON result from file instead of stdin")
    p_sub.add_argument("--claim-file", help="Existing claim receipt JSON")
    p_sub.add_argument("--receipt-file", help="Where to save durable submit receipt JSON")
    p_sub.add_argument("--request-id")
    p_sub.add_argument("--auto-push", action="store_true", help="Push branch commit to remote before submitting")
    p_sub.add_argument("--git-remote", default="origin", help="Git remote name (default: origin)")
    p_sub.add_argument("--wait", action="store_true", help="Wait for next turn after confirming submit")

    args = parser.parse_args(argv)
    if args.cmd == "create-session":
        return cmd_create_session(args)
    if args.cmd == "wait":
        return cmd_wait(args)
    if args.cmd == "submit":
        return cmd_submit(args)
    return 1


if __name__ == "__main__":
    raise SystemExit(main())
