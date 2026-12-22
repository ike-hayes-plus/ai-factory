"""整批评审和需求整体检查（规格 5.1、5.2）：一批的工单全做完后评一次，只提阻断项，问题交回开发修，复审接着原会话；
需求有多个批次的，全部合入后按验收场景整体检查一次。"""
import re
from pathlib import Path

import evidence
import gate
import git
import questions
import records
import session
import store
from stages import design, develop

ROUNDS = 3      # 评审最多几轮；还有问题就交给架构，架构改过再评一次
INLINE = 20000  # 改动不超过这么多字符的，直接放进提示


def _running(job) -> str:
    return (f"用 `python3 {session.GATE} run` 把项目运行起来（跑的是项目配的 `{job.cfg['run']}`，最长 {gate.RUN_SECONDS // 60} 分钟，"
            "调用时把 Bash 的超时设成 600000 毫秒），")


def _ticket(t: dict) -> str:
    """一张工单给评审看的样子。"""
    head = f"- {t['id']} {t['title']}（允许改：{' '.join(t['allowed_paths'])}）"
    if t.get("assertions"):
        head += f"\n  - 旧行为要变，允许改断言的旧测试：{' '.join(t['assertions'])}"
    if t.get("already"):
        head += f"\n  - 开发说现有代码已经满足，没有改动：{t['already']}。按现有代码逐条核对，没满足的是阻断项"
    return "\n".join([head, *(f"  - 〔{t['id']}.{n}〕{a}" for n, a in enumerate(t["acceptance"], 1))])


def _scenarios(project: Path, rid: str) -> dict[str, str]:
    """一个需求的验收场景：编号 → 内容。"""
    f = store.state(project) / "scenarios" / f"{rid}.md"
    found = re.split(r"^- ", f.read_text(encoding="utf-8"), flags=re.M)[1:] if f.is_file() else []
    return {f"{rid}.S{n}": s.strip() for n, s in enumerate(found, 1)}


def _listed(items: dict[str, str]) -> str:
    return "\n".join(f"- 〔{k}〕{v}" for k, v in items.items())


def _others(job, batch: dict) -> list[str]:
    """改过这一批内容的别的需求。"""
    return [r["id"] for r in store.every(job.project, "requirements") if batch["id"] in r.get("follows", [])]


def _prompt(job, batch: dict) -> str:
    tickets = "\n".join(map(_ticket, batch["tickets"]))
    diff = git.sh(job.wt, "diff", f"{job.cfg['main']}...HEAD")[1]
    mine, others = _scenarios(job.project, batch.get("requirement", "")), {k: v for r in _others(job, batch) for k, v in _scenarios(job.project, r).items()}
    return "\n\n".join(p for p in [
        # 改动不大的直接给它，省得它自己再取一遍
        f"评审批次 {batch['id']}。它的全部改动如下，不用再执行 git diff：\n```diff\n{diff}\n```" if len(diff) <= INLINE
        else f"评审批次 {batch['id']}。它的全部改动：`git diff {job.cfg['main']}...HEAD`。",
        f"需求文档：{batch['requirement_doc']}" if batch.get("requirement_doc") else "",
        f"契约：{batch['contract']}" if batch.get("contract") else "",
        f"工单和验收标准：\n{tickets}",
        f"验收场景（开发看不到，按它核对做对了没有）：\n{_listed(mine)}" if mine else "",
        _extra(job), _tests(batch),
        f"这一批的内容后来被别的需求改过，也要符合它的验收场景；两边冲突的以它为准：\n{_listed(others)}" if others else "",
        f"这一批被需求 {batch['stop']} 叫停了，只留下做完的工单。验收场景里属于没做的那部分已经由 {batch['stop']} 接手，不算这一批的问题。" if batch.get("stop") else "",
        questions.decided(batch),
        "这是这个需求的最终核对。" + _running(job) + "照它的输出和验收场景核对。"
        if batch.get("final") and job.cfg["run"] else "",
    ] if p)


