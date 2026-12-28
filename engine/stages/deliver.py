"""交付一批（规格 5.3、5.6，结构 7.5）：整批门禁，占合入通道，跟上主分支，变基，再验，推送，合入。"""
import os
import threading
import time
from contextlib import ExitStack, nullcontext
from types import SimpleNamespace

import build
import channels
import config
import gate
import git
import questions
import records
import store
from stages import design, develop, requirement, review

PUSHES = 3      # 推送被拒（远程比本地新）最多重来几次
AFTER_MERGE_SECONDS = 1800      # 合入后命令最长跑多久


class Early:
    """和评审同时跑的整批门禁（额度够用时）。评审完要交付时等它跑完；评审要改代码的，跑完也作废，马上停掉。"""

    def __init__(self, job) -> None:
        self.job, self.result, self.error, self.stop = job, None, None, threading.Event()
        git.clean(job.wt)       # 门禁验的要是提交了的内容：上次接手到一半断了留下的改动先撤掉
        self.head = git.sh(job.wt, "rev-parse", "HEAD")[1]
        store.change(job.project, "jobs", job.id, {"concurrent": True})

        def run() -> None:
            try:
                with channels.cancellable(self.stop):
                    done = _gate(job, full=True, still=True)
                if not (self.stop.is_set() and done[0]):      # 停下时没跑全的“过了”不算
                    self.result = done
            except (channels.Cancelled, develop.Behind):       # 要先跟上主分支的：评审正读着工作间，等它评完由 verified 来做，过了的不重跑
                pass
            except Exception as e:      # noqa: BLE001 —— 交给等它的那一边抛出
                self.error = e
        self.thread = threading.Thread(target=run, daemon=True)
        self.thread.start()

    def wait(self) -> None:
        while self.thread.is_alive():       # 一直报动静：门禁可能还要排队、跑很久
            self.job.beat("等整批门禁跑完")
            self.thread.join(30)
        store.change(self.job.project, "jobs", self.job.id, {"concurrent": False})
        if self.error:
            error, self.error = self.error, None
            raise error

    def failed(self) -> str:
        """代码马上要改：还没跑完的停掉（改完要重跑，接着跑只是占着机器、耽误改）。返回到这时查出来的错，和评审的问题一起改。
        只在代码还没动过时算数：改过以后，那是上一版的错。"""
        self.stop.set()
        done = self.take()
        return "" if not done or done[0] else done[1]

    def quiet(self) -> None:
        """等它跑完，出的错不管：调用方自己已经在出错退出了。"""
        try:
            self.wait()
        except Exception:      # noqa: BLE001
            pass

    def take(self) -> tuple[bool, str] | None:
        """跑完的结果；代码在这之后又动过的不算数。"""
        self.wait()
        return self.result if self.result and git.sh(self.job.wt, "rev-parse", "HEAD")[1] == self.head else None


def together(job) -> bool:
    """整批门禁和评审能不能同时跑。"""
    return not records.tight() and not review.runs(job, store.load(job.project, "batches", job.target))


def start(job) -> Early | None:
    """额度够用时整批门禁和评审同时开始（规格 1.2：额度够用先缩短时间）；可能不够时先门禁、过了再评审，没过就省下这一轮评审。
    评审要把项目跑起来核对的，和门禁在同一个工作间里会抢端口和产物，不同时跑。"""
    return Early(job) if together(job) else None


def wide(job) -> bool | None:
    """用户对“本批改了影响全部模块的文件，要不要验全部”最近一次的决定；没问过是 None。"""
    said = [d["wide"] for d in (store.load(job.project, "batches", job.target) or {}).get("decisions") or [] if d.get("wide") is not None]
    return said[-1] if said else None


def _gate(job, full: bool = False, **how) -> tuple[bool, str]:
    """跑一次整批门禁。full 是合入前那一次，变基后再验不跑完整检查（how 见 gate.check 的 since、built）。"""
    batch = store.load(job.project, "batches", job.target)
    tried = (batch.get("gate_fixes" if full else "rebase_fixes") or {}).get("count", 0)
    return develop.gated(job, git.batch_files(job.wt, job.cfg["main"]), not tried, whole=True, full=full, wide=wide(job), assertions=gate.allowed(batch, key="assertions"), **how)


