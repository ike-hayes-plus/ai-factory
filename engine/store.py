"""状态文件的原子读写和加锁（规格 5.6）。所有状态都经这里落盘，模型不直接改。"""
import fcntl
import json
import os
import re
import secrets
import tempfile
import threading
import time
from contextlib import contextmanager
from pathlib import Path

HOME = Path(os.environ.get("FACTORY_HOME") or "~/.factory").expanduser()      # 全机共用的目录
PORT = int(os.environ.get("FACTORY_PORT") or 8765)      # 页面的端口。同一台机器上另开一份工厂时换一个，和 FACTORY_HOME 一起用


def token() -> str:
    """页面和命令行的口令：没有它读不到状态、替不了用户点确认。只有本机这个用户读得到；项目命令（开发写的代码）在沙箱里读不到全机目录。"""
    f = HOME / "token"
    with locked(HOME):
        if not f.is_file():
            write_text(f, secrets.token_urlsafe(32))        # 临时文件建出来就只有自己能读
        return f.read_text(encoding="utf-8").strip()


def now() -> str:
    return time.strftime("%Y-%m-%d %H:%M:%S")


def state(project: Path) -> Path:
    return Path(project) / ".factory"


def write_text(path: Path, text: str) -> None:
    """先写临时文件再替换：任何时刻断电，读到的要么是旧的要么是新的。"""
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp = tempfile.mkstemp(prefix=f".{path.name}.", dir=path.parent)
    with os.fdopen(fd, "w", encoding="utf-8") as f:
        f.write(text)
        f.flush()
        os.fsync(f.fileno())
    os.replace(tmp, path)


def write_json(path: Path, data) -> None:
    write_text(path, json.dumps(data, ensure_ascii=False, indent=1) + "\n")


