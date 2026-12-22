"""读机器负载、内存、限流记录，算同时能跑几条线（规格 5.5，结构 7.3）。全机共用一个数。"""
import os
import subprocess
import sys
import time
from pathlib import Path

import store

START = 1               # 起步几条线
LOAD_BELOW = 70         # 处理器负载低于这个百分比才加
FREE_ABOVE = 25         # 空闲内存高于这个百分比才加
LOAD_ABOVE = 85         # 处理器负载高于这个百分比才减；夹在中间的保持，免得构建一跑负载上来线就减、跑完又加
FREE_BELOW = 15         # 空闲内存低于这个百分比才减
QUIET = 10 * 60         # 最近这么多秒没被限流才加
OBSERVE = 5 * 60        # 每次只变 1，变完观察这么多秒


def free_percent() -> int:
    """空闲内存的百分比；已经吃紧或读不到时按 0 算。"""
    try:
        if sys.platform == "darwin":
            out = subprocess.run(["/usr/sbin/sysctl", "-n", "kern.memorystatus_vm_pressure_level", "kern.memorystatus_level"],
                                 stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, text=True).stdout.split()
            return int(out[1]) if out[0] == "1" else 0
        rows = dict(line.split(":", 1) for line in Path("/proc/meminfo").read_text().splitlines())
        return int(rows["MemAvailable"].split()[0]) * 100 // int(rows["MemTotal"].split()[0])
    except (OSError, ValueError, IndexError, KeyError):
        return 0


def load_percent() -> float:
    """处理器负载占核数的百分比（1 分钟平均）。"""
    return os.getloadavg()[0] * 100 / (os.cpu_count() or 2)


def limited() -> None:
    """记一笔：刚被模型限流了。"""
    store.HOME.mkdir(parents=True, exist_ok=True)
    (store.HOME / "limited").touch()


def decide(lines: int, since_change: float, load: float, free: int, since_limited: float, cores: int, full: bool = True) -> int:
    """线都占满了（有活等着）且三条都宽裕加 1；负载过高、内存过紧或刚被限流减 1；夹在中间的不变。上限是核数的一半，下限是 1。
    空着线时不加：不然机器闲着时一路涨到上限，来活时一次派满。"""
    if since_change < OBSERVE:
        return lines
    roomy = full and load < LOAD_BELOW and free > FREE_ABOVE and since_limited > QUIET
    tight = load > LOAD_ABOVE or free < FREE_BELOW or since_limited <= QUIET
    return max(1, min(cores // 2, lines + (1 if roomy else -1 if tight else 0)))


def capacity(busy: int = 0) -> int:
    """现在同时能跑几条线；busy 是已经占着的。减线不中断在跑的，只是结束后不补。"""
    f, now, cores = store.HOME / "lines.json", time.time(), os.cpu_count() or 2
    saved = store.read_json(f) or {"lines": START, "changed": now}
    if not f.exists():
        store.write_json(f, saved)
    flag = store.HOME / "limited"
    lines = decide(saved["lines"], now - saved["changed"], load_percent(), free_percent(),
                   now - flag.stat().st_mtime if flag.exists() else QUIET + 1, cores, busy >= saved["lines"])
    if lines != saved["lines"]:
        store.write_json(f, {"lines": lines, "changed": now})
    return lines
