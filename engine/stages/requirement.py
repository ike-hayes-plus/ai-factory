"""需求（规格 5.1、5.7）：理解用户的原话，分两类，写验收场景，挑漏；用户确认后才放行，没开工的可以撤回重新确认。"""
import re
import time
import tomllib
from pathlib import Path
from types import SimpleNamespace

import build
import channels
import config
import decisions
import gate
import git
import questions
import records
import session
import store
import watchdog
from stages import design


def submit(project: Path, text: str, redo: str = "", mistake: bool = False, **more) -> str:
    """提一条需求。redo 是它返工的已交付需求（交付了不符合预期、回头再改的），报表里按它数返工。mistake 是用户在指出工厂做错了的地方。"""
    if redo and (store.load(project, "requirements", redo) or {}).get("state") != "delivered":
        raise ValueError(f"{redo} 不是已交付的需求")
    no_secret(text)
    return store.create(project, "requirements", "R", {"text": text.strip(), "state": "new", "redo": redo, "mistake": mistake, **more})


def no_secret(*texts: str) -> None:
    """用户写的话会存进状态文件、提交进需求文档、交给每个会话：里面有密钥的不收。"""
    if any(gate.SECRET.search(t.encode()) for t in texts):
        raise ValueError("里面有像密钥的内容，会被写进需求文档提交进仓库：去掉再提，密钥放进环境变量或密钥文件")


def masked(text: str) -> str:
    """替用户提的需求里，报错带出来的密钥遮掉。"""
    return gate.SECRET.sub(b"***", text.encode()).decode(errors="replace")


def _ask(job, skill: str, prompt: str, check, advise=None, amend=None) -> dict:
    data, _, why = session.ask(
        job.project, prompt, check=check, advise=advise, amend=amend, skill=skill, models=job.cfg["models"], tools=session.READ_ONLY, limit=records.limit(job.project, skill),
        env={"FACTORY_PROJECT": str(job.project), "FACTORY_REQUIREMENT": job.target},
        log=store.state(job.project) / "logs" / f"{job.target}-{skill}-{job.id}.log", beat=lambda doing, **more: job.beat(f"{records.STEPS[skill]} {doing}", **more),
        record=lambda ok, use: records.add(job.project, step=skill, requirement=job.target, ok=ok, **use))
    if data is None:
        raise questions.Stuck(f"{job.target} 的需求没分析出来：{why}")
    return data


def _points(items) -> bool:
    return isinstance(items, list) and all(isinstance(i, dict) and all(i.get(k) for k in ("point", "question", "recommend", "reason")) for i in items)


def _tools(items) -> bool:
    return isinstance(items, list) and all(isinstance(t, dict) and re.fullmatch(r"[A-Za-z0-9][\w.+-]*", str(t.get("name") or ""), re.A) and t.get("why") for t in items)


TOOLS = "tools 每项要有 name（命令名，比如 docker）和 why（哪一步用、要什么版本），没有就给空列表"


def _install(job, items: list[dict]) -> list[dict]:
    """要用、这台电脑上还没有的工具，和要授权的一起给用户看：做到一半才发现没有，整批停下等人装。"""
    need = {t["name"]: t["why"] for t in items}
    return [{"what": f"这台电脑上没有 {n}，要你先装好（或同意怎么装）", "why": need[n]} for n in build.lacking(job.project, list(need))]


def _grants(items) -> bool:
    return isinstance(items, list) and all(isinstance(g, dict) and g.get("what") and g.get("why") and isinstance(g.get("paths", []), list)
                                           and all(isinstance(p, str) and p.strip() for p in g.get("paths", [])) for g in items)


NAME = re.compile(r"[A-Za-z][A-Za-z0-9]*(?:_[A-Za-z0-9]+)*")       # 表名、字段名、类名、常量名
SAME = 15       # 提到了却没列授权的受保护文件，一次最多提醒几份


