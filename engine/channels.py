"""构建通道和合入通道：排队、占用、释放（规格 5.2）。全机共用。排队期间作业让出名额。"""
import fcntl
import hashlib
import os
import time
from contextlib import contextmanager
from pathlib import Path

import store

BUILD_LANES = 2     # 同时能跑几个构建
POLL = 0.5


def _grab(path: Path):
    path.parent.mkdir(parents=True, exist_ok=True)
    f = open(path, "a")
    try:
        fcntl.flock(f, fcntl.LOCK_EX | fcntl.LOCK_NB)
        return f
    except BlockingIOError:
        f.close()
        return None


@contextmanager
def _channel(paths: list[Path], project: Path, job: str):
    held, since = None, 0.0
    while held is None:
        held = next(filter(None, map(_grab, paths)), None)
        if held is None:
            if not since and job:       # 开始排队：让出名额
                since = time.time()
                store.change(project, "jobs", job, {"holds_slot": False, "waiting_since": since, "waiter": os.getpid()})
            time.sleep(POLL)
    if since:
        store.change(project, "jobs", job, lambda j: j.update(
            holds_slot=True, waiting_since=0, waited=j.get("waited", 0) + time.time() - since, deadline=time.time() + 300))
    try:
        yield
    finally:
        held.close()


def build(project: Path, job: str = ""):
    return _channel([store.HOME / f"channels/build-{i}.lock" for i in range(BUILD_LANES)], project, job)


def merge(project: Path, job: str = ""):
    """同一个项目一次只让一批合入。"""
    name = hashlib.sha256(str(Path(project).resolve()).encode()).hexdigest()[:12]
    return _channel([store.HOME / f"channels/merge-{name}.lock"], project, job)
