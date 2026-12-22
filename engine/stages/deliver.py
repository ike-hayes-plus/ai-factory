"""交付一批（规格 5.3、5.6，结构 7.5）：整批门禁，占合入通道，跟上主分支，变基，再验，推送，合入。"""
import os
import threading

import build
import channels
import config
import gate
import git
import questions
import records
import store
from stages import design, develop, review

PUSHES = 3      # 推送被拒（远程比本地新）最多重来几次
AFTER_MERGE_SECONDS = 1800      # 合入后命令最长跑多久


class Early:
    """和评审同时跑的整批门禁（额度够用时）。评审要改代码前、或评审完要交付时等它跑完。"""

    def __init__(self, job) -> None:
        self.job, self.result, self.error = job, None, None
        git.clean(job.wt)       # 门禁验的要是提交了的内容：上次接手到一半断了留下的改动先撤掉
        self.head = git.sh(job.wt, "rev-parse", "HEAD")[1]
        store.change(job.project, "jobs", job.id, {"concurrent": True})
        files = git.batch_files(job.wt, job.cfg["main"])

        def run() -> None:
            try:
                self.result = gate.check(job.project, job.wt, files, whole=True, full=True, wide=wide(job), job=job.id,
                       assertions=gate.allowed(store.load(job.project, "batches", job.target), key="assertions"))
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
        """等它跑完，没过的返回报的错。"""
        self.wait()
        if not self.result or self.result[0]:
            return ""
        text = self.result[1]
        return text + develop.blame(self.job, git.batch_files(self.job.wt, self.job.cfg["main"]), text)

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


def start(job, final: bool = False) -> Early | None:
    """额度够用时整批门禁和评审同时开始（规格 1.2：额度够用先缩短时间）；可能不够时先门禁、过了再评审，没过就省下这一轮评审。
    final 是需求的最后一批：评审要把项目跑起来（run）核对，和门禁在同一个工作间里会抢端口和产物，不同时跑。"""
    return None if records.tight() or final and job.cfg["run"] else Early(job)


def wide(job) -> bool | None:
    """用户对“本批改了影响全部模块的文件，要不要验全部”最近一次的决定；没问过是 None。"""
    said = [d["wide"] for d in (store.load(job.project, "batches", job.target) or {}).get("decisions") or [] if d.get("wide") is not None]
    return said[-1] if said else None


def verified(job, doing: str, early: Early | None = None) -> bool:
    """整批门禁：本批改到的模块和依赖它们的模块，指纹没变的都会跳过。
    没过的交给架构修，它改过代码就返回 False：要重新评审。和开发修错一样（结构 7.10）最多 develop.FIXES 次，
    同一个错连续出现的不等次数用完就进待决策池；一次没过就找用户的话，整批门禁一批常要过好几轮，批次会一直搁着等人。"""
    job.beat(doing)
    done = early.take() if early else None      # 先等同时跑的门禁跑完，再动工作间
    if done is None:
        git.clean(job.wt)       # 工单都提交了，还有没提交的只能是上次接手到一半断了的：重来
        done = gate.check(job.project, job.wt, git.batch_files(job.wt, job.cfg["main"]), whole=True, full=True, wide=wide(job), job=job.id,
                       assertions=gate.allowed(store.load(job.project, "batches", job.target), key="assertions"))
    ok, text = done
    if ok:
        return True
    text += develop.blame(job, git.batch_files(job.wt, job.cfg["main"]), text)
    tried = store.load(job.project, "batches", job.target).get("gate_fixes") or {}
    count, sig = tried.get("count", 0), develop.signature(text)
    if count >= develop.FIXES or sig == tried.get("last"):
        why = "同一个错连续出现" if sig == tried.get("last") else f"架构修了 {count} 次"
        raise questions.Stuck(f"{doing}没过，{why}：\n{gate.clip(text, 4000)}")
    # 先作废评审结论再改：改完没来得及记账就断了，也不会把没评审过的代码合进去
    store.change(job.project, "batches", job.target, lambda b: b.get("review", {}).pop("passed", None))
    store.change(job.project, "batches", job.target, {"gate_fixes": {"count": count + 1, "last": sig}})
    design.rescue(job, f"{doing}没过：\n{text}", f"{job.target}: 修整批门禁")
    return False


