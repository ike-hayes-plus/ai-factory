"""整批评审和需求整体检查（规格 5.1、5.2）：一批的工单全做完后评一次，只提阻断项，问题交回开发修，复审接着原会话；
需求有多个批次的，全部合入后按验收场景整体检查一次。"""
import re
import zlib
from collections import Counter
from pathlib import Path

import config
import evidence
import gate
import git
import questions
import records
import session
import store
from stages import design, develop, requirement

ROUNDS = 3      # 评审最多几轮；还有问题就交给架构，架构改过再评一次
INLINE = 20000  # 改动不超过这么多字符的，直接放进提示


def _running(job) -> str:
    return (f"用 `python3 {session.GATE} run` 把项目运行起来（跑的是项目配的 `{job.cfg['run']}`，最长 {gate.RUN_SECONDS // 60} 分钟，"
            f"{session.PATIENCE}），")


SHOWN = ("运行完会列出页面截图：逐张用 Read 打开看，对照需求、设计和页面规范。"
         "错位、遮挡、溢出、截断、状态缺了、文案不对的是阻断项。结论里加上 `\"shots\": [{\"file\": \"列出来的那个名字\", \"seen\": \"看到了什么\"}]`，每一张都要写。")


def pages(job) -> bool:
    """这一批改到了页面（项目配的 pages）。"""
    return any(config.matches(f, job.cfg["pages"]) for f in git.batch_files(job.wt, job.cfg["main"]))


def runs(job, batch: dict) -> bool:
    """评审要不要把项目运行起来：需求的最后一批，和改到页面的。"""
    return bool(job.cfg["run"] and (batch.get("final") or pages(job)))


def _shots(job, d: dict) -> list[str]:
    """改到页面的：截图有没有，是不是每一张都看过。"""
    there = {f.relative_to(job.wt / gate.SHOTS).as_posix() for f in (job.wt / gate.SHOTS).rglob("*") if ASSET.search(f.name)}
    said = {str(s.get("file") or "").removeprefix(gate.SHOTS + "/") for s in d.get("shots") or [] if isinstance(s, dict) and str(s.get("seen") or "").strip()} if isinstance(d.get("shots") or [], list) else set()
    if not there:
        return ["改到了页面，项目的 run 命令却没有把截图写到 FACTORY_SHOTS：看不到页面，不能算通过"]
    names = Counter(Path(f).name for f in there)
    left = sorted(f for f in there if f not in said and not (names[Path(f).name] == 1 and Path(f).name in said))      # 不同目录里重名的，要写带目录的
    return [f"这些截图还没写看到了什么（shots）：{'、'.join(left[:20])}"] if left else []


def _ticket(t: dict) -> str:
    """一张工单给评审看的样子。"""
    head = f"- {t['id']} {t['title']}（允许改：{' '.join(t['allowed_paths'])}）"
    if t.get("assertions"):
        head += f"\n  - 旧行为要变，允许改断言的旧测试：{' '.join(t['assertions'])}"
    if t.get("already"):
        head += f"\n  - 开发说现有代码已经满足，这次没有改动：{t['already']}。按现有代码和检查记录逐条核对，没满足的是阻断项"
    if t.get("told"):
        head += "\n  - 开发做完时说（它自己说的，不算证据）：" + " ".join(t["told"].split())
    return "\n".join([head, *(f"  - 〔{t['id']}.{n}〕{a}" for n, a in enumerate(t["acceptance"], 1))])


def _scenarios(project: Path, rid: str) -> dict[str, str]:
    """一个需求的验收场景（S）和用户确认时的回答（A）：编号 → 内容。"""
    f = store.state(project) / "scenarios" / f"{rid}.md"
    written, _, answers = (f.read_text(encoding="utf-8") if f.is_file() else "").partition(requirement.ANSWERED)
    return {f"{rid}.{kind}{n}": s.strip() for kind, text in (("S", written), ("A", answers)) for n, s in enumerate(re.split(r"^- ", text, flags=re.M)[1:], 1)}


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
        _extra(job), _checks(job), _tests(job, batch), _undone(job, batch), _gaps(job, batch),
        f"这一批的内容后来被别的需求改过，也要符合它的验收场景；两边冲突的以它为准：\n{_listed(others)}" if others else "",
        f"这一批被需求 {batch['stop']} 叫停了，只留下做完的工单。验收场景里属于没做的那部分已经由 {batch['stop']} 接手，不算这一批的问题。" if batch.get("stop") else "",
        _told(batch, _settled(job.project, mine | others)),
        ("这是这个需求的最终核对。" if batch.get("final") else "这一批改到了页面。") + _running(job) + "照它的输出和验收场景核对。" if runs(job, batch) else "",
        SHOWN if pages(job) and job.cfg["run"] else "",
    ] if p)


CHECKED = 40      # 检查记录最多列几条


def _records(job, every: bool = False) -> list[str]:
    """这一批真跑过的检查，程序记的，先后排好：单个测试每次都列（先没过、后过了，就是复现过），别的一个模块一步只列最近一次。
    列不下时先省掉过了的构建和静态检查：上百个模块各一条，会把测试的记录挤没，评审就当成没跑过。
    every 是一条不落全列出来，核对证据用。"""
    jobs = {j["id"] for j in store.every(job.project, "jobs") if j["kind"] == "batch" and j["target"] == job.target}
    rows: dict = {}
    for n, r in enumerate(records.rows(job.project)):
        if r.get("job") in jobs and r.get("step") in ("lint", "build", "quick", "test", "full", "one", "again") and not r.get("skipped"):
            key = n if every or r["step"] == "one" else (r["module"], r.get("kind") or r["step"])
            rows.pop(key, None)
            rows[key] = (r["step"] in ("lint", "build") and r["ok"], f"{r['at'][5:16]} {r['module']} {records.STEPS[r['step']]}" + (f" {r['case']}" if r.get("case") else "")
                         + ("：没挑到相关的测试，只编译过" if r.get("untried") else "：过了" if r["ok"] else "：没过"))
    listed = list(rows.values())
    spare = 0 if every else len(listed) - CHECKED
    dropped = set(sorted(range(len(listed)), key=lambda n: (not listed[n][0], n))[:max(0, spare)])
    return [text for n, (_, text) in enumerate(listed) if n not in dropped]


