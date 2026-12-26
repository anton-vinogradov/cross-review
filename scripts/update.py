#!/usr/bin/env python3
"""Automatic, safe updates for a Git-cloned or site-synced cross-review skill with live server version tracking."""

from __future__ import annotations

import argparse
from contextlib import contextmanager
import hashlib
import http.client
import json
import os
from pathlib import Path
import re
import subprocess
import time
from typing import Any
from urllib.error import URLError
from urllib.request import Request, urlopen

ROOT = Path(__file__).resolve().parent.parent
UPSTREAM = "https://github.com/anton-vinogradov/cross-review.git"
BRANCH = "main"
INTERVAL = 24 * 60 * 60
TIMEOUT = 15
HEALTH_TIMEOUT = 3.0
BUNDLE_TIMEOUT = 10.0
SETTING = "cross-review.autoUpdate"
COMMIT_SHA_RE = re.compile(r"^[0-9a-f]{40}$")
LAST_SERVER_SHA_NAME = "cross-review-last-server-sha"
SITE_MANIFEST_NAME = ".xreview-skill-manifest.json"
SITE_CONFIG_NAME = ".xreview-skill-config.json"
SITE_LOCK_NAME = ".xreview-update.lock"
SITE_LAST_CHECK_NAME = ".xreview-last-check"
SITE_CLI_RETRY_NAME = ".xreview-cli-autosync"
SITE_INTERNAL_FILES = frozenset(
    {
        SITE_MANIFEST_NAME,
        SITE_CONFIG_NAME,
        SITE_LOCK_NAME,
        SITE_LAST_CHECK_NAME,
        SITE_CLI_RETRY_NAME,
    }
)
KNOWN_BUNDLE_REL_PATHS = frozenset(
    {
        "SKILL.md",
        "SKILL.ru.md",
        "README.md",
        "README.ru.md",
        "agents/openai.yaml",
        "bin/xreview",
        "scripts/update.py",
        "xreview/__init__.py",
        "xreview/cli.py",
        "xreview/client.py",
        "xreview/store.py",
        "xreview/server.py",
        "xreview/ui.py",
    }
)
REQUIRED_BUNDLE_REL_PATHS = ("SKILL.md", "scripts/update.py", "xreview/cli.py", "bin/xreview")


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


def _try_write_stamp(path: Path, content: str) -> None:
    try:
        path.write_text(content, encoding="utf-8")
    except OSError:
        pass


def enabled(mode: str = "git") -> bool:
    """Auto-update is enabled by default unless explicitly disabled (`cross-review.autoUpdate = false`)."""
    if mode == "site":
        try:
            cfg = json.loads((ROOT / SITE_CONFIG_NAME).read_text(encoding="utf-8", errors="replace"))
        except (OSError, json.JSONDecodeError, ValueError):
            return True
        if isinstance(cfg, dict) and cfg.get("auto_update") is False:
            return False
        return True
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


def check_installation(allow_site_mode: bool = False) -> str:
    # A copied skill inside another project or a linked worktree must never update a parent repo.
    if (ROOT / ".git").is_dir():
        top = Path(git("rev-parse", "--show-toplevel").stdout.strip()).resolve()
        if top != ROOT.resolve():
            raise ValueError("skill directory is not the Git repository root")
        return "git"

    if (ROOT / ".git").exists():
        raise ValueError("requires a standalone Git clone; see README.md")

    try:
        inside = git("rev-parse", "--is-inside-work-tree", check=False)
    except (OSError, subprocess.SubprocessError):
        inside = None
    if inside is not None and inside.returncode == 0 and inside.stdout.strip() == "true":
        raise ValueError(
            "requires a standalone Git clone or standalone site-synced skill outside a Git repository; see README.md"
        )

    if allow_site_mode or (ROOT / SITE_MANIFEST_NAME).is_file():
        return "site"
    raise ValueError("requires a standalone Git clone; see README.md")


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
def update_lock(mode: str = "git"):
    lock_path = (
        (ROOT / ".git" / "cross-review-update.lock")
        if mode == "git"
        else (ROOT / SITE_LOCK_NAME)
    )
    with lock_path.open("a+b") as lock:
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


def fetch_server_skill_bundle(server_url: str, include_files: bool) -> dict[str, Any]:
    suffix = "?include_files=1" if include_files else ""
    req = Request(
        f"{server_url.rstrip('/')}/api/skill{suffix}",
        headers={"Accept": "application/json"},
        method="GET",
    )
    try:
        with urlopen(req, timeout=BUNDLE_TIMEOUT) as resp:
            if getattr(resp, "status", 200) != 200:
                raise ValueError("server does not expose /api/skill")
            raw = resp.read(4 * 1024 * 1024)
    except (URLError, TimeoutError, OSError, ValueError, http.client.HTTPException) as exc:
        raise ValueError(f"failed to fetch skill bundle from server: {exc}") from exc
    try:
        payload = json.loads(raw.decode("utf-8"))
    except (UnicodeDecodeError, json.JSONDecodeError, ValueError) as exc:
        raise ValueError("invalid JSON from /api/skill") from exc
    if not isinstance(payload, dict) or not isinstance(payload.get("skill_hash"), str):
        raise ValueError("malformed /api/skill response")
    return payload


