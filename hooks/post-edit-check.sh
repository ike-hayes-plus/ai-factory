#!/usr/bin/env bash
set -euo pipefail

# 改后秒级快检：若修改了 shell 脚本则做语法检查
if [ -d ".ai-factory/hooks" ]; then
  for f in .ai-factory/hooks/*.sh .ai-factory/scripts/*.sh; do
    [ -f "$f" ] && bash -n "$f"
  done
fi

exit 0
