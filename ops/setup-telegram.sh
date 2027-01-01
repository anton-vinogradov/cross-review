#!/usr/bin/env bash
# Configure /etc/cross-review/telegram.conf with root:xreview 0640 permissions.
# When /etc/cross-review/telegram.conf already contains TELEGRAM_TOKEN, the standard
# GitHub auto-deployer installs /usr/local/bin/telegram and normalizes permissions automatically.
set -euo pipefail

[ "$(id -u)" -eq 0 ] || { echo "Run as root (sudo)." >&2; exit 1; }

ETC_DIR="/etc/cross-review"
CONF_FILE="${XREVIEW_TELEGRAM_CONFIG:-$ETC_DIR/telegram.conf}"
SERVICE_NAME="${XREVIEW_SERVICE_NAME:-cross-review.service}"

install -d -o root -g root -m 0750 "$ETC_DIR"
if getent group xreview >/dev/null 2>&1; then
    chown root:xreview "$ETC_DIR"
fi

TOKEN_INPUT="${TELEGRAM_TOKEN:-}"
if [ -z "$TOKEN_INPUT" ]; then
    read -rsp "Enter Telegram bot token (input hidden): " TOKEN_INPUT
    echo >&2
fi
TOKEN_INPUT="${TOKEN_INPUT//[[:space:]]/}"
if ! [[ "$TOKEN_INPUT" =~ ^[0-9]{3,20}:[A-Za-z0-9_-]{8,}$ ]]; then
    echo "Invalid Telegram bot token format." >&2
    exit 1
fi

CHAT_INPUT="${TELEGRAM_CHAT:-}"
if [ -z "$CHAT_INPUT" ] && [ -t 0 ]; then
    read -rp "Optional destination chat/channel ID (leave empty to confirm later via /bind <code> or Web UI): " CHAT_INPUT
fi
CHAT_INPUT="${CHAT_INPUT//[[:space:]]/}"
if [ -n "$CHAT_INPUT" ] && ! [[ "$CHAT_INPUT" =~ ^(@[A-Za-z0-9_]{4,}|-?[0-9]{3,25})$ ]]; then
    echo "Invalid TELEGRAM_CHAT format: '$CHAT_INPUT'." >&2
    exit 1
fi

OWNER_INPUT="${TELEGRAM_OWNER_ID:-}"
if [ -z "$OWNER_INPUT" ] && [ -t 0 ] && [[ "$CHAT_INPUT" =~ ^(@|-).* ]]; then
    read -rp "Optional owner Telegram user ID for phone replies (leave empty to confirm via /bind <code> in DM): " OWNER_INPUT
fi
OWNER_INPUT="${OWNER_INPUT//[[:space:]]/}"
if [ -n "$OWNER_INPUT" ] && ! [[ "$OWNER_INPUT" =~ ^[0-9]{3,25}$ ]]; then
    echo "Invalid TELEGRAM_OWNER_ID format (expected positive numeric user ID): '$OWNER_INPUT'." >&2
    exit 1
fi

umask 0077
TMP_CONF="$(mktemp "$ETC_DIR/.telegram.conf.tmp.XXXXXX")"
trap 'rm -f "$TMP_CONF"' EXIT
{
    echo "# Isolated Telegram bot config for Cross-Review (0640 root:xreview)"
    printf 'TELEGRAM_TOKEN="%s"\n' "$TOKEN_INPUT"
    if [ -n "$CHAT_INPUT" ]; then
        printf 'TELEGRAM_CHAT="%s"\n' "$CHAT_INPUT"
    fi
    if [ -n "$OWNER_INPUT" ]; then
        printf 'TELEGRAM_OWNER_ID="%s"\n' "$OWNER_INPUT"
    fi
} > "$TMP_CONF"

if getent group xreview >/dev/null 2>&1; then
    chown root:xreview "$TMP_CONF"
fi
chmod 0640 "$TMP_CONF"
mv -f "$TMP_CONF" "$CONF_FILE"
trap - EXIT

echo "Saved $CONF_FILE (0640)."
if [ -z "$CHAT_INPUT" ]; then
    echo "No TELEGRAM_CHAT pinned: nothing is published until you confirm the destination chat via /bind <pair_code> or the Web UI banner (confirming the chat starts the live board immediately; confirming owner_user_id enables phone replies)."
elif [[ "$CHAT_INPUT" =~ ^(@|-).* ]] && [ -z "$OWNER_INPUT" ]; then
    echo "Channel/group pinned: live board publication starts immediately; send /bind <pair_code> from the Web UI banner to the bot in private DM to confirm owner_user_id for phone replies."
fi
echo "Note: in trusted LAN mode without --require-auth / --require-read-auth, Web UI access grants /api/telegram/bind confirmation."

if command -v systemctl >/dev/null 2>&1 && systemctl list-unit-files "$SERVICE_NAME" >/dev/null 2>&1; then
    systemctl restart "$SERVICE_NAME" || true
fi