def _tests(batch: dict) -> str:
    """做的过程中放开的：架构接手时改的已有断言、开发补登记的文件。评审逐个核对，不能拿它当借口放宽测试、扩大范围。"""
    rows, more = batch.get("changed_tests") or [], [c for t in batch["tickets"] for c in t.get("claimed") or []]
    parts = [("架构接手时改了这些已有测试的断言，逐个核对理由成不成立、新断言是不是和原来一样严；不成立的是阻断项：\n"
            + "\n".join(f"- {r['file']}：{r['why']}" for r in rows)) if rows else "",
             "开发补登记了这些工单漏列的文件，逐个核对是不是完成工单必须改的；顺手改的是阻断项：\n"
             + "\n".join(f"- {c['file']}：{c['why']}" for c in more) if more else ""]
    return "\n\n".join(p for p in parts if p)


def _extra(job) -> str:
    """这一批改到的文件用得上的规则：和开发写的时候看的是同一份。"""
    rules = session.rules(job.project, job.cfg, "review", sorted(git.batch_files(job.wt, job.cfg["main"])), job.wt)
    return f"改到的文件按下面的规则逐条核对，违反的是阻断项：\n\n{rules}" if rules else ""


def _flaws(job, d: dict, items: dict[str, str], needed: set[str], given: str, output: str, later: bool) -> list[str]:
    """评审的结论站不站得住：needed 里每一条都要么有核对得上的证据、要么列成了阻断项；阻断项指的位置和条文要真有。
    given 是交给评审的全部文字，引用的条文在里面找。later 是能不能说“这一条不归这一批”（归后面的批次、被别的需求取代，或用户答过它写错了）。"""
    if not isinstance(d.get("blocking"), list) or not isinstance(d.get("checked"), list):
        return ["blocking、checked 都是列表，没有阻断项 blocking 就给空列表"]
    out, blocked = [], _grounded(d["blocking"], items)
    for b in blocked:
        if b.get("file") and (why := evidence.wrong_place(job.wt, job.cfg["main"], b["file"])):
            out.append(f"阻断项“{b['problem'][:40]}”指的位置不对：{why}")
        if b["violates"] not in items and not evidence.within(b.get("quote"), given) and not evidence.cited(job.wt, b.get("source"), b.get("quote")):
            out.append(f"阻断项“{b['problem'][:40]}”违反的那一条对不上：violates 写条目的编号；违反规范、契约、红线的在 quote 照抄那句原文，原文没给你看过的在 source 写它在哪个文件。确实没有依据的挪到 suggestions")
    proofs = {str(c.get("id")): c for c in d["checked"] if isinstance(c, dict)}
    for k in sorted(needed - {b["violates"] for b in blocked}):
        if ".S" in k and str(proofs.get(k, {}).get("wrong") or "").strip():      # 场景本身写错了：由 _verdict 停下问用户
            continue
        if later and ".S" in k and str(proofs.get(k, {}).get("later") or "").strip():      # 整体检查时一条都不能这么说
            continue
        if why := evidence.unproved(job.wt, proofs.get(k), output):
            out.append(f"{k} 没核对清楚：{why}")
    return out


def _grounded(blocking: list, items: dict[str, str]) -> list[dict]:
    """写明了问题和违反哪一处的才是阻断项。违反的是哪一条，统一成条目的编号。"""
    def item(said: str) -> str:
        m = re.match(r"〔?([\w-]+\.S?\d+)", said)
        return m[1] if m and m[1] in items else said
    return [{**b, "violates": item(b["violates"].strip())} for b in blocking
            if isinstance(b, dict) and str(b.get("problem") or "").strip() and isinstance(b.get("violates"), str) and b["violates"].strip()]