def _recorded(job, said: str, given: str) -> bool:
    """评审照抄的检查记录：真有这一次，也确实给它看过。整批门禁同时在跑，记录一直在加，拿现在重列的去比，它抄对了也会对不上。"""
    line = evidence.flat(said).lstrip("-")
    return line in map(evidence.flat, _records(job, every=True)) and line in {evidence.flat(x).lstrip("-") for x in given.splitlines()}


def _checks(job) -> str:
    rows = _records(job)
    return ("这一批跑过的检查，程序记的，不是开发自己说的。要求“跑过、复现过”的验收标准拿它当证据（checked 里写 record，照抄那一行）；"
            + (f"最多列 {CHECKED} 条，更早的、过了的构建和静态检查没列全，没列的不等于没跑；" if len(rows) >= CHECKED else "") +
            "整批门禁另外跑，没过不会合入，不用你管：\n" + "\n".join(f"- {r}" for r in rows)) if rows else ""


def _undone(job, batch: dict) -> str:
    """设计说不用写代码的那几条确认过的需求：由评审核对说得对不对。"""
    said = (store.load(job.project, "requirements", batch.get("requirement", "")) or {}).get("uncovered") or {}
    return "设计说确认的需求里这几条不用做，核对理由成不成立，不成立的是阻断项：\n" + "\n".join(f"- {k}：{why}" for k, why in said.items()) if said else ""


def _gaps(job, batch: dict) -> str:
    """小需求没有单独挑漏：由评审对照用户的原话查。"""
    r = store.load(job.project, "requirements", batch.get("requirement", "")) or {}
    return (f"这是小需求，没有单独挑漏，由你查：对照用户的原话，确认的条目和验收场景漏没漏必须有的情况（边界、出错、和现有行为冲突）。"
            f"漏了、代码也没处理的是阻断项，quote 照抄原话里对应的那句。用户的原话：\n{r['text']}") if r.get("ticket") else ""


MILD = " 没有变松："
OLD = "旧测试."      # 动过的已有测试、构建配置各算一条，编号这样打头、后面跟文件名算出的数


def _kept(job) -> dict[str, str]:
    """本批改过或删掉过原有内容的已有测试、标准结果和构建配置：每个文件一条，评审要各举一段证据说明没有变松。只新增的不算。"""
    rows = [line.split("\t") for line in git.sh(job.wt, "diff", "--numstat", "--no-renames", "--diff-filter=MD", f"{job.cfg['main']}...HEAD")[1].splitlines()]
    old = [f for _, gone, f in (r for r in rows if len(r) == 3) if gone != "0" and (config.TEST_FILE.search(f) or gate.SNAPSHOT.search(f) or gate.BUILD_CONFIG.search(f))]
    return {f"{OLD}{zlib.crc32(f.encode())}": f"{f}{MILD}期望值、准备的数据、标准结果、跑哪些测试，改了的都有需求或契约要求" for f in sorted(old)}


MUTED = re.compile(r"\bnoqa\b|eslint-disable|stylelint-disable|@SuppressWarnings|@SuppressFBWarnings|NOSONAR|NOPMD|@ts-(ignore|expect-error|nocheck)|type:\s*ignore|//\s*nolint|CHECKSTYLE[.:]\s*OFF"
                   r"|#!?\[allow\(|pylint:\s*disable|@Suppress\(|coverage:\s*ignore|pragma: no cover|istanbul ignore|c8 ignore", re.I)
CHECKER = re.compile(r"(^|/)(\.?(eslint|stylelint|prettier|editorconfig|ruff|flake8|pylint|golangci|clippy|rustfmt|checkstyle|pmd|spotbugs|ktlint|detekt|swiftlint)[^/]*|tsconfig[^/]*\.json)$|(^|/)\.github/", re.I)
ASSET = re.compile(r"\.(png|jpe?g|gif|svg|webp|ico|woff2?|ttf|otf|eot|mp[34]|wav|pdf)$", re.I)


def _watched(job) -> list[str]:
    """容易混过去、又不一定错的改动，点名让评审看：新关掉的检查，动过的检查脚本和规则配置，新增的素材。"""
    span, out, muted, at = f"{job.cfg['main']}...HEAD", [], [], ""
    for line in git.sh(job.wt, "diff", "-U0", "--no-renames", span)[1].splitlines():
        if line.startswith("+++ "):
            at = line[4:].removeprefix("b/")
        elif line.startswith("+") and MUTED.search(line):
            muted.append(f"{at} 新关掉了检查：{line[1:].strip()[:160]}")
    commands = "\n".join([*(m[k] for m in job.cfg["modules"].values() for k in ("build", "test", "quick", "full", "lint")), *job.cfg["together"].values(), job.cfg["scope"], job.cfg["affected"], job.cfg["run"]])
    for row in git.sh(job.wt, "diff", "--name-status", "--no-renames", span)[1].splitlines():
        how, _, f = row.partition("\t")
        if CHECKER.search(f) or f.rsplit("/", 1)[-1] in re.findall(r"[\w.-]+\.\w+", commands):
            out.append(f"{f} 是检查用的脚本或规则配置，{'新加的' if how == 'A' else '动过'}")
        elif how == "A" and ASSET.search(f):
            out.append(f"{f} 是新增的素材：来源和许可要说得清")
    out.sort(key=lambda w: w.endswith("说得清"))
    out += muted
    return out[:40] + ([f"另有 {len(out) - 40} 处没列出，看改动时一并留意"] if len(out) > 40 else [])


