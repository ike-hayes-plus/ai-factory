#!/usr/bin/env python3
"""ai-factory 待办页和看门狗：一台机器一个，管所有跑队列模式的工作间。

    hub.py install          装成后台服务并启动（macOS launchd：登录自动起，意外退出自动拉起）；改了代码再跑一次就更新
    hub.py uninstall        停掉并卸载后台服务
    hub.py serve            在前台跑（没有 launchd 的系统，或调试用）
    hub.py open             在浏览器打开待办页
    hub.py menu             终端菜单：看进度、答问题、启动暂停，按数字选；远程登录进来也能用，不经过模型、不花用量
    hub.py status           看各条线的进度
    hub.py start [线]       启动，不写哪条线就是全部
    hub.py pause [线]       暂停：做完手上这一步停下
    hub.py list [--json]    列出等你定的事和异常
    hub.py slow             列出最近一天跑得太久、排队太久、白跑了的门禁，开会话的人据此改；不影响继续跑，不列到待办页
    hub.py auto [时:分|off]  到这个时刻之前不问人，有问题自动按推荐项定；撤不回的、要全量的、花钱的、合入前确认的仍留着，其他批次照跑
    hub.py answer           在终端里逐个回答
    hub.py answer <编号> <选项序号 或 "你的决定"> [第二个问题的 ...]   直接回答一个问题

待办页只监听本机 127.0.0.1，设置在 ~/.ai-factory/hub/config.json：port 端口（缺省 8765），dialog 填 false 就不弹对话框。工作间由队列模式启动时自动登记。
看门狗每隔几秒看一遍：队列模式进程意外没了就自动重启，接着断的地方跑（一条线一天最多 3 次，再断就列为异常；要停用暂停，别杀进程）；
很久没有进展也列为异常。有线在跑时不让电脑空闲休眠（合上盖子仍会休眠）。新问题和异常在电脑上弹一次对话框，同一件事只弹一次。
"""
from __future__ import annotations

import datetime as _dt
import http.server
import json
import os
import re
import secrets
import subprocess
import sys
import threading
import time
import urllib.error
import urllib.request
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import autopilot  # noqa: E402
import questions as qs  # noqa: E402
import runner  # noqa: E402

DEFAULT_PORT = 8765
CHECK_MINUTES = 15         # 一步跑满这么久就开始查：有没有新进展，单张工单的门禁另查比平时慢多少
QUEUE_MINUTES = 90         # 排队超过这么久告诉用户；先来先跑，一般是前面几条线的整批，也可能是占着道的卡住了
STALL_MINUTES = 45         # 不在跑 Claude 也不在跑门禁，日志这么久没动静算卡住
SLOW_TIMES, SLOW_SAMPLE = 1.5, 100     # 单张工单的门禁超过最近这么多次通过用时的九成位的这么多倍，算不正常；整批的大小差很多，只看进展
# 门禁日志里算"有进展"的行：Maven 跑完一个测试类、开始一个模块或一个插件，Vitest 跑完一个测试文件，各步骤的起止。应用日志一直在刷不算
PROGRESS = re.compile(r"Tests run:.* -- in |^\[INFO\] Building .*\[\d+/\d+\]|^\[INFO\] --- \S+:\S+|✓|^== |^\[STEP\] ", re.M)
PROGRESS_FILE = ".ai-factory/runtime/gate-progress.json"
SLOW_MINUTES = {"quick": 5, "full": 15}   # 门禁超过这么久算慢
WAIT_MINUTES = {"quick": 5, "full": 20}    # 排队超过这么久算慢；整批的一次只跑一个，几条线撞上时等别人跑完一次是正常的
REPEAT_SECONDS = 30                        # 一次门禁里白跑超过这么久才列
SCAN_SECONDS = 5
REVIVE_PER_DAY = 3
AUTO_PER_BATCH = 2        # 自动按推荐定，同一批同一个问题（标题相同）最多几次；还停在那里就留给人。
                          # 原来按批算：一批先后停在四个不同的问题上，第三个起没人答，白等了一夜
NOT_AUTO = re.compile(r"(撤不回|不能撤回|无法撤回|不可撤|不能恢复|删库|删除数据|付费|花钱|收费|推送|作废|(?<!不跑)(?<!不用跑)(?<!不用)全量)")
LABEL = "com.ai-factory.hub"
PLIST = Path.home() / f"Library/LaunchAgents/{LABEL}.plist"


