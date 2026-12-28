"""架构职责的活（规格 5.4、5.5、5.7，结构 7.5、7.10）：设计、拆任务、分批并由程序校验；落实用户的决定；
接手开发解决不了的问题和合不了的变基冲突。"""
import copy
import posixpath
import re
import statistics
import time
from graphlib import CycleError, TopologicalSorter
from pathlib import Path

import config
import decisions
import evidence
import gate
import git
import questions
import records
import session
import store

NOTES = "factory/design/modules/"        # 每个模块一份的分析笔记（<模块名>.md）：架构读代码得到的结论，后面的需求接着用
NOTES_LONG = 60         # 一份笔记最多几行
TOOLS = session.READ_ONLY + session.EDIT
MISSED = 20     # 漏列的旧测试一次最多列几个
CODING, WHOLE = 3 * 3600, 4 * 3600      # 一批的上限：预计写代码多久、整批多久，秒
ALIKE = 10      # 拿大小相近的几批看多半要多久：再少说明不了问题
USUAL = 4500    # 记录还说明不了时，一批的验收标准最多多少字：两个真实项目三百多批里，过了这个大小，用时和返工都翻倍


def _session(job, prompt: str, step: str, resume: str = "", near=()) -> tuple[int, str, dict]:
    env = {"FACTORY_PROJECT": str(job.project), "FACTORY_BATCH": job.target, "FACTORY_JOB": job.id}
    rc, out, use = session.run(job.wt, prompt, skill="architect", models=job.cfg["models"], tools=TOOLS, limit=records.limit(job.project, step),
                               near=near, env=env, resume=resume, log=store.state(job.project) / "logs" / f"{job.target}-{step}-{job.id}.log",
                               beat=lambda doing, **more: job.beat(f"架构 {doing}", **more), waited=job.waited)
    records.add(job.project, step=step, batch=job.target, ok=rc == 0, **use)
    return rc, out, use


def _allow(job, batch: dict, asked) -> tuple[list[dict], list[str]]:
    """架构接手时要补进白名单的路径（每条写 path 和 why）：返回能补的，和没补成的原因。"""
    grant = store.load(job.project, "requirements", batch.get("requirement", ""))
    ok, bad = [], []
    for a in asked if isinstance(asked, list) else []:
        path, why = (str(a.get(k) or "").strip() for k in ("path", "why")) if isinstance(a, dict) else (str(a), "")
        no = ("要写成 {path, why}，why 写清为什么本来就该由这一批改" if len(why) < 6 else "不许改" if path.startswith(gate.FROZEN) or gate.governs(job.cfg, path)
              else "里面有给会话立规矩的文件，写到具体的文件" if any(gate.governs(job.cfg, f) for f in git.sh(job.wt, "ls-files", "--", path)[1].splitlines())
              else "太宽，写到具体的文件或子目录" if not path.strip("./") or any(git.within(m["path"], [path.rstrip("/")]) for m in job.cfg["modules"].values())
              else "是受保护的路径，用户没有授权" if gate.unauthorized([path], job.cfg, grant)
              else f"一次最多补 {gate.CLAIMS} 个" if len(ok) >= gate.CLAIMS else "")
        if no:
            bad.append(f"{path or a} 没补进白名单：{no}")
        else:
            ok.append({"file": path, "why": why})
    return ok, bad


def rescue(job, problem: str, message: str, patch: Path | None = None, ticket: str = "", unfinished: bool = False) -> str:
    """架构接手一次：改好就提交；改不好就抛出 Stuck，带上它起草的问题。拆工单时漏掉的路径它可以补进白名单，记在 ticket 上（没给就记在最后一张）。
    patch 是开发留下的半截改动，先打回来给它看，没解决再存回去。unfinished 是开发没做完就停下的：只解决卡点，剩下的还给开发。返回它最后说的话。"""
    batch = store.load(job.project, "batches", job.target)
    paths = gate.allowed(batch)
    lost = git.restore_patch(job.wt, patch) if patch else ""
    if lost:
        problem += f"\n\n开发留下的半截改动打不回去，内容是：\n{lost[-3000:]}"
    rules = session.rules(job.project, job.cfg, "code", paths, job.wt)
    rc, out, use = _session(job, "\n\n".join([
        f"批次 {batch['id']} 里开发解决不了下面的问题，交给你接手一次。",
        f"```\n{gate.clip(problem)}\n```",
        "开发没做完就停下了。你只解决卡住它的这件事，解决后工单还给它，对照验收标准把剩下的做完；最后说清你定了什么、改了什么、它接下来该怎么做；查清或实测过、不用改代码的，直接写结论和依据。这张工单的验收标准：\n"
        + "\n".join(f"- {a}" for t in batch["tickets"] if t["id"] == ticket for a in t["acceptance"]) if unfinished else "",
        f"契约：{batch['contract']}。里面的笔误、自相矛盾、和项目检查规则对不上的，不改变业务规则、对外接口和数据含义的可以直接改正。" if batch.get("contract") else "", questions.decided(batch),
        f"写代码的规则，照着写：\n\n{rules}" if rules else "",
        f"本批允许改的路径：{' '.join(paths)}",
        f"要删除或改名文件用 `python3 {session.GATE} delete <路径>…`、`move <原路径> <新路径>`。改完运行 `python3 {session.GATE}` 自测（{session.PATIENCE}）。{session.single(job.cfg)}解决不了的按技能里的格式提一个要用户决定的问题。"]), "rescue", near=paths)
    own, said, words = paths, {}, []
    for again in (True, False):
        reply = {**said, **{k: v for k, v in (session.reply_json(out) or {}).items() if v}}      # 退回去改的那次没再提的，照上次说的算
        allow, refused = _allow(job, batch, reply.get("allow"))
        more = [a["file"] for a in allow]
        # 拆工单时没写明会跟着变的旧测试，也由它补：写明是哪个测试文件、旧断言为什么不成立了，评审逐个核对
        tests = [a for a in reply.get("assertions") or [] if isinstance(a, dict) and str(a.get("why") or "").strip() and any(kind.search(str(a.get("file") or "")) for kind in (config.TEST_FILE, gate.SNAPSHOT, gate.BUILD_CONFIG))
                 and git.within(a["file"], own + more)] if isinstance(reply.get("assertions"), list) else []
        asserted = gate.allowed(batch, key="assertions") + [a["file"] for a in tests]
        draft, paths = reply.get("question"), own + more + ([batch["contract"]] if batch.get("contract") else [])
        if isinstance(draft, dict) and questions.flaws(draft, job.project) and use.get("session"):      # 问题不合格：退回补一次
            _, out, _ = _session(job, f"你提的问题不合格：{'；'.join(questions.flaws(draft, job.project))}。补全后按同样的格式重新给出。", "rescue", use["session"], near=paths)
            draft = (session.reply_json(out) or {}).get("question")
        # 白名单外新建、架构也没补进白名单的文件：由引擎撤掉
        git.discard(job.wt, {f for f, new in git.changed(job.wt).items() if new and not git.within(f, paths)})
        files = set(git.changed(job.wt))
        def edit(b: dict) -> None:
            t = next((t for t in b["tickets"] if t["id"] == ticket), b["tickets"][-1])
            t["allowed_paths"].extend(more)
            t["claimed"] = [*(t.get("claimed") or []), *({**a, "folder": True} for a in allow)]
            t["assertions"] = [*(t.get("assertions") or []), *(a["file"] for a in tests)]
            if batch.get("contract") in files:
                b["contract_changed"] = "；".join(p for p in (b.get("contract_changed"), str(reply.get("contract") or "没说改了什么")) if p)
            b["changed_tests"] = [*(b.get("changed_tests") or []), *({"file": a["file"], "why": a["why"]} for a in tests)]
        if unfinished and not files and not draft and not refused and not lost and rc == 0 and out.strip():      # 解决不了的要提问题；没提也没改代码，是查清或实测过了，还给开发接着做
            if patch:
                patch.unlink(missing_ok=True)
            if more or tests:
                store.change(job.project, "batches", job.target, edit)
            return "\n\n".join([*words, out.strip()])
        if files and not draft:
            ok, files, made, text = gate.sync(job.project, job.wt, files, job.id)
            if ok:
                from stages import develop      # develop 也要用本文件
                ok, text = develop.gated(job, files, allowed=paths + made, assertions=asserted)
            if ok:
                touched(job, files)
                done, why = git.commit(job.wt, message, files)
                if done:
                    if patch:
                        patch.unlink(missing_ok=True)
                    if more or tests or batch.get("contract") in files:
                        store.change(job.project, "batches", job.target, edit)
                    return "\n\n".join([*words, out.strip()])
                text = f"提交失败：{why[-300:]}"
            left = gate.clip(chr(10).join([*refused, text]), 4000)
            if again and use.get("session"):
                said, words = reply, [out.strip()]
                _, out, use = _session(job, f"你改完后门禁还没过：\n\n{left}\n\n把这些也改好，还给开发做的那种也一样：过了门禁才交得回去。上面规定的格式照旧，说过的 allow、assertions 不用再写。",
                                       "rescue", use["session"], near=paths)
                continue
            problem = f"{problem}\n\n架构接手后门禁仍没过：\n{left}"
        break
    git.save_patch(job.wt, patch or store.state(job.project) / "patches" / f"{batch['id']}-rescue.patch")
    # 修不过时提的问题不自动按推荐定：没有新信息，答完多半接着撞同类错
    raise questions.Stuck(problem, {**draft, "repair": True} if isinstance(draft, dict) else None)