def _tests(job, batch: dict) -> str:
    """最容易拿来糊弄门禁的：架构接手时改的断言和契约、补登记的文件、关掉的检查。评审逐个核对，不能拿它当借口放宽测试、扩大范围。"""
    rows, more = batch.get("changed_tests") or [], [c for t in batch["tickets"] for c in t.get("claimed") or []]
    parts = [("架构接手时改了这些已有测试的断言，逐个核对理由成不成立、新断言是不是和原来一样严；不成立的是阻断项：\n"
            + "\n".join(f"- {r['file']}：{r['why']}" for r in rows)) if rows else "",
             "本批动过这些已有的测试和构建配置，逐个看改动、各举一段现在的原文（整个删掉的写 gone）。没有依据地变松是阻断项：改期望值迁就代码、提前返回、吞掉断言的异常、换掉用例、少跑测试：\n"
             + _listed(kept) if (kept := _kept(job)) else "",
             "这些新写的，仓库里别处已有同名或一样的，逐个打开对照：能复用而另写一份的是阻断项，只是碰巧同名的不用提：\n" + "\n".join(f"- {s}" for s in same)
             if (same := gate.twins(job.wt, git.sh(job.wt, "merge-base", job.cfg["main"], "HEAD")[1], git.batch_files(job.wt, job.cfg["main"]))) else "",
             "下面这些也要看：没有正当理由关掉检查、放宽规则的，和来路不明的素材、依赖，是阻断项：\n" + "\n".join(f"- {w}" for w in watched) if (watched := _watched(job)) else "",
             f"架构接手时改过契约，核对只是纠正笔误和自相矛盾，没有改变业务规则、对外接口和数据含义；改变了的是阻断项：{batch['contract_changed']}" if batch.get("contract_changed") else "",
             "开发或架构补登记了这些工单漏列的文件，逐个核对是不是完成工单必须改的；顺手改的是阻断项：\n"
             + "\n".join(f"- {c['file']}：{c['why']}" for c in more) if more else ""]
    return "\n\n".join(p for p in parts if p)


def _extra(job) -> str:
    """这一批改到的文件用得上的规则：和开发写的时候看的是同一份。"""
    rules = session.rules(job.project, job.cfg, "review", sorted(git.batch_files(job.wt, job.cfg["main"])), job.wt)
    return f"改到的文件按下面的规则逐条核对，违反的是阻断项：\n\n{rules}" if rules else ""


def _proofs(d: dict) -> dict[str, list[dict]]:
    """每一条给的证据；一条可以给几处，每一处都要站得住。"""
    out: dict[str, list[dict]] = {}
    for c in d["checked"]:
        if isinstance(c, dict):
            out.setdefault(str(c.get("id")), []).append(c)
    return out


def _misjudged(name: str, wrong: dict[str, tuple[str, str]]) -> questions.Stuck:
    """评审说验收场景写错了：由用户定以哪个为准，选一项就算定了，这几条不再问。场景是用户确认过的，不自动按推荐定（business）。"""
    said = "\n".join(f"- 〔{k}〕{text}\n  评审说：{why}" for k, (text, why) in wrong.items())
    return questions.Stuck(said, {
        "title": f"{name} 有 {len(wrong)} 条验收场景可能写错了，以哪个为准", "detail": f"这些验收场景和需求或别的场景矛盾，照着改会改错：\n{said}", "items": sorted(wrong),
        "options": [{"label": "场景写错了，照评审说的", "effect": "按评审指出的核对，代码不用照写错的场景改", "change": False, "note": f"这几条场景写错了，以评审说的为准：\n{said}"},
                    {"label": "场景没错，照原文", "effect": "按场景原文核对，没做到的让开发改", "change": False, "note": f"这几条场景没写错，照原文核对，没做到的是阻断项：{'、'.join(wrong)}"}],
        "recommend": 0, "basis": questions.BASES[2], "reason": "评审对照需求和代码看出来的；两边都不对的，在补充说明里写清应该是什么",
        "cost": "评审再核对一次这几条", "reversible": True, "costs_money": False, "business": True})


def _settled(project: Path, items: dict[str, str]) -> list[dict]:
    """用户答过“验收场景写错了”的决定里，管着 items 的那些。不管当时是哪一批、哪次整体检查问的都算数，同一条不再问；答过几次的以最后一次为准。"""
    said = [d for kind in ("batches", "requirements") for o in store.every(project, kind) for d in o.get("decisions") or [] if d.get("items")]
    last = {k: d for d in sorted(said, key=lambda d: store.order(d["id"])) for k in d["items"] if k in items}
    return [{**d, "items": sorted(k for k, x in last.items() if x["id"] == d["id"])} for d in {x["id"]: x for x in last.values()}.values()]


def _overruled(project: Path, items: dict[str, str]) -> dict[str, set[str]]:
    """用户确认时没照推荐答的：场景是照推荐写的，被这条回答推翻了的归给它，不用再停下来问一遍。回答本身也是要核对的一条。"""
    out = {}
    for rid in dict.fromkeys(k.rpartition(".")[0] for k in items):
        for u in (store.load(project, "requirements", rid) or {}).get("unclear") or []:
            if (said := (u.get("answer") or "").strip()) and said != u["recommend"].strip():
                out |= {k: {s for s in items if s.startswith(f"{rid}.S")} for k, v in items.items() if k.startswith(f"{rid}.A") and v.startswith(f"{u['point']}：{u['question']}")}
    return out


