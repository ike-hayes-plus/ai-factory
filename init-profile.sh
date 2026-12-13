#!/usr/bin/env bash
set -euo pipefail

TARGET_DIR="${1:-$(pwd)}"
MODE="${2:-auto}"
STACK="${3:-java}"
FACTORY_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"

cd "$TARGET_DIR"
PROJECT_NAME="$(basename "$TARGET_DIR")"
OUT_FILE=".ai-factory/project-profile.yaml"
HELPER_PY="$FACTORY_DIR/scripts/profile_helper.py"

mkdir -p .ai-factory

if [[ "$MODE" == "auto" ]]; then
  FILE_COUNT=$(find . -maxdepth 3 -not -path '*/.*' -not -name 'CLAUDE.md' -type f | wc -l | tr -d ' ')
  if [[ "$FILE_COUNT" -le 2 ]]; then
    MODE="greenfield"
  else
    MODE="existing"
  fi
fi

# 兼容传入 brownfield 别名
if [[ "$MODE" == "brownfield" ]]; then
  MODE="existing"
fi

if [[ "$MODE" == "greenfield" ]]; then
  TPL="$FACTORY_DIR/templates/profiles/greenfield-${STACK}.yaml"
  [[ ! -f "$TPL" ]] && TPL="$FACTORY_DIR/templates/profiles/greenfield-java.yaml"
  sed "s/{{PROJECT_NAME}}/$PROJECT_NAME/g" "$TPL" > "$OUT_FILE"
  if command -v python3 >/dev/null 2>&1 && [[ -f "$HELPER_PY" ]]; then
    python3 "$HELPER_PY" detect-runtime "$OUT_FILE" || true
  fi
  echo "==> [绿田模式:$STACK] 已套用统一模板并探测本机环境生成: $OUT_FILE"
  exit 0
fi

EXISTING_RULES=()
for f in .cursorrules .github/copilot-instructions.md docs/architecture.md AGENTS.md; do
  [[ -f "$f" ]] && EXISTING_RULES+=("$f")
done
if [[ -f "CLAUDE.md" ]] && ! grep -q "ai-factory" "CLAUDE.md" 2>/dev/null; then
  EXISTING_RULES+=("CLAUDE.md")
fi

# 存量/做一半的项目：无论是否有旧规则文件，只要有 claude CLI 就扫描项目并总结统一画像 + 基线
if command -v claude >/dev/null 2>&1; then
  echo "==> [存量模式:existing] 正在调用 Claude 只读扫描仓库并生成统一画像与基线..."
  RULE_HINT=""
  if [[ ${#EXISTING_RULES[@]} -gt 0 ]]; then
    RULE_HINT="现有规则文件: ${EXISTING_RULES[*]}。"
  fi
  claude --permission-mode acceptEdits --allowedTools "Read,Grep,Glob,Write,Edit,Bash(ls:*),Bash(find:*)" -p "请只读扫描当前仓库（${RULE_HINT}以及 pom.xml、build.gradle、package.json、目录结构、已有测试命令等），完成两件事且禁止反问：
1) 生成或更新 .ai-factory/PROJECT_BASELINE.md（记录目录树、技术栈、核心模块、已有接口/表结构、禁止随意改动的区域、构建与测试方式）；
2) 严格按照 $FACTORY_DIR/project-profile.template.yaml 的 YAML 字段结构写入 .ai-factory/project-profile.yaml（必须保留 project.name/project.mode/repo_layout、tech_stack、runtime、paths、database.testing、git、commands、rules；其中 project.name 设为 \"$PROJECT_NAME\"，project.mode 设为 \"existing\"；真实探测或从构建文件读取到的版本和命令才填入，未知的版本保持 value: null 且 source: \"pending_detection\"，禁止猜测）。"
  if [[ -f "$OUT_FILE" ]] && command -v python3 >/dev/null 2>&1 && [[ -f "$HELPER_PY" ]]; then
    python3 "$HELPER_PY" detect-runtime "$OUT_FILE" || true
  fi
  echo "==> 已完成存量项目分析，生成: $OUT_FILE 与 .ai-factory/PROJECT_BASELINE.md"
else
  sed "s/{{PROJECT_NAME}}/$PROJECT_NAME/g" "$FACTORY_DIR/templates/profiles/brownfield-safe.yaml" > "$OUT_FILE"
  if command -v python3 >/dev/null 2>&1 && [[ -f "$HELPER_PY" ]]; then
    python3 "$HELPER_PY" detect-runtime "$OUT_FILE" || true
  fi
  echo "==> [存量模式-未检测到 claude CLI] 已回退套用统一安全模板: $OUT_FILE"
fi
