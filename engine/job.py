#!/usr/bin/env python3
"""一个作业进程的外壳（规格 5.3、5.6）：从上次做到的地方接着做，跑对应的步骤，持续报动静。

用法：python3 engine/job.py <项目目录> <作业编号>
"""
import json
import os
import shutil
import subprocess
import sys
import time
import traceback
from datetime import date
from pathlib import Path

import build
import config
import gate
import git
import questions
import records
import store
import watchdog
from stages import checkup, deliver, design, develop, requirement, review, rulebook


LAPS = 8        # 一批最多来回几遍（评审、整批门禁、变基后再验）还交付不了就问用户
ALIVE = 5 * 60      # 两次动静之间最多隔多久，秒。会话在做的事没变时每 30 秒报一次；git 操作可能慢一些


class Job:
    def __init__(self, project: Path, key: str) -> None:
        self.project, self.id = project, key
        row = store.load(project, "jobs", key)
        self.kind, self.target = row["kind"], row["target"]
        self.wt: Path = project
        self.cfg: dict = {}

    def beat(self, doing: str, pid: int = 0, within: int = ALIVE) -> None:
        """报动静：在做什么。within 秒内没有下一次动静就算失联；pid 是刚起的子进程，记下来，处置时一起结束。"""
        def edit(j: dict) -> None:
            # 有构建在跑时，它的截止时间按命令的时限算，报动静不把它提前（和评审同时跑的整批门禁就是这样）
            building = j.get("building") or {}
            later = j.get("deadline", 0) if building and watchdog.alive(building.get("pid")) else 0
            j.update(doing=doing, beat=time.time(), deadline=max(time.time() + within, later))
            if j.get("waiting_since") and not watchdog.queueing(j):      # 会话里排队的自测被停掉了，没人在排了：收回名额，重新计时
                j.update(holds_slot=True, waited=j.get("waited", 0) + time.time() - j["waiting_since"], waiting_since=0)
            if pid:
                j["children"] = watchdog.living(j.get("children", [])) + [pid]
        store.change(self.project, "jobs", self.id, edit)

    paused = staticmethod(lambda: paused() or renewed())

    def waited(self) -> float:
        """排队等通道、跑构建一共用了多少秒：不算进会话的时限。"""
        row = store.load(self.project, "jobs", self.id) or {}
        building = row.get("building") or {}
        return (row.get("waited", 0) + (time.time() - row["waiting_since"] if row.get("waiting_since") else 0)
                + (time.time() - building["since"] if watchdog.alive(building.get("pid")) else 0))


def service(**changes) -> dict:
    """全机的服务设置：暂停了没有（paused）、有事等用户、或整个停下时运行的通知命令（notify）、每日检查过了几点才跑（daily_at）。给了就改，返回改后的。"""
    now = {**(store.read_json(store.HOME / "service.json") or {}), **changes}
    if changes:
        store.write_json(store.HOME / "service.json", now)
    return now


def paused() -> bool:
    """用户按了暂停，或这一周的花费到了上限：不派新活，在跑的做完手上这一步停下。"""
    return bool(service().get("paused") or records.over_budget())


def renewed() -> bool:
    """这个作业开工以后装过新版工厂：做完手上这一步就交还，由新版接着做，修好的毛病不在旧作业里接着犯。"""
    home = store.HOME / "releases"
    return build.FACTORY.parent == home and store.read_json(home / "current.json") != build.FACTORY.name


def new(project: Path, kind: str, target: str) -> str:
    return store.create(project, "jobs", "J", {"kind": kind, "target": target, "state": "queued", "holds_slot": True, "waited": 0, "created": time.time()})


def _unexpected(job: Job, error: BaseException) -> questions.Stuck:
    """作业出了意料之外的错：确定还会再出，不当成失联让看门狗原样重来，直接交给用户，写明错在哪、日志在哪。"""
    if isinstance(error, questions.Stuck):
        return error
    tail = "".join(traceback.format_exception(error))[-1500:]
    return questions.Stuck(f"{records.KINDS[job.kind]}作业出了意料之外的错（日志 .factory/logs/{job.id}.log）：\n{tail}")


