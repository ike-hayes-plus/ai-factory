"""执行一步：调用 Claude 或跑门禁。工厂和队列模式共用。

- 实时动态：正在做什么写进 .ai-factory/runtime/live.json，待办页和 --status 读它。
- 运行记录：每一步完成后往 .ai-factory/state/runs.jsonl 追加一行（用时、排队、用量、是否通过），--stats 汇总它。
- 常犯的错：门禁没过的规则记进运行记录，同一仓库各条线汇总，犯过两张工单以上的写进后面工单的提示；
  只收检查工具报的规则，规则名相同的只留一条；太久没再犯的自动退出。
- 计划的教训：计划写错、诊断步骤自己改好的，记一句进 state/plan-lessons.txt，给后面的规划看最近几条。
  规则里已经写了的、记过的不再记。
- 时限：排队等构建锁的时间（scripts/with_lock.py 记下的）不算。
- 已经没过的门禁不往下跑：脚本报了 VERIFY_FAIL 还没结束的，等它打完错误就停掉，直接去修。
- 连不上 Claude（断网、服务过载、用量到顶）：原地等，恢复后从断的地方接着做，不算失败，不占修复次数，也不找用户。
"""
from __future__ import annotations

import json
import os
import queue
import re
import shutil
import signal
import subprocess
import threading
import time
from pathlib import Path

from questions import now, pid_alive, read_json, write_json

LIVE = ".ai-factory/runtime/live.json"
RUNS = ".ai-factory/state/runs.jsonl"
WAITS = ".ai-factory/runtime/lock-wait"
GATE = ".ai-factory/scripts/gate.sh"
PLAN_LESSONS = ".ai-factory/state/plan-lessons.txt"
LESSONS = 12            # 写进工单提示的规则最多几条
RECENT_GATES = 300      # 每条线只看最近这么多次门禁
# 各家检查工具报错的样子：规则名和说明
RULES = [re.compile(p) for p in (
    r"\.java:\[[\d,]+\] \(\w+\) (?P<rule>[\w#]+): (?P<text>.+)",              # Checkstyle
    r"\.java:\[[\d,]+\] (?:\S+: )?\[(?P<rule>[\w-]+)\] (?P<text>.+)",       # javac、Error Prone
    r"^\s*\d+:\d+\s+error\s+(?P<text>.+?)\s{2,}(?P<rule>\S+)\s*$")]         # ESLint


# 连不上 Claude 时命令行报的错。只认它自己报的结论行，登录失效、请求不合法不在内（等也没用）
UNREACHABLE = re.compile(r"^(?:API Error: (?:.*\b(?:Can't reach|Unable to connect|Connection error|Connection closed|timed out|overloaded|ENOTFOUND|ECONN\w+|ETIMEDOUT|EAI_AGAIN)\b|(?:429|5\d\d)\b)"
                         r"|You've hit your .*limit|Claude (?:AI )?usage limit reached)", re.I)
DOOMED_SECONDS = 120     # 门禁报了没过之后，最多再等它多久收尾
RETRY_SECONDS = int(os.environ.get("AIF_RETRY_SECONDS") or 60)      # 隔多久再试；命令行自己每次已经重试几分钟
CONTINUE = "刚才连接断了，活没做完。先看一下已经改了什么，接着做完，要求和输出格式不变。"


def sh(cmd: list[str], cwd: Path) -> tuple[int, str]:
    p = subprocess.run(cmd, cwd=cwd, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True, errors="replace")
    return p.returncode, p.stdout


# ---------- 排队时间 ----------
def _waits(root: Path) -> list[tuple[float, float | None]]:
    out = []
    for f in (root / WAITS).glob("*.json"):
        d = read_json(f)
        if not isinstance(d, dict):
            continue
        if d.get("end"):
            out.append((d["start"], d["end"]))
        elif pid_alive(d.get("pid"), "with_lock.py"):
            out.append((d["start"], None))
    return sorted(out, key=lambda w: w[0])


