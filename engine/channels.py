"""构建通道和合入通道：排队、占用、释放（规格 5.5）。全机共用。排队期间作业让出名额。"""
import fcntl
import hashlib
import os
import time
from contextlib import contextmanager
from pathlib import Path

import resources
import store
import watchdog

BUILD_LANES = 2     # 同时能跑几个构建
TIGHT = 15          # 空闲内存不到这个百分比时，一次只跑一个构建
OVERLOADED = 200    # 处理器负载超过核数的这么多倍（百分比）时，也一次只跑一个构建
POLL = 0.5
STALLED = "等内存"     # 排队记录里的记号：排在前面的这位占得到通道，只是在等机器腾出内存


def _grab(path: Path):
    path.parent.mkdir(parents=True, exist_ok=True)
    f = open(path, "a")
    try:
        fcntl.flock(f, fcntl.LOCK_EX | fcntl.LOCK_NB)
        return f
    except BlockingIOError:
        f.close()
        return None


def _ahead(queue: Path, me: Path) -> set[str]:
    """排在我前面、还活着的等待者要的通道。进程没了的排队记录顺手清掉。"""
    out: set[str] = set()
    for f in sorted(queue.glob("*.json")):
        if f.name >= me.name:
            break
        # 开机以前排上的：进程号可能已经是别人的了，不能拿来判断
        if float(f.stem.split("-", 1)[0]) < watchdog.booted() or not watchdog.alive(int(f.stem.rsplit("-", 1)[1])):
            f.unlink(missing_ok=True)
            continue
        out |= set(store.read_json(f) or [])
    return out


@contextmanager
def _channel(paths: list[Path], project: Path, job: str, ready=lambda: True, queue: str = ""):
    """先来先跑：排在前面的人要的通道，后来的不抢；前面的人用不了的通道（整批的不用留给工单的那条），后来的照用。
    只靠抢锁的话，工单一张接一张地来，整批的可能一直轮不上。"""
    waiting = store.HOME / "channels" / "queue" / (queue or paths[0].stem)
    waiting.mkdir(parents=True, exist_ok=True)
    me = waiting / f"{time.time():017.6f}-{os.getpid()}.json"
    store.write_json(me, [p.name for p in paths])
    held, since = None, 0.0
    try:
        while held is None:
            taken = _ahead(waiting, me)
            held = next(filter(None, map(_grab, (p for p in paths if p.name not in taken))), None)
            if held and not ready():        # 占到了但现在不该开始：放开接着等，排在后面的也不许趁这时进去
                held.close()
                held = None
                store.write_json(me, [p.name for p in paths] + [STALLED])
            elif STALLED in taken and held:     # 排在前面的在等机器腾出内存：它没进去，后来的也不进
                held.close()
                held = None
            if held is None:
                if not since and job and not (store.load(project, "jobs", job) or {}).get("concurrent"):
                    # 开始排队：让出名额。和评审同时跑的整批门禁不让：评审会话还在用这个名额
                    since = time.time()
                    store.change(project, "jobs", job, {"holds_slot": False, "waiting_since": since, "waiter": os.getpid()})
                time.sleep(POLL)
    finally:
        me.unlink(missing_ok=True)
    if since:
        store.change(project, "jobs", job, lambda j: j.update(
            holds_slot=True, waiting_since=0, waited=j.get("waited", 0) + time.time() - since, deadline=time.time() + 300))
    try:
        yield int(Path(held.name).stem.rsplit("-", 1)[-1]) if Path(held.name).stem.rsplit("-", 1)[-1].isdigit() else 0     # 占到的是第几条
    finally:
        held.close()


def build(project: Path, job: str = "", heavy: bool = False):
    """heavy 是整批的构建和测试，又长又重：留一条通道不给它用，工单的不用排在它后面。"""
    lanes = [store.HOME / f"channels/build-{i}.lock" for i in range(BUILD_LANES)]

    def roomy() -> bool:
        """内存够、机器不过载，或者没有别的构建在跑。吃紧时再挤一个进去，两个都会慢，还会把测试拖到超时。"""
        if resources.free_percent() > TIGHT and resources.load_percent() < OVERLOADED:
            return True
        others = [f for f in map(_grab, lanes) if f]        # 自己占着的那条再占不上；别的都占得上就是没人在跑
        for f in others:
            f.close()
        return len(others) == len(lanes) - 1
    return _channel(lanes[:max(1, BUILD_LANES - 1)] if heavy else lanes, project, job, roomy, "build")


def merge(project: Path, job: str = ""):
    """同一个项目一次只让一批合入。"""
    name = hashlib.sha256(str(Path(project).resolve()).encode()).hexdigest()[:12]
    return _channel([store.HOME / f"channels/merge-{name}.lock"], project, job)
