"""运行记录：每一步的用时、排队时间、额度、结果；由它算时限、完成度、预计剩余时间（规格 5.4、5.8，结构 7.6、7.8）。"""
import statistics
import time
from collections import Counter
from pathlib import Path

import store

BASE = {"ticket": 20 * 60, "build": 15 * 60, "test": 15 * 60, "quick": 15 * 60, "lint": 5 * 60}      # 没有历史时的起步值，秒；没列的步骤是 40 分钟


def add(project: Path, **row) -> None:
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


def over_budget() -> str:
    """这一周全部项目的花费到上限了没有。到了返回给用户看的话；没到或没设上限返回空串。"""
    b = budget()
    if not b:
        return ""
    spent = sum(r.get("cost", 0) for p in store.read_json(store.HOME / "projects.json") or [] for r in rows(Path(p)) if r.get("at", "") >= b["since"])
    return f"这一周花了折合 {spent:.0f} 美元，到了设的上限 {b['limit']:.0f}，停下了。{b['resets'][:16]} 重置后自动接着做" if spent >= b["limit"] else ""


def tight() -> bool:
    """这一周的额度可能不够用：设了上限，照这周到现在的花钱速度推到重置时会超。没设上限的当作够用。"""
    b = budget()
    if not b:
        return False
    start = time.mktime(time.strptime(b["since"], "%Y-%m-%d %H:%M:%S"))
    spent = sum(r.get("cost", 0) for p in store.read_json(store.HOME / "projects.json") or [] for r in rows(Path(p)) if r.get("at", "") >= b["since"])
    elapsed = max(3600.0, time.time() - start)      # 刚重置的头一个小时不推算，免得一次花费就判成不够
    return spent / elapsed * WEEK >= b["limit"]


def expected(project: Path, step: str, module: str = "") -> int:
    """这种步骤预计用多少秒：做成了的历史用时的中位数，没有历史用起步值。构建和测试按模块分开算：模块之间快慢能差几十倍。"""
    took = [r["seconds"] for r in rows(project) if r.get("step") == step and r.get("ok") and not r.get("skipped")
            and (not module or r.get("module") == module)]
    return round(statistics.median(took)) if took else BASE.get(step, 40 * 60)


def limit(project: Path, step: str, module: str = "") -> int:
    """时限：预计用时的 2 倍和起步值里较大的。"""
    return max(2 * expected(project, step, module), BASE.get(step, 40 * 60))


def progress(project: Path, lines: int) -> dict:
    """整体、每个需求、每个批次的完成度和预计剩余秒数（剩余工单数乘以历史中位数，除以线数）；
    整体还给出工单和批次各种状态各有多少，每个批次带上它的工单。"""
    ticket, each = expected(project, "ticket"), per_requirement(project)
    batches = []
    for b in store.every(project, "batches"):
        if b["state"] in ("withdrawn", "building"):
            continue
        # 工单对用户只有四种样子：完成、正在做、没开始、跟着批次搁置
        tickets = [{"id": t["id"], "title": t["title"],
                    "status": "done" if t["status"] == "done" or b["state"] == "delivered" else "held" if b["state"] == "held"
                    else "doing" if t["status"] == "doing" and b["state"] == "running" else "todo"} for t in b["tickets"]]
        done = sum(t["status"] == "done" for t in tickets)
        batches.append({"id": b["id"], "title": b.get("title", ""), "requirement": b.get("requirement", ""), "state": b["state"], "note": b.get("note", ""),
                        "suggestions": (b.get("review") or {}).get("suggestions") or [],      # 评审没要求改、留给用户定的
                        "done": done, "total": len(tickets), "left": (len(tickets) - done) * ticket, "tickets": tickets})
    total = lambda rows: {"done": sum(r["done"] for r in rows), "total": sum(r["total"] for r in rows), "left": round(sum(r["left"] for r in rows) / max(1, lines))}
    count = lambda values: {v: values.count(v) for v in dict.fromkeys(values)}
    return {"overall": {**total(batches), "tickets": count([t["status"] for b in batches for t in b["tickets"]]), "batches": count([b["state"] for b in batches])},
            "batches": [{**b, "left": round(b["left"])} for b in batches],
            "requirements": [{"id": r["id"], "title": r.get("title") or r["text"][:30], "state": r["state"], "note": r.get("note", ""),
                              **total([b for b in batches if b["requirement"] == r["id"]]), **each.get(r["id"], {})}
                             for r in store.every(project, "requirements")]}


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
        if rid in out and q.get("by") != "auto":
            out[rid]["asked"] += 1
    for r in reqs:
        if r.get("redo") in out:
            out[r["redo"]]["redone"] += 1
    return out


def _waste(records: list[dict]) -> dict[tuple, tuple[int, int]]:
    """同一指纹又跑了一遍的：上回通过了还重跑（跳过判断漏了），上回没过、内容没变又跑（原样重试，只会再错一遍）。"""
    last: dict[tuple, bool] = {}
    out: dict[tuple, list[int]] = {}
    for r in records:
        if r.get("step") not in ("build", "test", "quick", "lint") or r.get("skipped") or not r.get("fingerprint"):
            continue
        key = (r["module"], r["step"], r["fingerprint"])
        # 构建产物只认本工作间：别的工作间再构建同样的内容不算白跑
        if key in last and not r.get("retry") and not (last[key] and r["step"] == "build"):
            out.setdefault(key[:2], [0, 0])[0 if last[key] else 1] += 1
        last[key] = r["ok"]
    return {k: tuple(v) for k, v in out.items()}


