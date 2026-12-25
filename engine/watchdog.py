"""时限检查、失联处置、清掉遗留进程（规格 5.6，结构 7.6）。"""
import os
import re
import signal
import subprocess
import time
from pathlib import Path

import decisions
import questions
import records
import store

STRIKES = 3     # 同一个批次或需求连续被处置几次就不再自动重来，问用户
# 作业被处置后，它做的东西如果还停在没开工或做到一半的状态，退回没开工等着重新派：作业类型 → (存哪, 做到一半的状态, 没开工的状态)
BACK = {"requirement": ("requirements", "analyzing", "new"), "design": ("requirements", "designing", "confirmed"),
        "check": ("requirements", "checking", "checking"), "batch": ("batches", "running", "ready"), "apply": ("batches", "held", "held")}
START = 60      # 作业派出去这么多秒还没起来，算没了


def alive(pid) -> bool:
    """进程还在跑。结束了还没人收的（僵尸）不算。不替别人收进程：收走了，等它的那一边拿到的退出码就成了 0。"""
    try:
        pid = int(pid)
        os.kill(pid, 0)
    except PermissionError:
        return True
    except (OSError, TypeError, ValueError):
        return False
    stat = subprocess.run(["ps", "-o", "stat=", "-p", str(pid)], stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, text=True).stdout.strip()
    return bool(stat) and not stat.startswith("Z")


def queueing(j: dict) -> bool:
    """作业是不是真的在排队等通道：排队的那个进程还在。"""
    return bool(j.get("waiting_since")) and alive(j.get("waiter"))


_BOOTED: list[float] = []


def booted() -> float:
    """这台机器什么时候开机的。"""
    if not _BOOTED:
        _BOOTED.append(_boot_time())
    return _BOOTED[0]


def _boot_time() -> float:
    out = subprocess.run(["/usr/sbin/sysctl", "-n", "kern.boottime"], stdout=subprocess.PIPE, text=True).stdout
    found = re.search(r"sec = (\d+)", out)
    return float(found[1]) if found else 0.0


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


def _stranded(project: Path) -> list[str]:
    """停在做到一半、却没有作业在做的批次和需求（作业记了失败、还没来得及交还就断了）：退回去等着重新派。"""
    active = {(j["kind"], j["target"]) for j in store.every(project, "jobs") if j["state"] in ("queued", "running")}
    out = []
    for doing, (kind, midway, back) in BACK.items():
        for x in store.every(project, kind) if midway != back else []:
            if x["state"] == midway and (doing, x["id"]) not in active:
                store.change(project, kind, x["id"], {"state": back, "note": "上次做到一半断了，接着做"})
                out.append(x["id"])
    return out


def restart(project: Path, bid: str) -> None:
    """用户要停掉重来：这一批在跑的作业连同它起的进程结束干净，跟上主分支后由现在装的工厂接着做。做完的工单、没提交的改动都留着，不算它失败过。"""
    j = next((j for j in store.every(project, "jobs") if j["kind"] == "batch" and j["target"] == bid and j["state"] == "running"), None)
    if not j:
        raise ValueError(f"{bid} 现在没有作业在跑")
    stop([p for p in [j.get("pid"), *j.get("children", [])] if p])
    store.change(project, "jobs", j["id"], {"state": "failed", "note": "你停掉重来", "ended": time.time(), "children": []})
    if (store.load(project, "batches", bid) or {}).get("state") == "running":       # 刚好这会儿做完了的不动
        store.change(project, "batches", bid, {"state": "ready", "behind": True, "note": "停掉重来"})


def slept(project: Path, seconds: float) -> None:
    """电脑睡了这么多秒才醒：在跑的作业期限跟着往后挪，睡着时没动静不算它失联。"""
    for j in store.every(project, "jobs"):
        if j["state"] == "running" and j.get("deadline"):
            store.change(project, "jobs", j["id"], lambda x: x.update(deadline=x["deadline"] + seconds))


def sweep(project: Path) -> list[str]:
    """过一遍在跑的作业：进程没了的、超过时限的，连它起的进程一起结束干净，把活交还，等重新派。返回处置了哪些。"""
    handled, boot = _stranded(project), booted()
    for j in store.every(project, "jobs"):
        if j["state"] not in ("queued", "running"):
            continue
        old = j.get("created", boot) < boot       # 开机以前的作业：进程号现在可能是别人的，不能拿来判断，更不能去结束
        if old:
            gone, late = True, False
        elif j["state"] == "queued":      # 派出去了还没起来：进程没了，或死机时根本没来得及起
            gone, late = (not alive(j["pid"])) if j.get("pid") else time.time() - j.get("created", 0) > START, False
        else:
            gone, late = not alive(j.get("pid")), not queueing(j) and time.time() > j.get("deadline", float("inf"))
        if not (gone or late):
            continue
        j = store.load(project, "jobs", j["id"])
        if j["state"] not in ("queued", "running"):     # 刚好在这会儿正常做完了
            continue
        stop([p for p in [j.get("pid"), *j.get("children", [])] if p] if not old else [])
        why = f"{records.KINDS[j['kind']]}作业{'进程没了' if gone else '超过时限没有动静'}（当时在：{j.get('doing', '还没开工')}），已结束干净"
        store.change(project, "jobs", j["id"], {"state": "failed", "note": why, "ended": time.time(), "children": []})
        handled.append(j["id"])
        if j["kind"] == "rules":        # 核对规则没有要退回的东西，下一轮会再派：老是做不完的停下问用户，不一直花钱
            n = store.update(decisions.queue_file(project), lambda s: s.update(strikes=s.get("strikes", 0) + (not old)))["strikes"]
            if n >= STRIKES:
                store.update(decisions.queue_file(project), lambda s: s.update(strikes=0))
                questions.hold(project, questions.Stuck(f"核对规则连续 {n} 次做到一半没了动静。最后一次：{why}", scope="global"))
            continue
        if j["kind"] not in BACK:       # 每日检查：没有要退回的东西，明天再做
            continue
        kind, midway, back = BACK[j["kind"]]
        target = store.load(project, kind, j["target"]) or {}
        if target.get("state") not in (midway, back):       # 它的活其实已经做完、或已经交给用户了，只是没来得及记账：不动
            continue
        strikes = target.get("strikes", 0) + (not old)     # 重启、死机不是这件活的问题，不算次数
        if strikes >= STRIKES:      # 老是这样，不再自动重来
            stuck = questions.Stuck(f"{j['target']} 连续 {strikes} 次做到一半没了动静。最后一次：{why}")
            qid = questions.hold(project, stuck, **{"batch" if kind == "batches" else "requirement": j["target"]})
            store.change(project, kind, j["target"], {"state": "held", "resume_as": back, "strikes": 0, "note": stuck.why, "question": qid})
        else:
            store.change(project, kind, j["target"], {"state": back, "strikes": strikes, "note": why})
    return handled