def touched(job, files) -> None:
    """记下改过、合过冲突的文件：评审通过以后还记着的，都要复审。光比改动的内容看不出只挪了位置的。
    通过的结论当场作废：留着的话，要等整批门禁、再验都跑完，快合入时才发现要复审，前面的全白跑。"""
    def note(b: dict) -> None:
        b["touched"] = sorted({*(b.get("touched") or []), *files})
        (b.get("review") or {}).pop("passed", None)
    if store.load(job.project, "batches", job.target):
        store.change(job.project, "batches", job.target, note)


def resolve(job, files: list[str]) -> str:
    """变基时自动合不了的冲突交给架构。合好返回空串，否则返回原因。"""
    read = lambda f: (job.wt / f).read_bytes() if (job.wt / f).is_file() else b""
    marked = lambda data: any(line.startswith((b"<<<<<<<", b">>>>>>>")) for line in data.splitlines())
    before = {f: read(f) for f in files}
    records.add(job.project, step="conflict", target=job.target, files=files)
    owner = store.load(job.project, "batches", job.target) or store.load(job.project, "requirements", job.target) or {}
    rc, _, _ = _session(job, "\n\n".join(p for p in [
        "变基到主分支时这些文件有冲突，自动合不了：" + "、".join(files),
        "两边的意图都要保留：读冲突标记两边的内容和各自的提交，改成两边的功能都在的样子，去掉冲突标记。"
        f"两边在业务上互相矛盾、不能都保留的，不要硬合，说明矛盾在哪。只改这几个文件（该删的用 `python3 {session.GATE} delete <路径>`）；不用执行 git add 和接着变基，引擎来做。",
        questions.decided(owner)] if p), "resolve")
    # 顺手改了别的文件的不要：留着没暂存的改动，变基接不下去
    stray = [f for f in git.sh(job.wt, "diff", "--name-only")[1].splitlines() if f.strip() and f not in files]
    if stray:
        git.sh(job.wt, "checkout", "--", *stray)
    # 一边删了一边改了的、二进制的没有冲突标记，光看标记会当成合好了、丢掉一边：没动过的一律不算合好
    left = [f for f in files if rc != 0 or marked(read(f)) or read(f) == before[f]]
    if left:
        return f"和主分支的改动合不到一起：{'、'.join(left)}"
    rc, out = git.sh(job.wt, "add", "--", *files)
    touched(job, files)
    return "" if rc == 0 else f"暂存合好的文件失败：{out[-300:]}"      # 成功时的警告（换行符之类）不算没合好


# ---------- 设计、拆任务、分批 ----------
def ticket_flaws(job, t, where: str, rid: str) -> list[str]:
    if not isinstance(t, dict):
        return [f"{where} 不是对象"]
    strings = lambda v: isinstance(v, list) and all(isinstance(s, str) and s.strip() for s in v)
    roles = session.roles(job.project)
    locked = gate.unauthorized(t["allowed_paths"], job.cfg, store.load(job.project, "requirements", rid)) if strings(t.get("allowed_paths")) else []
    return [f"{where} {why}" for bad, why in (
        (locked, f"的 allowed_paths 碰到了受保护的路径，用户没有授权：{' '.join(locked)}。绕开它；绕不开就问用户，同意的那个选项带上 grant"),
        (not t.get("title"), "缺 title"),
        (t.get("role") not in roles, f"的 role 只能是 {'、'.join(sorted(roles))}"),
        (not strings(t.get("acceptance")) or not t.get("acceptance"), "至少一条 acceptance"),
        (not strings(t.get("allowed_paths")) or not t.get("allowed_paths"), "至少一个 allowed_paths"),
        (strings(t.get("allowed_paths")) and any(p.startswith(gate.FROZEN) for p in t["allowed_paths"]), "的 allowed_paths 不能包含需求、设计文档和项目配置"),
        (not strings(t.get("out_of_scope", [])), "的 out_of_scope 是字符串列表"),
        (not strings(t.get("assertions") or []), "的 assertions 是字符串列表"),
        (any("（" in str(p) for k in ("allowed_paths", "assertions") if strings(t.get(k) or []) for p in t.get(k) or []), "的 allowed_paths、assertions 只写路径，说明写进 acceptance：门禁拿整串去对文件，带了说明就对不上"),
        (not strings(t.get("provides") or []), "的 provides 是字符串列表"),
    ) if bad]


