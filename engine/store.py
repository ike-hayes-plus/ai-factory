"""状态文件的原子读写和加锁（规格 5.13）。所有状态都经这里落盘，模型不直接改。"""
import fcntl
import json
import os
import tempfile
import time
from contextlib import contextmanager
from pathlib import Path

HOME = Path(os.environ.get("FACTORY_HOME") or "~/.factory").expanduser()      # 全机共用的目录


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
        data = load(project, kind, key) or {"id": key}
        data.update(edit) if isinstance(edit, dict) else edit(data)
        save(project, kind, key, data)
        return data


def create(project: Path, kind: str, prefix: str, data: dict) -> str:
    """新建一项，编号接着已有的往下排。"""
    with locked(state(project) / kind):
        key = f"{prefix}-{len(list((state(project) / kind).glob('*.json'))) + 1:03d}"
        save(project, kind, key, {"id": key, **data})
        return key


def every(project: Path, kind: str) -> list[dict]:
    rows = [read_json(f) for f in sorted((state(project) / kind).glob("*.json"))]
    return [r for r in rows if isinstance(r, dict)]


def append(path: Path, row: dict) -> None:
    """往记录文件追加一行；上次断电只写了半行的，另起一行。"""
    path.parent.mkdir(parents=True, exist_ok=True)
    torn = path.is_file() and path.read_bytes()[-1:] not in (b"", b"\n")
    with open(path, "a", encoding="utf-8") as f:
        f.write("\n" * torn + json.dumps(row, ensure_ascii=False) + "\n")


def rows(path: Path) -> list[dict]:
    out = []
    for line in path.read_text(encoding="utf-8", errors="replace").splitlines() if path.is_file() else []:
        try:
            out.append(json.loads(line))
        except ValueError:
            continue        # 断电时写了一半的行
    return out
