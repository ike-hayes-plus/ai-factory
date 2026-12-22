"""需求（规格 5.1、5.7）：理解用户的原话，分两类，写验收场景，挑漏；用户确认后才放行，没开工的可以撤回重新确认。"""
import re
import tomllib
from pathlib import Path
from types import SimpleNamespace

import config
import gate
import git
import questions
import records
import session
import store
from stages import design


def submit(project: Path, text: str, redo: str = "") -> str:
    """提一条需求。redo 是它返工的已交付需求（交付了不符合预期、回头再改的），报表里按它数返工。"""
    if redo and (store.load(project, "requirements", redo) or {}).get("state") != "delivered":
        raise ValueError(f"{redo} 不是已交付的需求")
    _no_secret(text)
    return store.create(project, "requirements", "R", {"text": text.strip(), "state": "new", "redo": redo})


def _no_secret(*texts: str) -> None:
    """用户写的话会存进状态文件、提交进需求文档、交给每个会话：里面有密钥的不收。"""
    if any(gate.SECRET.search(t.encode()) for t in texts):
        raise ValueError("里面有像密钥的内容，会被写进需求文档提交进仓库：去掉再提，密钥放进环境变量或密钥文件")


def _ask(job, skill: str, prompt: str, check, advise=None) -> dict:
    data, _, why = session.ask(
        job.project, prompt, check=check, advise=advise, skill=skill, models=job.cfg["models"], tools=session.READ_ONLY, limit=records.limit(job.project, skill),
        env={"FACTORY_PROJECT": str(job.project), "FACTORY_REQUIREMENT": job.target},
        log=store.state(job.project) / "logs" / f"{job.target}-{skill}-{job.id}.log", beat=lambda doing, **more: job.beat(f"{records.STEPS[skill]} {doing}", **more),
        record=lambda ok, use: records.add(job.project, step=skill, requirement=job.target, ok=ok, **use))
    if data is None:
        raise questions.Stuck(f"{job.target} 的需求没分析出来：{why}")
    return data


def _points(items) -> bool:
    return isinstance(items, list) and all(isinstance(i, dict) and all(i.get(k) for k in ("point", "question", "recommend", "reason")) for i in items)


