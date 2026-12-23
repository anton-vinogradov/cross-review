#!/usr/bin/env bash
# Install local post-commit hook for automatic push to origin/main and optional deploy trigger.
set -euo pipefail

REPO_ROOT="$(cd "$(dirname "$0")/.." && pwd)"
COMMON_GIT_DIR="$(git -C "$REPO_ROOT" rev-parse --path-format=absolute --git-common-dir)"
HOOKS_DIR="$COMMON_GIT_DIR/hooks"
mkdir -p "$HOOKS_DIR"

cat > "$HOOKS_DIR/post-commit" <<'HOOK'
#!/usr/bin/env bash
set -euo pipefail

[ "${XREVIEW_SKIP_AUTOPUSH:-0}" != "1" ] || exit 0
branch="$(git symbolic-ref --quiet --short HEAD 2>/dev/null || true)"
[ "$branch" = "main" ] || exit 0
git remote get-url origin >/dev/null 2>&1 || exit 0

echo ">> [autopush] pushing main to origin ..."
if ! git push origin main; then
    echo ">> [autopush] warning: push failed (offline or sandboxed); run 'git push origin main' manually." >&2
    exit 0
fi

deploy_host="$(git config --get xreview.deployHost 2>/dev/null || true)"
if [ -n "$deploy_host" ]; then
    echo ">> [autodeploy] triggering deploy watcher on configured host ..."
    ssh -o BatchMode=yes -o ConnectTimeout=5 "$deploy_host" \
        "sudo systemctl start cross-review-deploy.service" >/dev/null 2>&1 || true
fi
HOOK

chmod 0755 "$HOOKS_DIR/post-commit"
echo "Installed post-commit auto-push hook in $HOOKS_DIR/post-commit"