def _assumed(plan: dict, a: dict) -> dict | None:
    """这条假设由哪张工单先验证（batch 是本次第几批，或 revise 里的批次号）；对不上的是 None。"""
    try:
        at, n = a["batch"], a["ticket"]
        b = next(rv for rv in plan["revise"] if rv["batch"] == at) if isinstance(at, str) else plan["batches"][at] if at >= 0 else {}
        return b["tickets"][n] if n >= 0 else None
    except (KeyError, IndexError, TypeError, StopIteration):
        return None


def missed(job, tickets: list[dict]) -> str:
    """给架构的提醒：提到了要改的文件、却没列进工单的已有测试。多半要跟着改，是拆工单时最容易漏的。"""
    # 连所在的目录都没有的：要么是新建的，要么写错了，开发会照错的路径另写一份
    odd = sorted({p for t in tickets for p in t["allowed_paths"] if not (job.wt / p).exists() and not (job.wt / p.rstrip("/")).parent.is_dir()})
    strange = f"这些 allowed_paths 连所在的目录都还没有，核对是要新建的，还是路径写错了：{'、'.join(odd[:MISSED])}\n\n" if odd else ""
    found = gate.followers(job.wt, job.cfg, tickets)
    if not found:
        return strange.strip()
    own = lambda test: any(f.rsplit("/", 1)[-1].split(".")[0].lower() in test.lower() for f in found[test])      # X 的测试 XTest 最可能要改，排前面
    rows = sorted(found, key=lambda test: (not own(test), test))
    return (strange + "下面这些已有测试提到了要改的文件，却没列进任何工单。会跟着变的补进那张工单的 allowed_paths（断言要改的同时写进 assertions），"
            "不受影响的不用补：\n" + "\n".join(f"- {test}（{'、'.join(found[test])}）" for test in rows[:MISSED])
            + (f"\n另有 {len(rows) - MISSED} 个没列出，用文件名搜得到" if len(rows) > MISSED else ""))


def only_changes(tickets: list[dict]) -> str:
    """提醒之后怎么回：只交改动，整份重写又慢又容易改错别处。"""
    return ("\n\n只给要改的，不重写整份结论，最后给一个 JSON（没有要改的，fix 给空列表）：\n"
            '{"fix": [{"ticket": 0, "add": ["要补进 allowed_paths 的"], "remove": ["写错了、要去掉的"], "assertions": ["要补进 assertions 的"]}]}\n'
            "ticket 是下面的编号：\n" + "\n".join(f"- {n} {t['title']}" for n, t in enumerate(tickets)))


def amended(tickets_of):
    """把 only_changes 要来的改动并进原来的结论（session.ask 的 amend）。tickets_of 从结论里按同样的次序取出工单。给的是整份结论的，直接用它；编号对不上的返回 None。"""
    def merge(data: dict, reply: dict) -> dict | None:
        if "fix" not in reply:
            return reply
        new = copy.deepcopy(data)
        tickets = dict(enumerate(tickets_of(new)))
        try:
            for f in reply["fix"]:
                t, gone = tickets[f["ticket"]], f.get("remove") or []
                t["allowed_paths"] = list(dict.fromkeys([p for p in t["allowed_paths"] if p not in gone] + (f.get("add") or [])))
                t["assertions"] = list(dict.fromkeys([*(t.get("assertions") or []), *(f.get("assertions") or [])]))
        except (KeyError, TypeError, AttributeError):
            return None
        return new
    return merge


def _room(project: Path) -> int:
    """一批最多多少活（records.work）：照项目自己的记录，再大就多半做不进 WHOLE、或写代码超过 CODING。记录说明不了的用 USUAL。"""
    done = records.sizes(project)
    if len(done) < ALIKE:
        return USUAL
    late = next((done[i][0] for i in range(len(done) - ALIKE + 1) if statistics.median(d[1] for d in done[i:i + ALIKE]) > WHOLE), USUAL)
    return min(late, round(CODING * sum(d[0] for d in done) / max(1, sum(d[2] for d in done))))


THIN = 80       # 设计文档去掉空白后至少几个字：再短的等于没写


def _uncovered(job, plan: dict, batches: list) -> list[str]:
    """用户确认过的每一条，都要有工单做，或写明为什么不用做；每张工单都要说清做的是哪几条。没人做的条目、和需求无关的工单，写代码之前就拦住。"""
    r = store.load(job.project, "requirements", job.target)
    if r.get("findings"):       # 整体检查交回来的：做的是查出的问题
        return []
    from stages import requirement
    known = requirement.points(r)
    tickets = [(f"第 {i} 批第 {n} 张工单", t) for i, b in enumerate(batches) if isinstance(b, dict) for n, t in enumerate(b.get("tickets") or []) if isinstance(t, dict)]
    revised = [t for rv in plan.get("revise") or [] if isinstance(rv, dict) for t in rv.get("tickets") or [] if isinstance(t, dict)]      # 可能是别的需求的批次：编号对不上不算错
    said = lambda t: {str(c) for c in t["covers"]} if isinstance(t.get("covers"), list) else set()
    skipped = plan.get("uncovered") if isinstance(plan.get("uncovered"), dict) else {}
    out = [f"{where} 的 covers 写它做的是哪几条确认的需求（{'、'.join(known)}）" for where, t in tickets if not said(t) or said(t) - set(known)]
    left = [k for k in known if not any(k in said(t) for t in [*(t for _, t in tickets), *revised]) and not str(skipped.get(k) or "").strip()]
    return out + ([f"没有工单做这几条：{'、'.join(left)}。补上工单；确实不用写代码的，写进 uncovered 并说明为什么"] if left else [])


def _places(cfg: dict, b) -> set[str]:
    """这一批的工单写着要改哪些代码（文件或目录）。文档、数据和配置、程序发编号的、整理命令写的不算：那些谁都会去补一行，撞上了程序合得了。"""
    paths = {p.rstrip("/") for t in (b.get("tickets") or [] if isinstance(b, dict) else []) if isinstance(t, dict) and isinstance(t.get("allowed_paths"), list)
             for p in t["allowed_paths"] if isinstance(p, str) and p.strip()}
    written = [f for m in cfg["modules"].values() for f in m["sync_files"]]
    return {p for p in paths if not p.lower().endswith(config.DOCS) and not config.DATA.search(p) and not git.within(p, list(cfg["numbers"])) and not config.matches(p, written)}


