"""运行记录：每一步的用时、排队时间、额度、结果；由它算时限、完成度、预计剩余时间（规格 5.4、5.8，结构 7.6、7.8）。"""
import os
import re
import statistics
import time
from collections import Counter
from contextlib import contextmanager
from pathlib import Path

import decisions
import questions
import store

BASE = {"ticket": 20 * 60, "build": 15 * 60, "test": 15 * 60, "quick": 15 * 60, "lint": 5 * 60, "one": 5 * 60, "again": 5 * 60}      # 没有历史时的起步值，秒；没列的步骤是 40 分钟；finish 是一批写完到合入（评审、门禁、合入）


STEPS = {"requirement": "需求", "critic": "挑漏", "design": "设计", "ticket": "写代码", "review": "评审", "rescue": "架构接手", "resolve": "合冲突",
         "apply": "落实决定", "check": "整体检查", "checkup": "体检", "compare": "核对规则", "build": "构建", "test": "整套测试", "quick": "快测", "full": "完整检查", "lint": "静态检查", "one": "单个测试", "again": "只重跑没过的"}     # 给用户看的叫法
KINDS = {"requirement": "需求", "design": "设计", "batch": "批次", "apply": "落实决定", "check": "整体检查", "daily": "每日检查", "rules": "核对规则", "checkup": "体检"}       # 作业的叫法
BUILDS = ("build", "test", "quick", "full", "lint")


_ticket = os.environ.get("FACTORY_TICKET", "")       # 正在做哪张工单（自测是会话起的另一个进程，从环境变量知道）


@contextmanager
def ticket(tid: str):
    """这段时间里记的每一笔（检查、架构接手）都算在这张工单上。"""
    global _ticket
    was, _ticket = _ticket, tid
    try:
        yield
    finally:
        _ticket = was


def add(project: Path, **row) -> None:
    if _ticket:
        row.setdefault("ticket", _ticket)
    if row.get("model") is not None and not row.get("cost") and (row.get("input_tokens") or row.get("output_tokens")):
        row.update(cost=_estimate(project, row), cost_estimated=True)
    store.append(store.state(project) / "records.jsonl", {"at": store.now(), **row})


def _estimate(project: Path, row: dict) -> float:
    """超时被停掉的会话拿不到金额：按这个项目同一个模型以往每个输出 token 和输入 token 的平均花费估。不写死价格，价格变了自己跟上。"""
    same = [r for r in rows(project) if r.get("model") == row["model"] and r.get("cost") and not r.get("cost_estimated")]
    tokens = sum(r.get("input_tokens", 0) + 5 * r.get("output_tokens", 0) for r in same)      # 输出大约贵五倍
    rate = sum(r["cost"] for r in same) / tokens if tokens else 0.0
    return round(rate * (row.get("input_tokens", 0) + 5 * row.get("output_tokens", 0)), 4)


def rows(project: Path) -> list[dict]:
    return store.rows(store.state(project) / "records.jsonl")


WEEK = 7 * 86400


