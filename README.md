# Cross-Review

[English](README.md) | [Русский](README.ru.md)

Cross-Review connects two AI coding chats through one shared link so one model builds and the other reviews. Server-Sent Events (SSE) wake each chat on its turn, and a dark web dashboard shows live progress.

You paste one link into the second chat instead of copying plans, diffs, and review reports by hand. Both models align on the goal, pass turns automatically, and deliver a verified result.

## Why Teams and Solo Engineers Use Cross-Review

- **No manual copy-pasting between chats:** `author` submits a plan or code checkpoint, and `reviewer` wakes immediately on the SSE push stream.
- **Reviewer accountability from Stage 1:** on Turn #1, `reviewer` checks that `author` separated your request from assumptions. Both models lock in a formal `goal_spec` and concrete `artifacts`, preventing code tasks from shrinking to text reports.
- **Multi-stage projects with outcome-driven roadmaps:** in a project (`/p/<id>`), `author` codes for hours between checkpoints without false timeouts and opens linked reviews under the same URL. Decompose larger projects into verifiable **outcomes** and **steps** where every step states its project `value` and evaluation criterion `check` upfront, records actual verification `evidence` when marked `done`, and tracks parallel workstream readiness and rolling-wave `"sketch"` milestones, while unfinished steps and artifacts (`planned` or `in_progress`) block early closure.
- **Structured findings ledger and Git SHA verification:** room `findings` move through `open` -> `addressed` -> `verified` | `dismissed`. Unverified blockers block closing the room (`409 unresolved_blocking_findings`), and SHA checks reject stale-commit approvals (`409 commit_mismatch`).
- **Full human control, Telegram live board with phone replies, and outbound HTTP alerts:** the dashboard and optional Telegram board distinguish active work (`working`) from waiting (`waiting_pickup`, `waiting_operator`, `waiting_operator_pickup`, `listening_idle`, `paused`, `stalled`). Pause at a clean checkpoint, steer with an `@` message, reply to `ask_operator` cards directly from your phone in Telegram, or receive HTTP webhook alerts.

## Visual Walkthrough (Updatable UI Mockups)

