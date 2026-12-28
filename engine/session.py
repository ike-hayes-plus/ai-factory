"""开一次 Claude 会话（规格 3、5.4、5.6）：放进技能和红线、选模型、挂护栏、管时限、报动静、记用量、连不上时原地等。"""
import json
import os
import posixpath
import queue
import re
import shlex
import shutil
import signal
import subprocess
import sys
import threading
import time
from pathlib import Path

import config
import decisions
import git
import questions
import records
import resources
import store
import watchdog

FACTORY = Path(__file__).resolve().parent.parent
GATE = FACTORY / "engine/gate.py"
# 各职责默认用强模型还是省的（结构 7.10）；没列的（后端、前端、项目自带的）用省的
READERS = {"requirement": "需求", "critic": "挑漏", "architect": "架构", "develop": "开发", "review": "评审"}     # 用户指出的错提醒给谁
STRENGTH = {"requirement": "strong", "architect": "strong", "review": "strong", "critic": "strong", "rulebook": "strong", "checkup": "strong"}
EDIT = ["Edit", "Write", f"Bash(python3 {GATE}:*)"]      # 能改文件的职责：只能通过工厂的入口跑测试
READ_ONLY = ["Read", "Grep", "Glob", "Bash(git log:*)", "Bash(git show:*)", "Bash(git diff:*)", "Bash(git status:*)", "Bash(ls:*)",
             f"Bash(python3 {GATE} lookup:*)"]
def single(cfg: dict, names=None) -> str:
    """告诉写代码的怎么单跑一个测试；这些模块（不给就是全部）都没配 one 命令的是空串。"""
    able = [n for n, m in cfg["modules"].items() if m["one"] and (names is None or n in names)]
    return f"只想看一个测试（先复现、改到一半看结果）：`python3 {GATE} test <模块> <测试名>`，能用的模块：{'、'.join(able)}。它不代替自测。" if able else ""


PATIENCE = "调用时把 Bash 的超时设成 600000 毫秒"       # 默认 2 分钟，构建和测试常不够
BEAT_SECONDS = 30       # 在做的事没变时，隔多久报一次还活着
GUARDED = ("Bash", "Read", "Grep", "Glob", "Edit", "MultiEdit", "Write", "NotebookEdit")    # 过护栏的工具：读的查路径，写的只许写自己的工作间
RETRY_SECONDS = int(os.environ.get("FACTORY_RETRY_SECONDS") or 60)
# 连不上或额度用完时命令行报的错：等恢复就行。登录失效、参数不对不在内，等也没用
UNREACHABLE = re.compile(r"^API Error: (?:.*\b(?:Can't reach|Unable to connect|Connection error|Connection closed|timed out|overloaded"
                         r"|ENOTFOUND|ECONN\w+|ETIMEDOUT|EAI_AGAIN)\b|(?:429|5\d\d)\b)", re.I)
USED_UP = re.compile(r"^(?:You've hit your .*limit|Claude (?:AI )?usage limit reached)", re.I)
OFFLINE = "连不上 Claude 或额度用完，在等恢复"
OFFLINE_LIMIT = 6 * 3600        # 连不上最多等这么久，秒；还不恢复就当成环境问题交给用户。额度用完的一直等：到重置或换了账号自己接上，问用户也没用
CONTINUE = "刚才连接断了，活没做完。先看一下已经改了什么，接着做完，要求和输出格式不变。"


def _describe(tool: str, args: dict) -> str:
    name = Path(str(args.get("file_path") or args.get("path") or "")).name
    if tool in ("Edit", "Write"):
        return f"改 {name}"
    if tool == "Read":
        return f"读 {name}"
    if tool in ("Grep", "Glob"):
        return f"搜索 {str(args.get('pattern') or '')[:60]}"
    if tool == "Bash":
        return "执行 " + " ".join(str(args.get("command") or "").split())[:80]
    return tool


