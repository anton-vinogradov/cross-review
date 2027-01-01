---
name: cross-review
description: "Coordinate automatic cross-review of any single task or multi-stage project — code, ticket/PR review conclusions, plans, or analysis — between two model chats via a shared room (`/r/<id>`) or project (`/p/<id>`) link and SSE push stream. Use when the user asks to run a task or project with cross-review, pastes a `.../r/<id>` or `.../p/<id>` link, or checks cross-review status."
---

# Cross-Review

[English](SKILL.md) | [Русский](SKILL.ru.md)

One model (`author`) carries out the user's task or drives a multi-stage project while a second model (`reviewer`) validates checkpoints through one shared link and shares personal responsibility for the final outcome. Use a standalone session `/r/<id>` for a single review task, and use a project `/p/<id>` with a formal `goal_spec`, an explicit "Done / Remaining" roadmap, and live `artifacts` when work spans multiple reviews separated by development phases.

Apply [human-review](https://github.com/anton-vinogradov/human-review) when reviewing code or proposals. Write all human-facing summaries and chat replies according to [human-writing](https://github.com/anton-vinogradov/human-writing).

## Reviewer Quality Guarantee and Accountability — Author Autonomy

`reviewer` answers personally for the quality and completeness of the final result alongside `author`, while `author` drives an aligned project autonomously from checkpoint to checkpoint without unnecessary stops.

- **Separate user request from author assumptions; no unilateral downgrade to "report-only":** in Turn #1, `author` states the user's original request separately from `author`'s own assumptions (because `reviewer` only receives the `/r/<id>` or `/p/<id>` link). Whenever a task concerns code, a repository, a ticket, or an open PR, the default target deliverable is a **completed, tested change**, not a Markdown report. Neither `author` nor `reviewer` may narrow the deliverable to "report/analysis only, no code or PR edits" without explicit user instruction; when in doubt, `reviewer` returns the turn at Stage 1 or pauses via `ask_operator`.
- **Clear problem statement, formal goal, and artifacts from Stage 1:** on the very first review, `reviewer` verifies that the task is clearly defined, `goal_spec` states the expected outcome, completion criteria, and scope boundaries, and `artifacts` lists concrete deliverables (code, tests, migrations, docs, deployed service, or a report when the user explicitly asked for an analysis). If the problem statement is vague or the initial approach is flawed, `reviewer` returns the turn immediately at Stage 1.
- **Upfront agreement on review checkpoints:** in a project (`/p/<id>`), `author` opens Session #1 right away to align with `reviewer` on `goal_spec`, target `artifacts`, the roadmap (`outcomes` + `steps` for 5+ step projects, or `remaining_items` for small 2–4 step projects), and the checkpoints that will trigger subsequent reviews.
- **Autonomous project execution by `author`:** once Session #1 aligns on the plan, `author` drives the project autonomously stage to stage — writing code, updating `progress` and `artifacts`, opening subsequent linked review sessions, and addressing review findings without stopping to ask the user routine confirmation questions ("Should I proceed to Stage 2?"). Pause and ask the user in chat only on a genuine requirements ambiguity, an external permission/access block, an unresolved disagreement between models (Section 4), or a decision that changes the project goal.
- **Direction, scope, and `operator_messages` goal-change verification on every review:** in every session, `reviewer` checks progress against `goal`, `goal_spec`, and `operator_messages`. A human message in `operator_messages` overrides earlier stage agreements: merely advancing `seen_operator_msg_id` while squeezing the answer into an obsolete report-only plan is forbidden.
  - **In a project (`/p/<id>` and its linked review rooms):** whenever a human message changes the goal, scope, or expected deliverable, `author` must rebuild `goal`, `goal_spec`, the roadmap (`outcomes` + `steps` in structured mode, or `remaining_items` in flat-list mode), and `artifacts` (with `expected_state_version`) to deliver the new artifact, and `reviewer` must block closing until that new artifact is implemented and verified. If the active session is already `final_review: true` when new steps/stages or unfinished artifacts are added, `reviewer` returns the turn (`"action": "return"`), and `author` passes `"final_review": false` (`--not-final-review` in CLI) in that **same** `progress` or `send` update (because the server rejects open steps / non-empty `remaining_items` or unfinished artifacts while `final_review` is `true`); an intermediate `"action": "done"` then aligns the revised plan and returns the project to `"developing"`, so the project closes only after the new deliverable passes a subsequent `final_review: true`.
  - **In a standalone session (`/r/<id>` without `project_id`):** project map and artifact updates (`goal`, `goal_spec`, `outcomes`, `steps`, `step_updates`, `empty_roadmap`, `done_items`, `remaining_items`, `deferred_items`, `artifacts`, `verified_artifact_keys`, `final_review`) are rejected with `HTTP 400`, and `expected_state_version` is not used (`send` also rejects `expected_state_version` with `HTTP 400`); instead, record the updated goal, acceptance criteria, and deliverables in the next turn's `subtask`, `summary`, `next`, and `details`, and do not close the room until the updated deliverable is verified.
- **Converge alternatives to one delivered solution — never close with an "Option A or B" fork:** models must agree on **one** concrete solution and carry it through to the target deliverable, or pause via `ask_operator` if a product trade-off requires the user's choice. Closing a review or project (`"action": "done"` or `"complete_project"`) while leaving unresolved alternatives ("Option A vs Option B for the user to decide") is forbidden.
- **No project completion before achieving the goal and artifacts:** neither `reviewer` (`"action": "done"` on `final_review: true`) nor `author` (`"action": "complete_project"`) may close a project until `goal`, `goal_spec`, and all agreed artifacts reach `"ready"` / `"verified"`. Unfinished roadmap steps or artifacts (`"planned"` or `"in_progress"`) mechanically block `final_review: true` and project completion on the server. Deferring core goal steps (`"status": "deferred"` or `deferred_items`) merely to clear open work is forbidden without explicit user instruction.

## Auto-Updating Skill (Git and Site-Synced), Command Shape, and Status

Automatic updates are enabled by default (opt out per installation with `--disable`). The live Cross-Review server always serves up-to-date skill Markdown at `http://<host>:8765/SKILL.md` and `/SKILL.ru.md` and the full verified client bundle at `GET /api/skill?include_files=1`:

- **Git clone installation:** compares local `HEAD` against the server's `X-XReview-Version` header and `origin/main`, fast-forwarding automatically when the worktree is clean (`git pull --ff-only` updates older Git copies directly while preserving uncommitted edits).
- **Non-Git (site-synced) installation and upgrading older standalone copies:**
  - To install into a **new folder outside Git** (or to upgrade an older standalone copy without Git/manifest — back up the old directory first with `mv /path/to/skill /path/to/skill.bak && mkdir -p /path/to/skill` so local customizations are preserved), extract `contents["scripts/update.py"]` from `GET /api/skill?include_files=1`, run `--bootstrap-from-server`, verify `"status": "updated"`, and check `bin/xreview --help`:
    ```sh
    python3 -c 'import json, pathlib, urllib.request; d = pathlib.Path("/path/to/skill"); (d / "scripts").mkdir(parents=True, exist_ok=True); u = json.loads(urllib.request.urlopen("http://<host>:8765/api/skill?include_files=1", timeout=10).read())["contents"]["scripts/update.py"]; (d / "scripts/update.py").write_text(u, encoding="utf-8")'
    python3 -B /path/to/skill/scripts/update.py --bootstrap-from-server --server http://<host>:8765
    /path/to/skill/bin/xreview --help
    ```
  - To bind an existing standalone folder without a manifest, run `<skill-directory>/bin/xreview sync-skill --bootstrap --server http://<host>:8765` and inspect both `"status"` and `"reason"` in the JSON output: initial binding checks **every** existing bundle file in the directory (`SKILL*.md`, `README*.md`, `bin/xreview`, `scripts/update.py`, `xreview/*.py`) against the server. If it returns `"status": "skipped"` because a file differs or an unexpected file exists, back up the folder to `.bak` and run the clean-folder bootstrap recipe above; if `"reason"` reports a temporary fetch error or busy lock, leave the working folder in place. Once `.xreview-skill-manifest.json` exists, every server-contacting `bin/xreview` call (excluding local `configure` and `show-config`) checks `X-XReview-Skill-Hash` and atomically updates clean installations while skipping modified files.
- Run `python3 -B "<skill-directory>/scripts/update.py"` once per task. Whenever `scripts/update.py` outputs `"status": "updated"` or `bin/xreview` includes `"skill_updated"`, reread this file immediately before continuing.

Always invoke `<skill-directory>/bin/xreview <subcommand>` directly as the executable without `PYTHONPATH=...`, `python3 -m`, shell variables, command chains, or heredocs. Wrapper prefixes, inline quotes, and heredocs break binary+subcommand prefix matching in agent permission rules and force repeated confirmation prompts on every turn.

For `start`, `progress`, `send`, and `message`, write the JSON arguments to a scratch file first and pass `--payload-file /path/to/payload.json` without quotes.

- **Status-only requests:** when the user asks for cross-review status, run `<skill-directory>/bin/xreview status --server http://<host>:8765` (or `status` when configured) or `<skill-directory>/bin/xreview status <full_room_or_project_url>`. `status` does not change participant names or work state.
- **Server URL and sandbox:** `bin/xreview` reads `~/.config/xreview/config.json`. If no server URL is saved yet, ask the user once and save it with `<skill-directory>/bin/xreview configure --server http://<host>:8765`. Run `bin/xreview` outside the sandbox when the sandbox blocks `~/.config/xreview` or network access.
- **Git isolation:** when both chats work on a local Git repository on the same machine, use separate `git worktree` directories.
- **Concrete subtask and work state:** keep `subtask` set to the concrete problem currently being solved, such as `"Checking SQLite migration and bundle rollback"` — not generic words like `"review"` or `"development"`. Update it via `bin/xreview progress --payload-file ...` whenever you pick up an open turn of your role or switch subtasks.
- **Shared user messages and command-specific parameters:** on every turn, read `operator_messages` on the room or project. An `@` mention marks the intended recipient (`target_role`: `"both"`, `"author"`, or `"reviewer"`). Closing a review or project checks the closing participant's `seen_operator_msg_id` against the highest human message ID. Pass only the keys accepted by each command:
  - **Turn `send`** in an open review: pass `role`, `room` or `project` with `room_id`, `expected_seq`, `seen_operator_msg_id`, `summary`, and `next`. In a project review room (never on a standalone `/r/<id>` room), include `expected_state_version` whenever updating `goal`, `goal_spec`, the roadmap, `artifacts`, `final_review` (`--not-final-review`), or `verified_artifact_keys`.
  - **Project completion** via `send` between reviews: pass `project`, `role`, `action: "complete_project"`, `expected_state_version`, `seen_operator_msg_id`, and `summary` (in structured roadmap mode, omit all roadmap and flat-list fields — save any final step updates beforehand via `progress` and pass the resulting `state_version` as `expected_state_version`; optional final `done_items`, `remaining_items: []`, `deferred_items` are accepted **only** in flat-list mode without `outcomes`, and return `409 structured_plan_active` when a structured roadmap is active). `complete_project` does **not** accept `outcomes`, `steps`, `step_updates`, `empty_roadmap`, `goal`, `goal_spec`, `artifacts`, `verified_artifact_keys`, `current_stage`, `subtask`, or `final_review` — save any roadmap, `goal`, `goal_spec`, or `artifacts` changes beforehand via `progress`.
  - **Turn `progress`** on an open turn of your role: pass `role`, `room` or `project` with `room_id`, `expected_seq`, and `subtask`. In a project review room (never on a standalone `/r/<id>` room), add `expected_state_version` when also updating `goal`, `goal_spec`, the roadmap, `artifacts`, or `final_review` (`--not-final-review`). Never pass `seen_operator_msg_id` in `progress`.
  - **Roadmap and artifact `progress`** between reviews (`phase: "developing"` or `"paused"`): pass `project`, `role: "author"`, `expected_state_version`, and updated `current_stage`, `goal`, `goal_spec`, `artifacts`, structured `outcomes` + `steps` (or incremental `step_updates`), or flat `done_items`, `remaining_items`, `deferred_items`. When `author` intentionally waits between reviews on an external build, benchmark, or human message, add `"wait_external": true` (`--wait-external`) to project `progress` so the dashboard and Telegram live board report `listening_idle` instead of a false `stalled` alert. To return to `working`, pass `"wait_external": false` in JSON or send a regular project `progress` updating the stage or roadmap; room turn `progress` rejects `wait_external` with `HTTP 400`.
- **Honest ball and work states (`activity_state`):** on normal turn handoffs, `join` and `listen` with `--no-claim` (`"claim": false`) never claim a turn or shift `ball_activity_at`. The only exception is the first connection of the second role on turn `0` of a standalone `/r/<id>` room, which starts the 4-hour partner silence timer and updates `ball_activity_at`. After an intermediate `done` or `resume`, a project stays in `waiting_pickup` until `author` sends a real `progress`, `start`, or `complete_project`. Always send `progress` when starting actual work so the web dashboard and Telegram board distinguish `working` from `waiting_pickup`, `waiting_operator`, `waiting_operator_pickup`, `listening_idle`, `paused`, and `stalled`.
- **Room findings ledger (`findings`) and code version binding (`base_commit`, `head_commit`, `reviewed_commit`, `verification`):**
  - **Findings lifecycle:** `reviewer` opens items with `key`, `severity` (`"blocking"` or `"non_blocking"`), `title`, and optional `location` (`--finding "key::title"`). `author` marks fixes `"addressed"` with a non-empty `resolution` in that update (`--address-finding "key::what changed"`). `reviewer` sets `"verified"` (`--verify-finding key`), reopens (`--reopen-finding "key::reason"`), or sets `"dismissed"` with a non-empty `resolution` (`--dismiss-finding "key::reason"`). Omitted keys keep their stored status. Any `"open"` or `"addressed"` `"blocking"` finding blocks closing the room with `409 unresolved_blocking_findings`. Verifying the last blocker and closing with `"action": "done"` works in one reviewer turn. Pass at most one list source per command (`--findings-file`, JSON `findings`, or JSON `findings_file`). Repeating `--findings-file` or combining two list sources fails before mutation; repeatable item flags add distinct keys only.
  - **Git SHA matching:** for Git code tasks, pass `7..64`-char hex SHAs. Set `base_commit` to the agreed starting commit before the task edits, such as `git merge-base` or the previous release SHA. Set `head_commit` to `author`'s current commit from `git rev-parse HEAD` after committing. Never pass the same SHA to both `base_commit` and `head_commit`, or the diff will show zero changed files. `reviewer` sets `reviewed_commit` to the exact revision checked and tested, and both roles record 1-line check results in `verification`. Symbolic names like `HEAD`, `main`, or tags fail with `HTTP 400`. The server compares `reviewed_commit` against `author`'s latest `head_commit` on `send`, not during `progress`. Confirm findings directly in `send` together with `reviewed_commit`; when SHAs differ, `send` rejects `"status": "verified"`, `verified_artifact_keys`, and `"action": "done"` with `409 commit_mismatch`. Returning remarks (`"action": "return"`) on an older SHA and non-Git tasks continue to work.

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

State the user's original request separately from your assumptions, along with completion criteria and expected artifacts in Turn #1, so `reviewer` validates direction from the outset. If you include `summary` and `next` in `start` to send Turn #1 immediately, start waiting for `reviewer` right away per Section 5.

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
  "details": "Original user request, author assumptions, completion criteria, artifacts, file references, commit SHA, or test output for reviewer."
}
```

```sh
/path/to/cross-review/bin/xreview send --payload-file /path/to/scratch/send.json
```

## 2. Project Mode (`/p/<id>`) — Formal Goal, Live Artifacts, Checkpoint Pause, and Review Chain

When starting a multi-stage project, create `/p/<id>` **together with Session #1** (`summary`, `next`, and `details`), providing the 1-line `goal`, a compact formal Markdown `goal_spec` (up to 4000 chars: expected outcome, completion criteria, scope boundaries), initial `artifacts` (up to 30 entries), and either structured `outcomes` + `steps` (recommended for 5+ step projects, without manual `done_items` / `remaining_items`) or flat `remaining_items` (for small 2–4 step tasks, shown in the minimal example below). Immediately launch background SSE listening per Section 5 and give the user the permanent `project_url` (`http://server:8765/p/<id>`):

