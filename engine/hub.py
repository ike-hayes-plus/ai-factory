#!/usr/bin/env python3
"""ai-factory 待办页和看门狗：一台机器一个，管所有跑队列模式的工作间。

    hub.py install          装成后台服务并启动（macOS launchd：登录自动起，意外退出自动拉起）；改了代码再跑一次就更新
    hub.py uninstall        停掉并卸载后台服务
    hub.py serve            在前台跑（没有 launchd 的系统，或调试用）
    hub.py open             在浏览器打开待办页
    hub.py list [--json]    列出等你定的事和异常
    hub.py answer           在终端里逐个回答
    hub.py answer <编号> <选项序号 或 "你的决定"> [第二个问题的 ...]   直接回答一个问题
    hub.py watch            等到有新的待办或异常就打印并退出（给总控会话在后台跑，用来唤醒它）

待办页只监听本机 127.0.0.1，设置在 ~/.ai-factory/hub/config.json：port 端口（缺省 8765），dialog 填 false 就不弹对话框。工作间由队列模式启动时自动登记。
看门狗每隔几秒看一遍：队列模式进程意外没了、很久没有进展，都列为异常。有总控会话在 watch 时由会话告诉用户；
没有时在电脑上弹一次对话框，同一件事只弹一次。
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
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import autopilot  # noqa: E402
import questions as qs  # noqa: E402

DEFAULT_PORT = 8765
# 单步最长是规划、评审的 40 分钟时限；超过它日志还没动静，就是卡住了
STALL_MINUTES = 45
SCAN_SECONDS = 5
# 会话被唤醒后要重新挂 watch，这段时间里仍算总控在
WATCH_GRACE_SECONDS = 300
LABEL = "com.ai-factory.hub"
PLIST = Path.home() / f"Library/LaunchAgents/{LABEL}.plist"


def config() -> dict:
    cfg = qs.read_json(qs.HUB_DIR / "config.json")
    return cfg if isinstance(cfg, dict) else {}


def port() -> int:
    return int(config().get("port") or DEFAULT_PORT)


# ---------- 扫描 ----------
def line_alerts(wt: Path, st: dict) -> list[dict]:
    """进程意外退出、很久没进展。id 里带时间，同一次异常编号不变。"""
    eng = st["engine"]
    state, at = eng.get("state"), eng.get("at", "")
    if state in ("running", "waiting") and not qs.pid_alive(eng.get("pid"), "autopilot.py"):
        return [{"id": f"crash-{wt.name}-{eng.get('pid')}", "kind": "crash", "line": wt.name,
                 "text": "意外退出了，点启动会从断的地方接着跑"}]
    last = st["last"]
    if state == "running" and last and last["minutes"] >= STALL_MINUTES:
        return [{"id": f"stall-{wt.name}-{last['at']}", "kind": "stall", "line": wt.name,
                 "text": f"已经 {last['minutes']} 分钟没有进展，最后一条：{last['text'][:120]}"}]
    return []


def scan() -> dict:
    lines, alerts, waiting, recent = [], [], [], []
    for wt in qs.lines():
        try:
            st = autopilot.collect_status(wt)
            qall = qs.load_all(wt)
        except Exception as e:  # 一条线的状态文件坏了，不能连累别的线
            alerts.append({"id": f"broken-{wt.name}-{type(e).__name__}", "kind": "broken", "line": wt.name, "text": f"状态读不出来：{e}"})
            continue
        st["log"] = tail_log(wt)
        lines.append(st)
        alerts += line_alerts(wt, st)
        for q in qall:
            item = {"line": wt.name, **{k: q[k] for k in ("id", "batch", "kind", "title", "asks", "created", "state")}}
            if q["state"] == "open" and not q["answer"]:
                item["detail"] = detail(wt, q)
                waiting.append(item)
            elif q["answer"]:
                item.update(answer=qs.answer_text(q), at=q["answer"]["at"], via=q["answer"]["via"])
                recent.append(item)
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
    rows = [l[2:] for l in f.read_text(encoding="utf-8").splitlines() if re.match(r"^- \d{4}-", l)]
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


# ---------- 提醒 ----------
def events(data: dict) -> list[dict]:
    """要告诉用户的事：新问题和异常。"""
    out = [{"id": a["id"], "line": a["line"], "text": f"{a['line']}：{a['text']}"} for a in data["alerts"]]
    return out + [{"id": q["id"], "line": q["line"], "text": f"{q['line']} {q['batch']}：{q['title']}"} for q in data["waiting"]]


def fresh(data: dict, book: str) -> list[dict]:
    """还没在这个渠道（book）报过的；报过的记下来，已经消失的清掉。"""
    f = qs.HUB_DIR / f"{book}.json"
    seen = set(qs.read_json(f) or [])
    evs = events(data)
    new = [e for e in evs if e["id"] not in seen]
    ids = [e["id"] for e in evs]
    if new or seen - set(ids):
        qs.write_json(f, ids)
    return new


def watcher_alive() -> bool:
    d = qs.read_json(qs.HUB_DIR / "watcher.json")
    if not isinstance(d, dict):
        return False
    if qs.pid_alive(d.get("pid"), "hub.py"):
        return True
    return time.time() - float(d.get("left") or 0) < WATCH_GRACE_SECONDS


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

    def refresh(self) -> dict:
        with self.lock:
            self.data = scan()
            return self.data

    def loop(self) -> None:
        while True:
            time.sleep(SCAN_SECONDS)
            try:
                data = self.refresh()
                # 总控会话在听的时候由它说；没人听才弹框
                if data["alerts"] or data["waiting"]:
                    if not watcher_alive():
                        told = set(qs.read_json(qs.HUB_DIR / "chat.json") or [])
                        new = [e for e in fresh(data, "dialog") if e["id"] not in told]
                        if new and sys.platform == "darwin" and config().get("dialog", True):
                            threading.Thread(target=dialog, args=(new,), daemon=True).start()
                else:
                    fresh(data, "dialog")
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


def cmd_watch() -> int:
    f = qs.HUB_DIR / "watcher.json"
    qs.write_json(f, {"pid": os.getpid()})
    try:
        while True:
            if not qs.hub_alive():
                print("待办页的后台服务没在跑，运行 hub.py install 装上")
                return 1
            data = scan()
            new = fresh(data, "chat")
            if new:
                for e in new:
                    print(f"新：{e['text']}")
                for q in data["waiting"]:
                    show(q)
                return 0
            time.sleep(SCAN_SECONDS)
    finally:
        qs.write_json(f, {"pid": 0, "left": time.time()})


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
    if cmd == "list":
        return cmd_list("--json" in rest)
    if cmd == "answer":
        return cmd_answer(rest)
    if cmd == "watch":
        return cmd_watch()
    print(__doc__)
    return 1


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
