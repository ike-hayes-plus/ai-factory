"""整批评审和需求整体检查（规格 5.2、5.3）：一批的工单全做完后评一次，只提阻断项，问题交回开发修，复审接着原会话；
需求有多个批次的，全部合入后按验收场景整体检查一次。"""
import gate
import git
import questions
import records
import session
import store
from stages import design, develop

ROUNDS = 3      # 评审最多几轮；还有问题就交给架构，架构改过再评一次
INLINE = 20000  # 改动不超过这么多字符的，直接放进提示


def _prompt(job, batch: dict) -> str:
    scenarios = store.state(job.project) / "scenarios" / f"{batch.get('requirement')}.md"
    tickets = "\n".join(f"- {t['id']} {t['title']}（允许改：{' '.join(t['allowed_paths'])}）\n" + "\n".join(f"  - {a}" for a in t["acceptance"])
                        for t in batch["tickets"])
    diff = git.sh(job.wt, "diff", f"{job.cfg['main']}...HEAD")[1]
    others = [r["id"] for r in store.every(job.project, "requirements") if batch["id"] in r.get("follows", [])]      # 改过这一批内容的别的需求
    texts = [f.read_text(encoding="utf-8") for f in (store.state(job.project) / "scenarios" / f"{r}.md" for r in others) if f.is_file()]
    return "\n\n".join(p for p in [
        # 改动不大的直接给它，省得它自己再取一遍
        f"评审批次 {batch['id']}。它的全部改动如下，不用再执行 git diff：\n```diff\n{diff}\n```" if len(diff) <= INLINE
        else f"评审批次 {batch['id']}。它的全部改动：`git diff {job.cfg['main']}...HEAD`。",
        f"需求文档：{batch['requirement_doc']}" if batch.get("requirement_doc") else "",
        f"契约：{batch['contract']}" if batch.get("contract") else "",
        f"工单和验收标准：\n{tickets}",
        f"验收场景（开发看不到，按它核对做对了没有）：\n{scenarios.read_text(encoding='utf-8')}" if scenarios.is_file() else "",
        f"这一批的内容后来被需求 {'、'.join(others)} 改过，也要符合它的验收场景；两边冲突的以它为准：\n" + "\n".join(texts) if texts else "",
        f"这一批被需求 {batch['stop']} 叫停了，只留下做完的工单。验收场景里属于没做的那部分已经由 {batch['stop']} 接手，不算这一批的问题。" if batch.get("stop") else "",
        questions.decided(batch),
        f"这是这个需求的最终核对。用 `python3 {session.GATE} run` 把项目运行起来（跑的是项目配的 `{job.cfg['run']}`，最长 {gate.RUN_SECONDS // 60} 分钟，"
        "调用时把 Bash 的超时设成 600000 毫秒），照它的输出和验收场景核对。"
        if batch.get("final") and job.cfg["run"] else "",
    ] if p)


def _verdict(job, prompt: str, resume: str, step: str, name: str, runs: bool) -> tuple[dict | None, str, str]:
    """开一次评审会话要结论。指不出违反了哪一处的不算阻断项，挪进建议。"""
    data, sid, why = session.ask(
        job.wt, prompt, resume=resume, check=lambda d: [] if isinstance(d.get("blocking"), list) else ["blocking 是列表，没有阻断项就给空列表"],
        skill="review", models=job.cfg["models"], tools=session.READ_ONLY + ([f"Bash(python3 {session.GATE} run:*)"] if runs else []),
        limit=records.limit(job.project, step), env={"FACTORY_PROJECT": str(job.project), "FACTORY_JOB": job.id,
                                                     "FACTORY_BATCH" if step == "review" else "FACTORY_REQUIREMENT": name},
        log=store.state(job.project) / "logs" / f"{name}-{step}-{job.id}.log", beat=lambda doing, **more: job.beat(f"评审 {doing}", **more),
        # 和整批门禁同时跑时，那边构建、排队的时间不是这个会话在等，不从它的时限里扣
        waited=(lambda: 0.0) if (store.load(job.project, "jobs", job.id) or {}).get("concurrent") else job.waited,
        record=lambda ok, use: records.add(job.project, step=step, target=name, ok=ok, **use))
    if data:
        real = [b for b in data["blocking"] if isinstance(b, dict) and b.get("problem") and b.get("violates")]
        extra = [b.get("problem") for b in data["blocking"] if isinstance(b, dict) and b not in real]
        for b in real if not resume else []:      # 记下来：哪一处被违反得最多。只记完整通读的那一轮，复审重提的不重复计
            records.add(job.project, step="finding", target=name, violates=b["violates"])
        data = {"blocking": real, "suggestions": [s for s in [*(data.get("suggestions") or []), *extra] if s]}
    return data, sid, why


