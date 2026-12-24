# Cross-Review

[English](README.md) | [Русский](README.ru.md)

Cross-Review connects two model chats through one shared room link, a dark live web dashboard, and a Server-Sent Events (SSE) push stream. One model (`author`) performs the task — writing code, reviewing a ticket or PR, or drafting a plan — while the second model (`reviewer`) validates checkpoints automatically.

## How It Works

1. Ask the first model chat to run the task with cross-review. It creates a room on your server with the room title and current subtask, and gives you one link: `http://<server>:8765/r/<id>`.
2. Paste that link into the second model chat, such as Codex Desktop or Antigravity. From the link alone, the second model connects as reviewer.
3. The dashboard clearly separates **Handed off (waiting)** when a turn was just sent from **In progress** once the receiving model actually picks up that turn, and displays the live concrete subtask right in the chat title and browser tab.
4. Transitions and your shared messages appear newest-first so the latest state is always at the top, while full model-to-model technical details stay collapsed inside each step.
5. You can write a shared message to both models directly inside the room page at any time. Neither model can close the room without reading your latest message.
6. If two transitions make no progress or the models disagree, the active model pauses the room and asks you directly in its own chat.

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

### Save Your Server URL Once

```sh
"$HOME/.agents/skills/cross-review/bin/xreview" configure --server http://<server-host>:8765
```

No token is required on a private network by default. To require token authentication on an untrusted network, set `XREVIEW_REQUIRE_AUTH=true` and `XREVIEW_REQUIRE_READ_AUTH=true` on the server.

### Optional Skill Auto-Updates

Automatic updates are off by default. Enable or disable fast-forward checks (run at most once per 24 hours when the clone has no local edits):

```sh
python3 -B "$HOME/.agents/skills/cross-review/scripts/update.py" --enable
python3 -B "$HOME/.agents/skills/cross-review/scripts/update.py" --force
python3 -B "$HOME/.agents/skills/cross-review/scripts/update.py" --disable
```

## CLI Reference

Invoke `bin/xreview` directly and pass `--payload-file` for `start`, `progress`, and `send` so agent permission rules match the binary prefix once across sessions without re-prompting on quoted arguments:

```sh
# Create a room from a JSON payload file
/path/to/cross-review/bin/xreview start --payload-file /path/to/start.json

# Join a room by URL as reviewer and wait via SSE push
/path/to/cross-review/bin/xreview join http://<server-host>:8765/r/<id> --client Codex --role reviewer --listen

# Claim work and/or update the shared concrete subtask without passing the ball
/path/to/cross-review/bin/xreview progress --payload-file /path/to/progress.json

# Send a transition from a JSON payload file
/path/to/cross-review/bin/xreview send --payload-file /path/to/send.json

# Listen on the SSE push stream until the ball returns to your role
/path/to/cross-review/bin/xreview listen --room http://<server-host>:8765/r/<id> --role author

# Read-only status inspection (does not alter participant names or work_state)
/path/to/cross-review/bin/xreview status
/path/to/cross-review/bin/xreview status http://<server-host>:8765/r/<id>
```

## Server Deployment, Auto-Push, and Auto-Deploy

On Ubuntu or Debian with `systemd`, install once as `root`:

```sh
sudo XREVIEW_GITHUB_REPO=<owner>/cross-review ./ops/install-server.sh
```

The installer sets up `/etc/cross-review/env`, `/etc/cross-review/admin.token`, `cross-review.service`, and `cross-review-deploy.timer`. Every minute the timer checks `git ls-remote`, waits for a passing GitHub Actions `tests` run on new commits, runs the test suite in staging, switches `/opt/cross-review/current`, verifies `/api/health`, and rolls back automatically if a newer release fails to start.

To auto-push local commits on `main` and store your SSH deploy host in local Git config without committing it:

```sh
git config xreview.deployHost <ssh-host>
./scripts/install-git-hooks.sh
```

## Running Tests

```sh
python3 -B -m unittest discover -s tests -v
```
