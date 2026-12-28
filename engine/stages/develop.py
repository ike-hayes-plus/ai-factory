"""做一批里的工单（规格 5.3、5.4，结构 7.10）：一张一张来，写代码、自测、过门禁；没过接着原会话修，修不过交给架构。"""
import hashlib
import re
from collections import Counter
from pathlib import Path

import build
import config
import gate
import git
import questions
import records
import session
import store
from stages import design, requirement

FIXES = 3       # 自己最多修几次
HANDBACKS = 2   # 没做完就停下的工单，架构解决了卡点还给开发，最多来回几次
TOLD = 800      # 做完一张工单时说的话留末尾多少字，给同一批后面的工单看
STOP = re.compile(r"^\W*FACTORY_STOP[:：]\s*(.+?)\W*$", re.M)
ALREADY = re.compile(r"^\W*FACTORY_ALREADY[:：]\s*(.+?)\W*$", re.M)
TOOLS = session.READ_ONLY + session.EDIT
HANDED = ("设计定稿了，现在由你接着写代码：职责换成开发，以现在的规矩和下面的工单为准。前面读过的代码不重新通读，要改的文件改之前再看一眼。"
          "工作间现在是 {wt}，前面出现的别的工作间路径不再用。")


def _prompt(job, batch: dict, t: dict, leftover: bool) -> str:
    rules = session.rules(job.project, job.cfg, "code", t["allowed_paths"], job.wt)
    habits = records.habits(job.project, {n for n, m in job.cfg["modules"].items() if m["role"] == t["role"]})
    before = [x for x in batch["tickets"] if x["status"] == "done" and x["id"] != t["id"]]
    parts = [
        f"执行工单 {t['id']}：{t['title']}",
        f"契约：{batch['contract']}。先读和本工单有关的部分。" if batch.get("contract") else "",
        "同一批前面做完的工单（已提交，用 `git log -p` 看得到改动），它们定下的做法接着用，不另起一套：\n"
        + "\n".join(f"- {x['id']} {x['title']}" + (f"。它说：{x['told']}" if x.get("told") else "") for x in before) if before else "",
        "验收标准：\n" + "\n".join(f"- {a}" for a in t["acceptance"]),
        "不做：\n" + "\n".join(f"- {a}" for a in t["out_of_scope"]) if t.get("out_of_scope") else "",
        questions.decided(batch),
        f"只许改这些路径：{' '.join(t['allowed_paths'])}",
        f"这些已有测试的断言允许改（旧行为本来就要变），改成新行为下同样严的：{' '.join(t['assertions'])}。别的已有断言不许动。" if t.get("assertions") else "",
        f"写代码的规则，照着写，评审按同一份核对：\n\n{rules}" if rules else "",
        f"主分支上模块 {'、'.join(old)} 有本来就没过的检查，另有需求在修：自测报出来的错和本工单的改动没关系的，不用改，改好自己的就结束。" if (old := sorted(requirement.mending(job.project))) else "",
        "最近几张工单反复在检查里报的错，写的时候就避开：\n" + "\n".join(f"- {h}" for h in habits) if habits else "",
        f"写完运行 `python3 {session.GATE}` 自测（{session.PATIENCE}）：规范和静态检查、构建、单元测试一次都查，合入前会拦的这里就看得到。没过就接着改，过了再结束。只能用这个命令跑检查和测试。"
        + session.single(job.cfg, {config.owner(job.cfg, p.rstrip("/")) for p in t["allowed_paths"]}),
        f"要删除或改名的文件：`python3 {session.GATE} delete <路径>…`、`python3 {session.GATE} move <原路径> <新路径>`。",
        f"往登记表、迁移脚本、错误码这类连着编号的里面加新的：编号用 `python3 {session.GATE} number <登记的文件或目录> <前缀>` 取，不看着最大的自己加一：别的批次同时在加。"
        + ("本项目要取号的：" + "；".join(f"`{p}` 前缀 `{v}`" for p, v in job.cfg["numbers"].items()) + "。" if job.cfg["numbers"] else ""),
        f"工单漏列了必须跟着改的文件（要补一行的登记文件、调用处、同一个改动牵动的配置）：先运行 `python3 {session.GATE} claim <路径> <为什么非改它不可>`，"
        "登记上了就能改，评审会核对理由。理由用一句话，不带反引号、引号以外的符号。只为完成本工单，不为顺手改别的。",
        "工作间里有本工单上次没做完的改动，先看 `git diff`，接着做，不从头重写。" if leftover else "",
        "在允许的路径和约束内确实做不了的（要改别处、契约自相矛盾、缺必需的东西），不反复尝试："
        "写清卡在哪和建议的解法，最后单独一行写 `FACTORY_STOP: <一句话原因>`。能解决的错误不许用它。",
        "验收标准在现有代码里已经全部满足的（别的工单或批次做过了），不为了有改动而改：逐条写明在哪个文件哪一行已经满足，"
        "最后单独一行写 `FACTORY_ALREADY: <一句话说明>`，评审会核对。",
    ]
    return "\n\n".join(p for p in parts if p)




