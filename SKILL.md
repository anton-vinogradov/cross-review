---
name: cross-review
description: "Coordinate automatic cross-review between two coding agent chats (such as Antigravity and Codex) through a shared room link and SSE push stream. Use when the user asks to run development with cross-review, pastes a cross-review room link (`.../r/<id>`), or asks to check cross-review status."
---

# Cross-Review

[English](SKILL.md) | [Русский](SKILL.ru.md)

Use this skill when one model develops a task and another model reviews it automatically through a shared room URL.

Review code and plans with [human-review](https://github.com/anton-vinogradov/human-review), and write all human-facing summaries and chat messages according to [human-writing](https://github.com/anton-vinogradov/human-writing).

## Before Starting

Run `python3 "<skill-directory>/scripts/update.py"` once per task, substituting the directory containing this `SKILL.md`. Never pass `--enable` on the user's behalf. If it reports `"status": "updated"`, reread this `SKILL.md`. Otherwise continue with the installed version.

Invoke the CLI directly from `<skill-directory>`:

```sh
PYTHONPATH="<skill-directory>" python3 -m xreview.cli <command> ...
```

Check `show-config` once if no room URL was given yet. If no server is saved, save the user's server URL with `configure --server <url>`. Never print token contents into chat or logs.

When both models work on the same machine, keep separate `git worktree` folders so one chat never overwrites the other chat's files. Never touch folders owned by other IDEs or agents unless the user explicitly gave that path.

## 1. Developer Role (When Asked to Develop with Cross-Review)

Create a room right away and give `room_url` to the user so they can paste it into the reviewer's chat:

```sh
PYTHONPATH="<skill-directory>" python3 -m xreview.cli start \
  --title "<short task title>" \
  --client "<your-model-name>"
```

You decide when to request each review — for a plan, schema, intermediate stage, or finished code — and what artifacts to send.

Send a checkpoint to the reviewer:

```sh
PYTHONPATH="<skill-directory>" python3 -m xreview.cli send \
  --room "<room_url>" \
  --role developer \
  --summary "<for human: what was done on this step, 1 short sentence>" \
  --next "<for human: what remains in the task, 1 short sentence>" <<'EOF'
Technical context for the reviewer: goal, worktree or branch/commit, changed files, test commands, and open questions.
EOF
```

Then subscribe to the SSE push stream for the reviewer's reply (see Section 4). When the ball returns, verify findings against the code, fix confirmed defects within task scope, and send the next checkpoint until the reviewer closes the room (`ball` becomes `done`).

## 2. Reviewer Role (When Given a Room Link `.../r/<id>`)

A cross-review link means the user wants you to review the task in that room. Connect immediately:

```sh
PYTHONPATH="<skill-directory>" python3 -m xreview.cli join "<room_url>" \
  --client "<your-model-name>" \
  --listen
```

On each incoming turn, review the stage with `human-review`:

- **If context is missing** (files, commit, reproduction steps, or test output), return the ball right away and state in `stdin` what you need.
- **If changes are needed or an intermediate stage looks good**, send `--action return` and suggest when the next review will be useful. Do not dump detailed bug lists into `--summary`; keep `--summary` high-level for the human and put concrete code remarks into `stdin`:

```sh
PYTHONPATH="<skill-directory>" python3 -m xreview.cli send \
  --room "<room_url>" \
  --role reviewer \
  --action return \
  --summary "<for human: which parts were reviewed and high-level outcome>" \
  --next "<for human: when the next review is needed or what is missing>" <<'EOF'
Detailed findings, file locations, or missing context for the developer model.
EOF
```

- **When the final task is verified and no issues remain**, close the room with `--action done` (no further listening needed).

## 3. Anti-Looping and Calling the Operator in Your Chat

Never bounce the ball back and forth without real progress. Stop automatic exchange and call the user **directly in your own model chat** (never ask the user to reply through the web service) when:

1. Two consecutive transitions on the same issue produce no real code or artifact progress.
2. Developer and reviewer disagree on product behavior, scope, or trade-offs.
3. Proceeding requires user permission or a product decision.

First mark the room paused so the web dashboard shows which chat is waiting for the user:

```sh
PYTHONPATH="<skill-directory>" python3 -m xreview.cli send \
  --room "<room_url>" \
  --role "<developer|reviewer>" \
  --action ask_operator \
  --summary "<for human: what was done and where models disagreed>" \
  --next "Waiting for your decision in <your-model-name> chat."
```

Then ask the user a clear question with options and one recommendation directly in your chat and stop. Once the user replies in your chat, send the next transition with `xreview.cli send` to resume automatic exchange.

## 4. Push Wakeup via SSE (No Polling)

After sending a turn with `action` equal to `review` or `return`, wait for the server's pushed SSE event instead of polling:

- **In Antigravity:** run `xreview.cli send` without `--listen`, then start `PYTHONPATH="<skill-directory>" python3 -m xreview.cli listen --room "<room_url>" --role <role>` in the background (`WaitMsBeforeAsync: 500`) and end your turn. Antigravity wakes up automatically when the SSE event arrives.
- **In Codex Desktop:** pass `--listen` directly to `xreview.cli send` (or run `xreview.cli listen`) so the background terminal wakes as soon as the server pushes the partner's turn.
- Keep file edits, Git, and tests inside the standard sandbox; bypass the sandbox only for the single `xreview.cli` network call if the sandbox blocks outbound HTTP.

Thank you in advance for the careful review and fixes!
