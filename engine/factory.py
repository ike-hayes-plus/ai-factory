#!/usr/bin/env python3
"""ai-factory 工厂：把 .ai-factory/state/BACKLOG.yaml 里的一批工单逐张做完，再跑整批 full 门禁。

    python3 .ai-factory/engine/factory.py [--once | --no-full]     在工作分支上跑；--once 只做一张，--no-full 不跑整批 full 门禁（队列模式评审后再跑）

每张工单：让 Claude 写完 → 引擎跑 quick 门禁 → 通过就提交白名单内的改动。执行者自己不能构建；没过就把错误发回同一个对话再修，
最多修 4 次，仍不过就置 blocked，依赖它的也置 blocked，别的接着做。执行者声明做不了（AIF_STOP）的不重试。没做完就停下的，
不管什么原因，写好的代码都存成补丁，重跑时恢复；主分支变了打不回去的，告诉执行者补丁在哪，照着它改。
中断（超时、进程退出）后重启，接着白名单内留下的半成品做。原因写进 state/ERRORS_ACTIVE.md。
退出码：0 整批完成（且 full 门禁通过）；1 有阻塞、环境问题或 full 门禁没过；3 按要求暂停。
"""
from __future__ import annotations

import fcntl
import fnmatch
import json
import os
import re
import sys
import tempfile
from datetime import datetime
from pathlib import Path
from typing import Any

sys.dont_write_bytecode = True
sys.path.insert(0, str(Path(__file__).resolve().parent))

import runner  # noqa: E402
from profile_helper import load_profile, parse_yaml_text  # noqa: E402

BACKLOG = ".ai-factory/state/BACKLOG.yaml"
ERRORS = ".ai-factory/state/ERRORS_ACTIVE.md"
PAUSE_FILE = ".ai-factory/state/PAUSE"      # 有这个文件就做完当前工单停下
RUNTIME = ".ai-factory/runtime"
IGNORED = (".ai-factory/runtime/", ".ai-factory/state/")
SAY = "[工厂] "                             # 队列模式把带这个前缀的行记进进度日志
ATTEMPTS = 5        # 不再减：677 张次实测，第 3～5 次仍各有一半修成，多是新错误；每次约 0.1 美元，停下来查原因、代答一次约 2 美元
DEFAULT_TIMEOUT = 1200
EXIT_PAUSED = 3
STATUSES = ("pending", "running", "done", "blocked")


def say(text: str) -> None:
    print(SAY + text, flush=True)


def exec_timeout() -> int:
    return int(os.environ.get("CLAUDE_TIMEOUT_SECONDS") or DEFAULT_TIMEOUT)


