#!/usr/bin/env bash
set -Eeuo pipefail

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
REPO_DIR="${MIDAS_REPO_DIR:-$(cd "${SCRIPT_DIR}/.." && pwd)}"
REMOTE="${MIDAS_GIT_REMOTE:-origin}"
BRANCH="${MIDAS_GIT_BRANCH:-main}"
LOCK_DIR="${MIDAS_GIT_LOCK_FILE:-${REPO_DIR}/.git/midas-auto-sync.lock}"

if ! mkdir "${LOCK_DIR}" 2>/dev/null; then
  echo "自动同步：已有同步任务正在运行，本次跳过。"
  exit 0
fi
trap 'rmdir "${LOCK_DIR}" 2>/dev/null || true' EXIT

cd "${REPO_DIR}"
if ! git rev-parse --is-inside-work-tree >/dev/null 2>&1; then
  echo "自动同步失败：${REPO_DIR} 不是 Git 仓库。" >&2
  exit 1
fi

# 只同步项目代码与部署文件。运行环境、密钥、日志和数据由 .gitignore 排除。
SYNC_PATHS=(
  .env.example
  .github
  .gitignore
  README.md
  agent
  config/strategy.yaml
  core
  deploy
  main.py
  requirements.txt
  scripts
  tests
)
git add -A -- "${SYNC_PATHS[@]}"

staged_files="$(git diff --cached --name-only)"
if [[ -z "${staged_files}" ]]; then
  echo "自动同步：没有需要提交的代码变更。"
  exit 0
fi

while IFS= read -r path; do
  case "${path}" in
    .env|*/.env|*.pem|*.key|*.p12|*.pfx|id_rsa|id_ed25519|logs/*|data/*|outputs/*)
      git reset -q -- "${path}"
      echo "自动同步已停止：检测到禁止提交的文件 ${path}。" >&2
      exit 1
      ;;
  esac
done <<< "${staged_files}"

if git diff --cached --unified=0 | grep -Eq '^\+[^+].*(-----BEGIN [A-Z ]*PRIVATE KEY-----|gh[pousr]_[A-Za-z0-9_]{20,})'; then
  git reset -q
  echo "自动同步已停止：变更中疑似包含私钥或 GitHub 令牌。" >&2
  exit 1
fi

git commit -m "自动同步：$(date '+%Y-%m-%d %H:%M:%S %Z')"

if ! git pull --rebase "${REMOTE}" "${BRANCH}"; then
  git rebase --abort >/dev/null 2>&1 || true
  echo "自动同步失败：远程分支存在冲突，已保留本地提交，请人工处理。" >&2
  exit 1
fi

git push "${REMOTE}" "${BRANCH}"
echo "自动同步完成：代码已推送到 ${REMOTE}/${BRANCH}。"