def _on_batch(job: Job, stage) -> tuple[bool, str]:
    """在批次的工作间里跑一段；卡住的进待决策池，这一批搁置。"""
    project, key = job.project, job.target
    try:
        job.wt = git.take(project, "batches", key, job.cfg["main"])
        job.cfg = config.load(job.wt)
        git.sh(job.wt, "rebase", "--abort")         # 上次变基到一半断的，退回去重来
        return True, stage() or ""
    except Exception as error:      # noqa: BLE001
        stuck = _unexpected(job, error)
        # 先搁置再提问：反过来的话，问题在搁置之前就被答掉，这一批会一直停在搁置
        store.change(project, "batches", key, {"state": "held", "note": stuck.why, "question": ""})
        store.change(project, "batches", key, {"question": questions.hold(project, stuck, batch=key)})
        return False, stuck.why


def _batch(job: Job) -> tuple[bool, str]:
    def stage() -> str:
        delivered, pushing, notice, laps = False, "", "", 0
        develop.catch_up(job)      # 停下等过别人的，接着做之前先跟上主分支
        while not delivered:        # 交付时代码又改过的，回头重新评审
            did = develop.run(job)
            if did == "paused" or did == "done" and job.paused():       # 暂停：做完手上这一步就停，回到就绪等恢复
                store.change(job.project, "batches", job.target, {"state": "ready"})
                return "暂停了" if paused() else "工厂装了新版，换成新版接着做"
            if did == "dropped":
                notice = "被新需求取代，没有留下的工单"
                break
            written = time.time()
            deliver.add_modules(job)
            laps += 1
            if laps > LAPS:
                raise questions.Stuck(f"评审、整批门禁、合入来回了 {LAPS} 遍还没交付：看一下 .factory/logs/{job.id}.log 里每一遍为什么退回，处理好再重试")
            fixing = review.pending(job)
            early = None if fixing else deliver.start(job)
            # 上次评出的问题还没修的先去修。不同时跑的（额度紧、要跑项目核对的）：先门禁，没过的修好、再验过了才评审，省下评审没过的代码那一轮。
            # 修不过的由修复规则抛出；过了的，交付时再验内容没变，直接跳过
            while not early and not fixing and not deliver.verified(job, "整批门禁"):
                pass
            try:
                review.run(job, early.failed if early else lambda: "")
            except BaseException:
                if early:       # 评审卡住了：等门禁那边跑完再走，不留下没人管的构建进程
                    early.quiet()
                raise
            delivered, pushing, notice = deliver.run(job, early)
            records.add(job.project, step="finish", batch=job.target, ok=delivered, seconds=round(time.time() - written))
        note = "；".join(n for n in (pushing, notice) if n)
        git.give(job.project, "batches", job.target)
        store.change(job.project, "batches", job.target, {"state": "delivered", "note": note, "delivered": store.now(), "strikes": 0})
        if pushing:         # 合入了但没推上去：不只是这一批的事，补推前全部停下
            questions.hold(job.project, questions.Stuck(pushing, scope="global"))
        return note

    # 和设计占批次（design.plan 的 reserve）在同一把锁里比：先被占住的不开工，等新工单；先开工的设计占不到
    def begin(b: dict) -> None:
        if not b.get("revising"):
            b.update(state="running", note="")
    if store.change(job.project, "batches", job.target, begin).get("revising"):
        return True, "新设计要改它的工单，等放出来再派"
    return _on_batch(job, stage)


def _apply(job: Job) -> tuple[bool, str]:
    return _on_batch(job, lambda: design.apply(job))


def _on_requirement(job: Job, state: str, resume_as: str, stage) -> tuple[bool, str]:
    """跑需求的一段；卡住的进待决策池，答了以后从 resume_as 这个状态重来。"""
    project, key = job.project, job.target
    store.change(project, "requirements", key, {"state": state, "note": ""})
    try:
        stage()
        store.change(project, "requirements", key, {"strikes": 0})
        return True, ""
    except Exception as error:      # noqa: BLE001
        stuck = _unexpected(job, error)
        back = "confirmed" if (store.load(project, "requirements", key) or {}).get("findings") else resume_as      # 有待修的问题：回去出修正批次
        store.change(project, "requirements", key, {"state": "held", "resume_as": back, "note": stuck.why, "question": ""})
        store.change(project, "requirements", key, {"question": questions.hold(project, stuck, requirement=key)})
        return False, stuck.why


