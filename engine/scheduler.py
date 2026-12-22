#!/usr/bin/env python3
"""调度的主循环（规格 5.5、5.7，结构 7.1）：放行需求、把批次标为就绪、有名额就派作业、判断是不是整体停下了。

作为后台服务运行：python3 engine/scheduler.py
"""
import fcntl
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
from stages import requirement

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
        elif r["state"] == "confirmed" and all(state.get(d) in ("running", "checking", "delivered") if ":" not in d else _elsewhere(project, d)
                                               for d in r.get("depends", [])):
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
            b = store.change(project, "batches", b["id"], {"state": "ready", "ready_at": time.time()})
        if b.get("pending_change"):
            if b["id"] not in asked:        # 落实没成、又问了用户的，等答完再试
                out.append(("apply", b["id"]))
        elif b["state"] == "ready" and not b.get("revising") and not _after_repair(project, b):        # 新设计要改它的工单，放出来之前不派
            out.append(("batch", b["id"]))
    return out


BROKEN = "主分支上的模块"


def _after_repair(project: Path, b: dict) -> bool:
    """要不要等主分支修好再派：没过的模块和这一批有关系（按路径看得出的，或做的时候碰到过的，develop.blame），又有修它的需求没做完，就等。
    去修主分支的批次自己照派；用户把那条需求撤回了，就是不等。"""
    last = store.read_json(store.state(project) / "daily.json") or {}
    bad = set() if last.get("ok", True) else set(last.get("bad") or [])
    fixing = {m: rid for m, rid in requirement.mending(project).items() if m in bad}
    note = ""
    if fixing and not (store.load(project, "requirements", b.get("requirement") or "") or {}).get("repair"):
        cfg = config.committed(project)
        mine = {n for t in b["tickets"] for p in t["allowed_paths"] for n in config.users(cfg, p.rstrip("/"))}
        mine |= config.upstream(cfg, mine) | config.downstream(cfg, mine) | set((b.get("waited") or [[]])[-1])
        if hit := sorted(set(fixing) & mine):
            note = f"{BROKEN} {'、'.join(hit)} 本来就没过，等 {'、'.join(sorted({fixing[m] for m in hit}))} 修好再做"
    if b.get("note") != note and (note or str(b.get("note", "")).startswith(BROKEN)):
        store.change(project, "batches", b["id"], {"note": note})
    return bool(note)


def _push_again(project: Path) -> None:
    """全局问题答完了：之前合入了没推上去的，补推。"""
    for q in store.every(project, "questions"):
        if q["scope"] == "global" and q["state"] == "answered" and not q["batch"] and not q["requirement"] and not q.get("handled"):
            main = config.committed(project)["main"]
            state, out = git.push(project, main, main)
            store.change(project, "questions", q["id"], {"handled": True})
            if state in ("failed", "rejected"):
                questions.hold(project, questions.Stuck(f"本地 {main} 推不到远程：{out}", scope="global"))


def _notify(project: Path) -> None:
    """有新的事等用户（待决定的问题、待确认的需求）：运行用户配的通知命令，说的话在 FACTORY_MESSAGE 里。同一件事只说一次；没配就不通知。"""
    needs = {q["id"]: q["title"] for q in questions.waiting(project) if not q.get("retry_at")}      # 还会自己重试的先不打扰
    needs |= {r["id"]: f"需求待确认：{r.get('title', '')}" for r in store.every(project, "requirements") if r["state"] == "pending"}
    told = store.state(project) / "notified.json"
    known = set(store.read_json(told) or [])
    fresh = [f"{k} {v}" for k, v in needs.items() if k not in known]
    if fresh and job.service().get("notify"):
        _CHILDREN.append(subprocess.Popen(["bash", "-c", job.service()["notify"]], env={**os.environ, "FACTORY_MESSAGE": f"{project.name} 有 {len(fresh)} 件事等你：\n" + "\n".join(fresh)},
                         stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, start_new_session=True))
    if set(needs) != known:
        store.write_json(told, sorted(needs))


def _elsewhere(project: Path, ref: str) -> bool:
    """依赖的别的项目的需求（“项目名:R-001”，项目是 [[uses]] 里的）交付了没有。要用它装出的构件，交付了才设计。"""
    name, _, rid = ref.partition(":")
    for u in config.used(project, config.committed(project)):
        if u["name"] == name:
            return (store.load(u["path"], "requirements", rid) or {}).get("state") == "delivered"
    return False


def _daily_due(project: Path) -> str:
    """今天该不该做每日检查：一天最多一次，主分支比上次检查时变过才做。该做返回今天的日期。"""
    f, today = store.state(project) / "daily.json", time.strftime("%Y-%m-%d")
    last = store.read_json(f)
    if last and last.get("date") == today or any(q.get("daily") for q in questions.waiting(project)):      # 等用户定范围的，答了再查
        return ""
    cfg = config.committed(project)
    head = git.sh(project, "rev-parse", cfg["main"])[1]
    git.hide_state(project)
    used = {u["name"]: u["stamp"] for u in config.used(project, cfg)}
    first = {"head": head, "ok_head": head, "used": used, "ok_used": used}
    store.update(f, lambda d: d.update({**first, **d, "date": today}))        # 头一回只记下现在的样子，算通过过，从明天起检查
    if last and last.get("whole"):      # 用户要把主分支完整验一遍（factory verify）
        return today
    # 主分支变过，或用的别的项目装出了新构件（那边改坏了这边，这边自己的门禁查不出来）
    return today if last and (head != last.get("head") or used != last.get("used", used)) else ""


