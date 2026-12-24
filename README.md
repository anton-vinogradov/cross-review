# Cross-Review

[English](README.md) | [Русский](README.ru.md)

Cross-Review connects two coding agent chats — one developing a task and one reviewing it — through a shared room link, a dark-theme live dashboard, and a Server-Sent Events (SSE) push stream.

## How It Works

1. Tell the first model chat: *"Run this development with cross-review."* It creates a room on your server and gives you one link (`http://<server>:8765/r/<id>`).
2. Paste that link into the second model chat (for example, Codex Desktop or Antigravity). From the link alone, the second model connects as reviewer.
3. The developer model decides when to request review (plan, schema, intermediate stage, or final code). The reviewer model replies automatically, asks for missing context when needed, and suggests the next checkpoint.
4. On every transition, the active model reports two short lines for you (`what was done / reviewed` and `what remains / next review`), while detailed model-to-model messages stay collapsed inside each step.
5. If two turns make no progress or the models disagree on requirements, the active model pauses the room and asks you directly in its own chat.

## Install as an Agent Skill

Send this prompt to any agent that supports skills and shell commands:

```text
Install cross-review from https://github.com/anton-vinogradov/cross-review as a skill for the current agent.
Use the skill installation method and skill directory supported by this agent.
Prefer a standalone Git clone if supported. Leave automatic updates disabled.
Verify that the skill is available.
```

### Manual Installation

In Codex:

```sh
git clone --branch main https://github.com/anton-vinogradov/cross-review.git "$HOME/.agents/skills/cross-review"
```

In Antigravity:

```sh
git clone --branch main https://github.com/anton-vinogradov/cross-review.git "$HOME/.gemini/config/skills/cross-review"
```

### Save Your Server URL and Token Once

```sh
mkdir -p "$HOME/.config/xreview" && chmod 700 "$HOME/.config/xreview"
PYTHONPATH="$HOME/.agents/skills/cross-review" python3 -m xreview.cli configure --server http://<server-host>:8765
# Copy /etc/cross-review/admin.token from the server into ~/.config/xreview/admin.token (chmod 600)
```

### Optional Skill Auto-Updates

Automatic updates are off by default. Manage fast-forward updates (checked at most once per 24 hours when the clone has no local edits):

```sh
python3 "$HOME/.agents/skills/cross-review/scripts/update.py" --enable
python3 "$HOME/.agents/skills/cross-review/scripts/update.py" --force
python3 "$HOME/.agents/skills/cross-review/scripts/update.py" --disable
```

## CLI Reference

```sh
# Create a room as developer and get its shareable URL
python3 -m xreview.cli start --title "WebSocket reconnect" --client "Antigravity"

# Join a room by URL as reviewer and wait via SSE push
python3 -m xreview.cli join "http://<server-host>:8765/r/<id>" --client "Codex" --listen

# Send a transition (reads technical details for the partner model from stdin)
python3 -m xreview.cli send \
  --room "http://<server-host>:8765/r/<id>" \
  --role developer \
  --summary "Implemented SQLite schema and room endpoints." \
  --next "Add SSE reconnect tests after schema review." <<'EOF'
Please review xreview/store.py and xreview/server.py on branch feat/sse.
EOF

# Listen on the SSE push stream until the ball returns to your role
python3 -m xreview.cli listen --room "http://<server-host>:8765/r/<id>" --role developer

# Inspect all rooms or one room
python3 -m xreview.cli status
python3 -m xreview.cli status "http://<server-host>:8765/r/<id>"
```

## Server Deployment, Auto-Push, and Auto-Deploy

On Ubuntu/Debian with `systemd`, install once as `root`:

```sh
sudo XREVIEW_GITHUB_REPO=<owner>/cross-review ./ops/install-server.sh
```

The installer sets up `/etc/cross-review/env`, `/etc/cross-review/admin.token`, `cross-review.service`, and `cross-review-deploy.timer`. Every minute the timer checks `git ls-remote`, waits for a passing GitHub Actions `tests` check run on new commits, runs the test suite in staging, switches `/opt/cross-review/current`, verifies `http://127.0.0.1:8765/api/health`, and rolls back automatically on failure.

To auto-push local commits on `main` and store your SSH deploy target locally without committing it:

```sh
git config xreview.deployHost <ssh-host>
./scripts/install-git-hooks.sh
```

## Running Tests

```sh
python3 -B -m unittest discover -s tests -v
```