def _together(cfg: dict, batches: list, most: int) -> tuple[list[list[int]], list[tuple[int, int]], dict]:
    """会改到同一处代码的几批该怎么合：(该合成一批的几组, 合不了又没写先后的（后一批, 前一批）, 每两批撞在哪)。
    合起来的活超过 most、或合了会和中间的批次互相等的，不合，但要一个等一个。"""
    places, size = [_places(cfg, b) for b in batches], [records.work(b) if isinstance(b, dict) else 0 for b in batches]
    needs = [{d for d in (b.get("depends") or [] if isinstance(b, dict) else []) if isinstance(d, int) and 0 <= d < i} for i, b in enumerate(batches)]
    met = {(i, j): same for i in range(len(batches)) for j in range(i)
           if (same := sorted({min(x, y, key=len) for x in places[i] for y in places[j] if git.within(x, [y]) or git.within(y, [x])}))}
    at = list(range(len(batches)))      # 每批归哪一组，用组里最前那批的序号

    def circular(at: list[int]) -> bool:
        waits: dict[int, set[int]] = {}
        for i, before in enumerate(needs):
            waits.setdefault(at[i], set()).update(at[d] for d in before if at[d] != at[i])
        try:
            TopologicalSorter(waits).prepare()
        except CycleError:
            return True
        return False
    for i, j in met:
        merged = [at[j] if g == at[i] else g for g in at]
        if at[i] != at[j] and sum(n for n, g in zip(size, merged) if g == at[j]) <= most and not circular(merged):
            at = merged
    groups = [[i for i, g in enumerate(at) if g == n] for n in sorted(set(at))]

    def after(i: int, j: int) -> bool:
        return j in needs[i] or any(after(d, j) for d in needs[i])
    return [g for g in groups if len(g) > 1], [(i, j) for i, j in met if at[i] != at[j] and not after(i, j)], met


def _apart(job, batches: list, most: int) -> list[str]:
    """会改到同一处代码的工单放同一批，太大了才拆成几批、一个等一个：分开做的要各自评审、检查、合入一遍，还会在合入时撞上。
    太大看有多少活，不看几张工单：拆得再细也不会因为张数被退回。两种退回用同一个上限，照着改不会来回：该合的合完不超，超了的拆开后不再要求合。"""
    groups, loose, met = _together(job.cfg, batches, most)
    said = lambda pairs: "、".join(list(dict.fromkeys(p for k in pairs for p in met.get(k, [])))[:3])
    own = "；其实改的不是同一处的，把 allowed_paths 写到具体文件"
    out = [f"第 {'、'.join(map(str, g))} 批会改到同一处代码（{said([(i, j) for i in g for j in g])}），合起来也不大：合成一批，工单照样分几张{own}" for g in groups]
    out += [f"第 {i} 批太大：验收标准合计 {n} 字，最多 {most} 字，再大多半做不进 {WHOLE // 3600} 小时。按自然的边界拆成几批，会改到同一处代码的写先后"
            for i, b in enumerate(batches) if isinstance(b, dict) and len(b.get("tickets") or []) > 1 and (n := records.work(b)) > most]
    return out + [f"第 {i} 批和第 {j} 批会改到同一处代码（{said([(i, j)])}），合起来又太大：第 {i} 批的 depends 写上 {j}，不同时做{own}" for i, j in loose]


def _interface(text: str) -> str:
    """接口的写法统一：大小写、空格、路径参数叫什么、末尾的斜杠不算不同。"""
    return re.sub(r"\s+", " ", re.sub(r"\{[^{}]*\}|(?<=/):\w+", "{}", text)).strip().rstrip("/").casefold()


def _provided(tickets) -> dict[str, str]:
    """这些工单要新增的接口和公共类（provides）：统一写法 → 原文。"""
    return {_interface(p): p for t in tickets or [] if isinstance(t, dict) and isinstance(t.get("provides"), list) for p in t["provides"] if isinstance(p, str) and p.strip()}


def _duplicated(job, plan: dict, batches: list) -> list[str]:
    """要新增的接口，别的没做完的批次、或本次的另一批已经要做了：两边各写一份，合入时才撞上。"""
    mine = [(f"第 {i} 批", _provided(b.get("tickets"))) for i, b in enumerate(batches) if isinstance(b, dict)]
    mine += [(f"{rv.get('batch')} 改后", _provided(rv.get("tickets"))) for rv in plan.get("revise") or [] if isinstance(rv, dict)]
    gone = {rv.get("batch") for rv in plan.get("revise") or [] if isinstance(rv, dict)} | set(plan.get("stop") or [])
    out, seen = [], {}
    for where, p in mine:
        out += [f"{where}和{seen[k]}都要新增 {p[k]}：只留一处做，另一处 depends 它、直接用" for k in p if k in seen]
        seen.update({k: where for k in p})
    for b in store.every(job.project, "batches"):
        if b["state"] not in ("delivered", "withdrawn") and b["id"] not in gone:
            theirs = _provided(b.get("tickets"))
            out += [f"{where}要新增的 {p[k]}，没做完的批次 {b['id']}（{b.get('title', '')}）已经在做：不另写一份，从 provides 去掉，depends 写上 {b['id']}，照它的契约 {b.get('contract', '')} 直接用；"
                    "它的不够用就写成在它上面加，确实是两样东西的换个名字" for where, p in mine for k in p if k in theirs]
    return out


def _unproved(job, plan: dict) -> list[str]:
    """工单要靠现有的东西才做得成的，附上代码或配置里的原文，程序核对真有：凭文档、笔记、名字猜出来的能力，做到一半才发现没有。"""
    relies = plan.get("relies")
    if not isinstance(relies, list) or not all(isinstance(r, dict) and str(r.get("what") or "").strip() for r in relies):
        return ["relies 是列表，每项写 what（靠现有的什么能力）、file 和 quote（在哪份代码或配置里，照抄那一段原文）；不靠现有的东西就给空列表"]
    out = []
    for r in relies:
        if evidence.outside(job.project, job.cfg, r.get("file"), r.get("quote")):
            continue
        rel = evidence.place(job.wt, r.get("file"))[0]
        why = ("" if rel and not rel.startswith(evidence.OURS) and not rel.lower().endswith(config.DOCS) and evidence.cited(job.wt, rel, r.get("quote"))
               else "文档和笔记证明不了现在真是这样，引代码或配置" if rel and (rel.startswith(evidence.OURS) or rel.lower().endswith(config.DOCS)) and (job.wt / rel).is_file()
               else f"{r.get('file') or '（没写文件）'} 里没有引的这段原文")
        out += [f"relies“{r['what']}”：{why}。现在其实没有的，加工单先补上；这里证实不了的，挪到 assumptions 让开发先验证"] if why else []
    return out