class Behind(Exception):
    """没过的都是主分支上已经修好的旧问题：跟上主分支再验，不用改代码。"""


def catch_up(job) -> str:
    """落后了的批次（behind）跟上主分支。没提交的半截改动先收起来，跟上以后放回去（中途断了的，下次接着放）；
    放不回去的留给做它的那张工单，照着重做，返回那份改动。"""
    batch, main, why = store.load(job.project, "batches", job.target), job.cfg["main"], ""
    if not batch.get("behind"):
        return ""
    halfway = store.state(job.project) / "patches" / f"{batch['id']}-behind.patch"
    if git.sh(job.wt, "merge-base", "--is-ancestor", main, "HEAD")[0] != 0:
        git.save_patch(job.wt, halfway)
        count = lambda span: int(git.sh(job.wt, "rev-list", "--count", span)[1])
        rv = batch.get("review") or {}
        before, since = count(f"{main}..HEAD"), count(f"{rv['head']}..HEAD") if rv.get("head") else 0
        why = git.rebase(job.wt, main, lambda files: design.resolve(job, files))
        if rv.get("head") and not why:      # 上一轮评审看到哪一笔，换成变基后的同一笔；变基时少掉的算评审之后的：宁可多修一遍，不当成修过了
            since = max(0, since - (before - count(f"{main}..HEAD")))
            store.change(job.project, "batches", job.target, lambda b: b["review"].update(head=git.sh(job.wt, "rev-parse", f"HEAD~{since}")[1]))
    if lost := git.restore_patch(job.wt, halfway):
        asked = {b.get("ticket") for b in (batch.get("review") or {}).get("blocking") or []}       # 都做完了的，是在改评审指出的问题
        mine = [t for t in batch["tickets"] if any(p.rstrip("/") in lost for p in t["allowed_paths"])] or batch["tickets"][-1:]
        t = next((t for t in batch["tickets"] if t["status"] == "doing"), None) or next((t for t in mine if t["id"] in asked), mine[0])
        halfway.replace(halfway.with_name(f"{t['id']}.patch"))
    if why:
        raise questions.Stuck(f"变基到 {main} 没成：{why}")
    job.cfg = config.load(job.wt)
    store.change(job.project, "batches", job.target, {"behind": False})
    return lost


def gated(job, files: set[str], first: bool = False, still: bool = False, **how) -> tuple[bool, str]:
    """过一次门禁（how 见 gate.check），没过的先分清是不是这一批的问题（blame）：全是主分支上本来就有的，算过了；
    全是主分支上已经修好的，跟上主分支再验（still：别人正在读工作间，动不得，抛出 Behind）。
    那边静态检查本来就没过的，不停在静态检查这一步，接着构建和测试；测试本来就没过的，放行前把为它跳过的下游补验上。"""
    excused: set[str] = set()
    known: set[str] = set()
    while True:
        ok, text = gate.check(job.project, job.wt, files, job=job.id, excused=excused, known=known, **how)
        if ok:
            return True, text
        try:
            old, text = blame(job, files, text, first)
        except Behind:
            if still:
                raise
            job.beat("主分支上已经修好，跟上主分支再验")
            store.change(job.project, "batches", job.target, {"behind": True})
            if lost := catch_up(job):
                return False, f"没过的是主分支上已经修好的问题，跟上了主分支；没提交的改动和新的主分支对不上、放不回去，照着重做：\n{lost[-4000:]}"
            excused, known = set(), set()
            continue
        lint = {k.split()[0] for k in _parts(text) if k.split()[1] == build.LABEL["lint"]}
        tests = {k.split()[0] for k in _parts(text) if k.split()[1] in [build.LABEL[t] for t in gate.TESTS]} if gate.UNTRIED in text else set()
        if not old or lint <= excused and tests <= known:
            return old, text
        excused |= lint
        known |= tests


