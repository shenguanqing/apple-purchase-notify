#!/usr/bin/env bash
# 本机直接跑（不用 Docker）：首次会建 .venv 并装依赖
set -euo pipefail
cd "$(dirname "$0")"

if [[ ! -f .env ]]; then
  echo "缺少 .env，先执行: cp .env.example .env 然后填 token / chat id" >&2
  exit 1
fi

# 读取 .env（macOS 自带 bash 3.2 不支持 source <(...)，这里直接点源）
set -a
# shellcheck disable=SC1091
. ./.env
set +a

if [[ ! -d .venv ]]; then
  # 默认 python3；依赖要装不上（某些版本没预编译 wheel 会现编 Rust）就在 .env 里指定
  # PYTHON_BIN=/usr/local/opt/python@3.12/bin/python3.12
  PY="${PYTHON_BIN:-python3}"
  echo "用 $("$PY" -V 2>&1) 建 .venv" >&2
  "$PY" -m venv .venv
  .venv/bin/pip install -q --upgrade pip
  if [[ -f .constraints.txt ]]; then
    .venv/bin/pip install -q -r requirements.txt -c .constraints.txt
  else
    .venv/bin/pip install -q -r requirements.txt
  fi
fi

exec .venv/bin/uvicorn app:app --host 0.0.0.0 --port "${PORT:-8000}"