def run(job) -> None:
    """分析一个需求，放进待确认池。"""
    r, modules = store.load(job.project, "requirements", job.target), job.cfg["modules"]
    earlier = {x["id"] for x in store.every(job.project, "requirements") if store.order(x["id"]) < store.order(r["id"])}
    # 用的别的项目（[[uses]]）还没交付的需求：这边要用它将来装出的构件的，写成“项目名:R-001”，那边交付了才设计
    elsewhere = {f"{u['name']}:{x['id']}": x.get("title", "") for u in config.used(job.project, job.cfg)
                 for x in store.every(u["path"], "requirements") if x["state"] not in ("delivered", "withdrawn")}

    def flaws(d: dict) -> list[str]:
        strings = lambda v: isinstance(v, list) and all(isinstance(s, str) and s.strip() for s in v)
        return [why for bad, why in (
            (not d.get("title"), "缺 title"),
            (not strings(d.get("clear")) or not _points(d.get("unclear")), "clear 是字符串列表；unclear 每项要有 point、question、recommend、reason"),
            (not d.get("clear") and not d.get("unclear"), "clear 和 unclear 不能都空"),
            (not strings(d.get("scenarios")) or not d.get("scenarios"), "scenarios 至少一条"),
            (not isinstance(d.get("grants"), list) or not all(isinstance(g, dict) and g.get("what") and g.get("why") and strings(g.get("paths", [])) for g in d["grants"]),
             "grants 每项要有 what 和 why，paths 是路径的列表；没有就给空列表"),
            (not d.get("modules") and not d.get("new_modules") or not set(d.get("modules") or []) <= set(modules),
             f"modules 只能从这些里选（要新建模块的写进 new_modules），至少一个：{'、'.join(modules)}"),
            (bool(_new_modules(job, d.get("new_modules") or "")), _new_modules(job, d.get("new_modules") or "")),
            (not strings(d.get("depends", [])) or not set(d.get("depends", [])) <= earlier | set(elsewhere),
             f"depends 只能从比它早提的需求、用的别的项目还没交付的需求里选：{'、'.join(sorted(earlier) + sorted(elsewhere)) or '现在没有'}"),
        ) if bad] or (design.ticket_flaws(here, d["ticket"], "ticket", job.target) + uncovered(d) if small(d) else [])

    def small(d: dict) -> bool:
        """一张工单就做完的小需求：需求职责给了工单，并且没有要问的、要授权的、要等的，不是返工，代码只动一个模块，不碰业务规则。"""
        t, m = d.get("ticket"), set(d.get("modules") or [])
        if not isinstance(t, dict) or d["unclear"] or d["grants"] or d.get("new_modules") or d.get("depends") or r.get("redo") or len(m) != 1:
            return False
        listed = lambda k: [str(v) for v in t[k]] if isinstance(t.get(k), list) else []
        where = {p: config.owner(job.cfg, p.rstrip("/")) for p in listed("allowed_paths")}
        coded = {n for p, n in where.items() if not config.TEST_FILE.search(p) and not p.lower().endswith(config.DOCS)}
        said = " ".join([r["text"], *d["clear"], *d["scenarios"], str(t.get("title")), *listed("acceptance")])
        return (coded <= m and not any(modules[n]["business"] for n in m | set(where.values()) - {None})
                and not questions.SERIOUS.search(re.sub(r"不(改|动|碰|影响|涉及|改变)[^，。；;\n]*", "", said)))       # 说“不改对外接口”的，不算碰了它

    def uncovered(d: dict) -> list[str]:
        known = {f"C{n}" for n in range(1, len(d["clear"]) + 1)}
        said = {str(c) for c in d["ticket"]["covers"]} if isinstance(d["ticket"].get("covers"), list) else set()
        return [] if said == known else [f"ticket 的 covers 要写全 clear 的每一条（{'、'.join(sorted(known))}）；这一张做不完的，不写 ticket"]

    here = SimpleNamespace(project=job.project, wt=job.project, cfg=job.cfg)       # 需求会话没有工作间，看的是项目目录
    others = [f"- {x['id']} {x.get('title', '')}" for x in store.every(job.project, "requirements") if store.order(x["id"]) < store.order(r["id"]) and x["state"] != "delivered"]
    found = _ask(job, "requirement", "\n\n".join(p for p in [
        f"用户提的需求（{r['id']}）：\n{r['text']}",
        f"这是回头改已交付的 {r['redo']}（factory/requirements/{r['redo']}.md）：先弄清上次为什么没做对。" if r.get("redo") else "",
        config.overview(job.cfg),
        "受保护的路径（要改到的必须列进 grants 并写明 paths，没列的后面不许改）：" + "、".join(job.cfg["protected"]) if job.cfg["protected"] else "",
        "比它早提、还没交付的需求：\n" + "\n".join(others) if others else "",
        "用的别的项目还没交付的需求（要用它们将来装出的构件的，写进 depends）：\n" + "\n".join(f"- {k} {t}" for k, t in elsewhere.items()) if elsewhere else "",
        questions.told(job.project), questions.decided(r),
        f"开发职责（ticket 的 role 从这里选）：{'、'.join(sorted(session.roles(job.project)))}"] if p), flaws,
        advise=lambda d: design.missed(here, [d["ticket"]]) if small(d) else "")
    unclear = [{**u, "by": "requirement"} for u in found["unclear"]]
    # 小需求不单独开挑漏和设计：多开两个会话花的时间比写代码还长，漏没漏由评审对照用户原话查（review._gaps，规格 5.1）
    missed = {"missed": []} if small(found) else _ask(job, "critic", "\n\n".join([
        f"用户提的需求：\n{r['text']}",
        "需求职责的理解：\n无歧义：\n" + "\n".join(f"- {c}" for c in found["clear"]) + "\n有歧义、已经要问用户的：\n"
        + "\n".join(f"- {u['point']}：{u['question']}" for u in unclear),
        "验收场景（查它有没有覆盖需求的每一条；没覆盖到的写成新的场景补上）：\n" + "\n".join(f"- {x}" for x in found["scenarios"]),
        "已列出的授权：\n" + "\n".join(f"- {g['what']}" for g in found["grants"]), questions.told(job.project)]),
        lambda d: [why for bad, why in ((not _points(d.get("missed")), "missed 每项要有 point、question、recommend、reason，没有就给空列表"),
                                        (not isinstance(d.get("scenarios", []), list) or not all(isinstance(s, str) and s.strip() for s in d.get("scenarios", [])),
                                         "scenarios 是要补的验收场景，字符串列表，没有就给空列表")) if bad])
    unclear += [{**m, "by": "critic"} for m in missed["missed"]]
    found["scenarios"] += missed.get("scenarios", [])
    store.write_text(store.state(job.project) / "scenarios" / f"{r['id']}.md", "\n".join(f"- {s}" for s in found["scenarios"]) + "\n")
    added = found.get("new_modules") or ""
    names = sorted(tomllib.loads(added).get("modules", {})) if added else []
    clear = found["clear"] + ([f"新加模块 {'、'.join(names)}（确认这个需求就是同意工厂把它们写进 factory.toml）：\n{added}"] if names else [])
    store.change(job.project, "requirements", r["id"], {
        "state": "pending", "title": found["title"], "clear": clear, "unclear": unclear, "grants": found["grants"],
        "modules": found["modules"] + names, "ticket": found["ticket"] if small(found) else None, "depends": found.get("depends", []), "new_modules": added,
        "repair": bool(r.get("repair") or found.get("repair")), "mends": r.get("mends") or (found["modules"] if found.get("repair") else [])})