def report(project: Path) -> str:
    """给用户看的报表：哪个模块的构建和测试慢、排了多久，哪些命令会让同样的代码白跑、哪些测试不稳定，白跑了几次；钱花在哪一步；评审最常指出违反哪一处。"""
    runs: dict[tuple, dict] = {}
    cost: Counter = Counter()
    found: Counter = Counter()
    for r in rows(project):
        cost[r.get("step", "")] += r.get("cost", 0)
        if r.get("step") == "finding":
            found[r["violates"]] += 1
        elif r.get("step") in ("build", "test", "quick", "lint"):
            s = runs.setdefault((r["module"], r["step"]), Counter())
            s.update(ran=int(not r["skipped"]), skipped=int(r["skipped"]), failed=int(not r["ok"]), seconds=r["seconds"], wait=r["wait_seconds"])
            s["longest"] = max(s["longest"], r["seconds"])
            s["dirtied"] += int(r.get("dirtied", False))
            s["timed_out"] += int(r.get("timed_out", False))
    minutes = lambda seconds: f"{seconds / 60:.1f} 分"
    lines = ["构建和测试（按总用时排）：模块 步骤 跑了几次 跳过几次 没过几次 平均 最长 排队合计"]
    lines += [f"  {m} {k} {s['ran']} {s['skipped']} {s['failed']} {minutes(s['seconds'] / max(1, s['ran']))} {minutes(s['longest'])} {minutes(s['wait'])}"
              for (m, k), s in sorted(runs.items(), key=lambda x: -x[1]["seconds"])]
    dirty = [f"  {m} {k} {s['dirtied']} 次" for (m, k), s in sorted(runs.items()) if s["dirtied"]]
    if dirty:
        lines += ["命令跑完模块内容变了（往模块里写了 git 不忽略的文件，同样的代码下次还得重跑；把生成物加进 .gitignore）："] + dirty
    slow = [f"  {m} {k} {s['timed_out']} 次" for (m, k), s in sorted(runs.items()) if s["timed_out"]]
    if slow:
        lines += ["超时（第一次超时会原样再跑一次，不交给模型）："] + slow
    flaky = Counter(r["module"] for r in rows(project) if r.get("step") == "flaky")
    if flaky:
        lines += ["不稳定的测试（整批门禁、每日检查里第一次没过、原样重跑通过；修好或隔离，不然迟早误报）："] + [f"  {m} {n} 次" for m, n in flaky.most_common()]
    waste = _waste(rows(project))
    if waste:
        lines += ["白跑（同样的内容、同一条命令又跑了一遍；不算超时和不稳定的有意重跑）：模块 步骤 上回通过还重跑 没过后原样重跑"]
        lines += [f"  {m} {k} {a} {b}" for (m, k), (a, b) in sorted(waste.items())]
    misses = [r for r in rows(project) if r.get("step") == "backstop_miss"]
    if misses:
        lines += ["兜底查出、当时没拦住的：模块 可能引入的批次（其中整批门禁没跑它测试的）"]
        lines += [f"  {r['module']} {'、'.join(r['batches']) or '—'}（{'、'.join(r['untested']) or '—'}）" for r in misses]
    waits = [r["wait_seconds"] for r in rows(project) if r.get("step") == "dispatch"]
    if waits:
        lines += [f"批次就绪到派出：平均 {minutes(sum(waits) / len(waits))}，最长 {minutes(max(waits))}"]
    lines += ["需求：编号 确认到交付 额度 问了几次 返工几次"]
    lines += [f"  {rid} {minutes(v['lead']) if v['lead'] else '—'} {v['cost']:.2f} {v['asked']} {v['redone']}" for rid, v in per_requirement(project).items()]
    lines += ["花费（折合美元）：步骤 金额"] + [f"  {k} {v:.2f}" for k, v in cost.most_common() if v]
    lines += ["评审指出最多的（值得写进项目规范的）：次数 违反了哪一处"] + [f"  {n} {v}" for v, n in found.most_common(10)]
    lines += ["评审的建议（没要求改，要做就提一条需求）："]
    lines += [f"  {b['id']} {s}" for b in store.every(project, "batches") for s in (b.get("review") or {}).get("suggestions") or []]
    return "\n".join(lines)


def summary(project: Path) -> list[dict]:
    """每批的用时、排队时间占比、额度、一次通过率。"""
    jobs = {j["id"]: j["target"] for j in store.every(project, "jobs", archived=True)}
    out: dict[str, dict] = {}
    for r in rows(project):
        key = r.get("batch") or r.get("target") or jobs.get(r.get("job", ""), "")
        if not key.startswith("B"):
            continue
        s = out.setdefault(key, {"batch": key, "seconds": 0, "wait_seconds": 0, "cost": 0.0, "tickets": 0, "first_pass": 0})
        s["seconds"] += r.get("seconds", 0)
        s["wait_seconds"] += r.get("wait_seconds", 0)
        s["cost"] = round(s["cost"] + r.get("cost", 0), 4)
        if r["step"] == "ticket" and r["ok"]:
            s["tickets"] += 1
            s["first_pass"] += r["attempt"] == 1
    return [{**s, "wait_share": round(s["wait_seconds"] / max(1, s["seconds"] + s["wait_seconds"]), 2)} for s in out.values()]