def _again(job, field: str, text: str, doing: str) -> int:
    """整批的门禁没过、要去修之前记一次：同一个错连续出现、或修满次数的抛出 Stuck。返回这是第几次。"""
    tried = store.load(job.project, "batches", job.target).get(field) or {}
    count, sig = tried.get("count", 0), develop.signature(text)
    if count >= develop.FIXES or sig == tried.get("last"):
        raise questions.Stuck(f"{doing}没过，{'同一个错连续出现' if sig == tried.get('last') else f'架构修了 {count} 次'}：\n{gate.clip(text, 4000)}")
    store.change(job.project, "batches", job.target, {field: {"count": count + 1, "last": sig}})
    return count + 1


def follow(job) -> None:
    """整批门禁开跑前先跟上主分支：在旧的主分支上验，验完变基又要重验一遍。只多了工厂文档的不用动；没提交的半截改动由 catch_up 收好、放回。"""
    main = job.cfg["main"]
    if not all(map(config.paper, git.sh(job.wt, "diff", "--name-only", "--no-renames", f"HEAD...{main}")[1].splitlines())):
        store.change(job.project, "batches", job.target, {"behind": True})
        develop.catch_up(job)


def verified(job, doing: str, early: Early | None = None) -> bool:
    """整批门禁：本批改到的模块和用到了改动的下游，指纹没变的都会跳过。
    没过的交给架构修，它改过代码就返回 False：要重新评审。和开发修错一样（结构 7.10）最多 develop.FIXES 次，
    同一个错连续出现的不等次数用完就进待决策池；一次没过就找用户的话，整批门禁一批常要过好几轮，批次会一直搁着等人。"""
    job.beat(doing)
    done = early.take() if early else None      # 先等同时跑的门禁跑完，再动工作间
    if done is None:
        git.clean(job.wt)       # 工单都提交了，还有没提交的只能是上次接手到一半断了的：重来
        reviewed = review.unchanged(job)
        follow(job)
        if reviewed and not review.unchanged(job):      # 合冲突动过评审过的：先复审动过的，再验
            store.change(job.project, "batches", job.target, lambda b: b.get("review", {}).pop("passed", None))
            return False
        done = _gate(job, full=True)
    ok, text = done
    if ok:
        return True
    _again(job, "gate_fixes", text, doing)
    # 先作废评审结论再改：改完没来得及记账就断了，也不会把没评审过的代码合进去
    store.change(job.project, "batches", job.target, lambda b: b.get("review", {}).pop("passed", None))
    design.rescue(job, f"{doing}没过：\n{text}", f"{job.target}: 修整批门禁")
    return False


def _rebased(job, base: str, built: set[str], broken: list) -> bool:
    """变基后再验。本批的改动和评审过的那份一样（只是换了位置），验过就合；合冲突动过的，马上让出通道、只复审动过的那几个文件再来：
    没评审过的代码不进主分支，回去以后整批门禁会按内容验，占着通道先验一遍是白验。只验主分支新进来的改动也影响得到的模块，只跑快测。
    没过的记进 broken，也让出通道：修一次要几分钟到半小时，不让后面能合的干等（_mend）。"""
    job.beat("变基后再验")
    git.clean(job.wt)       # 架构合冲突时新建又没提交的文件不算：合进去的只有提交了的
    if review.unchanged(job):
        ok, text = _gate(job, since=base, built=built)
        if not ok:
            broken.append((base, text))
            return False
        if review.unchanged(job):       # 验的时候跟上过主分支的，可能又动过
            return True
    store.change(job.project, "batches", job.target, lambda b: b.get("review", {}).pop("passed", None))
    return False