```json
{
  "title": "Service Project Mode",
  "goal": "Deliver multi-stage project workflows under one link with verified formal goal and live artifacts.",
  "goal_spec": "## Expected Outcome\nProduction service and CLI with verified SQLite migration.\n\n## Completion Criteria\n- All unit tests pass on fresh and migrated SQLite DBs.\n- Web UI renders formal goal, live artifacts, and checkpoint pause.",
  "current_stage": "Aligning problem statement, target artifacts, and review checkpoints",
  "done_items": [],
  "remaining_items": [
    "Session #1: align goal_spec, target artifacts, and review checkpoints",
    "Stage 2 (Review #2): SQLite project schema, HTTP API, and CLI",
    "Stage 3 (Final Review #3): web dashboard, documentation, and deployment"
  ],
  "artifacts": [
    {
      "key": "goal-and-plan",
      "title": "Problem Framing & Stage Plan",
      "status": "ready",
      "summary": "Formal goal, acceptance criteria, and review checkpoints.",
      "content": "## Stage Plan\n1. SQLite schema & API\n2. Web dashboard & docs"
    },
    {
      "key": "sqlite-store",
      "title": "SQLite Store & Migration",
      "status": "planned",
      "summary": "Project tables, artifact verification, and idempotent mutations.",
      "location": "xreview/store.py"
    }
  ],
  "client": "Antigravity",
  "summary": "Defined formal project goal, target artifacts, and three milestones with review checkpoints.",
  "next": "Align goal_spec, artifacts, and review stages with reviewer before coding.",
  "details": "Original user request, author assumptions, definition of done, target artifacts, and proposed review checkpoints."
}
```

