#!/usr/bin/env bash
set -euo pipefail

INPUT="$(cat || true)"

if command -v python3 >/dev/null 2>&1; then
  python3 - "$INPUT" <<'PY'
import json
import re
import shlex
import sys

raw = sys.argv[1] if len(sys.argv) > 1 else ""
cmd = raw
try:
    payload = json.loads(raw)
    if isinstance(payload, dict):
        tool_input = payload.get("tool_input")
        if isinstance(tool_input, dict) and isinstance(tool_input.get("command"), str):
            cmd = tool_input["command"]
except Exception:
    pass

# 1. 全局高危模式（Git 破坏性操作、格式化磁盘、Fork 炸弹、高危 SQL）
global_patterns = [
    (r"(?:^|[;&|\n`])\s*git\s+push\b[^\n;&|]*?(?:\s--force(?:\s|$|=)|\s-f(?:\s|$))", "git push --force/-f"),
    (r"(?:^|[;&|\n`])\s*git\s+reset\s+--hard\b", "git reset --hard"),
    (r"(?:^|[;&|\n`])\s*git\s+clean\b[^\n;&|]*?\s-[a-zA-Z]*f", "git clean -f"),
    (r"(?:^|[;&|\n`])\s*mkfs\.[a-zA-Z0-9_]+", "mkfs 格式化"),
    (r"(?:^|[;&|\n`])\s*dd\b[^\n;&|]*?\bof=/dev/", "dd 写入设备"),
    (r":\(\)\s*\{\s*:\s*\|\s*:\s*&\s*\}\s*;\s*:", "Fork 炸弹"),
    (r"\bDROP\s+(?:DATABASE|SCHEMA|TABLE)\b", "SQL DROP DATABASE/SCHEMA/TABLE"),
    (r"\bTRUNCATE\s+(?:TABLE\s+)?[a-zA-Z0-9_`.\"]+", "SQL TRUNCATE"),
    (r"\bDELETE\s+FROM\s+[a-zA-Z0-9_`.\"]+\s*(?:;|$|\")", "无 WHERE 条件的 DELETE 全表"),
]

for pat, desc in global_patterns:
    if re.search(pat, cmd, re.IGNORECASE):
        print(f"BLOCKED: 命中高危命令规则 [{desc}]，已阻止执行。", file=sys.stderr)
        sys.exit(2)

# 2. 按命令片段精细检测破坏性 rm / chmod（避免误杀 rm -rf target/ 或 node_modules）
segments = re.split(r"(?:&&|\|\||[;\n|])", cmd)
dangerous_rm_targets = {"/", "/*", "~", "~/", "$HOME", "${HOME}", "$HOME/", "${HOME}/", ".", "./", "..", "../", "*"}
for seg in segments:
    seg = seg.strip()
    if not seg:
        continue
    try:
        tokens = shlex.split(seg)
    except ValueError:
        tokens = seg.split()
    if not tokens:
        continue
    # 跳过 env / sudo 等前缀定位命令名
    idx = 0
    while idx < len(tokens) and (tokens[idx] in ("sudo", "env", "command") or "=" in tokens[idx]):
        idx += 1
    if idx >= len(tokens):
        continue
    bin_name = tokens[idx].rsplit("/", 1)[-1]
    args = tokens[idx + 1 :]

    if bin_name == "rm":
        has_r = False
        has_f = False
        targets = []
        for a in args:
            if a == "--":
                continue
            if a.startswith("--"):
                if a == "--recursive":
                    has_r = True
                elif a == "--force":
                    has_f = True
            elif a.startswith("-") and len(a) > 1:
                if "r" in a or "R" in a:
                    has_r = True
                if "f" in a:
                    has_f = True
            else:
                targets.append(a)
        if has_r and has_f:
            for t in targets:
                norm_t = t.rstrip("/") or "/"
                if t in dangerous_rm_targets or norm_t in ("/", "~", "$HOME", "${HOME}", ".", ".."):
                    print(f"BLOCKED: 命中高危命令规则 [rm -rf {t}]，已阻止执行。", file=sys.stderr)
                    sys.exit(2)
    elif bin_name == "chmod":
        if any(a == "-R" or a == "--recursive" for a in args) and ("/" in args or "/*" in args):
            print("BLOCKED: 命中高危命令规则 [chmod -R /]，已阻止执行。", file=sys.stderr)
            sys.exit(2)

sys.exit(0)
PY
  exit $?
fi

# 无 python3 时的纯 shell 回退拦截
CMD="$(printf '%s' "$INPUT" | tr -d '\n')"
DANGEROUS_PATTERNS=(
  'rm[[:space:]]+-[a-zA-Z]*[rR][a-zA-Z]*f[a-zA-Z]*[[:space:]]+(/|~|\$HOME|\.\.)([[:space:]]|/|"|'\''|$)'
  'DROP[[:space:]]+(DATABASE|SCHEMA|TABLE)'
  'TRUNCATE[[:space:]]+'
  'git[[:space:]]+push[[:space:]]+.*--force'
  'git[[:space:]]+push[[:space:]]+.*-f([[:space:]]|"|'\''|$)'
  'git[[:space:]]+reset[[:space:]]+--hard'
  'mkfs\.'
)

for pat in "${DANGEROUS_PATTERNS[@]}"; do
  if printf '%s' "$CMD" | grep -Eiq "$pat"; then
    echo "BLOCKED: 命中高危命令规则 [$pat]，已阻止执行。" >&2
    exit 2
  fi
done

exit 0
