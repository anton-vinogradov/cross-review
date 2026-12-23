"""CLI helper for creating sessions and participating from an interactive chat (Mode A)."""

from __future__ import annotations

import argparse
import json
import os
from pathlib import Path
import sys
import time
from typing import Any
from urllib.parse import urlparse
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


def default_config_dir() -> Path:
    raw = os.environ.get("XREVIEW_CONFIG_DIR", "~/.config/xreview")
    return Path(raw).expanduser().resolve()


def load_saved_server_url(config_dir: Path | None = None) -> str | None:
    cfg_file = (config_dir or default_config_dir()) / "config.json"
    if not cfg_file.exists():
        return None
    try:
        data = json.loads(cfg_file.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return None
    server = data.get("server") if isinstance(data, dict) else None
    return server.strip() if isinstance(server, str) and server.strip() else None


def resolve_server_url(explicit_server: str | None, config_dir: Path | None = None) -> str:
    if explicit_server and explicit_server.strip():
        return explicit_server.strip().rstrip("/")
    env_server = os.environ.get("XREVIEW_SERVER", "").strip()
    if env_server:
        return env_server.rstrip("/")
    saved = load_saved_server_url(config_dir)
    if saved:
        return saved.rstrip("/")
    return "http://127.0.0.1:8765"


def resolve_role_token_file(
    explicit_token_file: str | None,
    session_id: str,
    role: str,
    config_dir: Path | None = None,
) -> Path:
    if explicit_token_file:
        return Path(explicit_token_file).expanduser().resolve()
    base = config_dir or default_config_dir()
    return base / "sessions" / session_id / f"{role}.token"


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


def cmd_configure(args: argparse.Namespace) -> int:
    parsed = urlparse(args.server.strip())
    if parsed.scheme not in ("http", "https") or not parsed.netloc:
        raise ValueError(f"server URL must include http:// or https:// and host: {args.server!r}")
    cfg_dir = default_config_dir()
    cfg_dir.mkdir(parents=True, exist_ok=True)
    os.chmod(cfg_dir, 0o700)
    cfg_path = cfg_dir / "config.json"
    clean_url = args.server.strip().rstrip("/")
    _write_private_json(cfg_path, {"server": clean_url})
    return cmd_show_config(args)


def cmd_show_config(args: argparse.Namespace) -> int:
    cfg_dir = default_config_dir()
    admin_tok = Path(args.admin_token_file).expanduser().resolve() if getattr(args, "admin_token_file", None) else (cfg_dir / "admin.token")
    info = {
        "server": resolve_server_url(getattr(args, "server", None), cfg_dir),
        "config_dir": str(cfg_dir),
        "config_file": str(cfg_dir / "config.json"),
        "admin_token_file": str(admin_tok),
        "admin_token_present": admin_tok.is_file(),
        "secrets_dir": str(cfg_dir / "sessions"),
    }
    print(json.dumps(info, ensure_ascii=False, indent=2))
    return 0


def cmd_status(args: argparse.Namespace) -> int:
    cfg_dir = default_config_dir()
    server_url = resolve_server_url(args.server, cfg_dir)
    token: str | None = None
    if args.token_file:
        token = Path(args.token_file).expanduser().read_text(encoding="utf-8").strip()
    else:
        for candidate in (
            cfg_dir / "sessions" / args.session / "human.token",
            cfg_dir / "sessions" / args.session / "developer.token",
            cfg_dir / "sessions" / args.session / "reviewer.token",
            cfg_dir / "admin.token",
        ):
            if candidate.is_file():
                token = candidate.read_text(encoding="utf-8").strip()
                break
    client = ReviewClient(base_url=server_url, token=token)
    session = client.get_session(args.session)
    print(json.dumps(session, ensure_ascii=False, indent=2))
    return 0


def cmd_create_session(args: argparse.Namespace) -> int:
    cfg_dir = default_config_dir()
    server_url = resolve_server_url(args.server, cfg_dir)
    admin_tok_path = (
        Path(args.admin_token_file).expanduser().resolve()
        if args.admin_token_file
        else (cfg_dir / "admin.token")
    )
    secrets_root = (
        Path(args.secrets_dir).expanduser().resolve()
        if args.secrets_dir
        else (cfg_dir / "sessions")
    )
    admin_token = admin_tok_path.read_text(encoding="utf-8").strip()
    repo_path = Path(args.repo).resolve()
    base_sha = git_rev_parse(repo_path, args.base_rev)
    initial_head_sha = git_rev_parse(repo_path, args.head_rev)
    verify_is_ancestor(repo_path, base_sha, initial_head_sha)

    client = ReviewClient(base_url=server_url)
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
    out_dir = secrets_root / session["session_id"]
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
        "dashboard_url": f"{server_url}/#session={session['session_id']}",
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
    cfg_dir = default_config_dir()
    server_url = resolve_server_url(args.server, cfg_dir)
    tok_path = resolve_role_token_file(args.token_file, args.session, args.role, cfg_dir)
    token = tok_path.read_text(encoding="utf-8").strip()
    client = ReviewClient(base_url=server_url, token=token)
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
    cfg_dir = default_config_dir()
    server_url = resolve_server_url(args.server, cfg_dir)
    tok_path = resolve_role_token_file(args.token_file, args.session, args.role, cfg_dir)
    token = tok_path.read_text(encoding="utf-8").strip()
    client = ReviewClient(base_url=server_url, token=token)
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
    common = argparse.ArgumentParser(add_help=False)
    common.add_argument(
        "--server",
        dest="sub_server",
        default=None,
        help="Review server base URL",
    )

    parser = argparse.ArgumentParser(description="Cross-review CLI helper")
    parser.add_argument("--server", default=None, help="Review server base URL")
    sub = parser.add_subparsers(dest="cmd", required=True)

    p_cfg = sub.add_parser("configure")
    p_cfg.add_argument("--server", dest="cfg_server", required=True, help="Save default server URL to ~/.config/xreview/config.json")

    p_show = sub.add_parser("show-config", parents=[common])
    p_show.add_argument("--admin-token-file")

    p_stat = sub.add_parser("status", parents=[common])
    p_stat.add_argument("--session", required=True)
    p_stat.add_argument("--token-file")

    p_create = sub.add_parser("create-session", parents=[common])
    p_create.add_argument("--admin-token-file", help="Defaults to ~/.config/xreview/admin.token")
    p_create.add_argument("--secrets-dir", help="Defaults to ~/.config/xreview/sessions")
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

    p_wait = sub.add_parser("wait", parents=[common])
    p_wait.add_argument("--session", required=True)
    p_wait.add_argument("--role", required=True, choices=sorted(ROLES))
    p_wait.add_argument("--token-file", help="Defaults to ~/.config/xreview/sessions/<session>/<role>.token")
    p_wait.add_argument("--claim", action="store_true")
    p_wait.add_argument("--receipt-file")

    p_sub = sub.add_parser("submit", parents=[common])
    p_sub.add_argument("--session", required=True)
    p_sub.add_argument("--role", required=True, choices=sorted(ROLES))
    p_sub.add_argument("--token-file", help="Defaults to ~/.config/xreview/sessions/<session>/<role>.token")
    p_sub.add_argument("--worktree", required=True)
    p_sub.add_argument("--result-file", help="Read JSON result from file instead of stdin")
    p_sub.add_argument("--claim-file", help="Existing claim receipt JSON")
    p_sub.add_argument("--receipt-file", help="Where to save durable submit receipt JSON")
    p_sub.add_argument("--request-id")
    p_sub.add_argument("--auto-push", action="store_true", help="Push branch commit to remote before submitting")
    p_sub.add_argument("--git-remote", default="origin", help="Git remote name (default: origin)")
    p_sub.add_argument("--wait", action="store_true", help="Wait for next turn after confirming submit")

    args = parser.parse_args(argv)
    if args.cmd == "configure":
        args.server = args.cfg_server
        return cmd_configure(args)
    if getattr(args, "sub_server", None):
        args.server = args.sub_server
    if args.cmd == "show-config":
        return cmd_show_config(args)
    if args.cmd == "status":
        return cmd_status(args)
    if args.cmd == "create-session":
        return cmd_create_session(args)
    if args.cmd == "wait":
        return cmd_wait(args)
    if args.cmd == "submit":
        return cmd_submit(args)
    return 1


if __name__ == "__main__":
    raise SystemExit(main())
