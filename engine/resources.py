"""读内存、限流记录，算同时能跑几条线；构建通道看的处理器负载也在这里读（规格 5.5，结构 7.3）。全机共用一个数。"""
import os
import subprocess
import time

import store

START = 3               # 起步几条线：写代码主要在等模型，不占处理器；人自己开几个会话也是一开就几个
FREE_ABOVE = 25         # 空闲内存高于这个百分比才加
FREE_BELOW = 15         # 空闲内存低于这个百分比才减
QUIET = 10 * 60         # 最近这么多秒没被限流才加
OBSERVE = 3 * 60        # 每次只变 1，变完观察这么多秒


def free_percent() -> int:
    """空闲内存的百分比；已经吃紧或读不到时按 0 算。"""
    try:
        out = subprocess.run(["/usr/sbin/sysctl", "-n", "kern.memorystatus_vm_pressure_level", "kern.memorystatus_level"],
                             stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, text=True).stdout.split()
        return int(out[1]) if out[0] == "1" else 0
    except (OSError, ValueError, IndexError):
        return 0


def load_percent() -> float:
    """处理器负载占核数的百分比（1 分钟平均）。"""
    return os.getloadavg()[0] * 100 / (os.cpu_count() or 2)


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
