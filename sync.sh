#!/usr/bin/env bash
set -euo pipefail

if [ $# -lt 1 ]; then
  echo "用法: bash ~/code/ai-factory/sync.sh <目标项目路径>"
  exit 1
fi

FACTORY_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
TARGET_DIR="$(cd "$1" && pwd)"

if [ ! -d "$TARGET_DIR" ]; then
  echo "错误: 目标项目目录不存在: $TARGET_DIR"
  exit 1
fi

echo "==> 同步工厂底座到目标项目: $TARGET_DIR"

mkdir -p "$TARGET_DIR/.claude/skills"
mkdir -p "$TARGET_DIR/.ai-factory"/{rules,skills,contracts,templates/profiles,state,hooks,scripts,engine,runtime/{locks,logs,worktrees}}

cp -f "$FACTORY_DIR/rules/"*.md "$TARGET_DIR/.ai-factory/rules/"
cp -f "$FACTORY_DIR/contracts/CONTRACT.template.md" "$TARGET_DIR/.ai-factory/contracts/"
cp -f "$FACTORY_DIR/templates/SPEC.template.md" "$TARGET_DIR/.ai-factory/templates/"
[ -d "$FACTORY_DIR/templates/profiles" ] && cp -rf "$FACTORY_DIR/templates/profiles/"* "$TARGET_DIR/.ai-factory/templates/profiles/" || true

[ -n "$(ls -A "$FACTORY_DIR/hooks" 2>/dev/null)" ] && cp -rf "$FACTORY_DIR/hooks/"* "$TARGET_DIR/.ai-factory/hooks/" && chmod +x "$TARGET_DIR/.ai-factory/hooks/"*.sh 2>/dev/null || true
[ -n "$(ls -A "$FACTORY_DIR/scripts" 2>/dev/null)" ] && cp -rf "$FACTORY_DIR/scripts/"* "$TARGET_DIR/.ai-factory/scripts/" && chmod +x "$TARGET_DIR/.ai-factory/scripts/"*.sh "$TARGET_DIR/.ai-factory/scripts/"*.py 2>/dev/null || true
cp -f "$FACTORY_DIR/run-factory.sh" "$TARGET_DIR/.ai-factory/scripts/run-factory.sh" && chmod +x "$TARGET_DIR/.ai-factory/scripts/run-factory.sh"
[ -n "$(ls -A "$FACTORY_DIR/engine" 2>/dev/null)" ] && cp -rf "$FACTORY_DIR/engine/"* "$TARGET_DIR/.ai-factory/engine/" || true
rm -rf "$TARGET_DIR/.ai-factory/engine/__pycache__" "$TARGET_DIR/.ai-factory/scripts/__pycache__"

for skill_dir in "$FACTORY_DIR/skills/"*; do
  if [ -d "$skill_dir" ] && [ -f "$skill_dir/SKILL.md" ]; then
    skill_name="$(basename "$skill_dir")"
    mkdir -p "$TARGET_DIR/.ai-factory/skills/$skill_name" "$TARGET_DIR/.claude/skills/$skill_name"
    cp -f "$skill_dir/SKILL.md" "$TARGET_DIR/.ai-factory/skills/$skill_name/SKILL.md"
    cp -f "$skill_dir/SKILL.md" "$TARGET_DIR/.claude/skills/$skill_name/SKILL.md"
  fi
done

init_if_missing() {
  local src="$1"
  local dst="$2"
  if [ ! -f "$dst" ]; then
    cp "$src" "$dst"
    echo "  [+] 初始化: ${dst#$TARGET_DIR/}"
  else
    echo "  [=] 保留现有: ${dst#$TARGET_DIR/}"
  fi
}

init_if_missing "$FACTORY_DIR/CLAUDE.template.md" "$TARGET_DIR/CLAUDE.md"
init_if_missing "$FACTORY_DIR/settings.template.json" "$TARGET_DIR/.claude/settings.json"
init_if_missing "$FACTORY_DIR/project-profile.template.yaml" "$TARGET_DIR/.ai-factory/project-profile.yaml"
init_if_missing "$FACTORY_DIR/state/BACKLOG.template.yaml" "$TARGET_DIR/.ai-factory/state/BACKLOG.yaml"
init_if_missing "$FACTORY_DIR/state/TASK_STATE.template.md" "$TARGET_DIR/.ai-factory/state/TASK_STATE.md"
init_if_missing "$FACTORY_DIR/state/ERRORS_ACTIVE.template.md" "$TARGET_DIR/.ai-factory/state/ERRORS_ACTIVE.md"

touch "$TARGET_DIR/.gitignore"
grep -qxF ".ai-factory/runtime/" "$TARGET_DIR/.gitignore" || echo ".ai-factory/runtime/" >> "$TARGET_DIR/.gitignore"

echo "==> 同步完成！项目现有状态与档案已完整保留。"
