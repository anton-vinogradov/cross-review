#!/usr/bin/env python3
"""Pull-based GitHub auto-deployer with CI check verification and rollback."""

from __future__ import annotations

import argparse
from dataclasses import dataclass
import fcntl
import grp
import hashlib
import json
import logging
import os
from pathlib import Path
import shutil
import stat
import subprocess
import time
from typing import Any, Callable
from urllib.error import HTTPError, URLError
from urllib.request import Request, urlopen

LOGGER = logging.getLogger("xreview.deploy")
DEFAULT_TELEGRAM_CLI_REPO_URL = "https://github.com/anton-vinogradov/telegram.sh.git"
DEFAULT_TELEGRAM_CLI_BRANCH = "master"
DEFAULT_TELEGRAM_CLI_SHA = "f22afa517c6481a7ca5307c427116969f0bd50e1"
DEFAULT_TELEGRAM_CLI_BIN = Path("/usr/local/bin/telegram")
DEFAULT_TELEGRAM_CONF_PATH = Path("/etc/cross-review/telegram.conf")


class DeployError(RuntimeError):
    """Raised when deployment or health verification fails."""


@dataclass(frozen=True)
class DeployResult:
    outcome: str  # "up_to_date" | "ci_pending" | "ci_failed" | "skipped_failed_sha" | "deployed"
    target_sha: str
    previous_sha: str | None = None


def default_resolve_remote_sha(clone_url: str, branch: str) -> str:
    """Resolve branch tip SHA via Git Smart HTTP without consuming GitHub REST API quota."""
    proc = subprocess.run(
        ["git", "ls-remote", "--exit-code", clone_url, f"refs/heads/{branch}"],
        capture_output=True,
        check=False,
    )
    if proc.returncode != 0:
        err = proc.stderr.decode("utf-8", errors="replace").strip()
        raise DeployError(f"git ls-remote failed for {clone_url} ({branch}): {err}")
    first_line = proc.stdout.decode("utf-8", errors="replace").strip().splitlines()
    if not first_line:
        raise DeployError(f"branch {branch} not found on {clone_url}")
    sha = first_line[0].split()[0].strip()
    if len(sha) != 40:
        raise DeployError(f"unexpected SHA from git ls-remote: {sha!r}")
    return sha


def default_github_json(url: str, token: str | None = None) -> dict[str, Any]:
    headers = {
        "Accept": "application/vnd.github+json",
        "User-Agent": "cross-review-auto-deploy/1.0",
    }
    if token:
        headers["Authorization"] = f"Bearer {token}"
    req = Request(url, headers=headers, method="GET")
    try:
        with urlopen(req, timeout=15.0) as resp:
            return json.loads(resp.read().decode("utf-8"))
    except (HTTPError, URLError, TimeoutError, OSError, json.JSONDecodeError) as exc:
        raise DeployError(f"GitHub API request failed ({url}): {exc}") from exc


def default_health_version(health_url: str) -> str | None:
    req = Request(health_url, headers={"Accept": "application/json"}, method="GET")
    try:
        with urlopen(req, timeout=3.0) as resp:
            if resp.status != 200:
                return None
            data = json.loads(resp.read().decode("utf-8"))
            if data.get("status") == "ok" and isinstance(data.get("version"), str):
                return data["version"]
            return None
    except Exception:
        return None


def default_restart_service(service_name: str) -> None:
    proc = subprocess.run(
        ["systemctl", "restart", service_name],
        capture_output=True,
        check=False,
    )
    if proc.returncode != 0:
        stderr = proc.stderr.decode("utf-8", errors="replace").strip()
        raise DeployError(f"systemctl restart {service_name} failed: {stderr}")


def check_ci_state(
    check_runs_payload: dict[str, Any],
    required_check_name: str = "tests",
) -> str:
    """Return 'success', 'pending', or 'failed' for the required GitHub check run."""
    runs = check_runs_payload.get("check_runs")
    if not isinstance(runs, list) or not runs:
        return "pending"
    matching = [r for r in runs if r.get("name") == required_check_name]
    if not matching:
        return "pending"
    for item in matching:
        if item.get("status") != "completed":
            return "pending"
        if item.get("conclusion") != "success":
            return "failed"
    return "success"


