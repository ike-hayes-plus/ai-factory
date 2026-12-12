#!/usr/bin/env bash
set -euo pipefail

TARGET_DIR="${1:-$(pwd)}"
MODE="${2:-auto}"
STACK="${3:-java}"
FACTORY_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"

cd "$TARGET_DIR"
PROJECT_NAME="$(basename "$TARGET_DIR")"
OUT_FILE=".ai-factory/project-profile.yaml"

mkdir -p .ai-factory

if [[ "$MODE" == "auto" ]]; then
  FILE_COUNT=$(find . -maxdepth 3 -not -path '*/.*' -not -name 'CLAUDE.md' -type f | wc -l | tr -d ' ')
  if [[ "$FILE_COUNT" -le 2 ]]; then
    MODE="greenfield"
  else
    MODE="brownfield"
  fi
fi

if [[ "$MODE" == "greenfield" ]]; then
  TPL="$FACTORY_DIR/templates/profiles/greenfield-${STACK}.yaml"
  [[ ! -f "$TPL" ]] && TPL="$FACTORY_DIR/templates/profiles/greenfield-java.yaml"
  sed "s/{{PROJECT_NAME}}/$PROJECT_NAME/g" "$TPL" > "$OUT_FILE"
  echo "==> [绿田模式:$STACK] 已套用模板生成: $OUT_FILE"
  exit 0
fi

EXISTING_RULES=()
for f in .cursorrules .github/copilot-instructions.md docs/architecture.md AGENTS.md; do
  [[ -f "$f" ]] && EXISTING_RULES+=("$f")
done
if [[ -f "CLAUDE.md" ]] && ! grep -q "ai-factory" "CLAUDE.md" 2>/dev/null; then
  EXISTING_RULES+=("CLAUDE.md")
fi

if [[ ${#EXISTING_RULES[@]} -eq 0 ]]; then
  sed "s/{{PROJECT_NAME}}/$PROJECT_NAME/g" "$FACTORY_DIR/templates/profiles/brownfield-safe.yaml" > "$OUT_FILE"
  echo "==> [存量模式-无现有规则] 已直接套用安全模板生成: $OUT_FILE"
else
  echo "==> [存量模式-发现现有规则: ${EXISTING_RULES[*]}]"
  if command -v claude >/dev/null 2>&1; then
    claude -p --dangerously-skip-permissions "请读取当前仓库中的现有规则与构建文件（${EXISTING_RULES[*]}、pom.xml、package.json、pyproject.toml 等），提取技术栈、目录红线、编码规范与测试命令，结合'最小改动、禁止顺手重构、严格白名单'原则，直接覆盖写入 .ai-factory/project-profile.yaml（YAML 格式，包含 project_name、stage: brownfield、tech_stack、rules、verify_commands、protected_branches）。禁止反问，直接落盘。"
    echo "==> 已基于现有规则提取并优化生成: $OUT_FILE"
  else
    sed "s/{{PROJECT_NAME}}/$PROJECT_NAME/g" "$FACTORY_DIR/templates/profiles/brownfield-safe.yaml" > "$OUT_FILE"
    echo "==> 未检测到 claude CLI，已回退套用安全模板: $OUT_FILE"
  fi
fi