def _start(project: Path, kind: str, target: str) -> str:
    key = job.new(project, kind, target)
    log = store.state(project) / "logs" / f"{key}.log"
    log.parent.mkdir(parents=True, exist_ok=True)
    with open(log, "w") as out:
        p = subprocess.Popen([sys.executable, str(Path(__file__).with_name("job.py")), str(project), key], stdout=out, stderr=out,
                             stdin=subprocess.DEVNULL, start_new_session=True)
    _CHILDREN.append(p)
    store.change(project, "jobs", key, {"pid": p.pid})
    return key


def _paths(b: dict) -> list[str]:
    return [p.rstrip("/") for t in b.get("tickets", []) if t.get("status") != "done" for p in t.get("allowed_paths", [])]


def _overlaps(project: Path, target: str, running: set[str]) -> bool:
    """这一批还没做的工单，和在做的批次要改的路径有没有重叠。重叠的晚点派，合入时少冲突；只是排序，不挡着。"""
    mine = _paths(store.load(project, "batches", target) or {})
    theirs = [p for b in running for p in _paths(store.load(project, "batches", b) or {})]
    return any(git.within(a, [b]) or git.within(b, [a]) for a in mine for b in theirs)


def ready(project: Path) -> str:
    """项目能不能派活：factory.toml 要已经提交到主分支、读得通、声明的外部资料目录不越界，状态文件都读得出来。不能的返回原因。"""
    try:
        config.readable(project, config.committed(project))
    except (OSError, ValueError) as e:
        return f"factory.toml 读不通（看的是主分支上提交的；工作间从主分支拉，里面没有它就开不了工）：{e}"
    bad = store.broken(project)
    if bad:
        return f"状态文件读不出来：{'、'.join(str(f) for f in bad)}。看一下里面的内容，修好或删掉；修好之前这个项目不派新活"
    return ""


def busy(project: Path) -> int:
    """这个项目在跑、占着名额的作业有几个。"""
    return sum(1 for j in store.every(project, "jobs") if j["state"] in ("queued", "running") and j.get("holds_slot", True))


def tick(project: Path, capacity: int, daily: bool = True) -> list[str]:
    """过一遍一个项目。capacity 是这个项目能用的名额（含它自己占着的）。daily 是这一轮能不能开每日检查。返回这次派了哪些作业。"""
    watchdog.sweep(project)
    tidied = store.state(project) / "tidied"
    if not tidied.is_file() or tidied.read_text().strip() != time.strftime("%Y-%m-%d"):
        store.tidy(project)
        store.write_text(tidied, time.strftime("%Y-%m-%d"))
    questions.mend(project, {j["target"] for j in store.every(project, "jobs") if j["state"] in ("queued", "running")})
    if not job.paused():        # 暂停时不替用户答问题：答完的批次会在恢复前就被放开
        questions.auto(project)
        questions.retry(project)
    _notify(project)
    _push_again(project)
    jobs = [j for j in store.every(project, "jobs") if j["state"] in ("queued", "running")]
    if job.paused() or questions.stopping(project):
        return []           # 暂停了、花费到上限了，或环境、额度有问题：不派新活
    busy = {(j["kind"], j["target"]) for j in jobs}
    wanted = [w for w in _wanted(project) if w not in busy]
    running = {j["target"] for j in jobs if j["kind"] == "batch"}
    queued = any(j.get("waiting_since") for j in jobs)
    # 构建在排队：先派不用马上构建的；和在做的批次改同样文件的往后放；做到一半（占着工作间）的批次先做完，再开新的
    begun = lambda w: w[0] == "batch" and bool((store.load(project, "batches", w[1]) or {}).get("worktree"))
    # 同样条件下，等着它的批次多的先派（被依赖的先做）
    waiting_on: dict[str, int] = {}
    for b in store.every(project, "batches"):
        if b["state"] not in ("delivered", "withdrawn"):
            for d in b.get("depends", []):
                waiting_on[d] = waiting_on.get(d, 0) + 1
    wanted.sort(key=lambda w: (queued and w[0] in BUILDS, w[0] == "batch" and _overlaps(project, w[1], running), not begun(w),
                               -waiting_on.get(w[1], 0) if w[0] == "batch" else 0))
    # 等通道的作业不占名额；它一等到就接着做，不用再排，所以这里只管新派的
    started = []
    for kind, target in wanted[:max(0, capacity - sum(1 for j in jobs if j.get("holds_slot", True)))]:
        started.append(_start(project, kind, target))
        if kind == "batch":
            b = store.load(project, "batches", target) or {}
            records.add(project, step="dispatch", batch=target, seconds=0, wait_seconds=round(time.time() - b.get("ready_at", time.time())))
    if daily and (today := _daily_due(project)):        # 每日检查只构建和测试，不开会话，不占名额；机器忙不忙由构建通道管
        started.append(store.change(project, "jobs", _start(project, "daily", today), {"holds_slot": False})["id"])
    return started