def atomic_symlink_switch(link_path: Path, target_path: Path) -> None:
    tmp_link = link_path.parent / f".{link_path.name}.tmp.{os.getpid()}"
    if tmp_link.exists() or tmp_link.is_symlink():
        tmp_link.unlink()
    tmp_link.symlink_to(target_path)
    os.replace(tmp_link, link_path)


def _export_git_release(
    git_cache_dir: Path,
    clone_url: str,
    branch: str,
    target_sha: str,
    release_dir: Path,
) -> None:
    if not (git_cache_dir / "HEAD").exists() and not (git_cache_dir / ".git").exists():
        git_cache_dir.parent.mkdir(parents=True, exist_ok=True)
        proc = subprocess.run(
            ["git", "clone", "--bare", clone_url, str(git_cache_dir)],
            capture_output=True,
            check=False,
        )
        if proc.returncode != 0:
            err = proc.stderr.decode("utf-8", errors="replace").strip()
            raise DeployError(f"git clone failed: {err}")
    else:
        proc = subprocess.run(
            [
                "git",
                "--git-dir",
                str(git_cache_dir),
                "fetch",
                "--prune",
                clone_url,
                f"+refs/heads/{branch}:refs/heads/{branch}",
            ],
            capture_output=True,
            check=False,
        )
        if proc.returncode != 0:
            err = proc.stderr.decode("utf-8", errors="replace").strip()
            raise DeployError(f"git fetch failed: {err}")

    verify = subprocess.run(
        ["git", "--git-dir", str(git_cache_dir), "cat-file", "-e", f"{target_sha}^{{commit}}"],
        capture_output=True,
        check=False,
    )
    if verify.returncode != 0:
        raise DeployError(f"commit {target_sha} not found in fetched repository")

    staging = release_dir.parent / f".staging-{target_sha}-{os.getpid()}"
    if staging.exists():
        shutil.rmtree(staging)
    staging.mkdir(parents=True, exist_ok=True)
    try:
        with subprocess.Popen(
            ["git", "--git-dir", str(git_cache_dir), "archive", "--format=tar", target_sha],
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
        ) as archive:
            assert archive.stdout is not None
            assert archive.stderr is not None
            untar = subprocess.run(
                ["tar", "-xf", "-", "-C", str(staging)],
                stdin=archive.stdout,
                capture_output=True,
                check=False,
            )
            archive.stdout.close()
            arc_err = archive.stderr.read().decode("utf-8", errors="replace")
            archive.stderr.close()
            arc_rc = archive.wait()
        if arc_rc != 0 or untar.returncode != 0:
            tar_err = untar.stderr.decode("utf-8", errors="replace")
            raise DeployError(f"git archive/tar failed: {arc_err} {tar_err}")

        (staging / "BUILD_COMMIT").write_text(target_sha + "\n", encoding="utf-8")

        # Run test suite inside staging release before activating it (strip inherited XREVIEW_* service settings).
        test_tmp = staging.parent / f".test-tmp-{os.getpid()}"
        test_tmp.mkdir(parents=True, exist_ok=True)
        env = {k: v for k, v in os.environ.items() if not k.startswith("XREVIEW_")}
        env["PYTHONPYCACHEPREFIX"] = str(test_tmp / "pycache")
        env["TMPDIR"] = str(test_tmp)
        try:
            test_proc = subprocess.run(
                ["python3", "-B", "-m", "unittest", "discover", "-s", "tests", "-q"],
                cwd=str(staging),
                env=env,
                stdin=subprocess.DEVNULL,
                capture_output=True,
                check=False,
            )
            if test_proc.returncode != 0:
                out = test_proc.stderr.decode("utf-8", errors="replace")[-1000:]
                raise DeployError(f"pre-deploy test suite failed for {target_sha}: {out}")
        finally:
            shutil.rmtree(test_tmp, ignore_errors=True)

        if release_dir.exists():
            shutil.rmtree(release_dir)
        staging.rename(release_dir)
    except Exception:
        shutil.rmtree(staging, ignore_errors=True)
        raise


def _read_release_commit(release_path: Path | None) -> str | None:
    if release_path is None or not release_path.exists():
        return None
    commit_file = release_path / "BUILD_COMMIT"
    if not commit_file.exists():
        return None
    val = commit_file.read_text(encoding="utf-8").strip()
    return val or None