def _told(owner: dict, settled: list[dict]) -> str:
    """owner 自己的决定，加上别处答过、也管着这次要核对的场景的。"""
    own = owner.get("decisions") or []
    return questions.decided({"decisions": own + [d for d in settled if d["id"] not in {x["id"] for x in own}]})


def _waived(proof: dict, k: str, later: dict[str, set[str]], items: dict[str, str]) -> bool:
    """说这一条不归这一批的，归谁要真有：later 是能归给谁（批次、需求、答过的问题）→ 能归给它的是哪几条。
    归给用户确认时的回答的，要引出回答的哪一句（quote）推翻了场景的哪一句（against）：不然什么都能往它身上推。"""
    who = str(proof.get("later") or "").strip()
    if who not in later or not str(proof.get("why") or "").strip() or k not in later[who]:
        return False
    return not re.search(r"\.A\d+$", who) or evidence.within(proof.get("quote"), items[who].rpartition(" → ")[2]) and evidence.within(proof.get("against"), items[k])


def _untested(cfg: dict, k: str, proofs: list[dict]) -> bool:
    """验收场景只引了模块里的实现代码、没引测试：整体检查会要测试，到那时再补就要另出一批，这里就分清是漏写了还是测不了。"""
    files = [str(p.get("file") or "").rsplit(":", 1)[0] for p in proofs if p.get("quote") and not p.get("later")]
    return bool(re.search(r"\.S\d+$", k) and files) and all(config.owner(cfg, f) and not config.TEST_FILE.search(f) and not config.DATA.search(f) and not f.endswith(config.DOCS) for f in files) \
        and not any(p.get("ran") or p.get("record") or str(p.get("untested") or "").strip() for p in proofs)


def _same(proofs: dict[str, list[dict]], items: dict[str, str]) -> list[str]:
    """拿同一段证明内容不同的几条：多半是凑数。验收场景和工单的验收标准说的常是一回事，各算各的。"""
    seen: list[tuple] = []
    out = []
    for k, ps in proofs.items():
        for p in ps:
            what = evidence.flat(p.get("quote") or p.get("gone") or p.get("ran"))      # 检查记录（record）不算：一次检查本来就能说明好几条
            if not what or ".A" in k or k.startswith(OLD) or k not in items:       # 用户的回答说的常是场景里的同一件事
                continue
            where = (".S" in k, p.get("file"))        # 核对过的，行号是原文真正开始的那一行
            other = next((x for w, q, x in seen if w == where and (q in what or what in q) and items[x] != items[k]), "")
            seen.append((where, what, k))
            if other:
                out.append(f"{k} 和 {other} 引的是同一段：各引能单独说明它的那一处（对应的断言、分支、那组参数）")
    return out


def _flaws(job, d: dict, items: dict[str, str], needed: set[str], given: str, base: str, later: dict[str, set[str]], ran: tuple[int, str] | None = None,
           runs: bool = False, shown: bool = False) -> list[str]:
    """评审的结论站不站得住：needed 里每一条都要么有核对得上的证据、要么列成了阻断项；阻断项指的位置和条文要真有。
    given 是交给评审的全部文字，引用的条文在里面找。base 是改动从哪里算起。later 见 _waived。
    runs 是这一轮必须把项目运行起来，shown 是还要逐张看页面截图，ran 是最近一次运行的（退出码, 输出），没运行是 None。"""
    if not isinstance(d.get("blocking"), list) or not isinstance(d.get("checked"), list):
        return ["blocking、checked 都是列表，没有阻断项 blocking 就给空列表"]
    out, blocked = [], _grounded(d["blocking"], items)
    if runs and not ran:
        out.append("还没把项目运行起来：照提示里的命令运行，看过输出再下结论")
    elif runs and ran[0] and not blocked:
        out.append(f"项目运行没成功（退出码 {ran[0]}），不能算通过：是代码的问题就列成阻断项，不是的再运行一次")
    elif shown and ran and not blocked:
        out += _shots(job, d)
    for b in blocked:
        if b.get("file") and (why := evidence.wrong_place(job.wt, job.cfg["main"], b["file"], b.get("missing") is True)):
            out.append(f"阻断项“{b['problem'][:40]}”指的位置不对：{why}")
        if b["violates"] not in items and not evidence.within(b.get("quote"), given) and not evidence.cited(job.wt, b.get("source"), b.get("quote")):
            out.append(f"阻断项“{b['problem'][:40]}”违反的那一条对不上：violates 写条目的编号；违反规范、契约、红线的在 quote 照抄那句原文，原文没给你看过的在 source 写它在哪个文件。确实没有依据的挪到 suggestions")
    proofs, answered = _proofs(d), {k for who, v in later.items() if who.startswith("Q") for k in v}
    for k in sorted(needed - {b["violates"] for b in blocked}):
        for p in proofs.get(k) or [{}]:
            told = re.search(r"\.[SA]\d+$", k)
            if told and str(p.get("wrong") or "").strip() and k not in answered:      # 场景本身写错了：由 _verdict 停下问用户
                continue
            if told and p.get("later"):
                why = "" if _waived(p, k, later, items) else f"later 只能写这一条真归的那个（{'、'.join(w for w in later if k in later[w]) or '现在没有'}），并在 why 里写为什么；归给用户回答（编号带 .A）的还要在 quote 照抄回答里的那一句、against 照抄场景里被它推翻的那一句"
            elif p.get("record"):
                why = "" if _recorded(job, p["record"], given) else f"检查记录里没有“{str(p['record'])[:80]}”这一行，照抄提示里的整行"
            elif p.get("wrong"):
                why = "用户已经答过这一条以哪个为准，照用户的决定核对" if k in answered else "wrong 只用在验收场景上"
            else:
                # 需求的场景说要删掉的，可能前面的批次就删了、已经合入：从需求开工时算起
                since = told and p.get("gone") and (store.load(job.project, "requirements", k.rsplit(".", 1)[0]) or {}).get("base") or base
                why = evidence.unproved(job.wt, p, since, ran[1] if ran and not ran[0] else "")
                f = items[k].split(MILD)[0] if k.startswith(OLD) else ""
                if not why and f and (job.wt / f).is_file() and str(p.get("file") or "").rsplit(":", 1)[0] != f:      # 搬走了、删了的，引搬到的地方或写 gone
                    why = f"要引 {f} 自己现在的原文"
            if why:
                out.append(f"{k} 没核对清楚：{why}")
        if _untested(job.cfg, k, proofs.get(k) or []):
            out.append(f"{k} 只引了实现代码，没有测试：有测试的引测试里的断言；该有而没写的列成阻断项；确实测不了的加上 untested，写为什么")
    return out + _same({k: ps for k, ps in proofs.items() if k in needed}, items)