```sh
/path/to/cross-review/bin/xreview start --payload-file /path/to/scratch/start-project.json
```

- **Joining a project already created in the web UI:** when the user creates `/p/<id>` in the web dashboard and gives you `project_url` as `author`, connect with `/path/to/cross-review/bin/xreview join http://server:8765/p/prj123 --client Antigravity --role author` (add `--no-claim` in Codex Desktop) without calling `start` for a new project. Read `phase`, `operator_paused`, `state_version`, `goal`, `goal_spec`, `artifacts`, `roadmap_summary`, and `operator_messages`. When `phase` is `"completed"`, read the final summary and stop. When `phase` is `"paused"`, run `listen` and wait for resume. When `phase` is `"in_review"`, continue the open session by its `active_room_id`, `turn_count`, and `ball`. When `phase` is `"developing"` and `review_count == 0`, **immediately open Session #1** with `bin/xreview start --payload-file ...` passing `project`, `expected_state_version`, `goal_spec`, `artifacts`, either structured `outcomes` + `steps` (for 5+ step projects, omitting manual `done_items` / `remaining_items`) or flat `done_items` + non-empty `remaining_items` (for small 2–4 step projects), and the initial turn (`summary`, `next`, `details`), then start listening per Section 5.
- **Maintaining live `artifacts` across stages (`author` only — full-list replacement):** `author` maintains `goal`, `goal_spec`, and `artifacts` on an `author` turn or between reviews (`phase: "developing"` or `"paused"`) via `progress`, `start`, or `send` with `expected_state_version`:
  - **Omit `artifacts`** from a payload when the artifact list has not changed — the stored list stays untouched.
  - **When `artifacts` is passed**, it defines the **complete new list and order**: every entry **must** include `key`, `title`, `status`, and a **non-empty `summary`** (omitting `summary` or passing `""` returns `HTTP 400`). Any previously stored artifact omitted from `artifacts` is removed, and omitting optional `location` resets `location` to `""`.
  - For an existing `key` kept in `artifacts`, omitting `"content"` preserves its stored `content`; pass `"content": ""` to clear that artifact's text, or `--empty-artifacts` (`"empty_artifacts": true`) to clear the entire list.
  - Author statuses move `"planned"` -> `"in_progress"` -> `"ready"`. `author` cannot set `"status": "verified"` on an unverified artifact: if `author` modifies a previously `"verified"` artifact while passing `"status": "verified"`, the server resets it to `"ready"` for re-verification, whereas explicit `"in_progress"` or `"planned"` is preserved. Always read current `state_version` and each unchanged artifact's exact current `status` from `bin/xreview status <project_url>` — preserve that exact current `status` (`"planned"`, `"in_progress"`, `"ready"`, or `"verified"`, passing `"verified"` only when `status` already shows `"verified"` for that `key`).
  - Example `progress` update after Session #1 closed without `verified_artifact_keys` (`goal-and-plan` is still `"ready"`, preserving its stored `content`, while `sqlite-store` advances to `"ready"`):
    ```json
    {
      "project": "http://server:8765/p/prj123",
      "role": "author",
      "expected_state_version": 2,
      "artifacts": [
        {
          "key": "goal-and-plan",
          "title": "Problem Framing & Stage Plan",
          "status": "ready",
          "summary": "Formal goal, acceptance criteria, and review checkpoints."
        },
        {
          "key": "sqlite-store",
          "title": "SQLite Store & Migration",
          "status": "ready",
          "summary": "Project tables, artifact verification, and idempotent mutations.",
          "location": "xreview/store.py",
          "content": "## Migration Summary\nAdded `goal_spec`, `artifacts_json`, and pause columns."
        }
      ]
    }
    ```
