#!/usr/bin/env python3
"""Automatic, safe fast-forward updates for a Git-installed cross-review skill with live server version tracking."""

from __future__ import annotations

import argparse
from contextlib import contextmanager
import http.client
import json
import os
from pathlib import Path
import re
import subprocess
import time
from urllib.error import URLError
from urllib.request import Request, urlopen

ROOT = Path(__file__).resolve().parent.parent
UPSTREAM = "https://github.com/anton-vinogradov/cross-review.git"
BRANCH = "main"
INTERVAL = 24 * 60 * 60
TIMEOUT = 15
HEALTH_TIMEOUT = 3.0
SETTING = "cross-review.autoUpdate"
COMMIT_SHA_RE = re.compile(r"^[0-9a-f]{40}$")
LAST_SERVER_SHA_NAME = "cross-review-last-server-sha"


def git(*args: str, check: bool = True) -> subprocess.CompletedProcess[str]:
    env = os.environ.copy()
    # Caller Git environment variables must never redirect writes into a reviewed repository.
    for key in (
        "GIT_DIR",
        "GIT_WORK_TREE",
        "GIT_COMMON_DIR",
        "GIT_INDEX_FILE",
        "GIT_OBJECT_DIRECTORY",
        "GIT_ALTERNATE_OBJECT_DIRECTORIES",
    ):
        env.pop(key, None)
    env.update(GIT_TERMINAL_PROMPT="0", GCM_INTERACTIVE="never")
    return subprocess.run(
        ["git", "-C", str(ROOT), *args],
        capture_output=True,
        text=True,
        check=check,
        timeout=TIMEOUT,
        env=env,
    )


def emit(status: str, reason: str, **details: str) -> None:
    print(json.dumps(dict(status=status, reason=reason, **details)))


def enabled() -> bool:
    """Auto-update is enabled by default unless explicitly disabled (`cross-review.autoUpdate = false`)."""
    result = git("config", "--local", "--bool", "--get", SETTING, check=False)
    if result.returncode == 0 and result.stdout.strip() == "false":
        return False
    return True


def resolve_configured_server(explicit_server: str | None = None) -> str | None:
    if explicit_server and explicit_server.strip():
        return explicit_server.strip().rstrip("/")
    env_server = os.environ.get("XREVIEW_SERVER", "").strip()
    if env_server:
        return env_server.rstrip("/")
    raw_cfg_dir = os.environ.get("XREVIEW_CONFIG_DIR", "~/.config/xreview")
    cfg_file = Path(raw_cfg_dir).expanduser() / "config.json"
    try:
        data = json.loads(cfg_file.read_text(encoding="utf-8", errors="replace"))
    except (OSError, json.JSONDecodeError, ValueError):
        return None
    server = data.get("server") if isinstance(data, dict) else None
    return server.strip().rstrip("/") if isinstance(server, str) and server.strip() else None


def probe_server_version(server_url: str | None) -> str | None:
    """Query `<server>/api/health` for a deployed 40-char commit SHA; return None if offline or 'dev'."""
    if not server_url:
        return None
    req = Request(
        f"{server_url.rstrip('/')}/api/health",
        headers={"Accept": "application/json"},
        method="GET",
    )
    try:
        with urlopen(req, timeout=HEALTH_TIMEOUT) as resp:
            if getattr(resp, "status", 200) != 200:
                return None
            raw = resp.read(16_384)
    except (URLError, TimeoutError, OSError, ValueError, http.client.HTTPException):
        return None
    try:
        payload = json.loads(raw.decode("utf-8"))
    except (UnicodeDecodeError, json.JSONDecodeError, ValueError):
        return None
    version = payload.get("version") if isinstance(payload, dict) else None
    if isinstance(version, str) and COMMIT_SHA_RE.match(version.strip()):
        return version.strip()
    return None


