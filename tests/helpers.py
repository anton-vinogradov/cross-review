"""Shared test fixtures for creating real Git worktrees and HTTP wire clients."""

from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path
import subprocess
from typing import Callable

from xreview.client import ReviewClient, socketpair_http_transport
from xreview.git_ops import git_rev_parse
from xreview.server import ReviewHTTPApp
from xreview.store import ReviewStore


def run_git(cwd: Path, *args: str) -> str:
    proc = subprocess.run(
        ["git", "-C", str(cwd), *args],
        capture_output=True,
        check=True,
    )
    return proc.stdout.decode("utf-8", errors="replace").strip()


@dataclass
class GitWorktreeFixture:
    origin_repo: Path
    dev_worktree: Path
    rev_worktree: Path
    base_sha: str


def create_git_worktrees(root: Path, initial_files: dict[str, str]) -> GitWorktreeFixture:
    origin = root / "repo"
    origin.mkdir(parents=True, exist_ok=True)
    run_git(origin, "init", "-b", "main")
    run_git(origin, "config", "user.name", "Test User")
    run_git(origin, "config", "user.email", "test@example.local")

    for rel_path, content in initial_files.items():
        target = origin / rel_path
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(content, encoding="utf-8")

    run_git(origin, "add", "-A")
    run_git(origin, "commit", "-m", "Base commit")
    base_sha = git_rev_parse(origin, "HEAD")

    dev_wt = root / "wt-developer"
    rev_wt = root / "wt-reviewer"
    run_git(origin, "worktree", "add", "-b", "feat/task", str(dev_wt), base_sha)
    run_git(origin, "worktree", "add", "--detach", str(rev_wt), base_sha)
    return GitWorktreeFixture(
        origin_repo=origin,
        dev_worktree=dev_wt,
        rev_worktree=rev_wt,
        base_sha=base_sha,
    )


def commit_files(worktree: Path, files: dict[str, str], message: str) -> str:
    for rel_path, content in files.items():
        target = worktree / rel_path
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(content, encoding="utf-8")
    run_git(worktree, "add", "-A", "--", *files.keys())
    run_git(worktree, "commit", "-m", message)
    return git_rev_parse(worktree, "HEAD")


class SwappableServerHarness:
    """Hosts ReviewStore + ReviewHTTPApp over real HTTP/1.1 socketpair transport."""

    def __init__(self, db_path: Path, admin_token: str = "admin-secret-token") -> None:
        self.db_path = db_path
        self.admin_token = admin_token
        self.store = ReviewStore(db_path, admin_token=admin_token)
        self.app = ReviewHTTPApp(self.store)
        self.transport = socketpair_http_transport(self._get_app)

    def _get_app(self) -> ReviewHTTPApp:
        return self.app

    def restart(self, clock: Callable[[], float] | None = None) -> None:
        kwargs = {"admin_token": self.admin_token}
        if clock is not None:
            self.store = ReviewStore(self.db_path, clock=clock, admin_token=self.admin_token)
        else:
            self.store = ReviewStore(self.db_path, admin_token=self.admin_token)
        self.app = ReviewHTTPApp(self.store)

    def client(self, token: str | None = None) -> ReviewClient:
        return ReviewClient(
            base_url="http://127.0.0.1:8765",
            token=token,
            transport=self.transport,
        )
