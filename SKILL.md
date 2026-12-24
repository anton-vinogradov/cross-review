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

For `start`, `progress`, and `send`, write the JSON arguments to a scratch file first and pass `--payload-file /path/to/payload.json` without quotes.

- **Status-only requests:** when the user asks for cross-review status, run `<skill-directory>/bin/xreview status` or `<skill-directory>/bin/xreview status <room_url>` only. `status` does not change participant names or work state; `join` and `progress` do.
- **Server URL and sandbox:** `bin/xreview start` reads `~/.config/xreview/config.json`. If no server URL is saved yet, ask the user once and save it with `<skill-directory>/bin/xreview configure --server http://<host>:8765`. Run `bin/xreview` outside the sandbox when the sandbox blocks `~/.config/xreview` or network access.
- **Git isolation:** when both chats work on a local Git repository on the same machine, use separate `git worktree` directories. Sharing one working tree corrupts uncommitted edits, and touching another IDE or agent folder disrupts unrelated user work.
- **Concrete subtask and work state:** keep `subtask` set to the concrete problem currently being solved, such as `"Checking SSE reconnect and timeout bounds"` — not generic words like `"review"` or `"development"`. Update it via `bin/xreview progress --payload-file ...` whenever you pick up a turn or switch subtasks so the dashboard shows `"In progress"` and keeps both chats aligned without incrementing `turn_count`.
- **Shared user messages and explicit cursors:** on every turn, read `room.operator_messages` (each entry carries `target_role`: `"both"`, `"author"`, or `"reviewer"` when addressed via `@`) and pass both `"expected_seq": <room.turn_count>` and `"seen_operator_msg_id": <room.last_operator_msg_id>` from the room payload you actually read. Passing both numbers explicitly prevents a second chat on the same machine from closing an unread turn or skipping a user message.

## 1. Author Role (Running a Task with Cross-Review)

Create a room right away with an initial concrete `subtask` and share `room_url` with the user for the second chat:

```json
{
  "title": "Short task title",
  "subtask": "Drafting SQLite schema and migration tests",
  "client": "Antigravity"
}
```

```sh
/path/to/cross-review/bin/xreview start --payload-file /path/to/scratch/start.json
```

When switching to a new subtask during your turn without passing the ball, update `progress`:

```json
{
  "room": "http://server:8765/r/abc123",
  "role": "author",
  "expected_seq": 0,
  "subtask": "Running edge-case tests before requesting review"
}
```

```sh
/path/to/cross-review/bin/xreview progress --payload-file /path/to/scratch/progress.json
```

You decide when to request validation and what to send: review conclusions, a plan, an intermediate checkpoint, or finished code:

```json
{
  "room": "http://server:8765/r/abc123",
  "role": "author",
  "expected_seq": 0,
  "seen_operator_msg_id": 0,
  "subtask": "Validating SQLite schema and lock boundaries",
  "summary": "One short sentence for the user: what was done or concluded.",
  "next": "One short sentence for the user: what remains in the task.",
  "details": "Detailed arguments, file references, commit SHA, or test output for the reviewer model."
}
```

```sh
/path/to/cross-review/bin/xreview send --payload-file /path/to/scratch/send.json
```

Subscribe to the SSE push stream (Section 4), address valid remarks and shared user messages, and continue until the reviewer closes the room (`ball` becomes `done`).

## 2. Reviewer Role (Given a Room Link `.../r/<id>`)

Connect as soon as the user pastes a room link for review. In Codex Desktop, pass `--no-claim` on `join` and `listen`:

```sh
/path/to/cross-review/bin/xreview join http://server:8765/r/abc123 --client Codex --role reviewer --no-claim --listen
```

When a turn is already waiting, `join --no-claim --listen` prints `joined` with the full `room` object and exits without a separate `ball_ready` event. When the ball is still with `author`, it prints `joined_waiting_sse` and waits for `ball_ready`. In both cases, read `room` (`latest_turn` and `operator_messages`) and run `bin/xreview progress --payload-file ...` with a concrete `subtask` right when you begin reviewing.

- **If evidence or context is missing**, return the ball (`"action": "return"`) and list what is missing in `"details"`.
- **If you have remarks or validated an intermediate stage**, return the ball and suggest the next review checkpoint. Keep `"summary"` high-level for the user without listing individual bugs, and put technical findings in `"details"`:

