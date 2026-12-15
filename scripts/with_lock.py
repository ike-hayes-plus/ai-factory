#!/usr/bin/env python3
"""拿到锁再执行命令，输出写进日志文件。项目门禁脚本用它给构建排队：

    python3 with_lock.py [选项] <锁文件> <日志文件> <命令> [参数 ...]

  --shared <文件>    同时拿这个文件的共享锁：几条道上的构建可以一起跑，用 --exclusive 换构件的命令和它们互斥
  --exclusive        独占 <锁文件>，等所有共享持有者结束；等待期间新来的排在它后面，不会一直等不到
  --min-free <百分比> 已有别的构建在跑时，空闲内存不低于它才开跑；没有别的构建在跑就不看内存
  --nice <数>        降低命令的 CPU 优先级，让给同时在跑的短任务

在项目根目录执行。排队的起止时间记进 .ai-factory/runtime/lock-wait/，引擎据此把排队时间从工单时限里扣掉。
"""
import argparse
import fcntl
import json
import os
import subprocess
import sys
import time
from pathlib import Path

POLL = 2


def opened(path: str):
    p = Path(path).expanduser()
    p.parent.mkdir(parents=True, exist_ok=True)
    return open(p, "a")


def grab(f, how: int) -> bool:
    """不等待地拿锁，拿不到返回 False。"""
    try:
        fcntl.flock(f, how | fcntl.LOCK_NB)
        return True
    except BlockingIOError:
        return False


def free_percent() -> int:
    """系统空闲内存的百分比；已经吃紧或取不到时按 0 算，等别的构建跑完。"""
    try:
        if sys.platform == "darwin":
            out = subprocess.run(["/usr/sbin/sysctl", "-n", "kern.memorystatus_vm_pressure_level", "kern.memorystatus_level"],
                                 stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, text=True).stdout.split()
            return int(out[1]) if out[0] == "1" else 0
        rows = dict(line.split(":", 1) for line in Path("/proc/meminfo").read_text().splitlines())
        return int(rows["MemAvailable"].split()[0]) * 100 // int(rows["MemTotal"].split()[0])
    except (OSError, ValueError, IndexError, KeyError):
        return 0


def ready_shared(shared, gate, min_free: int) -> bool:
    """试着拿共享锁。有独占的在等（占着 gate）就让它先来。"""
    if not grab(gate, fcntl.LOCK_EX):
        return False
    try:
        alone = grab(shared, fcntl.LOCK_EX)
        if not alone and min_free and free_percent() < min_free:
            return False
        return grab(shared, fcntl.LOCK_SH)
    finally:
        fcntl.flock(gate, fcntl.LOCK_UN)


def main() -> int:
    ap = argparse.ArgumentParser(usage=__doc__)
    ap.add_argument("--shared", default="")
    ap.add_argument("--exclusive", action="store_true")
    ap.add_argument("--min-free", type=int, default=0)
    ap.add_argument("--nice", type=int, default=0)
    ap.add_argument("lock")
    ap.add_argument("log")
    ap.add_argument("cmd", nargs=argparse.REMAINDER)
    a = ap.parse_args()
    start, mark = time.time(), None

    def wait(ready) -> None:
        nonlocal mark
        while not ready():
            if mark is None:
                mark = Path(".ai-factory/runtime/lock-wait") / f"{start:.3f}-{os.getpid()}.json"
                mark.parent.mkdir(parents=True, exist_ok=True)
                mark.write_text(json.dumps({"pid": os.getpid(), "start": start}))
            time.sleep(POLL)

    if a.exclusive:
        gate = opened(a.lock + ".gate")
        wait(lambda: grab(gate, fcntl.LOCK_EX))
    lock = opened(a.lock)
    wait(lambda: grab(lock, fcntl.LOCK_EX))
    if a.shared:
        shared, shared_gate = opened(a.shared), opened(a.shared + ".gate")
        wait(lambda: ready_shared(shared, shared_gate, a.min_free))
    if mark is not None:
        mark.write_text(json.dumps({"pid": os.getpid(), "start": start, "end": time.time()}))
    began = time.time()
    with open(a.log, "w") as log:
        rc = subprocess.run(a.cmd, stdout=log, stderr=subprocess.STDOUT,
                            preexec_fn=(lambda: os.nice(a.nice)) if a.nice else None).returncode
    print(f"[STEP] {Path(a.log).stem} {time.time() - began:.0f}", flush=True)     # 引擎记进运行记录，慢的时候知道慢在哪一步
    return rc


if __name__ == "__main__":
    sys.exit(main())
