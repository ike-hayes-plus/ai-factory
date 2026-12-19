"""需求（规格 5.1、5.7、6.6、6.9）：理解用户的原话，分两类，写验收场景，挑漏；用户确认后才放行。"""
from pathlib import Path

import questions
import records
import session
import store


def submit(project: Path, text: str) -> str:
    return store.create(project, "requirements", "R", {"text": text.strip(), "state": "new", "submitted": store.now()})


def _ask(job, skill: str, prompt: str, check) -> dict:
    data, _, why = session.ask(
        job.project, prompt, check=check, skill=skill, models=job.cfg["models"], tools=session.READ_ONLY, limit=records.limit(job.project, skill),
        env={"FACTORY_PROJECT": str(job.project), "FACTORY_REQUIREMENT": job.target},
        log=store.state(job.project) / "logs" / f"{job.target}-{skill}-{job.id}.log", beat=lambda doing, **more: job.beat(f"{skill} {doing}", **more),
        record=lambda ok, use: records.add(job.project, step=skill, requirement=job.target, ok=ok, **use))
    if data is None:
        raise questions.Stuck(f"{job.target} 的需求没分析出来：{why}")
    return data


def _points(items) -> bool:
    return isinstance(items, list) and all(isinstance(i, dict) and all(i.get(k) for k in ("point", "question", "recommend", "reason")) for i in items)


def run(job) -> None:
    """分析一个需求，放进待确认池。"""
    r, modules = store.load(job.project, "requirements", job.target), job.cfg["modules"]

    def flaws(d: dict) -> list[str]:
        strings = lambda v: isinstance(v, list) and all(isinstance(s, str) and s.strip() for s in v)
        return [why for bad, why in (
            (not d.get("title"), "缺 title"),
            (not strings(d.get("clear")) or not _points(d.get("unclear")), "clear 是字符串列表；unclear 每项要有 point、question、recommend、reason"),
            (not d.get("clear") and not d.get("unclear"), "clear 和 unclear 不能都空"),
            (not strings(d.get("scenarios")) or not d.get("scenarios"), "scenarios 至少一条"),
            (not isinstance(d.get("grants"), list) or not all(isinstance(g, dict) and g.get("what") and g.get("why") for g in d["grants"]),
             "grants 每项要有 what 和 why，没有就给空列表"),
            (not d.get("modules") or not set(d["modules"]) <= set(modules), f"modules 只能从这些里选，至少一个：{'、'.join(modules)}"),
            (not strings(d.get("depends", [])), "depends 是需求编号的列表"),
        ) if bad]

    others = [f"- {x['id']} {x.get('title', '')}" for x in store.every(job.project, "requirements") if x["id"] != r["id"] and x["state"] != "delivered"]
    found = _ask(job, "requirement", "\n\n".join(p for p in [
        f"用户提的需求（{r['id']}）：\n{r['text']}",
        "项目的模块：\n" + "\n".join(f"- {n}：{m['path']}" for n, m in modules.items()),
        "还没交付的其他需求：\n" + "\n".join(others) if others else ""] if p), flaws)
    unclear = [{**u, "by": "requirement"} for u in found["unclear"]]
    if unclear or len(found["modules"]) > 1:      # 没有歧义、只涉及一个模块的小需求不挑漏
        missed = _ask(job, "critic", "\n\n".join([
            f"用户提的需求：\n{r['text']}",
            "需求职责的理解：\n无歧义：\n" + "\n".join(f"- {c}" for c in found["clear"]) + "\n有歧义、已经要问用户的：\n"
            + "\n".join(f"- {u['point']}：{u['question']}" for u in unclear),
            "已列出的授权：\n" + "\n".join(f"- {g['what']}" for g in found["grants"])]),
            lambda d: [] if _points(d.get("missed")) else ["missed 每项要有 point、question、recommend、reason，没有就给空列表"])["missed"]
        unclear += [{**m, "by": "critic"} for m in missed]
    store.write_text(store.state(job.project) / "scenarios" / f"{r['id']}.md", "\n".join(f"- {s}" for s in found["scenarios"]) + "\n")
    store.change(job.project, "requirements", r["id"], {
        "state": "pending", "title": found["title"], "clear": found["clear"], "unclear": unclear, "grants": found["grants"],
        "modules": found["modules"], "depends": found.get("depends", [])})


def confirm(project: Path, rid: str, answers: list[str]) -> None:
    """用户确认：有歧义的每一条都要有回答（照推荐的就填推荐的内容），授权一并确认。确认后才进自动化。"""
    r = store.load(project, "requirements", rid)
    if r["state"] != "pending":
        raise ValueError(f"{rid} 不在待确认")
    if len(answers) != len(r["unclear"]) or not all(a.strip() for a in answers):
        raise ValueError("有歧义的每一条都要回答")
    store.change(project, "requirements", rid, {"state": "confirmed", "confirmed": store.now(),
                                                "unclear": [{**u, "answer": a.strip()} for u, a in zip(r["unclear"], answers)]})


def document(r: dict) -> str:
    """需求文档：确认过的内容。验收场景不在里面。"""
    parts = [f"# {r['id']} {r['title']}", "## 用户原话", r["text"], "## 确认的需求", "\n".join(f"- {c}" for c in r["clear"])]
    if r["unclear"]:
        parts += ["## 用户的决定", "\n".join(f"- {u['point']}：{u['question']} → {u['answer']}" for u in r["unclear"])]
    if r["grants"]:
        parts += ["## 用户已授权", "\n".join(f"- {g['what']}（{g['why']}）" for g in r["grants"])]
    return "\n\n".join(parts) + "\n"
