"""工作间领用和交还、提交、变基、冲突自动合、合入、推送（规格 5.6）。"""
import hashlib
import os
import subprocess
import tempfile
from pathlib import Path

import config
import store

MARK = 31       # 冲突标记的长度：比文件里可能出现的 <<<<<<< 长，认不错
# 只查状态的命令不去刷新索引、不占 index.lock：用户同时在项目主目录里提交时不会撞上
os.environ["GIT_OPTIONAL_LOCKS"] = "0"


def sh(cwd: Path, *args: str) -> tuple[int, str]:
    p = subprocess.run([*config.GIT, "-c", "core.quotepath=false", *args], cwd=cwd, stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                       text=True, errors="replace")
    return p.returncode, p.stdout.strip()


# ---------- 工作间里的改动 ----------
def changed(wt: Path) -> dict[str, bool]:
    """没提交的改动：路径 → 是不是新文件。"""
    out = subprocess.run([*config.GIT, "status", "--porcelain", "-z", "-uall", "--no-renames"], cwd=wt, stdout=subprocess.PIPE, text=True).stdout
    return {e[3:]: e[:2] == "??" for e in out.split("\0") if len(e) > 3}


def batch_files(wt: Path, main: str) -> set[str]:
    """本批相对主分支改到的文件。改名的新旧两个路径都算：只算新的，原来所在的模块就漏验了。"""
    return {f for f in sh(wt, "diff", "--name-only", "--no-renames", f"{main}...HEAD")[1].splitlines() if f.strip()}


def patches(wt: Path, main: str) -> dict[str, str]:
    """本批对每个文件的改动本身（增删的行，不含位置和上下文）的摘要。变基前后一样的，就是原来评审过的那份改动。"""
    out: dict[str, list[str]] = {}
    for line in sh(wt, "diff", "-U0", "--binary", "--no-renames", f"{main}...HEAD")[1].splitlines():
        if line.startswith("diff --git "):
            mine = out.setdefault(line.rpartition(" b/")[2], [])
        elif not line.startswith(("@@", "index ")):
            mine.append(line)
    return {f: hashlib.sha256("\n".join(lines).encode()).hexdigest()[:16] for f, lines in out.items()}


def clean(wt: Path) -> None:
    """撤掉全部没提交的改动，新文件删掉；git 忽略的构建产物不动，下次接着用。"""
    sh(wt, "reset", "-q", "--hard")
    sh(wt, "clean", "-fdq")


def within(path: str, allowed: list[str]) -> bool:
    return any(path == a.rstrip("/") or path.startswith(a.rstrip("/") + "/") for a in allowed)


def discard(wt: Path, paths: set[str]) -> None:
    """撤掉这些文件的改动，新文件直接删。"""
    for p in sorted(paths & set(changed(wt))):
        if sh(wt, "cat-file", "-e", f"HEAD:{p}")[0] == 0:
            sh(wt, "checkout", "-q", "HEAD", "--", p)
        else:
            sh(wt, "rm", "-q", "--cached", "--ignore-unmatch", "--", p)
            (wt / p).unlink(missing_ok=True)


def save_patch(wt: Path, patch: Path) -> None:
    """把没提交的改动存成补丁、撤出工作间：半截的工单不留在原地，免得被当成别的工单的改动。"""
    files = changed(wt)
    if not files:
        return
    new = [p for p, untracked in files.items() if untracked]
    if new:
        sh(wt, "add", "-N", "--", *new)
    diff = subprocess.run([*config.GIT, "diff", "--binary", "HEAD"], cwd=wt, stdout=subprocess.PIPE).stdout
    if new:
        sh(wt, "reset", "-q", "--", *new)
    patch.parent.mkdir(parents=True, exist_ok=True)
    patch.write_bytes(diff)
    discard(wt, set(files))


