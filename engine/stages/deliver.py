"""交付一批（规格 5.6，结构 7.5）：整批门禁，占合入通道，跟上主分支，变基，再验，推送，合入。"""
import os
import subprocess

import channels
import gate
import git
import questions
import records
import store
from stages import design, develop

PUSHES = 3      # 推送被拒（远程比本地新）最多重来几次
GATE_FIXES = 3      # 整批门禁没过，架构最多修几次（规格 结构 7.10）
AFTER_MERGE_SECONDS = 1800      # 合入后命令最长跑多久
REBASE_FIXES = 2    # 变基后整批门禁没过，架构当场修几次


def _verified(job, doing: str) -> bool:
    """整批门禁：本批改到的模块和依赖它们的模块，指纹没变的都会跳过。
    没过的交给架构修，它改过代码就返回 False：要重新评审。和开发修错一样（规格 结构 7.10）最多 GATE_FIXES 次，
    同一个错连续出现的不等次数用完就进待决策池；一次没过就找用户的话，整批门禁一批常要过好几轮，批次会一直搁着等人。"""
    job.beat(doing)
    git.discard(job.wt, set(git.changed(job.wt)))       # 工单都提交了，还有没提交的只能是上次接手到一半断了的：重来
    files = set(git.sh(job.wt, "diff", "--name-only", f"{job.cfg['main']}...HEAD")[1].splitlines())
    ok, text = gate.check(job.project, job.wt, files, whole=True, job=job.id)
    if ok:
        return True
    tried = store.load(job.project, "batches", job.target).get("gate_fixes") or {}
    count, sig = tried.get("count", 0), develop.signature(text.split("\n\n", 1)[-1])       # 去掉开头各模块通过没过的清单，只看报错
    if count >= GATE_FIXES or sig == tried.get("last"):
        why = "同一个错连续出现" if sig == tried.get("last") else f"架构修了 {count} 次"
        raise questions.Stuck(f"{doing}没过，{why}：\n{text[-3000:]}")
    # 先作废评审结论再改：改完没来得及记账就断了，也不会把没评审过的代码合进去
    store.change(job.project, "batches", job.target, lambda b: b.get("review", {}).pop("passed", None))
    store.change(job.project, "batches", job.target, {"gate_fixes": {"count": count + 1, "last": sig}})
    design.rescue(job, f"{doing}没过：\n{text[-3000:]}", f"{job.target}: 修整批门禁")
    return False


def _rebased(job, base: str) -> bool:
    """变基后再验。整批门禁变基前已经过了，这时没过多半是合冲突留下的，或主分支新进来的改动和本批对不上：
    占着合入通道当场修，最多 REBASE_FIXES 次，修不过才找用户；不退回评审重排整批门禁（旧工厂这样退回，一批多排了一个半小时）。
    和合冲突一样，改动只许在本批白名单里，不另评审。"""
    main = job.cfg["main"]
    for _ in range(REBASE_FIXES + 1):
        job.beat("变基后再验")
        files = set(git.sh(job.wt, "diff", "--name-only", f"{main}...HEAD")[1].splitlines())
        ok, text = gate.check(job.project, job.wt, files, whole=True, job=job.id)
        if ok:
            return True
        tried = store.load(job.project, "batches", job.target).get("rebase_fixes", 0)
        if tried >= REBASE_FIXES:
            raise questions.Stuck(f"变基到 {main} 后整批门禁没过，当场修了 {tried} 次仍没过：\n{text[-3000:]}")
        store.change(job.project, "batches", job.target, {"rebase_fixes": tried + 1})
        design.rescue(job, f"本批整批门禁已经通过，变基到新的 {main} 后没过（第 {tried + 1} 次当场修）。多半是合冲突留下的，"
                           f"或主分支新进来的改动和本批对不上：新进来的看 `git log -p {base}..{main}`，本批的看 `git diff {main}...HEAD`。"
                           "两边的功能都保留，同类问题在本批改过的文件里一并查一遍。\n" + text, f"{job.target}: 变基后修整批门禁")
    return False


def _after_merge(job) -> str:
    """项目配了合入后命令的（比如把新构件装给依赖本项目的别的项目用），占着合入通道在主目录里跑，一批接一批按顺序。
    没成只告诉用户，不撤回合入：代码已经评审、验过了。返回要用户留意的事。"""
    command = job.cfg["after_merge"]
    if not command or job.kind != "batch":       # 设计作业合入的只是文档
        return ""
    job.beat("合入后命令")
    try:
        p = subprocess.run(["bash", "-c", command], cwd=job.project, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True,
                           timeout=AFTER_MERGE_SECONDS, env={**os.environ, "FACTORY_BATCH": job.target})
        ok, out = p.returncode == 0, p.stdout
    except subprocess.TimeoutExpired as e:
        ok, out = False, f"超过 {AFTER_MERGE_SECONDS} 秒，已停掉\n{e.stdout or ''}"
    records.add(job.project, step="after_merge", batch=job.target, ok=ok)
    return "" if ok else f"合入后命令没成：{str(out)[-1000:]}"


def run(job) -> tuple[bool, str, str]:
    """返回 (交付了没有, 推送的问题, 别的要用户留意的事)。没交付是因为代码又改过，要重新评审；交付不了抛出 Stuck。"""
    if not _verified(job, "整批门禁"):
        return False, "", ""
    return land(job, lambda base: _rebased(job, base))


def land(job, verified=lambda base: True) -> tuple[bool, str, str]:
    """把作业的分支推送并合进主分支。verified(变基前主分支的位置) 在变基之后调用，返回 False 就先不合。
    返回 (合入了没有, 推送的问题, 合入后命令的问题)：推送没成算全局问题（结构 7.5），合入后命令没成只提醒。"""
    main, branch = job.cfg["main"], f"factory/{job.target}"
    job.beat("等合入")
    with channels.merge(job.project, job.id):
        for _ in range(PUSHES):
            why = git.sync_main(job.project, main)
            if why:
                raise questions.Stuck(why, scope="global")
            if git.sh(job.wt, "merge-base", "--is-ancestor", "HEAD", main)[0] == 0:
                return True, "", _after_merge(job)      # 上次合入后、记账前断的：主分支上已经有了，合入后命令补跑一次
            job.beat("变基")
            base = git.sh(job.wt, "merge-base", "HEAD", main)[1].strip()
            why = git.rebase(job.wt, main, lambda files: design.resolve(job, files))
            if why:
                raise questions.Stuck(f"变基到 {main} 没成：{why}")
            if not verified(base):
                return False, "", ""
            job.beat("推送")
            state, out = git.push(job.project, main, branch)
            if state == "rejected":
                continue
            why = git.merge(job.project, main, branch)
            if why:
                raise questions.Stuck(f"合入 {main} 没成：{why}", scope="global")
            return True, f"已合入本地 {main}，但推送远程失败：{out}" if state == "failed" else "", _after_merge(job)
    raise questions.Stuck(f"推送被拒了 {PUSHES} 次：远程一直有新提交")