def check_installation() -> None:
    # A copied skill inside another project or a linked worktree must never update a parent repo.
    if not (ROOT / ".git").is_dir():
        raise ValueError("requires a standalone Git clone; see README.md")
    top = Path(git("rev-parse", "--show-toplevel").stdout.strip()).resolve()
    if top != ROOT.resolve():
        raise ValueError("skill directory is not the Git repository root")


def check_source() -> None:
    origin = git("remote", "get-url", "origin").stdout.strip()
    accepted = {UPSTREAM, UPSTREAM.removesuffix(".git")}
    if UPSTREAM == "https://github.com/anton-vinogradov/cross-review.git":
        accepted.update(
            {
                "git@github.com:anton-vinogradov/cross-review.git",
                "git@github.com:anton-vinogradov/cross-review",
                "ssh://git@github.com/anton-vinogradov/cross-review.git",
                "ssh://git@github.com/anton-vinogradov/cross-review",
            }
        )
    if origin not in accepted:
        raise ValueError("origin does not match the cross-review repository")
    branch = git("symbolic-ref", "--quiet", "--short", "HEAD", check=False)
    if branch.returncode != 0 or branch.stdout.strip() != BRANCH:
        raise ValueError("updates require the main branch")


def _is_generated_bytecode_path(rel_path: str) -> bool:
    cleaned = rel_path.strip("/")
    if not cleaned:
        return False
    parts = Path(cleaned).parts
    if "__pycache__" in parts:
        return True
    return cleaned.endswith((".pyc", ".pyo"))


def check_clean() -> None:
    raw = git(
        "status",
        "--porcelain=v1",
        "-z",
        "--untracked-files=all",
        "--ignored",
    ).stdout
    if not raw:
        return
    tokens = raw.split("\0")
    idx = 0
    while idx < len(tokens):
        entry = tokens[idx]
        idx += 1
        if not entry:
            continue
        status = entry[:2]
        rel_path = entry[3:]
        if status[0] in ("R", "C") and idx < len(tokens):
            idx += 1
        if status == "!!" and _is_generated_bytecode_path(rel_path):
            continue
        raise ValueError("local changes or extra files preserved; update skipped")


