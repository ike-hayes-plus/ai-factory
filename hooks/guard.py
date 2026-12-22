#!/usr/bin/env python3
"""命令护栏（规格 5.2、5.6）：会话用工具前拦下红线里的危险操作，和一切伸进工厂状态目录的读取。退出码 2 表示不许执行。"""
import json
import os
import re
import shlex
import sys


TEST_DIR = re.compile(r"(^|/)(tests?|__tests__|spec|fixtures?|testdata|src/test)/")


def committed_plain(path: str, home: str, project: str, worktree: str) -> bool:
    """看着像密钥、其实是提交在仓库里的普通文件：主分支上有它，并且在测试目录里或项目配置列在 not_secret 里。
    只认自己工作间里的路径；配置看项目主分支上提交的那份，工作间里开发改过的不算。"""
    real = os.path.realpath(os.path.join(home, os.path.expanduser(path)))
    if not worktree or not real.startswith(worktree + os.sep):
        return False
    rel = real[len(worktree) + 1:]
    sys.path.insert(0, os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "engine"))
    import subprocess
    from pathlib import Path
    import config
    try:
        cfg = config.committed(Path(project))
    except (OSError, ValueError):
        return False
    shown = subprocess.run(["git", "-C", project, "cat-file", "-e", f"{cfg['main']}:{rel}"], stderr=subprocess.DEVNULL)
    return shown.returncode == 0 and (bool(TEST_DIR.search(rel)) or rel in cfg["not_secret"])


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
    paths = [str(args.get(k)) for k in ("file_path", "path", "notebook_path") if args.get(k)] + [w.partition("=")[2] or w for w in words if "/" in w or w.startswith((".", "~"))]
    # 只看路径和命令：写文件时内容里出现这几个字不算
    if any(".factory/scenarios" in str(args.get(k) or "") for k in ("file_path", "path", "pattern", "command")) or any(reaches_state(p) for p in paths):
        print("不许读工厂的状态目录（验收场景、别的会话的日志都在里面）", file=sys.stderr)
        sys.exit(2)

    # 密钥文件谁都不许读：示例、模板文件除外。已经提交进仓库的不是本机的密钥（有仓库的人都看得到）：
    # 在测试目录里的（测试证书、.env.test 这类）和项目配置里 not_secret 列出的放行，要改它们照样过白名单
    SECRET_FILE = re.compile(r"(^|/)(\.env(\.[\w.-]+)?|[^/]+\.(pem|key|p12|pfx|jks|keystore)|id_(rsa|dsa|ecdsa|ed25519)(\.pub)?)$")
    if any(SECRET_FILE.search(p) and not re.search(r"\.(example|sample|template)$", p) and not committed_plain(p, home, root, base if inner else '') for p in paths):
        print("不许读写密钥文件（.env、*.pem、*.key、id_rsa 这类）", file=sys.stderr)
        sys.exit(2)

    payload_tool = (payload.get("tool_name") or "") if isinstance(payload, dict) else ""
    # 读也只许读自己的工作间（需求会话是项目目录）：主目录下的 ~/.aws、~/.netrc、~/.docker 这类凭据，工厂和别的项目的文件都不许看
    if payload_tool in ("Read", "Grep", "Glob"):
        own = base if inner else home
        targets = [str(args[k]) for k in ("file_path", "path", "notebook_path") if args.get(k)]
        if payload_tool == "Glob" and ".." in str(args.get("pattern", "")):       # 花括号里藏的 ../ 按前缀看不出来
            print("Glob 的模式里不许有 ..", file=sys.stderr)
            sys.exit(2)
        if payload_tool == "Glob" and args.get("pattern"):     # 模式里带的目录也算（绝对路径）
            targets.append(os.path.join(str(args.get("path") or "."), re.split(r"[*?\[{]", str(args["pattern"]))[0]))
        for target in targets:
            if target:
                real = os.path.realpath(os.path.join(home, os.path.expanduser(target)))
                if not (real == own or real.startswith(own.rstrip(os.sep) + os.sep)):
                    print(f"只能读自己工作间里的文件：{real} 不在 {own} 里", file=sys.stderr)
                    sys.exit(2)

    # 写文件只许写进自己的工作间：工厂的代码、项目主目录、别的工作间都不许碰
    if payload_tool:
        if payload_tool in ("Edit", "Write", "MultiEdit", "NotebookEdit") and inner:
            target = os.path.realpath(os.path.join(home, os.path.expanduser(str(args.get("file_path") or args.get("notebook_path") or ""))))
            if ".git" in target[len(base):].split(os.sep):       # 工作间的 .git 指向、git 目录：改了引擎跑 git 时会照着执行命令
                print("不许改 .git", file=sys.stderr)
                sys.exit(2)
            if not (target == base or target.startswith(base + os.sep)):
                print(f"只能改自己工作间里的文件：{target} 不在 {base} 里", file=sys.stderr)
                sys.exit(2)

    # 会话的 Bash 只许跑白名单里的几条只读 git 命令、ls 和工厂的自测入口：不许拼命令、重定向、展开变量和通配符（护栏按字面查路径，
    # 展开以后才指向哪里它看不到）；git 不许用写文件（--output）、读仓库外的文件（--no-index）、改配置跑命令（-c）、换仓库（-C）的选项；
    # 路径不许出自己的工作间（需求会话是项目目录）
    if command:
        if re.search(r"[$`;&|<>*?\n]", command) or (words and "=" in words[0]):
            print("命令里不许有管道、重定向、;、&、变量、通配符、环境变量前缀：直接运行，输出由工厂截好给你", file=sys.stderr)
            sys.exit(2)
        own = base if inner else home
        gate = os.path.join(os.path.dirname(os.path.dirname(os.path.realpath(__file__))), "engine", "gate.py")
        for w in words:
            if w in ("--no-index", "--ext-diff", "-c", "-C", "--config-env", "--exec-path", "--git-dir", "--work-tree") or w.startswith(
                    ("--output", "--config-env=", "--exec-path=", "--git-dir=", "--work-tree=", "--upload-pack", "--receive-pack")):
                print(f"不许用 {w}：会写文件、读仓库外的文件或换掉 git 的配置", file=sys.stderr)
                sys.exit(2)
        for p in paths:
            real = os.path.realpath(os.path.join(home, os.path.expanduser(p)))
            if real != gate and not (real == own or real.startswith(own.rstrip(os.sep) + os.sep)):
                print(f"命令里的路径出了自己的工作间：{real} 不在 {own} 里", file=sys.stderr)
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
