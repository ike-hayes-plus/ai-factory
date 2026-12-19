#!/usr/bin/env bash
set -euo pipefail

# 查未提交的改动：不能有疑似密钥，不能超出白名单（第一个参数，空格分隔；不给就是不许有未提交的改动）。
# 工单开始前就有的改动（runtime/preexisting.list）、状态和运行目录不算。
CHANGED="$( {
  git -c core.quotepath=false diff --name-only HEAD
  git -c core.quotepath=false ls-files --others --exclude-standard
} | sort -u )"
read -r -a ALLOW <<< "${1:-}" || true
PRE_FILE=".ai-factory/runtime/preexisting.list"

while IFS= read -r file; do
  [ -n "$file" ] || continue
  if [ -f "$file" ] && grep -EIq '(AKIA[0-9A-Z]{16}|-----BEGIN (RSA |EC |OPENSSH |DSA |PGP )?PRIVATE KEY|(^|[^a-zA-Z0-9])sk-[a-zA-Z0-9_-]{20,}|ghp_[a-zA-Z0-9]{30,}|xox[baprs]-[a-zA-Z0-9-]{10,})' "$file"; then
    echo "DIFF_GUARD_FAIL: 疑似硬编码密钥于文件 $file" >&2
    exit 1
  fi
  case "$file" in .ai-factory/state/*|.ai-factory/runtime/*) continue ;; esac
  if [ -f "$PRE_FILE" ] && grep -qxF "$file" "$PRE_FILE"; then continue; fi
  ok=0
  for prefix in ${ALLOW[@]+"${ALLOW[@]}"}; do
    prefix="${prefix%/}"
    if [ "$file" = "$prefix" ] || [[ "$file" == "$prefix/"* ]]; then ok=1; break; fi
  done
  if [ "$ok" -eq 0 ]; then
    echo "DIFF_GUARD_FAIL: 文件 [$file] 超出允许修改的范围 [${1:-无，应当都已提交}]" >&2
    exit 1
  fi
done <<< "$CHANGED"
echo "DIFF_GUARD_OK"
