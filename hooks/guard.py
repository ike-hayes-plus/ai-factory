#!/usr/bin/env python3
"""命令护栏（规格 5.2、5.6）：会话用工具前拦下红线里的危险操作，和一切伸出自己工作间的读写。退出码 2 表示不许执行。"""
import fnmatch
import json
import os
import re
import shlex
import subprocess
import sys
import unicodedata
from pathlib import Path

FACTORY = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(FACTORY / "engine"))
try:
    import config
except Exception as e:      # noqa: BLE001 —— 只有退出码 2 才算拦下
    print(f"护栏起不来，按不许执行处理：{type(e).__name__}: {e}", file=sys.stderr)
    sys.exit(2)

GATE = str(FACTORY / "engine/gate.py")
LOOSE = os.path.exists(__file__.swapcase())        # 文件系统不分大小写（macOS 默认）：.GIT 就是 .git，比较前要统一
TEST_DIR = re.compile(r"(^|/)(tests?|__tests__|spec|fixtures?|testdata|src/test)/")
# 密钥文件谁都不许读，示例、模板文件除外
SECRET = re.compile(r"(^|/)(\.env(\.[\w.-]+)?|[^/]+\.(pem|key|p12|pfx|jks|keystore)|id_(rsa|dsa|ecdsa|ed25519)(\.pub)?)$", re.I)
SAMPLE = re.compile(r"\.(example|sample|template)$", re.I)
# 搜索的 glob 会盖过 .gitignore：碰得到这些名字的不许用
HIDDEN = (".env", ".env.local", "a.pem", "a.key", "a.p12", "a.pfx", "a.jks", "a.keystore", "id_rsa", "id_ed25519", ".factory", ".git")
READS, WRITES = ("Read", "Grep", "Glob"), ("Edit", "Write", "MultiEdit", "NotebookEdit")
GIT_READS = ("log", "show", "diff", "status")
# 会写文件、读仓库外的文件、换掉 git 的配置或仓库
GIT_BANNED = ("--output", "--no-index", "--ext-diff", "--config-env", "--exec-path", "--git-dir", "--work-tree", "--upload-pack", "--receive-pack")
# 单引号里的、双引号里不会展开的、反斜杠转义的：命令行原样当成字，不会拼出别的命令
QUOTED = re.compile(r"""'[^']*'|"(?:[^"\\$`]|\\.)*"|\\.""", re.S)


def stop(why: str) -> None:
    print(why, file=sys.stderr)
    sys.exit(2)


def same(path: str) -> str:
    """比较用的写法：不分大小写的文件系统上统一成小写。"""
    path = unicodedata.normalize("NFC", path)
    return path.casefold() if LOOSE else path


def inside(child: str, parent: str) -> bool:
    child, parent = same(child), same(parent).rstrip(os.sep)
    return child == parent or child.startswith(parent + os.sep)


class Place:
    """会话在哪、能读写哪里。工作间是 <项目>/.factory/worktrees/<名字>；需求会话直接在项目目录里。"""

    def __init__(self, cwd: str) -> None:
        self.cwd = os.path.realpath(cwd)
        root, self.worktree, rest = self.cwd.partition("/.factory/worktrees/")
        self.project = root
        self.own = root + self.worktree + rest.split("/")[0]        # 会话可能已经进了里面的子目录
        self.state = os.path.join(root, ".factory")

    def real(self, path: str) -> str:
        return os.path.realpath(os.path.join(self.cwd, os.path.expanduser(path)))

    def in_state(self, real: str) -> bool:
        """在工厂的状态目录里（验收场景、别的会话的日志），或在工作间里往上搜、会搜进去。"""
        if self.worktree and inside(real, self.own):
            return False
        return inside(real, self.state) or bool(self.worktree) and inside(self.state, real)

    def readable(self, real: str) -> bool:
        if inside(real, self.own):
            return True
        try:        # 项目声明的、工作间以外还能读的目录（factory.toml 的 read，看主分支上提交的）
            return any(inside(real, d) for d in config.readable(Path(self.project), config.committed(Path(self.project))))
        except (OSError, ValueError):
            return False

    def secret(self, path: str) -> bool:
        """是密钥文件。已经提交进仓库的不是本机的密钥（有仓库的人都看得到）：主分支上有它，并且在测试目录里或项目配置
        列在 not_secret 里的不算。配置看主分支上提交的那份，工作间里开发改过的不算。"""
        if not SECRET.search(path) or SAMPLE.search(path):
            return False
        real = self.real(path)
        if not self.worktree or not inside(real, self.own):
            return True
        rel = real[len(self.own) + 1:]
        try:
            cfg = config.committed(Path(self.project))
        except (OSError, ValueError):
            return True
        known = subprocess.run([*config.GIT, "-C", self.project, "cat-file", "-e", f"{cfg['main']}:{rel}"], stderr=subprocess.DEVNULL).returncode == 0
        return not (known and (TEST_DIR.search(rel) or rel in cfg["not_secret"]))


