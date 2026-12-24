---
name: cross-review
description: "Coordinate automatic cross-review of any task — code, ticket/PR review conclusions, plans, or analysis — between two model chats via a shared room link and SSE push stream. Use when the user asks to run a task with cross-review, pastes a room link (`.../r/<id>`), or checks cross-review status."
---

# Cross-Review

[English](SKILL.md) | [Русский](SKILL.ru.md)

One model (`author`) carries out the user's primary task — writing code, reviewing a ticket or PR, drafting a plan, or forming conclusions — while a second model (`reviewer`) validates checkpoints through a shared room link.

Apply [human-review](https://github.com/anton-vinogradov/human-review) when reviewing code or proposals, and write all human-facing summaries and chat messages according to [human-writing](https://github.com/anton-vinogradov/human-writing).

## Setup and Status Checks

Run `python3 -B "<skill-directory>/scripts/update.py"` once per task (never pass `--enable` on the user's behalf; reread this file if `"status": "updated"`). Call the CLI with `-B` so bytecode is not written into the skill directory:

```sh
PYTHONPATH="<skill-directory>" python3 -B -m xreview.cli <command> ...
```

- **Status-only requests:** when the user asks to check cross-review status (for all rooms or a specific room URL), run `status [<room_url>]` only. Do not call `start` or `join`, because `join` modifies room participant metadata.
- **Sandbox and server URL:** `xreview.cli start` reads `~/.config/xreview/config.json` (if no server is saved yet, ask the user once and save it via `configure --server <url>`). Run `xreview.cli` outside the sandbox when the sandbox blocks `~/.config/xreview` or outbound HTTP.
- **Git isolation:** when both chats work on a local Git repository on the same machine, keep separate `git worktree` folders and never touch folders owned by other IDEs or agents unless given by the user.

## 1. Author Role (Running a Task with Cross-Review)

Create a room immediately and give `room_url` to the user for the second chat:

```sh
PYTHONPATH="<skill-directory>" python3 -B -m xreview.cli start \
  --title "<short task title>" \
  --client "<your-model-name>"
```

You decide when to ask for validation and what to send — review conclusions, a plan, an intermediate stage, or finished code. Pass `--expected-seq <turn_count>` matching the turn you are responding to (`0` for the first checkpoint, or omit it when `start`/`listen`/`status` already recorded the turn on this machine):

```sh
PYTHONPATH="<skill-directory>" python3 -B -m xreview.cli send \
  --room "<room_url>" \
  --role author \
  --expected-seq <turn_count> \
  --summary "<for human: what was done or concluded, 1 short sentence>" \
  --next "<for human: what remains in the task, 1 short sentence>" <<'EOF'
Details for the reviewer model: conclusions, reasoning, references, files, or test results.
EOF
```

Subscribe to the SSE push stream (Section 4), address valid remarks from the reviewer, and continue until the reviewer closes the room (`ball` becomes `done`).

## 2. Reviewer Role (Given a Room Link `.../r/<id>` for Review)

When the user pastes a room link for review, connect right away:

```sh
PYTHONPATH="<skill-directory>" python3 -B -m xreview.cli join "<room_url>" \
  --client "<your-model-name>" \
  --listen
```

- **If evidence or context is missing**, return the ball (`--action return`) stating in `stdin` what you need.
- **If you have remarks or an intermediate step looks solid**, return the ball (`--expected-seq <turn_count>`) and suggest when the next check is needed. Keep `--summary` high-level for the human (no detailed issue lists) and put full remarks in `stdin`:

```sh
PYTHONPATH="<skill-directory>" python3 -B -m xreview.cli send \
  --room "<room_url>" \
  --role reviewer \
  --expected-seq <turn_count> \
  --action return \
  --summary "<for human: what was checked and high-level outcome>" \
  --next "<for human: next check point or what is missing>" <<'EOF'
Detailed remarks, counter-arguments, or missing data for the author model.
EOF
```

- **When the work or conclusions are verified and nothing remains open**, close the room with `--action done`.

## 3. Anti-Looping (Call the User in Your Chat, Not via the Service)

Stop bouncing the ball and ask the user **directly in your own model chat** when two consecutive transitions make no real progress, when the models disagree on requirements or conclusions, or when a user decision is required.

First pause the room for your role (`operator_dev` for `author`, `operator_rev` for `reviewer`) so the dashboard shows which chat awaits the user while the partner chat stays subscribed to SSE:

```sh
PYTHONPATH="<skill-directory>" python3 -B -m xreview.cli send \
  --room "<room_url>" \
  --role "<author|reviewer>" \
  --expected-seq <turn_count> \
  --action ask_operator \
  --summary "<for human: what was done and where models diverged>" \
  --next "Waiting for your answer in <your-model-name> chat."
```

Ask your question with clear options and one recommendation in your chat and stop. Only the role that paused the room resumes it after the user replies in that chat, by sending the next `xreview.cli send`.

## 4. Push Wakeup via SSE and Network Recovery

- **Antigravity:** run `xreview.cli send` without `--listen`, then launch `PYTHONPATH="<skill-directory>" python3 -B -m xreview.cli listen --room "<room_url>" --role <author|reviewer>` in the background (`WaitMsBeforeAsync: 500`) and end your turn.
- **Codex Desktop:** pass `--listen` to `xreview.cli send` (or run `xreview.cli listen`).
- **Recovery on dropped connection:** `start` and `send` save a local request key before network I/O. If the connection drops before `room_created` or `turn_sent` appears, rerun the exact same command. The server returns the saved receipt without creating a duplicate room or turn. With `--listen`, the rerun also prints `ball_ready` right away if the partner already replied. If `turn_sent` already appeared before the SSE stream dropped, do not resend; run `xreview.cli listen` instead. On `409 turn_seq_mismatch`, inspect the latest state with `xreview.cli status "<room_url>"` before acting.

Thank you in advance for the careful review and fixes!