def restore_patch(wt: Path, patch: Path) -> str:
    """把存下的半截改动打回工作间，返回空串；打不上的让工作间保持原样，返回补丁的内容给接手的人看。"""
    if not patch.is_file():
        return ""
    before = set(changed(wt))
    ok = sh(wt, "apply", "--binary", str(patch))[0] == 0 or sh(wt, "apply", "--3way", "--binary", str(patch))[0] == 0
    sh(wt, "reset", "-q")
    if ok:
        patch.unlink()
        return ""
    discard(wt, set(changed(wt)) - before)      # 打到一半的冲突不留下
    return patch.read_text(encoding="utf-8", errors="replace")


def commit(wt: Path, message: str, paths: set[str]) -> tuple[bool, str]:
    for args in (("add", "--", *sorted(paths)), ("commit", "-q", "-m", message, "--", *sorted(paths))):
        rc, out = sh(wt, *args)
        if rc != 0:
            return False, out
    return True, ""


# ---------- 工作间 ----------
OWNERS = ("batches", "requirements")       # 谁会占工作间：做批次的，做设计的


def hide_state(project: Path) -> None:
    """工厂的状态目录不进项目的版本库。"""
    exclude = Path(sh(project, "rev-parse", "--path-format=absolute", "--git-common-dir")[1]) / "info/exclude"
    if ".factory/" not in (exclude.read_text().split() if exclude.is_file() else []):
        exclude.parent.mkdir(parents=True, exist_ok=True)
        with open(exclude, "a") as f:
            f.write(".factory/\n")


def pinned(project: Path, name: str, main: str) -> Path:
    """专用的工作间（每日检查、合入后命令、查信息、读模块、和主分支对照），停在给定的提交上，干干净净：
    验的、装出去的就是主分支上的内容，不是项目主目录里用户正在改的。里面的构建产物留着，下次只构建变过的。"""
    wt = store.state(project) / "worktrees" / name
    if not wt.is_dir():
        sh(project, "worktree", "add", "-q", "--detach", str(wt), main)
    clean(wt)       # 上次构建留下的、git 不忽略的文件：不清掉切不过去，也会混进这次的指纹
    rc, out = sh(wt, "checkout", "-q", "--detach", main)
    if rc != 0:
        raise RuntimeError(f"工作间 {name} 切不到 {main}：{out}")
    return wt


def take(project: Path, kind: str, key: str, main: str) -> Path:
    """领一个工作间：它原来用的那个，或一个空着的，都没有就新建。分支是 factory/<编号>，从主分支拉。"""
    folder = store.state(project) / "worktrees"
    hide_state(project)
    with store.locked(folder):
        using = {x["worktree"]: x["id"] for k in OWNERS for x in store.every(project, k) if x.get("worktree")}
        mine = next((w for w, owner in using.items() if owner == key), None)
        free = [w.name for w in sorted(folder.glob("W*")) if w.is_dir() and w.name not in using]
        wt = folder / (mine or (free[0] if free else f"W{store.next_number(folder, 'W')}"))
        branch = f"factory/{key}"
        if not wt.is_dir():
            rc, out = sh(project, "worktree", "add", "-q", "--detach", str(wt), main)
            if rc != 0:
                raise RuntimeError(f"建工作间失败：{out}")
        if sh(wt, "rev-parse", "--abbrev-ref", "HEAD")[1] != branch:
            exists = sh(project, "rev-parse", "-q", "--verify", f"refs/heads/{branch}")[0] == 0
            rc, out = sh(wt, "checkout", "-q", branch) if exists else sh(wt, "checkout", "-q", "-b", branch, main)
            if rc != 0:
                raise RuntimeError(f"切到 {branch} 失败：{out}")
        store.change(project, kind, key, {"worktree": wt.name})
    return wt


def give(project: Path, kind: str, key: str) -> None:
    """交还工作间：留着目录和里面的构建产物给下一个用，只把分支放掉。"""
    wt = store.state(project) / "worktrees" / ((store.load(project, kind, key) or {}).get("worktree") or "-")
    if wt.is_dir():
        sh(wt, "checkout", "-q", "--detach")
        clean(wt)       # 没提交的改动不带给下一个用它的：要留的（搁置的半截工单）此前已存成补丁
        sh(project, "branch", "-q", "-D", f"factory/{key}")
    store.change(project, kind, key, {"worktree": ""})


