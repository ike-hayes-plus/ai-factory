"""待决策问题（规格 5.7）：必填项不全的拒收，记答案，“我不在，按推荐定”的开关。"""
from collections import Counter
from pathlib import Path

import store

BASES = ("项目已有文档", "业内通行做法", "模型自己的判断", "没有依据")
AUTO_PER_BATCH = 2      # 开关打开时，同一批（设计阶段的问题按同一个需求算）最多自动按推荐定几次


class Stuck(Exception):
    """这一批自己解决不了，要用户决定。draft 是对应职责起草的问题；scope 是 global 时表示环境或额度的问题，不只卡这一批。"""

    def __init__(self, why: str, draft: dict | None = None, scope: str = "batch") -> None:
        super().__init__(why)
        self.why, self.draft, self.scope = why, draft, scope


def flaws(q: dict) -> list[str]:
    """问题缺了什么。空表示合格。"""
    out = [f"缺 {k}" for k in ("title", "detail", "reason", "cost") if not str(q.get(k) or "").strip()]
    options = q.get("options")
    if not isinstance(options, list) or not options or not all(isinstance(o, dict) and o.get("label") and o.get("effect") for o in options):
        out.append("options 至少一项，每项要有 label 和 effect")
    elif not (isinstance(q.get("recommend"), int) and 0 <= q["recommend"] < len(options)):
        out.append("缺 recommend：推荐第几个选项（从 0 数）")
    elif not all(isinstance(o.get("grant", []), list) and all(isinstance(p, str) and p.strip() for p in o.get("grant", [])) for o in options):
        out.append("选项的 grant 是路径的列表")
    if q.get("basis") not in BASES:
        out.append(f"basis 必须是其中之一：{'、'.join(BASES)}")
    out += [f"{k} 必须是 true 或 false" for k in ("reversible", "costs_money") if not isinstance(q.get(k), bool)]
    return out


def ask(project: Path, q: dict, *, batch: str = "", requirement: str = "", scope: str = "batch") -> str:
    bad = flaws(q)
    if bad:
        raise ValueError("；".join(bad))
    return store.create(project, "questions", "Q", {**q, "batch": batch, "requirement": requirement, "scope": scope, "state": "open", "asked": store.now()})


def hold(project: Path, stuck: Stuck, *, batch: str = "", requirement: str = "") -> str:
    """把卡住的事放进池子。对应职责起草的问题合格就用它，否则用工厂自己的：只能建议处理好以后重试，并明说没有依据。"""
    if stuck.draft and not flaws(stuck.draft):
        return ask(project, stuck.draft, batch=batch, requirement=requirement, scope=stuck.scope)
    return ask(project, {
        "title": f"{batch or requirement or '工厂'} 卡住了", "detail": stuck.why,
        "options": [{"label": "已处理好，重试", "effect": "从卡住的地方接着做", "change": False}], "recommend": 0,
        "basis": "没有依据", "reason": "工厂没能给出解决办法，只能在你处理好之后重试。要告诉它怎么做，写在补充说明里。",
        "cost": "重试会再花一次额度", "reversible": True, "costs_money": False}, batch=batch, requirement=requirement, scope=stuck.scope)


def answer(project: Path, qid: str, choice: int, note: str = "", by: str = "user") -> dict:
    """记下答案，把等它的批次或需求放开。批次的答案要改文件的，等落实后再放开。"""
    q = store.change(project, "questions", qid, {"state": "answered", "choice": choice, "note": note, "by": by, "answered": store.now()})
    option = q["options"][choice]
    decision = {"question": q["title"], "decision": option["label"], "note": note, "id": qid,
                **({"wide": option["wide"]} if "wide" in option else {})}       # 要不要验全部模块：门禁按它定范围
    if option.get("grant"):     # 用户同意改受保护的路径：记到需求的授权里
        rid = q["requirement"] or (store.load(project, "batches", q["batch"]) or {}).get("requirement", "")
        store.change(project, "requirements", rid, lambda r: r.setdefault("grants", []).append({"what": q["title"], "why": "用户的决定", "paths": option["grant"]}))
    if q.get("daily") and "wide" in option:      # 每日检查要不要验全部模块：下回检查按它定
        daily = store.state(project) / "daily.json"
        store.write_json(daily, {**(store.read_json(daily) or {}), "wide": option["wide"], "date": ""})
    if q["batch"]:
        def edit(b: dict) -> None:
            b.setdefault("decisions", []).append(decision)
            # 升级的次数重新算。答案要改东西的，以前的评审意见是照旧内容提的，作废，落实后带着决定重新评；
            # 不改东西的，评审结论照旧算数（通过了的不再评）；卡在评审上的留下意见，带着用户的决定重新评
            rv = b.get("review") or {}
            b["review"] = ({k: v for k, v in rv.items() if k == "head"} if option.get("change")
                           else {k: v for k, v in rv.items() if k in ("blocking", "head")} if rv.get("blocking") else rv)
            b.pop("gate_fixes", None)
            b.pop("rebase_fixes", None)
            if option.get("change"):
                b["pending_change"] = qid
            elif not b.get("pending_change"):       # 上一个决定还没落实的，落实了才放开
                b.update(state="ready", note="")
        store.change(project, "batches", q["batch"], edit)
    elif q["requirement"]:
        def edit(r: dict) -> None:
            r.setdefault("decisions", []).append(decision)
            if not any(x["requirement"] == r["id"] and not x["batch"] for x in waiting(project)):      # 这个需求的问题都答完了才接着走
                r.update(state=r.get("resume_as", "confirmed"), note="")
        store.change(project, "requirements", q["requirement"], edit)
    return q


def decided(owner: dict) -> str:
    """用户对这个批次或需求做过的决定和补充说明，写成给会话看的一段话；没有就是空串。"""
    lines = [f"- {d['question']} → {d['decision']}{'；补充说明：' + d['note'] if d['note'] else ''}" for d in owner.get("decisions") or []]
    return "用户做过的决定，照着做：\n" + "\n".join(lines) if lines else ""


def waiting(project: Path) -> list[dict]:
    return [q for q in store.every(project, "questions") if q["state"] == "open"]


def auto(project: Path) -> list[str]:
    """开关打开时按推荐定。撤不回的、要花钱的、要授权改受保护路径的、要不要跑全量的、修不过时提的、环境和额度的问题不自动；同一批有次数上限。返回这次定了哪些。"""
    if not (store.read_json(store.state(project) / "settings.json") or {}).get("auto_recommend"):
        return []
    done, every = [], store.every(project, "questions")
    owner = lambda q: q["batch"] or q["requirement"]
    used_by = Counter(owner(x) for x in every if x.get("by") == "auto")
    for q in [x for x in every if x["state"] == "open"]:
        used = used_by[owner(q)]
        # 依据是“没有依据”的（工厂自己兜底的“处理好了重试”）不自动：没有新信息的重试只是原样再错一遍
        # 要不要跑全量也不自动：全量只在用户同意时跑（规格 1.3 第 3 条）
        # 修不过时提的（repair）也不自动：自动答完多半接着撞同类错
        if (q["reversible"] and not q["costs_money"] and not q["options"][q["recommend"]].get("grant") and owner(q) and q["scope"] != "global"
                and q["basis"] != "没有依据" and not any("wide" in o for o in q["options"]) and not q.get("repair") and used < AUTO_PER_BATCH):
            answer(project, q["id"], q["recommend"], by="auto")
            used_by[owner(q)] += 1
            done.append(q["id"])
    return done
