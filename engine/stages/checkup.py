"""体检（规格 5.8）：定时看有没有空等、没进展、反复没过、白跑；说不清原因的派一次会话去查，能自己处理的处理掉，处理不了的把原因写清楚再问用户。"""
import statistics
import time
from collections import Counter
from pathlib import Path

import config
import evidence
import gate
import git
import questions
import records
import resources
import session
import store
import watchdog

EVERY = 5 * 60          # 隔多久看一遍，秒。只读记录，不开会话
QUIET = 45 * 60         # 一张工单这么久没有一步做成（排队不算），派会话去查，秒
IDLE = 10 * 60          # 后面没有排着的需求、互相等住了、或等着没人动的需求，持续这么久才提醒，秒
AHEAD = 6               # 剩下的活粗估不到这么多小时、后面又没有需求，就提前提醒
WASTED = 10 * 60        # 一天里同样的内容重跑，合起来超过这么久才提醒，秒
LATELY = 6 * 3600       # 每批的用时，拿最近这么久合入的和再往前的比，秒
ENOUGH = 5              # 两边都至少合入这么多批才比：再少说明不了问题
SLOWER = 1.5            # 中位数到以前的几倍算明显变慢
QUEUED = 0.4            # 排队（等合入加等构建）占从派出到合入的几成就提醒
MOST = 8                # 一个项目 24 小时里最多派几次会话：防的是体检自己一直花钱
TWICE = 2               # 同一批最多替用户处理几次；同一个原因出现几次就提醒从根上改
HOLD = 30 * 60          # 正在查原因的问题，先不通知用户的最长时间，秒
MINE = ("plan", "code", "luck")        # 原因在这几处的，工厂自己处理得了：工单怎么排怎么写、代码、偶发
WHERE = {"plan": "工单的安排", "code": "代码", "luck": "偶发", "environment": "这台电脑的环境", "config": "项目的配置", "factory": "工厂本身"}
DID = ("ticket", "rescue", "review", "quick", "test", "full", "one", "again", "finish")       # 做成了算有进展的步骤


def _ago(row: dict) -> float:
    return time.time() - time.mktime(time.strptime(row["at"], "%Y-%m-%d %H:%M:%S"))


# ---------- 只靠记录就看得出来的 ----------
def _supply(project: Path, jobs: list[dict]) -> dict[str, str]:
    """后面没有排着的需求了：提前说，写明是该排新的，还是提过的全部做完了。还有需求在分析、等确认、设计的不算；每日检查在跑的也不算，机器没空着。"""
    reqs, every = store.every(project, "requirements"), store.every(project, "batches")
    batches = [b for b in every if b["state"] not in ("delivered", "withdrawn")]
    if any(r["state"] in ("new", "analyzing", "pending", "confirmed", "designing", "checking") for r in reqs) or any(j["kind"] not in ("batch", "checkup") for j in jobs):
        return {}
    if not batches:
        return {"empty": "提过的需求全部做完了，后面没有排着的。还有要做的，现在就可以提"} if any(r["state"] == "delivered" for r in reqs) else {}
    going = [b for b in batches if b["state"] in ("ready", "running", "building")]
    if going:
        left = sum(t["status"] != "done" for b in batches for t in b["tickets"])
        hours = records.progress(project, resources.capacity())["overall"]["left"] / 3600
        return {"idle": f"该排新需求了：提过的都已经拆成工单，后面没有排着的。还剩 {len(batches)} 批、{left} 张工单，粗估 {max(hours, 0.5):.1f} 小时做完，"
                        f"现在能做的有 {len(going)} 批。新需求要先分析、等你确认，现在提才接得上"} if hours < AHEAD or len(going) == 1 else {}
    if questions.waiting(project):      # 都在等用户的，页面顶部已经写着
        return {}
    known = {b["id"]: b["state"] for b in every}
    known |= {r["id"]: "delivered" if r["state"] == "withdrawn" else r["state"] for r in reqs}      # 先做的修复撤回了的不算在等
    stuck = [f"{b['id']} 在等 {'、'.join(d for d in [*b.get('depends', []), *b.get('after', [])] if known.get(d) != 'delivered') or '自己放开'}" for b in batches]
    return {"dead": f"没有活能做，也没有问题在等你，剩下的 {len(batches)} 批互相等住了：{'；'.join(stuck[:5])}"}


