#!/usr/bin/env bash
set -euo pipefail

# 分级门禁统一入口：bash .ai-factory/scripts/gate.sh [quick|full] ["白名单路径1 白名单路径2"]
# bash .ai-factory/scripts/gate.sh state ["白名单"]：打印当前工作区改动的指纹（引擎据此判断同一份代码是否已通过门禁）
LEVEL="${1:-quick}"
ALLOW_PATHS="${2:-}"

# 工作区改动指纹：已跟踪文件相对 HEAD 的差异 + 未跟踪文件内容 + 白名单；运行目录和状态目录不计入
work_state() {
  {
    git rev-parse HEAD 2>/dev/null || true
    git -c core.quotepath=false diff HEAD --binary -- . ':(exclude).ai-factory/runtime' ':(exclude).ai-factory/state' 2>/dev/null || true
    git -c core.quotepath=false ls-files --others --exclude-standard -z -- . ':(exclude).ai-factory/runtime' ':(exclude).ai-factory/state' 2>/dev/null \
      | xargs -0 shasum 2>/dev/null || true
    printf '%s' "$ALLOW_PATHS"
  } | shasum | cut -d' ' -f1
}

if [ "$LEVEL" = "state" ]; then
  work_state
  exit 0
fi

# 门禁级别和白名单传给 verify_commands，项目脚本据此决定跑多大范围
export AIF_GATE_LEVEL="$LEVEL"
export AIF_ALLOW_PATHS="$ALLOW_PATHS"

mkdir -p .ai-factory/runtime/logs
rm -f ".ai-factory/runtime/gate-${LEVEL}.pass"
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

# 通过后记下指纹：引擎看到同一份代码已经过了同级门禁，就不再重复构建
mkdir -p .ai-factory/runtime
work_state > ".ai-factory/runtime/gate-${LEVEL}.pass"
