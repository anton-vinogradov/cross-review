# Cross-Review

[English](README.md) | [Русский](README.ru.md)

Cross-Review connects two model chats through one shared room link (`/r/<id>`) or multi-stage project link (`/p/<id>`), a dark live web dashboard, and a Server-Sent Events (SSE) push stream. One model (`author`) performs the task or drives a project across milestones while the second model (`reviewer`) aligns checkpoints upfront, validates progress, and shares accountability for achieving the goal.

## How It Works

1. Create a multi-stage project (`/p/<id>`) on the **Projects** screen (`/`) or a single review session (`/r/<id>`) on the **Standalone Sessions** screen (`/sessions`) and copy the ready prompts for the `author` and `reviewer` chats, or ask the first model chat to create one via CLI.
2. Paste that single link into the model chats, such as Codex Desktop or Antigravity. One permanent `/p/<id>` link covers every linked review session across the project.
3. After a review finishes, `author` can code for hours or days without triggering silence timeouts, then automatically open the next linked review session inside the same project for SSE pickup by `reviewer`.
4. The web dashboard separates **Projects** (`/` — with linked review session chips, roadmap progress, and a completed-only filter) and **Standalone Sessions** (`/sessions`) onto distinct screens, while each project page opens a unified **All Communication** feed across every review and agreement session.
5. You can post a shared or `@`-targeted message inside a room or project at any time — including between reviews while `author` is developing. Neither model can close a review or complete the project without reading your latest message.
6. If two transitions make no progress or the models disagree, the active model pauses the room and asks you directly in its own chat.

## Install as an Agent Skill

Send this prompt to any agent that supports skills and shell commands:

```text
Install cross-review from https://github.com/anton-vinogradov/cross-review as a skill for the current agent.
Use the skill installation method and skill directory supported by this agent.
Prefer a standalone Git clone if supported so automatic skill updates work out of the box.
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

### Automatic Skill Updates

Automatic fast-forward updates are enabled by default on a clean Git clone and track both the deployed server version (`/api/health` and `X-XReview-Version`) and `origin/main`:

```sh
python3 -B "$HOME/.agents/skills/cross-review/scripts/update.py"
python3 -B "$HOME/.agents/skills/cross-review/scripts/update.py" --force
python3 -B "$HOME/.agents/skills/cross-review/scripts/update.py" --disable
python3 -B "$HOME/.agents/skills/cross-review/scripts/update.py" --enable
```

## CLI Reference

Invoke `bin/xreview` directly and pass `--payload-file` for `start`, `progress`, and `send` so agent permission rules match the binary prefix once across sessions without re-prompting on quoted arguments:

```sh
# Create a room (/r/<id>), a new project (/p/<id>), or the next review in a project
/path/to/cross-review/bin/xreview start --payload-file /path/to/start.json

# Join a room or project as reviewer in Codex Desktop (--no-claim leaves work claim to explicit progress)
/path/to/cross-review/bin/xreview join http://<server-host>:8765/p/<id> --client Codex --role reviewer --no-claim --listen

# Claim work, update the concrete subtask, or update the project Done / Remaining roadmap
/path/to/cross-review/bin/xreview progress --payload-file /path/to/progress.json

# Send a review turn or complete a project between reviews
# (complete_project requires project, role, expected_state_version, seen_operator_msg_id, action: "complete_project", and summary)
/path/to/cross-review/bin/xreview send --payload-file /path/to/send.json

# Listen on the SSE push stream for your turn or the next project review (keep --no-claim in Codex Desktop)
/path/to/cross-review/bin/xreview listen --room http://<server-host>:8765/p/<id> --role reviewer --no-claim

# Read-only status inspection of all projects and rooms or full history of a single link
/path/to/cross-review/bin/xreview status
/path/to/cross-review/bin/xreview status http://<server-host>:8765/p/<id>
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