def _held(project: Path) -> dict[str, str]:
    """已经确认的需求，等的那条自己还没确认、停下了或撤回了：它不会自己开工，要说出来。等的那条在往前走的不算。"""
    reqs = {r["id"]: r for r in store.every(project, "requirements")}
    why = {"pending": "还没确认", "held": "停下了", "withdrawn": "撤回了"}
    return {f"held {r['id']} {d}": f"{r['id']}（{r.get('title', '')}）确认了却开不了工：它在等 {d}（{reqs[d].get('title', '')}），而 {d} {why[reqs[d]['state']]}。"
                                   f"不是真要用到 {d} 的成果的，去掉这个等待；要用到的，先把 {d} 定下来"
            for r in reqs.values() if r["state"] == "confirmed" for d in r.get("depends", []) if d in reqs and reqs[d]["state"] in why}


def _slow(rows: list[dict]) -> dict[str, str]:
    """同一项检查一次次跑到时限被停掉，之后也没跑成过的。"""
    late: Counter = Counter()
    for r in rows:
        if r.get("step") in records.BUILDS and not r.get("skipped"):
            key = (r["module"], r["step"])
            if r.get("timed_out"):
                late[key] += 1
            elif r["ok"]:
                late.pop(key, None)
    return {f"slow {m} {k}": f"{m} 的{records.STEPS[k]}连着 {n} 次跑到时限被停掉，每次都白跑：把它的 limit 调大，或让它跑快些" for (m, k), n in late.items() if n >= TWICE}


def _repeated(rows: list[dict]) -> dict[str, str]:
    """内容没变又跑了一遍的，一天合起来太久。"""
    seconds = sum(r["seconds"] for r in records.wasted(rows) if _ago(r) < 86400)
    return {"waste": f"这一天里有 {seconds // 60} 分钟花在重跑内容没变的检查上，明细看 factory report"} if seconds > WASTED else {}


def _pace(project: Path, rows: list[dict]) -> dict[str, str]:
    """每批从派出到合入明显比以前慢了、或时间多半花在排队上的：写明花在哪，不等用户觉得慢了来问。"""
    done = records.paces(project, rows)
    now = [d for d in done if _ago(d) < LATELY]
    before = [d for d in done if _ago(d) >= LATELY]
    if len(now) < ENOUGH:
        return {}
    mean = lambda p: sum(d[p] for d in now) / len(now)
    where = "、".join(f"{p} {mean(p) / 60:.0f} 分" for p in sorted(records.PHASES, key=mean, reverse=True))
    said = f"最近 {LATELY // 3600} 小时合入 {len(now)} 批，每批从派出到合入平均 {mean('total') / 60:.0f} 分钟，其中 {where}"
    middle, usual = statistics.median(d["total"] for d in now), statistics.median(d["total"] for d in before) if len(before) >= ENOUGH else 0
    share = (mean("等合入") + mean("等构建")) / max(1, mean("total"))
    out = {"pace slower": f"批次变慢了：中位数从 {usual / 60:.0f} 分钟变成 {middle / 60:.0f} 分钟。{said}"} if usual and middle > SLOWER * usual else {}
    return out | ({"pace queue": f"排队占了 {share:.0%}，机器和 AI 都在等。{said}。先查为什么排队，不是多开几批"} if share > QUEUED else {})


def _roots(project: Path) -> dict[str, str]:
    """同一个原因出现了几次的：光处理眼前这一次不够，提醒从根上改。"""
    found = [c for c in store.every(project, "checkups") if c.get("cause")]
    first = {c["id"]: c for c in found}
    times = Counter(c.get("same_as") or c["id"] for c in found)
    return {f"root {k}": f"同一个原因出现 {n} 次了：{first[k]['cause']} 从根上改：{first[k]['root']}" for k, n in times.items() if n >= TWICE and k in first}