def _wait_for_health_version(
    expected_sha: str,
    health_url: str,
    timeout_sec: float,
    poll_interval_sec: float,
    health_fetcher: Callable[[str], str | None],
) -> tuple[bool, str | None]:
    deadline = time.monotonic() + timeout_sec
    last_seen: str | None = None
    while time.monotonic() < deadline:
        last_seen = health_fetcher(health_url)
        if last_seen == expected_sha:
            return True, last_seen
        time.sleep(poll_interval_sec)
    last_seen = health_fetcher(health_url)
    return (last_seen == expected_sha), last_seen


def _select_rollback_target(
    previous_link: Path,
    prior_target: Path | None,
    failed_release: Path,
    prior_was_healthy: bool,
) -> Path | None:
    failed_resolved = failed_release.resolve()
    prev_resolved: Path | None = None
    if previous_link.is_symlink() and previous_link.resolve().exists():
        cand = previous_link.resolve()
        if cand != failed_resolved:
            prev_resolved = cand

    prior_resolved: Path | None = None
    if prior_target is not None and prior_target.exists():
        cand = prior_target.resolve()
        if cand != failed_resolved:
            prior_resolved = cand

    if prior_was_healthy and prior_resolved is not None:
        return prior_resolved
    if prev_resolved is not None:
        return prev_resolved
    return prior_resolved


def _rollback_and_verify(
    reason: str,
    target_sha: str,
    failed_sha_file: Path,
    current_link: Path,
    rollback_target: Path | None,
    failed_release: Path,
    service_name: str,
    health_url: str,
    health_timeout_sec: float,
    health_poll_interval_sec: float,
    service_restarter: Callable[[str], None],
    health_fetcher: Callable[[str], str | None],
) -> None:
    if rollback_target is None or not rollback_target.exists():
        # No older working release exists: keep `current` intact and do not record `failed-sha`
        # so systemd and future timer runs can retry recovering the sole release.
        raise DeployError(
            f"{reason}; no previous release available to roll back to (keeping current release for retry)"
        )
    failed_sha_file.write_text(target_sha + "\n", encoding="utf-8")

    rollback_sha = _read_release_commit(rollback_target)
    atomic_symlink_switch(current_link, rollback_target)
    try:
        service_restarter(service_name)
    except Exception as rb_exc:
        raise DeployError(
            f"{reason}; rollback restart to {(rollback_sha or rollback_target.name)[:12]} failed: {rb_exc}"
        ) from rb_exc

    if rollback_sha is None:
        raise DeployError(
            f"{reason}; switched to {rollback_target.name} without BUILD_COMMIT"
        )

    ok, rb_seen = _wait_for_health_version(
        expected_sha=rollback_sha,
        health_url=health_url,
        timeout_sec=health_timeout_sec,
        poll_interval_sec=health_poll_interval_sec,
        health_fetcher=health_fetcher,
    )
    if not ok:
        raise DeployError(
            f"{reason}; rollback to {rollback_sha[:12]} failed health verification (answering={rb_seen!r})"
        )
    raise DeployError(f"{reason}; rolled back and verified {rollback_sha[:12]}")


def _prune_old_releases(releases_dir: Path, keep_paths: set[Path], keep_recent: int = 5) -> None:
    if not releases_dir.exists():
        return
    entries = sorted(
        (p for p in releases_dir.iterdir() if p.is_dir() and not p.name.startswith(".")),
        key=lambda p: p.stat().st_mtime,
        reverse=True,
    )
    for item in entries[keep_recent:]:
        if item.resolve() not in keep_paths:
            shutil.rmtree(item, ignore_errors=True)


def ensure_telegram_config_permissions(
    config_path: Path = DEFAULT_TELEGRAM_CONF_PATH,
    service_group: str = "xreview",
) -> None:
    """Ensure pre-created /etc/cross-review/telegram.conf is readable by the xreview service group (0640)."""
    if not config_path.exists() or config_path.is_symlink() or not config_path.is_file():
        return
    try:
        st = config_path.lstat()
        if not stat.S_ISREG(st.st_mode):
            return
        if hasattr(os, "geteuid") and os.geteuid() == 0:
            try:
                gid = grp.getgrnam(service_group).gr_gid
                if st.st_uid != 0 or st.st_gid != gid:
                    os.chown(config_path, 0, gid)
            except KeyError:
                pass
        cur_perm = stat.S_IMODE(st.st_mode)
        if cur_perm != 0o640:
            os.chmod(config_path, 0o640)
    except OSError as exc:
        LOGGER.warning("telegram_conf_perm_sync_failed path=%s error=%s", config_path, exc)


