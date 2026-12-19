"""时限检查、失联处置、清掉遗留进程（规格 5.5、6.7，结构 7.6）。"""
import os
import signal
import time
from pathlib import Path

import questions
import store

STRIKES = 3     # 同一个批次或需求连续被处置几次就不再自动重来，问用户
BACK = {"requirement": ("requirements", "new"), "design": ("requirements", "confirmed"), "check": ("requirements", "checking"),
        "batch": ("batches", "ready"), "apply": ("batches", "held")}     # 作业被处置后，它做的东西回到哪个状态等着重新派


def alive(pid) -> bool:
    try:
        pid = int(pid)
        try:
            if os.waitpid(pid, os.WNOHANG)[0] == pid:       # 是本进程起的、已经结束：收掉，不然它一直像是还在
                return False
        except ChildProcessError:
            pass
        os.kill(pid, 0)
        return True
    except (OSError, TypeError, ValueError):
        return False


def living(pids: list) -> list:
    return [p for p in pids if alive(p)]


def stop(pids: list) -> None:
    """结束这些进程和它们各自起的进程，确认都没了才返回。"""
    for sig, grace in ((signal.SIGTERM, 5), (signal.SIGKILL, 5)):
        for pid in pids:
            try:
                os.killpg(int(pid), sig)
            except (OSError, TypeError, ValueError):
                pass
        end = time.time() + grace
        while any(alive(p) for p in pids) and time.time() < end:
            time.sleep(0.1)


def sweep(project: Path) -> list[str]:
    """过一遍在跑的作业：进程没了的、超过时限的，连它起的进程一起结束干净，把活交还，等重新派。返回处置了哪些。"""
    handled = []
    for j in store.every(project, "jobs"):
        if j["state"] != "running":
            continue
        gone, late = not alive(j.get("pid")), not j.get("waiting_since") and time.time() > j.get("deadline", float("inf"))
        if not (gone or late):
            continue
        stop([j["pid"], *j.get("children", [])])
        why = f"{j['kind']} 作业{'进程没了' if gone else '超过时限没有动静'}（当时在：{j.get('doing', '')}），已结束干净"
        store.change(project, "jobs", j["id"], {"state": "failed", "note": why, "ended": time.time(), "children": []})
        kind, state = BACK[j["kind"]]
        strikes = (store.load(project, kind, j["target"]) or {}).get("strikes", 0) + 1
        if strikes >= STRIKES:      # 老是这样，不再自动重来
            stuck = questions.Stuck(f"{j['target']} 连续 {strikes} 次做到一半没了动静。最后一次：{why}")
            qid = questions.hold(project, stuck, **{"batch" if kind == "batches" else "requirement": j["target"]})
            store.change(project, kind, j["target"], {"state": "held", "resume_as": state, "strikes": 0, "note": stuck.why, "question": qid})
        else:
            store.change(project, kind, j["target"], {"state": state, "strikes": strikes, "note": why})
        handled.append(j["id"])
    return handled