def unlisted(project: Path, cfg: dict, d: dict) -> dict[str, list[str]]:
    """受保护的文件里，提到了这条需求说的表、字段、类，却没列进授权的：文件 → 提到的名字。
    文档互相登记名字，定了一处，别处就得跟着改；确认时没列出来，做到一半就得回来再问一次。"""
    said = " ".join([*d["clear"], *(f"{u['point']} {u['question']} {u['recommend']}" for u in d["unclear"])])
    names = {w for w in NAME.findall(said) if len(w) > 5 and ("_" in w or re.search(r"[a-z][A-Z]", w))}
    if not names or not cfg["protected"]:
        return {}
    code, out = git.sh(project, "grep", "-owFI", *(x for n in sorted(names) for x in ("-e", n)), cfg["main"], "--", *cfg["protected"])
    where: dict[str, set[str]] = {}
    for line in out.splitlines() if code == 0 else []:
        _, f, name = line.split(":", 2)
        where.setdefault(name, set()).add(f)
    granted = [p.rstrip("/") for g in d["grants"] for p in g.get("paths") or []]
    found: dict[str, list[str]] = {}
    for name in sorted(where, key=lambda n: (len(where[n]), n)):        # 越少见的名字越说明问题，排前面
        for f in where[name]:
            if not git.within(f, granted):
                found.setdefault(f, []).append(name)
    first = sorted(found, key=lambda f: (-sum(1 / len(where[n]) for n in found[f]), f))
    return {f: found[f] for f in first[:SAME]}


def _also(files: dict[str, list[str]]) -> str:
    return ("下面这些受保护的文件提到了这条需求说的名字，却没列进 grants。用户只确认这一次，之后没列的不许改，再问就是打扰他。"
            "逐份打开看：按推荐定下来以后，里面的表名、字段、数字、登记行会不会跟着变；会变的补进授权，写明改哪一节、改成什么；只是提到、不用改的不补：\n"
            + "\n".join(f"- {f}（{'、'.join(names[:6])}）" for f, names in files.items())
            + '\n\n不重写整份结论，JSON 里用 also 给出要补的授权（没有就给空列表）：\n{"also": [{"what": "", "why": "", "paths": [""]}]}')


def _amended(data: dict, reply: dict) -> dict | None:
    """提醒之后只交了改动的，并进原来的结论；给的是整份的直接用它。"""
    more = reply.pop("also", None)
    whole = design.amended(lambda d: [d["ticket"]])(data, reply) if "fix" in reply or more is None else data
    return {**whole, "grants": whole["grants"] + more} if whole and isinstance(more, list) else whole


def _trail(project: Path, r: dict) -> str:
    """用户指出错时给会话追查用的经过：说到的（没说到就是最近交付的）需求当时的场景、批次、工单和评审。状态目录会话自己读不到。"""
    said = set(re.findall(r"\b[RB]-\d+\b", r["text"])) | {r.get("redo")}
    batches = [b for b in store.every(project, "batches") if b["state"] != "withdrawn"]
    known = [x for x in store.every(project, "requirements") if x["id"] != r["id"]]
    named = [x for x in known if x["id"] in said or any(b["id"] in said and b.get("requirement") == x["id"] for b in batches)]
    out = []
    for x in named:
        scenarios = store.state(project) / "scenarios" / f"{x['id']}.md"
        out.append(f"### {x['id']} {x.get('title', '')}\n用户原话：{x['text']}\n验收场景：\n" + (scenarios.read_text(encoding="utf-8") if scenarios.is_file() else "没有留下"))
        for b in (b for b in batches if b.get("requirement") == x["id"]):
            out.append(f"批次 {b['id']}（提交标题以工单号开头，`git log` 查得到）：\n" + "\n".join(f"- {t['id']} {t.get('title', '')}；验收：{'；'.join(t.get('acceptance') or [])}" for t in b["tickets"])
                       + "".join(f"\n- 评审的建议：{s}" for s in (b.get("review") or {}).get("suggestions") or []))
    recent = [f"- {x['id']} {x.get('title', '')}" for x in known if x["state"] == "delivered"][-10:]
    return gate.clip("\n\n".join(out)) if out else "最近交付的需求：\n" + "\n".join(recent) if recent else "还没有交付过需求"


