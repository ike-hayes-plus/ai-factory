#!/usr/bin/env bash
set -euo pipefail

# 把工厂同步进项目：bash sync.sh <项目根目录>。可重复执行。
# 每次更新规则、脚本、钩子、引擎（工厂已删的跟着删）；CLAUDE.md、.claude/settings.json、画像是项目自己的，只在没有时初始化。
SRC="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
TARGET="$(cd "${1:?用法: sync.sh <项目根目录>}" && pwd)"
AIF="$TARGET/.ai-factory"
mkdir -p "$AIF/contracts" "$TARGET/.claude"

for d in rules scripts hooks engine; do
  rsync -a --delete --exclude __pycache__ --exclude .DS_Store "$SRC/$d/" "$AIF/$d/"
done
cp "$SRC/contracts/CONTRACT.template.md" "$AIF/contracts/"

init() { [ -f "$2" ] || { cp "$1" "$2"; echo "新建 ${2#"$TARGET"/}，按项目情况填写"; }; }
init "$SRC/CLAUDE.template.md" "$TARGET/CLAUDE.md"
init "$SRC/settings.template.json" "$TARGET/.claude/settings.json"
init "$SRC/project-profile.template.yaml" "$AIF/project-profile.yaml"

touch "$TARGET/.gitignore"
for line in .ai-factory/runtime/ .ai-factory/state/; do
  grep -qxF "$line" "$TARGET/.gitignore" || echo "$line" >> "$TARGET/.gitignore"
done
echo "已同步 ai-factory $(git -C "$SRC" log -1 --format='%h %s') 到 $TARGET"