def _requirement(job: Job) -> tuple[bool, str]:
    return _on_requirement(job, "analyzing", "new", lambda: requirement.run(job))


def _in_worktree(job: Job, stage) -> None:
    """在需求自己的工作间里跑。做完由 stage 交还；等用户回答时留着，接着原会话要在同一个目录。"""
    job.wt = git.take(job.project, "requirements", job.target, job.cfg["main"])
    git.sh(job.wt, "rebase", "--abort")
    stage()


def _design(job: Job) -> tuple[bool, str]:
    def stage() -> None:
        r = store.load(job.project, "requirements", job.target)
        if not r.get("base"):
            store.change(job.project, "requirements", job.target, {"base": git.sh(job.project, "rev-parse", job.cfg["main"])[1]})
        if design.plan(job, requirement.document(r)):       # 否则是先问用户，答完再来
            if pushing := deliver.land(job)[1]:
                questions.hold(job.project, questions.Stuck(pushing, scope="global"))
            git.give(job.project, "requirements", job.target)
            design.release(job)
    return _on_requirement(job, "designing", "confirmed", lambda: _in_worktree(job, stage))


def _check(job: Job) -> tuple[bool, str]:
    def stage() -> None:
        git.sh(job.wt, "merge", "-q", "--ff-only", job.cfg["main"])        # 检查的是合入后的主分支
        review.check(job)
        git.give(job.project, "requirements", job.target)
    return _on_requirement(job, "checking", "checking", lambda: _in_worktree(job, stage))


SWEEP = 7           # 隔几天把合入前验过的模块也一起再验一遍


def sweeping(cfg: dict, last: dict) -> bool:
    """这回每日检查要不要把合入前验过的模块也再验一遍。没有模块标 daily 的项目每天都验；标了的，平时只跑标了的，隔 SWEEP 天、
    或用户要完整验时才全验。按日子算，不按钟点：一回做得久，下一回也不往后拖一天。"""
    if last.get("whole") or not any(m["daily"] for m in cfg["modules"].values()):
        return True
    done = (last.get("swept_at") or last.get("whole_at") or "")[:10]
    return not done or (date.today() - date.fromisoformat(done)).days >= SWEEP


def _daily(job: Job) -> tuple[bool, str]:
    """每日检查（规格 5.3）：没过的替用户提一条需求去修，进待确认池，用户确认了才做。上一条还没修完的不重复提，
    正在修的模块这回不跑测试，修完当天补验（scheduler._daily_due）。用户要求完整验的，全部都跑。"""
    project = job.project
    job.wt = git.pinned(project, "daily", job.cfg["main"])
    head = git.sh(job.wt, "rev-parse", "HEAD")[1]
    job.beat("每日检查")
    f = store.state(project) / "daily.json"
    last = store.read_json(f) or {}
    try:
        # 上次通过以后，用的别的项目装出过新构件的：用它的模块都要验（指纹里有构件版本，没真变的照样跳过）
        changed = {u["name"] for u in config.used(project, job.cfg) if u["stamp"] != (last.get("ok_used") or {}).get(u["name"], u["stamp"])}
        sweep = sweeping(job.cfg, last)
        asked = last.pop("whole", "")
        whole = bool(asked)       # 用户要完整验一遍：从空的开始比，就是全部文件
        ok_head = last.get("ok_head") or last["head"]
        swept = {"swept_head": last.get("swept_head") or ok_head, "swept_ok_at": last.get("swept_ok_at") or last.get("ok_at", "")}      # 上回全验通过到哪：平时那几天的通过不算
        since = git.sh(job.wt, "hash-object", "-t", "tree", "/dev/null")[1] if whole else swept["swept_head"] if sweep else ok_head
        ok, text, bad, waiting = gate.everything(project, job.wt, since, whole or last.get("wide"), job.id, changed, again=last.get("bad") or (),
                                                 fixing=frozenset() if whole else requirement.fixing(project), sweep=sweep)
    except Exception as error:      # noqa: BLE001
        stuck = _unexpected(job, error)
        if stuck.draft:     # 要不要验全部模块：答案记进 daily.json，下回检查按它定
            stuck.draft["daily"] = True
        if stuck.passing:       # 环境坏了没验成的，好了接着验，不等到明天
            store.update(f, lambda d: d.update(date=""))
        questions.hold(project, stuck)
        return False, stuck.why
    if bad:
        came: dict[str, list[str]] = {}         # 来历一样的模块写成一句
        for n in bad[:10]:
            came.setdefault(_traced(job, n, swept["swept_ok_at"] if sweep else last.get("ok_at", "")), []).append(n)
        requirement.mend(project, bad, "".join(f"\n\n{'、'.join(names)}：{said}" for said, names in came.items()) + f"\n\n每日检查查出来的。各模块的报错：\n\n{gate.clip(text)}", again=True)
    notes = [n for n in (_drift(job), _idle(job), _long_rules(job), _stale_notes(job), _unseen(job), records.late(project)) if n]
    used = {u["name"]: u["stamp"] for u in config.used(project, job.cfg)}

    def edit(d: dict) -> None:
        if d.get("whole") == asked:         # 检查期间用户又要求完整验一遍的，留着下回做
            d.pop("whole", None)
        d.pop("wide", None)                 # 用户的决定只管这一回
        d.update({**swept, **({"swept_at": store.now()} if sweep else {}), **({"swept_head": head, "swept_ok_at": store.now()} if sweep and ok else {})})
        d.update({"head": head, "ok": ok, "bad": [*bad, *(n for n in waiting if n not in bad)], "waiting": waiting, "used": used, "notes": notes, **({"whole_at": store.now()} if whole else {}),
                  **({"ok_at": store.now(), "ok_head": head, "ok_used": used} if ok else {})})
    store.update(f, edit)
    return True, "；".join(p for p in [f"模块 {'、'.join(bad)} 没过" if bad else "", f"模块 {'、'.join(waiting)} 正在修，修完再验" if waiting else "", *notes] if p)


