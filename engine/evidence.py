"""核对会话引用的东西是不是真有（规格 5.2，结构 7.10）：文件在不在、行号对不对、原文是不是那么写的。
会话说“做到了”“文档里写了”都要附原文；意思对不对程序判断不了，编出来的文件和原文在这里拦住。"""
import posixpath
import re
from pathlib import Path

import config
import git
import store

LEAST = 6       # 引用的原文去掉空白后至少几个字：再短的到处都对得上，证明不了什么
OURS = (*config.PAPERS, "factory.toml", config.DECISIONS, ".factory/")       # 工厂自己的会话写的文档、项目配置：不能拿来证明代码做到了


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
    """图片这类不是文字的当成空的：没有原文可引，引空的就行。"""
    data = path.read_bytes() if path.is_file() else b""
    return "" if b"\0" in data[:8000] else data.decode("utf-8", errors="replace")


def wrong_place(wt: Path, main: str, file, missing: bool = False) -> str:
    """评审指的位置有什么不对；没问题是空串。本批删掉的文件，主分支上有就算有。missing 是说问题就在于少了这个文件。"""
    rel, line = place(wt, file)
    if missing:
        return "" if rel and not (wt / rel).exists() else f"说少了 {file}，其实有"
    if rel and git.sh(wt, "cat-file", "-e", f"{main}:{rel}")[0] == 0 and not (wt / rel).exists():
        return ""
    if not rel or not (wt / rel).exists():
        return f"没有 {file} 这个文件"
    return f"{rel} 没有第 {line} 行" if line > len(_text(wt / rel).splitlines()) else ""


NOTHING = re.compile(r"\s*((import|from|package|using|use)\s+[\w.*{'\"@:]+|#include\b|require\s*\(?\s*['\"]|export\s*[*{])[^=]*$")       # 引入和包名：哪个文件都有，说明不了做到了什么


def passages(quote, text: str) -> list[int]:
    """引用的这段在原文里从哪几行开始；没有是空的。中间用省略号跳过的，前后几段都要在、次序也对。
    太短的（LEAST）到处都对得上，要正好是一整行、或整个文件就这么点内容。"""
    want, whole = flat(quote), text.splitlines()
    if want == flat(text):
        return [1]
    if len(want) < LEAST:
        return [n for n, line in enumerate(whole, 1) if len(want) > 2 and flat(line) == want]
    chars = [(c, n) for n, line in enumerate(whole, 1) for c in line if not c.isspace()]
    text = "".join(c for c, _ in chars)
    if want in text:
        return [chars[m.start()][1] for m in re.finditer(re.escape(want), text)]
    parts, at, first = [p for p in map(flat, re.split(r"…+|\.{3,}", str(quote))) if p], 0, -1
    for p in parts if len(parts) > 1 and all(len(p) >= LEAST for p in parts) else [want]:
        if (at := text.find(p, at)) < 0:
            return []
        first, at = at if first < 0 else first, at + len(p)
    return [chars[first][1]]


def cited(wt: Path, file, quote) -> bool:
    """这份文件（文档、规则、契约都行）里真有引用的这句。"""
    rel, _ = place(wt, file)
    return bool(rel) and within(quote, _text(wt / rel))


def _gone(wt: Path, gone: str, base: str, file="", why="") -> str:
    """说删掉了的：要是 base 以来真删掉的，现在也搜不到了。删的是代码，文档里还提到它不算没删。
    整个文件删掉的写它的路径；从 file 里搬走、别处还有的，要真从 file 里删干净了，并写 why。"""
    if gone in git.sh(wt, "diff", "--no-renames", "--diff-filter=D", "--name-only", f"{base}...HEAD")[1].splitlines():
        return ""
    if len(flat(gone)) < LEAST or "\n" in gone:
        return "gone 只写一行：删掉的那行里有代表性的一段；整个文件删掉或搬走的，写它原来的路径"
    removed, now, body = set(), "", False       # body：在改动的内容里，不是文件头（SQL 的注释也是 -- 开头）
    for line in git.sh(wt, "diff", "--no-renames", "-U0", f"{base}...HEAD")[1].splitlines():
        body = not line.startswith("diff --git ") and (body or line.startswith("@@"))
        if not body and line.startswith("--- a/"):
            now = line[6:]
        elif body and line.startswith("-") and gone in line:
            removed.add(now)
    if not removed:
        return f"改动里没有删掉过 {gone}"
    code = any(not f.lower().endswith(config.DOCS) for f in removed)
    left = [f for f in git.sh(wt, "grep", "-l", "--untracked", "-F", "-e", gone)[1].splitlines()
            if not f.startswith(OURS) and not (code and f.lower().endswith(config.DOCS))]
    if not left or (rel := place(wt, file)[0]) in removed and rel not in left and len(flat(why)) >= LEAST:
        return ""
    return f"说删掉了的 {gone} 在 {left[0]} 里还有。要求的是从某个文件里拿掉、别处本来就该有的，加上 file（从哪个文件拿掉的）和 why（别处还有为什么不要紧）"


