#!/usr/bin/env bash
# Install or update the cross-review systemd service and GitHub auto-deploy timer on Ubuntu/Debian.
# Server-specific settings live strictly in /etc/cross-review/env on the target host.
set -euo pipefail

[ "$(id -u)" -eq 0 ] || { echo "Run this installer as root (sudo)." >&2; exit 1; }

HERE="$(cd "$(dirname "$0")" && pwd)"
APP_ROOT="${XREVIEW_APP_ROOT:-/opt/cross-review}"
DATA_DIR="${XREVIEW_DATA_DIR:-/var/lib/xreview}"
ETC_DIR="/etc/cross-review"
BIND_HOST="${XREVIEW_HOST:-0.0.0.0}"
BIND_PORT="${XREVIEW_PORT:-8765}"
GITHUB_REPO="${XREVIEW_GITHUB_REPO:-anton-vinogradov/cross-review}"
GITHUB_BRANCH="${XREVIEW_GITHUB_BRANCH:-main}"
REQUIRE_AUTH="${XREVIEW_REQUIRE_AUTH:-false}"
REQUIRE_READ_AUTH="${XREVIEW_REQUIRE_READ_AUTH:-false}"
SKIP_CI_BOOTSTRAP="${XREVIEW_SKIP_CI_BOOTSTRAP:-false}"
NOTIFY_WEBHOOK_URL="${XREVIEW_NOTIFY_WEBHOOK_URL:-}"
NOTIFY_WEBHOOK_TIMEOUT="${XREVIEW_NOTIFY_WEBHOOK_TIMEOUT:-}"
NOTIFY_WEBHOOK_MAX_ATTEMPTS="${XREVIEW_NOTIFY_WEBHOOK_MAX_ATTEMPTS:-}"
PUBLIC_BASE_URL="${XREVIEW_PUBLIC_BASE_URL:-}"

append_quoted_env_kv() {
    local file_path="$1"
    local key="$2"
    local raw_val="$3"
    local escaped="$raw_val"
    escaped="${escaped//\\/\\\\}"
    escaped="${escaped//\"/\\\"}"
    escaped="${escaped//\$/\\\$}"
    escaped="${escaped//\`/\\\`}"
    printf '%s="%s"\n' "$key" "$escaped" >> "$file_path"
}

if ! id -u xreview >/dev/null 2>&1; then
    useradd --system --home-dir "$DATA_DIR" --no-create-home --shell /usr/sbin/nologin xreview
fi

install -d -o root -g root -m 0755 "$APP_ROOT" "$APP_ROOT/bin" "$APP_ROOT/releases"
install -d -o xreview -g xreview -m 0700 "$DATA_DIR"
install -d -o root -g xreview -m 0750 "$ETC_DIR"

if [ ! -f "$ETC_DIR/admin.token" ]; then
    python3 -c 'import secrets; print(secrets.token_hex(24))' > "$ETC_DIR/admin.token"
fi
chown root:xreview "$ETC_DIR/admin.token"
chmod 0640 "$ETC_DIR/admin.token"

if [ ! -f "$ETC_DIR/env" ]; then
    cat > "$ETC_DIR/env" <<EOF
