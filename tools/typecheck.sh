#!/usr/bin/env bash
# 前端类型检查：只读，不产出任何文件。
#
#   tools/typecheck.sh
#
# web/ 是裸 JS，没有构建步骤——`// @ts-check` + JSDoc 让它有类型，但产物仍然是原文件。
# tsc 从 npx 缓存里跑（不进仓库、不进镜像、不进容器）。想锁版本改 FG_TSC_VERSION。
set -euo pipefail
cd "$(dirname "$0")/.."
exec npx --yes -p "${FG_TSC_VERSION:-typescript@5}" tsc -p jsconfig.json