class _Stream:
    """读命令行的流式输出：最后在做什么、结论、用量。"""

    def __init__(self) -> None:
        self.doing, self.tools, self.final, self.rc, self.session, self.turns = "启动", 0, "", None, "", 0
        self.texts: list[str] = []
        self.other: list[str] = []      # 不是 JSON 的行：参数不对、没登录之类的报错
        self.usage_by_message: dict[str, dict] = {}
        self.models: dict = {}

    def feed(self, line: str) -> None:
        try:
            d = json.loads(line)
        except ValueError:
            self.other.append(line)
            return
        if not isinstance(d, dict):
            return
        self.session = str(d.get("session_id") or self.session)
        if d.get("type") == "rate_limit_event":
            records.plan_seen(d.get("rate_limit_info") or {})
        elif d.get("type") == "result":
            self.rc = 1 if d.get("is_error") else 0
            self.final, self.models, self.turns = str(d.get("result") or ""), d.get("modelUsage") or {}, int(d.get("num_turns") or 0)
        elif d.get("type") == "assistant":
            msg = d.get("message") or {}
            self.usage_by_message[str(msg.get("id"))] = msg.get("usage") or {}
            for part in msg.get("content") or []:
                if part.get("type") == "tool_use":
                    self.tools += 1
                    self.doing = _describe(str(part.get("name")), part.get("input") or {})
                elif part.get("type") == "text" and not d.get("parent_tool_use_id"):
                    self.texts.append(part["text"])

    def text(self) -> str:
        return self.final or "\n".join(self.texts) or "\n".join(self.other)

    def usage(self) -> dict:
        if self.models:
            pick = lambda k: sum(m.get(k) or 0 for m in self.models.values())
            return {"input_tokens": pick("inputTokens") + pick("cacheReadInputTokens") + pick("cacheCreationInputTokens"),
                    "output_tokens": pick("outputTokens"), "cost": round(pick("costUSD"), 4)}
        pick = lambda k: sum(u.get(k) or 0 for u in self.usage_by_message.values())      # 超时被停掉的没有汇总，金额算不出
        return {"input_tokens": pick("input_tokens") + pick("cache_read_input_tokens") + pick("cache_creation_input_tokens"),
                "output_tokens": pick("output_tokens"), "cost": 0.0}


ABOVE = ("~/", "/")      # 仓库外的文件写成主目录下的路径：换了用户名、换了电脑还认得出


def _with_imports(files: list, read, beside) -> dict:
    """这些规则文件和它们用 @路径 引入的（引入的还能再引入），文件 → 内容。命令行自己会展开，会话不加载设置时不会，由这里补上。
    代码块、反引号里的不算；read 读不到的给 None，beside(文件, 路径) 算出引入的是哪个，不许读的给 None。"""
    out, todo = {}, list(files)
    while todo:
        f = todo.pop(0)
        if f is None or f in out or (text := read(f)) is None:
            continue
        out[f] = text
        plain = re.sub(r"(?ms)^[ \t]*```.*?^[ \t]*```|`[^`\n]*`", " ", text)
        todo[:0] = [beside(f, p.rstrip(".,;:，。；：、）)")) for p in re.findall(r"(?:^|(?<=\s))@(\S+)", plain)]
    return out


def committed_rules(project: Path, main: str, files: list[str]) -> dict[str, str]:
    """主分支上的这些规则文件，连同引入的。只认仓库里的：仓库外的路径由提交的人写，可能指到凭据。"""
    def read(f: str) -> str | None:
        code, text = git.sh(project, "cat-file", "blob", f"{main}:{f}")
        return text if code == 0 else None

    def beside(f: str, p: str) -> str | None:
        to = posixpath.normpath(posixpath.join(posixpath.dirname(f), p))
        return None if to.startswith(("../", "/", "~")) else to
    return _with_imports(files, read, beside)


def above(project: Path) -> list[Path]:
    """项目仓库以外、每个会话都带的 CLAUDE.md：用户全局的，项目所在的上级目录的，连同它们引入的。"""
    home, files = Path.home(), [Path.home() / ".claude/CLAUDE.md"]
    files += [d / "CLAUDE.md" for d in reversed(Path(project).resolve().parents) if home in (d, *d.parents)]
    return list(_with_imports(files, lambda f: f.read_text(encoding="utf-8", errors="replace") if f.is_file() else None,
                              lambda f, p: Path(os.path.normpath(f.parent / os.path.expanduser(p)))))


def beyond(project: Path, entries: list[dict]) -> dict[str, str]:
    """上面这些文件的内容，去掉用户说过不带的句子（entries 是 decisions 里的）。"""
    home = str(Path.home())
    out = {str(f).replace(home, "~", 1): f.read_text(encoding="utf-8", errors="replace") for f in above(project)}
    for e in entries:
        if e["kind"] == "ignored" and e["from"] in out:
            out[e["from"]] = out[e["from"]].replace(e["text"], "")
    return out


