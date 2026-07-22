#!/usr/bin/env bash
set -Eeuo pipefail

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
REPO_DIR="$(cd "${SCRIPT_DIR}/.." && pwd)"
LABEL="com.midas.okx.autosync"
AGENT_DIR="${HOME}/Library/LaunchAgents"
PLIST="${AGENT_DIR}/${LABEL}.plist"

if ! git -C "${REPO_DIR}" remote get-url origin >/dev/null 2>&1; then
  echo "未找到 GitHub origin，请先从 GitHub clone 本项目。" >&2
  exit 1
fi

mkdir -p "${AGENT_DIR}" "${REPO_DIR}/logs"
cat >"${PLIST}" <<EOF
<?xml version="1.0" encoding="UTF-8"?>
<!DOCTYPE plist PUBLIC "-//Apple//DTD PLIST 1.0//EN" "http://www.apple.com/DTDs/PropertyList-1.0.dtd">
<plist version="1.0">
<dict>
  <key>Label</key><string>${LABEL}</string>
  <key>ProgramArguments</key>
  <array><string>/bin/bash</string><string>${REPO_DIR}/scripts/auto_sync.sh</string></array>
  <key>WorkingDirectory</key><string>${REPO_DIR}</string>
  <key>StartInterval</key><integer>300</integer>
  <key>RunAtLoad</key><true/>
  <key>StandardOutPath</key><string>${REPO_DIR}/logs/auto-sync.log</string>
  <key>StandardErrorPath</key><string>${REPO_DIR}/logs/auto-sync-error.log</string>
</dict>
</plist>
EOF

launchctl bootout "gui/${UID}" "${PLIST}" >/dev/null 2>&1 || true
launchctl bootstrap "gui/${UID}" "${PLIST}"
echo "已启用 macOS 自动同步：每 5 分钟检查并推送到 origin/main。"