def _list_non_ignored_site_files() -> list[str]:
    found: list[str] = []
    for path in sorted(ROOT.rglob("*")):
        if path.is_dir():
            continue
        rel = path.relative_to(ROOT).as_posix()
        if rel in SITE_INTERNAL_FILES or _is_generated_bytecode_path(rel):
            continue
        found.append(rel)
    return found


def _verify_clean_site_directory(bootstrap: bool) -> dict[str, Any] | None:
    manifest_path = ROOT / SITE_MANIFEST_NAME
    actual_files = _list_non_ignored_site_files()
    if manifest_path.is_file():
        try:
            manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError, ValueError) as exc:
            raise ValueError("corrupted .xreview-skill-manifest.json; update skipped") from exc
        files_map = manifest.get("files") if isinstance(manifest, dict) else None
        if not isinstance(files_map, dict):
            raise ValueError("corrupted .xreview-skill-manifest.json; update skipped")
        if set(actual_files) != set(files_map.keys()):
            raise ValueError("local changes or extra files preserved; update skipped")
        for rel, meta in files_map.items():
            expected_sha = meta.get("sha256") if isinstance(meta, dict) else None
            if not isinstance(expected_sha, str):
                raise ValueError("corrupted .xreview-skill-manifest.json; update skipped")
            actual_sha = hashlib.sha256((ROOT / rel).read_bytes()).hexdigest()
            if actual_sha != expected_sha:
                raise ValueError("local changes or extra files preserved; update skipped")
        return manifest

    if not bootstrap:
        raise ValueError("requires a standalone Git clone or --bootstrap-from-server; see README.md")
    unknown = [rel for rel in actual_files if rel not in KNOWN_BUNDLE_REL_PATHS]
    if unknown:
        raise ValueError("local changes or extra files preserved; update skipped")
    return None


def _validate_safe_bundle_rel_path(rel_path: str) -> Path:
    if not rel_path or rel_path.startswith("/") or "\\" in rel_path:
        raise ValueError(f"unsafe skill bundle path: {rel_path!r}")
    parts = Path(rel_path).parts
    if not parts or any(p in ("", ".", "..") for p in parts):
        raise ValueError(f"unsafe skill bundle path: {rel_path!r}")
    resolved = (ROOT / rel_path).resolve()
    root_resolved = ROOT.resolve()
    if root_resolved not in resolved.parents:
        raise ValueError(f"skill bundle path escapes skill directory: {rel_path!r}")
    return resolved


