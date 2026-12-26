"""Shared test helpers for Git repositories and HTTP/SSE wire harnesses."""

from __future__ import annotations

from pathlib import Path
import subprocess
from typing import Callable

from xreview.client import ReviewClient, socketpair_http_transport, socketpair_sse_opener
from xreview.server import ReviewHTTPApp
from xreview.store import (
    DEFAULT_OPPONENT_TIMEOUT_SEC,
    DEFAULT_PICKUP_TIMEOUT_SEC,
    ReviewStore,
)


def run_git(cwd: Path, *args: str) -> str:
    proc = subprocess.run(
        ["git", "-C", str(cwd), *args],
        capture_output=True,
        check=True,
    )
    return proc.stdout.decode("utf-8", errors="replace").strip()


def commit_files(worktree: Path, files: dict[str, str], message: str) -> str:
    for rel_path, content in files.items():
        target = worktree / rel_path
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(content, encoding="utf-8")
    run_git(worktree, "add", "-A", "--", *files.keys())
    run_git(worktree, "commit", "-m", message)
    return run_git(worktree, "rev-parse", "HEAD")


class SwappableServerHarness:
    """Hosts ReviewStore + ReviewHTTPApp over real HTTP/1.1 socketpair transport and SSE."""

    def __init__(
        self,
        db_path: Path,
        admin_token: str = "admin-secret-token",
        require_write_auth: bool = False,
        require_read_auth: bool = False,
        sse_keepalive_sec: float = 15.0,
        opponent_timeout_sec: float = DEFAULT_OPPONENT_TIMEOUT_SEC,
        pickup_timeout_sec: float = DEFAULT_PICKUP_TIMEOUT_SEC,
        clock: Callable[[], float] | None = None,
        version: str = "dev",
    ) -> None:
        self.db_path = db_path
        self.admin_token = admin_token
        self.require_write_auth = require_write_auth
        self.require_read_auth = require_read_auth
        self.sse_keepalive_sec = sse_keepalive_sec
        self.opponent_timeout_sec = opponent_timeout_sec
        self.pickup_timeout_sec = pickup_timeout_sec
        self.version = version
        if clock is not None:
            self.store = ReviewStore(
                db_path,
                clock=clock,
                admin_token=admin_token,
                opponent_timeout_sec=opponent_timeout_sec,
                pickup_timeout_sec=pickup_timeout_sec,
            )
        else:
            self.store = ReviewStore(
                db_path,
                admin_token=admin_token,
                opponent_timeout_sec=opponent_timeout_sec,
                pickup_timeout_sec=pickup_timeout_sec,
            )
        self.app = ReviewHTTPApp(
            self.store,
            require_write_auth=require_write_auth,
            require_read_auth=require_read_auth,
            sse_keepalive_sec=sse_keepalive_sec,
            version=self.version,
        )
        self.transport = socketpair_http_transport(self._get_app)
        self.sse_opener = socketpair_sse_opener(self._get_app)

    def _get_app(self) -> ReviewHTTPApp:
        return self.app

    def close(self) -> None:
        self.app.stop_event.set()
        self.store.close()

    def restart(
        self,
        clock: Callable[[], float] | None = None,
        version: str | None = None,
    ) -> None:
        self.close()
        if version is not None:
            self.version = version
        if clock is not None:
            self.store = ReviewStore(
                self.db_path,
                clock=clock,
                admin_token=self.admin_token,
                opponent_timeout_sec=self.opponent_timeout_sec,
                pickup_timeout_sec=self.pickup_timeout_sec,
            )
        else:
            self.store = ReviewStore(
                self.db_path,
                admin_token=self.admin_token,
                opponent_timeout_sec=self.opponent_timeout_sec,
                pickup_timeout_sec=self.pickup_timeout_sec,
            )
        self.app = ReviewHTTPApp(
            self.store,
            require_write_auth=self.require_write_auth,
            require_read_auth=self.require_read_auth,
            sse_keepalive_sec=self.sse_keepalive_sec,
            version=self.version,
        )

    def client(self, token: str | None = None) -> ReviewClient:
        cli_obj = ReviewClient(
            base_url="http://127.0.0.1:8765",
            token=token,
            transport=self.transport,
            sse_opener=self.sse_opener,
        )
        cli_obj._transport = socketpair_http_transport(
            self._get_app,
            on_response_headers=cli_obj._capture_response_headers,
        )
        cli_obj._sse_opener = socketpair_sse_opener(
            self._get_app,
            on_response_headers=cli_obj._capture_response_headers,
        )
        return cli_obj