def _plan_flaws(job, plan: dict) -> list[str]:
    """程序校验设计的产出：字段齐全、依赖成立、批次大小、只动了设计文档。"""
    if plan.get("questions"):       # 有要用户定的：这一次只提问题
        return [f"第 {i} 个问题：{'；'.join(questions.flaws(q, job.project))}" for i, q in enumerate(plan["questions"]) if not isinstance(q, dict) or questions.flaws(q, job.project)] \
            if isinstance(plan["questions"], list) else ["questions 是列表"]
    out, known = [], {b["id"]: b for b in store.every(job.project, "batches") if b["state"] != "withdrawn"}
    batches = plan.get("batches") if isinstance(plan.get("batches"), list) else []
    if not batches and not plan.get("revise"):
        out.append("batches 至少一个")
    for i, b in enumerate(batches):
        tickets = b.get("tickets") if isinstance(b, dict) and isinstance(b.get("tickets"), list) else []
        if not tickets or not b.get("title"):
            out.append(f"第 {i} 批要有 title 和至少一张工单")
        if not all(d in known if isinstance(d, str) else isinstance(d, int) and 0 <= d < i for d in (b.get("depends") or [] if isinstance(b, dict) else [])):
            out.append(f"第 {i} 批的 depends 只能是前面批次的序号或已有的批次号")
        for n, t in enumerate(tickets):
            out += ticket_flaws(job, t, f"第 {i} 批第 {n} 张工单", job.target)
            if isinstance(t, dict) and not all(isinstance(d, int) and 0 <= d < n for d in t.get("depends_on") or []):
                out.append(f"第 {i} 批第 {n} 张工单的 depends_on 只能是本批前面工单的序号")
    for a in plan.get("assumptions") if isinstance(plan.get("assumptions"), list) else [None]:
        if not (isinstance(a, dict) and str(a.get("what") or "").strip() and _assumed(plan, a)):
            out.append("assumptions 是列表，每项写 what（没验证过的假设）和 batch、ticket（本次第几批，或 revise 里的批次号；第几张工单先验证它）；没有就给空列表")
    out += _unproved(job, plan)
    for rv in plan.get("revise") or []:
        b = known.get(rv.get("batch")) if isinstance(rv, dict) else None
        if not b or b["state"] not in ("waiting", "ready") or any(t["status"] != "todo" for t in b["tickets"]) or b.get("revising", job.target) != job.target:
            out.append(f"revise 只能改还没开工的批次：{rv.get('batch') if isinstance(rv, dict) else rv}")
        else:
            out += [f for n, t in enumerate(rv.get("tickets") or [None]) for f in ticket_flaws(job, t, f"{b['id']} 改后的第 {n} 张工单", job.target)]
    out += [f"stop 只能停进行中的批次：{s}" for s in plan.get("stop") or [] if s not in known or known[s]["state"] not in ("running", "held")]
    doc = str(plan.get("design_doc") or "")
    if not doc.startswith("factory/design/") or not (job.wt / doc).is_file():
        out.append("design_doc 要是 factory/design/ 下已经写好的文件")
    elif len(re.sub(r"\s+", "", (job.wt / doc).read_text(encoding="utf-8", errors="replace"))) < THIN:
        out.append(f"{doc} 几乎是空的：改哪些模块、数据怎么流、接口契约写进去，开发和评审都照它")
    old = plan.get("obsolete") or []
    if not isinstance(old, list) or not all(isinstance(f, str) and git.within(f, ["factory/design"]) and f == posixpath.normpath(f) and f != doc and (job.wt / f).is_file() for f in old):
        out.append("obsolete 是要删掉的设计文档（factory/design/ 下已有的、不是这次的 design_doc）；没有就不写")
    else:
        open_ = {x["id"] for x in store.every(job.project, "requirements") if x["state"] not in ("delivered", "withdrawn")}      # 批次都交付了、整体检查还没做的，也还要看
        out += [f"{b['contract']} 不能删：没做完的批次 {b['id']} 还照它做" for b in store.every(job.project, "batches")
                if b["state"] != "withdrawn" and (b["state"] != "delivered" or b.get("requirement") in open_) and b.get("contract") in old
                and b["id"] not in [rv.get("batch") for rv in plan.get("revise") or [] if isinstance(rv, dict)]]
    out += _uncovered(job, plan, batches)
    out += _duplicated(job, plan, batches)
    out += _apart(job, batches, _room(job.project))
    out += [f"只许改 factory/design/ 下的文件，{f} 不行" for f in git.changed(job.wt) if not f.startswith("factory/design/")]
    return out


