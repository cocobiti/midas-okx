#!/usr/bin/env bash
set -Eeuo pipefail

ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
cd "${ROOT}"
[[ -x .venv/bin/python ]] || {
  echo "请先运行：bash scripts/setup_macos.sh"
  exit 1
}
[[ -f .env ]] || {
  echo "缺少 .env，请先运行安装脚本并填写模拟盘密钥。"
  exit 1
}
exec .venv/bin/python main.py
