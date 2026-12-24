"""CLI helper for creating Cross-Review chat rooms, joining by link, sending turns, and listening via SSE."""

from __future__ import annotations

import argparse
import json
import os
from pathlib import Path
import re
import sys
from typing import Any
from urllib.parse import urlparse
import uuid

from .client import ReviewClient
from .store import ROLE_CHOICES, normalize_role

ROOM_URL_PATH_RE = re.compile(r"^/(?:r|api/rooms)/([A-Za-z0-9._-]{2,64})/?$")


def default_config_dir() -> Path:
    raw = os.environ.get("XREVIEW_CONFIG_DIR", "~/.config/xreview")
    return Path(raw).expanduser().resolve()


def load_saved_server_url(config_dir: Path | None = None) -> str | None:
    cfg_file = (config_dir or default_config_dir()) / "config.json"
    try:
        raw_text = cfg_file.read_text(encoding="utf-8")
    except FileNotFoundError:
        return None
    except PermissionError as exc:
        raise PermissionError(
            f"sandbox blocked reading {cfg_file}; run xreview.cli outside the sandbox or pass --server <url>"
        ) from exc
    except OSError:
        return None
    try:
        data = json.loads(raw_text)
    except json.JSONDecodeError:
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


def parse_room_target(
    target: str,
    explicit_server: str | None = None,
    config_dir: Path | None = None,
) -> tuple[str, str]:
    """Accept either a bare room_id or a full room URL (`http://host:8765/r/<id>`)."""
    raw = target.strip()
    if raw.startswith(("http://", "https://")):
        parsed = urlparse(raw)
        if not parsed.netloc:
            raise ValueError(f"invalid room URL: {target!r}")
        match = ROOM_URL_PATH_RE.match(parsed.path)
        if not match:
            raise ValueError(f"expected room URL ending with /r/<room_id>: {target!r}")
        url_server = f"{parsed.scheme}://{parsed.netloc}"
        server_url = (
            explicit_server.strip().rstrip("/")
            if (explicit_server and explicit_server.strip())
            else url_server
        )
        return server_url, match.group(1)
    return resolve_server_url(explicit_server, config_dir), raw


def load_auth_token(
    explicit_token_file: str | None = None,
    config_dir: Path | None = None,
) -> str | None:
    if explicit_token_file:
        return Path(explicit_token_file).expanduser().resolve().read_text(encoding="utf-8").strip()
    default_tok = (config_dir or default_config_dir()) / "admin.token"
    try:
        return default_tok.read_text(encoding="utf-8").strip() or None
    except (FileNotFoundError, PermissionError, OSError):
        return None


def _write_private_json(path: Path, payload: dict[str, Any]) -> None:
    resolved = path.resolve()
    resolved.parent.mkdir(parents=True, exist_ok=True)
    resolved.write_text(
        json.dumps(payload, ensure_ascii=False, indent=2) + "\n",
        encoding="utf-8",
    )
    os.chmod(resolved, 0o600)


def _read_details(args: argparse.Namespace) -> str:
    if getattr(args, "details", None) is not None:
        return str(args.details)
    if getattr(args, "details_file", None):
        return Path(args.details_file).expanduser().read_text(encoding="utf-8")
    if getattr(args, "read_stdin", False) or not sys.stdin.isatty():
        return sys.stdin.read()
    return ""


def cmd_configure(args: argparse.Namespace) -> int:
    parsed = urlparse(args.server.strip())
    if parsed.scheme not in ("http", "https") or not parsed.netloc:
        raise ValueError(f"server URL must include http:// or https:// and host: {args.server!r}")
    cfg_dir = default_config_dir()
    cfg_dir.mkdir(parents=True, exist_ok=True)
    os.chmod(cfg_dir, 0o700)
    clean_url = args.server.strip().rstrip("/")
    _write_private_json(cfg_dir / "config.json", {"server": clean_url})
    return cmd_show_config(args)


def cmd_show_config(args: argparse.Namespace) -> int:
    cfg_dir = default_config_dir()
    admin_tok = (
        Path(args.token_file).expanduser().resolve()
        if getattr(args, "token_file", None)
        else (cfg_dir / "admin.token")
    )
    tok_present = False
    try:
        os.stat(admin_tok)
        tok_present = True
    except (FileNotFoundError, PermissionError, OSError):
        tok_present = False

    info = {
        "server": resolve_server_url(getattr(args, "server", None), cfg_dir),
        "config_dir": str(cfg_dir),
        "config_file": str(cfg_dir / "config.json"),
        "token_optional": True,
        "admin_token_present": tok_present,
    }
    print(json.dumps(info, ensure_ascii=False, indent=2))
    return 0


