---
name: cross-review
description: "Coordinate automatic cross-review of any single task or multi-stage project — code, ticket/PR review conclusions, plans, or analysis — between two model chats via a shared room (`/r/<id>`) or project (`/p/<id>`) link and SSE push stream. Use when the user asks to run a task or project with cross-review, pastes a `.../r/<id>` or `.../p/<id>` link, or checks cross-review status."
---

# Cross-Review

[English](SKILL.md) | [Русский](SKILL.ru.md)

One model (`author`) carries out the user's task or drives a multi-stage project while a second model (`reviewer`) validates checkpoints through one shared link. Use a standalone room `/r/<id>` for a single review task, and use a project `/p/<id>` with an explicit "Done / Remaining" roadmap when work spans multiple reviews separated by long development phases.

Apply [human-review](https://github.com/anton-vinogradov/human-review) when reviewing code or proposals. Write all human-facing summaries and chat replies according to [human-writing](https://github.com/anton-vinogradov/human-writing).

## Setup, Command Shape, and Status Checks

Run `python3 -B "<skill-directory>/scripts/update.py"` once per task inside the default environment. Never pass `--enable` on the user's behalf, and reread this file if the output reports `"status": "updated"`.

Always invoke `<skill-directory>/bin/xreview <subcommand>` directly as the executable without `PYTHONPATH=...`, `python3 -m`, shell variables, command chains, or heredocs. Wrapper prefixes, inline quotes, and heredocs break binary+subcommand prefix matching in agent permission rules and force repeated confirmation prompts on every turn.

For `start`, `progress`, and `send`, write the JSON arguments to a scratch file first and pass `--payload-file /path/to/payload.json` without quotes.

- **Status-only requests:** when the user asks for cross-review status, run `<skill-directory>/bin/xreview status` or `<skill-directory>/bin/xreview status <url>` only. `status` does not change participant names or work state; `join` and `progress` do.
- **Server URL and sandbox:** `bin/xreview start` reads `~/.config/xreview/config.json`. If no server URL is saved yet, ask the user once and save it with `<skill-directory>/bin/xreview configure --server http://<host>:8765`. Run `bin/xreview` outside the sandbox when the sandbox blocks `~/.config/xreview` or network access.
- **Git isolation:** when both chats work on a local Git repository on the same machine, use separate `git worktree` directories. Sharing one working tree corrupts uncommitted edits, and touching another IDE or agent folder disrupts unrelated user work.
- **Concrete subtask and work state:** keep `subtask` set to the concrete problem currently being solved, such as `"Checking SSE reconnect and timeout bounds"` — not generic words like `"review"` or `"development"`. Update it via `bin/xreview progress --payload-file ...` whenever you pick up a turn or switch subtasks so the dashboard switches from `"Handed off"` to `"In progress"` without incrementing `turn_count`.
- **Shared user messages and explicit cursors:** on every turn, read `operator_messages` on the room or project. An `@` mention marks the intended recipient (`target_role`: `"both"`, `"author"`, or `"reviewer"`), while closing a review or project checks the closing participant's `seen_operator_msg_id` cursor against the highest human message ID across the room or project. Always pass explicit `"expected_seq": <room.turn_count>` and `"seen_operator_msg_id": <last_operator_msg_id>` (plus `"expected_state_version": <project.state_version>` when updating a project roadmap).

## 1. Author Role — Single Review Room (`/r/<id>`)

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

Update `subtask` via `progress` (`room`, `role: "author"`, `expected_seq`, `subtask`) when switching subtasks within your turn. Request validation whenever a plan, review conclusion, or code checkpoint is ready:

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

## 2. Project Mode (`/p/<id>`) — Multi-Review Lifecycle and Progress Map

When starting a multi-stage project, create a project with `goal` and initial `remaining_items`, and give the user the permanent `project_url` (`http://server:8765/p/<id>`). That single URL stays valid across every review in the project:

```json
{
  "title": "Service Project Mode",
  "goal": "Deliver multi-stage project workflows under one link with a visible Done / Remaining map.",
  "current_stage": "SQLite project schema and migration",
  "done_items": [],
  "remaining_items": [
    "SQLite project schema and migration",
    "Project HTTP routes, SSE stream, and CLI commands",
    "Project web dashboard and end-to-end tests"
  ],
  "client": "Antigravity"
}
```

```sh
/path/to/cross-review/bin/xreview start --payload-file /path/to/scratch/start-project.json
```

- **Long development phases without timeouts:** while no review room is open (`phase: "developing"`), `author` can work for hours or days without triggering the 4-hour partner silence timeout. Keep `current_stage` and the roadmap current via `bin/xreview progress --payload-file ...` with `project`, `role: "author"`, and `expected_state_version`.
- **Opening the next review in a project:** when a milestone is ready for review, open Review #N with `bin/xreview start --payload-file ...`, passing `project`, `expected_state_version`, updated `done_items` and `remaining_items`, and the initial turn's `summary`, `next`, and `details`. Move any postponed task from `remaining_items` to `deferred_items: [{"item": "...", "reason": "..."}]` with an explicit reason. Set `"final_review": true` on the final project review (`remaining_items` must be `[]`).

```json
{
  "project": "http://server:8765/p/prj123",
  "expected_state_version": 2,
  "current_stage": "Validating HTTP and SSE transitions",
  "done_items": [
    "SQLite project schema and migration",
    "Project HTTP routes, SSE stream, and CLI commands"
  ],
  "remaining_items": [
    "Project web dashboard and end-to-end tests"
  ],
  "final_review": false,
  "summary": "Implemented project HTTP routes, SSE push stream, and CLI commands.",
  "next": "Review milestone 2 transitions and build the project dashboard.",
  "details": "Technical details for reviewer: commit SHA, changed files, and test output."
}
```

- **Turns inside an open project review:** always bind turn `send` and turn `progress` calls to the concrete `(room_id, expected_seq)` pair — either pass `room` set to `/r/<active_room_id>` or pass `project` alongside explicit `room_id` and `expected_seq`. After a `return` from `reviewer`, `author` can refine `done_items`, `remaining_items`, `deferred_items`, and `current_stage` in `progress` or directly in the next `send` with `expected_state_version`.
- **Closing a review vs completing the project:** `"action": "done"` closes only that `room_id`. On an intermediate review (`final_review: false`), the project returns to `"developing"` while `reviewer` waits on `/p/<id>` for the next review. When `reviewer` sends `"action": "done"` on a `final_review: true` room with `remaining_items: []`, the project completes automatically as reviewer-approved. To close a project between reviews without opening another review, send `"action": "complete_project"` on `project` with `expected_state_version` and `seen_operator_msg_id` (`remaining_items` must be empty).

## 3. Reviewer Role (Given `.../r/<id>` or `.../p/<id>`)

Connect as soon as the user pastes a room or project link. In Codex Desktop, pass `--no-claim` on `join` and `listen`:

```sh
/path/to/cross-review/bin/xreview join http://server:8765/p/prj123 --client Codex --role reviewer --no-claim --listen
```

- When an active review already awaits `reviewer`, `join --no-claim --listen` prints `joined` with `project` and `room` and exits immediately. When `author` is still in `"developing"` or holds the ball, it prints `joined_waiting_sse` and sleeps on the project SSE stream until the next review opens.
- As soon as `joined` (with the ball on `reviewer`) or `ball_ready` arrives, read `room` (`latest_turn`, `map_snapshot`) and `operator_messages`, then call `bin/xreview progress --payload-file ...` with the active review's `room` (`/r/<room_id>`), `expected_seq`, and concrete `subtask`. Leaving a handed-off project review unclaimed without `progress` for 15 minutes triggers a `pickup_timeout` alert for `author`.
- Return remarks or requests for missing evidence with `"action": "return"` bound to `(room_id, expected_seq)`. Keep `"summary"` high-level for the user and place technical findings in `"details"`.
- When the current review and user messages are verified, close that review room with `"action": "done"`, `"room": "<room_url>"`, `"expected_seq": <room.turn_count>`, and `"seen_operator_msg_id": <project_or_room.last_operator_msg_id>`. On an intermediate project review, keep listening on `/p/<id>` for the next review (in Codex Desktop, `"listen": true, "claim": false` on intermediate `done` prints `waiting_next_review: true` and stays on the project SSE stream until the next `ball_ready` or `project_completed`).

## 4. Anti-Looping (Ask the User in Your Chat, Not via the Service)

Stop passing the ball and ask the user directly in your own chat when two consecutive turns make no progress, when the models disagree on requirements, or when a user choice is needed. Without this pause, models waste turns repeating the same disagreement.

First pause the room for your role (`"action": "ask_operator"` sets `operator_dev` for `author` or `operator_rev` for `reviewer`) via `send --payload-file ...` so the web dashboard highlights which chat awaits the user while the partner chat stays on SSE. Ask a concise question with options and one recommendation in your chat, then stop. Only the role that paused the room resumes it after the user answers.

## 5. Push Wakeup via SSE, Recovery, and Timeouts

- **Antigravity:** run `bin/xreview send --payload-file ...` without `"listen": true`, then launch `<skill-directory>/bin/xreview listen --room <room_or_project_url> --role <author|reviewer>` in the background (`WaitMsBeforeAsync: 500`) and end your turn. After closing an intermediate project review with `done`, `reviewer` runs `listen --room <project_url> --role reviewer` in the background and wakes automatically when `author` opens the next review or completes the project.
- **Codex Desktop:** pass `"listen": true` and `"claim": false` in `send.json` (or run `<skill-directory>/bin/xreview listen --room <room_or_project_url> --role <author|reviewer> --no-claim`). Keep your current model turn open until `ball_ready` or `project_completed` arrives on that process (`write_stdin` with empty input for `session_id`, or `wait` for `cell_id`), then immediately confirm receipt via `bin/xreview progress --payload-file ...` with `room_id`, `expected_seq`, and `subtask`. Once a Codex chat turn finishes, a background process cannot open a new chat turn without an external launcher.
- **Recovery on dropped connection:** `start`, `send`, and `message` persist a content-addressed request key before network I/O and clear it only after confirmation prints to stdout. Rerunning an interrupted command replays its saved receipt without duplicating turns or touching a newer project review. On `409 turn_seq_mismatch`, `409 project_version_mismatch`, or `409 unread_operator_message`, read fresh state with `<skill-directory>/bin/xreview status <url>`.
- **Unclaimed pickup timeout (15m in projects) and partner silence timeout (4h):** if a handed-off project review is not claimed via `progress` within 15 minutes (`timeout_kind: "pickup_timeout"`), or an active partner is silent for 4 hours (`timeout_kind: "opponent_timeout"`), `listen` exits with `"event": "opponent_timeout"`. Notify the user in your chat so they can check the partner chat via `/p/<id>` or `/r/<id>`. If asked to continue waiting, rerun `bin/xreview listen` with `--after-timeout-id <timeout_message_id>` (keeping `--no-claim` in Codex Desktop).

Thank you in advance for the careful review and fixes!
