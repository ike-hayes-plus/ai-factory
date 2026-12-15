#!/usr/bin/env bash
set -euo pipefail

# 门禁入口：bash .ai-factory/scripts/gate.sh <quick|full> ["白名单路径1 白名单路径2"]
# 先查改动范围，再跑画像里的 verify_commands。退出码 10 是环境问题或要全量构建，不该改代码。
# gate.sh state ["白名单"]：打印当前改动的指纹，引擎据此判断同一份代码是否已通过。
LEVEL="${1:-quick}"
ALLOW_PATHS="${2:-}"
RUN=".ai-factory/runtime"

# 已跟踪文件相对 HEAD 的差异 + 未跟踪文件内容 + 白名单
work_state() {
  {
    git rev-parse HEAD
    git diff HEAD --binary -- . ":(exclude)$RUN" ':(exclude).ai-factory/state'
    git ls-files --others --exclude-standard -z -- . ":(exclude)$RUN" ':(exclude).ai-factory/state' | xargs -0 shasum 2>/dev/null || true
    printf '%s' "$ALLOW_PATHS"
  } | shasum | cut -d' ' -f1
}

if [ "$LEVEL" = "state" ]; then
  work_state
  exit 0
fi

# 项目门禁脚本据此决定跑多大范围
export AIF_GATE_LEVEL="$LEVEL" AIF_ALLOW_PATHS="$ALLOW_PATHS"

mkdir -p "$RUN/logs"
rm -f "$RUN/gate-$LEVEL.pass"
{
  echo "[GATE] level=$LEVEL time=$(date '+%Y-%m-%d %H:%M:%S')"
  bash .ai-factory/scripts/diff-guard.sh "$ALLOW_PATHS"
  python3 .ai-factory/engine/profile_helper.py verify "$LEVEL"
  echo "[GATE_PASS]"
} 2>&1 | tee "$RUN/logs/gate-$LEVEL.log"
work_state > "$RUN/gate-$LEVEL.pass"