XREVIEW_APP_ROOT=$APP_ROOT
XREVIEW_DB=$DATA_DIR/xreview.db
XREVIEW_HOST=$BIND_HOST
XREVIEW_PORT=$BIND_PORT
XREVIEW_ADMIN_TOKEN_FILE=$ETC_DIR/admin.token
XREVIEW_REQUIRE_AUTH=$REQUIRE_AUTH
XREVIEW_REQUIRE_READ_AUTH=$REQUIRE_READ_AUTH
XREVIEW_GITHUB_REPO=$GITHUB_REPO
XREVIEW_GITHUB_BRANCH=$GITHUB_BRANCH
XREVIEW_HEALTH_URL=http://127.0.0.1:$BIND_PORT/api/health
EOF
    if [ -n "$NOTIFY_WEBHOOK_URL" ]; then
        append_quoted_env_kv "$ETC_DIR/env" "XREVIEW_NOTIFY_WEBHOOK_URL" "$NOTIFY_WEBHOOK_URL"
    fi
    if [ -n "$NOTIFY_WEBHOOK_TIMEOUT" ]; then
        append_quoted_env_kv "$ETC_DIR/env" "XREVIEW_NOTIFY_WEBHOOK_TIMEOUT" "$NOTIFY_WEBHOOK_TIMEOUT"
    fi
    if [ -n "$NOTIFY_WEBHOOK_MAX_ATTEMPTS" ]; then
        append_quoted_env_kv "$ETC_DIR/env" "XREVIEW_NOTIFY_WEBHOOK_MAX_ATTEMPTS" "$NOTIFY_WEBHOOK_MAX_ATTEMPTS"
    fi
    if [ -n "$PUBLIC_BASE_URL" ]; then
        append_quoted_env_kv "$ETC_DIR/env" "XREVIEW_PUBLIC_BASE_URL" "$PUBLIC_BASE_URL"
    fi
elif grep -q '^XREVIEW_APP_ROOT=' "$ETC_DIR/env"; then
    sed -i "s|^XREVIEW_APP_ROOT=.*|XREVIEW_APP_ROOT=$APP_ROOT|" "$ETC_DIR/env"
else
    printf 'XREVIEW_APP_ROOT=%s\n' "$APP_ROOT" >> "$ETC_DIR/env"
fi
chown root:xreview "$ETC_DIR/env"
chmod 0640 "$ETC_DIR/env"

if [ -f "$ETC_DIR/telegram.conf" ] && [ ! -L "$ETC_DIR/telegram.conf" ]; then
    chown root:xreview "$ETC_DIR/telegram.conf"
    chmod 0640 "$ETC_DIR/telegram.conf"
fi

install -o root -g root -m 0755 "$HERE/github_auto_deploy.py" "$APP_ROOT/bin/github_auto_deploy.py"

cat > /etc/systemd/system/cross-review.service <<EOF
[Unit]
Description=Cross-review coordination HTTP service and status dashboard
After=network-online.target
Wants=network-online.target

[Service]
Type=simple
User=xreview
Group=xreview
WorkingDirectory=$APP_ROOT/current
EnvironmentFile=$ETC_DIR/env
ExecStart=/usr/bin/python3 -m xreview.server
Restart=always
RestartSec=3
NoNewPrivileges=yes
ProtectHome=yes
ProtectSystem=strict
PrivateTmp=yes
ReadWritePaths=$DATA_DIR

[Install]
WantedBy=multi-user.target
EOF

cat > /etc/systemd/system/cross-review-deploy.service <<EOF
[Unit]
Description=Check GitHub and deploy latest verified cross-review commit
After=network-online.target
Wants=network-online.target

[Service]
Type=oneshot
EnvironmentFile=$ETC_DIR/env
ExecStart=/usr/bin/python3 $APP_ROOT/bin/github_auto_deploy.py --app-root $APP_ROOT
TimeoutStartSec=5min
EOF

cat > /etc/systemd/system/cross-review-deploy.timer <<EOF
[Unit]
Description=Periodic GitHub auto-deploy check for cross-review

[Timer]
OnBootSec=30s
OnUnitInactiveSec=60s

[Install]
WantedBy=timers.target
EOF

systemctl daemon-reload
systemctl enable cross-review.service

deploy_flags=()
if [ "$SKIP_CI_BOOTSTRAP" = "true" ]; then
    deploy_flags+=(--skip-ci-check)
fi
(
    set -a
    # shellcheck disable=SC1090,SC1091
    . "$ETC_DIR/env"
    set +a
    exec /usr/bin/python3 "$APP_ROOT/bin/github_auto_deploy.py" --app-root "$APP_ROOT" "${deploy_flags[@]}"
)
systemctl enable --now cross-review-deploy.timer
