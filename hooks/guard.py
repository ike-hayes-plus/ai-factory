#!/usr/bin/env python3
"""命令护栏（规格 6.11）：会话执行命令前拦下红线里的危险操作。退出码 2 表示不许执行。"""
import json
import re
import shlex
import sys

raw = sys.stdin.read()
if ".factory/scenarios" in raw:      # 验收场景只由工厂交给评审，谁都不许自己去读
    print("不许读验收场景", file=sys.stderr)
    sys.exit(2)
try:
    command = json.loads(raw)["tool_input"].get("command", "")
except (ValueError, KeyError, TypeError, AttributeError):
    command = raw

START = r"(?:^|[;&|\n`])\s*"
BLOCKED = [
    (START + r"git\s+push\b", "推送只由工厂在交付时做"),
    (START + r"git\s+reset\s+--hard\b", "git reset --hard"),
    (START + r"git\s+clean\b[^\n;&|]*?\s-[a-zA-Z]*f", "git clean -f"),
    (START + r"mkfs\.\w+", "格式化磁盘"),
    (START + r"dd\b[^\n;&|]*?\bof=/dev/", "dd 写设备"),
    (r"\bDROP\s+(?:DATABASE|SCHEMA|TABLE)\b", "删库删表"),
    (r"\bTRUNCATE\s+(?:TABLE\s+)?[\w`.\"]+", "清空表"),
    (r"\bDELETE\s+FROM\s+[\w`.\"]+\s*(?:;|$|\")", "不带条件的整表删除"),
]
for pattern, what in BLOCKED:
    if re.search(pattern, command, re.IGNORECASE):
        print(f"不许执行：{what}", file=sys.stderr)
        sys.exit(2)

ROOTS = {"/", "/*", "~", "~/", "$HOME", "${HOME}", ".", "./", "..", "../", "*"}
for part in re.split(r"&&|\|\||[;\n|]", command):
    try:
        words = shlex.split(part)
    except ValueError:
        words = part.split()
    while words and (words[0] in ("sudo", "env", "command") or "=" in words[0]):
        words.pop(0)
    if words and words[0].rsplit("/", 1)[-1] == "rm":
        flags = "".join(w for w in words[1:] if w.startswith("-"))
        if "r" in flags.lower() and "f" in flags and any(w in ROOTS for w in words[1:]):
            print("不许执行：整目录删除", file=sys.stderr)
            sys.exit(2)