def check_path(place: Place, path: str) -> None:
    if ".factory/scenarios" in same(path) or place.in_state(place.real(path)):
        stop("不许读工厂的状态目录（验收场景、别的会话的日志都在里面）")
    if place.secret(path):
        stop("不许读写密钥文件（.env、*.pem、*.key、id_rsa 这类）")


def expand(glob: str) -> list[str]:
    """把花括号展开：*.{java,xml} → *.java、*.xml。"""
    m = re.search(r"\{([^{}]*)\}", glob)
    return [g for part in m[1].split(",") for g in expand(glob[:m.start()] + part + glob[m.end():])] if m else [glob]


def check_glob(glob: str) -> None:
    for g in (g for part in glob.split() for g in expand(part) if not g.startswith("!")):
        parts = g.casefold().rstrip("/").split("/")
        if ".factory" in parts or ".git" in parts or any(fnmatch.fnmatchcase(name, parts[-1]) for name in HIDDEN):
            stop(f"glob 写成 {glob} 会搜到密钥文件或工厂的状态目录：写明后缀（比如 *.ts），或不带 glob 直接搜")


def check_command(place: Place, command: str) -> None:
    """会话的 Bash 只许跑几条只读 git 命令、ls 和工厂的入口。不许拼命令、重定向、展开变量和通配符：护栏按字面查路径，展开以后指向哪里它看不到。"""
    if re.search(r"[$`;&|<>*?\n'\"(){}\[\]]|(^|[\s=:/])[~^]|(^|\s)=", QUOTED.sub("Q", command)):
        stop("命令里不许有管道、重定向、;、&、变量、通配符、括号、~：直接运行，输出由工厂截好给你。说明文字里有这些符号的，整段放进单引号")
    try:
        words = shlex.split(command)
    except ValueError:
        stop("命令的引号没配对")
    if not words:
        return
    factory = words[0] == "python3" and len(words) > 1 and same(place.real(words[1])) == same(GATE)
    if not (factory or words[0] == "ls" or words[0] == "git" and len(words) > 1 and words[1] in GIT_READS):
        stop(f"只能运行 git {'、'.join(GIT_READS)}（子命令紧跟在 git 后面），ls，和工厂的入口 python3 {GATE}")
    if words[0] == "git":
        for w in words[2:]:
            name = w.split("=")[0]      # 长选项写一半 git 也认
            if len(name) > 4 and any(b.startswith(name) or name.startswith(b) for b in GIT_BANNED):
                stop(f"不许用 {w}：会写文件、读仓库外的文件或换掉 git 的配置")
    # 补登记的理由、要查的内容是文字，不当路径查
    for w in [] if factory and words[2:3] == ["lookup"] else words[2:4] if factory and words[2:3] == ["claim"] else words[2:] if factory else words[1:]:
        for path in {w, w.partition("=")[2]} if "/" in w or w.startswith((".", "~")) else ():
            if path:
                check_path(place, path)
                if not inside(place.real(path), place.own):
                    stop(f"命令里的路径出了自己的工作间：{place.real(path)} 不在 {place.own} 里")


def main() -> None:
    payload = json.loads(sys.stdin.read())
    args, place, tool = payload["tool_input"], Place(payload.get("cwd") or os.getcwd()), payload.get("tool_name") or ""
    targets = [str(args[k]) for k in ("file_path", "path", "notebook_path") if args.get(k)]
    if tool == "Glob" and args.get("pattern"):      # 模式里带的目录也算
        if ".." in str(args["pattern"]):            # 花括号里藏的 ../ 按前缀看不出来
            stop("Glob 的模式里不许有 ..")
        targets.append(os.path.join(str(args.get("path") or "."), re.split(r"[*?\[{]", str(args["pattern"]))[0]))
    if args.get("glob"):
        check_glob(str(args["glob"]))
    for path in targets:
        check_path(place, path)
        real = place.real(path)
        if tool in READS and not place.readable(real):       # 主目录下的凭据，工厂和别的项目的文件都不许看
            stop(f"只能读自己工作间里的文件：{real} 不在 {place.own} 里")
        if tool in WRITES and place.worktree:
            if not inside(real, place.own):
                stop(f"只能改自己工作间里的文件：{real} 不在 {place.own} 里")
            if ".git" in same(real[len(place.own):]).split(os.sep):       # .git 指向、git 目录：改了引擎跑 git 时会照着执行命令
                stop("不许改 .git")
    if args.get("command"):
        check_command(place, str(args["command"]))


if __name__ == "__main__":
    try:
        main()
    except SystemExit:
        raise
    except Exception as e:      # noqa: BLE001 —— 护栏自己出错按拦下算：退出码 1 会被当成放行
        stop(f"护栏检查出错，按不许执行处理：{type(e).__name__}: {e}")
