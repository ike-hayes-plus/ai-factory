"""运行记录：每一步的用时、排队时间、额度、结果；由它算时限、完成度、预计剩余时间（规格 5.8、5.12，结构 7.6、7.8）。"""
import statistics
from pathlib import Path

import store

BASE = {"ticket": 20 * 60, "build": 15 * 60, "test": 15 * 60}      # 没有历史时的起步值，秒；没列的步骤是 40 分钟


def add(project: Path, **row) -> None:
    store.append(store.state(project) / "records.jsonl", {"at": store.now(), **row})


def rows(project: Path) -> list[dict]:
    return store.rows(store.state(project) / "records.jsonl")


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
    ticket = expected(project, "ticket")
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
                        "done": done, "total": len(tickets), "left": (len(tickets) - done) * ticket, "tickets": tickets})
    total = lambda rows: {"done": sum(r["done"] for r in rows), "total": sum(r["total"] for r in rows), "left": round(sum(r["left"] for r in rows) / max(1, lines))}
    count = lambda values: {v: values.count(v) for v in dict.fromkeys(values)}
    return {"overall": {**total(batches), "tickets": count([t["status"] for b in batches for t in b["tickets"]]), "batches": count([b["state"] for b in batches])},
            "batches": [{**b, "left": round(b["left"])} for b in batches],
            "requirements": [{"id": r["id"], "title": r.get("title") or r["text"][:30], "state": r["state"], "note": r.get("note", ""),
                              **total([b for b in batches if b["requirement"] == r["id"]])} for r in store.every(project, "requirements")]}


def summary(project: Path) -> list[dict]:
    """每批的用时、排队时间占比、额度、一次通过率。"""
    jobs = {j["id"]: j["target"] for j in store.every(project, "jobs")}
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
