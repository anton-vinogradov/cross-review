---
name: cross-review
description: "Coordinate automatic cross-review of any task — code, ticket/PR review conclusions, plans, or analysis — between two model chats via a shared room link and SSE push stream. Use when the user asks to run a task with cross-review, pastes a room link (`.../r/<id>`), or checks cross-review status."
---

# Cross-Review

[English](SKILL.md) | [Русский](SKILL.ru.md)

One model (`author`) carries out the user's primary task — writing code, reviewing a ticket or PR, drafting a plan, or forming conclusions — while a second model (`reviewer`) validates checkpoints through a shared room link.

Apply [human-review](https://github.com/anton-vinogradov/human-review) when reviewing code or proposals, and write all human-facing summaries and chat messages according to [human-writing](https://github.com/anton-vinogradov/human-writing).

## Setup

Run `python3 "<skill-directory>/scripts/update.py"` once per task (never pass `--enable` on the user's behalf; reread this file if `"status": "updated"`). Call the CLI from `<skill-directory>`:

```sh
PYTHONPATH="<skill-directory>" python3 -m xreview.cli <command> ...
```

If no room link was provided yet, run `xreview.cli start` directly (it reads the saved server from `~/.config/xreview/config.json`; if no server was saved yet, ask the user for the server URL once and save it with `configure --server <url>`). Run `xreview.cli` outside the sandbox when the sandbox blocks `~/.config/xreview` or outbound HTTP. If both chats work on a local Git repository on the same machine, use separate `git worktree` folders and never touch other IDEs' or agents' folders unless given by the user.

## 1. Author Role (Running a Task with Cross-Review)

Create a room immediately and give `room_url` to the user for the second chat:

```sh
PYTHONPATH="<skill-directory>" python3 -m xreview.cli start \
  --title "<short task title>" \
  --client "<your-model-name>"
```

You decide when to ask for validation and what to send — review conclusions, a plan, an intermediate stage, or finished code:

```sh
PYTHONPATH="<skill-directory>" python3 -m xreview.cli send \
  --room "<room_url>" \
  --role author \
  --summary "<for human: what was done or concluded, 1 short sentence>" \
  --next "<for human: what remains in the task, 1 short sentence>" <<'EOF'
Details for the reviewer model: conclusions, reasoning, references, files, or test results.
EOF
```

Subscribe to the SSE push stream (Section 4), address valid remarks from the reviewer, and continue until the reviewer closes the room (`ball` becomes `done`).

## 2. Reviewer Role (Given a Room Link `.../r/<id>`)

A room link means the user wants you to cross-check the author's work. Connect right away:

```sh
PYTHONPATH="<skill-directory>" python3 -m xreview.cli join "<room_url>" \
  --client "<your-model-name>" \
  --listen
```

- **If evidence or context is missing**, return the ball (`--action return`) stating in `stdin` what you need.
- **If you have remarks or an intermediate step looks solid**, return the ball and suggest when the next check is needed. Keep `--summary` high-level for the human (no detailed issue lists) and put full remarks in `stdin`:

```sh
PYTHONPATH="<skill-directory>" python3 -m xreview.cli send \
  --room "<room_url>" \
  --role reviewer \
  --action return \
  --summary "<for human: what was checked and high-level outcome>" \
  --next "<for human: next check point or what is missing>" <<'EOF'
Detailed remarks, counter-arguments, or missing data for the author model.
EOF
```

- **When the work or conclusions are verified and nothing remains open**, close the room with `--action done`.

## 3. Anti-Looping (Call the User in Your Chat, Not via the Service)

Stop bouncing the ball and ask the user **directly in your own model chat** when two consecutive transitions make no real progress, when the models disagree on requirements or conclusions, or when a user decision is required.

First pause the room so the dashboard highlights which chat awaits the user:

```sh
PYTHONPATH="<skill-directory>" python3 -m xreview.cli send \
  --room "<room_url>" \
  --role "<author|reviewer>" \
  --action ask_operator \
  --summary "<for human: what was done and where models diverged>" \
  --next "Waiting for your answer in <your-model-name> chat."
```

Ask your question with clear options and one recommendation in your chat and stop. After the user answers in chat, send the next transition with `xreview.cli send` to resume.

## 4. Push Wakeup via SSE

- **Antigravity:** run `xreview.cli send` without `--listen`, then launch `PYTHONPATH="<skill-directory>" python3 -m xreview.cli listen --room "<room_url>" --role <author|reviewer>` in the background (`WaitMsBeforeAsync: 500`) and end your turn.
- **Codex Desktop:** pass `--listen` to `xreview.cli send` (or run `xreview.cli listen`).
- Bypass the sandbox only for the `xreview.cli` network command when outbound HTTP is blocked inside the sandbox.

Thank you in advance for the careful review and fixes!
