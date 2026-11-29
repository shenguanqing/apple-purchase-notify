#!/usr/bin/env bash
# 在笔记本上跑：把当前目录同步到 mini 并（重新）安装服务
# 用法：./sync-to-mini.sh          同步 + 安装/重启
#       ./sync-to-mini.sh --sync   只同步，不装
set -euo pipefail
cd "$(dirname "$0")"

# 本机私密配置（MINI_HOST / LABEL 等）从 .env 读，.env 不进仓库
if [[ -f .env ]]; then
  set -a
  # shellcheck disable=SC1091
  . ./.env
  set +a
fi

MINI="${MINI_HOST:-you@your-mac-mini.local}"
REMOTE="${MINI_DIR:-apple-purchase-notify}"

echo "==> 同步到 $MINI:~/$REMOTE"
rsync -a --delete \
  --exclude .venv --exclude logs --exclude __pycache__ --exclude '*.p8' --exclude '.git' \
  ./ "$MINI:$REMOTE/"

if [[ "${1:-}" == "--sync" ]]; then
  echo "==> 只同步，未安装"
  exit 0
fi

echo "==> 在 mini 上安装 / 重启"
ssh "$MINI" "cd ~/$REMOTE \
  && python3 -V \
  && (grep -q '^TELEGRAM_PROXY=.' .env || echo 'TELEGRAM_PROXY=http://127.0.0.1:7897' >> .env) \
  && chmod +x run.sh install-macos.sh \
  && ./install-macos.sh"