def _lesson_flaws(d: dict, r: dict, before: set[str]) -> list[str]:
    """用户指出的错追查得合不合格。返工也算指出了错；用户只是改了主意的，lesson 给 null。"""
    x = d.get("lesson")
    if x is None:
        return ["缺 lesson：用户在指出工厂做错了，要追查为什么没拦住"] if r.get("mistake") else []
    if not isinstance(x, dict) or not all(isinstance(x.get(k), str) and x[k].strip() for k in ("why", "text")) or not isinstance(x.get("factory", ""), str):
        return ["lesson 要有 why、text，factory 是字符串"]
    return [why for bad, why in (
        (bool(gate.SECRET.search(x["text"].encode())), "lesson 的 text 会提交进仓库，里面不能有密钥"),
        (len(x["text"]) > decisions.LESSON_LONG, f"lesson 的 text 每个会话都要带，不超过 {decisions.LESSON_LONG} 字"),
        (not isinstance(x.get("roles"), list) or not x["roles"] or not set(map(str, x["roles"])) <= set(session.READERS), f"lesson 的 roles 从这些里选，至少一个：{'、'.join(session.READERS)}"),
        (not isinstance(x.get("rooted"), bool), "lesson 的 rooted 是 true 或 false"),
        (x.get("rooted") is True and not d.get("clear"), "rooted 写了 true，clear 里要有加检查或测试的那一条"),
        (bool(x.get("same_as")) and x["same_as"] not in before, f"same_as 只能是以前指出过的错：{'、'.join(sorted(before)) or '现在没有'}"),
        (bool(x.get("same_as")) and not x.get("rooted") and not x.get("factory", "").strip(), "同样的错又被指出，只加提醒已经证明没用：加一道会自动拦住它的检查或测试（rooted），原因在工厂本身的写进 factory"),
    ) if bad]