def _mend(job, base: str, text: str) -> None:
    """变基后没过的，在合入通道外面修，最多 develop.FIXES 次，修不过才找用户。整批门禁变基前已经过了，这时没过多半是合冲突留下的，
    或主分支新进来的改动和本批对不上。改动只许在本批白名单里。"""
    main = job.cfg["main"]
    onto = git.sh(job.wt, "merge-base", main, "HEAD")[1].strip()
    while True:
        n = _again(job, "rebase_fixes", text, f"变基到 {main} 后整批门禁")
        design.rescue(job, f"本批整批门禁已经通过，变基到新的 {main} 后没过（第 {n} 次修）。多半是合冲突留下的，"
                           f"或主分支新进来的改动和本批对不上：新进来的看 `git log -p {base}..{onto}`，本批的看 `git diff {onto}...HEAD`。"
                           "两边的功能都保留，同类问题在本批改过的文件里一并查一遍。\n" + text, f"{job.target}: 变基后修整批门禁")
        job.beat("变基后修完再验")
        git.clean(job.wt)
        ok, text = _gate(job)
        if ok:
            store.change(job.project, "batches", job.target, lambda b: b.get("review", {}).pop("passed", None))
            return


def add_modules(job) -> None:
    """需求确认时用户同意新加的模块（需求的 new_modules）：本批的工单把它们的目录建出来以后，由引擎写进工作间的 factory.toml、单独提交，
    整批门禁、评审和合入照新配置走（开发改不了 factory.toml）。目录还没建全的留给这个需求后面的批次；最后一批还没建全的停下。"""
    batch = store.load(job.project, "batches", job.target)
    r = store.load(job.project, "requirements", batch.get("requirement", "")) or {}
    text = r.get("new_modules") or ""
    if not text:
        return
    current = (job.wt / "factory.toml").read_text(encoding="utf-8")
    text = config.unlisted(current, text)
    if not text:        # 前面的批次、或这一批上次已经写进去了
        return
    combined, known = config.parse(current + "\n" + text), config.parse(current)["modules"]
    names = [n for n in combined["modules"] if n not in known]
    missing = [n for n in names if combined["modules"][n]["path"] and not (job.wt / combined["modules"][n]["path"]).is_dir()]
    if missing:
        rest = [b for b in store.every(job.project, "batches") if b.get("requirement") == r["id"] and b["id"] != batch["id"]
                and b["state"] not in ("delivered", "withdrawn")]
        if not rest:
            raise questions.Stuck(f"需求 {r['id']} 要新加的模块 {'、'.join(missing)} 的目录，到这个需求的最后一批还没建出来，配置写不进去：补一张建目录的工单，或撤回这个需求")
        return
    (job.wt / "factory.toml").write_text(current.rstrip("\n") + "\n\n" + text.strip("\n") + "\n", encoding="utf-8")
    done, why = git.commit(job.wt, f"项目配置：按需求 {r['id']} 新加模块 {'、'.join(names)}", {"factory.toml"})
    if not done:
        raise questions.Stuck(f"新加模块写进 factory.toml 后提交失败：{why[-300:]}")
    job.cfg = config.load(job.wt)


def add_deps(job) -> None:
    """这一批给已有模块新加了依赖、factory.toml 没登记的（gate.missed）：引擎写进去、单独提交。只加登记，多构建几个上游，不放松任何检查。"""
    more = gate.missed(job.project, job.wt, job.cfg, job.id)
    if not more:
        return
    f = job.wt / "factory.toml"
    f.write_text(config.with_deps(f.read_text(encoding="utf-8"), more), encoding="utf-8")
    done, why = git.commit(job.wt, "项目配置：登记新加的模块依赖 " + "；".join(f"{n} → {'、'.join(d)}" for n, d in more.items()), {"factory.toml"})
    if not done:
        raise questions.Stuck(f"新加的依赖写进 factory.toml 后提交失败：{why[-300:]}")
    job.cfg = config.load(job.wt)


