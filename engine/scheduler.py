#!/usr/bin/env python3
"""调度的主循环（规格 5.1、5.2、5.4、5.6，结构 7.1）：放行需求、把批次标为就绪、有名额就派作业、判断是不是整体停下了。

作为后台服务运行：python3 engine/scheduler.py
"""
import os
import subprocess
import sys
import threading
import time
from pathlib import Path

import config
import git
import job
import questions
import records
import resources
import session
import store
import watchdog

EVERY = 3       # 隔几秒过一遍
LOCK = threading.Lock()     # 调度和页面上的操作一个一个来：不会一边撤回一边把它派出去
BUILDS = ("batch",)     # 一开工就要构建的作业；构建通道在排队时先派别的


def projects() -> list[Path]:
    return [Path(p) for p in store.read_json(store.HOME / "projects.json") or []]


def _wanted(project: Path) -> list[tuple[str, str]]:
    """现在有哪些活该派，先来的在前。顺便把到了条件的状态往前推。"""
    reqs, batches = store.every(project, "requirements"), [b for b in store.every(project, "batches") if b["state"] not in ("withdrawn", "building")]
    state = {r["id"]: r["state"] for r in reqs}
    delivered = {b["id"] for b in batches if b["state"] == "delivered"}
    asked = {q["batch"] for q in questions.waiting(project)}
    out = []
    for r in reqs:
        mine = [b for b in batches if b.get("requirement") == r["id"] or b["id"] in r.get("follows", [])]    # 它出的批次，和它改过内容的批次
        if r["state"] == "new":
            out.append(("requirement", r["id"]))
        elif r["state"] == "confirmed" and all(state.get(d) in ("running", "checking", "delivered") for d in r.get("depends", [])):
            out.append(("design", r["id"]))         # 依赖的需求还没设计出批次的，等着
        elif r["state"] == "running" and mine and all(b["state"] == "delivered" for b in mine):
            if len(mine) == 1:                      # 只有一批的，这一批的评审就是最终核对
                store.change(project, "requirements", r["id"], {"state": "delivered", "delivered": store.now()})
            else:
                store.change(project, "requirements", r["id"], {"state": "checking"})
                out.append(("check", r["id"]))
        elif r["state"] == "checking":
            out.append(("check", r["id"]))
    for b in batches:
        if b["state"] == "waiting" and set(b.get("depends", [])) <= delivered:
            b = store.change(project, "batches", b["id"], {"state": "ready"})
        if b.get("pending_change"):
            if b["id"] not in asked:        # 落实没成、又问了用户的，等答完再试
                out.append(("apply", b["id"]))
        elif b["state"] == "ready":
            out.append(("batch", b["id"]))
    return out


def _push_again(project: Path) -> None:
    """全局问题答完了：之前合入了没推上去的，补推。"""
    for q in store.every(project, "questions"):
        if q["scope"] == "global" and q["state"] == "answered" and not q["batch"] and not q["requirement"] and not q.get("handled"):
            main = config.load(project)["main"]
            state, out = git.push(project, main, main)
            store.change(project, "questions", q["id"], {"handled": True})
            if state in ("failed", "rejected"):
                questions.hold(project, questions.Stuck(f"本地 {main} 推不到远程：{out}", scope="global"))


def _notify(project: Path) -> None:
    """有新的事等用户（待决定的问题、待确认的需求）：运行用户配的通知命令，说的话在 FACTORY_MESSAGE 里。同一件事只说一次；没配就不通知。"""
    needs = {q["id"]: q["title"] for q in questions.waiting(project)}
    needs |= {r["id"]: f"需求待确认：{r.get('title', '')}" for r in store.every(project, "requirements") if r["state"] == "pending"}
    told = store.state(project) / "notified.json"
    known = set(store.read_json(told) or [])
    fresh = [f"{k} {v}" for k, v in needs.items() if k not in known]
    if fresh and job.service().get("notify"):
        subprocess.Popen(["bash", "-c", job.service()["notify"]], env={**os.environ, "FACTORY_MESSAGE": f"{project.name} 有 {len(fresh)} 件事等你：\n" + "\n".join(fresh)},
                         stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, start_new_session=True)
    if set(needs) != known:
        store.write_json(told, sorted(needs))