def _rulebook(job: Job) -> tuple[bool, str]:
    rulebook.run(job)
    return True, ""


def _checkup(job: Job) -> tuple[bool, str]:
    """体检是额外的：自己出了错只记下来，那件卡住的事照旧等用户，不再添一个问题。"""
    try:
        return True, checkup.run(job)
    except Exception as error:      # noqa: BLE001
        return False, _unexpected(job, error).why


def discover(project: Path, cfg: dict, wt: Path, key: str = "") -> tuple[dict | None, str]:
    """跑项目的 discover 命令，返回 (构建工具知道的模块和依赖, 输出)；没跑成的是 None。"""
    log = store.state(project) / "logs" / f"discover-{key or 'manual'}.log"
    code, _, timed_out = build.execute(project, key, cfg["discover"], wt, {**os.environ}, cfg["limits"].get("scope", gate.SCOPE_SECONDS), log, own=wt)
    text = log.read_text(encoding="utf-8", errors="replace")
    try:
        found = json.loads(text[text.index("{"):]) if code == 0 and not timed_out else None
    except ValueError:
        found = None
    return found, text


def _drift(job: Job) -> str:
    """项目配了 discover 的：构建工具说的模块和依赖跟 factory.toml 对不上的，记在每日检查的结果里提醒用户，不停下、不自动改。"""
    if not job.cfg["discover"]:
        return ""
    found, text = discover(job.project, job.cfg, job.wt, job.id)
    problems = config.compare(job.cfg, found) if found is not None else [f"discover 命令没跑成：{text[-300:]}"]
    return ("factory.toml 和构建工具对不上：" + "；".join(problems[:10])) if problems else ""


def _idle(job: Job) -> str:
    """配置里一个文件都对不上的路径，提醒用户核对。"""
    found = config.idle(job.cfg, git.sh(job.wt, "ls-files")[1].splitlines())
    return f"factory.toml 里这些路径在主分支上对不上任何文件，多半写错了：{'；'.join(found[:10])}" if found else ""


def _stale_notes(job: Job) -> str:
    """模块笔记越写越长的、模块已经没了的，提醒清理：后面每个需求的设计都要读它。"""
    folder = job.wt / design.NOTES
    bad = [f"{f.stem}（{'没有这个模块了' if f.stem not in job.cfg['modules'] else f'{n} 行'}）" for f in sorted(folder.glob("*.md"))
           if (n := len(f.read_text(encoding="utf-8", errors="replace").splitlines())) > design.NOTES_LONG or f.stem not in job.cfg["modules"]] if folder.is_dir() else []
    return f"{design.NOTES} 里这些笔记该清理了：{'、'.join(bad)}" if bad else ""