def _after_merge(job) -> str:
    """项目配了合入后命令的（比如把新构件装给依赖本项目的别的项目用），占着合入通道、在停在主分支上的专用工作间里跑，一批接一批按顺序；
    和全机的构建互斥（channels.exclusive），别的项目读不到装了一半的构件。
    没成只告诉用户，不撤回合入：代码已经评审、验过了。返回要用户留意的事。"""
    command = job.cfg["after_merge"]
    if not command or job.kind != "batch":       # 设计作业合入的只是文档
        return ""
    log = store.state(job.project) / "logs" / f"after_merge-{job.id}.log"
    wt = git.pinned(job.project, "after_merge", job.cfg["main"])      # 刚合入的内容，不是主目录里用户正在改的
    # 这批改了哪些文件、哪些模块：命令可以只装改到的构件，不用每批全量装一遍。
    # 记账前断过、不知道改了什么的（换了新作业，那边没记下），两个变量都不给，命令照全量处理
    files = (store.load(job.project, "jobs", job.id) or {}).get("merged_files")
    env = {**os.environ, "FACTORY_BATCH": job.target}
    if files is not None:
        listing = log.with_suffix(".changed")
        store.write_text(listing, "".join(f"{f}\n" for f in files))
        cfg = config.load(wt)
        env |= {"FACTORY_CHANGED": str(listing), "FACTORY_MODULES": " ".join(config.ordered(cfg, {n for f in files for n in config.users(cfg, f)}))}
    with channels.exclusive(job.project, job.id, lambda: job.beat("合入后命令等在跑的构建结束")):
        job.beat("合入后命令")
        code, seconds, timed_out = build.execute(job.project, job.id, command, wt, env, job.cfg["limits"].get("after_merge", AFTER_MERGE_SECONDS),
                                                 log, own=wt)
    ok, out = code == 0, log.read_text(encoding="utf-8", errors="replace")
    records.add(job.project, step="after_merge", batch=job.target, ok=ok, seconds=seconds, timed_out=timed_out)
    if ok:      # 装出了新构件：用它的项目（[[uses]] 写了本项目的）照这个记号让以前的通过作废、补一次每日检查
        store.write_text(store.state(job.project) / "published", f"{job.target} {store.now()}\n")
    return "" if ok else f"合入后命令没成：{str(out)[-1000:]}"


def run(job, early: Early | None = None) -> tuple[bool, str, str]:
    """返回 (交付了没有, 推送的问题, 别的要用户留意的事)。没交付是因为代码又改过，要重新评审；交付不了抛出 Stuck。
    early 是和评审同时跑的整批门禁，代码没再动过就用它的结果。"""
    if not verified(job, "整批门禁", early):
        return False, "", ""
    broken: list = []
    done, pushing, notice = land(job, lambda base, built: _rebased(job, base, built, broken))
    if broken:
        _mend(job, *broken[-1])
    if old := store.load(job.project, "batches", job.target).get("inherited"):
        fixing = "、".join(sorted({r for m, r in requirement.mending(job.project).items() if m in old}))
        notice = "；".join(n for n in (notice, f"模块 {'、'.join(old)} 有主分支上本来就没过的检查，没算在这一批头上" + (f"，由 {fixing} 修" if fixing else "")) if n)
    if changed := store.load(job.project, "batches", job.target).get("contract_changed"):
        notice = "；".join(n for n in (notice, f"架构接手时改正过设计文档：{changed}") if n)
    return done, pushing, notice


def unstack(job) -> None:
    """叠在前一批上先验的、带着别的批次一起验的，退回叠之前的样子：别人的提交不能跟着本批进主分支。没叠着的不动。"""
    if on := (store.load(job.project, "batches", job.target) or {}).get("stacked"):
        git.sh(job.wt, "reset", "-q", "--hard", on["head"])
        build.forget(job.wt)
        store.change(job.project, "batches", job.target, lambda b: b.pop("stacked", None))


def _ahead(job, tip: str, publish) -> None:
    """前一批还在再验：先叠在它的提交 tip 上验本批。全过了就停在叠好的样子，前一批合进去后不用再验；
    有冲突的、没过的都退回去，轮到自己时照常变基、再验、修：没过的可能是前一批的错，不在这里判断。"""
    main, ok = job.cfg["main"], False
    job.beat("叠在前一批上先验")
    git.clean(job.wt)
    base = git.sh(job.wt, "merge-base", "HEAD", main)[1].strip()
    built = build.standing(job.wt, job.cfg)
    store.change(job.project, "batches", job.target, {"stacked": {"head": git.sh(job.wt, "rev-parse", "HEAD")[1], "onto": tip}})
    try:
        if not git.rebase(job.wt, tip) and review.unchanged(job, tip):
            publish(git.sh(job.wt, "rev-parse", "HEAD")[1])
            batch = store.load(job.project, "batches", job.target)
            ok = gate.check(job.project, job.wt, git.batch_files(job.wt, tip), whole=True, wide=wide(job), job=job.id,
                            assertions=gate.allowed(batch, key="assertions"), since=base, built=built, main=tip)[0]
    finally:
        if not ok:
            publish("")
            unstack(job)


