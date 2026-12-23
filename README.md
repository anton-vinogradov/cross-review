# Cross-Review

[English](README.md) | [Русский](README.ru.md)

Cross-Review coordinates automated multi-round code review between two coding agents, such as Antigravity and Codex, through an HTTP server, SQLite store, and live status dashboard. The repository serves both as the review server package and as an installable agent skill (`SKILL.md` / `SKILL.ru.md`).

## Install as an Agent Skill

If your agent supports skills, file access, and shell commands, send it this prompt:

```text
Install cross-review from https://github.com/anton-vinogradov/cross-review as a skill for the current agent.
Use the skill installation method and skill directory supported by this agent.
Prefer a standalone Git clone if supported. Leave automatic updates disabled.
Verify that the skill is available.
```

### Manual Installation in Codex

```sh
git clone --branch main https://github.com/anton-vinogradov/cross-review.git "$HOME/.agents/skills/cross-review"
```

### Manual Installation in Antigravity

Clone into `~/.gemini/config/skills/cross-review` (or wrap inside `~/.gemini/config/plugins/cross-review/skills/cross-review` with a `plugin.json` manifest):

```sh
git clone --branch main https://github.com/anton-vinogradov/cross-review.git "$HOME/.gemini/config/skills/cross-review"
```

### Save Your Server URL and Token Once

Save the review server URL and `admin.token` locally on the machine running the agents (`0700` / `0600` permissions):

```sh
mkdir -p "$HOME/.config/xreview" && chmod 700 "$HOME/.config/xreview"
PYTHONPATH="$HOME/.agents/skills/cross-review" python3 -m xreview.cli configure --server http://<server-host>:8765
# Copy admin.token from /etc/cross-review/admin.token on the server into ~/.config/xreview/admin.token (chmod 600)
```

After setup, start a cross-review from chat with one sentence:

> Use `$cross-review` to run a cross-review of this branch with Codex and fix confirmed findings within scope.

### Optional Skill Auto-Updates

Automatic updates are disabled by default. Enable or disable fast-forward updates (checked at most once per 24 hours, preserving any local edits) per skill clone:

```sh
python3 "$HOME/.agents/skills/cross-review/scripts/update.py" --enable
python3 "$HOME/.agents/skills/cross-review/scripts/update.py" --force
python3 "$HOME/.agents/skills/cross-review/scripts/update.py" --disable
```

Enabling updates allows applying future commits from `main` of this repository, including updates to `scripts/update.py` and `xreview/`, only within that skill directory.

## Components

- `SKILL.md`, `SKILL.ru.md`, `agents/openai.yaml`, `scripts/update.py` — installable agent skill and opt-in updater.
- `xreview.server` — HTTP server, transactional SQLite state machine, and browser status page.
- `xreview.launcher` — external role runner that prepares `git worktree` state and runs `codex exec` or local scripts.
- `xreview.cli` — CLI helper for configuring the client, creating sessions, and submitting turns from an interactive chat.
- `ops/install-server.sh` and `ops/github_auto_deploy.py` — `systemd` installer and CI-gated GitHub pull deployer with automatic rollback.
- `scripts/install-git-hooks.sh` and `deploy.sh` — local `post-commit` auto-push hook and on-demand deployment script.

## Manual CLI Quick Start

Prepare two separate `git worktree` directories of the target project: a dedicated task branch for the developer and a `detached HEAD` copy for the reviewer.

1. Create a session (uses `~/.config/xreview/config.json` and `~/.config/xreview/admin.token` by default):

```sh
python3 -m xreview.cli create-session \
  --title "Fix receipt persistence" \
  --goal "Preserve idempotency receipts across process restarts" \
  --repo /path/to/dev-worktree \
  --base-rev main \
  --head-rev HEAD \
  --developer-client antigravity \
  --reviewer-client codex
```

2. Start the external reviewer launcher for Codex:

```sh
python3 -m xreview.launcher \
  --session <SESSION_ID> \
  --role reviewer \
  --worktree /path/to/reviewer-worktree \
  --adapter codex
```

3. Open `<server>/#session=<SESSION_ID>`, paste `admin.token` or `human.token` in the top bar for human controls, and submit the developer turn:

```sh
python3 -m xreview.cli submit \
  --session <SESSION_ID> \
  --role developer \
  --worktree /path/to/dev-worktree \
  --receipt-file /tmp/xreview-dev-submit.json \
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

The installer creates `/etc/cross-review/env`, `/etc/cross-review/admin.token`, `cross-review.service`, and `cross-review-deploy.timer`. Every minute the timer checks `git ls-remote`, verifies the GitHub `tests` check run on new commits, runs tests in a staging release, switches `/opt/cross-review/current`, and checks `http://127.0.0.1:8765/api/health`.

To enable automatic push on every local commit to `main` and bind your target SSH host locally without committing it:

```sh
git config xreview.deployHost <ssh-host>
./scripts/install-git-hooks.sh
```

## Troubleshooting and Recovery

- **Interrupted launcher.** Restart `xreview.launcher` with the same `--state-dir`. It replays a saved receipt or pauses the session in `needs_human` without duplicating commits.
- **Failed deployment.** If a new release fails `/api/health` within 20 seconds, `github_auto_deploy.py` restores `/opt/cross-review/previous`, records `failed-sha`, and logs the error in `journalctl -u cross-review-deploy.service`.
- **Dirty reviewer worktree.** `xreview.launcher` never deletes unexpected files in the reviewer worktree. Inspect `git status`, clean or save the files manually, and restart the launcher.

## Running Tests

```sh
python3 -B -m unittest discover -s tests -v
```