def blame(job, files: set[str], text: str, first: bool = False) -> tuple[bool, str]:
    """门禁没过、准备去修之前先对照最新的主分支。返回 (是不是全是那边本来就有的错, 交给修的人的报错)。
    全是旧问题的，替用户提一条修复需求，这一批照常往下走；新旧都有的，在报错后面写明哪些不归它。
    最新的那边没有、拉出工作间时的那边有的，是已经修好了的：只剩这种的抛出 Behind，跟上主分支就好。
    first 是头一回没过：报错里提到这次改的文件的，多半就是这次改坏的，先去修，不花时间对照。
    主分支上构建就没过、或测试没真跑起来（编译不过、碰到第一个错就停）的，这一批的改动没法验，由这一批先修好：
    算旧问题放行的，测试报告要证明那边跑过的类、这一批动过的测试都跑到了；没配报告的证明不了。去修主分支的批次，没过的都归它。"""
    project, batch, now = job.project, store.load(job.project, "batches", job.target), _parts(text)
    owner = store.load(project, "requirements", batch.get("requirement") or "") or {}
    bad = {k: build.bad(project, job.wt, *k.split(), job.id) if k.split()[1] in [build.LABEL[t] for t in gate.TESTS] else {} for k in now}
    # 知道是哪几个用例没过的，看它们自己报的错：日志里常带着不相干的连接失败
    broken = any(build.ENVIRONMENT.search("\n".join(bad[k]["faults"].values()) if bad[k].get("faults") else now[k]) for k in now)
    if not now or owner.get("repair") or first and not broken and any(Path(f).name in text for f in files):
        return False, text
    base = git.sh(job.wt, "merge-base", job.cfg["main"], "HEAD")[1]
    there = _there(job, files, now, bad, job.cfg["main"], broken, "original")
    mine = [k for k in now if there[k]["new"]]
    fixed: list[str] = []
    if doubt := {k: now[k] for k in mine if _touched(job, k, base, there[k]["at"])}:
        before = _there(job, files, doubt, bad, base, broken, "before")
        fixed = [k for k in doubt if not before[k]["new"]]
        mine = [k for k in mine if k not in fixed]
    if fixed and not mine:
        raise Behind("、".join(fixed))
    # 主分支上现跑也是同样的错，而那边以前过了、或报的全是环境的错：不是谁的代码，是环境
    if not mine and broken and (any(there[k]["passed"] for k in now) or all(build.ENVIRONMENT.search(line) or records.SUMMARY.search(line) or line.startswith("（") for k in now for line in _errors(now[k]))):
        raise questions.Stuck(f"检查没过，主分支上现跑一遍也是同样的错，像是环境坏了：\n{gate.clip(text, 3000)}", scope="global", passing=True)
    unbuilt = [k.split()[0] for k in now if k not in mine + fixed and (k.split()[1] == build.LABEL["build"] or not _tested(job, k, there[k]["ran"], files))]
    if mine or unbuilt:
        both = sorted({line for k in now if k.split()[0] not in unbuilt for line in there[k]["both"]})
        return False, text + (f"\n\n模块 {'、'.join(unbuilt)} 在主分支上本来就构建不过，或测试没真跑起来（没配测试报告的看不出来），这一批的改动没法验：由你先修好，要改的文件工单没列的补登记。" if unbuilt else "") + (
            "\n\n下面这些是主分支上本来就有的错，不用改，把别的改好就结束：\n" + "\n".join(f"- {line}" for line in both[:20]) if both else "") + (
            f"\n\n这几步没过的是主分支上已经修好的，跟上主分支就好，不用改：{'、'.join(fixed)}" if fixed else "")
    names = {k.split()[0] for k in now}
    requirement.mend(project, names, f"做 {job.target} 时发现的。各模块的报错：\n\n{gate.clip(text)}")
    store.update(store.state(project) / "daily.json", lambda d: d.update(ok=False, bad=sorted({*(d.get("bad") or []), *names})))
    store.change(project, "batches", job.target, lambda b: b.update(inherited=sorted({*(b.get("inherited") or []), *names})))
    return True, text


