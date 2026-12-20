"""交付一批（规格 6.10，结构 7.5）：整批门禁，占合入通道，跟上主分支，变基，再验，推送，合入。"""
import channels
import gate
import git
import questions
import store
from stages import design

PUSHES = 3      # 推送被拒（远程比本地新）最多重来几次


def _verified(job, doing: str) -> bool:
    """整批门禁：本批改到的模块和依赖它们的模块，指纹没变的都会跳过。
    没过的交给架构接手一次，它改过代码就返回 False：要重新评审。"""
    job.beat(doing)
    git.discard(job.wt, set(git.changed(job.wt)))       # 工单都提交了，还有没提交的只能是上次接手到一半断了的：重来
    files = set(git.sh(job.wt, "diff", "--name-only", f"{job.cfg['main']}...HEAD")[1].splitlines())
    ok, text = gate.check(job.project, job.wt, files, whole=True, job=job.id)
    if ok:
        return True
    if store.load(job.project, "batches", job.target).get("gate_rescued"):
        raise questions.Stuck(f"{doing}没过，架构接手过一次仍没过：\n{text[-3000:]}")
    # 先作废评审结论再改：改完没来得及记账就断了，也不会把没评审过的代码合进去
    store.change(job.project, "batches", job.target, lambda b: b.get("review", {}).pop("passed", None))
    design.rescue(job, f"{doing}没过：\n{text[-3000:]}", f"{job.target}: 修整批门禁")
    store.change(job.project, "batches", job.target, {"gate_rescued": True})
    return False


def run(job) -> tuple[bool, str]:
    """返回 (交付了没有, 要用户留意的事)。没交付是因为代码又改过，要重新评审；交付不了抛出 Stuck。"""
    if not _verified(job, "整批门禁"):
        return False, ""
    return land(job, lambda: _verified(job, "变基后再验"))


def land(job, verified=lambda: True) -> tuple[bool, str]:
    """把作业的分支合进主分支并推送。verified 在变基之后调用，返回 False 就先不合。"""
    main, branch = job.cfg["main"], f"factory/{job.target}"
    job.beat("等合入")
    with channels.merge(job.project, job.id):
        for _ in range(PUSHES):
            why = git.sync_main(job.project, main)
            if why:
                raise questions.Stuck(why, scope="global")
            if git.sh(job.wt, "merge-base", "--is-ancestor", "HEAD", main)[0] == 0:
                return True, ""         # 上次推送成功后、记账前断的：主分支上已经有了
            job.beat("变基")
            why = git.rebase(job.wt, main, lambda files: design.resolve(job, files))
            if why:
                raise questions.Stuck(f"变基到 {main} 没成：{why}")
            if not verified():
                return False, ""
            job.beat("推送")
            state, out = git.push(job.project, main, branch)
            if state == "rejected":
                continue
            why = git.merge(job.project, main, branch)
            if why:
                raise questions.Stuck(f"合入 {main} 没成：{why}", scope="global")
            return True, f"已合入本地 {main}，但推送远程失败：{out}" if state == "failed" else ""
    raise questions.Stuck(f"推送被拒了 {PUSHES} 次：远程一直有新提交")