def _grounded(blocking: list, items: dict[str, str]) -> list[dict]:
    """写明了问题和违反哪一处的才是阻断项。违反的是哪一条，统一成条目的编号。"""
    def item(said: str) -> str:
        m = re.match(r"〔?([\w-]+\.[SA]?\d+)", said)       # 验收场景、验收标准、动过的旧测试
        return m[1] if m and m[1] in items else said
    return [{**b, "violates": item(b["violates"].strip())} for b in blocking
            if isinstance(b, dict) and str(b.get("problem") or "").strip() and isinstance(b.get("violates"), str) and b["violates"].strip()]


def _verdict(job, prompt: str, resume: str, step: str, name: str, runs: bool, items: dict[str, str], held: dict, base: str,
             later: dict[str, set[str]], given: str = "") -> tuple[dict | None, str, str]:
    """开一次评审会话。items 是要核对的全部条目（验收场景、验收标准），held 是以前核对过、现在还站得住的证据；其余的这次都要给证据。
    base、later 见 _flaws。given 是以前给过它的文字（复审接着原会话）。结论由程序核对，不合格的退回去重给。返回 (结论, 会话号, 不合格的原因)。"""
    needed = set(items) - set(held)
    near = sorted(git.batch_files(job.wt, job.cfg["main"])) if step == "review" else ()
    log = store.state(job.project) / "logs" / f"run-{job.id}.log"
    log.unlink(missing_ok=True)         # 只认这一轮运行出来的
    state = store.change(job.project, "jobs", job.id, {"ran": None, "environment": ""})
    prompt += f"\n\n这次要逐条给证据的（checked）：{'、'.join(sorted(needed)) or '没有，checked 给空列表'}"
    if later:
        prompt += f"\n\n验收场景不归这一批的，later 只能写：{'；'.join(f"{k}（限 {'、'.join(sorted(v))}）" for k, v in later.items())}"
    given = "\n".join([given, prompt, session.system("review", str(job.project), near)])

    def ran() -> tuple[int, str] | None:
        code = store.load(job.project, "jobs", job.id).get("ran")
        return None if code is None or not log.is_file() else (code, log.read_text(encoding="utf-8", errors="replace"))

    data, sid, why = session.ask(
        job.wt, prompt, resume=resume, check=lambda d: _flaws(job, d, items, needed, given, base, later, ran(), runs, step == "review" and runs and pages(job)),
        skill="review", models=job.cfg["models"], tools=session.READ_ONLY + ([f"Bash(python3 {session.GATE} run:*)"] if runs else []),
        limit=records.limit(job.project, step), env={"FACTORY_PROJECT": str(job.project), "FACTORY_JOB": job.id,
                                                     "FACTORY_BATCH" if step == "review" else "FACTORY_REQUIREMENT": name},
        log=store.state(job.project) / "logs" / f"{name}-{step}-{job.id}.log", beat=lambda doing, **more: job.beat(f"评审 {doing}", **more),
        # 和整批门禁同时跑时，那边构建、排队的时间不是这个会话在等，不从它的时限里扣
        near=near, waited=(lambda: 0.0) if state.get("concurrent") else job.waited,
        record=lambda ok, use: records.add(job.project, step=step, target=name, ok=ok, **use))
    now = store.load(job.project, "jobs", job.id)
    if now.get("environment") and not (data and data["blocking"]):       # 运行项目时环境坏了：不是代码的问题
        raise questions.Stuck(now["environment"], scope="global", passing=bool(now.get("passing")))
    if data:
        wrong = {c["id"]: c["wrong"] for c in data["checked"] if isinstance(c, dict) and c.get("id") in needed and c.get("wrong")}
        if wrong:
            raise _misjudged(name, {k: (items[k], why) for k, why in sorted(wrong.items())})
        real = _grounded(data["blocking"], items)
        extra = [b.get("problem") for b in data["blocking"] if isinstance(b, dict) and not _grounded([b], items)]
        failed = {b["violates"] for b in real}
        for b in real:
            b["violates"] += f"：{items[b['violates']]}" if b["violates"] in items else ""
            if not resume:      # 记下来：哪一处被违反得最多。只记完整通读的那一轮，复审重提的不重复计
                records.add(job.project, step="finding", target=name, violates=b["violates"])
        data = {"blocking": real, "suggestions": [s for s in [*(data.get("suggestions") or []), *extra] if s],
                "checked": {k: ps for k, ps in {**held, **{k: ps for k, ps in _proofs(data).items() if k in needed}}.items() if k not in failed}}
    return data, sid, why