@contextmanager
def update_lock():
    with (ROOT / ".git" / "cross-review-update.lock").open("a+b") as lock:
        if os.name == "nt":
            import msvcrt

            lock.seek(0, os.SEEK_END)
            if lock.tell() == 0:
                lock.write(b"\0")
                lock.flush()
            lock.seek(0)
            msvcrt.locking(lock.fileno(), msvcrt.LK_NBLCK, 1)
        else:
            import fcntl

            fcntl.flock(lock.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
        yield


def update(
    force: bool,
    explicit_server: str | None = None,
    explicit_server_version: str | None = None,
) -> None:
    if not enabled():
        emit("disabled", "automatic updates have been disabled")
        return
    with update_lock():
        if not enabled():
            emit("disabled", "automatic updates have been disabled")
            return
        check_source()
        check_clean()
        before = git("rev-parse", "HEAD").stdout.strip()
        checked = ROOT / ".git" / "cross-review-last-check"
        last_srv_file = ROOT / ".git" / LAST_SERVER_SHA_NAME
        cli_retry_file = ROOT / ".git" / "cross-review-cli-autosync"
        try:
            last_check = float(checked.read_text(encoding="utf-8", errors="replace"))
        except (OSError, ValueError):
            last_check = 0.0
        try:
            last_checked_srv = last_srv_file.read_text(encoding="utf-8", errors="replace").strip()
        except OSError:
            last_checked_srv = ""
        now = time.time()

        if explicit_server_version and COMMIT_SHA_RE.match(explicit_server_version.strip()):
            server_version: str | None = explicit_server_version.strip()
        else:
            server_url = resolve_configured_server(explicit_server)
            server_version = probe_server_version(server_url)

        server_needs_fetch = False
        if server_version is not None:
            if server_version == before:
                if last_checked_srv != server_version:
                    last_srv_file.write_text(server_version, encoding="utf-8")
            elif git("merge-base", "--is-ancestor", server_version, before, check=False).returncode == 0:
                # Local clone already contains the server's commit and is ahead of it.
                if last_checked_srv != server_version:
                    last_srv_file.write_text(server_version, encoding="utf-8")
            elif last_checked_srv != server_version:
                server_needs_fetch = True

        if not force and not server_needs_fetch and 0 <= now - last_check < INTERVAL:
            emit("skipped", "already checked within the last 24 hours")
            return

        git("fetch", "--quiet", "--no-tags", UPSTREAM, BRANCH)
        target = git("rev-parse", "FETCH_HEAD").stdout.strip()
        if target == before:
            if server_version is None or server_version == before or (
                git("merge-base", "--is-ancestor", server_version, before, check=False).returncode == 0
            ):
                checked.write_text(str(now), encoding="utf-8")
                if server_version is not None:
                    last_srv_file.write_text(server_version, encoding="utf-8")
            details: dict[str, str] = {"version": before}
            if server_version:
                details["server_version"] = server_version
            emit("current", "already up to date", **details)
            return
        if not enabled():
            emit("disabled", "automatic updates were disabled during the check")
            return
        check_source()
        check_clean()
        if git("rev-parse", "HEAD").stdout.strip() != before:
            raise ValueError("installation changed during the check; update skipped")
        if git("merge-base", "--is-ancestor", before, target, check=False).returncode:
            raise ValueError("local history preserved; update is not a fast-forward")
        for path in ("SKILL.md", "scripts/update.py", "xreview/cli.py", "bin/xreview"):
            git("cat-file", "-e", target + ":" + path)
        git(
            "-c",
            "core.hooksPath=" + os.devnull,
            "-c",
            "submodule.recurse=false",
            "merge",
            "--ff-only",
            "--no-edit",
            target,
        )
        checked.write_text(str(now), encoding="utf-8")
        if server_version is not None and (
            server_version == target
            or git("merge-base", "--is-ancestor", server_version, target, check=False).returncode == 0
        ):
            last_srv_file.write_text(server_version, encoding="utf-8")
        try:
            cli_retry_file.unlink()
        except OSError:
            pass
        out_details: dict[str, str] = {"old": before, "new": target}
        if server_version:
            out_details["server_version"] = server_version
        emit("updated", "reread SKILL.md before continuing", **out_details)


def main(argv: list[str] | None = None) -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    consent = parser.add_mutually_exclusive_group()
    consent.add_argument("--enable", action="store_true", help="enable automatic updates from main")
    consent.add_argument("--disable", action="store_true", help="disable automatic updates")
    parser.add_argument("--force", action="store_true", help="bypass the 24-hour interval")
    parser.add_argument("--server", default=None, help="Cross-Review server URL for live version check")
    parser.add_argument(
        "--server-version",
        default=None,
        help="known 40-char commit SHA deployed on the Cross-Review server",
    )
    args = parser.parse_args(argv)
    try:
        check_installation()
        if args.enable or args.disable:
            if args.enable:
                check_source()
            git("config", "--local", SETTING, "true" if args.enable else "false")
            emit(
                "enabled" if args.enable else "disabled",
                "preference saved for this installation",
            )
        else:
            update(
                args.force,
                explicit_server=args.server,
                explicit_server_version=args.server_version,
            )
    except ValueError as exc:
        emit("skipped", str(exc))
    except subprocess.TimeoutExpired:
        emit("skipped", "Git timed out; continue with the installed skill")
    except subprocess.CalledProcessError:
        emit("skipped", "Git check or update failed; continue with the installed skill")
    except OSError:
        emit(
            "skipped",
            "installation unavailable, read-only, or busy; continue with the installed skill",
        )


if __name__ == "__main__":
    main()