def look(project: Path) -> None:
    """到点看一遍，把看出来的记进 checkup.json：页面、命令行、通知都从那里读。新出现的记一笔，报表里查得到。"""
    f = store.state(project) / "checkup.json"
    last = store.read_json(f) or {}
    if time.time() - last.get("at", 0) < EVERY:
        return
    jobs = [j for j in store.every(project, "jobs") if j["state"] in ("queued", "running")]
    lately = [r for r in records.rows(project)[-20000:] if r.get("at") and _ago(r) < 2 * 86400]
    seen = {**_supply(project, jobs), **_held(project), **_slow(lately), **_repeated(lately), **_pace(project, lately), **_roots(project)}
    since = {k: last.get("since", {}).get(k, time.time()) for k in seen}
    notes = {k: text for k, text in seen.items() if k.split()[0] not in ("idle", "dead", "empty", "held") or time.time() - since[k] >= IDLE}
    for k in notes.keys() - (last.get("notes") or {}).keys():
        records.add(project, step="checkup", sign=k, said=notes[k], seconds=0)
    store.write_json(f, {"at": time.time(), "since": since, "notes": notes})


def notes(project: Path) -> dict[str, str]:
    return (store.read_json(store.state(project) / "checkup.json") or {}).get("notes") or {}


# ---------- 要派会话去查的 ----------
def _vague(q: dict) -> bool:
    """只说得出“卡住了，处理好再重试”的问题：没人查过原因，原样丢给用户等于让用户来查。"""
    return bool(q["state"] == "open" and q["basis"] == "没有依据" and q["batch"] and q["scope"] != "global" and not q.get("retry_at") and not q.get("items"))


def _progress(project: Path, j: dict) -> tuple[float, int]:
    """(这个作业多久没有一步做成了，排队不算；做成过几步)。"""
    since, waited, done = j["created"], 0.0, 0
    for r in records.rows(project):
        if (r.get("job") == j["id"] or not r.get("job") and j["target"] in (r.get("batch"), r.get("target"))) and time.time() - _ago(r) >= j["created"]:
            waited += r.get("wait_seconds", 0)
            if r.get("ok") and not r.get("skipped") and r["step"] in DID:
                since, waited, done = time.time() - _ago(r), 0.0, done + 1
    return time.time() - since - waited, done


def _writing(project: Path, j: dict) -> dict | None:
    """这个作业正在写的工单；在评审、过门禁、合入的是 None：那几步各有时限，中途打断不划算。"""
    b = store.load(project, "batches", j["target"]) or {}
    return next((t for t in b.get("tickets", []) if t["status"] == "doing"), None) if j["kind"] == "batch" and b.get("state") == "running" else None


def due(project: Path) -> str:
    """该派会话去查哪一件（问题号或作业号）；没有是空串。同一件只查一次，同时只查一件，一天有上限。"""
    tried = store.every(project, "checkups")
    if sum(time.time() - c["began"] < 86400 for c in tried) >= MOST:
        return ""
    had, jobs = {c["target"] for c in tried}, store.every(project, "jobs")
    if any(j["kind"] == "checkup" and j["state"] in ("queued", "running") for j in jobs):
        return ""
    if q := next((q for q in questions.waiting(project) if _vague(q) and q["id"] not in had), None):
        return q["id"]
    return next((j["id"] for j in jobs if j["state"] == "running" and j["id"] not in had and time.time() - j["created"] > QUIET
                 and not watchdog.queueing(j) and _writing(project, j) and _progress(project, j)[0] > QUIET), "")


def examining(project: Path) -> set[str]:
    """正在查、马上要查原因的问题：查完再通知用户，免得刚叫了人又自己处理掉。"""
    busy = {j["target"] for j in store.every(project, "jobs") if j["kind"] == "checkup" and j["state"] in ("queued", "running")} | {due(project)}
    fresh = lambda q: time.time() - time.mktime(time.strptime(q["asked"], "%Y-%m-%d %H:%M:%S")) < HOLD
    return {q["id"] for q in questions.waiting(project) if q["id"] in busy and fresh(q)}


def _reviewed(b: dict) -> str:
    """评审评到哪了：做完的工单又交回开发，多半是因为它。"""
    rv = b.get("review") or {}
    if rv.get("blocking"):
        return "评审没通过，下面这些问题交回了对应的工单：\n" + "\n".join(f"- {x.get('ticket') or ''} {x.get('file') or ''} {x['problem']}" for x in rv["blocking"])
    return "评审已经通过。" if rv.get("passed") else "还没有评审结论。"


