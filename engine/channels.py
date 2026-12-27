"""构建通道和合入通道：排队、占用、释放（规格 5.5）。全机共用。排队期间作业让出名额。"""
import fcntl
import hashlib
import os
import subprocess
import sys
import threading
import time
from contextlib import ExitStack, contextmanager, nullcontext
from pathlib import Path

import config
import resources
import store
import watchdog

def _default_lanes() -> int:
    """同时能跑几个构建：每 4 个核、每 8G 内存一条，至少一条。全机可在 ~/.factory/service.json 的 lanes 里改。"""
    try:
        memory = int(subprocess.run(["sysctl", "-n", "hw.memsize"], stdout=subprocess.PIPE, text=True, timeout=5).stdout.strip()) >> 30
    except (OSError, ValueError, subprocess.SubprocessError):
        memory = 8
    return max(1, min((os.cpu_count() or 2) // 4, memory // 8))


BUILD_LANES = int((store.read_json(store.HOME / "service.json") or {}).get("lanes") or _default_lanes())
TIGHT = 15          # 空闲内存不到这个百分比时，一次只跑一个构建
ALONE_SECONDS = 600      # 要独自跑的最多等多久
BUSY = 20           # 处理器空闲不到这个百分比时，不再放构建进来（没有别的在跑的除外）
POLL = 0.5
STALLED = "等着"       # 排队记录里的记号：排在前面的这位占得到通道，只是在等机器腾出内存、或等换构件的命令跑完
CROWDED = "等容器内存"     # 排队记录里的记号：在跑的测试起的容器快把容器能用的内存占满了，它的放不下。不起容器的不用跟着等
NEEDS = "容器要 "       # 排队记录里的记号：它的测试起的容器要占多少内存（GB），写在后面
SPARE = "空到 "       # 排队记录里的记号：这位在等别人跑完，后面写着预计什么时候等得到（时间戳）


class Cancelled(BaseException):
    """这一轮检查不用再跑了：代码马上要改，跑完也作废。"""


_here = threading.local()       # 这个线程里跑的检查，听谁的停


@contextmanager
def cancellable(stop: threading.Event):
    """这段时间里本线程的检查，stop 一亮就停：在排队的不排了，在跑的命令停掉，抛出 Cancelled。"""
    _here.stop = stop
    try:
        yield
    finally:
        _here.stop = None


def cancelled() -> bool:
    stop = getattr(_here, "stop", None)
    return bool(stop and stop.is_set())


def _artifacts(producer: Path) -> tuple[Path, Path]:
    """一个项目装进本机仓库的构件的锁：构建拿共享锁，它的合入后命令拿独占锁；闸门是合入后命令占着等的，新来的构建排在它后面。
    按产出构件的项目分开：一个项目换构件，只挡读它构件的项目（它自己、[[uses]] 里写了它的），别的项目照跑。"""
    key = _key(producer)
    return store.HOME / "channels" / f"artifacts-{key}.lock", store.HOME / "channels" / f"artifacts-gate-{key}.lock"


def _grab(path: Path, mode: int = fcntl.LOCK_EX):
    path.parent.mkdir(parents=True, exist_ok=True)
    f = open(path, "a")
    try:
        fcntl.flock(f, mode | fcntl.LOCK_NB)
        return f
    except BlockingIOError:
        f.close()
        return None


def waiting(queue: Path | None = None, low: bool = True) -> list[Path]:
    """还活着的排队记录（不给目录是等构建通道的），先到的在前。进程没了的顺手清掉。low 是算不算兜底的（每日检查）。
    记录的名字是“优先级 名次-进程号”：正在合入的 0 最先（全队都在等它），交付路径上的（工单、整批门禁）是 1，兜底的 2 最后，同一级按名次（见 _channel）。"""
    out = []
    for f in sorted((queue or store.HOME / "channels" / "queue" / "build").glob("*.json")):
        # 开机以前排上的：进程号可能已经是别人的了，不能拿来判断
        if _written(f) < watchdog.booted() or not watchdog.alive(int(f.stem.rsplit("-", 1)[1])):
            f.unlink(missing_ok=True)
        elif low or not f.name.startswith("2"):
            out.append(f)
    return out


def _written(f: Path) -> float:
    """排队记录是什么时候写的；刚被它的主人删掉的按 0 算。"""
    try:
        return f.stat().st_mtime
    except FileNotFoundError:
        return 0


def _need(wants: list[str]) -> float:
    return next((float(w.removeprefix(NEEDS)) for w in wants if w.startswith(NEEDS)), 0)


def _ahead(queue: Path, me: Path, seconds: float = 0, memory: float = 0, room=lambda wants: False, due=lambda wants: False) -> set[str]:
    """排在我前面的等待者要的通道。前面有在等别人跑完的，而我不会让它更晚开始，它和排在它后面的就都不算挡着我，机器别空着。
    两种情况不会让它更晚（照 Slurm 的 backfill）：我预计要 seconds 秒，赶得及在那之前跑完；
    或者它等的是容器内存，等到它放得下的时候我还在跑也照样放得下（room）。
    等容器内存的，连同排在它后面也要起容器的，都不挡不起容器的（memory 是 0）：它们有空通道也进不去。
    前面那位的内存刚腾出来（due）、自己还没来得及看见的：它写的“预计空到几点”是腾出来之前的，不能拿来插队，让它先进。"""
    taken: set[str] = set()
    crowded = False
    for f in waiting(queue):
        if f.name >= me.name:
            break
        wants = store.read_json(f) or []
        if memory and CROWDED in wants and due(wants):
            taken |= set(wants)
            continue
        if seconds and any(w.startswith(SPARE) and time.time() + seconds <= float(w.removeprefix(SPARE)) for w in wants):
            break
        crowded = crowded or CROWDED in wants
        if memory and CROWDED in wants and room(wants):
            break
        if memory or not (crowded and _need(wants)):
            taken |= set(wants)
    return taken


def _until(lane: Path) -> Path:
    """占着这条通道的构建预计什么时候跑完，记在哪。"""
    return lane.with_suffix(".until")


def _memory(lane: Path) -> Path:
    """占着这条通道的构建，它的测试起的容器最多占多少内存（GB），记在哪。"""
    return lane.with_suffix(".memory")


def _backstop(project: Path, job: str) -> bool:
    """每日检查是兜底：排队排在交付后面，也不占住全部通道。"""
    return bool(job) and (store.load(project, "jobs", job) or {}).get("kind") == "daily"


@contextmanager
def _channel(paths: list[Path], project: Path, job: str, ready=lambda lane: "", queue: str = "", seconds: float = 0, spare=lambda why: 0.0, memory: float = 0, room=lambda wants: False, due=lambda wants: False):
    """名次是到的时间加预计要跑多久（seconds）：一样长的先来先跑，短的可以插到长的前面；长的最多被晚到不超过它自己用时的插队，不会一直轮不上。
    排在前面的人要的通道，后来的不抢；前面的人用不了的通道（整批的不用留给工单的那条），后来的照用。
    只靠抢锁的话，工单一张接一张地来，整批的可能一直轮不上。
    ready 在占到通道后问现在能不能开始：能就返回空，不能就返回在等什么的记号；spare 说预计什么时候等得到；room、due 见 _ahead。"""
    line = store.HOME / "channels" / "queue" / (queue or paths[0].stem)
    line.mkdir(parents=True, exist_ok=True)
    level = 2 if _backstop(project, job) else 0 if job and (store.load(project, "jobs", job) or {}).get("merging") else 1
    me = line / f"{level}{time.time() + seconds:017.6f}-{os.getpid()}.json"
    wants = [p.name for p in paths] + ([f"{NEEDS}{memory}"] if memory else [])
    store.write_json(me, wants)
    held, since = None, 0.0
    try:
        while held is None:
            if cancelled():
                raise Cancelled
            taken = _ahead(line, me, seconds, memory, room, due)
            held = next(filter(None, map(_grab, (p for p in paths if p.name not in taken))), None)
            if held and {STALLED, CROWDED} & taken:       # 排在前面的在等内存或等换构件的：它没进去，后来的也不进
                held.close()
                held = None
            elif held and (why := ready(Path(held.name))):        # 占到了但现在不该开始：放开接着等，排在后面的也不许趁这时进去
                held.close()
                held = None
                store.write_json(me, wants + [why] + ([f"{SPARE}{end:.0f}"] if (end := spare(why)) else []))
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


@contextmanager
def build(project: Path, job: str = "", heavy: bool = False, alone: bool = False, seconds: float = 0, memory: float = 0):
    """heavy 是整批的构建和测试，又长又重：留一条通道不给它用，工单的不用排在它后面。正在合入的例外，全队都在等它，哪条空着都能用。
    alone 是没过以后原样再跑的：等别的构建都跑完，占住全部通道独自跑，机器忙造成的超时和偶发失败不会再撞上一次。最多等 ALONE_SECONDS。
    每日检查不独自跑：它一跑几十分钟，占住全部通道别的批次就都停下了。
    seconds 是预计要跑多久，排队用。
    memory 是它的测试起的容器最多占多少内存（GB）：和在跑的加起来超过容器能用的就等。看声明的数，不看此刻剩多少：
    刚放进去的还没起容器，那时看着是空的（照 Kubernetes 按 requests 调度）。
    跑的期间拿着构件的共享锁：合入后命令换装到本机仓库（~/.m2 这类）的构件时，别的项目不会读到装了一半的。"""
    lanes = [store.HOME / f"channels/build-{i}.lock" for i in range(BUILD_LANES)]
    shared: list = []
    since, alone = time.time(), alone and not _backstop(project, job)
    merging = bool(job and (store.load(project, "jobs", job) or {}).get("merging"))
    # 独自跑的等太久就不再等全部跑完（别人可能正跑几十分钟的全量检查，而它可能占着合入通道）：电脑有空、内存放得下就跑
    single = lambda: alone and time.time() - since < ALONE_SECONDS

    def release(files: list) -> None:
        for f in files:
            f.close()
        files.clear()

    def roomy() -> bool:
        """内存够、处理器还有空，或者没有别的构建在跑。吃紧时再挤一个进去，两个都会慢，还会把测试拖到超时。"""
        if not single() and resources.free_percent() > TIGHT and resources.idle_percent() > BUSY:
            return True
        others = [f for f in map(_grab, lanes) if f]        # 自己占着的那条再占不上；别的都占得上就是没人在跑
        empty = len(others) == len(lanes) - 1
        if single() and empty:
            shared.extend(others)       # 占到跑完，后来的进不来
        else:
            release(others)
        return empty

    def running(mine: Path | None = None) -> list[tuple[float, float, str]]:
        """在跑的别的构建：（预计什么时候完，容器最多占多少内存，占着哪条通道）。
        过了预计时间还没完的，超了多久就当还要多久：照旧拿过去的时刻算，谁都赶不及先进，机器就一直空着。"""
        found, now = [], time.time()
        for lane in lanes:
            if lane == mine:
                continue
            if f := _grab(lane):
                f.close()
            else:
                until = store.read_json(_until(lane)) or 0
                found.append((now + (now - until) if 0 < until < now else until, store.read_json(_memory(lane)) or 0, lane.name))
        return found

    def fits(used: float) -> bool:
        """容器的内存放得下，或者没有别的容器在跑（一个就超的也得让它跑）。"""
        total = resources.container_memory() if memory and used else 0
        return not total or used + memory <= total

    def spare(why: str) -> float:
        """预计什么时候等得到：要独自跑的等全部跑完，等容器内存的等到腾得出它要的。在跑的有一个说不准的就当没有空。"""
        busy = sorted(running())
        if not busy or not busy[0][0] or not (single() or why == CROWDED):
            return 0
        if single():
            return min(busy[-1][0], since + ALONE_SECONDS)
        used = sum(m for _, m, _ in busy)
        for until, m, _ in busy:
            used -= m
            if fits(round(used, 3)):
                return until
        return 0

    def room(wants: list[str]) -> bool:
        """前面那位在等容器内存：等到它放得下的时候，我还在跑，内存照样放得下我们两个，它也还有通道可占。"""
        busy, need = sorted(running()), _need(wants)
        if alone or not busy or not busy[0][0]:
            return False
        total, used, left = resources.container_memory(), sum(m for _, m, _ in busy), {name for _, _, name in busy}
        for _, m, name in busy:
            used -= m
            left.discard(name)
            if not used or round(used + need, 3) <= total:
                return round(used + need + memory, 3) <= total and len(set(wants) & {p.name for p in lanes} - left) > 1
        return False

    def due(wants: list[str]) -> bool:
        """前面那位在等容器内存，而现在已经放得下它了。"""
        used = sum(m for _, m, _ in running())
        return not used or round(used + _need(wants), 3) <= resources.container_memory()

    def ready(lane: Path) -> str:
        if not roomy():
            return STALLED
        if not single() and not fits(sum(m for _, m, _ in running(lane))):
            return CROWDED
        got = _share(project)
        if got is None:
            release(shared)
            return STALLED
        shared.extend(got)
        store.write_json(_until(lane), time.time() + seconds if seconds else 0)
        store.write_json(_memory(lane), memory)      # 离开队伍之前记好，后来的才算得到
        return ""
    try:
        with _channel(lanes[:max(1, BUILD_LANES - 1)] if heavy and not merging else lanes, project, job, ready, "build", seconds, spare, memory, room, due) as lane:
            yield lane
    finally:
        release(shared)


def _share(project: Path) -> list | None:
    """拿这个项目读得到的构件（它自己的、[[uses]] 里的项目的）的共享锁；有一个在换（占着闸门）就都不拿，返回 None。"""
    held = []
    for producer in config.producers(project):
        lock, gate = _artifacts(producer)
        door = _grab(gate)
        f = _grab(lock, fcntl.LOCK_SH) if door else None
        if door:
            door.close()
        if not f:
            for h in held:
                h.close()
            return None
        held.append(f)
    return held


@contextmanager
def reading(project: Path, job: str = ""):
    """不排构建通道、但也要读本机仓库里构件的命令（静态检查、范围命令、评审运行项目）：等换构件的跑完再开始。"""
    told, since = 0.0, time.time()
    while (held := _share(project)) is None:
        if job and time.time() - told > 30:       # 等的时候报动静，不被看门狗当成失联；等的时间不算进会话的时限
            store.change(project, "jobs", job, lambda j: j.update(
                deadline=time.time() + 300, waiting_since=j.get("waiting_since") or (time.time() if told else since)))      # 报动静的会把已经等的结掉
            told = time.time()
        time.sleep(POLL * 4)
    if job and told:
        store.change(project, "jobs", job, lambda j: j.update(
            waited=j.get("waited", 0) + (time.time() - j["waiting_since"] if j.get("waiting_since") else 0), waiting_since=0))
    try:
        yield
    finally:
        for f in held:
            f.close()


@contextmanager
def exclusive(project: Path, job: str, beat):
    """换构件的命令：先占这个项目的闸门（读它构件的构建进不去），再等它们在跑的都结束，独占着跑。"""
    lock, gate = _artifacts(project)
    with _channel([gate], project, job, queue=gate.stem):
        told = 0.0
        while not (f := _grab(lock)):
            if time.time() - told > 30:
                beat()
                told = time.time()
            time.sleep(POLL * 4)
        try:
            yield
        finally:
            f.close()


@contextmanager
def number():
    """评审把项目运行起来时用的号（FACTORY_LANE）：和构建通道的号、别的项目同时在运行的都不重，免得抢同一个端口。"""
    for i in range(64):
        f = _grab(store.HOME / "channels" / f"run-{i}.lock")
        if f:
            try:
                yield BUILD_LANES + 1 + i
            finally:
                f.close()
            return
    raise RuntimeError("同时运行的项目超过 64 个")


class _Taken(Exception):
    """正在合入的那批把我带上了。"""


BOARD_SECONDS = 60      # 排第二的最多等前一批多久变完基，等不到就按老办法排队


@contextmanager
def enlist(project: Path, entry: dict):
    """登记“我评审过、验过了，在等合入”：正在合入的那批可以把我叠上去一起验（deliver._gather）。只在等着、工作间没人动的时候登记着；
    进程没了，登记跟着作废（见 waiting）。返回登记的文件。"""
    line = store.HOME / "channels" / f"ready-{_key(project)}"
    line.mkdir(parents=True, exist_ok=True)
    me = line / f"{time.time():017.6f}-{os.getpid()}.json"
    store.write_json(me, entry)
    try:
        yield me
    finally:
        me.unlink(missing_ok=True)


def enlisted(project: Path) -> list[tuple[Path, dict]]:
    """现在有哪些批次在等合入，先到的在前。"""
    return [(f, e) for f in waiting(store.HOME / "channels" / f"ready-{_key(project)}") if (e := store.read_json(f))]


@contextmanager
def merge(project: Path, job: str = "", ahead=None, landed=lambda tip: False):
    """同一个项目一次只让一批合入，它可以带上几批一起验、一起合（publish 的 mates 是带上了哪几个作业）。没被带上的，排第二的不干等：前面的变完基，就叠在它们上面先验（ahead(前面的提交, 登记自己提交的函数)），
    前面的合进去了（landed）接着验完，没合进去的马上停掉（照 GitLab 的合并列车，同时最多两拨在验）。
    先占“下一个”的位置，轮到自己合入、或被带上了才让出来，后面的再叠上来。给出登记自己变基后提交的函数，后面的照它叠。"""
    head = store.HOME / f"channels/merge-{_key(project)}.lock"
    note, guard = head.with_suffix(".json"), threading.Lock()
    mine, held = "", []

    def publish(tip: str, mates=()) -> None:
        nonlocal mine
        with guard:
            mine = tip
            if held:
                store.write_json(note, {"tip": tip, "mates": list(mates)})

    def told() -> str:
        """前面的变完基的提交；已经把我带上了的，不用我再叠上去验，让出位置等它合。"""
        said = store.read_json(note) or {}
        if job and job in (said.get("mates") or ()):
            raise _Taken
        return said.get("tip", "")

    def take() -> bool:
        with guard:
            if not held and (f := _grab(head)):
                held.append(f)
                store.write_json(note, {"tip": mine})       # 上一批登记的作废
        return bool(held)

    with ExitStack() as seat:
        seat.enter_context(_channel([head.with_name(f"next-{_key(project)}.lock")], project, job))
        tip, since = "", time.time()
        try:
            while ahead and not take() and time.time() - since < BOARD_SECONDS and not (tip := told()):
                time.sleep(POLL)
        except _Taken:
            seat.close()
        if job and (tip or held):
            store.change(project, "jobs", job, {"merging": True})       # 它排构建通道时排最前
        if tip and not held:
            stop, done = threading.Event(), threading.Event()

            def watch() -> None:
                while not done.wait(POLL):
                    if take():
                        seat.close() if landed(tip) else stop.set()
                        return
            watcher = threading.Thread(target=watch, daemon=True)
            watcher.start()
            try:
                with cancellable(stop):
                    ahead(tip, publish)
            except Cancelled:
                pass
            finally:
                done.set()
                watcher.join()
                if sys.exc_info()[0] and held:
                    held[0].close()
        with nullcontext() if held else _channel([head], project, job):
            try:
                if not held:
                    store.write_json(note, {"tip": mine})
                    held.append(None)
                    if job:
                        store.change(project, "jobs", job, {"merging": True})
                seat.close()
                yield publish
            finally:
                if job:
                    store.change(project, "jobs", job, {"merging": False})
                store.write_json(note, {"tip": ""})
                if held[0]:
                    held[0].close()


def landing(project: Path, job: str = ""):
    """动主分支的那几秒，谁都要占。再验不占它：只改工厂文档的不用等别人再验完。"""
    return _channel([store.HOME / f"channels/landing-{_key(project)}.lock"], project, job)


def compared(project: Path, job: str = ""):
    """和主分支对照用的工作间，一次只给一批用，前面那批可能在里面测十几分钟：和等通道一样让出名额、算排队，不被看门狗当成失联停掉。"""
    return _channel([store.state(project) / "worktrees/.baseline/.lock"], project, job, queue=f"baseline-{_key(project)}")


def _key(project: Path) -> str:
    return hashlib.sha256(str(Path(project).resolve()).encode()).hexdigest()[:12]