def _unseen(job: Job) -> str:
    """检查读了没登记成输入的文件（build._unseen 记下的），到现在还没登记的，提醒登记。"""
    found = sorted({(r["module"], f) for r in records.rows(job.project) if r.get("step") == "unseen" for f in r["files"]
                    if r["module"] in job.cfg["modules"] and config.owner(job.cfg, f) != r["module"] and r["module"] not in config.users(job.cfg, f)})
    return f"这些文件模块的检查会读，却没写进它的 inputs，改了不会重新验：{'；'.join(f'{m} 读 {f}' for m, f in found[:10])}" if found else ""


def _long_rules(job: Job) -> str:
    """规则文件越写越长的，提醒精简。"""
    size = {f: len((job.wt / f).read_text(encoding="utf-8", errors="replace")) for f in dict.fromkeys(v["file"] for v in job.cfg["rules"]) if (job.wt / f).is_file()}
    long = [f"{f}（{n} 字）" for f, n in size.items() if n > config.RULES_LONG]
    return f"这些规则文件超过 {config.RULES_LONG} 字，每张工单都要带上，精简一下或按路径拆开：{'、'.join(long)}" if long else ""


def _traced(job: Job, name: str, since: str) -> str:
    """兜底查出的问题是哪一批带进来的、那一批的整批门禁为什么没拦住：上次检查通过以后交付的、改到这个模块或它上游的批次。
    记一笔，报表里看得出哪些模块的判断范围老是漏。"""
    project, cfg = job.project, config.load(job.wt)
    paths = [cfg["modules"][m]["path"] for m in {name} | config.upstream(cfg, {name}) if m in cfg["modules"]]
    owner = {j["id"]: j["target"] for j in store.every(project, "jobs", archived=True)}
    tested = {owner.get(r.get("job", "")) for r in records.rows(project) if r.get("module") == name and r.get("step") in ("test", "quick", "full")}
    suspects = [b["id"] for b in store.every(project, "batches") if b["state"] == "delivered" and b.get("delivered", "") >= since
                and any(git.within(a.rstrip("/"), paths) or config.shared(cfg, a.rstrip("/")) or any(git.within(p, [a]) for p in paths)
                        for t in b["tickets"] for a in t["allowed_paths"])]
    untested = [b for b in suspects if b not in tested]
    if suspects:
        records.add(project, step="backstop_miss", module=name, batches=suspects, untested=untested)
    else:
        return "上次检查通过以后没有交付过改到它或它上游的批次，多半是环境或别的来源的改动。"
    return (f"上次检查通过以后改到它或它上游的批次：{'、'.join(suspects)}。"
            + (f"其中 {'、'.join(untested)} 的整批门禁没跑它的测试（当时判断它不受影响）：修的时候看看要不要补测试，或给项目配上范围命令（scope）。" if untested else ""))


KINDS = {"requirement": _requirement, "design": _design, "batch": _batch, "apply": _apply, "check": _check, "daily": _daily, "rules": _rulebook, "checkup": _checkup}


def main() -> int:
    project, key = Path(sys.argv[1]).resolve(), sys.argv[2]
    job = Job(project, key)
    store.change(project, "jobs", key, {"state": "running", "pid": os.getpid(), "children": []})
    job.beat("开工")
    if shutil.which("caffeinate"):     # 有作业在跑时不让电脑空闲休眠；作业结束它跟着退出
        subprocess.Popen(["caffeinate", "-i", "-w", str(os.getpid())], stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    try:
        job.cfg = config.committed(project)
        ok, why = KINDS[job.kind](job)
    except Exception as error:      # noqa: BLE001 —— 各类作业自己没接住的：记下来交给用户，不让看门狗当失联原样重来
        why = _unexpected(job, error).why
        questions.hold(project, questions.Stuck(why, scope="global"))
        ok = False
    store.change(project, "jobs", key, {"state": "done" if ok else "failed", "note": why, "ended": time.time(), "children": []})
    return 0 if ok else 1


if __name__ == "__main__":
    sys.exit(main())
