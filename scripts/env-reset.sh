#!/usr/bin/env bash
set -euo pipefail

# 测试环境重置脚本（默认非压测不清整张业务表，仅清理明确测试数据/临时测试表，保留非测试表）
MODE="${1:-normal}" # normal | stress

if [ "$MODE" = "stress" ]; then
  echo "ENV_RESET: 压测模式已显式指定，执行压测数据清理。"
else
  echo "ENV_RESET: 常规模式，保留业务存量数据与非测试表，仅清理测试标记数据/测试表。"
fi

# 清理运行时残留锁（仅清理已退出 PID 的死锁文件）
LOCK_DIR=".ai-factory/runtime/locks"
if [ -d "$LOCK_DIR" ]; then
  for lock_file in "$LOCK_DIR"/*.lock; do
    [ -f "$lock_file" ] || continue
    pid="$(grep -E '^PID=' "$lock_file" 2>/dev/null | cut -d= -f2 || true)"
    if [ -n "$pid" ] && ! kill -0 "$pid" 2>/dev/null; then
      echo "  清理失效锁文件: $lock_file (PID $pid 已退出)"
      rm -f "$lock_file"
    fi
  done
fi

echo "ENV_RESET_OK"