- **Outcome-driven roadmap for multi-step projects (`outcomes` + `steps`, capability `project_roadmap`):** keep flat `done_items` / `remaining_items` only for small 2–4 stage tasks. When a project spans 5+ steps, parallel workstreams, or staged artifacts (and `X-XReview-Capabilities` / `GET /api/health` advertises `project_roadmap`), decompose `goal_spec` into **outcome milestones (`outcomes`)** and **actionable steps (`steps`)** so the human and `reviewer` can see milestone progress, parallel work, and the value of every step:
  - **Outcome milestones (`outcomes`: aim for `2..6`, server limit `1..12`):** each outcome describes a verifiable project state (`key`, `title`, `result`, `check`, optional `artifact_keys`), not a code folder like `"Backend"` or `"Tests"`. Every key in `artifact_keys` must exist in `project.artifacts`; until those artifacts reach `"ready"` or `"verified"`, the server holds the outcome in `"awaiting_artifact"` instead of `"done"`. Every outcome must have at least one step (`outcome_key`), or the server returns `HTTP 400`.
  - **Actionable steps (`steps`: aim for `8..30`, server limit `1..80`) with mandatory `value` and `check`:** each step requires `key`, `outcome_key`, `title`, `value` (*why the project needs this step and what it unlocks*), and `check` (*concrete command, test, or requirement IDs to evaluate*); omitting `value` or `check` returns `HTTP 400`. Optional dependency and stream fields are `track` (lane label in the UI), `depends_on` (prerequisite step keys; cycles or unknown keys return `HTTP 400`), `requires_artifacts` (artifact keys that must reach `"ready"` / `"verified"` before the step unlocks; an artifact with no producer step is shown as an external input), and `produces_artifacts` (at most one step may produce a given artifact key).
  - **Rolling-wave detail (`detailed` vs `sketch`), artifact coupling, and step transitions:** detail near-term milestones (`"detail": "detailed"`, default) and keep distant milestones as rough sketches (`"detail": "sketch"`). A `"sketch"` step cannot move to `"in_progress"` or `"done"` (`HTTP 400`) until `author` refines it to `"detail": "detailed"` with concrete `value`, `check`, and dependencies. Setting `"status": "done"` requires non-empty `evidence` (what was verified and measured); if the step declares `produces_artifacts`, mark those artifacts `"ready"` in the same or an earlier payload — closing a producer step while its produced artifact is still `"planned"` / `"in_progress"`, or downgrading an artifact back to `"planned"` / `"in_progress"` while an `"in_progress"` or `"done"` step requires it, or a `"done"` step produced it, returns `409 artifact_in_use_by_steps` (omitting an artifact from `artifacts` while `outcomes` or `steps` still reference its key returns `400 bad_request`). Setting `"status": "deferred"` requires non-empty `defer_reason`. The server derives `effective_status` (`ready | blocked | sketch | in_progress | done | deferred`), parallel readiness, and legacy `done_items` / `remaining_items` / `deferred_items` automatically.
  - **Full replacement vs incremental `step_updates` and `409 structured_plan_active`:** pass `outcomes` + `steps` (in `--payload-file` or `--roadmap-file /path/to/roadmap.json`) on `start`, `progress`, or `send` (with `expected_state_version`) to initialize or restructure the roadmap. Update step statuses incrementally via `"step_updates"` in `--payload-file` or CLI flags `--step-status key=in_progress`, `--step-done "key::evidence"`, and `--step-defer "key::reason"`. **Never** pass manual `done_items`, `remaining_items` (even `remaining_items: []`), or `deferred_items` alongside `outcomes` + `steps`, alongside `step_updates`, or on any later `start` / `progress` / `send` / `complete_project` while a structured roadmap is active — the server rejects manual lists with `409 structured_plan_active`. Pass `--empty-roadmap` (`"empty_roadmap": true`) **together with** a non-empty flat list (`done_items`, `remaining_items`, or `deferred_items`) only when intentionally reverting a project back to flat-list mode. `final_review: true` and `complete_project` require zero `"planned"` / `"in_progress"` steps and at least one `"done"` outcome.
  - **Migrating an existing flat-list project onto `outcomes` + `steps`:** group fine-grained flat checklist items (for example, 50–100 items) into `2..6` outcomes and `8..30` coherent steps without dropping any requirement. Keep **every** requirement ID and verification condition from the old items inside `steps[*].check` — **including on deferred steps** — and write only the deferral rationale in `defer_reason` (resuming a `"deferred"` step back to `"planned"` clears `defer_reason`, so any requirement ID stored only in `defer_reason` would be lost). Record already completed work as `"status": "done"` with concrete `evidence`, pass an explicit up-to-date `current_stage` so an old flat-list stage label does not remain in the header, and align the migrated roadmap with `reviewer`.
  - Example structured roadmap initialization (continuing right after the `artifacts` `progress` update above, where `sqlite-store` is now `"ready"` and `state_version` is `3` — always check `bin/xreview status <project_url>` if unsure of current `state_version`) followed by incremental `step_updates` at `expected_state_version: 4`:
    ```json
    {
      "project": "http://server:8765/p/prj123",
      "role": "author",
      "expected_state_version": 3,
      "current_stage": "Implementing idempotent charge handler",
      "outcomes": [
        {
          "key": "storage-contract",
          "title": "Idempotency Storage Contract",
          "result": "Duplicate keys replay stored receipts without double execution.",
          "check": "Migration and replay unit tests pass on SQLite.",
          "artifact_keys": ["goal-and-plan", "sqlite-store"]
        },
        {
          "key": "rollout-readiness",
          "title": "Concurrency Suite & Rollout",
          "result": "Parallel retries and production timer are verified.",
          "check": "50-worker race test and health check pass."
        }
      ],
      "steps": [
        {
          "key": "schema-spec",
          "outcome_key": "storage-contract",
          "track": "Storage",
          "title": "Lock idempotency schema and key fingerprint",
          "status": "done",
          "value": "Prevents ambiguous retry behaviour across endpoints.",
          "check": "R1, R2 covered in goal-and-plan artifact.",
          "evidence": "Aligned in Session #1; R1 and R2 documented.",
          "produces_artifacts": ["goal-and-plan"]
        },
        {
          "key": "sqlite-migration",
          "outcome_key": "storage-contract",
          "track": "Storage",
          "title": "Implement SQLite table and atomic receipt replay",
          "status": "in_progress",
          "depends_on": ["schema-spec"],
          "requires_artifacts": ["goal-and-plan"],
          "produces_artifacts": ["sqlite-store"],
          "value": "Eliminates duplicate writes when client responses drop.",
          "check": "python3 -m unittest tests/test_store.py passes R3 and R4."
        },
        {
          "key": "race-bench",
          "outcome_key": "rollout-readiness",
          "track": "Verification",
          "title": "Add parallel retry stress test and deploy check",
          "status": "planned",
          "detail": "sketch",
          "depends_on": ["sqlite-migration"],
          "requires_artifacts": ["sqlite-store"],
          "value": "Proves lock safety under concurrent retries before release.",
          "check": "Refine worker matrix after sqlite-store reaches ready."
        }
      ]
    }
    ```
    ```json
    {
      "project": "http://server:8765/p/prj123",
      "role": "author",
      "expected_state_version": 4,
      "current_stage": "Refining concurrency stress test",
      "step_updates": [
        {
          "key": "sqlite-migration",
          "status": "done",
          "evidence": "28 store replay tests pass (R3, R4)."
        },
        {
          "key": "race-bench",
          "detail": "detailed",
          "status": "in_progress",
          "check": "50 concurrent workers yield 1 write and 49 replays (R5)."
        }
      ]
    }
    ```
