#!/usr/bin/env bash
# macOS 常驻安装（推荐装在常开的 Mac mini 上）：开机自启 + 崩溃自动拉起
# 用法：./install-macos.sh            安装/更新
#       ./install-macos.sh uninstall  卸载
set -euo pipefail
cd "$(dirname "$0")"

# 本机私密配置（MINI_HOST / LABEL 等）从 .env 读，.env 不进仓库
if [[ -f .env ]]; then
  set -a
  # shellcheck disable=SC1091
  . ./.env
  set +a
fi
DIR="$(pwd)"
LABEL="${LABEL:-com.example.apple-notify}"
PLIST="$HOME/Library/LaunchAgents/$LABEL.plist"
PORT="${PORT:-8000}"

if [[ "${1:-}" == "uninstall" ]]; then
  launchctl bootout "gui/$(id -u)/$LABEL" 2>/dev/null || true
  launchctl unload -w "$PLIST" 2>/dev/null || true
  rm -f "$PLIST"
  echo "已卸载 $LABEL"
  exit 0
fi

[[ -f .env ]] || { echo "缺少 .env：先 cp .env.example .env 并填好 token / chat id" >&2; exit 1; }
chmod +x run.sh
mkdir -p logs

cat > "$PLIST" <<EOF
<?xml version="1.0" encoding="UTF-8"?>
<!DOCTYPE plist PUBLIC "-//Apple//DTD PLIST 1.0//EN" "http://www.apple.com/DTDs/PropertyList-1.0.dtd">
<plist version="1.0">
<dict>
  <key>Label</key><string>$LABEL</string>
  <key>ProgramArguments</key>
  <array>
    <string>/bin/bash</string>
    <string>$DIR/run.sh</string>
  </array>
  <key>WorkingDirectory</key><string>$DIR</string>
  <key>EnvironmentVariables</key>
  <dict>
    <key>PATH</key><string>/opt/homebrew/bin:/usr/local/bin:/usr/bin:/bin:/usr/sbin:/sbin</string>
  </dict>
  <key>RunAtLoad</key><true/>
  <key>KeepAlive</key><true/>
  <key>ThrottleInterval</key><integer>10</integer>
  <key>StandardOutPath</key><string>$DIR/logs/out.log</string>
  <key>StandardErrorPath</key><string>$DIR/logs/err.log</string>
</dict>
</plist>
EOF

plutil -lint "$PLIST"
launchctl bootout "gui/$(id -u)/$LABEL" 2>/dev/null || true
# SSH 进来时图形域可能还没就绪，bootstrap 可能失败，退回老式 load
if ! launchctl bootstrap "gui/$(id -u)/$LABEL" "$PLIST" 2>/dev/null; then
  echo "（bootstrap 失败，改用 launchctl load）"
  launchctl unload -w "$PLIST" 2>/dev/null || true
  launchctl load -w "$PLIST"
fi

echo "（首次启动要建 venv 装依赖，可能要 1 分钟）"
for i in $(seq 1 120); do
  if curl -sS -m 2 "http://127.0.0.1:$PORT/health" >/dev/null 2>&1; then
    break
  fi
  sleep 1
done

echo "—— 状态 ——"
launchctl print "gui/$(id -u)/$LABEL" 2>/dev/null | grep -E "state =|pid =|last exit" || echo "（launchctl 看不到，试 logs/err.log）"
echo "—— 健康检查 ——"
if curl -sS -m 5 "http://127.0.0.1:$PORT/health"; then
  echo
  echo "✅ 起来了，日志：$DIR/logs/out.log"
else
  echo
  echo "❌ 没起来，最后 20 行 err.log："
  tail -20 logs/err.log 2>/dev/null || echo "（没有 err.log）"
  exit 1
fi
