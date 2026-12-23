"""待决策问题（规格 5.7）：必填项不全的拒收，记答案，“我不在，按推荐定”的开关。"""
import re
import time
from collections import Counter
from pathlib import Path

import config
import evidence
import git
import store

BASES = ("项目已有文档", "业内通行做法", "模型自己的判断", "没有依据")
RETRY_AFTER = (2 * 60, 10 * 60, 30 * 60)      # 环境坏了先自己重试：隔多久试第 1、2、3 次，秒；还不行才要用户处理
RETRY_WINDOW = 2 * 3600       # 这么多秒里的重试算同一回事
AUTO_SAME, AUTO_ALL = 2, 6      # 开关打开时，同一批（设计阶段的问题按同一个需求算）里同一个问题最多自动按推荐定几次；不同的问题加起来最多几次


# 说到这些的都要用户亲自定，不管模型自己标没标影响业务、花不花钱、能不能撤回：标错了没人发现
SERIOUS = re.compile(r"金额|价格|优惠|折扣|积分|汇率|利率|舍入|保留多久|过期|手续费|费率|付费|付款|支付|退款|扣款|余额|结算|计费|税|权限|鉴权|密钥|隐私|个人信息|对外|删除.{0,6}(数据|记录|表|库)|清空(?!.{0,4}列表)|不可逆|撤不回|发布上线"
                     r"|\b(prices?|pricing|payments?|refunds?|billing|discounts?|coupons?|rounding|permissions?|retention|expir\w*|drop (table|column)|irreversible)\b", re.I)


class Stuck(Exception):
    """这一批自己解决不了，要用户决定。draft 是对应职责起草的问题；scope 是 global 时表示环境或额度的问题，不只卡这一批。
    passing 是可能自己会好的环境问题（容器没起来、连不上依赖的服务）：先隔一会儿自动重试，几次都不行才要用户处理。
    items 是评审说写错了的验收场景：用户的答案只管这几条。"""

    def __init__(self, why: str, draft: dict | None = None, scope: str = "batch", passing: bool = False, items=()) -> None:
        super().__init__(why)
        self.why, self.draft, self.scope, self.passing, self.items = why, draft, scope, passing, list(items)


def flaws(q: dict, project: Path | None = None) -> list[str]:
    """问题缺了什么。空表示合格。给了 project 的连依据一起核对。"""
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
    if project and q.get("basis") == BASES[0] and not evidence.documented(project, q.get("source")):
        out.append("basis 写了项目已有文档，source 要给出 file（主分支上的哪份文档，设计文档不算）和 quote（照抄的原文），程序核对不上；没有这样的原文就换一类依据")
    out += [f"{k} 必须是 true 或 false" for k in ("reversible", "costs_money", "business") if not isinstance(q.get(k), bool)]
    return out


def ask(project: Path, q: dict, *, batch: str = "", requirement: str = "", scope: str = "batch") -> str:
    bad = flaws(q)
    if bad:
        raise ValueError("；".join(bad))
    if q["basis"] == BASES[0] and not evidence.documented(project, q.get("source")):       # 自动按推荐定要看依据：编出来的不算
        q = {**q, "basis": BASES[2], "reason": f"{q['reason']}（它说依据是项目文档，但没找到引用的原文，按模型自己的判断算）"}
    return store.create(project, "questions", "Q", {**q, "batch": batch, "requirement": requirement, "scope": scope, "state": "open", "asked": store.now()})


