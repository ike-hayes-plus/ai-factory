#!/usr/bin/env bash
set -euo pipefail

INPUT="$(cat || true)"
CMD="$(printf '%s' "$INPUT" | tr -d '\n')"

# 高危破坏性命令拦截（宁可误拦高危，不放行删库/全盘破坏/强推主干）
DANGEROUS_PATTERNS=(
  'rm[[:space:]]+-rf[[:space:]]+(/|~|\$HOME|\.\.)([[:space:]]|/|$)'
  'DROP[[:space:]]+(DATABASE|SCHEMA)'
  'git[[:space:]]+push[[:space:]]+.*--force'
  'git[[:space:]]+push[[:space:]]+-f([[:space:]]|$)'
  'git[[:space:]]+reset[[:space:]]+--hard'
  'mkfs\.'
  ':\(\)\{[[:space:]]*:\|:\&[[:space:]]*\};:'
)

for pat in "${DANGEROUS_PATTERNS[@]}"; do
  if printf '%s' "$CMD" | grep -Eq "$pat"; then
    echo "BLOCKED: 命中高危命令规则 [$pat]，已阻止执行。" >&2
    exit 2
  fi
done

exit 0