def _verdict(job, prompt: str, resume: str, step: str, name: str, runs: bool, items: dict[str, str], held: dict, later: bool = False,
             given: str = "") -> tuple[dict | None, str, str]:
    """开一次评审会话。items 是要核对的全部条目（验收场景、验收标准），held 是以前核对过、现在还站得住的证据；其余的这次都要给证据。
    given 是以前给过它的文字（复审接着原会话）。结论由程序核对，不合格的退回去重给。返回 (结论, 会话号, 不合格的原因)。"""
    needed = set(items) - set(held)
    near = sorted(git.batch_files(job.wt, job.cfg["main"])) if step == "review" else ()
    log = store.state(job.project) / "logs" / f"run-{job.id}.log"
    log.unlink(missing_ok=True)         # 只认这一轮运行出来的输出
    prompt += f"\n\n这次要逐条给证据的（checked）：{'、'.join(sorted(needed)) or '没有，checked 给空列表'}"
    given = "\n".join([given, prompt, session.system("review", str(job.project), near)])
    output = lambda: log.read_text(encoding="utf-8", errors="replace") if log.is_file() else ""
    data, sid, why = session.ask(
        job.wt, prompt, resume=resume, check=lambda d: _flaws(job, d, items, needed, given, output(), later),
        skill="review", models=job.cfg["models"], tools=session.READ_ONLY + ([f"Bash(python3 {session.GATE} run:*)"] if runs else []),
        limit=records.limit(job.project, step), env={"FACTORY_PROJECT": str(job.project), "FACTORY_JOB": job.id,
                                                     "FACTORY_BATCH" if step == "review" else "FACTORY_REQUIREMENT": name},
        log=store.state(job.project) / "logs" / f"{name}-{step}-{job.id}.log", beat=lambda doing, **more: job.beat(f"评审 {doing}", **more),
        # 和整批门禁同时跑时，那边构建、排队的时间不是这个会话在等，不从它的时限里扣
        near=near, waited=(lambda: 0.0) if (store.load(job.project, "jobs", job.id) or {}).get("concurrent") else job.waited,
        record=lambda ok, use: records.add(job.project, step=step, target=name, ok=ok, **use))
    if data:
        wrong = [f"- {items[c['id']]}\n  {c['wrong']}" for c in data["checked"] if isinstance(c, dict) and c.get("id") in needed and c.get("wrong")]
        if wrong:
            raise questions.Stuck("这些验收场景和需求或别的场景矛盾，照着改会改错。在补充说明里写清以哪个为准，再重试：\n" + "\n".join(wrong))
        real = _grounded(data["blocking"], items)
        extra = [b.get("problem") for b in data["blocking"] if isinstance(b, dict) and not _grounded([b], items)]
        failed = {b["violates"] for b in real}
        for b in real:
            b["violates"] += f"：{items[b['violates']]}" if b["violates"] in items else ""
            if not resume:      # 记下来：哪一处被违反得最多。只记完整通读的那一轮，复审重提的不重复计
                records.add(job.project, step="finding", target=name, violates=b["violates"])
        data = {"blocking": real, "suggestions": [s for s in [*(data.get("suggestions") or []), *extra] if s],
                "checked": {k: c for k, c in [*held.items(), *((c.get("id"), c) for c in data["checked"] if isinstance(c, dict))] if k in items and k not in failed}}
    return data, sid, why


def _held(job, rv: dict, items: dict[str, str]) -> dict:
    """上一轮的证据里现在还站得住的：条目没变、那个文件之后没动过、原文还在。其余的复审时重新核对。"""
    touched = set(git.sh(job.wt, "diff", "--name-only", "--no-renames", f"{rv.get('head') or 'HEAD'}..HEAD")[1].splitlines())
    return {k: p for k, p in (rv.get("checked") or {}).items()
            if k in items and (p.get("later") or p.get("file") and evidence.place(job.wt, p["file"])[0] not in touched and not evidence.unproved(job.wt, p))}


def _moved(job, rv: dict) -> str:
    """评审通过后变过基、合冲突或当场修时动过本批改动的：只复审这几个文件。没变过基的是空串。"""
    head, main = rv.get("passed_head"), job.cfg["main"]
    if not head or rv.get("blocking") or git.sh(job.wt, "merge-base", "--is-ancestor", head, "HEAD")[0] != 1:
        return ""
    now, before = git.patches(job.wt, main), rv.get("patches") or {}
    files = " ".join(sorted(f for f in {*now, *before} if now.get(f) != before.get(f)))
    base = git.sh(job.wt, "merge-base", head, main)[1]
    return (f"上次评审已经通过（到 {head}），之后变基到新的 {main}，合冲突或修门禁时动过这些文件里本批的改动：{files}。"
            f"现在的看 `git diff {main}...HEAD -- {files}`，评过的看 `git diff {base} {head} -- {files}`，主分支新进来的看 `git diff {base} {main} -- {files}`。"
            "只核对两边的功能是不是都留着、动过的地方有没有带来新的阻断项，别的上次已经评过，不重新通读。")


