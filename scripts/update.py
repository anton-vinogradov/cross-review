#!/usr/bin/env python3
"""Opt-in, best-effort updates for a Git-installed cross-review skill."""

from __future__ import annotations

import argparse
from contextlib import contextmanager
import json
import os
from pathlib import Path
import subprocess
import time

ROOT = Path(__file__).resolve().parent.parent
UPSTREAM = "https://github.com/anton-vinogradov/cross-review.git"
BRANCH = "main"
INTERVAL = 24 * 60 * 60
TIMEOUT = 15
SETTING = "cross-review.autoUpdate"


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
    result = git("config", "--local", "--bool", "--get", SETTING, check=False)
    return result.returncode == 0 and result.stdout.strip() == "true"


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
                "ssh://git@github.com/anton-vinogradov/cross-review.git",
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


def update(force: bool) -> None:
    if not enabled():
        emit("disabled", "automatic updates have not been enabled")
        return
    with update_lock():
        if not enabled():
            emit("disabled", "automatic updates have been disabled")
            return
        checked = ROOT / ".git" / "cross-review-last-check"
        try:
            last_check = float(checked.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            last_check = 0.0
        now = time.time()
        if not force and 0 <= now - last_check < INTERVAL:
            emit("skipped", "already checked within the last 24 hours")
            return
        check_source()
        check_clean()
        before = git("rev-parse", "HEAD").stdout.strip()
        checked.write_text(str(now), encoding="utf-8")
        git("fetch", "--quiet", "--no-tags", UPSTREAM, BRANCH)
        target = git("rev-parse", "FETCH_HEAD").stdout.strip()
        if target == before:
            emit("current", "already up to date")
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
        emit("updated", "reread SKILL.md before continuing", old=before, new=target)


def main(argv: list[str] | None = None) -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    consent = parser.add_mutually_exclusive_group()
    consent.add_argument("--enable", action="store_true", help="opt into updates from main")
    consent.add_argument("--disable", action="store_true", help="stop automatic updates")
    parser.add_argument("--force", action="store_true", help="bypass only the 24-hour interval")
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
            update(args.force)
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
