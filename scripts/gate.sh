#!/usr/bin/env bash
set -euo pipefail

# 分级门禁统一入口：bash .ai-factory/scripts/gate.sh [quick|full] ["白名单路径1 白名单路径2"]
LEVEL="${1:-quick}"
ALLOW_PATHS="${2:-}"

# 门禁级别和白名单传给 verify_commands，项目脚本据此决定跑多大范围
export AIF_GATE_LEVEL="$LEVEL"
export AIF_ALLOW_PATHS="$ALLOW_PATHS"

mkdir -p .ai-factory/runtime/logs
LOG_FILE=".ai-factory/runtime/logs/gate-${LEVEL}.log"
: > "$LOG_FILE"

{
  echo "[GATE] level=$LEVEL time=$(date '+%Y-%m-%d %H:%M:%S')"
  bash .ai-factory/scripts/env-check.sh
  bash .ai-factory/scripts/diff-guard.sh "$ALLOW_PATHS" "$LEVEL"
  python3 .ai-factory/scripts/profile_helper.py verify "$LEVEL"
  if [ "$LEVEL" = "full" ]; then
    bash .ai-factory/scripts/env-reset.sh normal
  fi
  echo "[GATE_PASS]"
} 2>&1 | tee "$LOG_FILE"
