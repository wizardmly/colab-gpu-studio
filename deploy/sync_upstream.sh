#!/usr/bin/env bash
# 同步上游主仓（TizenryA/colab-gpu-studio）到本 Fork 的 main 分支
# 兼容 GitHub 网页端 "Sync fork" 按钮与本地命令行，不重写远端历史，VPS 直接 git pull 即可升级
set -euo pipefail

UPSTREAM_URL="https://github.com/TizenryA/colab-gpu-studio.git"

if ! git remote get-url upstream >/dev/null 2>&1; then
  git remote add upstream "$UPSTREAM_URL"
fi

echo "==> [1/4] 拉取 origin 与上游 TizenryA/colab-gpu-studio 最新提交..."
git fetch origin --prune
git fetch upstream --prune

echo "==> [2/4] 从 origin/main 快进更新本地 main 分支..."
git checkout main
git merge --ff-only origin/main

echo "==> [3/4] 将上游 upstream/main 合入本地 main 分支..."
git merge --no-edit upstream/main

echo "==> [4/4] 推送更新后的 main 分支到 origin..."
git push origin main

echo "同步完成！在 VPS 上执行 'cd ~/colab-gpu-studio && git pull && sudo bash deploy/setup_vps_2g20g.sh' 即可平滑升级。"