def _held(job, rv: dict, items: dict[str, str], later: dict[str, set[str]], base: str) -> dict:
    """上一轮的证据里现在还站得住的：条目没变，那段原文还在、文件没动过。引的是测试的，它现在过不过由门禁跑；引的是实现代码的，
    它所在的模块和上游也都没动过才算。其余的复审时重新核对。"""
    touched = set(git.sh(job.wt, "diff", "--name-only", "--no-renames", f"{rv.get('head') or 'HEAD'}..HEAD")[1].splitlines())
    moved = {n for f in touched for n in config.users(job.cfg, f)}

    def stands(k: str, p: dict) -> bool:
        if k.startswith(OLD) and items[k].partition(" 没有变松")[0] in touched:
            return False
        if p.get("later"):
            return _waived(p, k, later, items)
        file = evidence.place(job.wt, p.get("file"))[0]
        n = config.owner(job.cfg, file)
        still = config.TEST_FILE.search(file) or not touched or n and not moved & ({n} | config.upstream(job.cfg, {n}))
        return bool(p.get("file") and file not in touched and still) and not evidence.unproved(job.wt, p, base)
    return {k: ps for k, ps in (rv.get("checked") or {}).items() if k in items and all(stands(k, p) for p in ps)}


def unchanged(job, main: str = "") -> bool:
    """本批的改动和评审通过的那份是不是一样：内容没变（最多随着变基换了位置），之后也没人动过。main 是本批从哪个提交算起，不给就是主分支。"""
    batch = store.load(job.project, "batches", job.target) or {}
    rv = batch.get("review") or {}
    return bool(rv.get("passed_head")) and not rv.get("blocking") and not batch.get("touched") and rv.get("patches") == git.patches(job.wt, main or job.cfg["main"])


def _moved(job, rv: dict) -> str:
    """评审通过后变过基、合冲突或当场修时动过本批改动的：只复审这几个文件。没变过基的是空串。"""
    head, main = rv.get("passed_head"), job.cfg["main"]
    if not head or rv.get("blocking") or git.sh(job.wt, "merge-base", "--is-ancestor", head, "HEAD")[0] != 1:
        return ""
    now, before = git.patches(job.wt, main), rv.get("patches") or {}
    files = " ".join(sorted({f for f in {*now, *before} if now.get(f) != before.get(f)} | set(store.load(job.project, "batches", job.target).get("touched") or [])))
    base = git.sh(job.wt, "merge-base", head, main)[1]
    return (f"上次评审已经通过（到 {head}），之后变基到新的 {main}，合冲突或修门禁时动过这些文件里本批的改动：{files}。"
            f"现在的看 `git diff {main}...HEAD -- {files}`，评过的看 `git diff {base} {head} -- {files}`，主分支新进来的看 `git diff {base} {main} -- {files}`。"
            "只核对两边的功能是不是都留着、动过的地方有没有带来新的阻断项，别的上次已经评过，不重新通读。")


def _outside(job, batch: dict) -> bool:
    """那一批已经合入主分支，可这一批的分支是在那之前拉的，里面还没有它的提交。"""
    names = "|".join(re.escape(x) for x in [batch["id"], *(t["id"] for t in batch["tickets"])])
    return bool(git.sh(job.wt, "log", "-1", "--format=%h", "-E", f"--grep=^({names}): ", f"HEAD..{job.cfg['main']}")[1])


