#!/usr/bin/env bash
set -euo pipefail

if ! git rev-parse --is-inside-work-tree >/dev/null 2>&1; then
  echo "DIFF_GUARD_SKIP: 当前目录非 Git 仓库"
  exit 0
fi

STAGED_AND_UNTRACKED="$( {
  git -c core.quotepath=false diff --name-only
  git -c core.quotepath=false diff --cached --name-only
  git -c core.quotepath=false ls-files --others --exclude-standard
} | sed 's/^"//; s/"$//' | sort -u )"

[ -z "$STAGED_AND_UNTRACKED" ] && { echo "DIFF_GUARD_OK (无变更)"; exit 0; }

PRE_FILE=".ai-factory/runtime/preexisting.list"

while IFS= read -r file; do
  [ -f "$file" ] || continue
  case "$file" in
    *.png|*.jpg|*.jpeg|*.gif|*.ico|*.woff*|*.jar|*.class|*.lock|*.svg|*.map) continue ;;
  esac
  if grep -Enq '(AKIA[0-9A-Z]{16}|-----BEGIN (RSA|EC|OPENSSH|DSA|PGP|PRIVATE) KEY-----|sk-[a-zA-Z0-9_-]{20,}|ghp_[a-zA-Z0-9]{30,}|xox[baprs]-[a-zA-Z0-9-]{10,})' "$file"; then
    echo "DIFF_GUARD_FAIL: 疑似硬编码密钥于文件 $file" >&2
    exit 1
  fi
done <<< "$STAGED_AND_UNTRACKED"

if [ $# -gt 0 ] && [ -n "$1" ]; then
  IFS=' ' read -r -a ALLOW_LIST <<< "$1"
  while IFS= read -r file; do
    [ -z "$file" ] && continue
    if [ -f "$PRE_FILE" ] && grep -qxF "$file" "$PRE_FILE"; then
      continue
    fi
    case "$file" in
      .ai-factory/*|.claude/*|CLAUDE.md|.gitignore) continue ;;
    esac
    matched=0
    for prefix in "${ALLOW_LIST[@]}"; do
      [ -z "$prefix" ] && continue
      norm_prefix="${prefix%/}"
      if [ "$file" = "$norm_prefix" ] || [[ "$file" == "$norm_prefix/"* ]]; then
        matched=1
        break
      fi
    done
    if [ "$matched" -eq 0 ]; then
      echo "DIFF_GUARD_FAIL: 文件 [$file] 超出工单允许修改白名单 [$1]" >&2
      exit 1
    fi
  done <<< "$STAGED_AND_UNTRACKED"
elif command -v python3 >/dev/null 2>&1 && [ -f ".ai-factory/scripts/profile_helper.py" ]; then
  PROTECTED="$(python3 .ai-factory/scripts/profile_helper.py protected-paths 2>/dev/null || true)"
  if [ -n "$PROTECTED" ]; then
    while IFS= read -r file; do
      [ -z "$file" ] && continue
      if [ -f "$PRE_FILE" ] && grep -qxF "$file" "$PRE_FILE"; then
        continue
      fi
      while IFS= read -r pp; do
        [ -z "$pp" ] && continue
        norm_pp="${pp%/}"
        if [ "$file" = "$norm_pp" ] || [[ "$file" == "$norm_pp/"* ]]; then
          echo "DIFF_GUARD_FAIL: 文件 [$file] 命中受保护路径 [$pp]" >&2
          exit 1
        fi
      done <<< "$PROTECTED"
    done <<< "$STAGED_AND_UNTRACKED"
  fi
fi

echo "DIFF_GUARD_OK"