def budget() -> dict | None:
    """用户设的每周花费上限（规格 5.7）：上限，和现在这一周的起止时刻。没设返回 None。"""
    b = store.read_json(store.HOME / "budget.json")
    if not b:
        return None
    start = time.mktime(time.strptime(b["since"], "%Y-%m-%d %H:%M"))
    start += max(0, (time.time() - start) // WEEK) * WEEK
    stamp = lambda t: time.strftime("%Y-%m-%d %H:%M:%S", time.localtime(t))
    return {"limit": b["limit"], "since": stamp(start), "resets": stamp(start + WEEK)}


def _spent(since: str) -> float:
    """全部项目从这个时刻起花了多少，折合美元。"""
    return sum(r.get("cost", 0) for p in store.read_json(store.HOME / "projects.json") or [] for r in rows(Path(p)) if r.get("at", "") >= since)


def over_budget() -> str:
    """这一周全部项目的花费到上限了没有。到了返回给用户看的话；没到或没设上限返回空串。"""
    b = budget()
    if not b:
        return ""
    spent = _spent(b["since"])
    return f"这一周花了折合 {spent:.0f} 美元，到了设的上限 {b['limit']:.0f}，停下了。{b['resets'][:16]} 重置后自动接着做" if spent >= b["limit"] else ""


def plan_seen(info: dict) -> None:
    """记下会话报来的套餐真实余量：本周用了几成、什么时候重置。按量付费的没有这一项，不记。"""
    week = (info.get("unifiedWindows") or {}).get("seven_day") or {}
    if isinstance(week.get("utilization"), (int, float)) and week.get("resetsAt"):
        store.write_json(store.HOME / "plan.json", {"used": week["utilization"], "resets": week["resetsAt"], "at": store.now()})


def plan() -> dict | None:
    """套餐这一周的余量。没报过、或上次报的那一周已经过去，返回 None。"""
    p = store.read_json(store.HOME / "plan.json")
    return p if p and p["resets"] > time.time() else None


def tight() -> bool:
    """这一周的额度可能不够用：照这周到现在的速度推到重置时会超。设了花费上限的按上限算，没设的按套餐真实余量算，两样都没有的当作够用。"""
    b = budget()
    if not b:
        p = plan()
        return bool(p) and p["used"] / max(3600.0, time.time() - (p["resets"] - WEEK)) * WEEK >= 1
    start = time.mktime(time.strptime(b["since"], "%Y-%m-%d %H:%M:%S"))
    spent = _spent(b["since"])
    elapsed = max(3600.0, time.time() - start)      # 刚重置的头一个小时不推算，免得一次花费就判成不够
    return spent / elapsed * WEEK >= b["limit"]


def expected(project: Path, step: str, module: str = "") -> int:
    """这种步骤预计用多少秒：做成了的历史用时的中位数，没有历史用起步值。构建和测试按模块分开算：模块之间快慢能差几十倍。"""
    took = [r["seconds"] for r in rows(project) if r.get("step") == step and r.get("ok") and not r.get("skipped")
            and (not module or r.get("module") == module)]
    return round(statistics.median(took)) if took else BASE.get(step, 40 * 60)


def limit(project: Path, step: str, module: str = "") -> int:
    """时限：预计用时的 2 倍和起步值里较大的。快测按改动挑测试，改到公共的几乎等于跑整套，平常的几秒说明不了：时限不比整套测试的短。"""
    return max(2 * expected(project, step, module), BASE.get(step, 40 * 60), limit(project, "test", module) if step == "quick" else 0)


def progress(project: Path, lines: int) -> dict:
    """整体、每个需求、每个批次的完成度和预计剩余秒数（粗估：一批从开工到合入的历史用时，减去已经花的；
    整体按能同时做几批摊开，但不少于批次之间一个等一个的最长那一串）；
    整体还给出工单和批次各种状态各有多少，每个批次带上它的工单。"""
    each, whole, spent = per_requirement(project), *_batch_time(project)
    batches, waits = [], {}
    for b in store.every(project, "batches"):
        if b["state"] in ("withdrawn", "building"):
            continue
        # 工单对用户只有四种样子：完成、正在做、没开始、跟着批次搁置
        tickets = [{"id": t["id"], "title": t["title"],
                    "status": "done" if t["status"] == "done" or b["state"] == "delivered" else "held" if b["state"] == "held"
                    else "doing" if t["status"] == "doing" and b["state"] == "running" else "todo"} for t in b["tickets"]]
        done = sum(t["status"] == "done" for t in tickets)
        waits[b["id"]] = b.get("depends") or []
        batches.append({"id": b["id"], "title": b.get("title", ""), "requirement": b.get("requirement", ""), "state": b["state"], "note": b.get("note", ""),
                        "suggestions": (b.get("review") or {}).get("suggestions") or [],      # 评审没要求改、留给用户定的
                        "done": done, "total": len(tickets), "tickets": tickets,
                        "left": 0 if b["state"] == "delivered" else max(whole - spent.get(b["id"], 0), whole / 4)})      # 超了平常用时的，说不准还要多久，按四分之一算
    alone = {b["id"]: b["left"] for b in batches}

    def chain(bid: str, seen: tuple = ()) -> float:
        return alone.get(bid, 0) + max((chain(d, (*seen, bid)) for d in waits.get(bid, []) if d not in seen), default=0)

    total = lambda rows: {"done": sum(r["done"] for r in rows), "total": sum(r["total"] for r in rows), 
                          "left": round(max([sum(r["left"] for r in rows) / max(1, lines), *(chain(r["id"]) for r in rows)]))}
    count = lambda values: {v: values.count(v) for v in dict.fromkeys(values)}
    return {"overall": {**total(batches), "tickets": count([t["status"] for b in batches for t in b["tickets"]]), "batches": count([b["state"] for b in batches])},
            "batches": [{**b, "left": round(b["left"])} for b in batches],
            "requirements": [{"id": r["id"], "title": r.get("title") or r["text"][:30], "state": r["state"], "note": r.get("note", ""),
                              **total([b for b in batches if b["requirement"] == r["id"]]), **each.get(r["id"], {})}
                             for r in store.every(project, "requirements")]}


def _batch_time(project: Path) -> tuple[int, dict[str, float]]:
    """一批从开工到合入通常多久（合入了的批次的中位数，没过又接着做的几次加起来，没有历史用起步值），和每批已经花了多久。"""
    spent: dict[str, float] = {}
    merged = set()
    for r in rows(project):
        if r.get("step") == "finish":
            spent[r["batch"]] = spent.get(r["batch"], 0) + r.get("seconds", 0)
            merged |= {r["batch"]} if r["ok"] else set()
    whole = round(statistics.median(spent[b] for b in merged)) if merged else 40 * 60
    for j in store.every(project, "jobs"):
        if j["kind"] == "batch" and j["state"] == "running":
            spent[j["target"]] = spent.get(j["target"], 0) + time.time() - j.get("created", time.time())
    return whole, spent


def _seconds(stamp: str) -> float:
    return time.mktime(time.strptime(stamp, "%Y-%m-%d %H:%M:%S"))


def per_requirement(project: Path) -> dict[str, dict]:
    """每个需求：花了多少额度（它自己的分析，加上它出的批次的全部步骤）、从确认到交付用了多久、问了用户几次、被返工了几次。"""
    reqs = store.every(project, "requirements")
    owner = {b["id"]: b.get("requirement", "") for b in store.every(project, "batches")}
    owner |= {j["id"]: owner.get(j["target"], j["target"] if j["target"].startswith("R") else "") for j in store.every(project, "jobs", archived=True)}
    out = {r["id"]: {"cost": 0.0, "asked": 0, "redone": 0,
                     "lead": round(_seconds(r["delivered"]) - _seconds(r["confirmed"])) if r.get("delivered") and r.get("confirmed") else 0}
           for r in reqs}
    for row in rows(project):
        rid = row.get("requirement") or owner.get(row.get("batch") or row.get("target") or "", "") or owner.get(row.get("job", ""), "")
        if rid in out and row.get("cost"):
            out[rid]["cost"] = round(out[rid]["cost"] + row["cost"], 4)
    for q in store.every(project, "questions"):
        rid = q.get("requirement") or owner.get(q.get("batch", ""), "")
        if rid in out and q.get("by") not in ("auto", "retry", "checkup"):
            out[rid]["asked"] += 1
    for r in reqs:
        if r.get("redo") in out:
            out[r["redo"]]["redone"] += 1
    return out


def wasted(records: list[dict]) -> list[dict]:
    """同一指纹又跑了一遍的那些记录，before 是上回过没过。"""
    last: dict[tuple, bool] = {}
    out = []
    for r in records:
        if r.get("step") not in BUILDS or r.get("skipped") or not r.get("fingerprint"):
            continue
        key = (r["module"], r["step"], r["fingerprint"])
        if r["step"] == "build":        # 换个工作间要用它的产物、原来只为下游构建的要验它自己，都得再构建一次，不算白跑
            key += (r.get("worktree", ""), bool(r.get("upstream")))
        if key in last and not r.get("retry"):
            out.append({**r, "before": last[key]})
        last[key] = r["ok"]
    return out


def _waste(records: list[dict]) -> dict[tuple, tuple[int, int]]:
    """每个模块的每种检查白跑了几次：上回通过了还重跑（跳过判断漏了），上回没过、内容没变又跑（原样重试，只会再错一遍）。"""
    count = Counter((r["module"], r["step"], r["before"]) for r in wasted(records))
    return {(m, k): (count[m, k, True], count[m, k, False]) for m, k, _ in count}


PROBLEM = re.compile(r"error|warn|fail|violat|错|违|没过|不得|必须|不许|超出|不能", re.I)
SUMMARY = re.compile(r"tests? run|time elapsed|exit code|退出码|日志|compilation error|failed to execute|build fail|^\W*\w*fail\w*\W*$", re.I)      # 汇总行：说不出是哪一种错


def reasons(text: str, most: int = 8) -> dict[str, str]:
    """一次没过的输出里报了哪几种错：去掉颜色、路径、名字、引号里的内容和数字，同一种错在不同地方报出来就是同一句。
    返回 这一句 → 原文（带着具体数字，给写代码的看）。"""
    out: dict[str, str] = {}
    for line in text.splitlines():
        line = line[:500]       # 压缩过的代码一行几万字，正则会算很久；报的是什么错开头就看得出
        if PROBLEM.search(line) and not SUMMARY.search(line):
            raw = line = re.sub(r"\x1b\[[\d;]*m", "", line)
            line = re.sub(r"\"[^\"]*\"|'[^']*'|`[^`]*`|<[^>]*>|\S*[/\\]\S+|\b[\w.$]*\w\.\w[\w.$]*(\([^)]*\))?", " ", line)
            line = re.sub(r"[\s:：|=\-]+", " ", re.sub(r"\d+", "#", line)).strip()[:120]
            if len(line) > 12:
                out.setdefault(line, re.sub(r"\S*[/\\]\S+\s*", "", raw).strip()[:200])
    return dict(list(out.items())[:most])


def _common(records: list[dict]) -> list[tuple[str, int]]:
    """检查里反复报的同一种错，按几张工单撞上过算（一张工单改了几轮只算一次；整批的按作业算），至少 3 张才列。返回 (原文, 几张)。"""
    seen: dict[str, set] = {}
    said: dict[str, str] = {}
    for r in records:
        for key, raw in (r.get("why") or {}).items():
            seen.setdefault(key, set()).add(_unit(r))
            said[key] = raw
    return sorted(((said[k], len(u)) for k, u in seen.items() if len(u) >= 3), key=lambda x: -x[1])[:10]


def _unit(r: dict) -> str:
    return r.get("ticket") or r.get("job") or ""


LATELY = 30     # 只看最近这么多张工单：不再犯的自己就从提示里撤掉了


def habits(project: Path, modules: set[str]) -> list[str]:
    """这些模块最近的工单在检查里反复犯的错（原文），写新工单时提醒避开。"""
    mine = [r for r in rows(project) if r.get("step") == "rules" or r.get("step") in BUILDS and r.get("module") in modules and not r.get("skipped")]
    lately = list(dict.fromkeys(r["ticket"] for r in reversed(mine) if r.get("ticket")))[:LATELY]
    since = next((n for n, r in enumerate(mine) if r.get("ticket") in lately), 0)       # 同一段时间里整批检查才报的（自测拦不住的）也算
    return [why for why, _ in _common([r for r in mine[since:] if not r.get("ticket") or r["ticket"] in lately])]


def _late(project: Path) -> Counter:
    """每个模块的每种检查，有几份不同的内容到整批或每日检查才没过。原样重跑就过了的（不稳定）、超时的不算。"""
    whole = [r for r in rows(project) if r.get("step") in BUILDS and r.get("whole") and not r.get("skipped") and r.get("fingerprint")]
    what = lambda r: (r["module"], r["step"], r["fingerprint"])
    fine = {what(r) for r in whole if r["ok"]}
    return Counter(k[:2] for k in {what(r) for r in whole if not r["ok"] and not r.get("timed_out")} - fine)


def late(project: Path, often: int = 3) -> str:
    """反复到整批或每日检查才报出来的检查：提醒用户挪到自测跑得到的地方，早一步报便宜得多。"""
    found = [f"{m} 的{STEPS[k]}（{n} 次）" for (m, k), n in _late(project).most_common(5) if n >= often]
    return f"这些检查反复到整批才报出来，能挪进 lint、build、quick 的挪过去，写代码的当场就能改：{'、'.join(found)}" if found else ""


WINDOW = 10     # 头几批算起点，最近几批算现在


def _windows(project: Path) -> tuple[str, str] | None:
    """(第 10 批交付的时刻, 倒数第 10 批开始前的时刻)。不够 20 批的没法比，返回 None。"""
    ends = sorted(b["delivered"] for b in store.every(project, "batches") if b["state"] == "delivered" and b.get("delivered"))
    return (ends[WINDOW - 1], ends[-WINDOW - 1]) if len(ends) >= 2 * WINDOW else None


def efficiency(project: Path, after: str = "", until: str = "9") -> dict[str, float | None]:
    """高效看得见的几个数（规格 5.4），只算 after 之后、until 为止的。没有记录的是 None。"""
    inside = lambda at: after < at <= until
    all_rows = [r for r in rows(project) if inside(r.get("at", ""))]
    batches = [b for b in store.every(project, "batches") if inside(b.get("delivered") or "8")]
    share = lambda part, whole: round(part / whole, 2) if whole else None
    tried = [r for r in all_rows if r.get("step") == "ticket" and r.get("ticket")]
    first: dict[str, bool] = {}
    for r in tried:
        first.setdefault(r["ticket"], r["ok"])
    stumbled, begun = set(), set()        # 第一次交活之前，自测就没过的
    for r in all_rows:
        if r.get("ticket") and r["ticket"] not in begun:
            if r["step"] == "ticket":
                begun.add(r["ticket"])
            elif r["step"] in (*BUILDS, "rules") and not r.get("ok") and not r.get("timed_out"):
                stumbled.add(r["ticket"])
    # 架构接手做成的也是做成了；接手花的也算在这张工单上
    done = {r["ticket"] for r in tried if r["ok"]} | {t["id"] for b in batches for t in b["tickets"] if t["status"] == "done" and t["id"] in first}
    worked = [r for r in all_rows if r.get("ticket") and r.get("step") in ("ticket", "rescue")]
    checks = [r for r in all_rows if r.get("step") in (*BUILDS, "again") and not r.get("skipped")]
    ran, waited = sum(r["seconds"] for r in checks), sum(r["wait_seconds"] for r in checks)
    once = [b["review_once"] for b in batches if "review_once" in b]
    total = sum(r.get("cost", 0) for r in all_rows)
    # 返工：同一张工单第 2 次以后的会话、架构接手和合冲突、同一批第 2 次以后的评审
    seen, redone = set(), 0.0
    for r in all_rows:
        if r.get("step") in ("ticket", "review", "rescue", "resolve"):
            key = (r["step"], r.get("ticket") if r["step"] == "ticket" else r.get("target"))
            redone += r.get("cost", 0) if key in seen or r["step"] in ("rescue", "resolve") else 0
            seen.add(key)
    planning = [r.get("cost", 0) for r in all_rows if r.get("step") in ("requirement", "critic", "design", "apply")]
    files = {t: n for t, (n, _) in _sized(tried).items()}
    ended = {r["id"] for r in store.every(project, "requirements") if inside(r.get("delivered") or "")}
    reqs = [v for rid, v in per_requirement(project).items() if v["lead"] and rid in ended]
    delivered = [b for b in batches if b["state"] == "delivered"]
    spent = Counter()
    for r in all_rows:
        spent[r.get("batch") or r.get("target") or ""] += r.get("cost", 0)
    return {"交付了几批（样本）": float(len(delivered)),
            "每个需求花费": share(sum(v["cost"] for v in reqs), len(reqs)),
            "每个需求确认到交付（小时）": share(sum(v["lead"] for v in reqs) / 3600, len(reqs)),
            "返工占花费": share(redone, total),
            "需求和设计占花费": share(sum(planning), total),
            "工单一次通过": share(sum(first.values()), len(first)),
            "写完第一次自测就过": share(sum(ok and t not in stumbled for t, ok in first.items()), len(first)),
            "每张工单几轮对话": share(sum(r.get("turns", 0) for r in worked), len(done)),
            "每张工单花费": share(sum(r.get("cost", 0) for r in worked), len(done)),
            "每改一个文件花费": share(sum(r.get("cost", 0) for r in worked if r["ticket"] in files), sum(files.values())),
            "交给架构接手的工单": share(len({r.get("ticket") or r.get("batch") for r in all_rows if r.get("step") == "rescue"}), len(done)),        # 整批的接手算一张
            "没过的检查占检查用时": share(sum(r["seconds"] for r in checks if not r["ok"]), ran),
            "排队占检查用时": share(waited, ran + waited),
            "评审一轮就过": share(sum(once), len(once)),
            "每张工单摊到的需求和设计花费": share(sum(planning), len(done)),
            "每批花费": share(sum(spent[b["id"]] for b in delivered), len(delivered))}


PHASES = ("等合入", "等构建", "构建和测试", "AI 会话")


def paces(project: Path, records: list[dict]) -> list[dict]:
    """合入了的每批，从第一次派出到合入多少秒（total），花在哪：排队等合入、排队等构建、真在构建和测试、AI 会话。
    评审和门禁会同时跑，几项加起来不等于总数；剩下没归类的多半是停着等人、等派出。"""
    jobs = {j["id"]: j["target"] for j in store.every(project, "jobs")}
    began, spent, out = {}, {}, []
    for r in records:
        key, step = r.get("batch") or jobs.get(r.get("job", ""), "") or r.get("target") or "", r.get("step")
        if step == "dispatch":
            began.setdefault(key, _seconds(r["at"]))
        if key not in began:
            continue
        s = spent.setdefault(key, Counter())
        if step == "landing":
            s["等合入"] += r["wait_seconds"]
        elif step in (*BUILDS, "one", "again"):
            s["等构建"] += r.get("wait_seconds", 0)
            s["构建和测试"] += r.get("seconds", 0)
        elif r.get("model"):
            s["AI 会话"] += r.get("seconds", 0)
        elif step == "finish" and r["ok"]:
            out.append({"batch": key, "at": r["at"], "total": _seconds(r["at"]) - began.pop(key), **{p: s[p] for p in PHASES}})
    return out


def work(batch: dict) -> int:
    """一批有多少活：各张工单验收标准的总字数。写代码之前就知道，又和张数无关：同样的活拆成几张都一样大。"""
    return sum(len(a) for t in batch.get("tickets") or [] if isinstance(t, dict) and isinstance(t.get("acceptance"), list) for a in t["acceptance"] if isinstance(a, str))


def sizes(project: Path) -> list[tuple[int, int, int]]:
    """合入了的每批：(多少活, 从派出到合入多少秒, 写代码多少秒，返工和架构接手都算)，从小到大。"""
    mine, spent = rows(project), Counter()
    for r in mine:
        if r.get("ticket") and r.get("step") in ("ticket", "rescue"):
            spent[r["ticket"]] += r.get("seconds", 0)
    batches = {b["id"]: b for b in store.every(project, "batches")}
    return sorted((work(b), d["total"], sum(spent[t["id"]] for t in b["tickets"])) for d in paces(project, mine) if (b := batches.get(d["batch"])) and work(b))


GOALS = {"每个需求花费": "比起点低", "每个需求确认到交付（小时）": "比起点低", "每改一个文件花费": "比起点低", "需求和设计占花费": "≤0.2", "返工占花费": "≤0.1",
         "工单一次通过": "≥0.8", "写完第一次自测就过": "≥0.6", "交给架构接手的工单": "≤0.05", "评审一轮就过": "≥0.6", "没过的检查占检查用时": "≤0.2", "排队占检查用时": "≤0.15"}


def _sized(records: list[dict]) -> dict[str, tuple[int, bool]]:
    """每张工单改了几个文件、是不是一次通过。"""
    first, files = {}, {}
    for r in records:
        if r.get("step") == "ticket" and r.get("ticket"):
            first.setdefault(r["ticket"], r["ok"])
            files[r["ticket"]] = max(files.get(r["ticket"], 0), r.get("files", 0))
    return {t: (n, first[t]) for t, n in files.items() if n}


def report(project: Path) -> str:
    """给用户看的报表。每一段写明看什么、该怎么办。"""
    say = lambda step: STEPS.get(step, step)
    runs: dict[tuple, dict] = {}
    cost: Counter = Counter()
    found: Counter = Counter()
    for r in rows(project):
        cost[r.get("step", "")] += r.get("cost", 0)
        if r.get("step") == "finding":
            found[r["violates"]] += 1
        elif r.get("step") in BUILDS:
            s = runs.setdefault((r["module"], r["step"]), Counter())
            s.update(ran=int(not r["skipped"]), skipped=int(r["skipped"]), failed=int(not r["ok"]), seconds=r["seconds"], wait=r["wait_seconds"])
            s["longest"] = max(s["longest"], r["seconds"])
            s["dirtied"] += int(r.get("dirtied", False))
            s["untried"] += int(r.get("untried", False))
            s["timed_out"] += int(r.get("timed_out", False))
    minutes = lambda seconds: f"{seconds / 60:.1f} 分"
    show, spans = lambda v: "—" if v is None else str(v), _windows(project)
    parts = [efficiency(project)] + ([efficiency(project, until=spans[0]), efficiency(project, after=spans[1])] if spans else [])
    lines = ["高效：全部" + (f" 头 {WINDOW} 批 最近 {WINDOW} 批" if spans else f"（交付满 {2 * WINDOW} 批后，列出头 {WINDOW} 批和最近 {WINDOW} 批对比）") + " 目标"]
    lines += [f"  {name} {' '.join(show(p[name]) for p in parts)} {GOALS.get(name, '—')}" for name in parts[0]]
    sizes: dict[str, list[bool]] = {}
    for t, (size, ok) in _sized(rows(project)).items():
        sizes.setdefault("1～4" if size < 5 else "5～12" if size < 13 else "13 以上", []).append(ok)
    lines += ["工单大小和一次通过：改几个文件 几张 一次通过"] + [f"  {k} {len(v)} {sum(v) / len(v):.0%}" for k, v in sorted(sizes.items())] if sizes else []
    if common := _common(rows(project)):
        lines += ["检查里反复报的同一种错（能自动改的配进整理命令 sync，改不了的写进 [[rules]] 的规则文件、把怎么改写进报错；还在犯的会自动提醒写新工单的）：几张工单 报错"]
        lines += [f"  {n} {why}" for why, n in common]
    lines += ["构建和测试（按总用时排）：模块 步骤 跑了几次 跳过几次 没过几次 平均 最长 排队合计"]
    lines += [f"  {m} {say(k)} {s['ran']} {s['skipped']} {s['failed']} {minutes(s['seconds'] / max(1, s['ran']))} {minutes(s['longest'])} {minutes(s['wait'])}"
              for (m, k), s in sorted(runs.items(), key=lambda x: -x[1]["seconds"])]
    if late := _late(project):
        lines += ["到整批或每日检查才报的（工单自测时没拦住；自测跑的 lint、build、quick 里能查的，挪进去）：模块 步骤 几次"]
        lines += [f"  {m} {say(k)} {n}" for (m, k), n in late.most_common()]
    dirty = [f"  {m} {say(k)} {s['dirtied']} 次" for (m, k), s in sorted(runs.items()) if s["dirtied"]]
    if dirty:
        lines += ["命令跑完模块内容变了（往模块里写了 git 不忽略的文件，同样的代码下次还得重跑；把生成物加进 .gitignore）："] + dirty
    if hollow := [f"  {m} {s['untried']}/{s['ran']} 次" for (m, k), s in sorted(runs.items()) if s["untried"]]:
        lines += ["快测一个用例都没跑到的（只验了编译；让 quick 把提到了改动的测试也挑上）："] + hollow
    slow = [f"  {m} {say(k)} {s['timed_out']} 次" for (m, k), s in sorted(runs.items()) if s["timed_out"]]
    if slow:
        lines += ["超时、中途被停掉的（会独占着再跑一次，不当成代码错）："] + slow
    flaky = Counter(r["module"] for r in rows(project) if r.get("step") == "flaky")
    if flaky:
        lines += ["不稳定的测试（整批门禁、每日检查里第一次没过、原样重跑通过；修好或隔离，不然迟早误报）："] + [f"  {m} {n} 次" for m, n in flaky.most_common()]
    unseen = Counter((r["module"], f) for r in rows(project) if r.get("step") == "unseen" for f in r["files"])
    if unseen:
        lines += ["检查读了没登记的文件（改了它，工厂以为这个模块没变：过了的会跳过不验。写进这个模块的 inputs）：模块 文件"] + [f"  {m} {f}" for m, f in sorted(unseen)]
    waste = _waste(rows(project))
    if waste:
        lines += ["白跑（同样的内容、同一条命令又跑了一遍；不算超时和不稳定的有意重跑）：模块 步骤 上回通过还重跑 没过后原样重跑"]
        lines += [f"  {m} {say(k)} {a} {b}" for (m, k), (a, b) in sorted(waste.items())]
    misses = [r for r in rows(project) if r.get("step") == "backstop_miss"]
    if misses:
        lines += ["兜底查出、当时没拦住的：模块 可能引入的批次（其中整批门禁没跑它测试的）"]
        lines += [f"  {r['module']} {'、'.join(r['batches']) or '—'}（{'、'.join(r['untested']) or '—'}）" for r in misses]
    clashed = Counter(f for r in rows(project) if r.get("step") == "conflict" for f in r["files"])
    if clashed:
        lines += ["变基时自动合不了的文件（反复出现的：拆成一项一个文件，或相关的工单放同一批）：次数 文件"] + [f"  {n} {f}" for f, n in clashed.most_common(10)]
    waits = [r["wait_seconds"] for r in rows(project) if r.get("step") == "dispatch"]
    if waits:
        lines += [f"批次就绪到派出：平均 {minutes(sum(waits) / len(waits))}，最长 {minutes(max(waits))}"]
    if done := paces(project, rows(project))[-WINDOW:]:
        lines += [f"最近 {len(done)} 批从派出到合入平均 {minutes(sum(d['total'] for d in done) / len(done))}，其中" + "，".join(f"{p} {minutes(sum(d[p] for d in done) / len(done))}" for p in PHASES)]
    answers = [(_seconds(q["answered"]) - _seconds(q["asked"])) for q in store.every(project, "questions") if q.get("by") == "user"]
    if answers:
        lines += [f"等你回答：{len(answers)} 次，平均 {minutes(sum(answers) / len(answers))}，最长 {minutes(max(answers))}"]
    lines += ["需求：编号 确认到交付 额度 问了几次 返工几次"]
    lines += [f"  {rid} {minutes(v['lead']) if v['lead'] else '—'} {v['cost']:.2f} {v['asked']} {v['redone']}" for rid, v in per_requirement(project).items()]
    lines += ["花费（折合美元）：步骤 金额"] + [f"  {say(k)} {v:.2f}" for k, v in cost.most_common() if v]
    lines += ["评审指出最多的（值得写进 [[rules]] 规则文件的）：次数 违反了哪一处"] + [f"  {n} {v}" for v, n in found.most_common(10)]
    if wrong := [r for r in store.every(project, "requirements") if r.get("lesson")]:
        live = {r["id"] for r in decisions.lessons(project, queued=True)}
        lines += ["你指出过的错：编号 现在怎样 为什么没拦住"]
        lines += [f"  {r['id']} {'还在提醒' if r['id'] in live else '你删掉了' if r['lesson'].get('dropped') else '已有检查拦着' if r['lesson']['rooted'] and r['state'] == 'delivered' else '又犯过'} {r['lesson']['why']}" for r in wrong]
        if engine := [f"  {r['id']} {r['lesson']['factory']}" for r in wrong if r["lesson"].get("factory")]:
            lines += ["其中要改工厂本身的（工厂不改自己的规矩和检查，由你定）："] + engine
    if signs := [r for r in rows(project) if r.get("step") == "checkup" and r.get("sign")]:
        lines += ["体检提醒过的：时间 什么事"] + [f"  {r['at'][5:16]} {r['said']}" for r in signs[-20:]]
    if found := [c for c in store.every(project, "checkups") if c.get("did")]:
        lines += ["体检查过的：编号 时间 批次 原因 怎么处理的 怎么防"]
        lines += [f"  {c['id']} {c['at'][5:16]} {c['batch']} {c.get('cause') or '跑得慢'}（{c['did']}）{c.get('root', '')}" for c in found[-20:]]
    lines += ["评审的建议（没要求改，要做就提一条需求）："]
    lines += [f"  {b['id']} {s}" for b in store.every(project, "batches") for s in (b.get("review") or {}).get("suggestions") or []]
    return "\n".join(lines)


def summary(project: Path) -> list[dict]:
    """每批的用时、排队时间占比、额度、一次通过率。"""
    jobs = {j["id"]: j["target"] for j in store.every(project, "jobs", archived=True)}
    out: dict[str, dict] = {}
    seen: set[str] = set()
    for r in rows(project):
        key = r.get("batch") or r.get("target") or jobs.get(r.get("job", ""), "")
        if not key.startswith("B"):
            continue
        s = out.setdefault(key, {"batch": key, "seconds": 0, "wait_seconds": 0, "cost": 0.0, "tickets": 0, "first_pass": 0})
        s["seconds"] += r.get("seconds", 0)
        s["wait_seconds"] += r.get("wait_seconds", 0)
        s["cost"] = round(s["cost"] + r.get("cost", 0), 4)
        if r["step"] == "ticket" and r["ticket"] not in seen:       # 评审退回再修的不重复数
            seen.add(r["ticket"])
            s["tickets"] += 1
            s["first_pass"] += r["ok"]
    return [{**s, "wait_share": round(s["wait_seconds"] / max(1, s["seconds"] + s["wait_seconds"]), 2)} for s in out.values()]