def _daily_due(project: Path) -> str:
    """今天该不该做每日检查：一天最多一次，主分支比上次检查时变过才做。该做返回今天的日期。"""
    f, today = store.state(project) / "daily.json", time.strftime("%Y-%m-%d")
    last = store.read_json(f)
    if last and last["date"] == today:
        return ""
    head = git.sh(project, "rev-parse", config.load(project)["main"])[1]
    git.hide_state(project)
    store.write_json(f, {**(last or {"head": head}), "date": today})        # 头一回只记下现在的样子，从明天起检查
    return today if last and head != last.get("head") else ""


def _start(project: Path, kind: str, target: str) -> str:
    key = job.new(project, kind, target)
    log = store.state(project) / "logs" / f"{key}.log"
    log.parent.mkdir(parents=True, exist_ok=True)
    with open(log, "w") as out:
        p = subprocess.Popen([sys.executable, str(Path(__file__).with_name("job.py")), str(project), key], stdout=out, stderr=out,
                             stdin=subprocess.DEVNULL, start_new_session=True)
    store.change(project, "jobs", key, {"pid": p.pid})
    return key


def tick(project: Path, capacity: int) -> list[str]:
    """过一遍一个项目。返回这次派了哪些作业。"""
    watchdog.sweep(project)
    questions.auto(project)
    _notify(project)
    _push_again(project)
    jobs = [j for j in store.every(project, "jobs") if j["state"] in ("queued", "running")]
    if job.paused() or any(q["scope"] == "global" for q in questions.waiting(project)):
        return []           # 暂停了、花费到上限了，或环境、额度有问题：不派新活
    busy = {(j["kind"], j["target"]) for j in jobs}
    wanted = [w for w in _wanted(project) if w not in busy]
    if any(j.get("waiting_since") for j in jobs):       # 构建在排队：先派不用马上构建的
        wanted.sort(key=lambda w: w[0] in BUILDS)
    # 等通道的作业不占名额；它一等到就接着做，不用再排，所以这里只管新派的
    started = [_start(project, kind, target) for kind, target in wanted[:max(0, capacity - sum(1 for j in jobs if j.get("holds_slot", True)))]]
    if today := _daily_due(project):        # 每日检查只构建和测试，不开会话，不占名额；机器忙不忙由构建通道管
        started.append(store.change(project, "jobs", _start(project, "daily", today), {"holds_slot": False})["id"])
    return started


def overview(project: Path) -> dict:
    """是不是整体停下了；停下了的话，答哪个问题能放开最多批次。"""
    batches = [b for b in store.every(project, "batches") if b["state"] not in ("delivered", "withdrawn")]
    asked = questions.waiting(project)
    world = [q for q in asked if q["scope"] == "global"]
    if world:
        return {"stopped": True, "why": f"环境或额度有问题，全部停下了：{world[0]['title']}", "answer_first": world[0]["id"]}
    if spent := records.over_budget():
        return {"stopped": True, "why": spent, "answer_first": ""}
    if any(j["state"] == "running" and session.OFFLINE in j.get("doing", "") for j in store.every(project, "jobs")):
        return {"stopped": True, "why": f"{session.OFFLINE}。恢复后自动接着做，不用你处理", "answer_first": ""}
    if not batches or any(b["state"] in ("ready", "running") for b in batches) or not any(b["state"] == "held" for b in batches):
        return {"stopped": False, "why": "", "answer_first": ""}

    def behind(bid: str) -> set[str]:
        direct = {b["id"] for b in batches if bid in b.get("depends", [])}
        return direct | {x for d in direct for x in behind(d)}

    held = [b for b in batches if b["state"] == "held" and b.get("question")]
    best = max(held, key=lambda b: len(behind(b["id"])), default=None)
    return {"stopped": True, "why": f"剩下的 {len(batches)} 个批次都在等你的决定" + (f"，先答 {best['question']} 能放开 {len(behind(best['id'])) + 1} 个" if best else ""),
            "answer_first": best["question"] if best else ""}


def main() -> None:
    import web      # 页面和调度在同一个后台服务里；web 要用本文件，所以在这里才引入
    web.serve()
    while True:
        for project in projects():
            if (project / "factory.toml").is_file():
                with LOCK:
                    tick(project, resources.capacity())
        try:
            while os.waitpid(-1, os.WNOHANG)[0]:        # 收掉已经结束的作业进程
                pass
        except ChildProcessError:
            pass
        time.sleep(EVERY)


if __name__ == "__main__":
    main()