GROUP = 4       # 一次最多几批一起验、一起合：一组里有一批坏的就白验一次，越多越容易碰上


def _alone(job, files: set[str]) -> bool:
    """不和别的批次一起验的：改到公共文件、项目配置的，影响到哪些模块要单独判断、可能还要问用户；没改代码的。"""
    return not files or any(config.shared(job.cfg, f) or f in config.OWN for f in files)


def _in(job, batch: dict) -> bool:
    """这一批已经被别的批次带着合进主分支了（grouped 是带它的时候记的），还没来得及收尾。"""
    return bool(g := batch.get("grouped")) and git.sh(job.project, "merge-base", "--is-ancestor", g["tip"], job.cfg["main"])[0] == 0


def _gather(job, base: str, onto: str) -> list[dict]:
    """自己变完基了，把正等着合入、叠上来没冲突的几批依次叠在后面。不等人：这会儿没有就自己合。
    叠上来以后还得和评审过的那份一样（review.unchanged）。返回每批的情形，第一个是自己；没人可带的是空的，工作间不动。"""
    head, main = git.sh(job.wt, "rev-parse", "HEAD")[1], job.cfg["main"]
    line = channels.enlisted(job.project)
    mine = next((e["head"] for _, e in line if e["batch"] == job.target), head)
    solo = lambda key, at: (store.load(job.project, "batches", key) or {}).get("solo") == at      # 这个样子和别人一起验没过过
    group = [{"batch": job.target, "files": git.batch_files(job.wt, main), "base": base, "head": mine, "from": onto, "tip": head}]
    if _alone(job, group[0]["files"]) or solo(job.target, mine):
        return []
    # 先记下退回哪里再动：叠到一半断了，接着做之前退回去（unstack）
    store.change(job.project, "batches", job.target, {"stacked": {"head": head, "onto": ""}})
    for f, e in line:
        batch = store.load(job.project, "batches", e["batch"]) or {}
        if len(group) == GROUP or e["batch"] == job.target or solo(e["batch"], e["head"]) or batch.get("state") != "running" or _in(job, batch):
            continue
        tip, theirs = git.sh(job.wt, "rev-parse", "HEAD")[1], git.sh(job.project, "merge-base", main, e["head"])[1]
        files = {x for x in git.sh(job.project, "diff", "--name-only", "--no-renames", theirs, e["head"])[1].splitlines() if x}
        if _alone(job, files):
            continue
        mate = SimpleNamespace(project=job.project, target=e["batch"], wt=job.wt, cfg=job.cfg)
        if git.sh(job.wt, "cherry-pick", f"{theirs}..{e['head']}")[0] != 0 or not review.unchanged(mate, tip):
            git.sh(job.wt, "cherry-pick", "--abort")
            git.sh(job.wt, "reset", "-q", "--hard", tip)
            continue
        group.append({**e, "files": files, "base": theirs, "from": tip, "tip": git.sh(job.wt, "rev-parse", "HEAD")[1], "entry": f})
    if len(group) == 1:
        unstack(job)
        return []
    return group


def _together(job, group: list[dict], built: set[str]) -> bool:
    """这几批叠在一起验一次，验的就是要合进主分支的那份代码。没过的不在这里分是谁的错：都退回逐批的老办法，好的照常合，坏的轮到自己时修。"""
    names, since = "、".join(g["batch"] for g in group), time.time()
    job.beat(f"{names} 一起验")
    batches = [store.load(job.project, "batches", g["batch"]) for g in group]
    ok = gate.check(job.project, job.wt, set().union(*(g["files"] for g in group)), whole=True, job=job.id, built=built,
                    assertions=sorted({a for b in batches for a in gate.allowed(b, key="assertions")}), group=[(g["files"], g["base"]) for g in group])[0]
    ok = ok and git.sh(job.wt, "rev-parse", "HEAD")[1] == group[-1]["tip"]
    records.add(job.project, step="group", batch=job.target, batches=[g["batch"] for g in group], ok=ok, seconds=round(time.time() - since))
    if not ok:
        for g in group:
            store.change(job.project, "batches", g["batch"], {"solo": g["head"]})
    return ok