def cmd_start(args: argparse.Namespace) -> int:
    cfg_dir = default_config_dir()
    server_url = resolve_server_url(args.server, cfg_dir)
    token = load_auth_token(args.token_file, cfg_dir)
    client = ReviewClient(base_url=server_url, token=token)

    initial_turn: dict[str, Any] | None = None
    if args.summary or args.next:
        if not (args.summary and args.next):
            raise ValueError("--summary and --next must be provided together for an initial turn")
        initial_turn = {
            "action": args.action or "review",
            "summary_primary": args.summary,
            "summary_next": args.next,
            "details": _read_details(args),
            "request_id": args.request_id or f"init-{uuid.uuid4().hex}",
        }

    room = client.create_room(
        title=args.title,
        developer_client=args.client,
        reviewer_client=args.reviewer or "",
        room_id=args.room_id,
        initial_turn=initial_turn,
    )
    room_url = f"{server_url}/r/{room['room_id']}"
    print(
        json.dumps(
            {
                "event": "room_created",
                "room_id": room["room_id"],
                "room_url": room_url,
                "ball": room["ball"],
                "room": room,
            },
            ensure_ascii=False,
            indent=2,
        ),
        flush=True,
    )

    if args.listen and room["ball"] == "reviewer":
        ready_room = client.listen_for_ball(
            room["room_id"],
            role="developer",
            overall_timeout_sec=args.timeout,
        )
        print(
            json.dumps(
                {"event": "ball_ready", "room_url": room_url, "room": ready_room},
                ensure_ascii=False,
                indent=2,
            ),
            flush=True,
        )
    return 0


def cmd_join(args: argparse.Namespace) -> int:
    cfg_dir = default_config_dir()
    server_url, room_id = parse_room_target(args.room, args.server, cfg_dir)
    token = load_auth_token(args.token_file, cfg_dir)
    client = ReviewClient(base_url=server_url, token=token)

    canonical_role = normalize_role(args.role, "role")
    joined = client.join_room(room_id, client_name=args.client, role=canonical_role)
    room = joined["room"]
    role = joined["role"]
    room_url = f"{server_url}/r/{room_id}"
    actionable = {role, "done", "operator_dev", "operator_rev"}

    if not args.listen or room["ball"] in actionable:
        print(
            json.dumps(
                {
                    "event": "joined",
                    "role": role,
                    "room_id": room_id,
                    "room_url": room_url,
                    "ball": room["ball"],
                    "room": room,
                },
                ensure_ascii=False,
                indent=2,
            ),
            flush=True,
        )
        return 0

    print(
        json.dumps(
            {
                "event": "joined_waiting_sse",
                "role": role,
                "room_id": room_id,
                "room_url": room_url,
                "ball": room["ball"],
            },
            ensure_ascii=False,
        ),
        flush=True,
    )
    ready_room = client.listen_for_ball(
        room_id,
        role=role,
        overall_timeout_sec=args.timeout,
    )
    print(
        json.dumps(
            {"event": "ball_ready", "role": role, "room_url": room_url, "room": ready_room},
            ensure_ascii=False,
            indent=2,
        ),
        flush=True,
    )
    return 0


def cmd_send(args: argparse.Namespace) -> int:
    cfg_dir = default_config_dir()
    server_url, room_id = parse_room_target(args.room, args.server, cfg_dir)
    token = load_auth_token(args.token_file, cfg_dir)
    client = ReviewClient(base_url=server_url, token=token)

    canonical_role = normalize_role(args.role, "role")
    details = _read_details(args)
    req_id = args.request_id or f"cli-{uuid.uuid4().hex}"
    res = client.send_turn(
        room_id=room_id,
        actor=canonical_role,
        summary_primary=args.summary,
        summary_next=args.next,
        details=details,
        action=args.action,
        client_name=args.client,
        request_id=req_id,
    )
    room = res["room"]
    turn = res["turn"]
    room_url = f"{server_url}/r/{room_id}"

    # Confirm turn durability BEFORE entering optional SSE wait.
    print(
        json.dumps(
            {
                "event": "turn_sent",
                "room_id": room_id,
                "room_url": room_url,
                "seq": turn["seq"],
                "action": turn["action"],
                "ball": room["ball"],
                "request_id": req_id,
            },
            ensure_ascii=False,
        ),
        flush=True,
    )

    actionable_or_paused = {canonical_role, "done", "operator_dev", "operator_rev"}
    if not args.listen or room["ball"] in actionable_or_paused:
        return 0

    ready_room = client.listen_for_ball(
        room_id,
        role=canonical_role,
        overall_timeout_sec=args.timeout,
    )
    print(
        json.dumps(
            {"event": "ball_ready", "room_url": room_url, "room": ready_room},
            ensure_ascii=False,
            indent=2,
        ),
        flush=True,
    )
    return 0


def cmd_listen(args: argparse.Namespace) -> int:
    cfg_dir = default_config_dir()
    server_url, room_id = parse_room_target(args.room, args.server, cfg_dir)
    token = load_auth_token(args.token_file, cfg_dir)
    client = ReviewClient(base_url=server_url, token=token)
    room_url = f"{server_url}/r/{room_id}"

    ready_room = client.listen_for_ball(
        room_id,
        role=args.role,
        overall_timeout_sec=args.timeout,
    )
    print(
        json.dumps(
            {"event": "ball_ready", "room_url": room_url, "room": ready_room},
            ensure_ascii=False,
            indent=2,
        ),
        flush=True,
    )
    return 0


