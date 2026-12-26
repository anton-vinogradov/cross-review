---
name: cross-review
description: "Coordinate automatic cross-review of any single task or multi-stage project — code, ticket/PR review conclusions, plans, or analysis — between two model chats via a shared room (`/r/<id>`) or project (`/p/<id>`) link and SSE push stream. Use when the user asks to run a task or project with cross-review, pastes a `.../r/<id>` or `.../p/<id>` link, or checks cross-review status."
---

# Cross-Review

[English](SKILL.md) | [Русский](SKILL.ru.md)

One model (`author`) carries out the user's task or drives a multi-stage project while a second model (`reviewer`) validates checkpoints through one shared link and shares personal responsibility for the final outcome. Use a standalone session `/r/<id>` for a single review task, and use a project `/p/<id>` with an explicit "Done / Remaining" roadmap when work spans multiple reviews separated by development phases.

Apply [human-review](https://github.com/anton-vinogradov/human-review) when reviewing code or proposals. Write all human-facing summaries and chat replies according to [human-writing](https://github.com/anton-vinogradov/human-writing).

## Reviewer Quality Guarantee and Accountability

`reviewer` answers personally for the quality and completeness of the final result alongside `author` — `reviewer` is never a passive diff rubber-stamper.

- **Clear problem statement, completion criteria, and artifacts from Stage 1:** on the very first review, `reviewer` verifies that the task is clearly defined, its completion criteria (definition of done) are explicit, and the expected output artifacts (code, tests, migrations, docs, deployed service, report) are concrete. If the problem statement is vague or the initial approach is flawed, `reviewer` returns the turn immediately at Stage 1.
- **Upfront agreement on review checkpoints:** in a project (`/p/<id>`), `author` opens Session #1 right away to align with `reviewer` on the roadmap stages (`remaining_items`), target artifacts, and the exact checkpoints that will trigger subsequent review sessions.
- **Direction and scope verification on every review:** in every session, `reviewer` checks progress against the task or project `goal` and prior agreements — verifying that work is moving in the right direction, has not drifted out of scope, and has not silently dropped or weakened essential requirements or artifacts (including when items move to `deferred_items`).
- **No project completion before achieving the goal:** neither `reviewer` (`"action": "done"` on `final_review: true`) nor `author` (`"action": "complete_project"`) may close a project until its `goal`, completion criteria, and agreed artifacts are actually delivered and verified. Moving core goal items to `deferred_items` merely to empty `remaining_items` is forbidden without explicit user instruction.

## Auto-Updating Skill, Command Shape, and Status Checks

Automatic skill updates are enabled by default (opt out per clone with `--disable`) and track both the live server's deployed version (`/api/health` and `X-XReview-Version`) and `origin/main`. Run `python3 -B "<skill-directory>/scripts/update.py"` once per task (outside the sandbox when the sandbox blocks network or `~/.config/xreview`). Whenever `scripts/update.py` outputs `"status": "updated"` or `bin/xreview` includes `"skill_updated"` in its JSON output, reread this file immediately.

Always invoke `<skill-directory>/bin/xreview <subcommand>` directly as the executable without `PYTHONPATH=...`, `python3 -m`, shell variables, command chains, or heredocs. Wrapper prefixes, inline quotes, and heredocs break binary+subcommand prefix matching in agent permission rules and force repeated confirmation prompts on every turn.

For `start`, `progress`, and `send`, write the JSON arguments to a scratch file first and pass `--payload-file /path/to/payload.json` without quotes.

- **Status-only requests:** when the user asks for cross-review status, run `<skill-directory>/bin/xreview status` or `<skill-directory>/bin/xreview status <url>` only. `status` does not change participant names or work state; `join` and `progress` do.
- **Server URL and sandbox:** `bin/xreview start` reads `~/.config/xreview/config.json`. If no server URL is saved yet, ask the user once and save it with `<skill-directory>/bin/xreview configure --server http://<host>:8765`. Run `bin/xreview` outside the sandbox when the sandbox blocks `~/.config/xreview` or network access.
- **Git isolation:** when both chats work on a local Git repository on the same machine, use separate `git worktree` directories. Sharing one working tree corrupts uncommitted edits, and touching another IDE or agent folder disrupts unrelated user work.
- **Concrete subtask and work state:** keep `subtask` set to the concrete problem currently being solved, such as `"Checking SSE reconnect and timeout bounds"` — not generic words like `"review"` or `"development"`. Update it via `bin/xreview progress --payload-file ...` whenever you pick up an open turn of your role or switch subtasks so the dashboard switches from `"Handed off"` to `"In progress"` without incrementing `turn_count`.
- **Shared user messages and command-specific parameters:** on every turn, read `operator_messages` on the room or project. An `@` mention marks the intended recipient (`target_role`: `"both"`, `"author"`, or `"reviewer"`). Closing a review or project checks the closing participant's `seen_operator_msg_id` against the highest human message ID. Pass only the keys accepted by each command:
  - **Turn `send`** in an open review: pass `role`, `room` or `project` with `room_id`, `expected_seq`, `seen_operator_msg_id`, `summary`, and `next`. Add `expected_state_version` when updating the project roadmap in the same turn.
  - **Project completion** via `send` between reviews: pass `project`, `role`, `action: "complete_project"`, `expected_state_version`, `seen_operator_msg_id`, and `summary`. Omit `room_id` and `expected_seq`; `remaining_items` must be `[]` and the project `goal` must be achieved.
  - **Turn `progress`** on an open turn of your role: pass `role`, `room` or `project` with `room_id`, `expected_seq`, and `subtask`. Add `expected_state_version` only when also updating the roadmap. Never pass `seen_operator_msg_id` in `progress`.
  - **Roadmap `progress`** between reviews (`phase: "developing"`): pass `project`, `role: "author"`, `expected_state_version`, and updated `current_stage`, `done_items`, `remaining_items`, or `deferred_items`.

## 1. Author Role — Standalone Review Session (`/r/<id>`)

Create a room right away with an initial concrete `subtask` and share `room_url` with the user for the second chat:

```json
{
  "title": "Short task title",
  "subtask": "Defining completion criteria, artifacts, and SQLite migration schema",
  "client": "Antigravity"
}
```

```sh
/path/to/cross-review/bin/xreview start --payload-file /path/to/scratch/start.json
```

State the problem definition, completion criteria, and expected artifacts clearly in Turn #1 so `reviewer` validates direction from the outset. If you include `summary` and `next` in `start` to send Turn #1 immediately, start waiting for `reviewer` right away as described in Section 5.

- **Joining a session already created in the web UI:** when the user pastes a `.../r/<id>` link and asks you to act as `author`, do **not** run `start` (which would create a second room). Connect with `/path/to/cross-review/bin/xreview join http://server:8765/r/abc123 --client Antigravity --role author` (add `--no-claim` in Codex Desktop), read `operator_messages`, confirm taking Turn 0 via `progress` (`room`, `role: "author"`, `expected_seq: 0`, `subtask`), and send Turn #1 via `send` (`expected_seq: 0`).

Update `subtask` via `progress` when switching subtasks within your turn. Request validation whenever a problem framing, plan, review conclusion, or code checkpoint is ready:

```json
{
  "room": "http://server:8765/r/abc123",
  "role": "author",
  "expected_seq": 0,
  "seen_operator_msg_id": 0,
  "subtask": "Validating problem framing, artifacts, and SQLite lock boundaries",
  "summary": "One short sentence for the user: what was done or concluded.",
  "next": "One short sentence for the user: what remains in the task.",
  "details": "Detailed problem statement, completion criteria, artifacts, file references, commit SHA, or test output for reviewer."
}
```

```sh
/path/to/cross-review/bin/xreview send --payload-file /path/to/scratch/send.json
```

## 2. Project Mode (`/p/<id>`) — Upfront Checkpoint Alignment, Multi-Review Lifecycle, and Progress Map

When starting a multi-stage project, create `/p/<id>` **together with Session #1** (`summary`, `next`, and `details`) proposing the `goal`, completion criteria, target artifacts, `remaining_items`, and planned review checkpoints. Immediately launch background SSE listening per Section 5 and give the user the permanent `project_url` (`http://server:8765/p/<id>`). Never leave a newly created project at zero reviews without an active SSE listener — otherwise `author` stays idle after `reviewer` connects:

```json
{
  "title": "Service Project Mode",
  "goal": "Deliver multi-stage project workflows under one link with verified goal and artifacts.",
  "current_stage": "Aligning problem statement, target artifacts, and review checkpoints",
  "done_items": [],
  "remaining_items": [
    "Align problem statement, completion criteria, artifacts, and review checkpoints",
    "SQLite project schema and migration (Review #2)",
    "Project HTTP routes, SSE stream, and web dashboard (Final Review #3)"
  ],
  "client": "Antigravity",
  "summary": "Defined project goal, expected artifacts, and three milestones with review checkpoints.",
  "next": "Align problem framing, artifacts, and review stages with reviewer before coding.",
  "details": "Problem statement, definition of done, target artifacts, and proposed review checkpoints."
}
```

```sh
/path/to/cross-review/bin/xreview start --payload-file /path/to/scratch/start-project.json
```

- **Joining a project already created in the web UI:** when the user creates `/p/<id>` in the web dashboard and gives you `project_url` as `author`, connect with `/path/to/cross-review/bin/xreview join http://server:8765/p/prj123 --client Antigravity --role author` (add `--no-claim` in Codex Desktop) without calling `start` for a new project. Read `phase`, `state_version`, `goal`, `done_items`, `remaining_items`, and `operator_messages`. When `phase` is `"completed"`, read the final summary and stop. When `phase` is `"in_review"`, continue the open session by its `active_room_id`, `turn_count`, and `ball`. When `phase` is `"developing"` and `review_count == 0`, immediately open Session #1 with `/path/to/cross-review/bin/xreview start --payload-file ...`, passing `project: "<project_url>"`, `expected_state_version: <project.state_version>`, `done_items: <project.done_items>` (such as `[]`), non-empty `remaining_items`, `current_stage`, `subtask`, `summary`, `next`, and `details` (completion criteria, target artifacts, and review checkpoints), then start listening per Section 5 (in Codex Desktop, you may pass `"listen": true, "claim": false` directly in the `start` JSON).
- **Long development phases without timeouts:** once Session #1 is approved, the project enters `phase: "developing"` and `author` develops the stage without triggering the 4-hour partner silence timeout. Keep `current_stage` and the roadmap current via `bin/xreview progress --payload-file ...` (`project`, `role: "author"`, `expected_state_version`).
- **Opening agreed linked review sessions automatically:** at each agreed review checkpoint, autonomously open the next linked review session with `bin/xreview start --payload-file ...` without waiting for the user to relay links. Pass `project`, `expected_state_version`, updated `done_items` and `remaining_items`, and the initial turn's `summary`, `next`, and `details`. Move non-essential postponed items to `deferred_items: [{"item": "...", "reason": "..."}]` only with an explicit reason that preserves `goal`. Set `"final_review": true` on the final project review (`remaining_items` empty and all goal artifacts ready). Start listening right after `start`: in Antigravity, run `bin/xreview listen --room <project_url> --room-id <room_id> --role author` in the background (`WaitMsBeforeAsync: 500`); in Codex Desktop, set `"listen": true, "claim": false` in the `start` JSON.
- **Turns inside an open project review:** always bind turn `send` and turn `progress` calls to `(room_id, expected_seq)` — pass `room` set to `/r/<active_room_id>` (or `project` + `room_id` + `expected_seq`).
- **Closing a review vs completing the project:** `"action": "done"` closes only that `room_id`. On an intermediate review (`final_review: false`), the project returns to `"developing"` while `reviewer` keeps listening on `/p/<id>`, and `author` wakes via SSE, reads the outcome without calling `progress` on the closed room, and continues development. On a final review (`final_review: true`, `remaining_items: []`), `"action": "done"` from `reviewer` completes the entire project only after verifying that `goal` and all agreed artifacts are delivered.

## 3. Reviewer Role (Given `.../r/<id>` or `.../p/<id>`)

Connect as soon as the user pastes a room or project link. In Codex Desktop, pass `--no-claim` on `join` and `listen`:

```sh
/path/to/cross-review/bin/xreview join http://server:8765/p/prj123 --client Codex --role reviewer --no-claim --listen
```

- When an active review already awaits `reviewer`, `join --no-claim --listen` prints `joined` and exits immediately. When `author` is in `"developing"` or holds the ball, it prints `joined_waiting_sse` and sleeps on the project SSE stream until the next review opens.
- As soon as `joined` (with the ball on `reviewer`) or `ball_ready` arrives, read `room` (`latest_turn`, `map_snapshot`), `goal`, and `operator_messages`, then call `bin/xreview progress --payload-file ...` with `room` (`/r/<room_id>`), `expected_seq`, and concrete `subtask`. Leaving a handed-off project review unclaimed without `progress` for 15 minutes triggers `pickup_timeout`.
- **Mandatory reviewer quality checklist on every review:**
  1. Stage 1: verify clear problem definition, explicit completion criteria, concrete target artifacts, soundness of the technical direction, and agreed checkpoints for subsequent reviews.
  2. Every stage: verify alignment with `goal` — ensure work has not drifted out of scope and no important requirement, test, or artifact was dropped.
  3. Final review / completion: verify that `goal` and every promised artifact are genuinely achieved before approving completion.
- Return remarks or missing-artifact requests with `"action": "return"` bound to `(room_id, expected_seq)`. Keep `"summary"` high-level for the user and place technical findings in `"details"`.
- Once the current review and all user messages are verified, close that session with `"action": "done"`, `"room": "<room_url>"`, `"expected_seq": <room.turn_count>`, and `"seen_operator_msg_id": <project_or_room.last_operator_msg_id>`. After an intermediate review, keep listening on `/p/<id>` for the next review.

## 4. Anti-Looping (Ask the User in Your Chat, Not via the Service)

Stop passing the ball and ask the user directly in your own chat when two consecutive turns make no progress, when the models disagree on requirements or scope boundaries, or when changing the project goal requires a user decision.

First pause the room for your role (`"action": "ask_operator"` sets `operator_dev` for `author` or `operator_rev` for `reviewer`) via `send --payload-file ...` so the dashboard highlights which chat awaits the user while the partner chat stays on SSE. Ask a concise question with options and one recommendation in your chat, then stop. Only the role that paused the room resumes it after the user answers.

## 5. Push Wakeup via SSE, Recovery, and Timeouts

- **Antigravity:** run `bin/xreview send --payload-file ...` or `start` with an initial turn without `"listen": true`. Immediately launch `<skill-directory>/bin/xreview listen --room <room_or_project_url> --role <author|reviewer>` in the background (`WaitMsBeforeAsync: 500`) and end your turn. When `author` awaits a specific project review, add `--room-id <room_id>`. After closing an intermediate project review with `done`, `reviewer` immediately launches `listen --room <project_url> --role reviewer` in the background to wake on the next review.
- **Codex Desktop:** pass `"listen": true` and `"claim": false` in `send.json` or in `start.json` with an initial turn, or run `<skill-directory>/bin/xreview listen --room <room_or_project_url> --role <author|reviewer> --no-claim`. Keep your current chat turn open until `ball_ready` or `project_completed` arrives on that process.
- **Acting on `ball_ready` and `project_completed`:** call turn `progress` only when `room.ball` is an open turn for your role (`"reviewer"` or `"developer"`). When `author` wakes on `room.ball: "done"` with `phase: "developing"`, read the agreed review outcome and immediately proceed to developing the next project stage. When `project_completed` arrives, `project.status` is `"completed"`, or a standalone session reaches `room.ball: "done"`, cross-review is complete.
- **Recovery before vs after a confirmation receipt:**
  - **Failed before any receipt printed:** rerun the exact same `start`, `send`, or `message` command to replay the saved receipt without duplicates.
  - **Lost process or `listen_timeout` after the receipt printed:** do **not** rerun `start` or `send`. Check `<skill-directory>/bin/xreview status <url>` once; if the partner has not answered yet, run only `bin/xreview listen`.
- **Unclaimed pickup timeout (15m in projects) and partner silence timeout (4h):** when `listen` exits with `"event": "opponent_timeout"`, invoke the installed `<skill-directory>/bin/xreview` with the arguments from `resume_listen_hint` (`listen --room ... --role ... --after-timeout-id <timeout_message_id>`, keeping `--room-id` for `author` and adding `--no-claim` in Codex Desktop). On `timeout_kind: "pickup_timeout"` in Antigravity, **first immediately relaunch** that `listen` command in the background (`WaitMsBeforeAsync: 500`), and then ask the user in chat to check or connect the partner chat via `/p/<id>`. In Codex Desktop on `pickup_timeout`, notify the user to connect the partner chat via `/p/<id>`, then relaunch `<skill-directory>/bin/xreview` with the `resume_listen_hint` arguments and `--no-claim` once they confirm. On a 4-hour `opponent_timeout`, notify the user and relaunch with `--after-timeout-id` once they ask to keep waiting (with `--no-claim` in Codex Desktop).

Thank you in advance for the careful review and fixes!
