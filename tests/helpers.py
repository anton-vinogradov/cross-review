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
    DEFAULT_WEBHOOK_MAX_ATTEMPTS,
    DEFAULT_WEBHOOK_RETRY_BASE_SEC,
    DEFAULT_WEBHOOK_TIMEOUT_SEC,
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
        *,
        notify_webhook_url: str | None = None,
        notify_webhook_timeout_sec: float = DEFAULT_WEBHOOK_TIMEOUT_SEC,
        notify_webhook_max_attempts: int = DEFAULT_WEBHOOK_MAX_ATTEMPTS,
        notify_webhook_retry_base_sec: float = DEFAULT_WEBHOOK_RETRY_BASE_SEC,
        public_base_url: str | None = None,
        webhook_sender: Callable[[str, dict[str, str], bytes, float], tuple[int, str]] | None = None,
    ) -> None:
        self.db_path = db_path
        self.admin_token = admin_token
        self.require_write_auth = require_write_auth
        self.require_read_auth = require_read_auth
        self.sse_keepalive_sec = sse_keepalive_sec
        self.opponent_timeout_sec = opponent_timeout_sec
        self.pickup_timeout_sec = pickup_timeout_sec
        self._clock = clock
        self.version = version
        self.notify_webhook_url = notify_webhook_url
        self.notify_webhook_timeout_sec = notify_webhook_timeout_sec
        self.notify_webhook_max_attempts = notify_webhook_max_attempts
        self.notify_webhook_retry_base_sec = notify_webhook_retry_base_sec
        self.public_base_url = public_base_url
        self.webhook_sender = webhook_sender
        self.store = self._build_store(clock)
        self.app = ReviewHTTPApp(
            self.store,
            require_write_auth=require_write_auth,
            require_read_auth=require_read_auth,
            sse_keepalive_sec=sse_keepalive_sec,
            version=self.version,
        )
        self.transport = socketpair_http_transport(self._get_app)
        self.sse_opener = socketpair_sse_opener(self._get_app)

    def _build_store(self, clock: Callable[[], float] | None) -> ReviewStore:
        kwargs = {
            "admin_token": self.admin_token,
            "opponent_timeout_sec": self.opponent_timeout_sec,
            "pickup_timeout_sec": self.pickup_timeout_sec,
            "notify_webhook_url": self.notify_webhook_url,
            "notify_webhook_timeout_sec": self.notify_webhook_timeout_sec,
            "notify_webhook_max_attempts": self.notify_webhook_max_attempts,
            "notify_webhook_retry_base_sec": self.notify_webhook_retry_base_sec,
            "public_base_url": self.public_base_url,
            "webhook_sender": self.webhook_sender,
        }
        if clock is not None:
            return ReviewStore(self.db_path, clock=clock, **kwargs)
        return ReviewStore(self.db_path, **kwargs)

    def _get_app(self) -> ReviewHTTPApp:
        return self.app

    def close(self) -> None:
        self.app.stop_event.set()
        self.store.close()

    def restart(
        self,
        clock: Callable[[], float] | None = None,
        version: str | None = None,
        *,
        notify_webhook_url: str | None = None,
        public_base_url: str | None = None,
        webhook_sender: Callable[[str, dict[str, str], bytes, float], tuple[int, str]] | None = None,
    ) -> None:
        self.close()
        if clock is not None:
            self._clock = clock
        if version is not None:
            self.version = version
        if notify_webhook_url is not None:
            self.notify_webhook_url = notify_webhook_url
        if public_base_url is not None:
            self.public_base_url = public_base_url
        if webhook_sender is not None:
            self.webhook_sender = webhook_sender
        self.store = self._build_store(self._clock)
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