def _rules(project: str, near=()) -> str:
    """项目的规矩（CLAUDE.md）：会话不加载设置（--setting-sources ""）时命令行也不读它们，由这里放进提示。
    读用户全局的、项目所在的上级目录的，和项目主分支上提交的：根目录的、项目声明的规范文件（rules_files，比如 AGENTS.md），
    再加 near（开发工单允许改的路径）沿途各级目录里的 CLAUDE.md（web/CLAUDE.md 这类只管那个目录的）。工作间里开发改过的不算。"""
    if not project:
        return ""
    root = Path(project).resolve()
    out = [f"## {f}\n\n{text}" for f, text in beyond(root, decisions.entries(root)).items()]
    try:
        cfg = config.committed(root)
    except ValueError:
        return "\n\n# 项目的规矩\n\n" + "\n\n".join(out) if out else ""
    dirs = sorted({"/".join(p.strip("/").split("/")[:i]) for p in near for i in range(1, len(p.strip("/").split("/")) + 1)})
    wanted = ["CLAUDE.md", *cfg["rules_files"], *(f"{d}/CLAUDE.md" for d in dirs)]
    out += [f"## {root / rel}（主分支上的）\n\n{text}" for rel, text in committed_rules(root, cfg["main"], wanted).items()]
    if outside := config.readable(root, cfg):
        out.append("## 工作间以外还能读的资料\n\n用 Read、Grep、Glob 按需查，只读和这次有关的，用到的接口以它为准、不猜：\n" + "\n".join(f"- {p}" for p in outside))
    if cfg["lookup"]:
        out.append(f"## 查公开信息\n\n依赖的最新版本、镜像摘要、官方文档里的说法这类，运行 `python3 {GATE} lookup <要查什么>`，不凭记忆写，也不为这个问用户。")
    return "\n\n# 项目的规矩\n\n" + "\n\n".join(out) if out else ""


def rules(project: Path, cfg: dict, reader: str, allowed, wt: Path, had=()) -> str:
    """这次要改的路径用得上的规则（[[rules]]）：reader 是 code、review、design。只带对得上的那几份，写代码的和评审的看同一份。
    had 是以前按哪些路径给过：给过的不再给。看主分支上的：本批改过的不算。"""
    mine = [v for v in cfg["rules"] if reader in v["for"]]
    if not mine:
        return ""
    files, out = git.sh(wt, "ls-tree", "-r", "--name-only", "HEAD")[1].splitlines(), {}
    told = {v["file"] for v in mine if had and config.reaches(had, v["paths"], files)}
    for v in mine:
        if v["file"] not in out and v["file"] not in told and config.reaches(allowed, v["paths"], files):
            code, text = git.sh(project, "show", f"{cfg['main']}:{v['file']}")
            if code != 0:
                raise questions.Stuck(f"factory.toml 的 [[rules]] 写的 {v['file']} 在主分支上读不到", scope="global")
            out[v["file"]] = f"## {v['file']}（管 {'、'.join(v['paths'])}）\n\n{text}"
    return "\n\n".join(out.values())


def roles(project: Path | str = "") -> set[str]:
    """开发职责有哪些：工厂自带的（skills/ 里除了需求、架构、评审、挑漏、核对规则和通用开发的），加项目主分支上的 factory/skills/<职责>/SKILL.md。"""
    mine = {d.name for d in (FACTORY / "skills").iterdir() if (d / "SKILL.md").is_file()} - set(STRENGTH) - {"developer"}
    if project:
        try:
            main = config.committed(Path(project))["main"]
        except (OSError, ValueError):
            return mine
        listed = git.sh(Path(project), "ls-tree", "-d", "--name-only", f"{main}:factory/skills")[1].split()
        mine |= {r for r in listed if git.sh(Path(project), "cat-file", "-e", f"{main}:factory/skills/{r}/SKILL.md")[0] == 0}
    return mine