def waited(root: Path, since: float) -> float:
    """从 since 到现在排队等构建锁的秒数；同时排的几个只算一份。"""
    total, covered = 0.0, since
    for start, end in _waits(root):
        start, end = max(start, covered), end or time.time()
        if end > start:
            total += end - start
            covered = end
    return total


def queueing(root: Path) -> bool:
    return any(end is None for _, end in _waits(root))


# ---------- 实时动态和运行记录 ----------
def set_live(root: Path, **data) -> None:
    write_json(root / LIVE, {"pid": os.getpid(), "at": time.time(), **data}, sync=False)


def record(root: Path, started: float, **data) -> None:
    wait = waited(root, started)
    if data.get("session"):     # 接着同一个对话做的，命令行报的是整个对话的累计，减掉前几次已记的
        for r in runs(root):
            if r.get("session") == data["session"]:
                for k in ("input_tokens", "cache_read_tokens", "cache_write_tokens", "output_tokens", "cost"):
                    data[k] = round(max(0, data[k] - r[k]), 4)
    row = {"at": now(), **data, "seconds": round(time.time() - started - wait), "wait_seconds": round(wait)}
    f = root / RUNS
    f.parent.mkdir(parents=True, exist_ok=True)
    torn = f.is_file() and f.read_bytes()[-1:] not in (b"", b"\n")      # 死机时只写进去半行的，另起一行
    with open(f, "a", encoding="utf-8") as out:
        out.write("\n" * torn + json.dumps(row, ensure_ascii=False) + "\n")


def runs(root: Path) -> list[dict]:
    """读不出来的行（死机时写了一半）跳过，不连累别的。"""
    f, out = root / RUNS, []
    for line in f.read_text(encoding="utf-8", errors="replace").splitlines() if f.is_file() else []:
        try:
            out.append(json.loads(line))
        except ValueError:
            continue
    return out


def stats(root: Path) -> list[dict]:
    """按批次汇总，按出现先后排。"""
    out: dict[str, dict] = {}
    for r in runs(root):
        s = out.setdefault(r["batch"], {"batch": r["batch"], "tickets": 0, "first_pass": 0, "claude_minutes": 0.0,
                                        "gate_minutes": 0.0, "wait_minutes": 0.0, "output_tokens": 0, "cost": 0.0, "models": set()})
        s["wait_minutes"] += r["wait_seconds"] / 60
        if r["step"] == "gate":
            s["gate_minutes"] += r["seconds"] / 60
            continue
        s["claude_minutes"] += r["seconds"] / 60
        s["output_tokens"] += r["output_tokens"]
        s["cost"] += r["cost"]
        if r["step"] == "ticket":
            s["models"].add(r["model"])
            if r["ok"]:
                s["tickets"] += 1
                s["first_pass"] += r["attempt"] == 1
    for s in out.values():
        s["models"] = sorted(s["models"])
    return list(out.values())


def spending(root: Path) -> dict[str, float]:
    """钱花在哪一步，折合美元，多的在前。"""
    names = {"plan": "规划", "review": "评审", "diagnose": "停下来问", "answer": "停下来问", "ahead": "停下来问"}
    out: dict[str, float] = {}
    for r in runs(root):
        name = names.get(r["step"], "其他") if r["step"] != "ticket" else "写工单" if r["attempt"] == 1 else "返工"
        out[name] = out.get(name, 0) + (r.get("cost") or 0)
    return dict(sorted(((k, v) for k, v in out.items() if v), key=lambda x: -x[1]))


# ---------- 常犯的错 ----------
def broken_rules(out: str) -> dict[str, str]:
    """门禁输出里违反的规则：{规则: 一句例子}。"""
    found: dict[str, str] = {}
    for line in out.splitlines():
        m = next(filter(None, (r.search(line) for r in RULES)), None)
        if m:
            found.setdefault(m["rule"], m["text"].strip()[:160])
    return found