def run(job) -> None:
    """分析一个需求，放进待确认池。用户指出错的，追查出的提醒比对过就生效；没有要改的，到此为止。"""
    r, modules = store.load(job.project, "requirements", job.target), job.cfg["modules"]
    wrong, before = bool(r.get("mistake") or r.get("redo")), {x["id"]: x["lesson"]["text"] for x in store.every(job.project, "requirements") if x.get("lesson") and x["id"] != r["id"]}
    before |= {e["id"]: e["text"] for e in decisions.lessons(job.project, queued=True) if e["id"] != r["id"]}
    # 撤回了的不会再交付，依赖它就永远开不了工
    before_it = [x for x in store.every(job.project, "requirements") if store.order(x["id"]) < store.order(r["id"]) and x["state"] != "withdrawn"]
    earlier = {x["id"] for x in before_it}
    # 用的别的项目（[[uses]]）还没交付的需求：这边要用它将来装出的构件的，写成“项目名:R-001”，那边交付了才设计
    elsewhere = {f"{u['name']}:{x['id']}": x.get("title", "") for u in config.used(job.project, job.cfg)
                 for x in store.every(u["path"], "requirements") if x["state"] not in ("delivered", "withdrawn")}

    def flaws(d: dict) -> list[str]:
        strings = lambda v: isinstance(v, list) and all(isinstance(s, str) and s.strip() for s in v)
        learned = _lesson_flaws(d, r, set(before)) if wrong else []
        if nothing(d):
            return learned
        return learned + [why for bad, why in (
            (not d.get("title"), "缺 title"),
            (not strings(d.get("clear")) or not _points(d.get("unclear")), "clear 是字符串列表；unclear 每项要有 point、question、recommend、reason"),
            (not d.get("clear") and not d.get("unclear"), "clear 和 unclear 不能都空"),
            (not strings(d.get("scenarios")) or not d.get("scenarios"), "scenarios 至少一条"),
            (not _grants(d.get("grants")),
             "grants 每项要有 what 和 why，paths 是路径的列表；没有就给空列表"),
            (not _tools(d.get("tools", [])), TOOLS),
            (not d.get("modules") and not d.get("new_modules") or not set(d.get("modules") or []) <= set(modules),
             f"modules 只能从这些里选（要新建模块的写进 new_modules），至少一个：{'、'.join(modules)}"),
            (bool(_new_modules(job, d.get("new_modules") or "")), _new_modules(job, d.get("new_modules") or "")),
            (not strings(d.get("depends", [])) or not set(d.get("depends", [])) <= earlier | set(elsewhere),
             f"depends 只能从比它早提的需求、用的别的项目还没交付的需求里选：{'、'.join(sorted(earlier) + sorted(elsewhere)) or '现在没有'}"),
        ) if bad] or (design.ticket_flaws(here, d["ticket"], "ticket", job.target) + uncovered(d) if small(d) else [])

    def nothing(d: dict) -> bool:
        """用户指出的错，项目里没有要改的，留下提醒就够了。"""
        return bool(r.get("mistake")) and not any(d.get(k) for k in ("clear", "unclear", "scenarios", "grants", "modules", "new_modules"))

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

    def tips(d: dict) -> str:
        if nothing(d):
            return ""
        files = unlisted(job.project, job.cfg, d)
        tip = design.missed(here, [d["ticket"]]) if small(d) else ""
        return "\n\n".join(t for t in (tip and tip + design.only_changes([d["ticket"]]), files and _also(files), tip and files and "两样都有的，放在同一个 JSON 里。") if t)

    here = SimpleNamespace(project=job.project, wt=job.project, cfg=job.cfg)       # 需求会话没有工作间，看的是项目目录
    others = [f"- {x['id']} {x.get('title', '')}" for x in before_it if x["state"] != "delivered"]
    found = _ask(job, "requirement", "\n\n".join(p for p in [
        f"用户提的需求（{r['id']}）：\n{r['text']}",
        f"这是回头改已交付的 {r['redo']}（factory/requirements/{r['redo']}.md）：先弄清上次为什么没做对。" if r.get("redo") else "",
        "用户在指出工厂做错了的地方：按技能里“用户指出的错”一节追查，给出 lesson。" if r.get("mistake") else "这是返工：按技能里“用户指出的错”一节追查，给出 lesson；用户只是改了主意的给 null。" if wrong else "",
        "当时的经过：\n" + _trail(job.project, r) if wrong else "",
        "以前指出过的错（又犯了的写进 same_as）：\n" + "\n".join(f"- {k} {t}" for k, t in before.items()) if wrong and before else "",
        config.overview(job.cfg),
        "受保护的路径（要改到的必须列进 grants 并写明 paths，没列的后面不许改）：" + "、".join(job.cfg["protected"]) if job.cfg["protected"] else "",
        "比它早提、还没交付的需求：\n" + "\n".join(others) if others else "",
        "用的别的项目还没交付的需求（要用它们将来装出的构件的，写进 depends）：\n" + "\n".join(f"- {k} {t}" for k, t in elsewhere.items()) if elsewhere else "",
        decisions.told(job.project), questions.decided(r),
        f"开发职责（ticket 的 role 从这里选）：{'、'.join(sorted(session.roles(job.project)))}"] if p), flaws,
        advise=tips, amend=_amended)
    if wrong and found.get("lesson"):
        store.change(job.project, "requirements", r["id"], {"lesson": found["lesson"]})
        decisions.queue(job.project, {"add": {"kind": "lesson", "id": r["id"], **{k: found["lesson"].get(k) for k in ("text", "roles", "rooted", "same_as")}}})
    if nothing(found):
        store.change(job.project, "requirements", r["id"], {"state": "delivered", "title": found.get("title") or r["text"][:40], "delivered": store.now(), "note": "已记成提醒，项目里没有要改的"})
        return
    unclear = [{**u, "by": "requirement"} for u in found["unclear"]]
    # 小需求不单独开挑漏和设计：多开两个会话花的时间比写代码还长，漏没漏由评审对照用户原话查（review._gaps，规格 5.1）
    missed = {"missed": []} if small(found) else _ask(job, "critic", "\n\n".join([
        f"用户提的需求：\n{r['text']}",
        "需求职责的理解：\n无歧义：\n" + "\n".join(f"- {c}" for c in found["clear"]) + "\n有歧义、已经要问用户的：\n"
        + "\n".join(f"- {u['point']}：{u['question']}" for u in unclear),
        "验收场景（逐条查写得对不对，写错的列进 wrong；再查有没有覆盖需求的每一条，没覆盖到的写成新的场景补上）：\n" + "\n".join(f"- {x}" for x in found["scenarios"]),
        "已列出的授权：\n" + ("\n".join(f"- {g['what']}" + (f"：{'、'.join(g['paths'])}" if g.get("paths") else "") for g in found["grants"]) or "没有"),
        "受保护的路径（没列进授权的，确认以后不许改）：" + "、".join(job.cfg["protected"]) if job.cfg["protected"] else "", decisions.told(job.project)]),
        lambda d: [why for bad, why in ((not _points(d.get("missed")), "missed 每项要有 point、question、recommend、reason，没有就给空列表"),
                                        (not isinstance(d.get("scenarios", []), list) or not all(isinstance(s, str) and s.strip() for s in d.get("scenarios", [])),
                                         "scenarios 是要补的验收场景，字符串列表，没有就给空列表"),
                                        (not _wrong(d.get("wrong", []), found["scenarios"]), "wrong 每项要有 scenario（照抄已有的那一条，一字不差）、should（改成什么，整条不该有就给空字符串）和 why（和哪一条需求、文档或代码矛盾），没有就给空列表"),
                                        (not _grants(d.get("grants", [])), "grants 是漏列的授权，每项要有 what 和 why，paths 是路径的列表，没有就给空列表"),
                                        (not _tools(d.get("tools", [])), TOOLS)) if bad])
    unclear += [{**m, "by": "critic"} for m in missed["missed"]]
    fixed = {w["scenario"]: w["should"].strip() for w in missed.get("wrong", [])}
    found["scenarios"] = [t for t in (fixed.get(x, x) for x in found["scenarios"]) if t] + missed.get("scenarios", [])
    found["grants"] += missed.get("grants", []) + _install(job, [*found.get("tools", []), *missed.get("tools", [])])
    found["grants"] += _indexed(job, found["grants"])
    store.write_text(store.state(job.project) / "scenarios" / f"{r['id']}.md", "\n".join(f"- {s}" for s in found["scenarios"]) + "\n")
    added = found.get("new_modules") or ""
    names = sorted(tomllib.loads(added).get("modules", {})) if added else []
    clear = found["clear"] + ([f"新加模块 {'、'.join(names)}（确认这个需求就是同意工厂把它们写进 factory.toml）：\n{added}"] if names else [])
    store.change(job.project, "requirements", r["id"], {
        "state": "pending", "title": found["title"], "clear": clear, "unclear": unclear, "grants": found["grants"],
        "modules": found["modules"] + names, "ticket": found["ticket"] if small(found) else None, "depends": found.get("depends", []), "new_modules": added,
        "repair": bool(r.get("repair") or found.get("repair")), "mends": r.get("mends") or (found["modules"] if found.get("repair") else [])})