# ---------- 变基和冲突 ----------
def union_added(text: str) -> str | None:
    """冲突段（diff3 格式）双方都是在原文上新增、没有一行相同的，两边都留，主分支的在前。
    改到了原有内容、或新增的有相同的行（多半是同一件事各写了一份），返回 None，不自动合。"""
    out: list[str] = []
    part, main, base, mine = "", [], [], []
    for line in text.splitlines(keepends=True):
        mark = line[:MARK + 1].rstrip()
        if not part and mark == "<" * MARK:
            part, main, base, mine = "main", [], [], []
        elif part == "main" and mark == "|" * MARK:
            part = "base"
        elif part == "base" and mark == "=" * MARK:
            part = "mine"
        elif part == "mine" and mark == ">" * MARK:
            if "".join(base).strip() or {l.strip() for l in main} & {l.strip() for l in mine} - {""}:
                return None
            if main and not main[-1].endswith("\n"):
                main[-1] += "\n"
            out += main + mine
            part = ""
        else:
            {"": out, "main": main, "base": base, "mine": mine}[part].append(line)
    return None if part else "".join(out)


def _keep_both(wt: Path, path: str) -> bool:
    with tempfile.TemporaryDirectory() as tmp:
        for n in "123":     # 变基时 1 是共同的原文，2 是主分支的，3 是本批的
            p = subprocess.run([*config.GIT, "show", f":{n}:{path}"], cwd=wt, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL)
            if p.returncode != 0:
                return False        # 一边删了，或两边各自新建
            (Path(tmp) / n).write_bytes(p.stdout)
        merged = subprocess.run([*config.GIT, "merge-file", "-p", "--diff3", f"--marker-size={MARK}", "2", "1", "3"], cwd=tmp,
                                stdout=subprocess.PIPE, stderr=subprocess.DEVNULL)
    try:
        text = union_added(merged.stdout.decode("utf-8")) if 0 <= merged.returncode <= 127 else None
    except UnicodeDecodeError:
        text = None
    if text is None:
        return False
    (wt / path).write_text(text, encoding="utf-8")
    return sh(wt, "add", "--", path)[0] == 0


def _fold(wt: Path, main: str, tip: str) -> bool:
    """变基停在冲突上时：后面还有提交改到两边都改过的文件的，从撞上的这一笔到其中最后一笔并成一笔，退回变基前重来。
    一笔一笔合的话，同一处要合好几遍，前几遍合的还是后来又改掉的样子。前后不相干的提交照旧分开。
    返回要不要重新变基：没有要并的，停在原处接着合。"""
    stopped = sh(wt, "rev-parse", "REBASE_HEAD")[1]
    names = lambda span: {f for f in sh(wt, "diff", "--name-only", "--no-renames", span)[1].splitlines() if f.strip()}
    both = sorted(names(f"{tip}...{main}") & names(f"{main}...{tip}"))
    last = sh(wt, "log", "-1", "--format=%H", f"{stopped}..{tip}", "--", *both)[1] if both else ""
    if not last:
        return False
    subjects = sh(wt, "log", "--reverse", "--format=%s", f"{stopped}^..{last}")[1].splitlines()
    sh(wt, "rebase", "--abort")
    rc, one = sh(wt, "commit-tree", f"{last}^{{tree}}", "-p", f"{stopped}^", "-m", subjects[0], "-m", "\n".join(subjects[1:]))
    if rc != 0 or sh(wt, "rebase", "--onto", one, last)[0] != 0:         # 没并成：照旧一笔一笔合
        sh(wt, "rebase", "--abort")
        sh(wt, "reset", "-q", "--hard", tip)
    return True