def _review(job, batch: dict, rv: dict) -> dict:
    """评一轮。复审接着上一轮的会话，接不上就换新会话从头评。返回新的评审状态。"""
    head, runs = git.sh(job.wt, "rev-parse", "HEAD")[1], bool(batch.get("final") and job.cfg["run"])
    job.beat(f"评审第 {rv.get('round', 0) + 1} 轮")
    data, why = None, ""
    # 上次已经通过、整批门禁没过由架构修过的：只看修的这部分，别的上次评过
    fixed = _moved(job, rv) or (f"上次评审已经通过（到 {rv['passed_head']}），之后整批门禁没过、由架构修了，修的改动是 `git diff {rv['passed_head']}..HEAD`。"
             "只核对这些修改对不对、有没有带来新的阻断项，别的上次已经评过，不重新通读。") if rv.get("passed_head") and not rv.get("blocking") else ""
    tests, fresh = _tests(batch), _prompt(job, batch)
    items = {f"{t['id']}.{n}": a for t in batch["tickets"] for n, a in enumerate(t["acceptance"], 1)}
    for r in [batch.get("requirement", ""), *_others(job, batch)]:
        items |= _scenarios(job.project, r)
    how = {"items": items, "later": not batch.get("final") or bool(batch.get("stop") or _others(job, batch) or questions.decided(batch))}
    if rv.get("session"):
        data, sid, why = _verdict(job, (fixed or f"开发改完了，改动是 `git diff {rv.get('head')}..HEAD`。只核对上一轮的问题改好没有、修改有没有带来新的阻断项，"
                                  "不重新通读。") + (f"\n\n{tests}\n\n" if tests else "") + "按同样的格式给结论。", rv["session"], "review", batch["id"], runs, held=_held(job, rv, items), given=fresh, **how)
    if data is None:
        data, sid, why = _verdict(job, fresh + (f"\n\n{fixed}" if fixed else ""), "", "review", batch["id"], runs, held=_held(job, rv, items) if fixed else {}, **how)
    if data is None:
        raise questions.Stuck(f"评审没有给出能读的结论：{why}")
    return {**rv, **data, "round": rv.get("round", 0) + 1, "session": sid, "head": head}


def _committed(job, rv: dict, message: str) -> bool:
    """这一轮评审之后，这次修改是不是已经提交过了（提交了、没来得及记账就断了）。"""
    return bool(git.sh(job.wt, "log", "--format=%s", "--fixed-strings", f"--grep={message}", f"{rv.get('head') or 'HEAD'}..HEAD")[1])


def _fix(job, batch: dict, blocking: list[dict]) -> None:
    """把问题按工单交回开发，接着各自原来的会话修。"""
    tickets = {t["id"]: t for t in batch["tickets"]}
    groups: dict[str, list[dict]] = {}
    for b in blocking:
        owner = b.get("ticket") if b.get("ticket") in tickets else next(
            (t["id"] for t in batch["tickets"] if git.within(str(b.get("file", "")).split(":")[0], t["allowed_paths"])), batch["tickets"][-1]["id"])
        groups.setdefault(owner, []).append(b)
    for tid, items in groups.items():
        message = f"{tid}: 改评审指出的问题"
        if _committed(job, batch["review"], message):
            continue
        problem = "评审指出的问题：\n" + "\n".join(f"- {b.get('file', '')} {b['problem']}（违反：{b['violates']}）" for b in items)
        develop.work(job, tickets[tid], message, problem, tickets[tid].get("session", ""))


