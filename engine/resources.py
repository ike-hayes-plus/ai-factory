"""读内存、限流记录，算同时能跑几条线；构建通道看的处理器空闲也在这里读（规格 5.5，结构 7.3）。全机共用一个数。"""
import ctypes
import functools
import os
import subprocess
import sys
import time

import store

START = 3               # 起步几条线：写代码主要在等模型，不占处理器；人自己开几个会话也是一开就几个
FREE_ABOVE = 25         # 空闲内存高于这个百分比才加
FREE_BELOW = 15         # 空闲内存低于这个百分比才减
QUIET = 10 * 60         # 最近这么多秒没被限流才加
WINDOW = 10             # 处理器空闲看最近这么多秒的平均
OBSERVE = 3 * 60        # 每次只变 1，变完观察这么多秒


def free_percent() -> int:
    """空闲内存的百分比；系统报告急（级别 4）或读不到时按 0 算。
    级别 2 只是提醒：系统在压缩内存，可用的常常还有四成多，照百分比判断，不当成没内存。"""
    try:
        out = subprocess.run(["/usr/sbin/sysctl", "-n", "kern.memorystatus_vm_pressure_level", "kern.memorystatus_level"],
                             stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, text=True).stdout.split()
        return int(out[1]) if out[0] in ("1", "2") else 0
    except (OSError, ValueError, IndexError):
        return 0


@functools.cache
def container_memory() -> float:
    """测试的容器一共能用多少内存（GB）：Docker 报的总量留一成给它自己。没装、没开的返回 0。"""
    try:
        out = subprocess.run(["docker", "info", "--format", "{{.MemTotal}}"], stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, text=True, timeout=20).stdout
        return int(out) / 2 ** 30 * 0.9
    except (OSError, ValueError, subprocess.TimeoutExpired):
        return 0


def _ticks() -> tuple[int, int] | None:
    """开机以来处理器的（空闲, 全部）计数；读不到的返回 None。"""
    try:
        if sys.platform == "darwin":
            mach, got, size = ctypes.CDLL(None), (ctypes.c_uint * 4)(), ctypes.c_uint(4)       # 用户、系统、空闲、降了优先级的
            mach.mach_host_self.restype = ctypes.c_uint
            return (got[2], sum(got)) if mach.host_statistics(mach.mach_host_self(), 3, got, ctypes.byref(size)) == 0 else None
        with open("/proc/stat", encoding="ascii") as f:
            row = [int(x) for x in f.readline().split()[1:9]]
        return row[3] + row[4], sum(row)
    except (OSError, ValueError, IndexError, AttributeError):
        return None


_seen: list[tuple[float, int, int]] = []        # 这个进程看过的几次计数


def idle_percent() -> float:
    """处理器最近 WINDOW 秒实际空着的百分比。刚开始看、还不够一半时长的，和读不到的一样按 0 算。
    不看系统的负载数：它数的是排着的线程，编译和测试一下开几十个线程就顶得很高，处理器其实还空着。"""
    now, ticks = time.monotonic(), _ticks()
    if ticks is None:
        return 0
    if _seen and now - _seen[-1][0] > WINDOW:       # 隔了很久才又来看的，以前的不算
        _seen.clear()
    _seen.append((now, *ticks))
    while len(_seen) > 2 and now - _seen[1][0] >= WINDOW:
        _seen.pop(0)
    since, idle, total = _seen[0]
    if now - since < WINDOW / 2 or ticks[1] <= total:
        return 0
    return max(0, ticks[0] - idle) * 100 / (ticks[1] - total)


def limited() -> None:
    """记一笔：刚被模型限流了。"""
    store.HOME.mkdir(parents=True, exist_ok=True)
    (store.HOME / "limited").touch()


def decide(lines: int, since_change: float, free: int, since_limited: float, cores: int, full: bool = True) -> int:
    """线都占满了（有活等着）、内存宽裕、没被限流加 1；内存过紧或刚被限流减 1；夹在中间的不变。上限是核数的一半，下限是 1。
    不看处理器：吃处理器的是构建，由构建通道管（channels.py）；按处理器减线，构建一跑，写代码的线就全停了。
    空着线时不加：不然机器闲着时一路涨到上限，来活时一次派满。"""
    top = max(1, cores // 2)
    if since_change < OBSERVE:
        return min(top, lines)
    roomy, tight = full and free > FREE_ABOVE and since_limited > QUIET, free < FREE_BELOW or since_limited <= QUIET
    return max(1, min(top, lines + (1 if roomy else -1 if tight else 0)))


def capacity(busy: int = 0) -> int:
    """现在同时能跑几条线；busy 是已经占着的。减线不中断在跑的，只是结束后不补。"""
    f, now, cores = store.HOME / "lines.json", time.time(), os.cpu_count() or 2
    saved = store.read_json(f) or {"lines": START, "changed": now}
    if not f.exists():
        store.write_json(f, saved)
    flag = store.HOME / "limited"
    lines = decide(saved["lines"], now - saved["changed"], free_percent(),
                   now - flag.stat().st_mtime if flag.exists() else QUIET + 1, cores, busy >= saved["lines"])
    if lines != saved["lines"]:
        store.write_json(f, {"lines": lines, "changed": now})
    return lines
