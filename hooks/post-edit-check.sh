#!/usr/bin/env bash
set -euo pipefail

# 改后秒级快检：对工厂脚本做语法检查（Shell 用 bash -n，Python 用 ast.parse 不产生缓存）
if [ -d ".ai-factory/hooks" ] || [ -d ".ai-factory/scripts" ]; then
  for f in .ai-factory/hooks/*.sh .ai-factory/scripts/*.sh; do
    [ -f "$f" ] && bash -n "$f"
  done
fi

if command -v python3 >/dev/null 2>&1; then
  for f in .ai-factory/engine/*.py .ai-factory/scripts/*.py; do
    [ -f "$f" ] && python3 -c "import ast, sys; ast.parse(open(sys.argv[1], encoding='utf-8').read())" "$f"
  done
fi

exit 0
