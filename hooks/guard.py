#!/usr/bin/env python3
"""命令护栏（规格 5.2、5.6）：会话用工具前拦下红线里的危险操作，和一切伸进工厂状态目录的读取。退出码 2 表示不许执行。"""
import json
import os
import re
import shlex
import sys


def main() -> None:
    raw = sys.stdin.read()
    payload = None
    try:
        payload = json.loads(raw)
        args, cwd = payload["tool_input"], payload.get("cwd") or os.getcwd()
        command = args.get("command", "")
    except (ValueError, KeyError, TypeError, AttributeError):
        args, cwd, command = {}, os.getcwd(), raw

    # 工厂的状态目录里有验收场景、别的会话的日志：会话只许碰自己的工作间，状态目录的其余部分一概不许读。
    # 按解析后的真实路径判断，相对路径、.. 都绕不过去。
    home = os.path.realpath(cwd)
    root, inner, rest = home.partition("/.factory/worktrees/")
    state = os.path.join(root, ".factory")
    base = root + inner + rest.split("/")[0]        # 工作间的根：会话可能已经进了里面的子目录


    def reaches_state(path: str) -> bool:
        real = os.path.realpath(os.path.join(home, os.path.expanduser(path)))
        inside = lambda child, parent: child == parent or child.startswith(parent + os.sep)
        if inner and inside(real, base):
            return False                    # 自己的工作间
        return inside(real, state) or (bool(inner) and inside(state, real))      # 状态目录里面；或在工作间里往上搜、会搜进去


    try:
        words = shlex.split(command)
    except ValueError:
        words = command.split()
    paths = [str(args.get(k)) for k in ("file_path", "path", "notebook_path") if args.get(k)] + [w.partition("=")[2] or w for w in words if "/" in w or w.startswith(".")]
    # 只看路径和命令：写文件时内容里出现这几个字不算
    if any(".factory/scenarios" in str(args.get(k) or "") for k in ("file_path", "path", "pattern", "command")) or any(reaches_state(p) for p in paths):
        print("不许读工厂的状态目录（验收场景、别的会话的日志都在里面）", file=sys.stderr)
        sys.exit(2)

    # 密钥文件谁都不许读：示例、模板文件除外
    SECRET_FILE = re.compile(r"(^|/)(\.env(\.[\w.-]+)?|[^/]+\.(pem|key|p12|pfx|jks|keystore)|id_(rsa|dsa|ecdsa|ed25519)(\.pub)?)$")
    if any(SECRET_FILE.search(p) and not re.search(r"\.(example|sample|template)$", p) for p in paths):
        print("不许读写密钥文件（.env、*.pem、*.key、id_rsa 这类）", file=sys.stderr)
        sys.exit(2)

    # 写文件只许写进自己的工作间：工厂的代码、项目主目录、别的工作间都不许碰
    if payload_tool := (payload.get("tool_name") if isinstance(payload, dict) else ""):
        if payload_tool in ("Edit", "Write", "MultiEdit", "NotebookEdit") and inner:
            target = os.path.realpath(os.path.join(home, os.path.expanduser(str(args.get("file_path") or args.get("notebook_path") or ""))))
            if not (target == base or target.startswith(base + os.sep)):
                print(f"只能改自己工作间里的文件：{target} 不在 {base} 里", file=sys.stderr)
                sys.exit(2)

    START = r"(?:^|[;&|\n`])\s*"
    GIT = START + r"git(?:\s+-[Cc]\s+\S+|\s+--?\S+)*\s+"      # git 和子命令之间可以夹着 -C 目录 之类的选项
    BLOCKED = [
        (GIT + r"push\b", "推送只由工厂在交付时做"),
        (GIT + r"reset\s+--hard\b", "git reset --hard"),
        (GIT + r"clean\b[^\n;&|]*?\s-[a-zA-Z]*f", "git clean -f"),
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


if __name__ == "__main__":
    try:
        main()
    except SystemExit:
        raise
    except Exception as e:      # noqa: BLE001 —— 护栏自己出错按拦下算：退出码 1 会被当成放行
        print(f"护栏检查出错，按不许执行处理：{type(e).__name__}: {e}", file=sys.stderr)
        sys.exit(2)