def hold(project: Path, stuck: Stuck, *, batch: str = "", requirement: str = "") -> str:
    """把卡住的事放进池子。对应职责起草的问题合格就用它，否则用工厂自己的：只能建议处理好以后重试，并明说没有依据。"""
    if stuck.draft and not flaws(stuck.draft):
        return ask(project, stuck.draft, batch=batch, requirement=requirement, scope=stuck.scope)
    again = {}
    if stuck.passing:       # 几个批次同时撞上的算同一轮
        tried = max((q["round"] for q in store.every(project, "questions") if q.get("by") == "retry" and time.time() - q["retry_at"] < RETRY_WINDOW), default=0)
        if tried < len(RETRY_AFTER):
            again = {"round": tried + 1, "retry_at": time.time() + RETRY_AFTER[tried]}
    return ask(project, {
        "title": f"{batch or requirement or '工厂'} 卡住了" + (f"：环境有问题，约 {RETRY_AFTER[again['round'] - 1] // 60} 分钟后自动重试（第 {again['round']} 次）" if again else ""),
        "detail": stuck.why, "items": stuck.items, **again,
        "options": [{"label": "已处理好，重试", "effect": "从卡住的地方接着做", "change": False}], "recommend": 0,
        "basis": "没有依据", "reason": "工厂没能给出解决办法，只能在你处理好之后重试。要告诉它怎么做，写在补充说明里。",
        "cost": "重试会再花一次额度", "reversible": True, "costs_money": False, "business": False}, batch=batch, requirement=requirement, scope=stuck.scope)


def retry(project: Path) -> None:
    """环境坏了、到了重试时间的：自己放开再试一次。还坏着会再停下，隔得更久；试满次数的留给用户。"""
    for q in waiting(project):
        if q.get("retry_at") and q["retry_at"] <= time.time():
            answer(project, q["id"], 0, by="retry")


def keep(project: Path, text: str) -> None:
    """用户说以后都照此办的：记进长期决定，后面每个需求的理解和设计都带上，不再问同样的事。"""
    store.update(store.state(project) / "settings.json", lambda s: s.update(
        standing=[t for t in s.get("standing") or [] if t.split(" → ")[0] != text.split(" → ")[0]] + [text]))      # 同一个问题后来改了主意的，换掉旧的


def forget(project: Path, text: str) -> None:
    """删掉一条长期决定（文字和 kept 列出的一样）。"""
    def edit(s: dict) -> None:
        s["standing"] = [t for t in s.get("standing") or [] if t != text]
        for where, files in (s.get("wide") or {}).items():
            s["wide"][where] = {f: w for f, w in files.items() if _scope(where, f, w) != text}
    store.update(store.state(project) / "settings.json", edit)
    for r in lessons(project):
        if _lesson(r) == text:
            store.change(project, "requirements", r["id"], lambda x: x["lesson"].update(dropped=True))


def _scope(where: str, file: str, wide: bool) -> str:
    return f"{'每日检查' if where == 'daily' else '整批门禁'}碰到改了 {file} → {'验全部模块' if wide else '只验改到的模块'}"


LESSON_LONG = 200       # 一条提醒最多多少字


def lessons(project: Path) -> list[dict]:
    """用户指出过、还要提醒的错（带着 lesson 的需求）。用户删掉的、又犯一次换成了新提醒的、拦它的检查已经合入的（rooted）不再提醒。"""
    found = [r for r in store.every(project, "requirements") if r.get("lesson")]
    again = {r["lesson"].get("same_as") for r in found}
    return [r for r in found if not r["lesson"].get("dropped") and r["id"] not in again and not (r["lesson"]["rooted"] and r["state"] == "delivered")]


def _lesson(r: dict) -> str:
    return f"{r['id']} 你指出过的错 → {r['lesson']['text']}"


def kept(project: Path) -> list[str]:
    """用户能看能删的全部长期决定：给会话看的（told）、指出过的错的提醒，和门禁自己照着办的验证范围。"""
    s = store.read_json(store.state(project) / "settings.json") or {}
    return [*(s.get("standing") or []), *map(_lesson, lessons(project)), *(_scope(where, f, w) for where, files in (s.get("wide") or {}).items() for f, w in files.items())]


def told(project: Path) -> str:
    """长期决定写成给会话看的一段话；没有就是空串。"""
    lines = (store.read_json(store.state(project) / "settings.json") or {}).get("standing") or []
    return "用户以前定下、以后都照此办的，照着做、不再问；这次的原话和它冲突的，列成有歧义的问用户：\n" + "\n".join(f"- {t}" for t in lines) if lines else ""