def plan(job, document: str) -> bool:
    """做一个需求的设计。要用户定的技术决策先进池、返回 False，等答完接着原会话做；否则把校验合格的计划记下、设计文档提交，返回 True。"""
    project, rid = job.project, job.target
    r = store.load(project, "requirements", rid)
    if r.get("plan"):       # 上次做完设计、还没建批次就断了
        return True
    doc, papers = f"factory/requirements/{rid}.md", lambda x: f"factory/requirements/{x['id']}.md"
    # 用户不做了的需求，文档从主分支删掉：留着的话，后面的会话会当成已有的功能
    dropped = [x for x in store.every(project, "requirements") if x["state"] == "withdrawn"]
    if gone := {papers(x) for x in dropped if (job.wt / papers(x)).is_file()}:
        for f in gone:
            (job.wt / f).unlink()
        git.commit(job.wt, f"{rid}: 删掉不做了的需求的文档", gone)
    if not (job.wt / doc).is_file() or (job.wt / doc).read_text(encoding="utf-8") != document:      # 撤回后改了回答的，文档跟着改
        store.write_text(job.wt / doc, document)
        git.commit(job.wt, f"{rid}: 需求文档", {doc})
    if r.get("ticket") and not r.get("findings") and not ticket_flaws(job, r["ticket"], "ticket", rid):      # 小需求：工单已经有了，不开设计会话；确认前项目配置变了、不再合格的照常设计
        store.change(project, "requirements", rid, {"plan": {"design_doc": "", "batches": [{"title": r["title"], "tickets": [r["ticket"]]}], "assumptions": [], "stamp": store.now()}})
        return True
    unfinished = [b for b in store.every(project, "batches") if b["state"] not in ("delivered", "withdrawn")]
    docs = [f for f in git.sh(job.wt, "ls-files", "--", "factory/design/")[1].splitlines() if not f.startswith(NOTES)]
    undone = [x for x in dropped if x.get("design_doc") in docs]
    touched = [m for m in r.get("modules", []) if m in job.cfg["modules"]] or list(job.cfg["modules"])

    def busy(b: dict) -> str:       # 只列这个需求碰得到的模块里的，和不归模块的：批次多时全列太长
        paths = sorted({p for t in b["tickets"] for p in t.get("allowed_paths", []) if config.owner(job.cfg, p.rstrip("/")) in (None, *touched)})
        new = list(_provided(b["tickets"]).values())
        return (f"\n  要改：{' '.join(paths)}" if paths else "") + (f"\n  要新增：{'；'.join(new)}" if new else "")
    news = "\n\n".join(p for p in [
        "这些需求用户不做了，设计文档里专为它们写的内容删掉（整份都是的写进 obsolete）：\n" + "\n".join(f"- {x['id']} {x.get('title', '')}：{x['design_doc']}" for x in undone) if undone else "",
        decisions.told(project), questions.decided(r),
        "这个需求的批次都交付了，整体检查发现下面的问题，出修正批次。同类的问题在这个需求的全部改动里先查一遍，还有的一起修，不留到下一轮：\n" + "\n".join(f"- {f.get('file', '')} {f['problem']}（违反：{f['violates']}）" for f in r["findings"])
        if r.get("findings") else "",
        "未完成的批次：\n" + "\n".join(f"- {b['id']} {b.get('title', '')}（{b['state']}）：" + "；".join(f"{t['title']}[{t['status']}]" for t in b["tickets"]) + busy(b)
                                    for b in unfinished) if unfinished else ""] if p)
    rules = session.rules(project, job.cfg, "design", [job.cfg["modules"][m]["path"] for m in touched], job.wt)
    notes = [f for f in (f"{NOTES}{m}.md" for m in touched) if (job.wt / f).is_file()]
    was = store.load(project, "requirements", r.get("redo") or "") or {}
    fresh = "\n\n".join(p for p in [
        f"给需求 {rid} 做设计、拆任务、分批。需求文档（{doc}）的内容：\n{document}",
        config.overview(job.cfg, roles=True, focus=[m for m in r.get("modules", []) if m in job.cfg["modules"]]),
        f"设计要守的规则：\n\n{rules}" if rules else "",
        "这是修主分支上没过的检查：同一个模块没过的地方放进一张工单，工单过门禁时整个模块都要过。" if r.get("repair") else "",
        "已有的设计文档（同一块功能的就地改成最终样子，不另建）：" + "、".join(docs) if docs else "",
        f"这是回头改已交付的 {was['id']}：原需求 {papers(was)}" + (f"，原设计 {was['design_doc']}" if was.get("design_doc") in docs else "") + "。先弄清上次为什么没做对。" if was else "",
        "以前分析这些模块留下的笔记，先读它，和代码对不上的以代码为准：" + "、".join(notes) if notes else "",
        f"这个需求新加的模块（用户已同意；目录由工单建出来，建全后引擎写进 factory.toml，工单不用改它）：\n{r['new_modules']}" if r.get("new_modules") else "",
        f"一批的验收标准合计最多约 {_room(project)} 字，再大多半做不进 {WHOLE // 3600} 小时；几张工单不限。",
        f"开发跑得了的检查只有工厂的自测（静态检查、构建、快测）{'，和单跑一个测试' if session.single(job.cfg) else '，不能单跑某一个测试'}；起服务、连外部环境、跑没列的命令都做不了，验收标准不要求这些。",
        f"开发职责（工单的 role 从这里选）：{'、'.join(sorted(session.roles(job.project)))}", news] if p)
    data, drafts = None, lambda d: [t for b in [*(d.get("batches") or []), *(d.get("revise") or [])] for t in b["tickets"]]
    # 用户答完问题、整体检查交回来的，接着原来的设计会话做；接不上（会话没了）就从头来
    for prompt, resume in ([(f"接着做 {rid} 的设计。\n\n{news}", r["design_session"])] if r.get("design_session") else []) + [(fresh, "")]:
        if data is None:
            data, sid, why = session.ask(
                job.wt, prompt, resume=resume, check=lambda d: _plan_flaws(job, d), skill="architect", models=job.cfg["models"],
                tools=session.READ_ONLY + ["Edit", "Write"], limit=records.limit(project, "design"),
                env={"FACTORY_PROJECT": str(project), "FACTORY_REQUIREMENT": rid}, log=store.state(project) / "logs" / f"{rid}-design-{job.id}.log",
                beat=lambda doing, **more: job.beat(f"设计 {doing}", **more), waited=job.waited,
                advise=lambda d: tip + only_changes(drafts(d)) if not d.get("questions") and (tip := missed(job, drafts(d))) else "", amend=amended(drafts),
                record=lambda ok, use: records.add(project, step="design", requirement=rid, ok=ok, **use))
    if data is None:
        git.discard(job.wt, set(git.changed(job.wt)))
        store.change(project, "requirements", rid, {"design_session": ""})
        raise questions.Stuck(f"{rid} 的设计没通过校验：{why}")
    if data.get("questions"):
        store.change(project, "requirements", rid, {"design_session": sid, "state": "held", "resume_as": "confirmed", "note": "等你回答设计里的问题", "question": ""})
        asked = [questions.ask(project, q, requirement=rid) for q in data["questions"]]
        store.change(project, "requirements", rid, {"question": asked[-1]})
        unreserve(project, rid)         # 上一版占着的放开：等回答期间照常派，回答后重新设计再占
        return False
    # 要改的批次先占住、不让调度派出去：校验到放出新工单之间要等合入，这期间开了工的，工单会被整个换掉。
    # 上一版设计占着、这一版不改的先放开；有一个占不到的，这次占的全放开
    wanted = [rv["batch"] for rv in data.get("revise") or []]
    unreserve(project, rid, keep=wanted)

    def reserve(b: dict) -> None:
        if b["state"] in ("waiting", "ready") and all(t["status"] == "todo" for t in b["tickets"]) and b.get("revising", rid) == rid:
            b["revising"] = rid
    for bid in wanted:
        if store.change(project, "batches", bid, reserve).get("revising") != rid:
            unreserve(project, rid)
            raise questions.Stuck(f"{rid} 的设计要改的批次 {bid} 刚刚开工了：重试会重新设计")
    for f in data.get("obsolete") or []:
        (job.wt / f).unlink(missing_ok=True)
    if git.changed(job.wt):
        git.commit(job.wt, f"{rid}: 设计", set(git.changed(job.wt)))
    for x in undone:
        store.change(project, "requirements", x["id"], {"design_doc": ""})
    # 整个需求一张工单做完的，写代码接着设计的会话做，读过的代码不重新读。整体检查交回来的不接：那个会话看过验收场景里的话，开发不许看
    if len(tickets := drafts(data)) == 1 and not data.get("revise") and not r.get("findings"):
        tickets[0]["design_session"] = sid
    store.change(project, "requirements", rid, {"design_session": sid, "design_doc": data["design_doc"], "plan": {**data, "stamp": store.now()}, "findings": [], "uncovered": data.get("uncovered") or {}})
    return True


def unreserve(project: Path, rid: str, keep=()) -> None:
    """放开这个需求的设计占着的批次（keep 里的留着）：需求撤回、重新设计后不再改它、占用没成时。"""
    for b in store.every(project, "batches"):
        if b.get("revising") == rid and b["id"] not in keep:
            store.change(project, "batches", b["id"], lambda x: x.pop("revising", None))


def release(job) -> None:
    """设计文档合入以后，把计划变成批次池里的批次。"""
    project, rid = job.project, job.target
    r = store.load(project, "requirements", rid)
    data, mine = r["plan"], [b for b in store.every(project, "batches") if b.get("requirement") == rid and b["state"] != "withdrawn"]
    ids: list[str] = []
    first = not [b for b in mine if b.get("plan") != data["stamp"]]
    for a in data["assumptions"]:
        _assumed(data, a)["acceptance"].append(f"动手写别的之前，先用一个最小的测试证实：{a['what']}。和假设不符的停下说明实际是什么样，不绕过去")
    for i, b in enumerate(data.get("batches") or []):
        old = next((x["id"] for x in mine if (x.get("plan"), x.get("index")) == (data["stamp"], i)), None)     # 上次建到一半断了的，不重复建
        ids.append(old or store.create(project, "batches", "B", {
            "requirement": rid, "requirement_doc": f"factory/requirements/{rid}.md", "contract": data["design_doc"], "title": b["title"], "state": "building",
            "plan": data["stamp"], "index": i, "depends": [ids[d] if isinstance(d, int) else d for d in b.get("depends") or []],
            "final": first and len(data["batches"]) == 1, "tickets": []}))
        if store.load(project, "batches", ids[-1])["state"] == "building":      # 填上工单才算建好，才会被调度看到
            store.change(project, "batches", ids[-1], {"tickets": _tickets(ids[-1], b["tickets"], 0), "state": "waiting"})
    for rv in data.get("revise") or []:
        store.change(project, "batches", rv["batch"], lambda b: (b.update(tickets=_tickets(rv["batch"], rv["tickets"], 0), contract=data["design_doc"]),
                                                                 b.pop("revising", None)))
    for bid in data.get("stop") or []:      # 做完手上这张工单就停，没开始的不做了
        store.change(project, "batches", bid, {"stop": rid})
    store.change(project, "requirements", rid, {"plan": None, "state": "running", "note": "",
                                                "follows": sorted({*r.get("follows", []), *(rv["batch"] for rv in data.get("revise") or [])})})