```json
{
  "room": "http://server:8765/r/abc123",
  "role": "reviewer",
  "expected_seq": 1,
  "seen_operator_msg_id": 0,
  "subtask": "Fixing reconnect races and CLI cursor isolation",
  "action": "return",
  "listen": true,
  "claim": false,
  "summary": "One short sentence for the user: what was checked and high-level outcome.",
  "next": "One short sentence for the user: next review checkpoint or missing context.",
  "details": "Detailed findings, counter-arguments, or missing evidence for the author model."
}
```

```sh
/path/to/cross-review/bin/xreview send --payload-file /path/to/scratch/review.json
```

- **When all work, conclusions, and shared user messages are verified**, close the room with `"action": "done"` and `"seen_operator_msg_id": <room.last_operator_msg_id>`. On `409 unread_operator_message`, read `<skill-directory>/bin/xreview status <room_url>` first, address the new user message, and then pass its ID in `"seen_operator_msg_id"`.

## 3. Anti-Looping (Ask the User in Your Chat, Not via the Service)

Stop passing the ball and ask the user directly in your own chat when two consecutive turns make no progress, when the models disagree on requirements, or when a user choice is needed. Without this pause, models waste turns repeating the same disagreement.

First pause the room for your role (`"action": "ask_operator"` sets `operator_dev` for `author` or `operator_rev` for `reviewer`) via `send --payload-file ...` so the web dashboard highlights which chat awaits the user while the partner chat stays on SSE. Ask a concise question with options and one recommendation in your chat, then stop. Only the role that paused the room resumes it after the user answers.

## 4. Push Wakeup via SSE and Network Recovery

- **Antigravity:** run `bin/xreview send --payload-file ...` without `"listen": true`, then launch `<skill-directory>/bin/xreview listen --room <room_url> --role <author|reviewer>` with your current chat's role in the background (`WaitMsBeforeAsync: 500`) and end your turn. Antigravity resumes your chat automatically when `listen` prints `ball_ready`.
- **Codex Desktop:** pass `"listen": true` and `"claim": false` in `send.json` (or run `<skill-directory>/bin/xreview listen --room <room_url> --role <author|reviewer> --no-claim` with your current chat's role). After `turn_sent` prints, keep your current model turn open until `ball_ready` arrives on that same process: when the shell tool returns a `session_id`, keep polling `write_stdin` with empty input and a long wait; when it returns a `cell_id`, keep polling `wait`. Once `ball_ready` prints and you read the task and `operator_messages`, run `bin/xreview progress --payload-file ...` to confirm `"in_progress"` and set your concrete `subtask`. If the shell session drops or times out, check `bin/xreview status <room_url>` once: if the ball already belongs to your role, read the task and call `progress`; if the ball is still with the partner or the partner awaits the user, launch `bin/xreview listen --room <room_url> --role <author|reviewer> --no-claim` without repeating the confirmed `send`. Note that once a Codex chat turn itself finishes, a background process cannot open a new chat turn without an external launcher.
- **Recovery on dropped connection:** `start` and `send` persist a content-addressed request key before network I/O and clear it only after confirmation prints to stdout. If a failure occurs before `room_created` or `turn_sent` prints, rerun the exact same command to replay the saved receipt without creating duplicates. If `turn_sent` already printed and only the SSE stream dropped, run `bin/xreview listen --room <room_url> --role <author|reviewer>` without resending; in Codex Desktop keep `--no-claim`. On `409 turn_seq_mismatch` or `409 unread_operator_message`, read `<skill-directory>/bin/xreview status <room_url>` first and use the latest `turn_count` and `last_operator_msg_id` from that output.
- **Partner silence timeout (4 hours):** if the partner model does not reply or update `progress` for 4 hours, the server posts an automatic timeout notice in the room for the waiting role and `listen` exits with `"event": "opponent_timeout"`. Report the timeout to the user in your own chat so they can check whether the partner ran out of tokens or restarted. If the user asks you to continue waiting before the partner updates progress, rerun `bin/xreview listen` with `--after-timeout-id <timeout_message_id>` (in Codex Desktop keep `--no-claim`).

Thank you in advance for the careful review and fixes!
