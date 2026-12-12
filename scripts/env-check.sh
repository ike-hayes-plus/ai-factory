#!/usr/bin/env bash
set -euo pipefail

# 环境探活脚本（独立退出码，失败不触发业务代码重修）
MISSING=0

for bin in git python3; do
  if ! command -v "$bin" >/dev/null 2>&1; then
    echo "ENV_CHECK_FAIL: 缺少基础命令 $bin" >&2
    MISSING=1
  fi
done

if [ ! -f ".ai-factory/project-profile.yaml" ]; then
  echo "ENV_CHECK_FAIL: 缺少 .ai-factory/project-profile.yaml" >&2
  MISSING=1
fi

if [ "$MISSING" -ne 0 ]; then
  exit 10
fi

echo "ENV_CHECK_OK"
exit 0