def _new_modules(job, text: str) -> str:
    """需求要新建的模块（new_modules）：只能是新的 [modules.名字] 段，接在主分支的 factory.toml 后面要读得通。返回问题，没有是空串。"""
    if not text:
        return ""
    if not isinstance(text, str):
        return "new_modules 是一段 TOML 文本"
    try:
        raw = tomllib.loads(text)
    except tomllib.TOMLDecodeError as e:
        return f"new_modules 写得不对：{e}"
    if set(raw) != {"modules"} or set(raw["modules"]) & set(job.cfg["modules"]):
        return "new_modules 只能写新的 [modules.名字] 段，不能改已有的模块和别的配置"
    code, base = git.sh(job.project, "show", f"{job.cfg['main']}:factory.toml")
    try:
        config.parse(base + "\n" + text)
    except ValueError as e:
        return f"new_modules 接在 factory.toml 后面读不通：{e}"
    return ""


def mending(project: Path, closed: bool = False) -> dict[str, str]:
    """主分支上哪些模块有还没修完的修复需求（closed：最近一条被用户撤回了的）：模块 → 需求。"""
    latest = {m: r for r in store.every(project, "requirements") if r.get("repair") for m in r.get("mends") or []}
    live = {m: r for r in store.every(project, "requirements") if r.get("repair") and r["state"] not in ("delivered", "withdrawn") for m in r.get("mends") or []}
    return {m: r["id"] for m, r in latest.items() if r["state"] == "withdrawn" and m not in live} if closed else {m: r["id"] for m, r in live.items()}


def mend(project: Path, modules, text: str, again: bool = False) -> None:
    """替用户提一条需求，把主分支上这些没过的模块修好；已经有人在修的、用户撤回过的不重复提（again：撤回过的也再提，每日检查用）。"""
    if left := sorted(set(modules) - set(mending(project)) - (set() if again else set(mending(project, closed=True)))):
        text = gate.SECRET.sub(b"***", text.encode()).decode(errors="replace")       # 报错里带出来的密钥不能写进需求
        rid = submit(project, f"主分支上的检查没过，把没过的全部修好：模块 {'、'.join(left)}。{text}")
        store.change(project, "requirements", rid, {"repair": True, "mends": left})


ANSWERED = "\n用户确认时的回答，和上面的场景对不上的以它为准：\n"