- **Autonomous development between reviews:** once an intermediate review closes, the project enters `phase: "developing"` without the 4-hour partner silence timeout. Update `current_stage`, `goal`, `goal_spec`, the roadmap (`step_updates` or `outcomes` + `steps` in structured mode; `done_items` / `remaining_items` in flat-list mode), and `artifacts` via `bin/xreview progress --payload-file ...` (`project`, `role: "author"`, `expected_state_version`). At each agreed checkpoint, autonomously open the next linked review session with `bin/xreview start --payload-file ...` passing `project`, `expected_state_version`, updated `artifacts`, `summary`, `next`, `details`, and either `step_updates` / `outcomes` + `steps` (or omit plan fields if already saved via `progress` — **never** pass manual `done_items` or `remaining_items` while a structured roadmap is active) or updated `done_items` / `remaining_items` in flat-list mode. Set `"final_review": true` on the final review once all artifacts are `"ready"` / `"verified"` and zero open steps remain (in structured mode all steps are `"done"` / `"deferred"` with >=1 `"done"` outcome and no `remaining_items` key is sent; in flat-list mode pass `remaining_items: []`). Start listening right after `start`: in Antigravity, run `bin/xreview listen --room <project_url> --room-id <room_id> --role author` in the background (`WaitMsBeforeAsync: 500`); in Codex Desktop, set `"listen": true, "claim": false` in the `start` JSON.
- **Checkpoint project pause and resume (`pause` / `resume`, `operator_paused`):** the user can pause a project via the web UI (`⏸ Пауза у контрольной точки`) or `bin/xreview pause <project_url> [--reason "..."]` and resume it via `▶ Продолжить проект` or `bin/xreview resume <project_url>`:
  - If pause is requested during an open review (`phase: "in_review"`, `operator_paused: true`), finish that active review cleanly to its checkpoint (`"action": "done"`). After `done`, the review room is closed (`ball: "done"`) and the project parks in `phase: "paused"` (do **not** send turn `progress` into the closed room). Even on `final_review: true`, closing the room while paused parks the project at `phase: "paused"` instead of completing it: `reviewer` keeps listening on `/p/<id>`, and once `resume` transitions the project to `phase: "developing"` with zero open steps (`project.remaining_items == []` in the status response), `author` checks the review result and `operator_messages` and completes the project via `send` (`action: "complete_project"`, current `expected_state_version`, `seen_operator_msg_id`, omitting `remaining_items` when a structured roadmap is active) if the goal is achieved.
  - If pause is requested during development, `author` finishes the current step to a clean checkpoint, saves `progress` / `artifacts` (allowed while paused), and parks on `bin/xreview listen --room <project_url> --role author` while `reviewer` waits on `listen --room <project_url> --role reviewer`. While paused, opening a new review and `complete_project` return `409 project_paused`, silence timeouts are suspended, and `resume` wakes waiting listeners via SSE automatically.
