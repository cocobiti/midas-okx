#!/usr/bin/env bash
set -Eeuo pipefail

ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
cd "${ROOT}"

command -v python3 >/dev/null || {
  echo "未找到 python3。请先通过 Homebrew 安装：brew install python@3.12"
  exit 1
}

if [[ ! -d .venv ]]; then
  python3 -m venv .venv
fi
.venv/bin/python -m pip install --upgrade pip
.venv/bin/python -m pip install -r requirements.txt

if [[ ! -f .env ]]; then
  cp .env.example .env
  chmod 600 .env
  echo "已创建 .env。请填写 OKX 模拟盘、Alpaca 和 Telegram/LLM 密钥后再运行。"
else
  chmod 600 .env
fi

.venv/bin/python -m unittest discover -s tests -v
echo "安装完成。前台运行：bash scripts/run_macos.sh"
