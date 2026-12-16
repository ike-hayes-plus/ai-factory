#!/usr/bin/env bash
set -euo pipefail

# 门禁入口：bash .ai-factory/scripts/gate.sh <quick|full|daily> ["白名单路径1 白名单路径2"]
# 先查改动范围，再跑画像里的 verify_commands。退出码 10 是环境问题或要全量构建，不该改代码。
# 只由引擎调用，执行者不能自己跑。
LEVEL="${1:-quick}"
ALLOW_PATHS="${2:-}"
RUN=".ai-factory/runtime"

# 项目门禁脚本据此决定跑多大范围
export AIF_GATE_LEVEL="$LEVEL" AIF_ALLOW_PATHS="$ALLOW_PATHS"

mkdir -p "$RUN/logs"
{
  echo "[GATE] level=$LEVEL time=$(date '+%Y-%m-%d %H:%M:%S')"
  bash .ai-factory/scripts/diff-guard.sh "$ALLOW_PATHS"
  python3 .ai-factory/engine/profile_helper.py verify "$LEVEL"
  echo "[GATE_PASS]"
} 2>&1 | tee "$RUN/logs/gate-$LEVEL.log"
