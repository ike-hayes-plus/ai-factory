#!/usr/bin/env bash
set -euo pipefail

# 工厂唯一主控入口：
# 用法 1: bash ~/code/ai-factory/run-factory.sh [目标项目目录] [--once]
# 用法 2: bash .ai-factory/scripts/run-factory.sh [--once]
if [ $# -ge 1 ] && [ -d "$1" ]; then
  TARGET_DIR="$1"
  shift
else
  TARGET_DIR="$(pwd)"
fi
cd "$TARGET_DIR"

LOCK_DIR=".ai-factory/runtime/locks"
LOCK_FILE="$LOCK_DIR/factory.lock"
mkdir -p "$LOCK_DIR" ".ai-factory/runtime/logs"

# 清理已退出 PID 的死锁
if [ -f "$LOCK_FILE" ]; then
  OLD_PID="$(grep -E '^PID=' "$LOCK_FILE" 2>/dev/null | cut -d= -f2 || true)"
  if [ -n "$OLD_PID" ] && kill -0 "$OLD_PID" 2>/dev/null; then
    echo "错误: 已有工厂主控进程运行中 (PID=$OLD_PID)，退出以防并发冲突。" >&2
    exit 1
  else
    rm -f "$LOCK_FILE"
  fi
fi

{
  echo "PID=$$"
  echo "STARTED_AT=$(date '+%Y-%m-%d %H:%M:%S')"
} > "$LOCK_FILE"

cleanup() {
  rm -f "$LOCK_FILE"
}
trap cleanup EXIT INT TERM

python3 .ai-factory/engine/factory.py "$@"