def siblings(root: Path) -> list[Path]:
    """同一仓库的各个工作间。"""
    rc, out = sh(["git", "worktree", "list", "--porcelain"], root)
    return [Path(l[9:]) for l in out.splitlines() if l.startswith("worktree ")] if rc == 0 else [root]


def lessons(root: Path) -> str:
    """两张以上工单犯过的规则，犯得多的在前。"""
    items: dict[str, set[str]] = {}
    example: dict[str, str] = {}
    for wt in siblings(root):
        for r in [r for r in runs(wt) if r["step"] == "gate"][-RECENT_GATES:]:
            for rule, text in (r.get("rules") or {}).items():
                items.setdefault(rule, set()).add(r["item"] or r["batch"])
                example[rule] = text
    top = sorted((k for k, v in items.items() if len(v) > 1), key=lambda k: -len(items[k]))[:LESSONS]
    return "\n".join(f"- {k}：{example[k]}" for k in top)


def add_plan_lesson(root: Path, text: str) -> None:
    if text and f"- {text}" not in plan_lessons(root).splitlines():
        with open(root / PLAN_LESSONS, "a", encoding="utf-8") as f:
            f.write(f"{now()}\t{text}\n")


def plan_lessons(root: Path) -> str:
    rows = [l for wt in siblings(root) if (wt / PLAN_LESSONS).is_file() for l in (wt / PLAN_LESSONS).read_text(encoding="utf-8").splitlines() if l]
    texts = [l.split("\t", 1)[-1] for l in sorted(rows)]
    return "\n".join(f"- {t}" for t in list(dict.fromkeys(texts))[-10:])


# ---------- 门禁 ----------
def gate(root: Path, level: str, allow: str, batch: str, item: str = "", base: str = "") -> tuple[int, str]:
    """跑一次门禁；base 是改动范围的起点，不写就是和主分支的分叉点。"""
    started = time.time()
    set_live(root, batch=batch, item=item, doing=f"跑 {level} 门禁", started=started)
    rc, out = _run_gate(root, level, allow, base)
    ok = rc == 0
    steps = {name: int(sec) for name, sec in re.findall(r"^\[STEP\] (\S+) (\d+)$", out, re.M)}
    repeats: dict[str, int] = {}             # 门禁脚本报出的白跑：同样内容、同样参数又构建了一次
    for name, sec in re.findall(r"^\[REPEAT\] (\S+) (\d+)$", out, re.M):
        repeats[name] = repeats.get(name, 0) + int(sec)
    record(root, started, step="gate", batch=batch, item=item, level=level, ok=ok, steps=steps, repeats=repeats, rules={} if ok else broken_rules(out))
    return rc, out


def _run_gate(root: Path, level: str, allow: str, base: str) -> tuple[int, str]:
    p = subprocess.Popen(["bash", GATE, level, allow], cwd=root, env={**os.environ, **({"AIF_BASE": base} if base else {})},
                         stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True, errors="replace")
    lines: list[str] = []
    failed: list[float] = []

    def pump() -> None:
        assert p.stdout is not None
        with p.stdout:
            for line in p.stdout:
                lines.append(line)
                if line.startswith("VERIFY_FAIL"):
                    failed.append(time.time())

    t = threading.Thread(target=pump, daemon=True)
    t.start()
    while t.is_alive():
        t.join(1)
        if failed and time.time() - failed[0] > DOOMED_SECONDS and p.poll() is None:
            _kill_tree(p.pid)
            t.join(15)
            lines.append("[GATE] 前面已经没过，后面的步骤不再跑，停掉了\n")
            p.wait()
            return 1, "".join(lines)
    return p.wait(), "".join(lines)


def _kill_tree(top: int) -> None:
    """连同它起的所有进程一起停掉。门禁和引擎在同一个进程组，不能按组停。"""
    rows = subprocess.run(["ps", "-axo", "pid=,ppid="], stdout=subprocess.PIPE, text=True).stdout.split()
    kids: dict[int, list[int]] = {}
    for pid, ppid in zip(map(int, rows[::2]), map(int, rows[1::2])):
        kids.setdefault(ppid, []).append(pid)
    found = [top]
    for pid in found:
        found += kids.get(pid, [])
    for sig in (signal.SIGTERM, signal.SIGKILL):
        for pid in found:
            try:
                os.kill(pid, sig)
            except ProcessLookupError:
                pass
        time.sleep(5 if sig == signal.SIGTERM else 0)