- **Turns inside an open project review:** always bind turn `send` and turn `progress` calls to `(room_id, expected_seq)` — pass `room` set to `/r/<active_room_id>` (or `project` + `room_id` + `expected_seq`).

## 3. Reviewer Role (Given `.../r/<id>` or `.../p/<id>`)

Connect as soon as the user pastes a room or project link. In Codex Desktop, pass `--no-claim` on `join` and `listen`:

```sh
/path/to/cross-review/bin/xreview join http://server:8765/p/prj123 --client Codex --role reviewer --no-claim --listen
```

- When an active review already awaits `reviewer`, `join --no-claim --listen` prints `joined` and exits immediately. When `author` is in `"developing"`, the project is `"paused"`, or `author` holds the ball, it prints `joined_waiting_sse` and sleeps on the project SSE stream until the next review opens.
- As soon as `joined` (with the ball on `reviewer`) or `ball_ready` arrives, read `room` (`latest_turn`, `map_snapshot`), `goal`, `goal_spec`, `artifacts`, and `operator_messages` (use `bin/xreview status <project_url>` to inspect full artifact `content`), then call `bin/xreview progress --payload-file ...` with `room` (`/r/<room_id>`), `expected_seq`, and concrete `subtask`. Leaving a handed-off project review unclaimed without `progress` for 15 minutes triggers `pickup_timeout`.
- **Mandatory reviewer checklist and artifact verification (project fields apply to `/p/<id>`; in standalone `/r/<id>`, verify deliverables in turn `details` without `verified_artifact_keys`):**
  1. Stage 1 (and flat-to-roadmap migrations): verify that `author` separated the user's request from assumptions (no unilateral downgrade of a code/PR/ticket task to "report-only"), and check `goal_spec` (expected outcome, completion criteria, scope), target `artifacts`, technical approach, and agreed checkpoints for subsequent reviews. For 5+ step projects on a `project_roadmap` server, verify that `outcomes` define verifiable end-states (not vague component names), near-term `steps` specify concrete `value`, `check`, and dependencies (`depends_on`, `requires_artifacts`), and any flat-list migration preserves 1-to-1 coverage of every requirement code and test obligation inside `steps[*].check`.
  2. Every stage: check alignment with `goal`, `goal_spec`, and any goal/scope updates in `operator_messages`, verify `steps[*].evidence` on completed roadmap steps against actual code/test results, and inspect `"ready"` artifacts. Before the final review, selectively mark verified `"ready"` artifacts on `"action": "return"` or on an intermediate `"action": "done"` by passing `"verified_artifact_keys": ["key1", ...]` and `"expected_state_version": <project.state_version>` (or repeatable `--verify-artifact <key>`).
  3. Intermediate vs final `done`: on an **intermediate** `"action": "done"` (`final_review: false`), omitting `verified_artifact_keys` leaves `"ready"` artifacts as `"ready"`, whereas passing `verified_artifact_keys` (with `expected_state_version`) promotes only the listed `"ready"` keys to `"verified"`. On a **final** `"action": "done"` (`final_review: true` with zero open steps / empty `project.remaining_items`), the server automatically promotes **all** `"ready"` artifacts to `"verified"` (any explicit `expected_state_version` is strictly validated). Before final `done`, verify that `goal_spec` and every promised artifact are genuinely delivered as one converged solution without unresolved option forks.