def _wrong(rows, scenarios: list[str]) -> bool:
    """挑漏指出的写错的验收场景：说得出是哪一条、改成什么、为什么。"""
    return isinstance(rows, list) and all(isinstance(w, dict) and w.get("scenario") in scenarios and isinstance(w.get("should"), str)
                                          and isinstance(w.get("why"), str) and w["why"].strip() for w in rows)


def _indexed(job, grants: list[dict]) -> list[dict]:
    """要新增受保护的文档，索引也得加一行：没列就补上，和需求一起给用户确认，不等做到一半再停下来要。"""
    index, paths = job.cfg.get("docs_index"), [p for g in grants for p in g.get("paths") or []]
    under = lambda f, p: f == p or p.endswith("/") and f.startswith(p)
    if not index or not any(under(index, p) for p in job.cfg["protected"]) or any(under(index, p) for p in paths):
        return []
    new = [p for p in paths if p.endswith(".md") and p.startswith(index.rpartition("/")[0] + "/") and not (job.project / p).exists()]
    return [{"what": f"文档索引 {index} 给新增的 {'、'.join(new)} 加上对应的行", "why": "新增文档要登记进索引", "paths": [index]}] if new else []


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


def fixing(project: Path) -> frozenset[str]:
    """主分支上哪些模块正在修：修复需求用户确认过了，还没做完。还等着确认的（含撤回到待确认的）不算，没人在动它。"""
    rows = {m: store.load(project, "requirements", rid) or {} for m, rid in mending(project).items()}
    return frozenset(m for m, r in rows.items() if r.get("confirmed") and r["state"] != "pending")


def mend(project: Path, modules, text: str, again: bool = False) -> None:
    """替用户提一条需求，把主分支上这些没过的模块修好；已经有人在修的、用户撤回过的不重复提（again：撤回过的也再提，每日检查用）。"""
    if left := sorted(set(modules) - set(mending(project)) - (set() if again else set(mending(project, closed=True)))):
        submit(project, f"主分支上的检查没过，把没过的全部修好：模块 {'、'.join(left)}。{masked(text)}", repair=True, mends=left)


ANSWERED = "\n用户确认时的回答，和上面的场景对不上的以它为准：\n"


def confirm(project: Path, rid: str, answers: list[str], always=()) -> None:
    """用户确认：有歧义的每一条都要有回答（照推荐的就填推荐的内容），授权一并确认。确认后才进自动化。
    always 是第几条回答以后都照此办。"""
    r = store.load(project, "requirements", rid)
    if r["state"] != "pending":
        raise ValueError(f"{rid} 不在待确认")
    if len(answers) != len(r["unclear"]) or not all(a.strip() for a in answers):
        raise ValueError("有歧义的每一条都要回答")
    no_secret(*answers)
    if answers:     # 场景是用户回答之前写的：评审要按用户的回答核对
        f = store.state(project) / "scenarios" / f"{rid}.md"
        before = f.read_text(encoding="utf-8").split(ANSWERED)[0] if f.is_file() else ""
        store.write_text(f, before + ANSWERED + "".join(f"- {u['point']}：{u['question']} → {a.strip()}\n" for u, a in zip(r["unclear"], answers)))
    for n in always:
        decisions.keep(project, f"{r['unclear'][n]['point']}：{r['unclear'][n]['question']} → {answers[n].strip()}")
    store.change(project, "requirements", rid, {"state": "confirmed", "confirmed": store.now(),
                                                "unclear": [{**u, "answer": a.strip()} for u, a in zip(r["unclear"], answers)]})