# ---------- Claude ----------
def unusable(rc: int, use: dict) -> bool:
    """命令行一上来就报错、什么都没做（没登录、参数不对）：重试没用，也不是工单或批次的问题。"""
    return rc not in (0, 124) and not use.get("tools")


def _describe(tool: str, args: dict) -> str:
    """把一次工具调用说成一句话。"""
    name = Path(str(args.get("file_path") or args.get("path") or "")).name
    if tool in ("Edit", "Write", "NotebookEdit"):
        return f"改 {name}"
    if tool == "Read":
        return f"读 {name}"
    if tool in ("Grep", "Glob"):
        return f"搜索 {str(args.get('pattern') or '')[:60]}"
    if tool == "Bash":
        cmd = str(args.get("command") or "")
        return "执行 " + " ".join(cmd.split())[:80]
    if tool in ("Agent", "Task"):
        return f"派子代理：{str(args.get('description') or '')[:60]}"
    return tool


class _Stream:
    """读 claude 的 stream-json 输出：记下最后在做什么、结论和用量。"""

    def __init__(self) -> None:
        self.doing, self.tools, self.final, self.rc = "启动", 0, "", None
        self.steps: list[str] = []
        self.texts: list[str] = []
        self.other: list[str] = []      # 不是 JSON 的行：命令行参数、登录之类的报错
        self.by_message: dict[str, dict] = {}
        self.models: dict = {}
        self.turns = 0
        self.session = ""

    def feed(self, line: str) -> None:
        try:
            d = json.loads(line)
        except ValueError:
            self.other.append(line)
            return
        if not isinstance(d, dict):
            return
        self.session = str(d.get("session_id") or self.session)
        if d.get("type") == "result":
            self.rc = 1 if d.get("is_error") else 0
            self.final, self.models = str(d.get("result") or ""), d.get("modelUsage") or {}
            self.turns = int(d.get("num_turns") or 0)
        elif d.get("type") == "assistant":
            msg = d.get("message") or {}
            self.by_message[str(msg.get("id"))] = msg.get("usage") or {}
            for part in msg.get("content") or []:
                if part.get("type") == "tool_use":
                    self.tools += 1
                    self.doing = _describe(str(part.get("name")), part.get("input") or {})
                    self.steps.append(f"{now()[11:]} {self.doing}")
                elif part.get("type") == "text" and not d.get("parent_tool_use_id"):
                    self.texts.append(part["text"])

    def text(self) -> str:
        return self.final or "\n".join(self.texts) or "\n".join(self.other)

    def usage(self) -> dict:
        if self.models:
            pick = lambda k: sum(m.get(k) or 0 for m in self.models.values())
            return {"input_tokens": pick("inputTokens"), "cache_read_tokens": pick("cacheReadInputTokens"),
                    "cache_write_tokens": pick("cacheCreationInputTokens"), "output_tokens": pick("outputTokens"),
                    "cost": round(pick("costUSD"), 4)}
        # 超时被停掉的没有汇总行，按已经收到的消息加起来；金额算不出来，记 0
        pick = lambda k: sum(u.get(k) or 0 for u in self.by_message.values())
        return {"input_tokens": pick("input_tokens"), "cache_read_tokens": pick("cache_read_input_tokens"),
                "cache_write_tokens": pick("cache_creation_input_tokens"), "output_tokens": pick("output_tokens"), "cost": 0.0}


def _kill(p: subprocess.Popen) -> None:
    """连它起的构建一起停掉。"""
    for sig, grace in ((signal.SIGTERM, 10), (signal.SIGKILL, 5)):
        try:
            os.killpg(p.pid, sig)
            p.wait(grace)
        except (ProcessLookupError, subprocess.TimeoutExpired):
            pass