def update_from_site(
    force: bool,
    explicit_server: str | None = None,
    explicit_server_skill_hash: str | None = None,
    bootstrap: bool = False,
) -> None:
    if not enabled("site"):
        emit("disabled", "automatic updates have been disabled")
        return
    server_url = resolve_configured_server(explicit_server)
    if not server_url:
        emit("skipped", "no Cross-Review server configured for site skill update")
        return

    with update_lock("site"):
        if not enabled("site"):
            emit("disabled", "automatic updates have been disabled")
            return
        manifest = _verify_clean_site_directory(bootstrap=bootstrap)
        local_hash = str(manifest.get("skill_hash") or "") if isinstance(manifest, dict) else ""
        checked = ROOT / SITE_LAST_CHECK_NAME
        cli_retry_file = ROOT / SITE_CLI_RETRY_NAME
        try:
            last_check = float(checked.read_text(encoding="utf-8", errors="replace"))
        except (OSError, ValueError):
            last_check = 0.0
        now = time.time()

        remote_hash = (explicit_server_skill_hash or "").strip()
        meta_bundle: dict[str, Any] | None = None
        if not remote_hash:
            meta_bundle = fetch_server_skill_bundle(server_url, include_files=False)
            remote_hash = str(meta_bundle.get("skill_hash") or "").strip()

        if local_hash and remote_hash == local_hash:
            if not force and 0 <= now - last_check < INTERVAL:
                emit("skipped", "already checked within the last 24 hours")
                return
            _try_write_stamp(checked, str(now))
            emit(
                "current",
                "already up to date",
                skill_hash=local_hash,
                server_version=str((meta_bundle or {}).get("version") or ""),
            )
            return

        full_bundle = fetch_server_skill_bundle(server_url, include_files=True)
        remote_hash = str(full_bundle["skill_hash"]).strip()
        remote_ver = str(full_bundle.get("version") or "")
        files_meta = full_bundle.get("files")
        contents = full_bundle.get("contents")
        executables = set(full_bundle.get("executable") or [])
        if not isinstance(files_meta, dict) or not isinstance(contents, dict):
            raise ValueError("server /api/skill did not return file contents")
        for req_rel in REQUIRED_BUNDLE_REL_PATHS:
            if req_rel not in contents or req_rel not in files_meta:
                raise ValueError(f"server skill bundle is missing required file {req_rel!r}")

        manifest_after = _verify_clean_site_directory(bootstrap=bootstrap)
        if (manifest_after or {}).get("skill_hash") != (manifest or {}).get("skill_hash"):
            raise ValueError("installation changed during the check; update skipped")

        verified_raw: dict[str, tuple[Path, bytes, str]] = {}
        for rel_path, meta in files_meta.items():
            target_path = _validate_safe_bundle_rel_path(rel_path)
            text_val = contents.get(rel_path)
            exp_sha = meta.get("sha256") if isinstance(meta, dict) else None
            if not isinstance(text_val, str) or not isinstance(exp_sha, str):
                raise ValueError(f"invalid content entry in /api/skill for {rel_path!r}")
            raw_bytes = text_val.encode("utf-8")
            calc_sha = hashlib.sha256(raw_bytes).hexdigest()
            if calc_sha != exp_sha:
                raise ValueError(f"SHA-256 mismatch in /api/skill for {rel_path!r}")
            verified_raw[rel_path] = (target_path, raw_bytes, calc_sha)

        for rel_path, (target_path, raw_bytes, _) in verified_raw.items():
            target_path.parent.mkdir(parents=True, exist_ok=True)
            tmp_file = target_path.parent / f".{target_path.name}.upd.{os.getpid()}"
            tmp_file.write_bytes(raw_bytes)
            os.chmod(tmp_file, 0o755 if rel_path in executables else 0o644)
            tmp_file.replace(target_path)

        old_files = set((manifest.get("files") or {}).keys()) if isinstance(manifest, dict) else set()
        for obsolete_rel in sorted(old_files - set(verified_raw.keys())):
            obs_path = _validate_safe_bundle_rel_path(obsolete_rel)
            try:
                obs_path.unlink()
            except FileNotFoundError:
                pass

        new_manifest = {
            "version": remote_ver,
            "skill_hash": remote_hash,
            "server": server_url,
            "updated_at": now,
            "files": {
                rel_path: {"sha256": sha_val, "size": len(raw_b)}
                for rel_path, (_, raw_b, sha_val) in sorted(verified_raw.items())
            },
        }
        tmp_man = ROOT / f".{SITE_MANIFEST_NAME}.tmp.{os.getpid()}"
        tmp_man.write_text(
            json.dumps(new_manifest, ensure_ascii=False, indent=2) + "\n",
            encoding="utf-8",
        )
        tmp_man.replace(ROOT / SITE_MANIFEST_NAME)
        _try_write_stamp(checked, str(now))
        try:
            cli_retry_file.unlink()
        except OSError:
            pass

        if local_hash == remote_hash:
            emit("current", "already up to date", skill_hash=remote_hash, server_version=remote_ver)
        else:
            emit(
                "updated",
                "reread SKILL.md before continuing",
                old=local_hash or "uninitialized",
                new=remote_hash,
                skill_hash=remote_hash,
                server_version=remote_ver,
            )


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
                    _try_write_stamp(last_srv_file, server_version)
            elif git("merge-base", "--is-ancestor", server_version, before, check=False).returncode == 0:
                # Local clone already contains the server's commit and is ahead of it.
                if last_checked_srv != server_version:
                    _try_write_stamp(last_srv_file, server_version)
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
                _try_write_stamp(checked, str(now))
                if server_version is not None:
                    _try_write_stamp(last_srv_file, server_version)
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
        _try_write_stamp(checked, str(now))
        if server_version is not None and (
            server_version == target
            or git("merge-base", "--is-ancestor", server_version, target, check=False).returncode == 0
        ):
            _try_write_stamp(last_srv_file, server_version)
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
    consent.add_argument("--enable", action="store_true", help="enable automatic updates from main or site")
    consent.add_argument("--disable", action="store_true", help="disable automatic updates")
    parser.add_argument("--force", action="store_true", help="bypass the 24-hour interval")
    parser.add_argument("--server", default=None, help="Cross-Review server URL for live version/bundle check")
    parser.add_argument(
        "--server-version",
        default=None,
        help="known 40-char commit SHA deployed on the Cross-Review server",
    )
    parser.add_argument(
        "--server-skill-hash",
        default=None,
        help="known SHA-256 skill bundle hash exposed via X-XReview-Skill-Hash",
    )
    parser.add_argument(
        "--bootstrap-from-server",
        action="store_true",
        help="initialize .xreview-skill-manifest.json on a clean non-Git skill directory from <server>/api/skill",
    )
    args = parser.parse_args(argv)
    try:
        mode = check_installation(allow_site_mode=bool(args.bootstrap_from_server))
        if args.enable or args.disable:
            if mode == "git":
                if args.enable:
                    check_source()
                git("config", "--local", SETTING, "true" if args.enable else "false")
            else:
                (ROOT / SITE_CONFIG_NAME).write_text(
                    json.dumps({"auto_update": bool(args.enable)}, indent=2) + "\n",
                    encoding="utf-8",
                )
            emit(
                "enabled" if args.enable else "disabled",
                "preference saved for this installation",
            )
        elif mode == "site":
            update_from_site(
                args.force,
                explicit_server=args.server,
                explicit_server_skill_hash=args.server_skill_hash,
                bootstrap=bool(args.bootstrap_from_server),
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