def ensure_telegram_cli_installed(
    app_root: Path,
    *,
    clone_url: str = DEFAULT_TELEGRAM_CLI_REPO_URL,
    branch: str = DEFAULT_TELEGRAM_CLI_BRANCH,
    expected_sha: str | None = DEFAULT_TELEGRAM_CLI_SHA,
    target_bin: Path = DEFAULT_TELEGRAM_CLI_BIN,
    ref_resolver: Callable[[str, str], str] = default_resolve_remote_sha,
) -> str:
    """Install or update /usr/local/bin/telegram from a pinned telegram.sh commit atomically."""
    sha_marker = app_root / ".telegram-cli-sha"
    marker_parts = (
        sha_marker.read_text(encoding="utf-8").strip().split()
        if sha_marker.is_file()
        else []
    )
    installed_sha = marker_parts[0].lower() if marker_parts else ""
    installed_bin_digest = marker_parts[1].lower() if len(marker_parts) > 1 else ""
    if expected_sha is not None and expected_sha.strip():
        pin_sha = expected_sha.strip().lower()
        if len(pin_sha) != 40 or any(c not in "0123456789abcdef" for c in pin_sha):
            raise DeployError(f"invalid expected_sha for telegram.sh: {expected_sha!r}")
        target_sha = pin_sha
    else:
        target_sha = ref_resolver(clone_url, branch).strip().lower()
        if len(target_sha) != 40 or any(c not in "0123456789abcdef" for c in target_sha):
            raise DeployError(f"unexpected SHA for telegram.sh ({branch}): {target_sha!r}")

    if (
        installed_sha == target_sha
        and bool(installed_bin_digest)
        and target_bin.is_file()
        and os.access(target_bin, os.X_OK)
        and hashlib.sha256(target_bin.read_bytes()).hexdigest() == installed_bin_digest
    ):
        return target_sha

    git_cache_dir = app_root / "telegram.sh.git"
    if not (git_cache_dir / "HEAD").exists() and not (git_cache_dir / ".git").exists():
        git_cache_dir.parent.mkdir(parents=True, exist_ok=True)
        proc = subprocess.run(
            ["git", "clone", "--bare", clone_url, str(git_cache_dir)],
            capture_output=True,
            check=False,
        )
        if proc.returncode != 0:
            err = proc.stderr.decode("utf-8", errors="replace").strip()
            raise DeployError(f"telegram.sh git clone failed: {err}")
    else:
        proc = subprocess.run(
            [
                "git",
                "--git-dir",
                str(git_cache_dir),
                "fetch",
                "--prune",
                clone_url,
                f"+refs/heads/{branch}:refs/heads/{branch}",
            ],
            capture_output=True,
            check=False,
        )
        if proc.returncode != 0:
            err = proc.stderr.decode("utf-8", errors="replace").strip()
            raise DeployError(f"telegram.sh git fetch failed: {err}")

    verify_proc = subprocess.run(
        ["git", "--git-dir", str(git_cache_dir), "cat-file", "-e", f"{target_sha}^{{commit}}"],
        capture_output=True,
        check=False,
    )
    if verify_proc.returncode != 0:
        subprocess.run(
            ["git", "--git-dir", str(git_cache_dir), "fetch", clone_url, target_sha],
            capture_output=True,
            check=False,
        )
        verify_proc = subprocess.run(
            ["git", "--git-dir", str(git_cache_dir), "cat-file", "-e", f"{target_sha}^{{commit}}"],
            capture_output=True,
            check=False,
        )
        if verify_proc.returncode != 0:
            raise DeployError(f"pinned telegram.sh commit {target_sha} not found in {clone_url}")

    show_proc = subprocess.run(
        ["git", "--git-dir", str(git_cache_dir), "show", f"{target_sha}:telegram"],
        capture_output=True,
        check=False,
    )
    if show_proc.returncode != 0 or not show_proc.stdout:
        err = show_proc.stderr.decode("utf-8", errors="replace").strip()
        raise DeployError(f"telegram.sh script missing at {target_sha}: {err}")

    target_bin.parent.mkdir(parents=True, exist_ok=True)
    tmp_bin = target_bin.parent / f".{target_bin.name}.tmp.{os.getpid()}"
    try:
        tmp_bin.write_bytes(show_proc.stdout)
        syntax_chk = subprocess.run(
            ["bash", "-n", str(tmp_bin)],
            capture_output=True,
            check=False,
        )
        if syntax_chk.returncode != 0:
            err = syntax_chk.stderr.decode("utf-8", errors="replace").strip()
            raise DeployError(f"telegram.sh bash -n validation failed: {err}")
        bin_digest = hashlib.sha256(show_proc.stdout).hexdigest()
        os.chmod(tmp_bin, 0o755)
        os.replace(tmp_bin, target_bin)
        sha_marker.write_text(f"{target_sha} {bin_digest}\n", encoding="utf-8")
        LOGGER.info("telegram_cli_synced bin=%s sha=%s", target_bin, target_sha[:12])
        return target_sha
    finally:
        if tmp_bin.exists():
            tmp_bin.unlink(missing_ok=True)


