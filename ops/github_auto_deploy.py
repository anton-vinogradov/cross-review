#!/usr/bin/env python3
"""Pull-based GitHub auto-deployer with CI check verification and rollback."""

from __future__ import annotations

import argparse
from dataclasses import dataclass
import fcntl
import json
import logging
import os
from pathlib import Path
import shutil
import subprocess
import time
from typing import Any, Callable
from urllib.error import HTTPError, URLError
from urllib.request import Request, urlopen

LOGGER = logging.getLogger("xreview.deploy")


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

        # Run test suite inside staging release before activating it.
        test_tmp = staging.parent / f".test-tmp-{os.getpid()}"
        test_tmp.mkdir(parents=True, exist_ok=True)
        env = dict(os.environ)
        env["PYTHONPYCACHEPREFIX"] = str(test_tmp / "pycache")
        env["TMPDIR"] = str(test_tmp)
        try:
            test_proc = subprocess.run(
                ["python3", "-m", "unittest", "discover", "-s", "tests", "-q"],
                cwd=str(staging),
                env=env,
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
            if recorded_failed == target_sha:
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

        # Save previous working target ONLY if the running instance was healthy.
        prior_target: Path | None = None
        if current_link.is_symlink():
            resolved_curr = current_link.resolve()
            if resolved_curr.exists():
                prior_target = resolved_curr
                if answering_before is not None and resolved_curr != release_dir.resolve():
                    atomic_symlink_switch(previous_link, resolved_curr)

        atomic_symlink_switch(current_link, release_dir)
        try:
            service_restarter(service_name)
        except Exception as exc:
            failed_sha_file.write_text(target_sha + "\n", encoding="utf-8")
            if previous_link.is_symlink() and previous_link.resolve().exists():
                atomic_symlink_switch(current_link, previous_link.resolve())
                try:
                    service_restarter(service_name)
                except Exception:
                    pass
            raise DeployError(f"restart failed for {target_sha}, rolled back: {exc}") from exc

        deadline = time.monotonic() + health_timeout_sec
        last_seen: str | None = None
        while time.monotonic() < deadline:
            last_seen = health_fetcher(health_url)
            if last_seen == target_sha:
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
            time.sleep(health_poll_interval_sec)

        # Health check timed out: record failed SHA and roll back to previous healthy release.
        failed_sha_file.write_text(target_sha + "\n", encoding="utf-8")
        rollback_target = previous_link.resolve() if previous_link.is_symlink() else prior_target
        if rollback_target is not None and rollback_target.exists():
            atomic_symlink_switch(current_link, rollback_target)
            try:
                service_restarter(service_name)
            except Exception as rb_exc:
                raise DeployError(
                    f"release {target_sha} failed health check (answering={last_seen!r}) and rollback restart failed: {rb_exc}"
                ) from rb_exc
        raise DeployError(
            f"release {target_sha} did not answer health check within {health_timeout_sec}s (answering={last_seen!r}); rolled back"
        )


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Pull and deploy latest CI-green GitHub release")
    parser.add_argument(
        "--app-root",
        default=os.environ.get("XREVIEW_APP_ROOT", "/opt/cross-review"),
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
        default=os.environ.get("XREVIEW_HEALTH_URL", "http://127.0.0.1:8765/api/health"),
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
    result = run_deploy_cycle(
        app_root=Path(args.app_root),
        github_repo=args.github_repo,
        branch=args.branch,
        health_url=args.health_url,
        service_name=args.service_name,
        skip_ci_check=args.skip_ci_check,
        force=args.force,
        github_token=token,
    )
    print(json.dumps(result.__dict__, ensure_ascii=False))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