def unproved(wt: Path, proof, base: str, output: str = "") -> str:
    """一条证据站不站得住；站得住是空串，行号顺手改成原文真正在的那一行。三种写法：file 和 quote（哪个文件里的哪段代码或测试；
    base 以来没改过的文件，还要在 unchanged 里写为什么不用改就做到了）、gone（要求删掉的）、ran（运行项目时打出来的，output 是运行成功那次的输出）。"""
    if not isinstance(proof, dict) or not any(proof.get(k) for k in ("file", "gone", "ran")):
        return "没有给证据"
    if proof.get("gone"):
        return _gone(wt, str(proof["gone"]).strip(), base, proof.get("file"), str(proof.get("why") or ""))
    if proof.get("ran"):
        return "" if within(proof["ran"], output) else "运行项目成功的那次输出里没有这段话"
    rel, line = place(wt, proof.get("file"))
    if not rel or not (wt / rel).is_file():
        return f"没有 {proof.get('file')} 这个文件"
    if rel.startswith(OURS):
        return f"{rel} 是工厂写的文档或项目配置，证明不了代码做到了"
    quote, text = str(proof.get("quote") or ""), _text(wt / rel)
    # 从 diff 里照抄的，每行前面带着加号
    found = passages(quote, text) or passages(re.sub(r"(?m)^[+ ]", "", quote), text)
    if found and flat(quote) and not rel.endswith(".sql") and all(NOTHING.match(line) for line in quote.splitlines() if line.strip()):
        return f"{rel} 里引的只是引入语句或包名，说明不了做到了：引断言或实现"
    if not found:
        return f"{rel} 里没有引用的这段原文（quote 照抄一段，至少 {LEAST} 个字，或完整的一行）"
    if len(flat(proof.get("unchanged"))) < LEAST and rel not in git.batch_files(wt, base):
        return f"{rel} 这次没改过，证明不了这次做到了：引改到的代码或测试；确实不用改就做到的，在 unchanged 里写清为什么"
    proof["file"] = f"{rel}:{min(found, key=lambda n: abs(n - line))}"
    return ""


def _replaced(project: Path, rid: str) -> bool:
    """这条需求后来被别的需求回头改过，或改过它的批次：它的文档只说明当时要什么，不是现在的规则。"""
    later = store.every(project, "requirements")
    mine = {b["id"] for b in store.every(project, "batches") if b.get("requirement") == rid}
    return any(r["state"] != "withdrawn" and (r.get("redo") == rid or r["id"] != rid and mine & set(r.get("follows") or [])) for r in later)


def outside(project: Path, cfg: dict, file, quote) -> bool:
    """项目声明的外部资料（read）里，依赖的代码或配置真有这段原文。文档不算。"""
    real = Path(project, re.sub(r"(:\d+)([-:]\d+)*$", "", str(file or "").strip())).resolve()
    return not real.name.lower().endswith(config.DOCS) and any(real.is_relative_to(d) for d in config.readable(project, cfg)) and within(quote, _text(real))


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
    rel = posixpath.normpath(re.sub(r"^.*/\.factory/worktrees/[^/]+/", "", file))
    if rel.startswith("factory/design/"):
        return False
    if (old := re.fullmatch(r"factory/requirements/(R-\d+)\.md", rel)) and _replaced(project, old[1]):
        return False
    code, text = git.sh(project, "show", f"{cfg['main']}:{rel}")
    return code == 0 and within(source.get("quote"), text)