def _rebased(job, base: str) -> bool:
    """变基后再验。整批门禁变基前已经过了，这时没过多半是合冲突留下的，或主分支新进来的改动和本批对不上：
    占着合入通道当场修，最多 develop.FIXES 次，修不过才找用户。改动只许在本批白名单里。
    本批的改动和评审过的那份一样（只是换了位置），直接合；合冲突或当场修动过的，让出通道、只复审动过的那几个文件再来：
    没评审过的代码不进主分支。这里只跑快测；动过的回去以后整批门禁会按内容再验。"""
    main = job.cfg["main"]
    for _ in range(develop.FIXES + 1):
        job.beat("变基后再验")
        git.clean(job.wt)       # 架构合冲突时新建又没提交的文件不算：合进去的只有提交了的
        ok, text = gate.check(job.project, job.wt, git.batch_files(job.wt, main), whole=True, wide=wide(job), job=job.id,
                       assertions=gate.allowed(store.load(job.project, "batches", job.target), key="assertions"))
        if ok:
            if review.unchanged(job):
                return True
            store.change(job.project, "batches", job.target, lambda b: b.get("review", {}).pop("passed", None))
            return False
        text += develop.blame(job, git.batch_files(job.wt, main), text)
        fixes = store.load(job.project, "batches", job.target).get("rebase_fixes") or {}
        tried, sig = fixes.get("count", 0), develop.signature(text)
        if tried >= develop.FIXES or sig == fixes.get("last"):
            why = "同一个错连续出现" if sig == fixes.get("last") else f"当场修了 {tried} 次"
            raise questions.Stuck(f"变基到 {main} 后整批门禁没过，{why}：\n{gate.clip(text, 4000)}")
        store.change(job.project, "batches", job.target, {"rebase_fixes": {"count": tried + 1, "last": sig}})
        design.rescue(job, f"本批整批门禁已经通过，变基到新的 {main} 后没过（第 {tried + 1} 次当场修）。多半是合冲突留下的，"
                           f"或主分支新进来的改动和本批对不上：新进来的看 `git log -p {base}..{main}`，本批的看 `git diff {main}...HEAD`。"
                           "两边的功能都保留，同类问题在本批改过的文件里一并查一遍。\n" + text, f"{job.target}: 变基后修整批门禁")
    raise AssertionError("走不到：上面要么返回、要么抛出")


def add_modules(job) -> None:
    """需求确认时用户同意新加的模块（需求的 new_modules）：本批的工单把它们的目录建出来以后，由引擎写进工作间的 factory.toml、单独提交，
    整批门禁、评审和合入照新配置走（开发改不了 factory.toml）。目录还没建全的留给这个需求后面的批次；最后一批还没建全的停下。"""
    batch = store.load(job.project, "batches", job.target)
    r = store.load(job.project, "requirements", batch.get("requirement", "")) or {}
    text = r.get("new_modules") or ""
    if not text:
        return
    current = (job.wt / "factory.toml").read_text(encoding="utf-8")
    names = [n for n in config.parse(current + "\n" + text)["modules"] if n not in config.parse(current)["modules"]]
    if not names:
        return
    combined = config.parse(current + "\n" + text)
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
    # 记账前断过、不知道改了什么的（旧作业没记下），两个变量都不给，命令照全量处理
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
    return land(job, lambda base: _rebased(job, base))


def land(job, verified=lambda base: True) -> tuple[bool, str, str]:
    """把作业的分支推送并合进主分支。verified(变基前主分支的位置) 在变基之后调用，返回 False 就先不合。
    返回 (合入了没有, 推送的问题, 合入后命令的问题)：推送没成算全局问题（结构 7.5），合入后命令没成只提醒。"""
    main, branch = job.cfg["main"], f"factory/{job.target}"
    job.beat("等合入")
    problem = f"推送被拒了 {PUSHES} 次：远程一直有新提交"
    with channels.merge(job.project, job.id):
        for _ in range(PUSHES):
            why = git.sync_main(job.project, main)
            if why and not why.startswith("拉取远程失败") and git.sh(job.wt, "merge-base", "--is-ancestor", "HEAD", f"{job.cfg['remote']}/{main}")[0] == 0:
                # 本批已经推上远程，推完的那几秒里有人往本地主分支提交了：只卡这一批，说清楚怎么理
                raise questions.Stuck(f"本批已推到远程 {main}，但本地 {main} 上有推送前后新提交的内容，合不进来：{why}。"
                                      f"把本地 {main} 上新提交的内容变基到 {job.cfg['remote']}/{main} 上，然后重试")
            if why:
                raise questions.Stuck(why, scope="global")
            if git.sh(job.wt, "merge-base", "--is-ancestor", "HEAD", main)[0] == 0:
                return True, "", _after_merge(job)      # 上次合入后、记账前断的：主分支上已经有了，合入后命令补跑一次
            job.beat("变基")
            base = git.sh(job.wt, "merge-base", "HEAD", main)[1].strip()
            onto = git.sh(job.project, "rev-parse", main)[1]
            why = git.rebase(job.wt, main, lambda files: design.resolve(job, files))
            if why:
                raise questions.Stuck(f"变基到 {main} 没成：{why}")
            if not verified(base):
                return False, "", ""
            mine = git.batch_files(job.wt, main)
            if clash := git.blocking(job.project, main, mine):
                raise questions.Stuck(f"项目主目录停在 {main} 上，有没提交的改动碰到本批要改的文件：{' '.join(clash[:20])}。"
                                      "提交或挪开这些改动后重试；不先处理，推送后本地合不进来，远程和本地会分叉")
            if git.sh(job.project, "rev-parse", main)[1] != onto:       # 再验的这几分钟里主分支动过：推上去本地会合不进来，重来
                problem = f"再验期间 {main} 一直有新提交"
                continue
            store.change(job.project, "jobs", job.id, {"merged_files": sorted(mine)})       # 合入后命令要知道改了什么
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