def _review(job, batch: dict, rv: dict) -> dict:
    """评一轮。复审接着上一轮的会话，接不上就换新会话从头评。返回新的评审状态。"""
    head, start = git.sh(job.wt, "rev-parse", "HEAD")[1], runs(job, batch)
    job.beat(f"评审第 {rv.get('round', 0) + 1} 轮")
    data, why = None, ""
    # 上次已经通过、整批门禁没过由架构修过的：只看修的这部分，别的上次评过
    fixed = _moved(job, rv) or (f"上次评审已经通过（到 {rv['passed_head']}），之后整批门禁没过、由架构修了，修的改动是 `git diff {rv['passed_head']}..HEAD`。"
             "只核对这些修改对不对、有没有带来新的阻断项，别的上次已经评过，不重新通读。") if rv.get("passed_head") and not rv.get("blocking") else ""
    tests, fresh = _tests(job, batch), _prompt(job, batch)
    mine = _scenarios(job.project, batch.get("requirement", ""))
    items = {f"{t['id']}.{n}": a for t in batch["tickets"] for n, a in enumerate(t["acceptance"], 1)}
    # 能说不归这一批的：一个需求的场景归它还没交付、或交付了但这一批的分支里还没有的别的批次（它出的、它改过工单的；不止一批的，都合入后还有整体检查）；原需求的还能归取代、叫停它的需求（取代它的需求自己的场景不行）；用户答过写错了的
    undone = lambda r: [b["id"] for b in store.every(job.project, "batches") if r and (b.get("requirement") == r or b["id"] in (store.load(job.project, "requirements", r) or {}).get("follows", []))
                        and b["id"] != batch["id"] and b["state"] != "withdrawn" and (b["state"] != "delivered" or _outside(job, b))]
    later = {x: set(mine) for x in [*undone(batch.get("requirement")), *_others(job, batch), batch.get("stop")] if x}
    for r in _others(job, batch):
        theirs = _scenarios(job.project, r)
        items |= theirs
        for x in undone(r):
            later[x] = later.get(x, set()) | set(theirs)
    # 评过了、自己也把这一条推给别处的批次，不能再推给它：不然两批互相推，谁都没核对
    for x in later:
        proofs = ((store.load(job.project, "batches", x) or {}).get("review") or {}).get("checked") or {}
        later[x] -= {k for k, ps in proofs.items() if any(p.get("later") for p in ps)} if isinstance(proofs, dict) else set()
    items |= mine | _kept(job)
    settled = _settled(job.project, items)
    later |= {d["id"]: set(d["items"]) for d in settled} | _overruled(job.project, items)
    how, held = {"items": items, "later": later, "base": job.cfg["main"]}, _held(job, rv, items, later, job.cfg["main"])
    if rv.get("session"):
        data, sid, why = _verdict(job, (fixed or f"开发改完了，改动是 `git diff {rv.get('head')}..HEAD`。只核对上一轮的问题改好没有、修改有没有带来新的阻断项，"
                                  "不重新通读。") + "".join(f"\n\n{t['id']} 开发说不用改：{t['already']}。按现有代码和检查记录核对，说得不对的照旧是阻断项。" for t in batch["tickets"] if t.get("already"))
                                  + (f"\n\n{told}" if (told := _checks(job)) else "") + (f"\n\n{tests}\n\n" if tests else "") + (f"\n\n{ruled}\n\n" if (ruled := _told({}, settled)) else "") + (_running(job) + "这一轮也要。" + (SHOWN if pages(job) else "") if start else "") + "按同样的格式给结论。", rv["session"], "review", batch["id"], start, held=held, given=fresh, **how)
    if data is None:
        data, sid, why = _verdict(job, fresh + (f"\n\n{fixed}" if fixed else ""), "", "review", batch["id"], start, held=held if fixed else {}, **how)
    if data is None:
        raise questions.Stuck(f"评审没有给出能读的结论：{why}")
    return {**rv, **data, "round": rv.get("round", 0) + 1, "session": sid, "head": head}


def _committed(job, rv: dict, message: str) -> bool:
    """这一轮评审之后，这次修改是不是已经提交过了（提交了、没来得及记账就断了）。变过基、对不上位置的当成没有，宁可再修一遍。"""
    return git.sh(job.wt, "merge-base", "--is-ancestor", rv.get("head") or "HEAD", "HEAD")[0] == 0 and bool(git.sh(job.wt, "log", "--format=%s", "--fixed-strings", f"--grep={message}", f"{rv.get('head') or 'HEAD'}..HEAD")[1])


def _fix(job, batch: dict, blocking: list[dict], failed: str = "") -> None:
    """把问题按工单交回开发，接着各自原来的会话修。failed 是同时跑的整批门禁报的错：交给它提到的那张工单一起修，省下一轮。"""
    tickets = {t["id"]: t for t in batch["tickets"]}
    groups: dict[str, list[dict]] = {}
    for b in blocking:
        owner = b.get("ticket") if b.get("ticket") in tickets else next(
            (t["id"] for t in batch["tickets"] if git.within(str(b.get("file", "")).split(":")[0], t["allowed_paths"])), batch["tickets"][-1]["id"])
        groups.setdefault(owner, []).append(b)
    said = lambda t: sum(failed.count(p.rstrip("/").rsplit("/", 1)[-1]) for p in t["allowed_paths"])
    if failed:
        groups.setdefault(max(batch["tickets"], key=said)["id"], [])
        extra = max(groups, key=lambda tid: said(tickets[tid]))
    for tid, items in groups.items():
        message = f"{tid}: 改评审指出的问题"
        if _committed(job, batch["review"], message):
            continue
        problem = "\n\n".join(p for p in ["评审指出的问题：\n" + "\n".join(f"- {b.get('file', '')} {b['problem']}（违反：{b['violates']}）" for b in items) if items else "",
                                         f"整批门禁也没过，归这张工单的一起修：\n{gate.clip(failed, 6000)}" if failed and tid == extra else ""] if p)
        develop.work(job, tickets[tid], message, problem, tickets[tid].get("session", ""))


def pending(job) -> bool:
    """上次评出的问题还没修：先修，修之前跑门禁、再评一遍都是白做。"""
    rv = store.load(job.project, "batches", job.target).get("review") or {}
    return bool(rv.get("blocking") and not rv.get("fixed"))


def run(job, before_change=lambda: "") -> None:
    """评到没有阻断项为止。中断后从上次评到的地方接着来：阻断项留到下一轮结论出来才换掉，不会因为中断当成通过。
    before_change 在要改代码之前调用：停掉同时跑的整批门禁，返回它已经查出来的错。"""
    while True:
        batch = store.load(job.project, "batches", job.target)
        rv = batch.get("review") or {}
        if rv.get("passed"):
            return
        if unchanged(job):
            # 评审通过后结论被作废过（整批门禁没过、停下等过用户），但本批的改动一行没动，最多换了位置：上次的结论还算数，不再评一遍
            store.change(job.project, "batches", job.target, {"review": {**rv, "passed": True}})
            return
        if pending(job):
            failed = before_change()
            if rv.get("round", 0) < ROUNDS:
                _fix(job, batch, rv["blocking"], failed)
            elif rv.get("rescued"):
                raise questions.Stuck(f"评审了 {rv['round']} 轮、架构也接手过，仍有问题：\n" + "\n".join(f"- {b['problem']}" for b in rv["blocking"]))
            else:
                message = f"{batch['id']}: 改评审指出的问题"
                if not _committed(job, rv, message):
                    design.rescue(job, "评审了 %d 轮仍有这些问题：\n%s" % (rv["round"], "\n".join(
                        f"- {b.get('file', '')} {b['problem']}（违反：{b['violates']}）" for b in rv["blocking"])), message)
                rv["rescued"] = True
            rv = store.change(job.project, "batches", job.target, {"review": {**rv, "fixed": True}})["review"]
        rv = _review(job, store.load(job.project, "batches", job.target), rv)      # 重新读：架构接手时可能补过要改的旧测试
        rv.pop("fixed", None)
        if not rv["blocking"]:
            rv["passed"], rv["passed_head"], rv["patches"] = True, rv["head"], git.patches(job.wt, job.cfg["main"])
        else:       # 又有了阻断项：下一轮照常核对上一轮的问题
            rv.pop("passed_head", None)
        store.change(job.project, "batches", job.target, {"review": rv, **({"touched": []} if rv.get("passed") else {}), "review_once": batch.get("review_once", rv["round"] == 1 and bool(rv.get("passed")))})