def rebase(wt: Path, main: str, resolve=None, fold: bool = False) -> str:
    """变基到主分支。冲突先自动合；合不了的交给 resolve(文件列表)，它返回空串表示合好并已暂存。
    fold 是交出去之前先把会反复撞的提交并成一笔，只合一遍（见 _fold）；要按提交认进度的（没做完的批次）不能并。
    成功返回空串；失败退回变基前，返回原因。"""
    tip = sh(wt, "rev-parse", "HEAD")[1]
    rc, out = sh(wt, "rebase", main)
    while rc != 0:
        files = [f for f in sh(wt, "diff", "--name-only", "--diff-filter=U")[1].splitlines() if f.strip()]
        hard = [f for f in files if not _keep_both(wt, f)]
        if hard and resolve and fold:
            fold = False
            if _fold(wt, main, tip):
                rc, out = sh(wt, "rebase", main)
                continue
        why = "" if files else f"变基失败：{out[-500:]}"
        if hard:
            why = resolve(hard) if resolve else f"和主分支改到了同一处：{'、'.join(hard)}"
        if why:
            sh(wt, "rebase", "--abort")
            sh(wt, "reset", "-q", "--hard", tip)        # 并过提交的，也退回原来那几笔
            return why
        rc, out = sh(wt, "-c", "core.editor=true", "rebase", "--continue")
    return ""


def landed(project: Path, main: str, tip: str) -> bool:
    """tip 上的提交是不是都进了主分支；进去之前又变过一次基的，按改动内容认。"""
    rc, out = sh(project, "cherry", main, tip)
    return rc == 0 and not any(line.startswith("+") for line in out.splitlines())


# ---------- 主分支和远程 ----------
def _remote(project: Path) -> str:
    """推到哪个远程。项目没打开推送（默认不推）或没配远程的是空串：只合入本地。"""
    cfg = config.committed(project)
    return cfg["remote"] if cfg["push"] and cfg["remote"] in sh(project, "remote")[1].split() else ""


def _advance(project: Path, main: str, to: str) -> str:
    """把主分支快进到 to。主目录正好停在主分支上时连文件一起更新（merge 自己会再核对一遍）；
    不在主分支上时带着原来的位置更新，期间用户往主分支提交过的就失败，不会把它覆盖掉。"""
    old = sh(project, "rev-parse", f"refs/heads/{main}")[1]
    if sh(project, "merge-base", "--is-ancestor", old, to)[0] != 0:
        return f"{main} 不能快进到 {to}"
    if sh(project, "rev-parse", "--abbrev-ref", "HEAD")[1] == main:
        rc, out = sh(project, "merge", "-q", "--ff-only", to)
    else:
        rc, out = sh(project, "update-ref", f"refs/heads/{main}", to, old)
    return "" if rc == 0 else out


def sync_main(project: Path, main: str) -> str:
    """合入前先跟上远程的主分支。本地和远程各走各的了返回原因。"""
    remote = _remote(project)
    if not remote:
        return ""
    rc, out = sh(project, "fetch", "-q", remote, main)
    if rc != 0:
        return f"拉取远程失败：{out[-300:]}"
    theirs = f"{remote}/{main}"
    if sh(project, "merge-base", "--is-ancestor", theirs, main)[0] == 0:
        return ""
    why = _advance(project, main, theirs)
    return why and f"本地 {main} 跟不上远程，要人来理：{why}"


def blocking(project: Path, main: str, files: set[str]) -> list[str]:
    """主目录正停在主分支上、又有没提交的改动碰到这些文件：合入时会改不动它们。推送之前先查，不然远程和本地会分叉。"""
    if sh(project, "rev-parse", "--abbrev-ref", "HEAD")[1] != main:
        return []
    return sorted(set(changed(project)) & files)


def merge(project: Path, main: str, branch: str) -> str:
    return _advance(project, main, branch)


def push(project: Path, main: str, source: str) -> tuple[str, str]:
    """把 source 推成远程的主分支。返回 (ok / rejected / failed / none, 输出)。rejected 是远程比本地新；none 是不用推。"""
    remote = _remote(project)
    if not remote:
        return "none", ""
    rc, out = sh(project, "push", "-q", remote, f"{source}:refs/heads/{main}")
    if rc == 0:
        return "ok", ""
    return ("rejected" if "rejected" in out or "fetch first" in out or "non-fast-forward" in out else "failed"), out[-500:]