def _tickets(bid: str, drafts: list[dict], start: int) -> list[dict]:
    return [{"id": f"{bid}-T{start + n + 1}", "title": t["title"], "role": t["role"], "status": "todo", "acceptance": t["acceptance"],
             "out_of_scope": t.get("out_of_scope") or [], "allowed_paths": t["allowed_paths"], "provides": t.get("provides") or [],
             "design_session": t.get("design_session", ""),
             "assertions": [a for a in t.get("assertions") or [] if isinstance(a, str) and git.within(a, t["allowed_paths"])],
             "depends_on": [f"{bid}-T{start + d + 1}" for d in t.get("depends_on") or []]} for n, t in enumerate(drafts)]


# ---------- 落实用户的决定 ----------
def _last(tickets: list[dict]) -> int:
    """最后一张工单的序号。删过工单的，按张数往下排会和已有的撞号。"""
    return max([len(tickets), *(int(t["id"].rsplit("-T", 1)[1]) for t in tickets if "-T" in t["id"])])


def _changed(old: dict, change: dict) -> dict:
    """改过以后的工单。验收标准只收要加的和要去掉第几条（drop），没提到的照旧：整份重写会不声不响丢掉几条。"""
    new = old | {k: change[k] for k in ("title", "role", "allowed_paths", "assertions", "provides", "out_of_scope") if k in change}
    gone = {d["n"] for d in change.get("drop") or []}
    kept = [a for n, a in enumerate(old["acceptance"], 1) if n not in gone]
    return new | {"acceptance": kept + [a for a in change.get("acceptance") or [] if a not in kept]}


def _left(b: dict, remove: list | None) -> dict:
    """去掉整张不做的工单，等它的不再等。"""
    gone = set(remove or [])
    return b | {"tickets": [t | {"depends_on": [d for d in t.get("depends_on") or [] if d not in gone]} for t in b["tickets"] if t["id"] not in gone]}


def _shown(tickets: list[dict]) -> str:
    """给架构看的工单现状：没做完的连验收标准原文一起给，改的时候按编号说。"""
    return "\n".join(f"- {t['id']} {t['title']}：{'已做完' if t['status'] == 'done' else '没做完'}" + ("" if t["status"] == "done" else (
        (f"，要等 {'、'.join(t['depends_on'])}" if t.get("depends_on") else "") + f"；只许改 {'、'.join(t['allowed_paths'])}"
        + "".join(f"\n  {n}. {a}" for n, a in enumerate(t["acceptance"], 1)))) for t in tickets)


def _order(bid: str, old: list[dict], given: list[dict]) -> dict[str, list]:
    """落实决定以后每张工单要等哪几张。given 是架构给的改后的和新增的：depends_on 里写工单号，或 given 里第几张（从 0 数）；没给的照旧。"""
    n, ids = _last(old), []
    for t in given:
        n += not t.get("id")
        ids.append(t.get("id") or f"{bid}-T{n}")
    order = {t["id"]: t.get("depends_on") or [] for t in old}
    return order | {i: [ids[d] if isinstance(d, int) and 0 <= d < len(ids) else d for d in t.get("depends_on") or []]
                    for i, t in zip(ids, given) if i not in order or "depends_on" in t}


def _order_flaws(bid: str, old: list[dict], given: list[dict]) -> list[str]:
    """补了新工单的，没做的和新增的都要写明等谁：不写，程序会按老次序先做靠新工单才过得了的那张，白跑一遍。"""
    if any(not isinstance(t.get("depends_on") or [], list) for t in given):
        return ["depends_on 是列表"]
    told, out = {t.get("id") for t in given if "depends_on" in t}, []
    if any(not t.get("id") for t in given):
        out += [f"补了新工单，{t['id']} 还没做：把它也列出来，用 depends_on 写明要等哪几张（要不要等新的），别的没改的不用写" for t in old if t["status"] != "done" and t["id"] not in told]
        out += [f"第 {n} 张是新工单，要写 depends_on（不用等谁就给空列表）" for n, t in enumerate(given) if not t.get("id") and "depends_on" not in t]
    order = _order(bid, old, given)
    if wrong := sorted({str(d) for ds in order.values() for d in ds if d not in order}):
        return out + [f"depends_on 只能写本批的工单号，或这次给的第几张（从 0 数）：{'、'.join(wrong)} 不是"]
    done = {t["id"] for t in old if t["status"] == "done"}
    while more := {i for i, ds in order.items() if i not in done and set(ds) <= done}:
        done |= more
    return out + ([f"这几张互相等，做不下去：{'、'.join(sorted(left))}"] if (left := set(order) - done) else [])


def _idle(b: dict | None) -> bool:
    """还没开工、也没有别的设计要改它：落实决定时可以一并改。"""
    return bool(b) and b["state"] in ("waiting", "ready") and all(t["status"] == "todo" for t in b["tickets"]) and not b.get("revising") and not b.get("pending_change")


def _merge(b: dict, given: list[dict], remove: list | None = None) -> None:
    """把架构给的改后的和新增的工单并进这一批，不做的去掉。"""
    start = _last(b["tickets"])
    order = _order(b["id"], b["tickets"], given)
    change = {t["id"]: t for t in given if t.get("id")}
    b["tickets"] = [_changed(t, change[t["id"]]) if t["id"] in change else t for t in b["tickets"]]
    b["tickets"] += _tickets(b["id"], [{**t, "depends_on": []} for t in given if not t.get("id")], start)
    for t in b["tickets"]:
        t["depends_on"] = order[t["id"]]
    b["tickets"] = _left(b, remove)["tickets"]


def _drop_flaws(t: dict, old: dict, where: str) -> list[str]:
    """要去掉的验收标准：写明是现有的第几条、为什么。"""
    drop = t.get("drop") or []
    if not isinstance(drop, list) or not all(isinstance(d, dict) and type(d.get("n")) is int and 1 <= d["n"] <= len(old["acceptance"]) and str(d.get("why") or "").strip() for d in drop):
        return [f"{where} 的 drop 每项写 n（现有验收标准的第几条，1 到 {len(old['acceptance'])}）和 why"]
    return []