def _review(job, batch: dict, rv: dict) -> dict:
    """评一轮。复审接着上一轮的会话，接不上就换新会话从头评。返回新的评审状态。"""
    head, runs = git.sh(job.wt, "rev-parse", "HEAD")[1], bool(batch.get("final") and job.cfg["run"])
    job.beat(f"评审第 {rv.get('round', 0) + 1} 轮")
    data, why = None, ""
    # 上次已经通过、整批门禁没过由架构修过的：只看修的这部分，别的上次评过
    fixed = (f"上次评审已经通过（到 {rv['passed_head']}），之后整批门禁没过、由架构修了，修的改动是 `git diff {rv['passed_head']}..HEAD`。"
             "只核对这些修改对不对、有没有带来新的阻断项，别的上次已经评过，不重新通读。") if rv.get("passed_head") and not rv.get("blocking") else ""
    if rv.get("session"):
        data, sid, why = _verdict(job, (fixed or f"开发改完了，改动是 `git diff {rv.get('head')}..HEAD`。只核对上一轮的问题改好没有、修改有没有带来新的阻断项，"
                                  "不重新通读。") + "按同样的格式给结论。", rv["session"], "review", batch["id"], runs)
    if data is None:
        data, sid, why = _verdict(job, _prompt(job, batch) + (f"\n\n{fixed}" if fixed else ""), "", "review", batch["id"], runs)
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
        rv = _review(job, batch, rv)
        if not rv["blocking"]:
            rv["passed"], rv["passed_head"] = True, rv["head"]
        else:       # 又有了阻断项：下一轮照常核对上一轮的问题
            rv.pop("passed_head", None)
        store.change(job.project, "batches", job.target, {"review": rv})


CHECKS = 2      # 一个需求最多整体检查几次；还有问题就问用户


def check(job) -> None:
    """需求整体检查：全部批次合入后，按验收场景核对一次。有问题的交回设计出修正批次。"""
    project, rid = job.project, job.target
    r = store.load(project, "requirements", rid)
    scenarios = (store.state(project) / "scenarios" / f"{rid}.md").read_text(encoding="utf-8")
    mine = [b for b in store.every(project, "batches") if b.get("requirement") == rid]
    changed_by = sorted({b["stop"] for b in mine if b.get("stop")}
                        | {x["id"] for x in store.every(project, "requirements") if x["id"] != rid and {b["id"] for b in mine} & set(x.get("follows", []))})
    contracts = sorted({b["contract"] for b in mine if b.get("contract")})
    data, _, why = _verdict(job, "\n\n".join(p for p in [
        f"需求 {rid} 的批次都合入了，做整体检查。它的全部改动：`git diff {r['base']}..HEAD`（里面可能混有同期别的需求的改动，不用管）。",
        f"需求文档：factory/requirements/{rid}.md", f"设计和契约：{'、'.join(contracts)}",
        "各批已经分别评审过，不重新逐行评审。只做两件事：按下面的验收场景逐条核对整个需求做对了没有；查各批之间有没有重复的代码。",
        f"验收场景：\n{scenarios}",
        f"这个需求有批次被后来的需求 {'、'.join(changed_by)} 叫停或改过，验收场景里被它取代的部分不算问题。" if changed_by else "", questions.decided(r),
        f"用 `{job.cfg['run']}` 把项目运行起来，照验收场景实际核对。" if job.cfg["run"] else ""] if p), "", "check", rid, bool(job.cfg["run"]))
    if data is None:
        raise questions.Stuck(f"{rid} 的整体检查没有给出能读的结论：{why}")
    if not data["blocking"]:
        store.change(project, "requirements", rid, {"state": "delivered", "delivered": store.now(), "note": ""})
    elif r.get("checks", 0) + 1 >= CHECKS:      # 问用户；用户说接着修，就带着这些问题回去出修正批次，次数重新算
        store.change(project, "requirements", rid, {"findings": data["blocking"], "checks": 0})
        raise questions.Stuck(f"{rid} 整体检查了 {CHECKS} 次仍有问题：\n" + "\n".join(f"- {b['problem']}" for b in data["blocking"]))
    else:
        store.change(project, "requirements", rid, {"state": "confirmed", "findings": data["blocking"], "checks": r.get("checks", 0) + 1})