def answer(project: Path, qid: str, choice: int, note: str = "", by: str = "user", always: bool = False) -> dict:
    """记下答案，把等它的批次或需求放开。批次的答案要改文件的，等落实后再放开。always 是以后都照此办。"""
    q = store.load(project, "questions", qid) if always else {}
    q = {} if q.get("basis") == "没有依据" else q       # 只能“处理好了，重试”的，没有以后可言
    if q.get("where"):      # 要不要验全部模块：以后改到这些文件，门禁直接照办
        store.update(store.state(project) / "settings.json", lambda s: s.setdefault("wide", {}).setdefault(q["where"], {}).update({f: q["options"][choice]["wide"] for f in q["files"]}))
    elif q:
        keep(project, f"{q['title']} → {q['options'][choice]['label']}" + (f"：{note}" if note.strip() else ""))
    return _apply(project, store.change(project, "questions", qid, {"state": "answered", "choice": choice, "note": note, "by": by, "answered": store.now()}))


def _apply(project: Path, q: dict) -> dict:
    """把一个答过的问题落到等它的批次或需求上。答案记下了、没来得及落就断了的，由 mend 再来一遍，重复做结果一样。"""
    qid, choice, note, by = q["id"], q["choice"], q["note"], q["by"]
    option = q["options"][choice]
    note = "；".join(x for x in (option.get("note", ""), note.strip()) if x)       # 选项自带的说明：会话只看得到决定，看不到问题的细节
    decision = {"question": q["title"], "decision": option["label"], "note": note, "id": qid,
                **({"items": q["items"]} if q.get("items") and note else {}),
                **({"wide": option["wide"]} if "wide" in option else {})}       # 要不要验全部模块：门禁按它定范围
    if option.get("grant"):     # 用户同意改受保护的路径：记到需求的授权里
        rid = q["requirement"] or (store.load(project, "batches", q["batch"]) or {}).get("requirement", "")
        granted = {"what": q["title"], "why": "用户的决定", "paths": option["grant"]}
        store.change(project, "requirements", rid, lambda r: granted in r.setdefault("grants", []) or r["grants"].append(granted))
    if q.get("daily") and "wide" in option:      # 每日检查要不要验全部模块：下回检查按它定
        store.update(store.state(project) / "daily.json", lambda d: d.update(wide=option["wide"], date=""))
    if q["batch"]:
        def edit(b: dict) -> None:
            if by == "retry":       # 不是用户的决定：不记，修错的次数也不重新算
                if not b.get("pending_change"):
                    b.update(state="ready", note="", ready_at=time.time())
                return
            if decision not in b.setdefault("decisions", []):
                b["decisions"].append(decision)
            # 升级的次数重新算。答案要改东西的，以前的评审意见是照旧内容提的，作废，落实后带着决定重新评；
            # 不改东西的，评审结论照旧算数（通过了的不再评）；卡在评审上的留下意见，带着用户的决定重新评
            rv = b.get("review") or {}
            b["review"] = ({k: v for k, v in rv.items() if k == "head"} if option.get("change")
                           else {k: v for k, v in rv.items() if k in ("blocking", "head")} if rv.get("blocking") else rv)
            b.pop("gate_fixes", None)
            b.pop("rebase_fixes", None)
            b["behind"] = True          # 等用户的这段时间主分支可能修好了、变了：接着做之前先跟上
            if option.get("change"):
                b["pending_change"] = qid
            elif not b.get("pending_change"):       # 上一个决定还没落实的，落实了才放开
                b.update(state="ready", note="", ready_at=time.time())
        store.change(project, "batches", q["batch"], edit)
    elif q["requirement"]:
        def edit(r: dict) -> None:
            if by != "retry" and decision not in r.setdefault("decisions", []):
                r["decisions"].append(decision)
            if not any(x["requirement"] == r["id"] and not x["batch"] for x in waiting(project)):      # 这个需求的问题都答完了才接着走
                r.update(state=r.get("resume_as", "confirmed"), note="")
        store.change(project, "requirements", q["requirement"], edit)
    return q