def _given_flaws(job, b: dict, given: list, where: str = "", remove: list | None = None) -> list[str]:
    """给一批的工单：各项齐全，只改没做的，先后成立。"""
    current = {t["id"]: t for t in b["tickets"]}
    todo = {i for i, t in current.items() if t["status"] != "done"}
    if remove is not None and (not isinstance(remove, list) or not all(isinstance(i, str) and i in todo for i in remove)):
        return [f"remove 只写{where}没做完的工单号"]
    if both := sorted({t["id"] for t in given if isinstance(t, dict) and t.get("id")} & set(remove or [])):
        return [f"{'、'.join(both)} 又改又删，只留一样"]
    if remove and len(remove) == len(current) and not any(isinstance(t, dict) and not t.get("id") for t in given):
        return [f"{where}工单全删了：这一批整个不做的，问用户"]
    olds = [current.get(t.get("id")) if isinstance(t, dict) else None for t in given]
    if wrong := [f for n, (t, old) in enumerate(zip(given, olds)) if old for f in _drop_flaws(t, old, f"{where}第 {n} 张工单")
                 + ([] if isinstance(t.get("acceptance") or [], list) else [f"{where}第 {n} 张工单 的 acceptance 是列表"])]:
        return wrong
    out = [f for n, (t, old) in enumerate(zip(given, olds)) for f in ticket_flaws(job, _changed(old, t) if old else t, f"{where}第 {n} 张工单", b.get("requirement", ""))]
    out += [f"{t['id']} 不是{where}没做的工单：已做完的不能改，要改就补一张新的" for t in given
            if isinstance(t, dict) and t.get("id") and (t["id"] not in current or current[t["id"]]["status"] == "done")]
    return out or _order_flaws(b["id"], b["tickets"], given)


def _others_flaws(job, own: dict, d: dict) -> list[str]:
    """决定牵动的别的批次、和批次之间等谁：只许改同一条需求里还没开工的；等的批次要存在，不能互相等。"""
    known = {b["id"]: b for b in store.every(job.project, "batches") if b["state"] != "withdrawn"}
    others = d.get("others") or []
    if not isinstance(others, list) or not all(isinstance(x, dict) and isinstance(x.get("tickets") or [], list) for x in others):
        return ["others 是列表，每项写 batch，和要改的 tickets、depends"]
    out, waits = [], {i: b.get("depends") or [] for i, b in known.items()}
    for x in others:
        b = known.get(x.get("batch"))
        if x.get("batch") == own["id"] or not _idle(b) or not own.get("requirement") or b.get("requirement") != own["requirement"]:
            out.append(f"others 只能改同一条需求里还没开工的别的批次：{x.get('batch')}")
        else:
            out += _given_flaws(job, b, x.get("tickets") or [], f"{b['id']} ", x.get("remove"))
    for bid, x in [(own["id"], d), *((x.get("batch"), x) for x in others)]:
        if "depends" in x and bid in known:
            waits[bid] = x["depends"] if isinstance(x["depends"], list) else [None]
            out += [f"{bid} 的 depends 只能写已有的别的批次号：{w}" for w in waits[bid] if w not in known or w == bid]
    done: set[str] = set()
    while not out and (more := {i for i, ds in waits.items() if i not in done and all(w in done or w not in waits for w in ds)}):
        done |= more
    return out or ([f"这几批互相等，做不下去：{'、'.join(sorted(left))}"] if (left := set(waits) - done) else [])


def apply(job) -> None:
    """用户答了一个要改东西的问题：没做的工单直接改，已做的补修正工单，契约要改的改设计文档；决定牵动的别的没开工的批次、批次先后一并改。"""
    project, bid = job.project, job.target
    batch = store.load(project, "batches", bid)
    q = store.load(project, "questions", batch["pending_change"])
    current = {t["id"]: t for t in batch["tickets"]}
    whole = lambda t: _changed(current[t["id"]], t) if t.get("id") else t      # 改已有的只给要改的几项

    def flaws(d: dict) -> list[str]:
        tickets = d.get("tickets") if isinstance(d.get("tickets"), list) else None
        if tickets is None:
            return ["tickets 是列表"]
        return _given_flaws(job, batch, tickets, remove=d.get("remove")) + _others_flaws(job, batch, d) + [f"只许改 factory/design/ 下的文件，{f} 不行" for f in git.changed(job.wt) if not f.startswith("factory/design/")]

    idle = [b for b in store.every(project, "batches") if b["id"] != bid and _idle(b) and batch.get("requirement") and b.get("requirement") == batch["requirement"]]
    data, _, why = session.ask(job.wt, "\n\n".join([
        f"落实用户对批次 {bid} 的决定。", f"问题：{q['title']}\n{q['detail']}",
        f"用户选了：{q['options'][q['choice']]['label']}（{q['options'][q['choice']]['effect']}）" + (f"\n补充说明：{q['note']}" if q.get("note") else ""),
        f"契约：{batch.get('contract', '')}", questions.decided(batch),
        "批次现状：\n" + _shown(batch["tickets"]),
        *(["同一条需求里还没开工的批次（决定牵动到它们的，写进 others 一并改；没牵动的不写）：\n" + "\n".join(
            f"{b['id']} {b['title']}，要等 {'、'.join(b.get('depends') or []) or '无'}\n" + _shown(b["tickets"])
            for b in idle)] if idle else [])]),
        check=flaws, advise=lambda d: f"{tip}\n\n按同样的格式重新给出完整的结论。" if d["tickets"] and (tip := missed(job, [*batch["tickets"], *map(whole, d["tickets"])])) else "", skill="architect", models=job.cfg["models"], tools=session.READ_ONLY + ["Edit", "Write"], limit=records.limit(project, "apply"),
        env={"FACTORY_PROJECT": str(project), "FACTORY_BATCH": bid}, log=store.state(project) / "logs" / f"{bid}-apply-{job.id}.log",
        beat=lambda doing, **more: job.beat(f"落实决定 {doing}", **more), waited=job.waited,
        record=lambda ok, use: records.add(project, step="apply", batch=bid, ok=ok, **use))
    if data is None:
        git.discard(job.wt, set(git.changed(job.wt)))
        raise questions.Stuck(f"{bid} 的决定没落实成：{why}")
    if git.changed(job.wt):
        git.commit(job.wt, f"{bid}: 落实决定 {q['id']}", set(git.changed(job.wt)))

    for x in data.get("others") or []:
        def other(b: dict) -> None:
            if _idle(b):
                _merge(b, x.get("tickets") or [], x.get("remove"))
                b.update(state="waiting", depends=x.get("depends", b.get("depends") or []), told=[*b.get("told", []), q["id"]])
        if q["id"] not in store.load(project, "batches", x["batch"]).get("told", []) and q["id"] not in store.change(project, "batches", x["batch"], other).get("told", []):
            raise questions.Stuck(f"{bid} 的决定要一并改的批次 {x['batch']} 刚刚开工了：重试会重新落实")

    def edit(b: dict) -> None:
        _merge(b, data["tickets"], data.get("remove"))
        b.pop("pending_change")
        b.get("review", {}).pop("passed", None)
        b.update(state="ready", note="", ready_at=time.time())
        if "depends" in data:       # 要多等的批次合入了再开工，到时候由调度放开
            b.update(state="waiting", depends=data["depends"])
    store.change(project, "batches", bid, edit)