def atomic_write(path: Path, content: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp = tempfile.mkstemp(prefix=f".{path.name}.", dir=path.parent)
    with os.fdopen(fd, "w", encoding="utf-8") as f:
        f.write(content)
        f.flush()
        os.fsync(f.fileno())
    os.replace(tmp, path)


# ---------- 工单队列 ----------
def str_list(val: Any) -> list[str]:
    items = val if isinstance(val, list) else [val]
    return [str(x).strip() for x in items if x is not None and str(x).strip()]


def load_backlog(path: Path) -> tuple[dict[str, Any], list[dict[str, Any]]]:
    parsed = parse_yaml_text(path.read_text(encoding="utf-8")) if path.exists() else {}
    parsed = parsed if isinstance(parsed, dict) else {}
    tasks = []
    for item in parsed.get("tasks") or []:
        if isinstance(item, dict) and item.get("id"):
            status = str(item.get("status") or "").strip()
            tasks.append({**item, "id": str(item["id"]).strip(), "title": str(item.get("title") or "").strip(),
                          "status": status if status in STATUSES else "pending",      # 模型写成 todo 之类的当待做，不悄悄跳过
                          **{k: str_list(item.get(k)) for k in ("depends_on", "allowed_paths", "out_of_scope", "acceptance")}})
    return {"batch_id": str(parsed.get("batch_id") or "NONE")}, tasks


def save_backlog(path: Path, meta: dict[str, Any], tasks: list[dict[str, Any]]) -> None:
    lines = [f"batch_id: {json.dumps(meta['batch_id'], ensure_ascii=False)}", "tasks:" if tasks else "tasks: []"]
    for t in tasks:
        pad = "  - "
        for k, v in t.items():
            if isinstance(v, list):
                lines.append(f"{pad}{k}:" + ("" if v else " []"))
                lines += [f"      - {json.dumps(str(x), ensure_ascii=False)}" for x in v]
            else:
                lines.append(f"{pad}{k}: {json.dumps(v, ensure_ascii=False)}")
            pad = "    "
    atomic_write(path, "\n".join(lines) + "\n")


def block_dependents(tasks: list[dict[str, Any]]) -> None:
    blocked = {t["id"] for t in tasks if t["status"] == "blocked"}
    while True:
        more = [t for t in tasks if t["status"] == "pending" and blocked & set(t["depends_on"])]
        if not more:
            return
        for t in more:
            t["status"] = "blocked"
            blocked.add(t["id"])


def next_task(tasks: list[dict[str, Any]]) -> dict[str, Any] | None:
    done = {t["id"] for t in tasks if t["status"] == "done"}
    return next((t for t in tasks if t["status"] == "pending" and set(t["depends_on"]) <= done), None)


# ---------- 工作区改动 ----------
def changed_files(root: Path) -> dict[str, bool]:
    """未提交的改动：路径 → 是不是未跟踪的新文件。状态和运行目录不算。"""
    _, out = runner.sh(["git", "status", "--porcelain", "-z", "-uall", "--no-renames"], root)
    return {e[3:]: e[:2] == "??" for e in out.split("\0") if len(e) > 3 and not e[3:].startswith(IGNORED)}


def within(path: str, allowed: list[str]) -> bool:
    return any(path == a.rstrip("/") or path.startswith(a.rstrip("/") + "/") for a in allowed)


def discard(root: Path, paths: set[str]) -> list[str]:
    """撤掉这些文件的改动，新文件直接删。"""
    files = changed_files(root)
    for p in sorted(paths & set(files)):
        if runner.sh(["git", "cat-file", "-e", f"HEAD:{p}"], root)[0] == 0:
            runner.sh(["git", "checkout", "-q", "HEAD", "--", p], root)
        else:
            runner.sh(["git", "rm", "-q", "--cached", "--ignore-unmatch", "--", p], root)
            (root / p).unlink(missing_ok=True)
    return sorted(paths & set(files))


def save_patch(root: Path, paths: set[str], patch: Path) -> bool:
    files = changed_files(root)
    new = [p for p in paths if files.get(p)]
    if new:
        runner.sh(["git", "add", "-N", "--", *new], root)
    rc, diff = runner.sh(["git", "diff", "--binary", "HEAD", "--", *sorted(paths)], root) if paths else (1, "")
    if new:
        runner.sh(["git", "reset", "-q", "--", *new], root)
    if rc != 0 or not diff.strip():
        return False
    patch.parent.mkdir(parents=True, exist_ok=True)
    patch.write_text(diff, encoding="utf-8")
    return True


def stopped_patch(root: Path, tid: str) -> Path:
    return root / RUNTIME / "stopped" / f"{tid}.patch"


def rejected_patch(root: Path, tid: str) -> Path:
    return stopped_patch(root, tid).with_suffix(".rejected")


def restore_patch(root: Path, tid: str) -> set[str]:
    """把上次停下时存的半成品打回工作区；同一处后来又改过的，按三方合并；还是打不上就把补丁改名留着。"""
    patch = stopped_patch(root, tid)
    if not patch.is_file():
        return set()
    before = set(changed_files(root))
    rc, out = runner.sh(["git", "apply", "--binary", str(patch)], root)
    if rc != 0:
        rc, _ = runner.sh(["git", "apply", "--3way", "--binary", str(patch)], root)
        mine = set(changed_files(root)) - before
        if rc != 0:
            discard(root, mine)
            patch.replace(rejected_patch(root, tid))
            say(f"{tid} 上次停下时的半成品打不回去，让执行者照着补丁改；补丁在 {rejected_patch(root, tid).relative_to(root)}：{out.strip()[:200]}")
            return set()
        runner.sh(["git", "reset", "-q", "--", *sorted(mine)], root)
    patch.unlink()
    return set(changed_files(root)) - before


def commit(root: Path, task: dict[str, Any], paths: set[str]) -> tuple[bool, str]:
    files = sorted(p for p in paths if within(p, task["allowed_paths"]))
    msg = f"feat({task['id']}): {task['title']}"
    for cmd in (["git", "add", "--", *files], ["git", "commit", "-q", "-m", msg, "--", *files]):
        rc, out = runner.sh(cmd, root)
        if rc != 0:
            return False, out.strip()
    return True, f"已提交 {len(files)} 个文件: {msg}"


# ---------- 一张工单 ----------
STOP_RE = re.compile(r"^\W*AIF_STOP[:：]\s*(.+?)\W*$", re.MULTILINE)


def ticket_prompt(root: Path, batch: str, task: dict[str, Any], attempt: int, note: str) -> str:
    contracts = ", ".join(str(p.relative_to(root)) for p in sorted((root / ".ai-factory/contracts").glob(f"CONTRACT-{batch}*.md")))
    allow = " ".join(task["allowed_paths"])
    known = runner.lessons(root)
    parts = [
        f"你在无人值守的流水线里执行工单 {task['id']}（{task['title']}），这是第 {attempt} 次执行。直接改文件完成交付，不反问、不等确认。"
        "CLAUDE.md 和它引用的规则已经加载，不用再读。",
        f"契约：{contracts}。先读和本工单有关的部分。" if contracts else "",
        f"验收标准：{json.dumps(task['acceptance'], ensure_ascii=False)}",
        f"不做：{json.dumps(task['out_of_scope'], ensure_ascii=False)}" if task["out_of_scope"] else "",
        f"只许改这些路径：{allow}",
        "不跑构建、测试和门禁，也跑不了：你结束后由引擎统一跑一次，没过会把错误发回来接着改。所以写完自己通读一遍改动，"
        "核对编译、引用、代码规范和测试断言，没有把握的先查清再写，一次写对。",
        f"以前的工单常在这些检查上没过，写的时候就避开：\n{known}" if known else "",
        "在白名单和约束内确实做不了的（要改白名单外的文件、要全量构建、契约矛盾、缺必需的构件），不反复尝试："
        "写清卡在哪和建议的解法，最后单独一行写 `AIF_STOP: <一句话原因>` 后结束。能解决的错误不许用它。",
        "互不依赖的读取和检查放在同一轮里一起调用。",
    ]
    if note:
        parts.append(f"工作区里可能有本工单上一次的改动，先看 `git diff`，接着改，不从头重写。上一次的情况：\n{note[-1500:]}")
    return "\n".join(p for p in parts if p)


def fix_prompt(tid: str, gate_out: str) -> str:
    return (f"执行工单 {tid}：引擎跑门禁没过，下面是错误。把列出的问题一次改完，同类问题在本工单的改动里一并查，改完就结束，规则和上次一样。"
            f"\n\n```\n{gate_out[-8000:]}\n```")


def write_error(root: Path, title: str, **fields: Any) -> None:
    body = "".join(f"- {k}：{v}\n" for k, v in fields.items() if v)
    atomic_write(root / ERRORS, f"# {title}\n\n- 时间：{datetime.now():%Y-%m-%d %H:%M:%S}\n{body}")


def run_task(root: Path, batch: str, task: dict[str, Any], preexisting: set[str], note: str) -> str:
    """返回 done、blocked 或 env（环境问题，工单留在 pending）。"""
    tid, allow = task["id"], " ".join(task["allowed_paths"])
    cfg = load_profile(root).get("claude") or {}
    tools = str_list(cfg.get("allowed_tools"))
    session = ""        # 上次正常结束的对话：接着它改，不用重读契约和代码
    mine = lambda: set(changed_files(root)) - preexisting

    def shelve() -> dict[str, Any]:
        """停下前把写好的代码存成补丁、撤出工作区：留在原地会被后面的工单当成别人的改动。"""
        saved = save_patch(root, mine(), stopped_patch(root, tid))
        return {"撤掉的文件": discard(root, mine()), "半成品": f"存在 {stopped_patch(root, tid).relative_to(root)}，重跑时自动恢复" if saved else ""}

    for attempt in range(1, ATTEMPTS + 1):
        say(f"{tid} {'开始执行' if attempt == 1 else f'第 {attempt - 1} 次修复'}：{task['title']}")
        log = root / RUNTIME / f"logs/task-{tid}-attempt{attempt}.log"
        rel = log.relative_to(root)
        resumed = bool(session)
        prompt = fix_prompt(tid, note) if session else ticket_prompt(root, batch, task, attempt, note)
        rc, out, use = runner.claude(root, prompt, tools=tools, model=str(cfg.get("model") or ""), timeout=exec_timeout(),
                                     batch=batch, item=tid, log=log, resume=session, say=lambda text: say(f"{tid} {text}"))
        session = use.get("session", "") if rc == 0 else ""
        if runner.unusable(rc, use) and not resumed:      # 接着上次对话做时报错的，下一次换新对话再试
            write_error(root, f"{tid} 没执行：Claude 命令行用不了", 原因=out[-600:], **shelve())
            say(f"{tid} 没执行，Claude 命令行用不了：{out.strip()[-200:]}")
            return "env"

        def finish(ok: bool) -> None:
            runner.record(root, step="ticket", batch=batch, item=tid, attempt=attempt, ok=ok, **use)

        stop = STOP_RE.findall(out)
        if stop:
            finish(False)
            write_error(root, f"{tid} 阻塞：执行者声明做不了", 原因=stop[-1], **shelve(),
                        执行输出=rel, 执行者的说明=f"\n\n```\n{out[-1500:]}\n```")
            say(f"{tid} 执行者声明做不了，阻塞：{stop[-1]}")
            return "blocked"

        if mine():
            say(f"{tid} 写完，跑 quick 门禁")
            rc_gate, gate_out = runner.gate(root, "quick", allow, batch, tid)
        else:
            rc_gate, gate_out = 1, "没有改动任何文件。查不到依赖里的类或接口，用 javap、unzip -l 查依赖包；仍做不了就按要求写 AIF_STOP。"
        ok = rc == 0 and rc_gate == 0
        finish(ok)
        if ok:
            committed, msg = commit(root, task, mine())
            if committed:
                rejected_patch(root, tid).unlink(missing_ok=True)
                say(f"{tid} 完成：{msg}")
                return "done"
            write_error(root, f"{tid} 提交失败", 原因=msg, 执行输出=rel, **shelve())
            say(f"{tid} 提交失败：{msg[:200]}")
            return "blocked"
        # 门禁输出放最后：喂回模型和写进诊断的都是末尾一段
        note = gate_out if session else f"{out[-600:]}\n{gate_out}"
        if rc_gate == 10 or attempt == ATTEMPTS:
            env = rc_gate == 10
            write_error(root, f"{tid} {'遇到环境问题，或要全量构建（退出码 10）' if env else f'阻塞：修了 {ATTEMPTS - 1} 次仍没过'}",
                        **shelve(), 执行输出=f"{RUNTIME}/logs/task-{tid}-attempt*.log", 末尾输出=f"\n\n```\n{note[-1500:]}\n```")
            say(f"{tid} " + ("环境问题，暂停" if env else "修不过，阻塞"))
            return "env" if env else "blocked"
    raise AssertionError("走不到这里")


# ---------- 一批 ----------
def main(argv: list[str]) -> int:
    root = Path.cwd()
    if argv not in ([], ["--once"], ["--no-full"]):
        print(__doc__)
        return 1
    # 门禁通过就自动提交，不能直接落到 main 这类分支上
    branch = runner.sh(["git", "rev-parse", "--abbrev-ref", "HEAD"], root)[1].strip()
    protected = str_list((load_profile(root).get("git") or {}).get("protected_branches")) or ["main", "master", "release/*"]
    if branch == "HEAD" or any(fnmatch.fnmatch(branch, p) for p in protected):
        say(f"拒绝运行：当前分支 {branch} 受保护或处于游离状态，切到工作分支再跑")
        return 1
    (root / RUNTIME / "logs").mkdir(parents=True, exist_ok=True)
    lock = open(root / RUNTIME / "factory.lock", "w")
    try:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except BlockingIOError:
        say("这个工作间已有一个工厂在跑")
        return 1

    path = root / BACKLOG
    meta, tasks = load_backlog(path)
    batch = meta["batch_id"]
    interrupted = {t["id"] for t in tasks if t["status"] == "running"}
    for t in tasks:
        if t["id"] in interrupted:
            t["status"] = "pending"
    block_dependents(tasks)
    save_backlog(path, meta, tasks)

    while (task := next_task(tasks)) is not None:
        if (root / PAUSE_FILE).exists():
            say("按要求暂停，剩下的工单下次启动接着做")
            return EXIT_PAUSED
        tid, before, note = task["id"], set(changed_files(root)), ""
        if not task["allowed_paths"]:
            write_error(root, f"{tid} 阻塞：工单没写 allowed_paths")
            say(f"{tid} 没写 allowed_paths，阻塞")
            result = "blocked"
        else:
            own = {p for p in before if within(p, task["allowed_paths"])} if tid in interrupted else set()
            if own:
                note = "执行中断过，留下了半成品。"
            restored = restore_patch(root, tid)
            if restored:
                note = "上次停下的原因已处理（白名单、验收可能改过，以现在的为准），半成品已恢复。"
            elif rejected_patch(root, tid).is_file():
                note = f"上次写好的代码因为主分支变了打不回来，补丁在 {rejected_patch(root, tid).relative_to(root)}，先读它，照着改到现在的代码上，不从头想。"
            if own or restored:
                say(f"{tid} 接着上次留下的 {len(own | restored)} 个文件做")
            preexisting = before - own
            atomic_write(root / RUNTIME / "preexisting.list", "".join(f"{p}\n" for p in sorted(preexisting)))
            task.update(status="running", started_at=f"{datetime.now():%Y-%m-%d %H:%M:%S}")
            save_backlog(path, meta, tasks)
            result = run_task(root, batch, task, preexisting, note)
        task["status"] = "pending" if result == "env" else result
        block_dependents(tasks)
        save_backlog(path, meta, tasks)
        if result == "env":
            return 1
        if argv == ["--once"]:
            return 0 if result == "done" else 1

    if not tasks or any(t["status"] != "done" for t in tasks):
        say("没有能做的工单：" + ("队列是空的" if not tasks else "有阻塞"))
        return 1
    if argv == ["--no-full"]:
        say("工单全部完成")
        return 0
    if (root / PAUSE_FILE).exists():
        say("工单全部完成，按要求暂停，整批 full 门禁下次启动再跑")
        return EXIT_PAUSED
    say("工单全部完成，跑整批 full 门禁")
    rc, out = runner.gate(root, "full", "", batch)
    if rc != 0:
        write_error(root, "整批 full 门禁没过", 末尾输出=f"\n\n```\n{out[-1500:]}\n```")
        say("整批 full 门禁没过")
        return 1
    say(f"{batch} 全部完成，full 门禁通过")
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
