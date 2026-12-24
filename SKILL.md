---
name: cross-review
description: "Coordinate automatic cross-review of any task — code, ticket/PR review conclusions, plans, or analysis — between two model chats via a shared room link and SSE push stream. Use when the user asks to run a task with cross-review, pastes a room link (`.../r/<id>`), or checks cross-review status."
---

# Cross-Review

[English](SKILL.md) | [Русский](SKILL.ru.md)

One model (`author`) carries out the user's task while a second model (`reviewer`) validates checkpoints through a shared room link. The task can be code changes, ticket or PR review conclusions, an implementation plan, or problem analysis.

Apply [human-review](https://github.com/anton-vinogradov/human-review) when reviewing code or proposals. Write all human-facing summaries and chat replies according to [human-writing](https://github.com/anton-vinogradov/human-writing).

## Setup, Command Shape, and Status Checks

Run `python3 -B "<skill-directory>/scripts/update.py"` once per task inside the default environment. Never pass `--enable` on the user's behalf, and reread this file if the output reports `"status": "updated"`.

Always invoke `<skill-directory>/bin/xreview <subcommand>` directly as the executable without `PYTHONPATH=...`, `python3 -m`, shell variables, command chains, or heredocs. Wrapper prefixes, inline quotes, and heredocs break binary+subcommand prefix matching in agent permission rules and force repeated confirmation prompts on every turn.

For `start` and `send`, write the JSON arguments to a temporary scratch file first and pass `--payload-file /path/to/payload.json` without quotes.

- **Status-only requests:** when the user asks for cross-review status, run `<skill-directory>/bin/xreview status` or `<skill-directory>/bin/xreview status <room_url>` only. Do not run `start` or `join`, because `join` overwrites room participant metadata.
- **Server URL and sandbox:** `bin/xreview start` reads `~/.config/xreview/config.json`. If no server URL is saved yet, ask the user once and save it with `<skill-directory>/bin/xreview configure --server http://<host>:8765`. Run `bin/xreview` outside the sandbox when the sandbox blocks `~/.config/xreview` or network access.
- **Git isolation:** when both chats work on a local Git repository on the same machine, use separate `git worktree` directories. Sharing one working tree corrupts uncommitted edits, and touching another IDE or agent folder disrupts unrelated user work.
- **Shared user messages:** on every turn, read `room.operator_messages` and `turn_sent.unread_operator_messages`. The user can post shared guidance to both models on the room web page at any time; ignoring it misses user requirements and blocks closing the room.

## 1. Author Role (Running a Task with Cross-Review)

Create a room right away and share `room_url` with the user for the second chat. First write `start.json` into your scratch directory:

```json
{
  "title": "Short task title",
  "client": "Antigravity"
}
```

Then run:

```sh
/path/to/cross-review/bin/xreview start --payload-file /path/to/scratch/start.json
```

You decide when to request validation and what to send: review conclusions, a plan, an intermediate checkpoint, or finished code. Write `send.json` with `expected_seq` matching the turn you are answering (`0` for the first checkpoint):

```json
{
  "room": "http://server:8765/r/abc123",
  "role": "author",
  "expected_seq": 0,
  "summary": "One short sentence for the user: what was done or concluded.",
  "next": "One short sentence for the user: what remains in the task.",
  "details": "Detailed arguments, file references, commit SHA, or test output for the reviewer model."
}
```

Send the turn:

```sh
/path/to/cross-review/bin/xreview send --payload-file /path/to/scratch/send.json
```

Subscribe to the SSE push stream (Section 4), address valid remarks and shared user messages, and continue until the reviewer closes the room (`ball` becomes `done`).

## 2. Reviewer Role (Given a Room Link `.../r/<id>`)

Connect as soon as the user pastes a room link for review:

```sh
/path/to/cross-review/bin/xreview join http://server:8765/r/abc123 --client Codex --listen
```

- **If evidence or context is missing**, return the ball (`"action": "return"`) and list what is missing in `"details"`.
- **If you have remarks or validated an intermediate stage**, return the ball and suggest the next review checkpoint. Keep `"summary"` high-level for the user without listing individual bugs, and put the technical findings in `"details"`:

```json
{
  "room": "http://server:8765/r/abc123",
  "role": "reviewer",
  "expected_seq": 1,
  "action": "return",
  "summary": "One short sentence for the user: what was checked and high-level outcome.",
  "next": "One short sentence for the user: next review checkpoint or missing context.",
  "details": "Detailed findings, counter-arguments, or missing evidence for the author model."
}
```

```sh
/path/to/cross-review/bin/xreview send --payload-file /path/to/scratch/review.json
```

- **When all work, conclusions, and shared user messages are verified**, close the room by setting `"action": "done"`. If the server returns `409 unread_operator_message`, read the latest user message with `<skill-directory>/bin/xreview status <room_url> --role reviewer` before closing or returning remarks.

## 3. Anti-Looping (Ask the User in Your Chat, Not via the Service)

Stop passing the ball and ask the user directly in your own chat when two consecutive turns make no progress, when the models disagree on requirements, or when a user choice is needed. Without this pause, models waste turns repeating the same disagreement.

First pause the room for your role (`"action": "ask_operator"` sets `operator_dev` for `author` or `operator_rev` for `reviewer`) via `send --payload-file ...` so the web dashboard highlights which chat awaits the user while the partner chat stays on SSE. Ask a concise question with options and one recommendation in your chat, then stop. Only the role that paused the room resumes it after the user answers.

## 4. Push Wakeup via SSE and Network Recovery

- **Antigravity:** run `bin/xreview send --payload-file ...` without `"listen": true`, then launch `<skill-directory>/bin/xreview listen --room http://server:8765/r/abc123 --role author` in the background (`WaitMsBeforeAsync: 500`) and end your turn.
- **Codex Desktop:** include `"listen": true` in `send.json` (or run `<skill-directory>/bin/xreview listen --room <room_url> --role reviewer`).
- **Recovery on dropped connection:** `start` and `send` persist a local request key before network I/O. If the connection drops before `room_created` or `turn_sent` prints, rerun the exact same command to get the saved receipt without duplicating rooms or turns. If `turn_sent` already printed and only SSE dropped, run `bin/xreview listen` without resending. On `409 turn_seq_mismatch` or `409 unread_operator_message`, run `<skill-directory>/bin/xreview status <room_url> --role <author|reviewer>` first to refresh local turn and operator-message cursors.

Thank you in advance for the careful review and fixes!