def confirm(project: Path, rid: str, answers: list[str], always=()) -> None:
    """用户确认：有歧义的每一条都要有回答（照推荐的就填推荐的内容），授权一并确认。确认后才进自动化。
    always 是第几条回答以后都照此办。"""
    r = store.load(project, "requirements", rid)
    if r["state"] != "pending":
        raise ValueError(f"{rid} 不在待确认")
    if len(answers) != len(r["unclear"]) or not all(a.strip() for a in answers):
        raise ValueError("有歧义的每一条都要回答")
    _no_secret(*answers)
    if answers:     # 场景是用户回答之前写的：评审要按用户的回答核对
        f = store.state(project) / "scenarios" / f"{rid}.md"
        before = f.read_text(encoding="utf-8").split(ANSWERED)[0] if f.is_file() else ""
        store.write_text(f, before + ANSWERED + "".join(f"- {u['point']}：{u['question']} → {a.strip()}\n" for u, a in zip(r["unclear"], answers)))
    for n in always:
        questions.keep(project, f"{r['unclear'][n]['point']}：{r['unclear'][n]['question']} → {answers[n].strip()}")
    store.change(project, "requirements", rid, {"state": "confirmed", "confirmed": store.now(),
                                                "unclear": [{**u, "answer": a.strip()} for u, a in zip(r["unclear"], answers)]})


def _untouched(project: Path, r: dict) -> tuple[list[dict], str]:
    """这个需求出的、还在的批次，和它不能撤回的原因（能撤回是空串）。"""
    batches = [b for b in store.every(project, "batches") if b["state"] != "withdrawn"]
    mine = [b for b in batches if b.get("requirement") == r["id"]]
    if r["state"] not in ("pending", "confirmed", "running"):
        return mine, "只有待确认的，和已确认、还没开工的需求能撤回"
    if r["state"] == "pending" and any(r["id"] in x.get("depends", []) and x["state"] != "withdrawn" for x in store.every(project, "requirements")):
        return mine, "别的需求依赖它，撤不了"
    if any(j["state"] in ("queued", "running") and j["target"] in {r["id"], *(b["id"] for b in mine)} for j in store.every(project, "jobs")):
        return mine, "工厂正在给它派活，过一会儿再试"
    if any(b["state"] not in ("waiting", "ready") or any(t["status"] != "todo" for t in b["tickets"]) for b in mine):
        return mine, "已经有批次开工了。要改就重新提一条需求说明改什么"
    ids = {b["id"] for b in mine}
    if any(ids & set(b.get("depends", [])) for b in batches if b["id"] not in ids):
        return mine, "别的需求的批次排在它后面，撤不了"
    return mine, ""


def can_withdraw(project: Path, r: dict) -> bool:
    return not _untouched(project, r)[1]


def withdraw(project: Path, rid: str) -> None:
    """撤回一个还没开工的需求：回到待确认池，它的批次撤掉，改了回答再确认会重新设计。本来就在待确认池里的就是不做了。"""
    r = store.load(project, "requirements", rid)
    mine, why = _untouched(project, r)
    if why:
        raise ValueError(why)
    if r["state"] == "pending":
        store.change(project, "requirements", rid, {"state": "withdrawn"})
        return
    for b in mine:
        store.change(project, "batches", b["id"], {"state": "withdrawn", "note": "需求撤回了"})
    design.unreserve(project, rid)      # 它的设计占着、要改的别的需求的批次放开
    store.change(project, "requirements", rid, {"state": "pending", "plan": None, "design_session": "", "note": ""})


def points(r: dict) -> dict[str, str]:
    """用户确认过的每一条：编号 → 内容。设计的工单按编号写明做的是哪几条。"""
    return {f"C{n}": c for n, c in enumerate(r["clear"], 1)} | {f"D{n}": f"{u['point']}：{u['question']} → {u['answer']}" for n, u in enumerate(r["unclear"], 1)}


def document(r: dict) -> str:
    """需求文档：确认过的内容。验收场景不在里面。"""
    listed = lambda kind: "\n".join(f"- 〔{k}〕{v}" for k, v in points(r).items() if k.startswith(kind))
    parts = [f"# {r['id']} {r['title']}", "## 用户原话", r["text"], "## 确认的需求", listed("C")]
    if r["unclear"]:
        parts += ["## 用户的决定", listed("D")]
    if r["grants"]:
        parts += ["## 用户已授权", "\n".join(f"- {g['what']}（{g['why']}）" + (f"：{'、'.join(g['paths'])}" if g.get("paths") else "") for g in r["grants"])]
    return "\n\n".join(parts) + "\n"