def _touched(job, step: str, old: str, new: str) -> bool:
    """从 old 到 new，主分支的改动这一步的模块看不看得到；说不清的算看得到。"""
    if old == new:
        return False
    code, out = git.sh(job.project, "diff", "--name-only", "--no-renames", f"{old}..{new}")
    name = step.split()[0]
    return code != 0 or name not in job.cfg["modules"] or build.sees(job.cfg, name, set(out.splitlines()))


def _there(job, files: set[str], now: dict[str, str], bad: dict[str, dict], at: str, fresh: bool, slot: str) -> dict[str, dict]:
    """没过的这些步骤（now）放到主分支（at，见 gate._on_main）上是什么样，每一步：new 有没有那边没有的错，both 两边都有的，ran 那边跑到的类，
    passed 那边以前过了，at 比的是哪个提交。先只重跑没过的那几个用例，说明不了的（不知道是哪几个、只在整套里才没过的）才跑整步。
    结果记在批次的 slot 里，同样的错只对照一次；主分支动了，动不到这个模块的接着用。fresh 是怀疑环境坏了，现跑。"""
    project, kinds = job.project, [build.LABEL[p] for p in build.PICKED]
    commit = git.sh(project, "rev-parse", at)[1]
    known = (store.load(project, "batches", job.target).get(slot) or {}).get("steps") or {}
    steps = {k: v for k, v in known.items() if v.get("at") and not _touched(job, k, v["at"], commit)}
    digest = lambda what: hashlib.sha256("\n".join(what).encode()).hexdigest()[:12]
    # 快测和完整检查按改动挑着跑：换了改动，那边挑中的也不一样，要重新对照
    whole = lambda k: f"{k} {digest(sorted(files))}" if k.split()[1] in kinds else k
    faults = {k: {c: _plain(f) for c, f in (bad[k].get("faults") or {}).items()} for k in now}
    few = lambda k: f"{k} few {digest(f'{c} {f}' for c, f in sorted(faults[k].items()))}"
    rest: dict[str, set[str]] = {}
    for k in now:
        if not fresh and (few(k) in steps or whole(k) in steps):
            continue
        name, label = k.split()
        seen, found = gate.recheck(project, at, name, sorted(faults[k]), files, job.id) if faults[k] and not fresh else ("", None)
        both = sorted(c for c, f in faults[k].items() if found and f and _plain(found.get(c, "")) == f)
        # 拉出工作间时的那边（before）只看是不是早有、已修好的：单跑没重现就按这一批的算，不再为它跑整步
        if found is not None and (slot == "before" or bad[k].get("alone") or len(both) == len(faults[k])):
            steps[few(k)] = {"at": seen, "both": both, "ran": sorted({c.split("#")[0] for c in both})}
        else:
            rest.setdefault(name, set()).add(label)
    if rest:
        seen, text, ran, passed = gate.original(project, at, files, rest, job.id, fresh=fresh)
        said = _parts(text)
        for k in now:
            if k.split()[1] in rest.get(k.split()[0], ()):
                steps.pop(few(k), None)
                steps[whole(k)] = {"at": seen, "said": said.get(k), "ran": ran.get(k, []), "passed": k in passed}       # said 是 None：那边过了
    store.change(project, "batches", job.target, {slot: {"steps": steps}})
    out = {}
    for k in now:
        if few(k) in steps:
            s = steps[few(k)]
            out[k] = {"new": len(s["both"]) < len(faults[k]), "both": s["both"], "ran": s["ran"], "passed": False, "at": s["at"]}
        else:
            s = steps[whole(k)]
            said = s["said"]
            out[k] = {"new": said is None or gate.CUT in now[k] + said or bool(_errors(now[k]) - _errors(said)),
                      "both": list(_errors(now[k]) & _errors(said)) if said is not None else [], "ran": s["ran"], "passed": s["passed"], "at": s["at"]}
    return out