def run_deploy_cycle(
    app_root: Path,
    github_repo: str,
    branch: str = "main",
    clone_url: str | None = None,
    health_url: str = "http://127.0.0.1:8765/api/health",
    service_name: str = "cross-review.service",
    required_check_name: str = "tests",
    skip_ci_check: bool = False,
    force: bool = False,
    health_timeout_sec: float = 20.0,
    health_poll_interval_sec: float = 0.5,
    github_token: str | None = None,
    ref_resolver: Callable[[str, str], str] = default_resolve_remote_sha,
    github_fetcher: Callable[[str, str | None], dict[str, Any]] = default_github_json,
    health_fetcher: Callable[[str], str | None] = default_health_version,
    service_restarter: Callable[[str], None] = default_restart_service,
    sync_telegram_cli: bool = False,
    telegram_cli_clone_url: str = DEFAULT_TELEGRAM_CLI_REPO_URL,
    telegram_cli_branch: str = DEFAULT_TELEGRAM_CLI_BRANCH,
    telegram_cli_expected_sha: str | None = DEFAULT_TELEGRAM_CLI_SHA,
    telegram_cli_bin: Path = DEFAULT_TELEGRAM_CLI_BIN,
    telegram_conf_path: Path = DEFAULT_TELEGRAM_CONF_PATH,
) -> DeployResult:
    app_root = app_root.resolve()
    app_root.mkdir(parents=True, exist_ok=True)
    lock_file = app_root / ".deploy.lock"
    eff_clone_url = clone_url or f"https://github.com/{github_repo}.git"

    with lock_file.open("a+", encoding="utf-8") as lock_handle:
        try:
            fcntl.flock(lock_handle.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError as exc:
            raise DeployError("another deployment is currently running") from exc

        if sync_telegram_cli:
            ensure_telegram_config_permissions(telegram_conf_path)
            try:
                ensure_telegram_cli_installed(
                    app_root,
                    clone_url=telegram_cli_clone_url,
                    branch=telegram_cli_branch,
                    expected_sha=telegram_cli_expected_sha,
                    target_bin=telegram_cli_bin,
                    ref_resolver=ref_resolver,
                )
            except Exception as tg_exc:
                LOGGER.warning("telegram_cli_sync_skipped error=%s", tg_exc)

        target_sha = ref_resolver(eff_clone_url, branch)
        if not isinstance(target_sha, str) or len(target_sha) != 40:
            raise DeployError(f"unexpected commit SHA for {branch}: {target_sha!r}")

        answering_before = health_fetcher(health_url)
        current_link = app_root / "current"
        previous_link = app_root / "previous"
        failed_sha_file = app_root / "failed-sha"

        if answering_before == target_sha and current_link.exists():
            LOGGER.info("deploy_up_to_date sha=%s", target_sha[:12])
            return DeployResult(
                outcome="up_to_date",
                target_sha=target_sha,
                previous_sha=answering_before,
            )

        if not force and failed_sha_file.exists():
            recorded_failed = failed_sha_file.read_text(encoding="utf-8").strip()
            current_points_to_failed = (
                current_link.is_symlink()
                and _read_release_commit(current_link.resolve()) == target_sha
            )
            if recorded_failed == target_sha and not current_points_to_failed:
                LOGGER.warning("deploy_skipped_known_failed_sha sha=%s", target_sha[:12])
                return DeployResult(
                    outcome="skipped_failed_sha",
                    target_sha=target_sha,
                    previous_sha=answering_before,
                )

        if not skip_ci_check:
            checks_api = f"https://api.github.com/repos/{github_repo}/commits/{target_sha}/check-runs"
            checks_data = github_fetcher(checks_api, github_token)
            ci_state = check_ci_state(checks_data, required_check_name=required_check_name)
            if ci_state == "pending":
                LOGGER.info("deploy_waiting_for_ci sha=%s check=%s", target_sha[:12], required_check_name)
                return DeployResult(
                    outcome="ci_pending",
                    target_sha=target_sha,
                    previous_sha=answering_before,
                )
            if ci_state != "success":
                LOGGER.warning("deploy_skipped_failed_ci sha=%s check=%s", target_sha[:12], required_check_name)
                return DeployResult(
                    outcome="ci_failed",
                    target_sha=target_sha,
                    previous_sha=answering_before,
                )

        releases_dir = app_root / "releases"
        releases_dir.mkdir(parents=True, exist_ok=True)
        release_dir = releases_dir / target_sha

        if not release_dir.exists():
            _export_git_release(
                git_cache_dir=app_root / "repo.git",
                clone_url=eff_clone_url,
                branch=branch,
                target_sha=target_sha,
                release_dir=release_dir,
            )

        prior_target: Path | None = None
        prior_target_was_answering = False
        if current_link.is_symlink():
            resolved_curr = current_link.resolve()
            if resolved_curr.exists():
                prior_target = resolved_curr
                curr_sha = _read_release_commit(resolved_curr)
                prior_target_was_answering = bool(
                    answering_before is not None and curr_sha == answering_before
                )
                if prior_target_was_answering and resolved_curr != release_dir.resolve():
                    atomic_symlink_switch(previous_link, resolved_curr)

        rollback_target = _select_rollback_target(
            previous_link=previous_link,
            prior_target=prior_target,
            failed_release=release_dir,
            prior_was_healthy=prior_target_was_answering,
        )

        atomic_symlink_switch(current_link, release_dir)
        try:
            service_restarter(service_name)
        except Exception as exc:
            _rollback_and_verify(
                reason=f"restart failed for {target_sha}: {exc}",
                target_sha=target_sha,
                failed_sha_file=failed_sha_file,
                current_link=current_link,
                rollback_target=rollback_target,
                failed_release=release_dir,
                service_name=service_name,
                health_url=health_url,
                health_timeout_sec=health_timeout_sec,
                health_poll_interval_sec=health_poll_interval_sec,
                service_restarter=service_restarter,
                health_fetcher=health_fetcher,
            )

        ok, last_seen = _wait_for_health_version(
            expected_sha=target_sha,
            health_url=health_url,
            timeout_sec=health_timeout_sec,
            poll_interval_sec=health_poll_interval_sec,
            health_fetcher=health_fetcher,
        )
        if ok:
            if failed_sha_file.exists():
                failed_sha_file.unlink()
            bin_dir = app_root / "bin"
            bin_dir.mkdir(parents=True, exist_ok=True)
            self_src = release_dir / "ops" / "github_auto_deploy.py"
            if self_src.exists():
                tmp_bin = bin_dir / ".github_auto_deploy.py.new"
                shutil.copy2(self_src, tmp_bin)
                os.chmod(tmp_bin, 0o755)
                tmp_bin.replace(bin_dir / "github_auto_deploy.py")

            keep = {release_dir.resolve()}
            if previous_link.is_symlink():
                keep.add(previous_link.resolve())
            if prior_target is not None:
                keep.add(prior_target)
            _prune_old_releases(releases_dir, keep_paths=keep)
            LOGGER.info(
                "deploy_succeeded sha=%s previous=%s",
                target_sha[:12],
                (answering_before or "none")[:12],
            )
            return DeployResult(
                outcome="deployed",
                target_sha=target_sha,
                previous_sha=answering_before,
            )

        _rollback_and_verify(
            reason=(
                f"release {target_sha} did not answer health check within "
                f"{health_timeout_sec}s (answering={last_seen!r})"
            ),
            target_sha=target_sha,
            failed_sha_file=failed_sha_file,
            current_link=current_link,
            rollback_target=rollback_target,
            failed_release=release_dir,
            service_name=service_name,
            health_url=health_url,
            health_timeout_sec=health_timeout_sec,
            health_poll_interval_sec=health_poll_interval_sec,
            service_restarter=service_restarter,
            health_fetcher=health_fetcher,
        )
        raise AssertionError("unreachable")


def default_app_root() -> str:
    env_val = os.environ.get("XREVIEW_APP_ROOT", "").strip()
    if env_val:
        return env_val
    here = Path(__file__).resolve().parent
    if here.name == "bin":
        return str(here.parent)
    return "/opt/cross-review"


def default_health_url() -> str:
    explicit = os.environ.get("XREVIEW_HEALTH_URL", "").strip()
    if explicit:
        return explicit
    port = os.environ.get("XREVIEW_PORT", "8765").strip() or "8765"
    return f"http://127.0.0.1:{port}/api/health"


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Pull and deploy latest CI-green GitHub release")
    parser.add_argument(
        "--app-root",
        default=default_app_root(),
    )
    parser.add_argument(
        "--github-repo",
        default=os.environ.get("XREVIEW_GITHUB_REPO", "anton-vinogradov/cross-review"),
    )
    parser.add_argument(
        "--branch",
        default=os.environ.get("XREVIEW_GITHUB_BRANCH", "main"),
    )
    parser.add_argument(
        "--health-url",
        default=default_health_url(),
    )
    parser.add_argument(
        "--service-name",
        default=os.environ.get("XREVIEW_SERVICE_NAME", "cross-review.service"),
    )
    parser.add_argument("--skip-ci-check", action="store_true")
    parser.add_argument("--force", action="store_true")
    args = parser.parse_args(argv)

    logging.basicConfig(
        level=logging.INFO,
        format="%(asctime)s %(levelname)s %(name)s %(message)s",
    )
    token = os.environ.get("XREVIEW_GITHUB_TOKEN") or None
    tg_conf_env = os.environ.get("XREVIEW_TELEGRAM_CONFIG", "").strip()
    tg_conf = Path(tg_conf_env) if tg_conf_env else DEFAULT_TELEGRAM_CONF_PATH
    tg_enabled = os.environ.get("XREVIEW_TELEGRAM_ENABLED", "true").strip().lower() not in (
        "0",
        "false",
        "no",
        "off",
    )
    want_tg_sync = tg_enabled and (
        tg_conf.is_file()
        or os.environ.get("XREVIEW_SYNC_TELEGRAM_CLI", "").strip().lower()
        in ("1", "true", "yes", "on")
    )
    tg_bin_env = os.environ.get("XREVIEW_TELEGRAM_BIN", "").strip()
    tg_bin = Path(tg_bin_env) if tg_bin_env else DEFAULT_TELEGRAM_CLI_BIN
    if "XREVIEW_TELEGRAM_CLI_SHA" in os.environ:
        tg_cli_sha: str | None = os.environ["XREVIEW_TELEGRAM_CLI_SHA"].strip() or None
    else:
        tg_cli_sha = DEFAULT_TELEGRAM_CLI_SHA
    result = run_deploy_cycle(
        app_root=Path(args.app_root),
        github_repo=args.github_repo,
        branch=args.branch,
        health_url=args.health_url,
        service_name=args.service_name,
        skip_ci_check=args.skip_ci_check,
        force=args.force,
        github_token=token,
        sync_telegram_cli=want_tg_sync,
        telegram_cli_clone_url=os.environ.get(
            "XREVIEW_TELEGRAM_CLI_REPO_URL", DEFAULT_TELEGRAM_CLI_REPO_URL
        ),
        telegram_cli_branch=os.environ.get(
            "XREVIEW_TELEGRAM_CLI_BRANCH", DEFAULT_TELEGRAM_CLI_BRANCH
        ),
        telegram_cli_expected_sha=tg_cli_sha,
        telegram_cli_bin=tg_bin,
        telegram_conf_path=tg_conf,
    )
    print(json.dumps(result.__dict__, ensure_ascii=False))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