def cmd_status(args: argparse.Namespace) -> int:
    cfg_dir = default_config_dir()
    target = args.room_arg or args.room_opt
    token = load_auth_token(args.token_file, cfg_dir)

    if target:
        server_url, room_id = parse_room_target(target, args.server, cfg_dir)
        client = ReviewClient(base_url=server_url, token=token)
        room = client.get_room(room_id)
        print(
            json.dumps(
                {"room_url": f"{server_url}/r/{room_id}", "room": room},
                ensure_ascii=False,
                indent=2,
            )
        )
        return 0

    server_url = resolve_server_url(args.server, cfg_dir)
    client = ReviewClient(base_url=server_url, token=token)
    rooms = client.list_rooms()
    print(json.dumps({"server": server_url, "rooms": rooms}, ensure_ascii=False, indent=2))
    return 0


def main(argv: list[str] | None = None) -> int:
    common = argparse.ArgumentParser(add_help=False)
    common.add_argument("--server", dest="sub_server", default=None, help="Review server base URL")
    common.add_argument("--token-file", "--admin-token-file", dest="token_file", default=None)

    parser = argparse.ArgumentParser(description="Cross-Review CLI")
    parser.add_argument("--server", default=None, help="Review server base URL")
    sub = parser.add_subparsers(dest="cmd", required=True)

    p_cfg = sub.add_parser("configure")
    p_cfg.add_argument("--server", dest="cfg_server", required=True)

    sub.add_parser("show-config", parents=[common])

    p_start = sub.add_parser("start", parents=[common])
    p_start.add_argument("--title", required=True, help="Short task title shown in the room list")
    p_start.add_argument("--client", default="Antigravity", help="Author model/chat name")
    p_start.add_argument("--reviewer", default="", help="Optional reviewer name if already known")
    p_start.add_argument("--room-id", default=None, help="Optional custom room slug")
    p_start.add_argument("--summary", default=None, help="Optional 1-line summary of first step done")
    p_start.add_argument("--next", default=None, help="Optional 1-line summary of what remains")
    p_start.add_argument("--action", choices=["review", "ask_operator", "done"], default=None)
    p_start.add_argument("--details", default=None, help="Technical message for reviewer")
    p_start.add_argument("--details-file", default=None, help="Read technical message from file")
    p_start.add_argument("--stdin", dest="read_stdin", action="store_true")
    p_start.add_argument("--request-id", default=None)
    p_start.add_argument("--listen", action="store_true", help="Listen on SSE stream after sending first step")
    p_start.add_argument("--timeout", type=float, default=None)

    p_join = sub.add_parser("join", parents=[common])
    p_join.add_argument("room", help="Room URL (http://.../r/<id>) or room_id")
    p_join.add_argument("--client", default="Codex", help="Your model/chat name")
    p_join.add_argument("--role", choices=ROLE_CHOICES, default="reviewer")
    p_join.add_argument("--listen", action="store_true", help="Wait via SSE if ball is still with partner")
    p_join.add_argument("--timeout", type=float, default=None)

    p_send = sub.add_parser("send", parents=[common])
    p_send.add_argument("--room", required=True, help="Room URL or room_id")
    p_send.add_argument("--role", required=True, choices=ROLE_CHOICES)
    p_send.add_argument("--summary", required=True, help="1-line human summary: what was done or reviewed")
    p_send.add_argument("--next", required=True, help="1-line human summary: what remains or next review point")
    p_send.add_argument("--action", choices=["review", "return", "ask_operator", "done"], default=None)
    p_send.add_argument("--client", default=None, help="Optional client display name")
    p_send.add_argument("--details", default=None, help="Technical details for partner model")
    p_send.add_argument("--details-file", default=None, help="Read technical details from file")
    p_send.add_argument("--stdin", dest="read_stdin", action="store_true")
    p_send.add_argument("--request-id", default=None)
    p_send.add_argument("--listen", action="store_true", help="Listen via SSE push for the partner's reply")
    p_send.add_argument("--timeout", type=float, default=None)

    p_listen = sub.add_parser("listen", parents=[common])
    p_listen.add_argument("--room", required=True, help="Room URL or room_id")
    p_listen.add_argument("--role", required=True, choices=ROLE_CHOICES)
    p_listen.add_argument("--timeout", type=float, default=None)

    p_status = sub.add_parser("status", parents=[common])
    p_status.add_argument("room_arg", nargs="?", default=None)
    p_status.add_argument("--room", dest="room_opt", default=None)

    args = parser.parse_args(argv)
    if args.cmd == "configure":
        args.server = args.cfg_server
        return cmd_configure(args)
    if getattr(args, "sub_server", None):
        args.server = args.sub_server
    if args.cmd == "show-config":
        return cmd_show_config(args)
    if args.cmd == "start":
        return cmd_start(args)
    if args.cmd == "join":
        return cmd_join(args)
    if args.cmd == "send":
        return cmd_send(args)
    if args.cmd == "listen":
        return cmd_listen(args)
    if args.cmd == "status":
        return cmd_status(args)
    return 1


if __name__ == "__main__":
    raise SystemExit(main())
