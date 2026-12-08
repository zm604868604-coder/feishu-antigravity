#!/usr/bin/env bash
set -euo pipefail

LABEL="com.antigravity.feishu-bridge"
SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
PLIST_DIR="${HOME}/Library/LaunchAgents"
PLIST_PATH="${PLIST_DIR}/${LABEL}.plist"
LOG_DIR="${HOME}/Library/Logs/feishu-antigravity-bridge"
PREVENT_SLEEP="${PREVENT_SLEEP:-1}"
DRY_RUN=0

for arg in "$@"; do
  case "${arg}" in
    --dry-run)
      DRY_RUN=1
      ;;
    -h|--help)
      cat <<USAGE
用法: $0 [--dry-run]
环境变量:
  PREVENT_SLEEP=1   默认开启防休眠 (caffeinate -is，允许显示器熄屏)；设为 0 则关闭
  PYTHON_BIN=...    指定 python3 路径
USAGE
      exit 0
      ;;
    *)
      echo "Error: 未知参数: ${arg}" >&2
      exit 1
      ;;
  esac
done

if [[ "${DRY_RUN}" -eq 0 ]]; then
  if [[ "$(uname -s)" != "Darwin" ]]; then
    echo "Error: 此脚本仅适用于 macOS (launchd)。Linux 可直接使用 systemd 或后台运行 python3 bridge.py listen。" >&2
    exit 1
  fi

  if [[ ! -f "${SCRIPT_DIR}/.env" ]]; then
    echo "Error: 未找到 ${SCRIPT_DIR}/.env，请先复制 .env.example 为 .env 并填入 FEISHU_APP_ID / FEISHU_APP_SECRET。" >&2
    exit 1
  fi
fi

PYTHON_BIN="${PYTHON_BIN:-$(command -v python3 || true)}"
if [[ -z "${PYTHON_BIN}" ]]; then
  echo "Error: 未找到 python3，请先安装 Python 3.10+。" >&2
  exit 1
fi

CAFFEINATE_ARGS=""
EXTRA_ENV_XML=""
if [[ "${PREVENT_SLEEP}" == "1" ]]; then
  CAFFEINATE_ARGS="    <string>/usr/bin/caffeinate</string>
    <string>-is</string>
"
  EXTRA_ENV_XML="    <key>BRIDGE_CAFFEINATED</key>
    <string>1</string>
"
fi

PLIST_CONTENT=$(cat <<EOF
<?xml version="1.0" encoding="UTF-8"?>
<!DOCTYPE plist PUBLIC "-//Apple//DTD PLIST 1.0//EN" "http://www.apple.com/DTDs/PropertyList-1.0.dtd">
<plist version="1.0">
<dict>
  <key>Label</key>
  <string>${LABEL}</string>
  <key>ProgramArguments</key>
  <array>
${CAFFEINATE_ARGS}    <string>${PYTHON_BIN}</string>
    <string>-u</string>
    <string>${SCRIPT_DIR}/bridge.py</string>
    <string>listen</string>
    <string>--work-dir</string>
    <string>${SCRIPT_DIR}</string>
  </array>
  <key>WorkingDirectory</key>
  <string>${SCRIPT_DIR}</string>
  <key>EnvironmentVariables</key>
  <dict>
${EXTRA_ENV_XML}    <key>PATH</key>
    <string>${HOME}/.local/bin:/opt/homebrew/bin:/usr/local/bin:/usr/bin:/bin:/usr/sbin:/sbin</string>
  </dict>
  <key>RunAtLoad</key>
  <true/>
  <key>KeepAlive</key>
  <true/>
  <key>StandardOutPath</key>
  <string>${LOG_DIR}/bridge.stdout.log</string>
  <key>StandardErrorPath</key>
  <string>${LOG_DIR}/bridge.stderr.log</string>
</dict>
</plist>
EOF
)

if [[ "${DRY_RUN}" -eq 1 ]]; then
  printf '%s\n' "${PLIST_CONTENT}"
  exit 0
fi

mkdir -p "${PLIST_DIR}" "${LOG_DIR}"
printf '%s\n' "${PLIST_CONTENT}" > "${PLIST_PATH}"

launchctl unload "${PLIST_PATH}" >/dev/null 2>&1 || true
launchctl load -w "${PLIST_PATH}"

echo "✅ 已安装并启动 macOS LaunchAgent 服务: ${LABEL}"
if [[ "${PREVENT_SLEEP}" == "1" ]]; then
  echo "☕ 已启用防休眠 (caffeinate -is：阻止系统休眠，允许显示器正常熄屏锁屏)"
fi
echo "   Plist: ${PLIST_PATH}"
echo "   Stdout: ${LOG_DIR}/bridge.stdout.log"
echo "   Stderr: ${LOG_DIR}/bridge.stderr.log"
echo ""
echo "常用管理命令："
echo "  查看状态: launchctl list | grep ${LABEL}"
echo "  验证防休眠: pmset -g assertions | grep -i caffeinate"
echo "  停止服务: launchctl unload ${PLIST_PATH}"
echo "  重启服务: launchctl unload ${PLIST_PATH} && launchctl load -w ${PLIST_PATH}"