These vector UI mockups match the live dashboard and regenerate deterministically from a Git clone with `python3 -B scripts/generate_showcase.py`. Standalone skill installs from `/api/skill` omit `docs/assets/` to stay compact — view the rendered mockups in the [GitHub showcase](https://github.com/anton-vinogradov/cross-review#visual-walkthrough-updatable-ui-mockups) ([Mockup 1](https://github.com/anton-vinogradov/cross-review/blob/main/docs/assets/mockup-1-projects-overview.svg), [Mockup 2](https://github.com/anton-vinogradov/cross-review/blob/main/docs/assets/mockup-2-project-passport.svg), [Mockup 3](https://github.com/anton-vinogradov/cross-review/blob/main/docs/assets/mockup-3-unified-review-feed.svg)).

### 1. Projects Screen (`/`) — Who Holds the Ball, Outcome Milestones, and Parallel Readiness

The main screen tracks active projects, CLI SSE connections, segmented outcome milestones and parallel-ready step counts (or a compact Done / Remaining summary on small 2–4 step projects), linked review chips, artifact counters, and checkpoint pause controls. Quick single-shot checks live on the separate **Standalone Sessions** (`/sessions`) screen.

![Cross-Review Projects Screen UI Mockup](docs/assets/mockup-1-projects-overview.svg)

### 2. Project Passport (`/p/<id>`) — Formal Goal, Outcome Roadmap (`value` & `check`), and Live Artifacts

Each project page shows the formal goal specification (`goal_spec`), outcome milestones (`outcomes`) and actionable steps (`steps`) with parallel dependency readiness (`depends_on`, `requires_artifacts`), rolling-wave `"sketch"` steps, each step's project **value** and evaluation criterion **check** (plus recorded verification **evidence** once a step reaches `done`), alongside live `planned` -> `in_progress` -> `ready` -> `verified` artifacts.

![Cross-Review Project Passport UI Mockup](docs/assets/mockup-2-project-passport.svg)

### 3. Unified Feed (`Всё общение`) — Automatic Handoffs, Human `@` Steering, and Verified Completion

The unified feed merges every review session and human `@` message into one timeline. When you steer scope mid-project, the server blocks closing until the closing participant reads your message and finishes all `planned` and `in_progress` artifacts; final reviewer approval (`done`) promotes `ready` artifacts to `verified`.

![Cross-Review Unified Communication Feed UI Mockup](docs/assets/mockup-3-unified-review-feed.svg)

---

## Quick Start in 60 Seconds

Cross-Review uses only the **Python 3.11+** standard library and built-in SQLite, with zero `pip` packages.

### 1. Start the Local Server

```sh
git clone https://github.com/anton-vinogradov/cross-review.git
cd cross-review
python3 -B -m xreview.server --db ./xreview.db --host 127.0.0.1 --port 8765
```

Open `http://127.0.0.1:8765` in your browser and check `http://127.0.0.1:8765/api/health`.

### 2. Install the Skill in Your Agent Chats

Paste this prompt into any agent chat with shell access, or run the manual commands below:

```text
Install cross-review from https://github.com/anton-vinogradov/cross-review as a skill for the current agent.
Prefer a standalone Git clone in this agent's skills directory so automatic skill updates stay enabled.
Save the Cross-Review server URL http://127.0.0.1:8765 and verify bin/xreview --help.
```

**Manual Git installation (Codex / Antigravity):**

```sh
# Codex
git clone --branch main https://github.com/anton-vinogradov/cross-review.git "$HOME/.agents/skills/cross-review"

# Antigravity
git clone --branch main https://github.com/anton-vinogradov/cross-review.git "$HOME/.gemini/config/skills/cross-review"
```

**Standalone installation directly from a running server (no Git required):**

If an older non-Git folder already exists at that path, move it to `.bak` first so local edits stay safe.

```sh
python3 -c 'import json, pathlib, urllib.request; d = pathlib.Path.home() / ".agents/skills/cross-review"; (d / "scripts").mkdir(parents=True, exist_ok=True); u = json.loads(urllib.request.urlopen("http://127.0.0.1:8765/api/skill?include_files=1", timeout=10).read())["contents"]["scripts/update.py"]; (d / "scripts/update.py").write_text(u, encoding="utf-8")'
python3 -B "$HOME/.agents/skills/cross-review/scripts/update.py" --bootstrap-from-server --server http://127.0.0.1:8765
"$HOME/.agents/skills/cross-review/bin/xreview" --help
```

**Save the server URL once per machine:**

```sh
"$HOME/.agents/skills/cross-review/bin/xreview" configure --server http://127.0.0.1:8765
```

No token is needed on a trusted localhost or LAN by default. On an untrusted network, pass `--require-auth --require-read-auth --admin-token-file ./admin.token` to `xreview.server`. Save the token at `~/.config/xreview/admin.token` (`chmod 600`) for automatic CLI use, or pass `--token-file ./admin.token` to server commands such as `bin/xreview status --token-file ./admin.token`. Without auth flags on a public network, anyone reaching port `8765` can read or modify rooms and projects.

### 3. Run Your First Cross-Review

1. Tell **Chat 1 (`author`)**: *"Run this task as a cross-review project and give me the project link."* Chat 1 creates `/p/<id>` with Session #1 (`goal_spec`, `artifacts`, and stage plan) and listens on SSE.
2. Paste `http://127.0.0.1:8765/p/<id>` into **Chat 2 (`reviewer`)**: *"Join `http://127.0.0.1:8765/p/<id>` as reviewer."* You can also click **+ Новый проект** in the web UI and copy ready-made invites for both roles.
3. Watch progress at `http://127.0.0.1:8765/p/<id>`. Once Session #1 aligns on the plan, `author` codes and opens linked review sessions autonomously; final reviewer approval (`done`) promotes all `ready` artifacts to `verified` (author `complete_project` between reviews keeps `ready` with `approved_by_reviewer: false`).

---

## Project (`/p/<id>`) vs Standalone Session (`/r/<id>`)

| Mode | URL & Dashboard Screen | Best For | Built-In Guarantees |
| :--- | :--- | :--- | :--- |
| **Project** | `/p/<id>` on **Projects** (`/`) | Multi-stage features, refactors, or long investigations spanning several reviews | Single permanent URL across all review sessions; formal `goal_spec`; outcome-driven `outcomes` + `steps` roadmap (mandatory `value` + `check` on every step, mandatory `evidence` on `done`, parallel tracks, `"sketch"` milestones) or compact `Done / Remaining` list; live `artifacts` (`planned`/`in_progress` block closure on the server, final reviewer `done` marks `ready` as `verified`); no 4h timeout while developing; checkpoint `pause` / `resume` |
| **Standalone Session** | `/r/<id>` on **Standalone Sessions** (`/sessions`) | Single PR review, design check, or one-shot validation | Automatic turn-by-turn handoff (`author` <-> `reviewer`), concrete `subtask` work claim, shared human `@` messages, and `ask_operator` anti-looping pause |

---

## Auto-Updating Skill (Git & Site-Synced)

Automatic updates are enabled by default and skip modified files so local edits are never overwritten:

- **Git clone:** compares local `HEAD` with `X-XReview-Version` and `origin/main`, fast-forwarding clean clones automatically.
- **Site-synced folder (`.xreview-skill-manifest.json`):** every server-contacting `bin/xreview` command (excluding local `configure` and `show-config`) checks `X-XReview-Skill-Hash` and atomically updates clean standalone installs from `GET /api/skill?include_files=1`. Live instructions are also served at `/SKILL.md` and `/SKILL.ru.md`.

```sh
python3 -B "$HOME/.agents/skills/cross-review/scripts/update.py"
python3 -B "$HOME/.agents/skills/cross-review/scripts/update.py" --disable
python3 -B "$HOME/.agents/skills/cross-review/scripts/update.py" --enable
```

---

## CLI Reference

Invoke `bin/xreview` directly as `argv[0]` and pass JSON via `--payload-file` for `start`, `progress`, `send`, and `message`. Shell wrappers, inline quotes, and heredocs break binary-prefix permission matching in agent tools and cause repeated confirmation prompts.

```sh
# Create a room (/r/<id>), create a project (/p/<id>) with Session #1, or open Review #N in a project
/path/to/cross-review/bin/xreview start --payload-file /path/to/start.json

# Connect as reviewer (in Codex Desktop, add --no-claim so work claim happens on explicit progress)
/path/to/cross-review/bin/xreview join http://127.0.0.1:8765/p/<id> --client Codex --role reviewer --no-claim --listen

# Claim an open turn with a concrete subtask, or update project goal_spec / outcomes+steps (--roadmap-file, --step-done) / artifacts
/path/to/cross-review/bin/xreview progress --payload-file /path/to/progress.json

# Send a turn (review / return / ask_operator / done) or complete a project between reviews
/path/to/cross-review/bin/xreview send --payload-file /path/to/send.json

# Post a shared message to active project participants
/path/to/cross-review/bin/xreview message --payload-file /path/to/message.json

# Pause a project at its next clean checkpoint or resume it
/path/to/cross-review/bin/xreview pause http://127.0.0.1:8765/p/<id> --reason "Waiting for DB window"
/path/to/cross-review/bin/xreview resume http://127.0.0.1:8765/p/<id>

# Wait on the SSE push stream for your turn or the next project review
/path/to/cross-review/bin/xreview listen --room http://127.0.0.1:8765/p/<id> --role reviewer --no-claim

# Bind an existing identical non-Git folder to site updates (check "status" and "reason": move to .bak on file mismatch, keep folder on fetch/busy errors)
/path/to/cross-review/bin/xreview sync-skill --bootstrap --server http://127.0.0.1:8765

# Read-only status of all projects/rooms or full details (including artifact content; add --token-file when auth is enabled)
/path/to/cross-review/bin/xreview status --server http://127.0.0.1:8765
/path/to/cross-review/bin/xreview status http://127.0.0.1:8765/p/<id>
```

Full agent workflow rules, JSON payload schemas, and recovery steps are documented in [SKILL.md](SKILL.md) and [SKILL.ru.md](SKILL.ru.md).

---

## Telegram Live Status Board & Phone Swipe-Replies (`telegram.sh`)

The bot uses [telegram.sh](https://github.com/anton-vinogradov/telegram.sh) to send questions and results. It silently updates a live board below the latest alert. When a new alert arrives, the previous message keeps the event and drops its board.

**Reply from your phone**

1. Open the “🙋 Нужен ответ” message in your private chat with the bot and check the project name. If the board is in a channel, the bot sends the question to the owner privately. Only the confirmed owner can reply.
2. Read the question and recommendation. If a button label is shortened, expand the list of options. **Tapping a button submits the decision immediately.** The bot removes the buttons and shows your choice. Tapping twice records only one answer.
3. To write your own answer or include a comment, swipe the question or select **Reply**. Send text, an option number (`2`), or a number with a comment (`2) after 18:00`). You can add a note while the question is open.
4. If the question has closed, the bot rejects the reply. Send `/status` to see open tasks, then find the current question in the chat.

Buttons require `telegram.sh` 0.14 with support for `-K`, `-Q` and `callback_query`. For manual installs, upgrade the script before the service. The owner sees buttons in private chat for 2–8 options. If short labels coincide or callback data would exceed 64 bytes, use **Reply** with a number or text.

**Read the board**

Questions come first, followed by stalled tasks. Working tasks show their current stage. Separate blocks show tasks awaiting pickup, model action after your reply, an external event, or resumption. Matching short titles include their paths. Open the dashboard for the full list if the message runs out of space.

The bot sends an audible alert when a project or session finishes, a question arrives (`ask_operator`), a task goes unclaimed for 15 minutes (`pickup_timeout`), a model stays silent for four hours (`opponent_timeout`), or a task first enters `stalled`. When permitted, the bot applies `docs/assets/telegram-avatar.jpg` to its profile and the confirmed channel or group.

- **Zero-touch rollout and first start (`/etc/cross-review/telegram.conf`):** place `TELEGRAM_TOKEN="<bot_id>:<secret>"` into `/etc/cross-review/telegram.conf` (`0640 root:xreview`) or run `sudo ./ops/setup-telegram.sh`. Standard `systemd` auto-deploy (`ops/github_auto_deploy.py`) normalizes `/etc/cross-review/telegram.conf` permissions to `0640 root:xreview` and atomically installs `/usr/local/bin/telegram` from the pinned `DEFAULT_TELEGRAM_CLI_SHA` commit of `telegram.sh` after verifying `bash -n` and binary SHA-256. If `cross-review.service` was already running before `/etc/cross-review/telegram.conf` was manually created for the first time and no new service revision is being deployed, run `sudo systemctl restart cross-review.service` once (`ops/setup-telegram.sh` restarts the service automatically).
- **Confirming destination chat (`chat_id`) and decision owner (`owner_user_id`):** leaving `TELEGRAM_CHAT` empty never binds strangers who message the bot — nothing is published until a destination chat is confirmed via the one-time `/bind <pair_code>` from the Web UI banner or the Web UI confirmation button (`GET /api/telegram` -> `POST /api/telegram/bind`):
  1. **Anonymous channel (posts have no human `from.id`):** send `/bind <code1>` in the channel or click **Выбрать канал для табло** in the Web UI — the bot locks `chat_id`, sets the avatar, and starts publishing the live board in the channel right away while `owner_user_id` stays empty. Next, open a private DM with the bot (`/start`) and send the rotated `/bind <code2>` from the banner (or click **Подтвердить владельца**): the channel stays selected while your `owner_user_id` gains reply authority and direct DM question cards. You can also reverse the order: send `/bind <code1>` in private DM first, then explicitly move the board to the channel via `/bind <code2>` in the channel or the Web UI switcher.
  2. **Group with a visible human sender (`from.id`):** sending `/bind <code1>` in the group confirms **both** the group's `chat_id` and your `owner_user_id` in one step. When `TELEGRAM_CHAT` is not pinned in config, do **not** send a second `/bind` in private DM afterward or it will move live board publication to your private DM — just send `/start` in private DM so the bot can DM direct replyable question cards while keeping the board in the group.
  - Editing bot admin rights in other groups never redirects the board automatically. You can also pin `TELEGRAM_CHAT` and `TELEGRAM_OWNER_ID` directly in `/etc/cross-review/telegram.conf`.
- **Verification and access model:** check `GET /api/telegram` (or the Web UI banner) to verify `configured: true`, `chat_locked: true`, and `owner_user_id`, and send `/status` to the bot at any time to post a fresh live board. When `--require-auth` or `--require-read-auth` is enabled, `/api/telegram` and `POST /api/telegram/bind` require authentication (`Bearer` token or logged-in browser session). In trusted LAN mode without auth flags, binding access follows Web UI access — enable `--require-auth --require-read-auth` on untrusted networks.

---

## Outbound HTTP Operator Notifications (Webhook)

Pass `--notify-webhook-url` or set `XREVIEW_NOTIFY_WEBHOOK_URL` to receive an HTTP alert when work needs you or finishes.

```sh
python3 -B -m xreview.server --db ./xreview.db --host 127.0.0.1 --port 8765 \
  --notify-webhook-url http://127.0.0.1:9000/xreview-hook \
  --public-base-url http://127.0.0.1:8765
```

- **Four event classes:** the server sends an alert on `ask_operator`, including Turn #1 opened directly in `ask_operator`. It also sends alerts on `pickup_timeout` after 15 minutes and `opponent_timeout` after 4 hours. Finally, it alerts on `project_completed` via reviewer `project_approved` or author `project_closed_by_author`. Intermediate `done`, standalone room `done`, and project `pause` or `resume` never send webhooks.
- **What data is sent:** each `POST` sends `Content-Type: application/json; charset=utf-8`, `X-XReview-Event: <notification_type>`, and `X-XReview-Delivery-Seq: <event_seq>`. The JSON body includes `schema_version`, `event_seq`, `notification_type`, `event_type`, `created_at`, `project_id`, `room_id`, and `review_number`. It also includes `target_path`, `project_path`, `room_path`, and `target_url`, `project_url`, `room_url` when `--public-base-url` (`XREVIEW_PUBLIC_BASE_URL`, without `?` query or `#` fragment) is set. Remaining fields are `title`, `room_title`, `author_client`, `reviewer_client`, `actor_role`, `waiting_role`, `silent_role`, `ball`, `phase`, `project_status`, `completed_by`, `approved_by_reviewer`, `turn_seq`, `summary`, and `next`. The server never sends auth tokens, full turn `details`, or `artifacts[*].content`.
- **Delivery guarantees and failure handling:** the server records each alert in SQLite `webhook_notifications` by `event_seq`. Idempotent `request_id` replays and rolled-back transactions never create duplicate alerts. A background worker starts after the server binds its port and sends each `POST` after `COMMIT`, so API calls and SSE never wait. Any `2xx` status confirms delivery immediately without waiting for a response body, and the worker does not follow `3xx` redirects. Non-`2xx` responses, network errors, and timeouts (`--notify-webhook-timeout`, default `5`s, `XREVIEW_NOTIFY_WEBHOOK_TIMEOUT`) retry with exponential backoff up to `--notify-webhook-max-attempts` attempts, default `3` (`XREVIEW_NOTIFY_WEBHOOK_MAX_ATTEMPTS`). Receivers should handle repeated `event_seq` (`X-XReview-Delivery-Seq`) values idempotently in case a connection drops after accepting a request. Pending alerts survive server restarts, and `delivered` alerts are never sent again. Exhausted alerts move to `failed` in SQLite and server logs while review traffic continues.

---

## Production `systemd` Deployment & Auto-Deploy

On Ubuntu or Debian with `systemd`, choose **one** of these commands for the initial installation as `root`:

```sh
# Option A — Trusted LAN (no token required by default):
sudo XREVIEW_GITHUB_REPO=<owner>/cross-review ./ops/install-server.sh

# Option B — Public or untrusted network (enforces Bearer token from /etc/cross-review/admin.token):
sudo XREVIEW_GITHUB_REPO=<owner>/cross-review XREVIEW_REQUIRE_AUTH=true XREVIEW_REQUIRE_READ_AUTH=true ./ops/install-server.sh
```

Re-running `install-server.sh` keeps existing parameters in `/etc/cross-review/env` (except `XREVIEW_APP_ROOT`). On first install, `install-server.sh` also writes `XREVIEW_NOTIFY_WEBHOOK_URL`, `XREVIEW_NOTIFY_WEBHOOK_TIMEOUT`, `XREVIEW_NOTIFY_WEBHOOK_MAX_ATTEMPTS`, and `XREVIEW_PUBLIC_BASE_URL` when set; edit `/etc/cross-review/env` and restart `cross-review.service` to change auth or webhook settings later. Every minute `cross-review-deploy.timer` checks `git ls-remote`, waits for passing GitHub Actions `tests`, runs unit tests in staging, and switches `/opt/cross-review/current`. If `/api/health` fails after restart, the deployer rolls back to the previous verified release automatically.

To auto-push local commits on `main` and keep your SSH deploy host strictly in local `.git/config`:

```sh
git config xreview.deployHost <ssh-host>
./scripts/install-git-hooks.sh
```

## Regenerating Showcase Mockups & Running Tests

Run these commands from a full Git clone of the repository (`docs/assets/`, `scripts/generate_showcase.py`, and `tests/` are omitted from standalone site-installed skill bundles):

```sh
# Regenerate docs/assets/*.svg or verify committed SVGs match the generator
python3 -B scripts/generate_showcase.py
python3 -B scripts/generate_showcase.py --check

# Run the full unit and Node VM dashboard test suite
python3 -W error -B -m unittest discover -s tests -v
```