def _waiting_still(job, group: list[dict]) -> bool:
    """验的这几分钟里，带上的几批都还在等、没动过、没撤回。"""
    now = {str(f): e for f, e in channels.enlisted(job.project)}
    return all(now.get(str(g["entry"]), {}).get("head") == g["head"] and (store.load(job.project, "batches", g["batch"]) or {}).get("state") == "running"
               for g in group[1:])


def _span(job, start: str, end: str) -> list[str]:
    """从 start 到 end 改了哪些文件。"""
    return sorted(f for f in git.sh(job.wt, "diff", "--name-only", "--no-renames", start, end)[1].splitlines() if f)


def _carried(job) -> None:
    """别的批次带着我一起合进主分支了（记在 grouped）：工作间挪到主分支上我的那几笔，后面照“已经合入”收尾。
    它带走以后我又叠着别人验过的（提交换过位置），按内容认。"""
    batch, head = store.load(job.project, "batches", job.target) or {}, git.sh(job.wt, "rev-parse", "HEAD")[1]
    if not _in(job, batch) or head != batch["grouped"]["head"] and not git.landed(job.project, job.cfg["main"], head):
        return
    g = batch["grouped"]
    store.change(job.project, "jobs", job.id, {"merged_files": _span(job, g["from"], g["tip"])})
    git.sh(job.wt, "reset", "-q", "--hard", g["tip"])
    build.forget(job.wt)
    store.change(job.project, "batches", job.target, lambda b: b.pop("grouped", None))


def land(job, verified=None) -> tuple[bool, str, str]:
    """把作业的分支推送并合进主分支。verified(变基前主分支的位置, 变基前现成的产物) 在变基之后调用，返回 False 就先不合。
    返回 (合入了没有, 推送的问题, 合入后命令的问题)：推送没成算全局问题（结构 7.5），合入后命令没成只提醒。
    只改工厂文档的不用排在别的批次的再验后面，随时能合；正在再验的那批验完发现主分支动了，再变基一次，只补验新进来的影响得到的。
    评审过没再动过的，等的时候登记着，正在合入的那批可以带上它一起验、一起合（_gather）；没被带上、排第二的，先叠在前面的上验（_ahead）。"""
    main = job.cfg["main"]
    job.beat("等合入")
    files = git.batch_files(job.wt, main)
    ready = verified and review.unchanged(job)
    since = time.time()
    entry = {"batch": job.target, "job": job.id, "head": git.sh(job.wt, "rev-parse", "HEAD")[1]}
    with ExitStack() as listed:
        if ready:
            listed.enter_context(channels.enlist(job.project, entry))

        def ahead(tip: str, publish) -> None:
            listed.close()      # 要动自己的工作间了，别人不能再带上我
            _ahead(job, tip, publish)
        with nullcontext(lambda tip, mates=(): None) if files and all(map(config.paper, files)) else channels.merge(
                job.project, job.id, ahead if ready else None, lambda tip: git.landed(job.project, main, tip)) as publish:
            if job.kind == "batch":
                records.add(job.project, step="landing", batch=job.target, wait_seconds=round(time.time() - since))
            on = store.load(job.project, "batches", job.target).get("stacked") if ready else None
            done = bool(on and git.landed(job.project, main, on["onto"]))       # 叠着验过了、前面的也合进去了：马上合，不再带人
            if done:
                store.change(job.project, "batches", job.target, lambda b: b.pop("stacked", None))
            elif on:
                unstack(job)
            try:
                return _land(job, main, f"factory/{job.target}", verified or (lambda base, built: True), publish, ready and not done)
            finally:
                if ready:
                    unstack(job)        # 带着别人验、没合成就出来的