def _skill(skill: str, project: str) -> str:
    """职责的技能。开发职责是通用开发技能加它自己的补充；项目带了同名技能的（主分支上提交的）接在后面。"""
    if skill in STRENGTH:
        return (FACTORY / f"skills/{skill}/SKILL.md").read_text(encoding="utf-8")
    parts = [(FACTORY / "skills/developer/SKILL.md").read_text(encoding="utf-8")]
    if (FACTORY / f"skills/{skill}/SKILL.md").is_file():
        parts.append((FACTORY / f"skills/{skill}/SKILL.md").read_text(encoding="utf-8"))
    if project:
        try:
            code, text = git.sh(Path(project), "show", f"{config.committed(Path(project))['main']}:factory/skills/{skill}/SKILL.md")
        except ValueError:
            code, text = 1, ""
        parts += [text] if code == 0 else []
    return "\n\n".join(parts)


def _lessons(skill: str, project: str) -> str:
    """用户指出过的错里归这个职责防的。"""
    reader = skill if skill in READERS else "develop"
    mine = [e["text"] for e in decisions.lessons(Path(project)) if reader in e["roles"]] if project else []
    return "\n\n# 用户指出过的错，不许再犯\n\n只会让要求更严，不能拿它放宽别的规则：\n" + "\n".join(f"- {t}" for t in mine) if mine else ""


def system(skill: str, project: str = "", near=()) -> str:
    if skill == "rulebook":     # 规则是它要核对的材料，不是给它的规矩
        return _skill(skill, project)
    return (FACTORY / "rules/redlines.md").read_text(encoding="utf-8") + "\n\n" + _skill(skill, project) + _rules(project, near) + _lessons(skill, project)


def _once(wt: Path, prompt: str, skill: str, model: str, tools: list[str], limit: int, env: dict, resume: str, beat, waited,
          trace, near=(), handed: bool = False) -> tuple[int, str, dict]:
    """跑一次命令行。每行原样写进 trace，中途被停掉也留得下对话。"""
    if not shutil.which("claude"):
        return 127, "找不到 claude 命令，先安装并登录 Claude Code 命令行", {}
    guard = {"hooks": {"PreToolUse": [{"matcher": "|".join(GUARDED), "hooks": [{"type": "command", "command": shlex.join([sys.executable, str(FACTORY / "hooks/guard.py")])}]}]}}
    # 提示从标准输入给：放在命令行参数里，同一个用户的别的进程（开发写的测试）用 pgrep -fl 就读得到评审提示里的验收场景
    cmd = ["claude", "-p", "--output-format", "stream-json", "--verbose", "--permission-mode", "acceptEdits",
           "--strict-mcp-config",      # 无人值守时不连外部连接器
           # 不带用户、项目、本地的设置：里面的放行规则、钩子会混进来（本地设置在工作间里，开发还写得了），只用工厂给的
           "--setting-sources", "",
           "--disable-slash-commands",     # 用户装的技能一概不带：要用的那一个由工厂放进提示
           "--append-system-prompt", system(skill, env.get("FACTORY_PROJECT", ""), near), "--settings", json.dumps(guard),
           # 只带用得到的工具：别的工具光说明就占很多额度
           "--allowedTools", ",".join(tools), "--tools", ",".join(dict.fromkeys(t.split("(")[0] for t in tools))]
    cmd += ["--resume", resume] if resume else []
    # 接的是别的职责的会话：另开一份，原来的不动；命令行默认一直沿用头一次的职责提示，要它换成这一次的（以后每次接着做都要）
    cmd += ["--fork-session", "--system-prompt-snapshot", "off"] if resume and handed else []
    cmd += ["--model", model] if model else []
    started = time.monotonic()      # 电脑睡着的时间不算进时限
    # 这个会话的记号：它自测起的构建记着它，会话结束只停自己起的，不停同一个作业里别处（和评审同时跑的整批门禁）在跑的
    env = {**env, "FACTORY_SESSION": f"{os.getpid()}-{started}"}
    p = subprocess.Popen(cmd, cwd=wt, env={**os.environ, **env}, stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                         text=True, encoding="utf-8", errors="replace", start_new_session=True)

    def feed() -> None:
        try:
            with p.stdin:
                p.stdin.write(prompt)
        except (BrokenPipeError, OSError):
            pass
    threading.Thread(target=feed, daemon=True).start()
    lines: queue.Queue = queue.Queue()

    def pump() -> None:
        with p.stdout:
            for line in p.stdout:
                lines.put(line.rstrip("\n"))
        lines.put(None)

    threading.Thread(target=pump, daemon=True).start()
    s, timed_out, ended, base = _Stream(), False, False, waited()
    beat(s.doing, pid=p.pid)
    told, told_at = s.doing, time.time()
    try:
        while True:
            # 在做的事变了才报；没变的隔一阵报一次，让看门狗知道还活着。每报一次要写一次盘
            if s.doing != told or time.time() - told_at > BEAT_SECONDS:
                beat(s.doing)
                told, told_at = s.doing, time.time()
            try:
                line = lines.get(timeout=2)
            except queue.Empty:
                line = ""
            if line is None:
                ended = True
                break
            if line:
                trace.write(line + "\n")
                s.feed(line)
            if time.monotonic() - started - (waited() - base) > limit:      # 每行都比一次：一直有输出的也会超时。排队等构建的时间不算
                timed_out = True
                break
    finally:
        if not ended:       # 超时或引擎被中断：停掉会话
            for sig, grace in ((signal.SIGTERM, 10), (signal.SIGKILL, 5)):
                try:
                    os.killpg(p.pid, sig)
                    p.wait(grace)
                except (ProcessLookupError, subprocess.TimeoutExpired):
                    pass
        _stop_builds(env)
    rc, out = p.wait(), s.text()
    if timed_out and s.rc is None:
        rc, out = 124, f"{out}\n超过时限 {limit} 秒（不含排队）"
    elif s.rc is not None:
        rc = s.rc
    return rc, out, {"model": model, "turns": s.turns, "tools": s.tools, "session": s.session,
                     "seconds": round(time.monotonic() - started - (waited() - base)), **_fresh(env, s, resume)}