CHECKS = 2      # 一个需求最多整体检查几次；还有问题就问用户


def _written(job, base: str, batches: list[dict]) -> list[str]:
    """base 以来这些批次自己提交的、现在还在的文件：工厂的提交说明都以批次或工单编号开头。"""
    mine = "|".join(re.escape(b["id"]) for b in batches)
    code, out = git.sh(job.wt, "log", "--format=", "--name-only", "--no-renames", "-E", f"--grep=^({mine})(-T[0-9]+)?:", f"{base}..HEAD") if mine else (1, "")
    return [] if code else sorted(f for f in set(out.splitlines()) if (job.wt / f).is_file())


def check(job) -> None:
    """需求整体检查：全部批次合入后，按验收场景核对一次。有问题的交回设计出修正批次。
    修完再查时和整批评审的复审一样：上次核对过、引的文件没再动过的场景不重新核对；重复的代码只在上次以后改的文件里查。"""
    project, rid = job.project, job.target
    r = store.load(project, "requirements", rid)
    items = _scenarios(project, rid)
    mine = [b for b in store.every(project, "batches") if b.get("requirement") == rid]
    changed_by = sorted({b["stop"] for b in mine if b.get("stop")}
                        | {x["id"] for x in store.every(project, "requirements") if x["id"] != rid and {b["id"] for b in mine} & set(x.get("follows", []))})
    contracts, settled = sorted({b["contract"] for b in mine if b.get("contract")}), _settled(project, items)
    later = {**{x: set(items) for x in changed_by}, **{d["id"]: set(d["items"]) for d in settled}, **_overruled(project, items)}
    last = r.get("checked") or {}
    if not last or git.sh(job.wt, "merge-base", "--is-ancestor", last["head"], "HEAD")[0]:
        last = {}
    held = _held(job, {"head": last["head"], "checked": {k: ps for k, ps in last["proofs"].items() if last["items"].get(k) == items.get(k)}}, items, later, r["base"]) if last else {}
    files = _written(job, last.get("head") or r["base"], mine)
    data, _, why = _verdict(job, "\n\n".join(p for p in [
        f"需求 {rid} 的批次都合入了，做整体检查。它的全部改动：`git diff {r['base']}..HEAD`（里面可能混有同期别的需求的改动，不用管）。",
        f"这个需求上次查到提交 {last['head']}，当时查出这些问题，已经出了修正批次，先逐条核对改好没有：\n" + "\n".join(f"- {b.get('file', '')} {b['problem']}" for b in last["blocking"])
        + "\n上次核对过、文件没再动过的场景不重看，要核对的列在最后。" if last else "",
        f"需求文档：factory/requirements/{rid}.md", f"设计和契约：{'、'.join(contracts)}",
        "各批已经分别评审过，不重新逐行评审。只做两件事：按验收场景核对整个需求做对了没有；查各批之间、和仓库里已有的有没有重复的代码。两件事都查完再给结论，有几处列几处，不要找到一处就停。",
        f"查重复：这个需求{'上次检查以后' if last else ''}改过的文件都在下面。逐个文件过一遍它新写的类、方法、常量和测试辅助，每个按它做的事（不只按名字）在仓库里搜有没有已经做这件事的，全部过完再下结论：\n" + "\n".join(f"- {f}" for f in files) if files else "",
        f"验收场景：\n{_listed(items)}",
        f"这个需求有批次被后来的需求 {'、'.join(changed_by)} 叫停或改过，验收场景里被它取代的部分不算问题。" if changed_by else "", _told(r, settled),
        _running(job) + "照它的输出和验收场景核对。" if job.cfg["run"] else ""] if p), "", "check", rid, bool(job.cfg["run"]), items, held, r["base"], later)
    if data is None:
        raise questions.Stuck(f"{rid} 的整体检查没有给出能读的结论：{why}")
    store.change(project, "requirements", rid, {"checked": {"head": git.sh(job.wt, "rev-parse", "HEAD")[1], "proofs": data["checked"], "items": items, "blocking": data["blocking"]}})
    if not data["blocking"]:
        store.change(project, "requirements", rid, {"state": "delivered", "delivered": store.now(), "note": ""})
    elif r.get("checks", 0) + 1 >= CHECKS:      # 问用户；用户说接着修，就带着这些问题回去出修正批次，次数重新算
        store.change(project, "requirements", rid, {"findings": data["blocking"], "checks": 0})
        raise questions.Stuck(f"{rid} 整体检查了 {CHECKS} 次仍有问题：\n" + "\n".join(f"- {b['problem']}" for b in data["blocking"]))
    else:
        store.change(project, "requirements", rid, {"state": "confirmed", "findings": data["blocking"], "checks": r.get("checks", 0) + 1})