def _land(job, main: str, branch: str, verified, publish, leads: bool = False) -> tuple[bool, str, str]:
    """leads 是可以带上别的批次一起验、一起合。"""
    problem, tries = f"推送被拒了 {PUSHES} 次：远程一直有新提交", 0
    while tries < PUSHES:
        tries += 1
        if leads:
            unstack(job)        # 上一轮带着别人的，先退回自己的
        with channels.landing(job.project, job.id):
            why = git.sync_main(job.project, main)
        if why and not why.startswith("拉取远程失败") and git.sh(job.wt, "merge-base", "--is-ancestor", "HEAD", f"{job.cfg['remote']}/{main}")[0] == 0:
            # 本批已经推上远程，推完的那几秒里有人往本地主分支提交了：只卡这一批，说清楚怎么理
            raise questions.Stuck(f"本批已推到远程 {main}，但本地 {main} 上有推送前后新提交的内容，合不进来：{why}。"
                                  f"把本地 {main} 上新提交的内容变基到 {job.cfg['remote']}/{main} 上，然后重试")
        if why:
            raise questions.Stuck(why, scope="global")
        _carried(job)
        if git.sh(job.wt, "merge-base", "--is-ancestor", "HEAD", main)[0] == 0:
            return True, "", _after_merge(job)      # 上次合入后、记账前断的：主分支上已经有了，合入后命令补跑一次
        job.beat("变基")
        base = git.sh(job.wt, "merge-base", "HEAD", main)[1].strip()
        onto = git.sh(job.project, "rev-parse", main)[1]
        built = build.standing(job.wt, job.cfg)
        why = git.rebase(job.wt, onto, lambda files: design.resolve(job, files), fold=True)
        if why:
            raise questions.Stuck(f"变基到 {main} 没成：{why}")
        job.cfg = config.load(job.wt)       # 主分支上可能改过配置：照旧的去登记依赖，会把已经登记的再登记一遍
        group = _gather(job, base, onto) if leads and review.unchanged(job) else []
        publish(git.sh(job.wt, "rev-parse", "HEAD")[1], [g["job"] for g in group[1:]])
        if group and not _together(job, group, built):
            unstack(job)
            leads, group = False, []
            publish(git.sh(job.wt, "rev-parse", "HEAD")[1])
        if not group and not verified(base, built):
            return False, "", ""
        with channels.landing(job.project, job.id):
            if git.sh(job.project, "rev-parse", main)[1] != onto:       # 再验的这几分钟里主分支动过：推上去本地会合不进来，重来
                problem = f"再验期间 {main} 一直有新提交"
                if all(map(config.paper, git.sh(job.project, "diff", "--name-only", "--no-renames", onto, main)[1].splitlines())):
                    tries -= 1      # 只进了工厂文档：重来只要几秒，不算次数
                continue
            if group and not _waiting_still(job, group):        # 有一批中途撤回了、断了：不带它，重来
                tries -= 1
                continue
            mine = git.batch_files(job.wt, main)
            if group and git.blocking(job.project, main, mine):      # 不知道碰的是谁的文件：各合各的，轮到谁谁说
                unstack(job)
                leads, tries = False, tries - 1
                continue
            if clash := git.blocking(job.project, main, mine):
                raise questions.Stuck(f"项目主目录停在 {main} 上，有没提交的改动碰到本批要改的文件：{' '.join(clash[:20])}。"
                                      "提交或挪开这些改动后重试；不先处理，推送后本地合不进来，远程和本地会分叉")
            store.change(job.project, "jobs", job.id, {"merged_files": _span(job, onto, group[0]["tip"]) if group else sorted(mine)})       # 合入后命令要知道改了什么
            for g in group[1:]:     # 先记账再合：合完我就断了，它们也认得出自己已经合进去
                store.change(job.project, "batches", g["batch"], {"grouped": {k: g[k] for k in ("head", "from", "tip")}})
            job.beat("推送")
            state, out = git.push(job.project, main, branch)
            if state == "rejected":
                continue
            why = git.merge(job.project, main, branch)
            if why:     # 多半是这几秒里用户往主分支提交了：重来一遍（推送过的，下一轮看到主分支已含本批就直接算合入）
                problem = f"合入 {main} 没成：{why}"
                continue
        return True, f"已合入本地 {main}，但推送远程失败：{out}" if state == "failed" else "", _after_merge(job)
    raise questions.Stuck(problem, scope="global" if problem.startswith("合入") else "batch")
