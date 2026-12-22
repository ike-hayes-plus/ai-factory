"""核对会话引用的东西是不是真有（规格 5.2，结构 7.10）：文件在不在、行号对不对、原文是不是那么写的。
会话说“做到了”“文档里写了”都要附原文；意思对不对程序判断不了，编出来的文件和原文在这里拦住。"""
import re
from pathlib import Path

import config
import git

LEAST = 6       # 引用的原文去掉空白后至少几个字：再短的到处都对得上，证明不了什么
OURS = ("factory/", ".factory/")       # 工厂自己的会话写的文档：不能拿来证明代码做到了


def flat(text) -> str:
    return re.sub(r"\s+", "", str(text or ""))


def within(quote, text: str) -> bool:
    """原文里有没有这一段；空白和折行不算差别。"""
    return len(flat(quote)) >= LEAST and flat(quote) in flat(text)


def place(wt: Path, file) -> tuple[str, int]:
    """“路径:行号” → (工作间里的相对路径, 行号)。不在工作间里的路径是空串，没写行号是 0。"""
    m = re.fullmatch(r"(.+?)(?::(\d+)(?:[-:]\d+)*)?", str(file or "").strip())
    real, base = (wt / m[1]).resolve() if m else wt.parent, wt.resolve()
    rel = real.relative_to(base).as_posix() if real.is_relative_to(base) and real != base else ""
    return rel, int(m[2] or 0) if m else 0


def _text(path: Path) -> str:
    return path.read_text(encoding="utf-8", errors="replace") if path.is_file() else ""


def wrong_place(wt: Path, main: str, file) -> str:
    """评审指的位置有什么不对；没问题是空串。本批删掉的文件，主分支上有就算有。"""
    rel, line = place(wt, file)
    if rel and git.sh(wt, "cat-file", "-e", f"{main}:{rel}")[0] == 0 and not (wt / rel).exists():
        return ""
    if not rel or not (wt / rel).exists():
        return f"没有 {file} 这个文件"
    return f"{rel} 没有第 {line} 行" if line > len(_text(wt / rel).splitlines()) else ""


def cited(wt: Path, file, quote) -> bool:
    """这份文件（文档、规则、契约都行）里真有引用的这句。"""
    rel, _ = place(wt, file)
    return bool(rel) and within(quote, _text(wt / rel))


def unproved(wt: Path, proof, output: str = "") -> str:
    """一条证据站不站得住；站得住是空串。三种写法：file 和 quote（哪个文件里的哪段代码或测试）、gone（要求删掉的，仓库里已经搜不到）、
    ran（运行项目时打出来的，output 是那次的输出）。"""
    if not isinstance(proof, dict):
        return "没有证据"
    if proof.get("gone"):
        gone = str(proof["gone"]).strip()
        if len(flat(gone)) < LEAST or "\n" in gone:
            return "gone 写删掉的那一行里有代表性的一段"
        left = [f for f in git.sh(wt, "grep", "-l", "--untracked", "-F", "-e", gone)[1].splitlines() if not f.startswith(OURS)]
        if left:
            return f"说删掉了的 {gone} 在 {left[0]} 里还有"
        return "" if git.sh(wt, "log", "-1", "--format=%h", f"-S{gone}")[1] else f"说删掉了的 {gone} 从来没有过"
    if proof.get("ran"):
        return "" if within(proof["ran"], output) else "运行项目的输出里没有这段话"
    rel, _ = place(wt, proof.get("file"))
    if not rel or not (wt / rel).is_file():
        return f"没有 {proof.get('file')} 这个文件"
    if rel.startswith(OURS):
        return f"{rel} 是工厂写的文档，证明不了代码做到了"
    return "" if within(proof.get("quote"), _text(wt / rel)) else f"{rel} 里没有引用的这段原文（quote 照抄一段，至少 {LEAST} 个字）"


def documented(project: Path, source) -> bool:
    """依据说是“项目已有文档”的，主分支上（或项目声明的外部资料里）真有这段原文。设计文档是会话自己写的，不算；用户确认过的需求文档算。"""
    if not isinstance(source, dict) or not str(source.get("file") or "").strip():
        return False
    try:
        cfg = config.committed(project)
        outside = config.readable(project, cfg)
    except (OSError, ValueError):
        return False
    file = re.sub(r"(:\d+)(-\d+)?$", "", str(source["file"]).strip())
    real = Path(project, file).resolve()
    if any(real.is_relative_to(d) for d in outside):
        return within(source.get("quote"), _text(real))
    rel = re.sub(r"^.*/\.factory/worktrees/[^/]+/", "", file)
    if rel.startswith("factory/design/"):
        return False
    code, text = git.sh(project, "show", f"{cfg['main']}:{rel}")
    return code == 0 and within(source.get("quote"), text)