def mend(project: Path, active: set[str]) -> None:
    """搁置了却没有问题在等回答的（建问题之前、答案落下去之前进程没了）：答过的把答案落下去，没问成的补问。
    active 是有作业在跑的批次和需求，它们自己会收尾。"""
    every = store.every(project, "questions")
    for kind, field in (("batches", "batch"), ("requirements", "requirement")):
        for x in store.every(project, kind):
            mine = [q for q in every if q[field] == x["id"] and (field == "batch" or not q["batch"])]
            if x["state"] != "held" or x["id"] in active or x.get("pending_change") or any(q["state"] == "open" for q in mine):
                continue
            if answered := next((q for q in mine if q["id"] == x.get("question")), None):
                _apply(project, answered)
            else:
                qid = hold(project, Stuck(x.get("note") or "搁置了，没有留下原因"), **{field: x["id"]})
                store.change(project, kind, x["id"], {"question": qid})


def decided(owner: dict) -> str:
    """用户对这个批次或需求做过的决定和补充说明，写成给会话看的一段话；没有就是空串。"""
    lines = [f"- {d['question']} → {d['decision']}{'；补充说明：' + d['note'] if d['note'] else ''}" for d in owner.get("decisions") or []]
    return "用户做过的决定，照着做：\n" + "\n".join(lines) if lines else ""


def waiting(project: Path) -> list[dict]:
    return [q for q in store.every(project, "questions") if q["state"] == "open"]


def stopping(project: Path) -> list[dict]:
    """让整个工厂停下的问题：全局的。环境问题只有一批撞上、还会自己重试的不算：可能只是那一批用的东西坏了，别的批照做；第二批也撞上才算。"""
    found = [q for q in waiting(project) if q["scope"] == "global"]
    return [] if len(found) == 1 and found[0].get("retry_at") and found[0]["batch"] else found


def _core(project: Path, q: dict) -> bool:
    """问题出在项目标了 business 的模块上：模型说不影响业务也不算数，都由用户定。"""
    try:
        cfg = config.committed(project)
    except (OSError, ValueError):
        return True
    core = {n for n, m in cfg["modules"].items() if m["business"]}
    b = store.load(project, "batches", q["batch"]) or {} if q["batch"] else {}
    r = store.load(project, "requirements", q["requirement"] or b.get("requirement") or "") or {}
    paths = [p.rstrip("/") for t in b.get("tickets") or [] for p in t.get("allowed_paths") or []]
    return bool(core & set(r.get("modules") or [])) or any(git.within(p, [cfg["modules"][n]["path"]]) or git.within(cfg["modules"][n]["path"], [p]) for p in paths for n in core)


def _automatic(project: Path, q: dict) -> bool:
    """这个问题能不能不等用户、按推荐定。"""
    return (not _core(project, q) and q["scope"] != "global" and q["reversible"] and not q["costs_money"]
            and not q["options"][q["recommend"]].get("grant")               # 授权改受保护的路径
            and not any("wide" in o for o in q["options"])                  # 全量只在用户同意时跑（规格 1.3 第 3 条）
            and not q.get("repair") and q["basis"] != "没有依据"            # 没有新信息的重试只是原样再错一遍
            and not q["business"] and not SERIOUS.search(" ".join([q["title"], q["detail"], *(o["label"] + o["effect"] for o in q["options"])])))


def auto(project: Path) -> list[str]:
    """开关打开时按推荐定，返回这次定了哪些。次数有上限，防的是同一件事答了又问：同一个问题一个数，不同的加起来一个数。"""
    if not (store.read_json(store.state(project) / "settings.json") or {}).get("auto_recommend"):
        return []
    done, every = [], store.every(project, "questions")
    owner = lambda q: q["batch"] or q["requirement"]
    same = lambda q: (owner(q), re.sub(r"[\W\d_]+", "", q["title"]))
    used_by = Counter(k for x in every if x.get("by") == "auto" for k in (owner(x), same(x)))
    for q in every:
        if q["state"] == "open" and owner(q) and _automatic(project, q) and used_by[same(q)] < AUTO_SAME and used_by[owner(q)] < AUTO_ALL:
            answer(project, q["id"], q["recommend"], by="auto")
            used_by.update((owner(q), same(q)))
            done.append(q["id"])
    return done
