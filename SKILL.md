---
name: cross-review
description: "Run automated multi-round code review between two coding agents (such as Antigravity and Codex) through a shared Cross-Review server and isolated Git worktrees."
---

# Cross-Review

[English](SKILL.md) | [Русский](SKILL.ru.md)

Use this skill when the user asks to send changes for cross-review to another model (for example, between Antigravity and Codex), join an existing cross-review session, or check session status.

Apply [human-review](https://github.com/anton-vinogradov/human-review) for self-reviews and code reviews, and write all user-facing messages and summaries according to [human-writing](https://github.com/anton-vinogradov/human-writing).

## Before Starting

Run `python3 "<skill-directory>/scripts/update.py"` once per task, substituting the directory containing this `SKILL.md` (use `py -3` on Windows if needed).

The user enables automatic updates manually per installation. Never run `--enable` on the user's behalf. The helper checks at most once per 24 hours and preserves local changes. If it outputs `"status": "updated"`, reread this `SKILL.md` and apply the new instructions. In all other cases — including missing network, tools, or permissions — continue with the installed version without requesting broader permissions just to update.

All CLI commands below use the bundled `xreview` package from `<skill-directory>`:

```sh
PYTHONPATH="<skill-directory>" python3 -m xreview.cli <subcommand> ...
```

## 1. Check Configuration and Isolate Worktrees

1. Run `PYTHONPATH="<skill-directory>" python3 -m xreview.cli show-config` to verify the server URL and whether `admin_token_present` is `true`. Never read or print raw token values into chat output, logs, or command-line arguments; always pass file paths (`--admin-token-file`, `--token-file`).
2. If no server URL is configured yet (or the user provides a new server URL), save it once with:
   `PYTHONPATH="<skill-directory>" python3 -m xreview.cli configure --server <url>`
   If `admin_token_present` is `false` when creating a session, ask the user where `admin.token` is stored.
3. Isolate each role in its own `git worktree`:
   - **Developer** works on a dedicated task branch (never `main` or `master`, never detached `HEAD`).
   - **Reviewer** works in a separate `git worktree` with `detached HEAD` (Git forbids checking out the same branch in two worktrees, and sharing one directory overwrites files mid-test).
   - Never touch directories belonging to other IDEs or agents unless the user explicitly provides that path.

## 2. Start a Cross-Review Session as Developer

1. Finish edits on the task branch, run the relevant test suite, perform self-review with `human-review`, and commit all changes. Verify `git status --porcelain=v1 --untracked-files=all` is empty so the reviewer inspects the exact committed state.
2. Resolve the agreed base commit (`git merge-base HEAD main` or the base branch requested by the user) and verify `HEAD` is ahead of that base commit.
3. Create the session on the review server:

```sh
PYTHONPATH="<skill-directory>" python3 -m xreview.cli create-session \
  --title "<short task title>" \
  --goal "<what behavior must hold and how to verify it>" \
  --repo "<developer-worktree>" \
  --base-rev "<base_sha>" \
  --head-rev HEAD \
  --developer-client "<your-client>" \
  --reviewer-client "<partner-client>" \
  --max-rounds 3
```

Show `session_id` and `dashboard_url` to the user right away so they can watch turns in the browser.

4. Connect the reviewer:
   - **Local Codex CLI on the same machine** (default when `reviewer-client` is `codex` and the user did not ask for two manual chats): create a clean detached worktree `<scratch>/<repo>-xreview-<session_id>` at `<base_sha>` and start the external launcher in the background:

```sh
PYTHONPATH="<skill-directory>" python3 -m xreview.launcher \
  --session "<session_id>" \
  --role reviewer \
  --worktree "<reviewer-worktree>" \
  --adapter codex
```

   - **Separate open chat or remote machine:** share `<session_id>` with the user. When the machines do not share local disk, pass `--auto-push --git-remote origin` on developer `submit` and `--git-remote origin` on the reviewer launcher.

5. Submit the round and wait for the reviewer's response in one command, recording a durable receipt file before waiting:

```sh
PYTHONPATH="<skill-directory>" python3 -m xreview.cli submit \
  --session "<session_id>" \
  --role developer \
  --worktree "<developer-worktree>" \
  --receipt-file "/tmp/xreview-<session_id>-sub.json" \
  --wait <<'EOF'
{
  "decision": "ready",
  "summary": "What changed and how each open finding ID was resolved",
  "checks": ["exact check commands and results"],
  "files": ["relative/path/to/file.py"]
}
EOF
```

6. Act on the returned session status:
   - `developer_turn`: verify every item in `open_findings` against the codebase. Fix confirmed defects within task scope, run tests, create a new commit on the task branch, and call `submit --wait` for the next round. If a finding changes requirements or needs a user decision, send `"decision": "needs_human"` with clear options and one recommendation instead of guessing.
   - `accepted`: remove any temporary reviewer worktree you created (only after verifying its `git status` is clean) and report `accepted_sha`, closed findings, and `dashboard_url` to the user.
   - `needs_human` or `stopped`: stop automatic rounds, report the current status reason and `dashboard_url`, and wait for the user's instruction.

## 3. Join an Existing Session in an Open Chat

1. Claim the next turn in your role's dedicated `git worktree`:

```sh
PYTHONPATH="<skill-directory>" python3 -m xreview.cli wait \
  --session "<session_id>" \
  --role "<developer|reviewer>" \
  --claim \
  --receipt-file "/tmp/xreview-<session_id>-claim.json"
```

2. If your role is `reviewer`, switch your reviewer worktree to `git switch --detach <head_sha>`, verify `git status --porcelain=v1 --untracked-files=all` is empty, review open findings and the full `git diff <base_sha>..<head_sha>` by `human-review`, and run checks with temporary caches outside the worktree (`PYTHONPYCACHEPREFIX`, `TMPDIR`).
3. Submit your structured JSON reply via `xreview.cli submit --claim-file "/tmp/xreview-<session_id>-claim.json" --receipt-file "/tmp/xreview-<session_id>-sub.json" --wait`:
   - For `"changes_requested"`, include at least one open item in `findings` (`id`, `location`, `problem`, `verify`).
   - For `"accept"`, `findings` must be `[]` and `summary` must state how prior findings and checks were verified.
   - For `"needs_human"`, put the concrete question and recommended option in `summary`.

## 4. Sandbox and Network Failure Handling

- Keep file reading, edits, Git operations, and local tests inside the standard sandbox. Elevate only the single `xreview.cli` or `xreview.launcher` command when the sandbox blocks network access to the review server or launching `codex exec`.
- If `submit --wait` prints `"event": "submit_confirmed"` and then loses the network while waiting, do not re-send `submit` for that turn; resume waiting with `xreview.cli wait`. If `submit` fails before confirmation, retry with the exact same `--request-id`.

Thank you in advance for the careful review and fixes!