def notes(project: Path) -> list[str]:
    """要告诉用户、不用马上决定的：每日检查的提醒，哪些批次在等主分支修好、现在要他先做什么。"""
    batches, asked = store.every(project, "batches"), questions.waiting(project)
    out = list((store.read_json(store.state(project) / "daily.json") or {}).get("notes") or [])
    for rid in sorted(set(requirement.mending(project).values())):
        waits = [b["id"] for b in batches if b["state"] == "ready" and str(b.get("note", "")).startswith(BROKEN) and rid in b["note"]]
        mine = {b["id"] for b in batches if b.get("requirement") == rid}
        todo = "先确认它" if store.load(project, "requirements", rid)["state"] == "pending" else next((f"先答 {q['id']}" for q in asked if q["requirement"] == rid or q["batch"] in mine), "工厂在修")
        out += [f"{'、'.join(waits)} 在等 {rid} 修好主分支：{todo}"] if waits else []
    return out


def overview(project: Path) -> dict:
    """是不是整体停下了；停下了的话，答哪个问题能放开最多批次。"""
    batches = [b for b in store.every(project, "batches") if b["state"] not in ("delivered", "withdrawn")]
    asked = questions.waiting(project)
    world = questions.stopping(project)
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


def _one_round() -> None:
    """全部项目过一遍。名额全机共用：先数各项目占着的，剩下的轮流分，每轮从上次停下的项目接着。
    一个项目出错不拖住别的：记成它自己的全局问题，别的照常。"""
    global _turn
    listed = [p for p in projects() if (p / "factory.toml").is_file()]
    if not listed:
        return
    _turn %= len(listed)
    order = listed[_turn:] + listed[:_turn]
    _turn += 1
    taken = sum(busy(p) for p in listed)
    left = resources.capacity(taken) - taken
    # 每日检查是兜底：全机同时只跑一个（几个项目的不在同一轮一起排进来），有构建在排队时不开，等机器闲下来
    daily = not any(j["kind"] == "daily" and j["state"] in ("queued", "running") for p in listed for j in store.every(p, "jobs")) \
        and not any((store.HOME / "channels" / "queue" / "build").glob("*.json"))
    for project in order:
        try:
            why = ready(project)
            for q in questions.waiting(project):        # 配置已经改好提交了：自己接着开工，不用再点一次；换了别的原因的，旧的收掉
                if q.get("unready") and not (why and q["detail"].startswith(why[:200])):
                    questions.answer(project, q["id"], 0, by="factory")
            if why:
                watchdog.sweep(project)     # 不派新活，在跑的作业照样要查超时、失联（能派活时 tick 里查）
                _problem(project, why, unready=True)
                continue
            with LOCK:     # 每轮每个项目最多补一个名额：同时空出几个时，不让排在第一的项目一次拿光
                started = tick(project, min(left, 1) + busy(project), daily)
                left -= len([k for k in started if (store.load(project, "jobs", k) or {}).get("holds_slot", True)])
                daily = daily and not any((store.load(project, "jobs", k) or {}).get("kind") == "daily" for k in started)
        except Exception as e:      # noqa: BLE001 —— 别的项目照常跑；这个项目停下，原因写给用户
            _problem(project, f"调度这个项目时出错：{type(e).__name__}: {e}")


_turn = 0
_CHILDREN: list[subprocess.Popen] = []      # 这个调度起的作业进程和通知命令


def _problem(project: Path, why: str, unready: bool = False) -> None:
    """同样的原因只记一次。unready 是项目现在派不了活（配置没提交这类），好了会自己放开。"""
    if not any(q["scope"] == "global" and q["detail"].startswith(why[:200]) for q in questions.waiting(project)):
        qid = questions.hold(project, questions.Stuck(why, scope="global"))
        if unready:
            store.change(project, "questions", qid, {"unready": True})


def _single() -> None:
    """一台机器只跑一个调度：两个一起跑会把同一批派两次。"""
    store.HOME.mkdir(parents=True, exist_ok=True)
    global _LOCK_FILE
    _LOCK_FILE = open(store.HOME / "scheduler.lock", "w")
    try:
        fcntl.flock(_LOCK_FILE, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except BlockingIOError:
        sys.exit("已经有一个调度在运行，这个不起了")


def main() -> None:
    _single()
    import web      # 页面和调度在同一个后台服务里；web 要用本文件，所以在这里才引入
    web.serve()
    while True:
        _one_round()
        # 收掉已经结束的作业进程。只收自己起的：waitpid(-1) 会把页面线程里正在跑的 git 也收走，那边就拿不到退出码
        _CHILDREN[:] = [p for p in _CHILDREN if p.poll() is None]
        time.sleep(EVERY)


if __name__ == "__main__":
    main()
