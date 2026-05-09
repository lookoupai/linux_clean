#!/usr/bin/env bash
set -Eeuo pipefail

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
SCHEDULE="${1:-30 3 * * *}"
CRON_FILE="/etc/cron.d/linux-clean"

if [[ "$(id -u)" -ne 0 ]]; then
  echo "请使用 root 执行安装定时任务" >&2
  exit 1
fi

chmod +x "${SCRIPT_DIR}/linux-clean.sh"
cat > "$CRON_FILE" <<EOF_CRON
SHELL=/bin/bash
PATH=/usr/local/sbin:/usr/local/bin:/usr/sbin:/usr/bin:/sbin:/bin
${SCHEDULE} root "${SCRIPT_DIR}/linux-clean.sh"
EOF_CRON
chmod 0644 "$CRON_FILE"
echo "已安装 cron: $CRON_FILE"
echo "计划: $SCHEDULE root ${SCRIPT_DIR}/linux-clean.sh"