def _facts(project: Path, b: dict) -> str:
    """会话读不到工厂的状态目录，查原因用得上的都写给它。"""
    every = store.every(project, "batches")
    asked = [q for q in store.every(project, "questions") if q["batch"] == b["id"] and q["state"] == "answered"]
    rows = [r for r in records.rows(project) if b["id"] in (r.get("batch"), r.get("target")) or str(r.get("ticket") or "").startswith(f"{b['id']}-")]
    rows = [r for r in rows if r.get("step") in (*DID, *records.BUILDS) and not r.get("skipped") and (r["step"] != "build" or not r.get("ok"))][-40:]
    tell = lambda r: (f"- {r['at']} {r.get('ticket') or ''} {r.get('module') or ''} {records.STEPS.get(r['step'], r['step'])}：{'过了' if r.get('ok') else '到时限被停' if r.get('timed_out') else '没过'}，"
                      f"{r.get('seconds', 0)} 秒" + (f"；{next(iter(r['why'].values()))}" if r.get("why") else ""))
    old = [c for c in store.every(project, "checkups") if c.get("cause") and not c.get("same_as")][-20:]
    return "\n\n".join(part for part in [
        f"批次 {b['id']}（{b.get('title', '')}）的工单，一张一张按顺序做：\n" + "\n".join(
            f"- {t['id']} {t['title']}：{ {'done': '已做完', 'doing': '正在做'}.get(t['status'], '没做') }；要等 {'、'.join(t.get('depends_on') or []) or '无'}；只许改 {'、'.join(t.get('allowed_paths') or [])}" for t in b["tickets"]),
        f"契约：{b['contract']}" if b.get("contract") else "", questions.decided(b), _reviewed(b),
        "这一批以前卡住过，当时是这样答的：\n" + "\n".join(f"- {q['asked']} {q['title']}：{gate.clip(q['detail'], 600)}\n  答：{q['options'][q['choice']]['label']} {q.get('note') or ''}" for q in asked[-4:]) if asked else "",
        "这一批最近的检查和会话（旧的在前）：\n" + "\n".join(map(tell, rows)) if rows else "",
        "别的没合入的批次：\n" + "\n".join(f"- {x['id']} {x.get('title', '')}：{x['state']}，要等 {'、'.join(x.get('depends') or []) or '无'}" for x in every
                                   if x["id"] != b["id"] and x["state"] not in ("delivered", "withdrawn")),
        "以前查出过的原因（是同一个的，same_as 写它的编号）：\n" + "\n".join(f"- {c['id']} {c['cause']}" for c in old) if old else ""] if part)


def _flaws(d: dict, project: Path, wt: Path, running: bool) -> list[str]:
    out = [f"缺 {k}" for k in ("cause", "root") if not str(d.get(k) or "").strip()]
    if d.get("where") not in WHERE:
        out.append(f"where 是其中之一：{'、'.join(WHERE)}")
    if d.get("same_as") and not (store.load(project, "checkups", str(d["same_as"])) or {}).get("cause"):
        out.append("same_as 写提示里列出的编号，不是同一个原因的写空串")
    proof = d.get("proof")
    if not isinstance(proof, list) or not all(isinstance(p, dict) and evidence.cited(wt, p.get("file"), p.get("quote")) for p in proof):
        out.append("proof 是列表，每条的 file 在工作间里，quote 照抄那份文件里的原文，程序核对不上")
    if running and d.get("normal") is True:
        return out
    if d.get("where") in MINE and not proof:
        out.append("原因在工单、代码或偶发的，proof 至少给一条")
    return out + (questions.flaws(d["question"], project) if isinstance(d.get("question"), dict) else ["缺 question：接下来怎么办"])


