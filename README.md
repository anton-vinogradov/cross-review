# Cross-Review

[English](README.md) | [Русский](README.ru.md)

Cross-Review coordinates automated code review rounds between two coding agents, such as Antigravity and Codex, through an HTTP server, SQLite store, and live status dashboard.

## Components

- `xreview.server` — HTTP server, transactional SQLite state machine, and browser status page.
- `xreview.launcher` — external role runner that prepares `git worktree` state and runs `codex exec` or local scripts.
- `xreview.cli` — CLI helper for creating sessions and submitting turns from an interactive chat.
- `ops/install-server.sh` and `ops/github_auto_deploy.py` — `systemd` installer and CI-gated GitHub pull deployer with automatic rollback.
- `scripts/install-git-hooks.sh` and `deploy.sh` — local `post-commit` auto-push hook and on-demand deployment script.

## Prerequisites

Run commands from the repository root with Python 3.11+ and Git 2.38+. Create two separate `git worktree` directories of the target project: a dedicated task branch for the developer and a `detached HEAD` copy for the reviewer.

## Quick Start on One Machine

1. Start the server:

```sh
python3 -m xreview.server \
  --db /tmp/xreview/xreview.db \
  --admin-token-file /tmp/xreview/admin.token \
  --host 127.0.0.1 \
  --port 8765
```

2. Create a review session and per-role tokens (`--base-rev` pins the branch point, `--head-rev` records the developer's current `HEAD`):

```sh
python3 -m xreview.cli --server http://127.0.0.1:8765 create-session \
  --admin-token-file /tmp/xreview/admin.token \
  --secrets-dir /tmp/xreview/secrets \
  --title "Fix receipt persistence" \
  --goal "Preserve idempotency receipts across process restarts" \
  --repo /path/to/dev-worktree \
  --base-rev main \
  --head-rev HEAD \
  --developer-client antigravity \
  --reviewer-client codex \
  --max-rounds 3
```

3. Start the external reviewer launcher for Codex:

```sh
python3 -m xreview.launcher \
  --server http://127.0.0.1:8765 \
  --session <SESSION_ID> \
  --role reviewer \
  --token-file /tmp/xreview/secrets/<SESSION_ID>/reviewer.token \
  --worktree /path/to/reviewer-worktree \
  --state-dir /tmp/xreview/reviewer-state \
  --adapter codex
```

Open `http://127.0.0.1:8765/#session=<SESSION_ID>` and confirm that the reviewer card shows `ждёт хода`. Paste `human.token` (or `admin.token`) into the top bar to enable control buttons.

4. Commit changes on the developer branch and submit the turn:

```sh
python3 -m xreview.cli --server http://127.0.0.1:8765 submit \
  --session <SESSION_ID> \
  --role developer \
  --token-file /tmp/xreview/secrets/<SESSION_ID>/developer.token \
  --worktree /path/to/dev-worktree \
  --receipt-file /tmp/xreview/dev-submit-receipt.json \
  --wait <<'EOF'
{
  "decision": "ready",
  "summary": "Persist receipts to SQLite",
  "checks": ["python3 -m unittest"],
  "files": ["xreview/store.py"]
}
EOF
```

When developer and reviewer run on separate machines, pass `--auto-push --git-remote origin` on developer submit and `--git-remote origin` on the reviewer launcher.

## Server Deployment, Auto-Push, and Auto-Deploy

On an Ubuntu/Debian host with `systemd`, run the installer once as `root`:

```sh
sudo XREVIEW_GITHUB_REPO=<owner>/cross-review ./ops/install-server.sh
```

The installer creates `/etc/cross-review/env`, `/etc/cross-review/admin.token`, `cross-review.service`, and `cross-review-deploy.timer`. Every minute the timer checks GitHub for a new `main` commit with a green `tests` check, runs tests in a staging release, switches `/opt/cross-review/current`, and verifies `http://127.0.0.1:8765/api/health`.

To enable automatic push on every local commit to `main` and bind your target SSH host locally without committing it:

```sh
git config xreview.deployHost <ssh-host>
./scripts/install-git-hooks.sh
```

## Troubleshooting and Recovery

- **Interrupted launcher.** Restart `xreview.launcher` with the same `--state-dir`. It replays a saved receipt or pauses the session in `needs_human` without duplicating commits.
- **Failed deployment.** If a new release fails the `/api/health` check within 20 seconds, `github_auto_deploy.py` restores `/opt/cross-review/previous`, records `failed-sha`, and logs the error in `journalctl -u cross-review-deploy.service`.
- **Dirty reviewer worktree.** `xreview.launcher` never deletes unexpected files in the reviewer worktree. Inspect `git status`, clean or save the files manually, and restart the launcher.

## Running Tests

```sh
python3 -m unittest discover -s tests -v
```