def claude(root: Path, prompt: str, *, tools: list[str], model: str, timeout: int, batch: str, item: str, log: Path,
           resume: str = "", say=print) -> tuple[int, str, dict]:
    """返回 (退出码, 最后的输出, 用量)。resume 是上次用量里的 session，接着那次对话做。超时退出码 124，没装 claude 是 127。
    连不上时一直等到恢复才返回；say 用来报断开和恢复。"""
    down = 0.0
    while True:
        rc, out, use = _claude_once(root, prompt, tools=tools, model=model, timeout=timeout, batch=batch, item=item, log=log, resume=resume)
        if rc in (0, 124, 127) or not UNREACHABLE.search(out.strip()):
            if down:
                say(f"Claude 恢复了，断了 {round((time.time() - down) / 60)} 分钟")
            return rc, out, use
        if not down:
            down = time.time()
            say(f"连不上 Claude，等恢复后自动接着做：{out.strip()[:200]}")
        if use["tools"] and use["session"]:     # 已经动过手的，接着那次对话，不从头来
            record(root, use["started"], step="offline", batch=batch, item=item, ok=False, **{k: v for k, v in use.items() if k != "started"})
            prompt, resume = CONTINUE, use["session"]
        set_live(root, batch=batch, item=item, doing="连不上 Claude，等恢复后自动接着做", started=down)
        time.sleep(RETRY_SECONDS)


def _claude_once(root: Path, prompt: str, *, tools: list[str], model: str, timeout: int, batch: str, item: str, log: Path,
                 resume: str) -> tuple[int, str, dict]:
    if not shutil.which("claude"):
        return 127, "找不到 claude 命令，先安装并登录 Claude Code 命令行", {}
    cmd = ["claude", "-p", prompt, "--output-format", "stream-json", "--verbose", "--permission-mode", "acceptEdits",
           "--strict-mcp-config",   # 无人值守时不连任何外部连接器
           "--disallowedTools", f"Bash(bash {GATE}:*)"]   # 门禁只由引擎跑
    if resume:
        cmd += ["--resume", resume]
    if tools:
        # 只带用得到的工具：别的工具光说明就占两万多字，每一轮都要重算一遍额度（实测开场 4.3 万降到 1.7 万）
        cmd += ["--allowedTools", ",".join(tools), "--tools", ",".join(dict.fromkeys(t.split("(")[0] for t in tools))]
    if model:
        cmd += ["--model", model]
    started = time.time()
    p = subprocess.Popen(cmd, cwd=root, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                         text=True, errors="replace", start_new_session=True)
    rows: queue.Queue = queue.Queue()

    def pump() -> None:
        assert p.stdout is not None
        with p.stdout:
            for line in p.stdout:
                rows.put(line.rstrip("\n"))
        rows.put(None)

    threading.Thread(target=pump, daemon=True).start()
    s, timed_out, ended, last = _Stream(), False, False, time.time()
    try:
        while True:
            set_live(root, batch=batch, item=item, doing=s.doing, tools=s.tools, started=started, last=last)
            try:
                line = rows.get(timeout=2)
            except queue.Empty:
                if time.time() - started - waited(root, started) > timeout:
                    timed_out = True
                    break
                continue
            if line is None:
                ended = True
                break
            s.feed(line)
            last = time.time()
    finally:
        if not ended:   # 超时或被中断
            _kill(p)
    rc = p.wait()
    out = s.text()
    if timed_out and s.rc is None:
        rc, out = 124, f"{out}\n执行超时：{timeout} 秒（不含排队）"
    elif s.rc is not None:
        rc = s.rc
    log.parent.mkdir(parents=True, exist_ok=True)
    log.write_text(f"退出码 {rc}\n\n# 过程\n" + "\n".join(s.steps) + f"\n\n# 输出\n{out}\n", encoding="utf-8")
    return rc, out, {"started": started, "model": model, "turns": s.turns, "tools": s.tools, "session": s.session, **s.usage()}