def _halt(project: Path, j: dict, done: int, draft: dict) -> str:
    """正在白做的工单停下来，换成提问：半截改动存好，以后接着用。这会儿已经有进展、或写完了的不动，返回空串。"""
    t = _writing(project, j)
    now = store.load(project, "jobs", j["id"])
    if not t or now["state"] != "running" or _progress(project, now)[1] != done:
        return ""
    b = store.change(project, "batches", j["target"], {"state": "held", "note": draft["title"], "question": ""})        # 先搁置再停：看门狗看到进程没了，也不会把它退回去重派
    qid = questions.ask(project, {**draft, "repair": True}, batch=b["id"])       # 停干净之前不让它被自动答掉、重新派出去
    store.change(project, "batches", b["id"], {"question": qid})
    watchdog.stop([p for p in [now.get("pid"), *now.get("children", [])] if p])
    if b.get("worktree"):
        git.save_patch(store.state(project) / "worktrees" / b["worktree"], store.state(project) / "patches" / f"{t['id']}.patch")
    store.change(project, "jobs", j["id"], {"state": "failed", "note": f"体检：{draft['title']}", "ended": time.time(), "children": []})
    store.change(project, "questions", qid, {"repair": draft["repair"]})
    return qid


def run(job) -> str:
    """查一件，返回查出了什么。"""
    project, target = job.project, job.target
    key = store.create(project, "checkups", "H", {"target": target, "began": time.time(), "at": store.now()})
    q = store.load(project, "questions", target)
    j = None if q else store.load(project, "jobs", target)
    b = store.load(project, "batches", q["batch"] if q else j["target"])
    done = _progress(project, j)[1] if j else 0
    wt = store.state(project) / "worktrees" / (b.get("worktree") or "-")
    wt = wt if wt.is_dir() else git.pinned(project, "checkup", job.cfg["main"])
    data, _, why = session.ask(wt, "\n\n".join([
        f"批次 {b['id']} 卡住了，没人说得出原因：\n```\n{gate.clip(q['detail'])}\n```" if q
        else f"批次 {b['id']} 的作业还在跑，但 {QUIET // 60} 分钟里没有一步做成。它现在在：{j.get('doing', '')}。看它是正常的慢，还是照现在这样做不成。",
        _facts(project, b)]),
        check=lambda d: _flaws(d, project, wt, not q), skill="checkup", models=job.cfg["models"], tools=session.READ_ONLY, limit=records.limit(project, "checkup"),
        env={"FACTORY_PROJECT": str(project), "FACTORY_BATCH": b["id"], "FACTORY_JOB": job.id}, log=store.state(project) / "logs" / f"{target}-checkup-{job.id}.log",
        beat=lambda doing, **more: job.beat(f"查原因 {doing}", **more), waited=job.waited,
        record=lambda ok, use: records.add(project, step="checkup", batch=b["id"], ok=ok, **use))
    if data is None:
        return f"没查出来：{why}"
    fine = bool(j and data.get("normal") is True)
    did = "正常，接着做" if fine else _settle(project, q, j, done, data, b["id"])
    store.change(project, "checkups", key, {"batch": b["id"], "did": did, **({} if fine else {k: data.get(k) or "" for k in ("cause", "root", "where", "same_as")})})
    return f"{data['cause']}（{did}）"


def _settle(project: Path, q: dict | None, j: dict | None, done: int, data: dict, bid: str) -> str:
    """把查出来的落下去：能自己处理的直接定，其余换成说得清原因的问题等用户。"""
    mine = data["where"] in MINE
    keep = ("title", "detail", "options", "recommend", "basis", "source", "reason", "cost", "reversible", "costs_money", "business")
    draft = {k: data["question"][k] for k in keep if k in data["question"]}
    if draft["basis"] == "没有依据":
        draft["basis"] = "模型自己的判断"
    draft |= {"detail": f"{data['cause']}\n\n{draft['detail']}", "repair": not mine}       # 要别人先动手的，不自动按推荐定
    if q:
        fresh = lambda x: x.update(draft) if x["state"] == "open" else None         # 用户已经答了的，照用户的
        if store.change(project, "questions", q["id"], fresh)["state"] != "open":
            return "你已经答了，照你的做"
        qid = q["id"]
    elif not (qid := _halt(project, j, done, draft)):
        return "查的时候它又有进展了，没有动它"
    before = sum(x.get("by") == "checkup" and x["batch"] == bid for x in store.every(project, "questions"))
    if mine and before < TWICE and questions.automatic(project, store.load(project, "questions", qid)):
        questions.answer(project, qid, draft["recommend"], by="checkup")
        return f"已自己处理：{draft['options'][draft['recommend']]['label']}"
    return f"要你定：{qid}"