def read_json(path: Path):
    try:
        return json.loads(Path(path).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None


def update(path: Path, edit) -> dict:
    """改一个单独的状态文件：读出来、用 edit 就地改、写回去，中间不被别的进程插进来。"""
    with locked(path.parent):
        data = read_json(path) or {}
        edit(data)
        write_json(path, data)
        return data


@contextmanager
def locked(folder: Path):
    """同一个目录下的读改写一个一个来。"""
    folder.mkdir(parents=True, exist_ok=True)
    with open(folder / ".lock", "w") as f:
        fcntl.flock(f, fcntl.LOCK_EX)
        yield


def load(project: Path, kind: str, key: str) -> dict | None:
    return read_json(state(project) / kind / f"{key}.json")


def save(project: Path, kind: str, key: str, data: dict) -> None:
    write_json(state(project) / kind / f"{key}.json", data)


def change(project: Path, kind: str, key: str, edit) -> dict:
    """读出来、改、写回去，中间不被别的进程插进来。edit 是要改的字段，或一个就地修改的函数。"""
    with locked(state(project) / kind):
        path = state(project) / kind / f"{key}.json"
        data = read_json(path)
        if data is None and path.exists():     # 文件坏了：照空的写回去会把整条记录丢掉
            raise ValueError(f"状态文件 {path} 读不出来，没有改它。看一下里面的内容，修好或删掉")
        data = data or {"id": key}
        data.update(edit) if isinstance(edit, dict) else edit(data)
        save(project, kind, key, data)
        return data


def create(project: Path, kind: str, prefix: str, data: dict) -> str:
    """新建一项。编号记在计数文件里一直往下排，删过文件也不会和已有的撞号。"""
    folder = state(project) / kind
    with locked(folder):
        key = f"{prefix}-{next_number(folder, prefix, _used(project) if prefix == "R" else ()):03d}"
        save(project, kind, key, {"id": key, **data})
        return key


def _used(project: Path) -> list[int]:
    """项目仓库里已经用过的编号（需求文档、指出过的错）。换了电脑、几台电脑轮着用，本机的计数是旧的：照它排会盖掉别处写的。"""
    folder = Path(project) / "factory"
    decided = folder / "decisions.json"
    said = " ".join([f.stem for f in folder.glob("requirements/*.md")] + ([decided.read_text(encoding="utf-8", errors="replace")] if decided.is_file() else []))
    return [int(n) for n in re.findall(r"\bR-(\d+)\b", said)]


def next_number(folder: Path, prefix: str, used=()) -> int:
    """取下一个编号（调用方要先锁住 folder）。计数文件没了的，从已有编号里最大的往后排；used 是别处用过的，也要跳过。"""
    counter = folder / f".next-{prefix}"
    try:
        n = int(counter.read_text())
    except (OSError, ValueError):
        taken = [int(f.stem.rsplit("-", 1)[-1]) for f in [*folder.glob(f"{prefix}-*"), *folder.glob(f"archive/*/{prefix}-*")]
                 if f.stem.rsplit("-", 1)[-1].isdigit()]
        taken += [int(f.name[len(prefix):]) for f in folder.glob(f"{prefix}*") if f.name[len(prefix):].isdigit()]
        n = max(taken, default=0) + 1
    n = max([n - 1, *used]) + 1
    write_text(counter, str(n + 1))
    return n


def order(key: str) -> tuple:
    """编号按数排：R-1000 在 R-999 后面。"""
    head, _, n = key.rpartition("-")
    return (head, int(n)) if n.isdigit() else (key, 0)


def every(project: Path, kind: str, archived: bool = False) -> list[dict]:
    """这一类的全部记录；读不出来的不在里面，由 broken 报出来。archived 连归档了的一起（报表按作业找需求用）。"""
    folder = state(project) / kind
    files = list(folder.glob("*.json")) + (list(folder.glob("archive/*/*.json")) if archived else [])
    rows = [read_json(f) for f in sorted(files, key=lambda f: order(f.stem))]
    return [r for r in rows if isinstance(r, dict)]


KEEP_DAYS = {"jobs": 7, "logs": 30, "build": 30}     # 结束了的作业留几天再归档；日志、通过记录留几天


def tidy(project: Path) -> None:
    """一天收拾一次：结束了的作业挪进按月的归档（调度每 3 秒读一遍在用的，越积越慢）；旧日志、旧的通过记录删掉
    （通过记录没了只是同样的内容要重跑一次）。测试用例的比较依据（build/cases）不删。"""
    now = time.time()
    for f in (state(project) / "jobs").glob("*.json"):
        j = read_json(f)
        if isinstance(j, dict) and j.get("state") in ("done", "failed") and now - (j.get("ended") or now) > KEEP_DAYS["jobs"] * 86400:
            month = time.strftime("%Y-%m", time.localtime(j["ended"]))
            (f.parent / "archive" / month).mkdir(parents=True, exist_ok=True)
            os.replace(f, f.parent / "archive" / month / f.name)
    for kind in ("logs", "build"):
        for f in (state(project) / kind).glob("*"):
            if f.is_file() and now - f.stat().st_mtime > KEEP_DAYS[kind] * 86400:
                f.unlink(missing_ok=True)


KINDS = ("requirements", "batches", "jobs", "questions", "checkups")


def broken(project: Path) -> list[Path]:
    """读不出来的状态文件。调度看到就停下这个项目：不然那一批、那个需求从调度和页面上悄悄消失。"""
    return [f for kind in KINDS for f in sorted((state(project) / kind).glob("*.json")) if not isinstance(read_json(f), dict)]


def append(path: Path, row: dict) -> None:
    """往记录文件追加一行；上次断电只写了半行的，另起一行。"""
    path.parent.mkdir(parents=True, exist_ok=True)
    torn = False
    if path.is_file() and path.stat().st_size:
        with open(path, "rb") as f:     # 只看最后一个字节，不把整个文件读进来
            f.seek(-1, os.SEEK_END)
            torn = f.read(1) != b"\n"
    with open(path, "a", encoding="utf-8") as f:
        f.write("\n" * torn + json.dumps(row, ensure_ascii=False) + "\n")


_ROWS: dict[str, tuple] = {}     # 记录文件 → (文件号, 读到哪, 读出来的行)
_ROWS_LOCK = threading.Lock()       # 页面的请求线程、和评审同时跑的门禁线程都会来读


def rows(path: Path) -> list[dict]:
    """记录文件里的全部行。同一个进程里记住读到哪，下次只读新加的；返回的列表只读，不要改它。"""
    with _ROWS_LOCK:
        return _rows(path)


def _rows(path: Path) -> list[dict]:
    try:
        st = Path(path).stat()
    except OSError:
        return []
    ino, at, out = _ROWS.get(str(path), (None, 0, []))
    if ino != st.st_ino or st.st_size < at:     # 换了文件或被截短：从头读
        at, out = 0, []
    out = list(out)     # 新的一份：别的线程手里拿着的旧列表不变
    if st.st_size > at:
        with open(path, "rb") as f:
            f.seek(at)
            chunk = f.read()
        whole = chunk.rfind(b"\n") + 1         # 最后没写完的半行留到下次
        for line in chunk[:whole].decode("utf-8", errors="replace").splitlines():
            try:
                out.append(json.loads(line))
            except ValueError:
                continue        # 断电时写了一半的行
        at += whole
    _ROWS[str(path)] = (st.st_ino, at, out)
    return out