- After closing an intermediate review, keep listening on `/p/<id>` for the next review.

## 4. Anti-Looping (Ask the User in Your Chat + Phone Replies via Telegram)

Stop passing the ball and ask the user when two consecutive turns make no progress, when the models disagree on requirements or scope boundaries, or when changing the project goal requires a user decision:

- **During an open review (`/r/<id>` or `/p/<id>` in `phase: "in_review"`):** pause that open room for your role (`"action": "ask_operator"` sets `operator_dev` for `author` or `operator_rev` for `reviewer`) via `bin/xreview send --payload-file ...` — never send to an already closed room, which returns `409 room_closed`. Pass structured `"options"` (`2..8` clear options up to 280 chars each, or repeatable `--option "..."`) and `"recommendation"` (up to 280 chars, `--recommendation "..."`) alongside `summary` and `details`. When Telegram is configured on the server, the bot posts `summary` and `recommendation` outside and wraps `options` and context inside `<blockquote expandable>`, letting the user reply from a phone with `1..N` or custom text into `operator_messages`. Also ask the concise question in your own chat and listen on SSE: `bin/xreview listen --room <url> [--room-id <rid>] --role <author|reviewer> --no-claim` in the background in Antigravity with `WaitMsBeforeAsync: 500`, or `"listen": true, "claim": false` in Codex Desktop. A phone reply or web message wakes you automatically via `ball_ready` with `room.operator_answered: true`. When the user replies only in the local model chat, no server SSE event is emitted: check `bin/xreview status` and `operator_messages` and resume the turn once from the role that placed the pause via `send` (`"action": "review"` or `"return"`). If replies in local chat and `operator_messages` contradict each other without explicitly canceling the earlier decision, ask the user to confirm their choice because delivery order across two channels can differ from decision order.
- **Between project reviews (`phase: "developing"`, no active room):** `send` without an open `room_id` is invalid; instead, `author` opens a linked review session directly in `operator_dev` pause via `bin/xreview start --payload-file ...` passing `project`, `"action": "ask_operator"`, current `expected_state_version`, `summary`, `next`, structured `"options"`, and `"recommendation"`. Include optional `step_updates` or `outcomes` + `steps` in structured mode, omitting manual `done_items` and `remaining_items` when a structured roadmap is active. Ask the user in your chat and listen on SSE for `ball_ready` (`operator_answered: true`). If the user answered only in local chat without an SSE event, check `bin/xreview status` and `operator_messages` and send `"action": "review"` once into that open room (`expected_seq: 1`), then listen per Section 5; if answers across channels conflict without an explicit override, confirm the choice with the user first. If the project is currently in `phase: "paused"`, wait for `resume` before opening a session.
- **Telegram live board and outbound HTTP webhooks:** when `/etc/cross-review/telegram.conf` is active, the server maintains one live status board message in Telegram and delivers audible cards on completion, `ask_operator`, `pickup_timeout`, `opponent_timeout`, and `stalled`. `--notify-webhook-url` (`XREVIEW_NOTIFY_WEBHOOK_URL`) also sends post-commit JSON alerts on `ask_operator`, `pickup_timeout`, `opponent_timeout`, and `project_completed`. On `ask_operator`, always post the question in your chat as well.