def run(job, before_change=lambda: None) -> None:
    """评到没有阻断项为止。中断后从上次评到的地方接着来。before_change 在要改代码之前调用（等同时跑的整批门禁跑完）。"""
    while True:
        batch = store.load(job.project, "batches", job.target)
        rv = batch.get("review") or {}
        if rv.get("passed"):
            return
        if rv.get("round") and not rv.get("blocking") and rv.get("head") == git.sh(job.wt, "rev-parse", "HEAD")[1]:
            # 评审通过后结论被作废过（整批门禁没过、交给架构），但代码一行没动：上次的结论还算数，不再评一遍
            store.change(job.project, "batches", job.target, {"review": {**rv, "passed": True}})
            return
        if rv.get("blocking"):
            before_change()
            if rv.get("round", 0) < ROUNDS:
                _fix(job, batch, rv["blocking"])
            elif rv.get("rescued"):
                raise questions.Stuck(f"评审了 {rv['round']} 轮、架构也接手过，仍有问题：\n" + "\n".join(f"- {b['problem']}" for b in rv["blocking"]))
            else:
                message = f"{batch['id']}: 改评审指出的问题"
                if not _committed(job, rv, message):
                    design.rescue(job, "评审了 %d 轮仍有这些问题：\n%s" % (rv["round"], "\n".join(
                        f"- {b.get('file', '')} {b['problem']}（违反：{b['violates']}）" for b in rv["blocking"])), message)
                rv["rescued"] = True
            rv = store.change(job.project, "batches", job.target, {"review": {**rv, "blocking": []}})["review"]
        rv = _review(job, store.load(job.project, "batches", job.target), rv)      # 重新读：架构接手时可能补过要改的旧测试
        if not rv["blocking"]:
            rv["passed"], rv["passed_head"], rv["patches"] = True, rv["head"], git.patches(job.wt, job.cfg["main"])
        else:       # 又有了阻断项：下一轮照常核对上一轮的问题
            rv.pop("passed_head", None)
        store.change(job.project, "batches", job.target, {"review": rv, "review_once": batch.get("review_once", rv["round"] == 1 and bool(rv.get("passed")))})


CHECKS = 2      # 一个需求最多整体检查几次；还有问题就问用户


def check(job) -> None:
    """需求整体检查：全部批次合入后，按验收场景核对一次。有问题的交回设计出修正批次。"""
    project, rid = job.project, job.target
    r = store.load(project, "requirements", rid)
    items = _scenarios(project, rid)
    mine = [b for b in store.every(project, "batches") if b.get("requirement") == rid]
    changed_by = sorted({b["stop"] for b in mine if b.get("stop")}
                        | {x["id"] for x in store.every(project, "requirements") if x["id"] != rid and {b["id"] for b in mine} & set(x.get("follows", []))})
    contracts = sorted({b["contract"] for b in mine if b.get("contract")})
    data, _, why = _verdict(job, "\n\n".join(p for p in [
        f"需求 {rid} 的批次都合入了，做整体检查。它的全部改动：`git diff {r['base']}..HEAD`（里面可能混有同期别的需求的改动，不用管）。",
        f"需求文档：factory/requirements/{rid}.md", f"设计和契约：{'、'.join(contracts)}",
        "各批已经分别评审过，不重新逐行评审。只做两件事：按下面的验收场景逐条核对整个需求做对了没有；查各批之间有没有重复的代码。",
        f"验收场景：\n{_listed(items)}",
        f"这个需求有批次被后来的需求 {'、'.join(changed_by)} 叫停或改过，验收场景里被它取代的部分不算问题。" if changed_by else "", questions.decided(r),
        _running(job) + "照它的输出和验收场景核对。" if job.cfg["run"] else ""] if p), "", "check", rid, bool(job.cfg["run"]), items, {}, later=bool(changed_by or questions.decided(r)))
    if data is None:
        raise questions.Stuck(f"{rid} 的整体检查没有给出能读的结论：{why}")
    if not data["blocking"]:
        store.change(project, "requirements", rid, {"state": "delivered", "delivered": store.now(), "note": ""})
    elif r.get("checks", 0) + 1 >= CHECKS:      # 问用户；用户说接着修，就带着这些问题回去出修正批次，次数重新算
        store.change(project, "requirements", rid, {"findings": data["blocking"], "checks": 0})
        raise questions.Stuck(f"{rid} 整体检查了 {CHECKS} 次仍有问题：\n" + "\n".join(f"- {b['problem']}" for b in data["blocking"]))
    else:
        store.change(project, "requirements", rid, {"state": "confirmed", "findings": data["blocking"], "checks": r.get("checks", 0) + 1})
