#!/usr/bin/env python3
"""拿到锁再执行命令，输出写进日志文件。项目门禁脚本用它给构建排队：

    python3 with_lock.py [选项] <锁文件> <日志文件> <命令> [参数 ...]

先来先跑：每条道有一份排队名单（<锁文件>.line/，一个排队的一张票），前面还有人等就不拿锁。名下的进程没了，票自动作废。

  --owner <进程号>    票记在这个进程名下，不写就是自己。一次门禁分几步的用它：后面的步骤沿用第一步开始排队的时间
  --keep              跑完不退票，道留给名下的下一步；名下的进程结束，或下一步不带它，才让给别人
  --ahead-of <锁文件> 趁着在那条道上排队，先在这条道上跑这个命令：先在那边占好位置（不挡别人），
                      那边轮到自己了、这边还没开跑，就不跑了，退出码 75
  --shared <文件>     同时拿这个文件的共享锁：几条道上的构建可以一起跑，也据此知道有没有别的构建在跑
  --spare <文件>      自己的道轮不到时，这个锁空着、也没有人在排它，就借来用；给"短任务借用空着的长任务道"用
  --min-free <百分比> 已有别的构建在跑时，空闲内存不低于它才开跑；没有别的构建在跑就不看内存
  --nice <数>         降低命令的 CPU 优先级，让给同时在跑的短任务

在项目根目录执行。排队的起止时间记进 .ai-factory/runtime/lock-wait/，引擎据此把排队时间从工单时限里扣掉。
"""
from __future__ import annotations

import argparse
import fcntl
import json
import os
import subprocess
import sys
import time
from pathlib import Path

POLL = 2
TURN_CAME = 75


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


def ready_shared(shared, min_free: int) -> bool:
    """试着拿共享锁；别的构建在跑、空闲内存又不够时不拿。"""
    if not grab(shared, fcntl.LOCK_EX) and min_free and free_percent() < min_free:
        return False
    return grab(shared, fcntl.LOCK_SH)


# ---------- 排队名单 ----------
def born(pid: int) -> str:
    """进程的启动时间，和进程号一起认人（进程号会重复使用）；进程不在了返回空。"""
    return subprocess.run(["ps", "-o", "lstart=", "-p", str(pid)], stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
                          text=True, env={**os.environ, "LC_ALL": "C", "TZ": "UTC"}).stdout.strip()


def line_of(lock: str) -> Path:
    return Path(lock + ".line").expanduser()


def read_ticket(f: Path) -> dict | None:
    try:
        return json.loads(f.read_text())
    except (OSError, ValueError):
        return None


def waiting_in(lock: str) -> list[tuple[float, str]]:
    """名单上在等的（时间，进程号）；名下进程已经不在的顺手清掉。"""
    out = []
    for f in line_of(lock).glob("[0-9]*"):
        t = read_ticket(f)
        if t is None:
            continue
        if not t["born"] or t["born"] != born(int(f.name)):
            f.unlink(missing_ok=True)
        elif t["waiting"]:
            out.append((t["since"], f.name))
    return out


class Ticket:
    """一条道上的一张票；同一个进程名下的沿用原来的排队时间。"""

    def __init__(self, lock: str, owner: int) -> None:
        self.lock, self.file, self.born = lock, line_of(lock) / str(owner), born(owner)
        old = read_ticket(self.file)
        self.since = old["since"] if old and old["born"] == self.born else time.time()

    def put(self, waiting: bool) -> None:
        """waiting=False 只占位置，不挡别人。"""
        self.file.parent.mkdir(parents=True, exist_ok=True)
        tmp = self.file.with_name(f".{self.file.name}")
        tmp.write_text(json.dumps({"since": self.since, "born": self.born, "waiting": waiting}))
        tmp.replace(self.file)

    def drop(self) -> None:
        self.file.unlink(missing_ok=True)

    def first(self) -> bool:
        """前面没有别人在等。"""
        return all(w >= (self.since, self.file.name) for w in waiting_in(self.lock))

    def could_start(self) -> bool:
        """轮到自己，而且道空着。"""
        if not self.first():
            return False
        with opened(self.lock) as f:
            return grab(f, fcntl.LOCK_SH)


def borrow(path: str):
    """借用别的道：空着、没有主人在排队才拿，返回锁文件；借不到返回 None。"""
    if waiting_in(path):
        return None
    lock = opened(path)
    if grab(lock, fcntl.LOCK_EX):
        return lock
    lock.close()
    return None


class TurnCame(Exception):
    """--ahead-of 的那条道上轮到自己了。"""


def main() -> int:
    ap = argparse.ArgumentParser(usage=__doc__)
    ap.add_argument("--owner", type=int, default=os.getpid())
    ap.add_argument("--keep", action="store_true")
    ap.add_argument("--ahead-of", default="")
    ap.add_argument("--shared", default="")
    ap.add_argument("--spare", default="")
    ap.add_argument("--min-free", type=int, default=0)
    ap.add_argument("--nice", type=int, default=0)
    ap.add_argument("lock")
    ap.add_argument("log")
    ap.add_argument("cmd", nargs=argparse.REMAINDER)
    a = ap.parse_args()
    start = time.time()
    mark = Path(".ai-factory/runtime/lock-wait") / f"{start:.3f}-{os.getpid()}.json"
    ticket, place = Ticket(a.lock, a.owner), Ticket(a.ahead_of, a.owner) if a.ahead_of else None
    if place:
        place.put(waiting=False)
    ticket.put(waiting=True)

    def wait(ready) -> None:
        while True:
            if place and place.could_start():
                raise TurnCame
            if ready():
                return
            if not mark.exists():
                mark.parent.mkdir(parents=True, exist_ok=True)
                mark.write_text(json.dumps({"pid": os.getpid(), "start": start}))
            time.sleep(POLL)

    def waited() -> None:
        if mark.exists():
            mark.write_text(json.dumps({"pid": os.getpid(), "start": start, "end": time.time()}))

    held = [opened(a.lock)]       # 锁文件开着锁才在，拿到的那个一直留到命令跑完

    def lane() -> bool:
        if ticket.first() and grab(held[0], fcntl.LOCK_EX):
            return True
        if a.spare and (other := borrow(a.spare)):
            held.append(other)
            ticket.drop()         # 用的是别的道，自己这条不占着
            return True
        return False

    try:
        wait(lane)
        if a.shared:
            shared = opened(a.shared)
            wait(lambda: ready_shared(shared, a.min_free))
        waited()
        began = time.time()
        with open(a.log, "w") as log:
            rc = subprocess.run(a.cmd, stdout=log, stderr=subprocess.STDOUT,
                                preexec_fn=(lambda: os.nice(a.nice)) if a.nice else None).returncode
        print(f"[STEP] {Path(a.log).stem} {time.time() - began:.0f}", flush=True)     # 引擎记进运行记录，慢的时候知道慢在哪一步
        return rc
    except TurnCame:
        waited()
        return TURN_CAME
    finally:
        if not a.keep:
            ticket.drop()


if __name__ == "__main__":
    sys.exit(main())
