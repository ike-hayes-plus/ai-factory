#!/usr/bin/env bash
set -euo pipefail

# L1/L2 错误提取脚本（先按规则提取关键报错与指纹，不盲目每次调大模型）
LOG_FILE="${1:-}"
if [ -z "$LOG_FILE" ] || [ ! -f "$LOG_FILE" ]; then
  echo "用法: bash .ai-factory/scripts/extract-errors.sh <log_file>" >&2
  exit 2
fi

echo "=== 错误摘要（L1 规则提取） ==="
grep -En '(ERROR|Exception|FAIL|FAILED|SyntaxError|Compilation failure|cannot find symbol|Connection refused|Access denied)' "$LOG_FILE" | tail -n 30 || tail -n 20 "$LOG_FILE"

SIG="$(grep -En '(ERROR|Exception|FAIL|FAILED|cannot find symbol|Connection refused)' "$LOG_FILE" | head -n 1 | cksum | awk '{print $1}' || echo "unknown")"
echo "ERROR_FINGERPRINT: err-$SIG"
