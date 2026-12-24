#!/usr/bin/env bash
# Run tests locally on clean main, push verified SHA to GitHub, wait for CI, deploy on server, and verify health.
# Host name is read from XREVIEW_SSH_HOST or local `git config --get xreview.deployHost` (never committed).
set -euo pipefail

HERE="$(cd "$(dirname "$0")" && pwd)"
SSH_HOST="${XREVIEW_SSH_HOST:-$(git -C "$HERE" config --get xreview.deployHost 2>/dev/null || true)}"
if [ -z "$SSH_HOST" ]; then
    echo "ERROR: set XREVIEW_SSH_HOST or 'git config xreview.deployHost <host>' first." >&2
    exit 2
fi

skip_ci=false
for arg in "$@"; do
    case "$arg" in
        --skip-ci) skip_ci=true ;;
        *) echo "usage: $0 [--skip-ci]" >&2; exit 2 ;;
    esac
done

require_clean_main() {
    local branch
    branch="$(git -C "$HERE" symbolic-ref --quiet --short HEAD 2>/dev/null || true)"
    if [ "$branch" != "main" ]; then
        echo "ERROR: deploy.sh requires checked-out branch 'main' (current: ${branch:-detached HEAD})." >&2
        exit 1
    fi
    local changes
    changes="$(git -C "$HERE" status --porcelain=v1 --untracked-files=all)"
    if [ -n "$changes" ]; then
        printf 'ERROR: working tree is not clean:\n%s\n' "$changes" >&2
        exit 1
    fi
}

require_clean_main
HEAD_SHA="$(git -C "$HERE" rev-parse --verify HEAD)"

echo ">> running local test suite on $HEAD_SHA ..."
PYTHONPYCACHEPREFIX=/tmp/xreview-pycache python3 -B -m unittest discover -s "$HERE/tests" -t "$HERE" -q

require_clean_main
AFTER_TEST_SHA="$(git -C "$HERE" rev-parse --verify HEAD)"
if [ "$AFTER_TEST_SHA" != "$HEAD_SHA" ]; then
    echo "ERROR: HEAD changed during test execution ($HEAD_SHA -> $AFTER_TEST_SHA)." >&2
    exit 1
fi

echo ">> pushing verified $HEAD_SHA to origin/main ..."
git -C "$HERE" push origin "${HEAD_SHA}:refs/heads/main"

if [ "$skip_ci" = true ]; then
    echo ">> triggering immediate deploy (--skip-ci) on $SSH_HOST ..."
    ssh -n "$SSH_HOST" "sudo /usr/bin/python3 /opt/cross-review/bin/github_auto_deploy.py --skip-ci-check"
else
    if command -v gh >/dev/null 2>&1; then
        repo_slug="$(cd "$HERE" && gh repo view --json nameWithOwner -q .nameWithOwner 2>/dev/null || true)"
        if [ -n "$repo_slug" ]; then
            echo ">> waiting for GitHub Actions CI check on $HEAD_SHA ($repo_slug) ..."
            for _ in $(seq 1 40); do
                ci_state="$(gh api "repos/$repo_slug/commits/$HEAD_SHA/check-runs" \
                    --jq '[.check_runs[] | select(.name == "tests")] | if length == 0 then "pending" elif all(.status == "completed" and .conclusion == "success") then "success" elif any(.status != "completed") then "pending" else "failed" end' 2>/dev/null || echo pending)"
                if [ "$ci_state" = "success" ]; then
                    break
                elif [ "$ci_state" = "failed" ]; then
                    echo "ERROR: GitHub CI failed for $HEAD_SHA" >&2
                    exit 1
                fi
                sleep 3
            done
        fi
    fi
    echo ">> deploying verified commit $HEAD_SHA on $SSH_HOST ..."
    ssh -n "$SSH_HOST" "sudo /usr/bin/python3 /opt/cross-review/bin/github_auto_deploy.py"
fi

remote_ver="$(ssh -n "$SSH_HOST" 'curl -fsS -m 5 http://127.0.0.1:8765/api/health')"
case "$remote_ver" in
    *"\"version\": \"$HEAD_SHA\""*|*"\"version\":\"$HEAD_SHA\""*)
        echo ">> verified live version on server: $HEAD_SHA"
        ;;
    *)
        echo "ERROR: server health check did not report $HEAD_SHA: $remote_ver" >&2
        exit 1
        ;;
esac