def _tested(job, step: str, there: list[str], files: set[str]) -> bool:
    """没过的这一步，测试是不是真跑过：那边跑到的类、这一批动过的测试文件，这次的报告里都有。静态检查不用。"""
    name, label = step.split()
    if label == build.LABEL["lint"]:
        return True
    here = build.ran(job.project, job.wt, name, label, job.id)
    mine = {Path(f).name.split(".")[0] for f in files if config.TEST_FILE.search(f) and not config.DATA.search(f) and Path(f).name != "conftest.py"
            and config.owner(job.cfg, f) == name and (job.wt / f).is_file()}
    return bool(here) and set(there) <= set(here) and mine <= {w for c in here for w in re.split(r"[./\\]", c)}


def _errors(text: str) -> Counter:
    """报错的那几行和各有几处，去掉数字、内存地址、临时目录和工作间的名字：同一个错在两个工作间里报出来是同一句。"""
    lines = [l.strip() for l in text.splitlines() if records.PROBLEM.search(l)] or [l.strip() for l in text.splitlines()[-5:]]
    return Counter(_plain(l) for l in lines if l)


def _plain(text: str) -> str:
    return re.sub(r"0x[0-9a-fA-F]+|\d+|\btmp[.\-_]?\w{6,}", "#", re.sub(r"\S*/worktrees/[^/\s]+/?|(?<![\w.])(/private)?/(tmp|var/folders)/(\S*/)?", "", text))


def _parts(text: str) -> dict[str, str]:
    """门禁报错按“模块 步骤”拆开。"""
    parts = gate.SECTION.split(text)
    return dict(zip(parts[1::2], parts[2::2]))


def signature(problem: str) -> str:
    """一次失败的特征：每个没过的模块、步骤各取出错的那几行。没过的少了一个也算有进展，不是“同一个错”。"""
    parts = gate.SECTION.split(problem)
    return "\n".join(f"{name}\n{_core(text)}" for name, text in zip(parts[1::2], parts[2::2])) or _core(problem)


def _core(problem: str) -> str:
    """出错的那几行，去掉数字（行号、耗时每次不一样）。"""
    lines = [l for l in problem.splitlines() if re.search(r"error|fail|错|没过|不合规|超出", l, re.I)] or problem.splitlines()[-5:]
    return re.sub(r"\d+", "#", "\n".join(lines[:8]))


def _set(job, tid: str, **fields) -> None:
    def edit(b: dict) -> None:
        next(t for t in b["tickets"] if t["id"] == tid).update(fields)
    store.change(job.project, "batches", job.target, edit)


def work(job, t: dict, message: str, problem: str = "", resume: str = "") -> None:
    """让开发把一张工单做到过门禁并提交。problem 是要它解决的问题，resume 是接着哪次会话。
    自己修不过的交给架构接手一次；没做完就停下的，架构解决卡点后还回来接着做。还不行抛出 Stuck。"""
    with records.ticket(t["id"]):
        _work(job, t, message, problem, resume)


def _last(job, batch: dict, tid: str) -> bool:
    """这一批只剩这张工单，做完整批门禁马上和评审同时跑（deliver.start）。"""
    from stages import deliver
    return all(t["status"] == "done" for t in batch["tickets"] if t["id"] != tid) and deliver.together(job)