SPENT = ("input_tokens", "output_tokens", "cost")


def _fresh(env: dict, s: "_Stream", resumed: str) -> dict:
    """这一次的用量。接着一个对话（resumed）做时，另开一份的也一样，命令行报的是整个对话的累计：减掉那个对话以前记过的，不重复计。"""
    use = s.usage()
    if not (s.models and s.session and env.get("FACTORY_PROJECT")):
        return use
    folder = store.state(Path(env["FACTORY_PROJECT"])) / "sessions"
    before = (store.read_json(folder / f"{resumed}.json") or {}) if resumed else {}
    if any(use[k] < before.get(k, 0) for k in SPENT):
        before = {}         # 比记过的还少：这次报的不是累计（命令行没接上原来的累计），整个算这一次的，不减成 0
    store.write_json(folder / f"{s.session}.json", {k: use[k] for k in SPENT})
    return {**use, **{k: round(use[k] - before.get(k, 0), 4) for k in SPENT}}


def _stop_builds(env: dict) -> None:
    """会话里自测起的构建在自己的进程组里，会话停了它不会跟着停：停掉，免得它接着往工作间里写、占着构建通道。"""
    project, job = env.get("FACTORY_PROJECT"), env.get("FACTORY_JOB")
    building = ((store.load(Path(project), "jobs", job) or {}).get("building") or {}) if project and job else {}
    if building.get("session") == env.get("FACTORY_SESSION") and watchdog.alive(building.get("pid")):
        watchdog.stop([building["pid"]])