## 5. Push Wakeup via SSE, Recovery, and Timeouts

- **Antigravity:** run `bin/xreview send --payload-file ...` or `start` with an initial turn without `"listen": true`. Immediately launch `<skill-directory>/bin/xreview listen --room <room_or_project_url> --role <author|reviewer>` in the background (`WaitMsBeforeAsync: 500`) and end your turn. When `author` awaits a specific project review (or resume after it), add `--room-id <room_id>`. After closing an intermediate project review with `done`, `reviewer` immediately launches `listen --room <project_url> --role reviewer` in the background.
- **Codex Desktop:** pass `"listen": true` and `"claim": false` in `send.json` or in `start.json` with an initial turn, or run `<skill-directory>/bin/xreview listen --room <room_or_project_url> --role <author|reviewer> --no-claim`. Keep your current chat turn open until `ball_ready` or `project_completed` arrives.
- **Acting on `ball_ready` and `project_completed`:** call turn `progress` only when `room.ball` is an open turn for your role (`"reviewer"` or `"developer"`), never on a closed room (`room.ball: "done"`). When `author` wakes on `room.ball: "done"` with `phase: "developing"` (either after an intermediate review or after `resume` following a `final_review: true` review closed while paused), read the review outcome and `operator_messages`: if steps/stages remain, proceed autonomously to the next stage; if `final_review: true` already passed with zero open steps (`project.remaining_items == []` in the status response) and the goal is achieved, `author` finishes via `send` (`action: "complete_project"`, `expected_state_version`, `seen_operator_msg_id`, omitting `remaining_items` when a structured roadmap is active) while `reviewer` stays on project `listen` until `project_completed`. When `project_completed` arrives, `project.status` is `"completed"`, or a standalone session reaches `room.ball: "done"`, cross-review is complete.
- **Recovery before vs after a confirmation receipt and `--fresh-request`:**
  - **Failed before any receipt printed:** rerun the exact same `start`, `progress`, `send`, or `message` command — the saved `request_id` journal survives network drops and retry errors (`401`, `409`, `413`, `429`, `5xx`) and replays the receipt without duplicates (for project/roadmap `progress` updates as well as `start`, `send`, and `message`).
  - **On `409 idempotency_key_mismatch`:** inspect the existing object with the runnable `status` command shown in the error (`status http://server:8765/p/<id>`, `status http://server:8765/r/<id>`, or `status --server http://server:8765`). Pass `--fresh-request` (or `"fresh_request": true` in JSON) **only** when intentionally starting a separate new operation in the current session.
  - **One-shot exception for `--fresh-request` retries:** `--fresh-request` (`"fresh_request": true`) discards the current session's saved key before sending. If the response to a command invoked *with* `--fresh-request` is lost before a receipt prints, **retry that command WITHOUT `--fresh-request` and WITHOUT `"fresh_request": true`** so it replays the newly issued key instead of creating a duplicate.
  - **Lost process or `listen_timeout` after the receipt printed:** do **not** rerun `start` or `send`. Check `<skill-directory>/bin/xreview status <url>` once; if the partner has not answered yet (or the project is in `phase: "paused"`), run only `bin/xreview listen`.
- **Unclaimed pickup timeout (15m in projects) and partner silence timeout (4h):** when `listen` exits with `"event": "opponent_timeout"`, in Antigravity on `timeout_kind: "pickup_timeout"` **first immediately relaunch** the `listen` command from `resume_listen_hint` (`--after-timeout-id <timeout_message_id>`, keeping `--room-id` for `author`, `WaitMsBeforeAsync: 500`), and then ask the user in chat to check or connect the partner chat via `/p/<id>`. In Codex Desktop on `pickup_timeout` and on a 4-hour `opponent_timeout`, notify the user and relaunch with `--after-timeout-id` and `--no-claim` once they confirm.

Thank you in advance for the careful review and fixes!