def _work(job, t: dict, message: str, problem: str, resume: str, tried: int = 0, handed: int = 0, asked: str | None = None) -> None:
    """tried 是这张工单已经写过几次，handed 是架构解决卡点后还回来过几次，asked 是最初要解决的问题。"""
    tid, batch = t["id"], store.load(job.project, "batches", job.target)
    patch = store.state(job.project) / "patches" / f"{tid}.patch"
    asked = problem if asked is None else asked
    if lost := git.restore_patch(job.wt, patch):
        problem += f"\n上次存下的半截改动打不回去，照着它重做：\n{lost[-4000:]}"
    env = {"FACTORY_PROJECT": str(job.project), "FACTORY_BATCH": batch["id"], "FACTORY_TICKET": tid, "FACTORY_JOB": job.id}
    if soon := not problem and _last(job, batch, tid):
        env["FACTORY_SOON"] = "1"
    design_session = "" if resume or problem else t.get("design_session", "")      # 设计的会话还没交接过：接着它写
    last = ""
    for attempt in range(tried + 1, tried + FIXES + 2):
        prompt = (f"工单 {tid} 还有下面的问题。一次改完，同类问题在本工单的改动里一并查，改完运行 `python3 {session.GATE}` 自测。\n\n```\n{gate.clip(problem)}\n```\n\n"
                  "核对下来不用改文件的（现有代码已经满足、只差补跑一次检查）：该补跑的跑完，写明依据，最后单独一行写 `FACTORY_ALREADY: <一句话说明>`，评审会核对。"
                  + (f"\n\n{questions.decided(batch)}" if attempt == tried + 1 else "") if resume
                  else _prompt(job, batch, t, bool(git.changed(job.wt))) + (f"\n\n要解决的问题：\n{gate.clip(problem)}" if problem else ""))
        go = lambda prompt, resume: session.run(
            job.wt, prompt, skill=t["role"], models=job.cfg["models"], tools=TOOLS, limit=records.limit(job.project, "ticket"), near=t["allowed_paths"],
            env=env, resume=resume, handed=bool(t.get("design_session")), log=store.state(job.project) / "logs" / f"{tid}-{job.id}-{attempt}.log",
            beat=lambda doing, **more: job.beat(f"{tid} {doing}", **more), waited=job.waited)
        try:
            if design_session:
                rc, out, use = go(f"{HANDED.format(wt=job.wt)}\n\n{prompt}", design_session)
                if rc not in (0, 124) and not use.get("tools"):      # 接不上（会话没了、命令行太旧）：照常新开一个
                    design_session, t = "", {**t, "design_session": ""}
                    _set(job, tid, design_session="")
            if not design_session:
                rc, out, use = go(prompt, resume)
            design_session = ""
        except questions.Stuck:     # 命令行用不了、断网太久：半截改动存起来，恢复后接着做
            git.save_patch(job.wt, patch)
            raise
        if broken := (store.load(job.project, "jobs", job.id) or {}).get("environment"):      # 自测时环境坏了：改到一半的留在工作间，修好后接着做
            raise questions.Stuck(broken, scope="global", passing=bool(store.load(job.project, "jobs", job.id).get("passing")))
        t = next(x for x in store.load(job.project, "batches", batch["id"])["tickets"] if x["id"] == tid)      # 会话里可能补登记过文件
        files = set(git.changed(job.wt))
        stop = STOP.findall(out)
        unfinished = bool(stop) or not files or rc != 0      # 开发没说做完：停下了、什么都没写、会话断在半路
        already = ALREADY.findall(out) if rc == 0 and not files and not stop else []
        if already:         # 没有要改的：记下来由评审按现有代码核对，不当成没做完一路升级到用户
            records.add(job.project, step="ticket", batch=batch["id"], ticket=tid, attempt=attempt, ok=True, **use)
            _set(job, tid, session=use["session"], attempts=attempt, already=already[-1])
            return
        if stop:
            ok, problem = False, stop[-1]
        elif not files:
            ok, problem = False, "没有改动任何文件。"
        else:
            job.beat(f"{tid} 过门禁")
            ok, files, made, problem = gate.sync(job.project, job.wt, files, job.id)
            if ok:
                ok, problem = gated(job, files, attempt == 1, allowed=t["allowed_paths"] + made, assertions=t.get("assertions") or [], soon=soon)
            if ok and rc != 0:      # 门禁过了、会话却没正常结束（多半是超时）：不能拿“通过”的清单当问题去修
                ok, problem = False, "上次会话没有正常结束（多半是超时），代码已经过了门禁。逐条核对验收标准做完没有，没做完的接着做，做完就结束。"
        records.add(job.project, step="ticket", batch=batch["id"], ticket=tid, attempt=attempt, ok=ok, files=len(files), **use)
        if ok:
            design.touched(job, files)
            done, why = git.commit(job.wt, message, files)
            if done:
                patch.unlink(missing_ok=True)
                _set(job, tid, session=use["session"], attempts=attempt, told=out.strip()[-TOLD:], already="")
                return
            problem, stop = f"提交失败：{why[-300:]}", [why]
        same = signature(problem) == last
        if stop or same or attempt == tried + FIXES + 1:
            git.save_patch(job.wt, patch)
            why = (f"开发说做不了：{problem}" if stop else f"同一个错连续出现，不再原样重试：\n{gate.clip(problem)}" if same
                   else f"修了 {FIXES} 次仍没过：\n{gate.clip(problem)}")
            why = f"工单 {tid}（{t['title']}）{why}"
            if not unfinished:      # 开发做完了、只是门禁没过：架构改到过就算做完
                design.rescue(job, why, message, patch, tid)
                return
            if handed == HANDBACKS:
                raise questions.Stuck(f"架构已经解决过 {handed} 次卡点，开发接着做又停下了。{why}")
            # 没做完就停下的，解决了卡点不等于做完了：还给开发对照验收标准做完。提交标题不能用工单的，断了重来时会当成做完了
            told = design.rescue(job, why, f"{tid} 接手：解决开发停下的原因", patch, tid, unfinished=True)
            t = next(x for x in store.load(job.project, "batches", batch["id"])["tickets"] if x["id"] == tid)
            left = ("你上次没做完就停下了，架构已经解决了卡点；改了东西的已经提交（用 `git log -p -1` 看，契约改过的重新读）。它说：\n" + told[-TOLD:]
                    + "\n\n接着把这张工单做完，逐条对照验收标准，还没写的都要写出来：\n" + "\n".join(f"- {a}" for a in t["acceptance"])
                    + f"\n\n现在允许改的路径：{' '.join(t['allowed_paths'])}" + (f"\n\n原来要解决的问题也要解决：\n{asked}" if asked else ""))
            return _work(job, t, message, left, use.get("session", "") if rc == 0 else "", attempt, handed + 1, asked)
        last, resume = signature(problem), use.get("session", "") if rc == 0 else ""