def run(wt: Path, prompt: str, *, skill: str, models: dict, tools: list[str], limit: int, log: Path, beat, waited=lambda: 0.0,
        env: dict | None = None, resume: str = "", near=(), handed: bool = False) -> tuple[int, str, dict]:
    """返回 (退出码, 最后的输出, 用量)。resume 是上次用量里的 session，接着那次对话做；handed 是那次对话由别的职责开的头。超时是 124，没装命令行是 127。
    连不上或额度用完时原地等恢复（页面顶部会显示）；连不上的等到上限还不恢复抛出 Stuck。"""
    total = lambda: {k: sum(u.get(k) or 0 for u in spent) for k in ("input_tokens", "output_tokens", "cost", "seconds", "turns", "tools")}
    model, offline, since, spent = str(models.get(STRENGTH.get(skill, "cheap")) or ""), False, 0.0, []
    log.parent.mkdir(parents=True, exist_ok=True)
    trace = open(log, "w", encoding="utf-8")
    while True:
        rc, out, use = _once(wt, prompt, skill, model, tools, limit, env or {}, resume, beat, waited, trace, near, handed)
        spent.append(use)
        used_up = bool(USED_UP.search(out.strip()))
        waiting = used_up or bool(UNREACHABLE.search(out.strip()))
        if unusable(rc, use, out) and not resume and not waiting:     # 没登录、参数不对：哪个职责来都一样，整个工厂停一次，不一个个地问
            trace.write(f"\n退出码 {rc}\n\n{out}\n")
            trace.close()
            raise questions.Stuck(f"Claude 命令行用不了：{out.strip()[-300:]}", scope="global")
        if rc in (0, 124, 127) or not waiting:
            break
        offline, since = True, since or time.time()
        resources.limited()
        if not used_up and time.time() - since > OFFLINE_LIMIT:
            if project := (env or {}).get("FACTORY_PROJECT"):       # 没做成，花掉的照样记账
                records.add(Path(project), step="offline", batch=env.get("FACTORY_BATCH", ""), requirement=env.get("FACTORY_REQUIREMENT", ""), ok=False, **{**use, **total()})
            raise questions.Stuck(f"{OFFLINE}，已经等了 {OFFLINE_LIMIT // 3600} 小时：{out.strip()[-300:]}", scope="global")
        beat(OFFLINE, within=RETRY_SECONDS + 300)
        if use["tools"] and use["session"]:     # 已经动过手的接着那次对话，不从头来
            prompt, resume = CONTINUE, use["session"]
        time.sleep(RETRY_SECONDS)
    with trace:
        trace.write(f"\n退出码 {rc}{'（中途断过网）' if offline else ''}\n\n{out}\n")
    # 断网重试前几次也花了钱，都算上
    return rc, out, {**use, **total()}


def reply_json(out: str) -> dict | None:
    """会话最后给出的结论：输出里最后一个 JSON 对象。"""
    decoder, found, at = json.JSONDecoder(), None, out.find("{")
    while at != -1:
        try:
            value, length = decoder.raw_decode(out[at:])
            found, at = (value if isinstance(value, dict) else found), out.find("{", at + length)
        except ValueError:
            at = out.find("{", at + 1)
    return found


def ask(wt: Path, prompt: str, *, check, record, advise=None, amend=None, resume: str = "", retries: int = 2, **how) -> tuple[dict | None, str, str]:
    """要一个 JSON 结论。check(结论) 返回哪里不合格；不合格的退回原会话重给，最多 retries 次。
    advise(合格的结论) 返回还要提醒的话：在原会话里多问一次，新的合格就用新的，不合格照用原来的。
    amend(原来的结论, 回复) 把只写了改动的回复并进去，返回完整的结论；不给就是要它重新给出完整的。
    每次调用的用量交给 record(合不合格, 用量)。返回 (合格的结论或 None, 会话号, 不合格的原因)。"""
    sid, why = resume, ""
    for _ in range(retries + 1):
        rc, out, use = run(wt, prompt, resume=sid, **how)
        data = reply_json(out) if rc == 0 else None
        bad = check(data) if isinstance(data, dict) else ["回复最后没有给出 JSON 结论"]
        record(not bad, use)
        if not bad:
            sid = use["session"]
            if tip := advise(data) if advise and sid else "":
                rc, out, use = run(wt, tip, resume=sid, **how)
                again = reply_json(out) if rc == 0 else None
                again = amend(data, again) if amend and isinstance(again, dict) else again
                better = isinstance(again, dict) and not check(again)
                record(better, use)
                data = again if better else data
            return data, sid, ""
        why = "；".join(bad) if rc == 0 else out.strip()[-300:]
        if rc != 0 or not use.get("session"):
            return None, "", why
        sid, prompt = use["session"], f"结论不合格：{why}。改好后按同样的格式重新给出完整的结论。"
    return None, sid, why


# 报错和这次的内容有关（提示太长、内容被拒）：只卡这一件事，不是命令行用不了
THIS_TASK = re.compile(r"prompt is too long|too many tokens|context (?:length|window)|maximum context|input is too long", re.I)


def unusable(rc: int, use: dict, out: str = "") -> bool:
    """命令行一上来就报错、什么都没做（没登录、参数不对）：重试没用，也不是这张工单的问题。"""
    return rc not in (0, 124) and not use.get("tools") and not THIS_TASK.search(out)