def config() -> dict:
    cfg = qs.read_json(qs.HUB_DIR / "config.json")
    return cfg if isinstance(cfg, dict) else {}


def port() -> int:
    return int(config().get("port") or DEFAULT_PORT)


# ---------- 扫描 ----------
def _gate_quiet_minutes(wt: Path, live: dict) -> int:
    """这次门禁几分钟没有新进展。每次只读日志新写的部分，读到哪、最近一次进展的时间存进文件，后台服务重启、命令行查看都接着算。

    一个日志里没见过认得的进展行（别的构建工具），有新内容就算有进展。排队时不计时。
    """
    f, now = wt / PROGRESS_FILE, time.time()
    old = qs.read_json(f)
    st = old if isinstance(old, dict) and old.get("gate") == live["started"] else {"gate": live["started"], "at": now, "logs": {}}
    at, logs = now if live["queueing"] else st["at"], dict(st["logs"])
    for log in (wt / ".ai-factory/runtime/logs").glob("*.log"):
        if not log.name.startswith(("verify-", "gate-")) or log.stat().st_mtime < live["started"]:
            continue
        offset, known = logs.get(log.name, (0, False))
        if log.stat().st_size < offset:        # 这一步重新开始写了
            offset, known = 0, False
        with open(log, "rb") as h:
            h.seek(offset)
            new = h.read()
        new = new[:new.rfind(b"\n") + 1]       # 没写完的那一行下次再看
        if not new:
            continue
        hit = bool(PROGRESS.search(new.decode("utf-8", errors="replace")))
        if hit or not known:
            at = now
        logs[log.name] = [offset + len(new), known or hit]
    st = {"gate": live["started"], "at": at, "logs": logs}
    if st != old:
        qs.write_json(f, st, sync=False)
    return int((now - at) // 60)


def usual_minutes(wts: list[Path]) -> dict[str, float]:
    """门禁级别 → 单张工单的门禁超过几分钟算不正常；通过的次数太少的不判断。整批的（含合入前复查）不算在内。"""
    took: dict[str, list[tuple[str, int]]] = {}
    for wt in wts:
        for r in runner.runs(wt):
            if r["step"] == "gate" and r["ok"] and r.get("item"):
                took.setdefault(r["level"], []).append((r["at"], r["seconds"]))
    out = {}
    for level, rows in took.items():
        recent = sorted(s for _, s in sorted(rows)[-SLOW_SAMPLE:])
        if len(recent) >= 10:
            out[level] = max(CHECK_MINUTES, recent[len(recent) * 9 // 10] * SLOW_TIMES / 60)
    return out


def live_alerts(wt: Path, live: dict, usual: dict[str, float]) -> list[dict]:
    """正在跑的这一步：排队太久、没有进展；单张工单的门禁还看比平时慢不慢。"""
    alert = lambda kind, text: [{"id": f"{kind}-{wt.name}-{live['started']:.0f}", "kind": kind, "line": wt.name, "text": text}]
    gate = re.match(r"跑 (\w+) 门禁", live["doing"])
    quiet = _gate_quiet_minutes(wt, live) if gate else live["quiet_seconds"] // 60      # 没跑满也要记，进展从头算起
    if live["queueing"]:
        waited = live["wait_seconds"] // 60
        return alert("queue", f"{live['doing']}，排队等构建已经 {waited} 分钟") if waited >= QUEUE_MINUTES else []
    ran = live["seconds"] // 60
    if ran < CHECK_MINUTES:
        return []
    if quiet >= CHECK_MINUTES:
        return alert("stall", f"{live['doing']}，已经 {quiet} 分钟没有" + ("新的测试类或模块跑完" if gate else "动静"))
    limit = usual.get(gate[1]) if gate and live["item"] else None      # Claude 的步骤有时限，不另外判断慢不慢
    if limit and ran > limit:
        return alert("slow", f"{live['doing']}已经 {ran} 分钟，平时九成在 {limit / SLOW_TIMES:.0f} 分钟以内")
    return []


def line_alerts(wt: Path, st: dict, usual: dict[str, float] | None = None) -> list[dict]:
    """进程意外退出、很久没进展、排队或门禁太久。id 里带时间，同一次异常编号不变。"""
    eng = st["engine"]
    state, at = eng.get("state"), eng.get("at", "")
    if state in ("running", "waiting", "depends") and not qs.pid_alive(eng.get("pid"), "autopilot.py"):
        return [{"id": f"crash-{wt.name}-{eng.get('pid')}", "kind": "crash", "line": wt.name,
                 "text": "意外退出了，点启动会从断的地方接着跑"}]
    if state == "running" and st["live"]:
        return live_alerts(wt, st["live"], usual or {})
    last = st["last"]
    idle = last["minutes"] if last else 0
    if state == "running" and idle >= STALL_MINUTES:
        return [{"id": f"stall-{wt.name}-{last['at']}", "kind": "stall", "line": wt.name,
                 "text": f"已经 {idle} 分钟没有进展，最后一条：{last['text'][:120]}"}]
    return []


def slow_gates(wt: Path) -> list[str]:
    """最近一天跑得太久、排队太久，或内容没变又跑了一遍的门禁，每次一行。"""
    out, since = [], f"{_dt.datetime.now() - _dt.timedelta(days=1):%Y-%m-%d %H:%M:%S}"
    for r in runner.runs(wt):
        if r["step"] != "gate" or r["at"] < since:
            continue
        why, level = [], r["level"]
        if r["seconds"] > SLOW_MINUTES.get(level, 60) * 60:
            steps = sorted((r.get("steps") or {}).items(), key=lambda s: -s[1])[:2]
            why.append(f"跑了 {r['seconds'] // 60} 分钟" + (f"（{'、'.join(f'{n} {s // 60} 分钟' for n, s in steps)}）" if steps else ""))
        if r["wait_seconds"] > WAIT_MINUTES.get(level, 60) * 60:
            why.append(f"排队 {r['wait_seconds'] // 60} 分钟")
        repeats = r.get("repeats") or {}
        if sum(repeats.values()) >= REPEAT_SECONDS:
            why.append(f"白跑了 {sum(repeats.values())} 秒：{'、'.join(repeats)}")
        if why:
            out.append(f"{r['at'][5:16]} {wt.name} {r['item'] or r['batch']} {level}：{'，'.join(why)}")
    return out


def stuck_deps(lines: list[dict]) -> list[dict]:
    """等别的批次合入、但一路等下去没有一条线在干活：对方的线没在跑、那一批先放着了，或几条线互相等。有线在干活的是正常排队。"""
    out = []
    waits = lambda st: st["autopilot"] and st["engine"].get("state") == "depends"
    deps = lambda st: [d for d in (st["engine"].get("note") or "").split("、") if d]
    owner = {q["batch"]: (o, q) for o in reversed(lines) for q in o["queue"] if q["status"] != "merged"}

    def moving(st: dict, seen: tuple[str, ...] = ()) -> bool:
        if not waits(st):
            return bool(st["autopilot"])
        return st["name"] not in seen and any(q["status"] != "on-hold" and moving(o, (*seen, st["name"])) for o, q in (owner[d] for d in deps(st) if d in owner))

    for st in filter(waits, lines):
        for dep in deps(st):
            o, q = owner.get(dep, (st, None))
            if o is st:
                continue    # 等自己后面的批次，根子在它等的别的线上
            if q["status"] == "on-hold" or not moving(o):
                why = "先放着了" if q["status"] == "on-hold" else "所在的线也在等别的批次" if o["autopilot"] else "所在的线没在跑"
                out.append({"id": f"deps-{st['name']}-{dep}-{st['engine'].get('at')}", "kind": "deps", "line": st["name"],
                            "text": f"在等 {dep} 合入，但它{why}（{o['name']}）"})
    return out


def scan() -> dict:
    lines, alerts, waiting, recent = [], [], [], []
    usual = usual_minutes(qs.lines())
    for wt in qs.lines():
        try:
            st = autopilot.collect_status(wt)
            qall = qs.load_all(wt)
        except Exception as e:  # 一条线的状态文件坏了，不能连累别的线
            alerts.append({"id": f"broken-{wt.name}-{type(e).__name__}", "kind": "broken", "line": wt.name, "text": f"状态读不出来：{e}"})
            continue
        st["log"] = tail_log(wt)
        lines.append(st)
        alerts += line_alerts(wt, st, usual)
        for q in qall:
            item = {"line": wt.name, **{k: q[k] for k in ("id", "batch", "kind", "title", "asks", "created", "state")}}
            if q["state"] == "open" and not q["answer"]:
                item["detail"] = detail(wt, q)
                waiting.append(item)
            elif q["answer"]:
                item.update(answer=qs.answer_text(q), at=q["answer"]["at"], via=q["answer"]["via"])
                recent.append(item)
    alerts += stuck_deps(lines)
    recent.sort(key=lambda q: q["at"], reverse=True)
    waiting.sort(key=lambda q: q["created"])
    return {"at": qs.now(), "lines": lines, "alerts": alerts, "waiting": waiting, "recent": recent[:10]}


def detail(wt: Path, q: dict) -> str:
    f = qs.ap_dir(wt) / q["detail"] if q.get("detail") else None
    return f.read_text(encoding="utf-8", errors="replace")[:20000] if f and f.is_file() else ""


def tail_log(wt: Path, n: int = 12) -> list[str]:
    f = qs.ap_dir(wt) / "LOG.md"
    if not f.is_file():
        return []
    rows = [l[2:] for l in f.read_text(encoding="utf-8", errors="replace").splitlines() if re.match(r"^- \d{4}-", l)]
    return [r[:300] for r in rows[-n:]]


def find(qid: str) -> Path:
    for wt in qs.lines():
        if any(q["id"] == qid for q in qs.load_all(wt)):
            return wt
    raise qs.AnswerError(f"没有这个问题：{qid}")


def line_by_name(name: str) -> Path:
    wt = next((w for w in qs.lines() if w.name == name), None)
    if wt is None:
        raise qs.AnswerError(f"没有这条线：{name}")
    return wt


# ---------- 启动和暂停 ----------
def start_line(wt: Path) -> str:
    ap_on, fac_on = autopilot._running_here(wt.resolve())
    pause = wt / ".ai-factory/state/PAUSE"
    if ap_on and pause.exists():
        pause.unlink(missing_ok=True)
        return "已取消暂停，接着跑"
    if ap_on:
        raise qs.AnswerError("已经在跑了")
    if fac_on:
        raise qs.AnswerError("上次留下的工单还在收尾，过几分钟再点启动")
    log = wt / ".ai-factory/runtime/logs/autopilot-console.log"
    log.parent.mkdir(parents=True, exist_ok=True)
    with open(log, "ab") as out:
        # 独立会话：待办页重启、终端关掉都不影响它
        p = subprocess.Popen([sys.executable, ".ai-factory/engine/autopilot.py"], cwd=wt, stdin=subprocess.DEVNULL,
                             stdout=out, stderr=subprocess.STDOUT, start_new_session=True)
    threading.Thread(target=p.wait, daemon=True).start()
    time.sleep(1.5)
    if p.poll() not in (None, 0):
        raise qs.AnswerError(f"没启动起来：{log.read_text(encoding='utf-8', errors='replace').strip()[-300:]}")
    return "已启动"


def pause_line(wt: Path) -> str:
    (wt / ".ai-factory/state/PAUSE").touch()
    return "已要求暂停，做完手上这一步就停"


def revive(data: dict) -> list[str]:
    """意外退出的线自动重启，返回重启了哪些。已要求暂停的、一天断太多次的不动，留给人看。"""
    f, day, done = qs.HUB_DIR / "revived.json", time.time() - 86400, []
    log = qs.read_json(f)
    log = log if isinstance(log, dict) else {}
    by_name = {st["name"]: st for st in data["lines"]}
    for a in data["alerts"]:
        past = [t for t in log.get(a["line"], []) if t > day]
        if a["kind"] != "crash" or by_name[a["line"]]["paused"] or len(past) >= REVIVE_PER_DAY:
            continue
        wt = Path(by_name[a["line"]]["worktree"])
        if autopilot._running_here(wt.resolve())[1]:
            continue        # 留下的工单还在收尾，等它做完
        log[a["line"]] = past + [time.time()]
        qs.write_json(f, log)
        try:
            start_line(wt)
            done.append(a["line"])
        except qs.AnswerError as e:
            print(f"{qs.now()} {a['line']} 自动重启失败：{e}", file=sys.stderr, flush=True)
    return done


# ---------- 提醒 ----------
def auto_until() -> float:
    return float((qs.read_json(qs.HUB_DIR / "auto.json") or {}).get("until") or 0)


def auto_answer(wt: Path) -> list[str]:
    """用户说了到点前别问：等用户的问题按推荐项定。拿不准能不能撤回的不碰，留在待办页。"""
    auto = qs.read_json(qs.HUB_DIR / "auto.json") or {}
    if time.time() >= auto_until():
        return []
    done = []
    for q in qs.waiting(wt):
        used = sum(1 for x in qs.load_all(wt) if x["batch"] == q["batch"] and x["title"] == q["title"] and (x["answer"] or {}).get("via", "").startswith("自动") and x["answer"]["at"] >= auto["at"])
        wait = 300 * used if q["kind"] == "line" or q.get("env") else 0       # 环境问题隔一阵再试
        if q["kind"] == "approval" or used >= AUTO_PER_BATCH or time.time() - _dt.datetime.fromisoformat(q["created"]).timestamp() < wait:
            continue
        picks = [next((i for i, o in enumerate(a["options"]) if o["recommended"]), None) for a in q["asks"]]
        if any(i is None or a["options"][i]["action"] in ("hold", "stop") or NOT_AUTO.search(a["options"][i]["label"] + a["options"][i]["detail"]) for i, a in zip(picks, q["asks"])):
            continue
        try:
            qs.answer(wt, q["id"], [{"option": i} for i in picks], "自动按推荐（用户说到点前不要问）")
        except qs.AnswerError:
            continue
        done.append(f"{wt.name} {q['batch']} {q['title']}：按推荐定了")
    return done


def cmd_auto(args: list[str]) -> int:
    f = qs.HUB_DIR / "auto.json"
    if args and args[0] == "off":
        f.unlink(missing_ok=True)
    elif args:
        now = _dt.datetime.now()
        end = now.replace(hour=int(args[0].split(":")[0]), minute=int(args[0].split(":")[1]), second=0, microsecond=0)
        end += _dt.timedelta(days=end <= now)
        qs.write_json(f, {"until": end.timestamp(), "at": qs.now()})
    left = auto_until()
    print(f"{_dt.datetime.fromtimestamp(left):%m-%d %H:%M} 之前自动按推荐定" if left > time.time() else "没开，有问题照常等人")
    return 0


def events(data: dict) -> list[dict]:
    """要告诉用户的事：新问题和异常。"""
    out = [{"id": a["id"], "line": a["line"], "text": f"{a['line']}：{a['text']}"} for a in data["alerts"]]
    return out + [{"id": q["id"], "line": q["line"], "text": f"{q['line']} {q['batch']}：{q['title']}"} for q in data["waiting"]]


def fresh(data: dict) -> list[dict]:
    """还没弹过框的；弹过的记下来，已经消失的清掉。"""
    f = qs.HUB_DIR / "dialog.json"
    seen = set(qs.read_json(f) or [])
    evs = events(data)
    new = [e for e in evs if e["id"] not in seen]
    ids = [e["id"] for e in evs]
    if new or seen - set(ids):
        qs.write_json(f, ids)
    return new


def dialog(evs: list[dict]) -> None:
    text = "\n".join(e["text"] for e in evs[:5])[:600]
    esc = text.replace("\\", "\\\\").replace('"', '\\"')
    script = (f'display dialog "{esc}" with title "ai-factory：有事等你" buttons {{"知道了", "打开待办页"}} '
              'default button "打开待办页" with icon caution')
    p = subprocess.run(["osascript", "-e", script], stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, text=True)
    if "打开待办页" in p.stdout:
        subprocess.run(["open", url()])


class Hub:
    def __init__(self) -> None:
        self.token = secrets.token_urlsafe(24)
        self.lock = threading.Lock()
        self.data = scan()
        self.awake: subprocess.Popen | None = None

    def keep_awake(self, on: bool) -> None:
        """有线在跑就不让电脑空闲休眠；合上盖子仍会休眠。"""
        if on and sys.platform == "darwin" and (self.awake is None or self.awake.poll() is not None):
            self.awake = subprocess.Popen(["/usr/bin/caffeinate", "-is", "-w", str(os.getpid())])
        elif not on and self.awake is not None:
            self.awake.terminate()
            self.awake.wait()
            self.awake = None

    def refresh(self) -> dict:
        with self.lock:
            self.data = scan()
            return self.data

    def loop(self) -> None:
        while True:
            time.sleep(SCAN_SECONDS)
            try:
                data = self.refresh()
                for line in [x for wt in qs.lines() for x in auto_answer(wt)]:
                    print(f"{qs.now()} {line}", flush=True)
                if back := revive(data):
                    print(f"{qs.now()} 意外退出，已自动重启：{'、'.join(back)}", flush=True)
                    data = self.refresh()
                self.keep_awake(any(st["autopilot"] for st in data["lines"]))
                new = fresh(data)
                if new and sys.platform == "darwin" and config().get("dialog", True):
                    threading.Thread(target=dialog, args=(new,), daemon=True).start()
            except Exception as e:  # 看门狗自己不能因为一次读失败就停
                print(f"{qs.now()} 扫描失败：{type(e).__name__} {e}", file=sys.stderr, flush=True)


# ---------- 网页 ----------
def make_handler(hub: Hub):
    page = (Path(__file__).resolve().parent / "hub.html").read_text(encoding="utf-8").replace("__TOKEN__", hub.token)

    class Handler(http.server.BaseHTTPRequestHandler):
        def log_message(self, *args) -> None:
            pass

        def reply(self, code: int, body: str, ctype: str = "application/json") -> None:
            raw = body.encode("utf-8")
            self.send_response(code)
            self.send_header("Content-Type", f"{ctype}; charset=utf-8")
            self.send_header("Content-Length", str(len(raw)))
            self.send_header("Cache-Control", "no-store")
            self.send_header("X-Content-Type-Options", "nosniff")
            self.send_header("Content-Security-Policy", "default-src 'none'; style-src 'unsafe-inline'; script-src 'unsafe-inline'; connect-src 'self'; frame-ancestors 'none'")
            self.end_headers()
            self.wfile.write(raw)

        def local(self) -> bool:
            """只认本机地址，挡住别的网站借域名解析打进来。"""
            p = self.server.server_address[1]
            if self.headers.get("Host") in (f"127.0.0.1:{p}", f"localhost:{p}"):
                return True
            self.reply(403, '{"error": "只能从本机打开"}')
            return False

        def do_GET(self) -> None:
            if not self.local():
                return
            if self.path == "/":
                self.reply(200, page, "text/html")
            elif self.path == "/api/state":
                self.reply(200, json.dumps(hub.data, ensure_ascii=False))
            else:
                self.reply(404, '{"error": "没有这个页面"}')

        def do_POST(self) -> None:
            if not self.local():
                return
            if not secrets.compare_digest(self.headers.get("X-AIF-Token") or "", hub.token):
                self.reply(403, '{"error": "页面过期了，刷新一下再操作"}')
                return
            try:
                size = int(self.headers.get("Content-Length") or 0)
                if not 0 < size <= 100_000:
                    raise ValueError("请求大小不对")
                body = json.loads(self.rfile.read(size))
                if self.path == "/api/answer":
                    qs.answer(find(str(body["id"])), str(body["id"]), body["choices"], "待办页")
                    msg = "已收到"
                elif self.path == "/api/start":
                    msg = start_line(line_by_name(str(body["line"])))
                elif self.path == "/api/pause":
                    msg = pause_line(line_by_name(str(body["line"])))
                else:
                    self.reply(404, '{"error": "没有这个操作"}')
                    return
            except (qs.AnswerError, ValueError, KeyError, TypeError) as e:
                self.reply(409, json.dumps({"error": str(e)}, ensure_ascii=False))
                return
            hub.refresh()
            self.reply(200, json.dumps({"ok": msg}, ensure_ascii=False))

    return Handler


def url() -> str:
    return f"http://127.0.0.1:{port()}/"


def cmd_serve() -> int:
    if qs.hub_alive():
        print(f"待办页已经在跑：{url()}")
        return 1
    autopilot.ensure_claude_on_path()
    hub = Hub()
    srv = http.server.ThreadingHTTPServer(("127.0.0.1", port()), make_handler(hub))
    qs.write_json(qs.HUB_DIR / "hub.json", {"pid": os.getpid(), "at": qs.now()})
    threading.Thread(target=hub.loop, daemon=True).start()
    print(f"待办页：{url()}", flush=True)
    try:
        srv.serve_forever()
    except KeyboardInterrupt:
        pass
    return 0


# ---------- 后台服务 ----------
def cmd_install() -> int:
    if sys.platform != "darwin":
        print("后台服务只支持 macOS；别的系统用 hub.py serve，交给自己的服务管理器")
        return 1
    import plistlib
    qs.HUB_DIR.mkdir(parents=True, exist_ok=True)
    env = {k: os.environ[k] for k in ("PATH", "LANG", "AIF_HUB_DIR", "JAVA_HOME") if os.environ.get(k)}
    env.setdefault("LANG", "zh_CN.UTF-8")
    PLIST.parent.mkdir(parents=True, exist_ok=True)
    PLIST.write_bytes(plistlib.dumps({
        "Label": LABEL, "ProgramArguments": [sys.executable, str(Path(__file__).resolve()), "serve"],
        "RunAtLoad": True, "KeepAlive": True, "ThrottleInterval": 10, "AbandonProcessGroup": True,
        "EnvironmentVariables": env, "ProcessType": "Interactive",
        "StandardOutPath": str(qs.HUB_DIR / "hub.log"), "StandardErrorPath": str(qs.HUB_DIR / "hub.log")}))
    dom = f"gui/{os.getuid()}"
    subprocess.run(["launchctl", "bootout", f"{dom}/{LABEL}"], stderr=subprocess.DEVNULL)
    for _ in range(20):
        p = subprocess.run(["launchctl", "bootstrap", dom, str(PLIST)], stderr=subprocess.PIPE, text=True)
        if p.returncode == 0:
            break
        time.sleep(0.5)
    else:
        print(f"装不上后台服务：{p.stderr.strip()}")
        return 1
    for _ in range(40):
        if qs.hub_alive():
            print(f"后台服务已启动，待办页：{url()}")
            return 0
        time.sleep(0.25)
    print(f"服务没起来，看日志 {qs.HUB_DIR / 'hub.log'}")
    return 1


def cmd_uninstall() -> int:
    subprocess.run(["launchctl", "bootout", f"gui/{os.getuid()}/{LABEL}"], stderr=subprocess.DEVNULL)
    PLIST.unlink(missing_ok=True)
    print("后台服务已卸载")
    return 0


# ---------- 命令行 ----------
def show(q: dict, n: int | None = None) -> None:
    print(f"\n{f'[{n}] ' if n else ''}{q['line']} {q['batch']}：{q['title']}\n    编号 {q['id']}，{q['created']} 起等你")
    for k, a in enumerate(q["asks"], 1):
        print(f"  {f'问题 {k}：' if len(q['asks']) > 1 else ''}{a['question']}")
        if a["background"]:
            print(f"  {a['background']}")
        for i, o in enumerate(a["options"], 1):
            print(f"    {i}. {o['label']}{'（推荐）' if o['recommended'] else ''}" + (f"：{o['detail']}" if o["detail"] else ""))
    if q["kind"] == "approval" and q.get("detail"):
        print("\n" + q["detail"])


def to_choice(raw: str) -> dict:
    """数字是选项序号；"2 补充的话" 是选 2 加说明；别的当作自己写的决定。"""
    m = re.match(r"^\s*(\d+)(?:\s+(.*))?$", raw, re.S)
    return {"option": int(m.group(1)) - 1, "text": m.group(2) or ""} if m else {"option": None, "text": raw}


def cmd_list(as_json: bool) -> int:
    data = scan()
    if as_json:
        print(json.dumps({k: data[k] for k in ("alerts", "waiting", "recent")}, ensure_ascii=False, indent=2))
        return 0
    for a in data["alerts"]:
        print(f"异常：{a['line']} {a['text']}")
    for n, q in enumerate(data["waiting"], 1):
        show(q, n)
    if not data["alerts"] and not data["waiting"]:
        print("没有等你定的事")
    return 0


def cmd_answer(args: list[str]) -> int:
    if args:
        if len(args) < 2:
            print("用法：hub.py answer <编号> <选项序号 或 你的决定> [第二个问题的 ...]")
            return 1
        try:
            qs.answer(find(args[0]), args[0], [to_choice(a) for a in args[1:]], os.environ.get("AIF_VIA") or "命令行")
        except qs.AnswerError as e:
            print(e)
            return 1
        print("已收到，队列模式会接着跑")
        return 0
    waiting = scan()["waiting"]
    if not waiting:
        print("没有等你定的事")
        return 0
    for n, q in enumerate(waiting, 1):
        show(q, n)
        choices = []
        for k, _ in enumerate(q["asks"], 1):
            raw = input(f"  {f'问题 {k} ' if len(q['asks']) > 1 else ''}选哪个（序号，可在后面加说明；直接回车跳过）：").strip()
            if not raw:
                break
            choices.append(to_choice(raw))
        if len(choices) < len(q["asks"]):
            print("  跳过")
            continue
        try:
            qs.answer(find(q["id"]), q["id"], choices, "命令行")
            print("  已收到，队列模式会接着跑")
        except qs.AnswerError as e:
            print(f"  {e}")
    return 0


def cmd_status() -> int:
    data = scan()
    for st in data["lines"]:
        if not st["queue"]:
            continue
        merged = sum(q["status"] == "merged" for q in st["queue"])
        state = ("已要求暂停，正在收尾" if st["paused"] else "在跑") if st["autopilot"] else "没在跑"
        if not st["autopilot"] and st["engine"].get("state") == "finished":
            state = f"做完停下了（{st['engine'].get('note')}）"
        if st["autopilot"] and st["engine"].get("state") == "waiting":
            state = "停着等你定"
        elif st["autopilot"] and st["engine"].get("state") == "depends":
            state = f"在等别的批次合入（{st['engine'].get('note')}）"
        print(f"\n■ {st['name']}：{state}")
        print(f"  批次：合入 {merged}/{len(st['queue'])}" + (f"，当前 {st['batch']}，工单完成 {st['tasks'].get('done', 0)}/{sum(st['tasks'].values())}" if st["batch"] else ""))
        for r in st["running"]:
            print(f"  在做：{r['title']}")
        if st["live"]:
            print(f"  此刻：{st['live']['text']}")
        if st["last"]:
            print(f"  最近（{st['last']['minutes']} 分钟前）：{st['last']['text'][:120]}")
    print(f"\n等你定：{len(data['waiting'])} 件；异常：{len(data['alerts'])} 件")
    for a in data["alerts"]:
        print(f"  异常：{a['line']} {a['text']}")
    if not qs.hub_alive():
        print("  后台服务没在跑：运行 hub.py install")
    return 0


def post(path: str, body: dict) -> str:
    """交给后台服务做：远程登录的终端里取不到 Claude 的登录信息，不能由它直接拉起队列模式。"""
    if not qs.hub_alive():
        raise qs.AnswerError("后台服务没在跑，先运行 hub.py install")
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))      # 本机地址不走代理
    try:
        page = opener.open(url(), timeout=10).read().decode("utf-8")
        token = re.search(r'TOKEN\s*=\s*"([^"]+)"', page)
        req = urllib.request.Request(url() + path, json.dumps(body).encode(), {"X-AIF-Token": token[1] if token else ""})
        return json.loads(opener.open(req, timeout=30).read())["ok"]
    except urllib.error.HTTPError as e:
        raise qs.AnswerError(json.loads(e.read()).get("error", str(e))) from None
    except OSError as e:
        raise qs.AnswerError(f"连不上后台服务：{e}") from None


def cmd_line(action: str, names: list[str]) -> int:
    bad = 0
    for name in names or [st["name"] for st in scan()["lines"] if st["queue"]]:
        try:
            print(f"{name}：{post(f'api/{action}', {'line': name})}")
        except qs.AnswerError as e:
            bad = 1
            print(f"{name}：{e}")
    return bad


def pick_line() -> list[str] | None:
    names = [st["name"] for st in scan()["lines"] if st["queue"]]
    print("  0. 全部\n" + "\n".join(f"  {i}. {n}" for i, n in enumerate(names, 1)))
    raw = input("哪条线（直接回车取消）：").strip()
    if raw == "0":
        return []
    return [names[int(raw) - 1]] if raw.isdigit() and 0 < int(raw) <= len(names) else None


def cmd_menu() -> int:
    cmd_status()
    try:
        while True:
            raw = input("\n1 看进度  2 答问题  3 启动  4 暂停  5 看用量  0 退出：").strip()
            if raw == "1":
                cmd_status()
            elif raw == "2":
                cmd_answer([])
            elif raw in ("3", "4"):
                names = pick_line()
                if names is not None:
                    cmd_line("start" if raw == "3" else "pause", names)
            elif raw == "5":
                for wt in qs.lines():
                    print(f"\n{wt.name}")
                    autopilot.print_stats(wt)
            elif raw in ("0", "q"):
                return 0
    except (EOFError, KeyboardInterrupt):
        print()
        return 0


def main(argv: list[str]) -> int:
    cmd, rest = (argv[0] if argv else ""), argv[1:]
    if cmd == "install":
        return cmd_install()
    if cmd == "uninstall":
        return cmd_uninstall()
    if cmd == "serve":
        return cmd_serve()
    if cmd == "open":
        if not qs.hub_alive():
            print("待办页没在跑，先运行 hub.py install")
            return 1
        print(url())
        return subprocess.run(["open" if sys.platform == "darwin" else "xdg-open", url()]).returncode
    if cmd == "menu":
        return cmd_menu()
    if cmd == "status":
        return cmd_status()
    if cmd in ("start", "pause"):
        return cmd_line(cmd, rest)
    if cmd == "slow":
        print("\n".join(sorted(r for wt in qs.lines() for r in slow_gates(wt))) or "最近一天没有")
        return 0
    if cmd == "list":
        return cmd_list("--json" in rest)
    if cmd == "auto":
        return cmd_auto(rest)
    if cmd == "answer":
        return cmd_answer(rest)
    print(__doc__)
    return 1


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