def run(job) -> str:
    """把批次里没做完的工单做完，返回 done。每做完一张看一眼：
    用户暂停了就返回 paused；改需求让这一批停下的（结构 7.7），没开始的工单不做了，一张都没留下返回 dropped。"""
    while True:
        batch = store.load(job.project, "batches", job.target)
        if batch.get("stop"):
            batch = store.change(job.project, "batches", job.target, lambda b: b.update(tickets=[t for t in b["tickets"] if t["status"] != "todo"]))
            if not batch["tickets"]:
                return "dropped"
        done = {t["id"] for t in batch["tickets"] if t["status"] == "done"}
        t = next((t for t in batch["tickets"] if t["status"] != "done" and set(t.get("depends_on", [])) <= done), None)
        if t is None:
            if len(done) < len(batch["tickets"]):
                raise questions.Stuck(f"工单之间的依赖成了环，做不下去：{[t['id'] for t in batch['tickets'] if t['status'] != 'done']}")
            return "done"
        if job.paused():
            return "paused"
        message = f"{t['id']}: {t['title']}"
        if not git.sh(job.wt, "log", "--format=%s", "--fixed-strings", f"--grep={message}", f"{job.cfg['main']}..HEAD")[1]:     # 上次提交了、没来得及记账就断了的不重做
            _set(job, t["id"], status="doing")
            work(job, t, message)
        _set(job, t["id"], status="done")
        store.change(job.project, "batches", job.target, {"strikes": 0})     # 有进展：之前被处置的次数不再算连续