def _dropping(r: dict) -> bool:
    """撤回它是不是就不做了：没经用户确认过的（分析中的、待确认的）是，确认过的回到待确认。"""
    return r["state"] in ("new", "analyzing", "pending") or r["state"] == "held" and r.get("resume_as") == "new"


def _untouched(project: Path, r: dict) -> tuple[list[dict], str]:
    """这个需求出的、还在的批次，和它不能撤回的原因（能撤回是空串）。正在分析、设计的能撤：withdraw 会先把会话停掉。"""
    batches = [b for b in store.every(project, "batches") if b["state"] != "withdrawn"]
    mine = [b for b in batches if b.get("requirement") == r["id"]]
    if r["state"] not in ("new", "analyzing", "pending", "confirmed", "designing", "held", "running"):
        return mine, "已经做完、在做整体检查，或已经撤回的需求撤不了"
    if _dropping(r) and any(r["id"] in x.get("depends", []) and x["state"] != "withdrawn" for x in store.every(project, "requirements")):
        return mine, "别的需求依赖它，撤不了"
    if any(b["state"] not in ("waiting", "ready", "building") or any(t["status"] != "todo" for t in b["tickets"]) for b in mine):
        return mine, "已经有批次开工了。要改就重新提一条需求说明改什么"
    if any(j["state"] in ("queued", "running") and (j["target"] in {b["id"] for b in mine} or j["target"] == r["id"] and j["kind"] not in STOPPABLE)
           for j in store.every(project, "jobs")):
        return mine, "工厂正在给它派活，过一会儿再试"
    ids = {b["id"] for b in mine}
    if any(ids & set(b.get("depends", [])) for b in batches if b["id"] not in ids):
        return mine, "别的需求的批次排在它后面，撤不了"
    return mine, ""


STOPPABLE = ("requirement", "design")       # 还没写代码的作业：用户改了主意，停掉不丢东西


def can_withdraw(project: Path, r: dict) -> bool:
    return not _untouched(project, r)[1]


def _stop(project: Path, rid: str) -> None:
    """停掉正在分析、设计它的作业。占着落地通道停：设计文档合到一半、远程和本地还没对上的时候不能停。"""
    with channels.landing(project):
        for j in store.every(project, "jobs"):
            if j["target"] != rid or j["kind"] not in STOPPABLE or j["state"] not in ("queued", "running"):
                continue
            if not j.get("pid"):
                raise ValueError("工厂刚给它派了活，过几秒再试")
            # 先记成停了再停：看门狗不会当它失联，又派一次
            store.change(project, "jobs", j["id"], {"state": "failed", "note": "用户撤回了需求", "ended": time.time()})
            watchdog.stop([j["pid"], *j.get("children", [])])


def withdraw(project: Path, rid: str) -> None:
    """撤回一个还没开工的需求：回到待确认池，它的批次撤掉，改了回答再确认会重新设计。没经用户确认过的就是不做了。
    正在分析、设计的先停下来，不照旧想法接着花钱；停在问题上的，问题一起关掉。"""
    if why := _untouched(project, store.load(project, "requirements", rid))[1]:
        raise ValueError(why)
    _stop(project, rid)
    r = store.load(project, "requirements", rid)
    mine, why = _untouched(project, r)      # 停之前可能刚好做完了一步
    if why:
        raise ValueError(why)
    for q in store.every(project, "questions"):
        if q["state"] == "open" and q.get("requirement") == rid:
            store.change(project, "questions", q["id"], {"state": "answered", "choice": 0, "by": "factory", "note": "需求撤回了，不用答了", "answered": store.now()})
    for b in mine:
        store.change(project, "batches", b["id"], {"state": "withdrawn", "note": "需求撤回了"})
    design.unreserve(project, rid)      # 它的设计占着、要改的别的需求的批次放开
    if r.get("worktree"):
        git.sh(store.state(project) / "worktrees" / r["worktree"], "rebase", "--abort")
        git.give(project, "requirements", rid)
    store.change(project, "requirements", rid, {"state": "withdrawn" if _dropping(r) else "pending", "plan": None, "design_session": "", "note": "", "question": "", "after": []})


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
