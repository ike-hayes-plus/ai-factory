#!/usr/bin/env python3
"""命令入口（结构第 1、7.9 节）：登记项目、安装和卸载后台服务、暂停和恢复、看状态；不在电脑前时用它代替页面答问题、确认需求。

    factory add <项目目录>     登记项目；没有 factory.toml 的放一份模板进去
    factory remove <项目目录>
    factory install            装成开机自启的后台服务（macOS）
    factory uninstall
    factory run                不装服务，在前台运行
    factory pause | resume     暂停：不派新活，在跑的做完手上这一步停下
    factory budget <上限> <起算时刻>   每周花费上限，折合美元；起算时刻是周额度哪天几点重置，如 "2026-12-21 12:00"。到了上限停下，重置后自动接着做
    factory budget off         不设上限
    factory notify <命令> | off   有新的事等你、或整个停下时运行这条命令（要说的话在环境变量 FACTORY_MESSAGE 里）；不配就不通知
    factory open               在浏览器里打开页面（地址里带着口令，直接输网址读不到内容）
    factory verify             把主分支的全部模块验一遍（全量，慢），没过的替你提修复需求
    factory modules            按项目的 discover 命令写出 factory.toml 里还没有的模块段，照抄进去
    factory status
    factory submit <需求> [--redo <已交付的需求编号>] [--mistake]   提一条需求；--redo 表示它是回头改那个已交付的需求，--mistake 表示你在指出工厂做错了的地方
    factory todo               等你处理的：待确认的需求、待决定的问题
    factory confirm <需求编号> [回答 ...] [--always 1,3]   确认需求。有歧义的按顺序一条一个回答，不写或写 - 的按推荐；--always 是第几条以后都照此办
    factory answer <问题编号> <第几个选项，从 0 数> [补充说明] [--always]   --always 表示以后都照此办
    factory standing [--drop <第几条，从 0 数>]   以后都照此办的决定、你指出过的错的提醒，和按推荐替你定的
    factory withdraw <需求编号>   撤回还没开工的需求，改了回答再确认；待确认的撤回就是不做了
    factory restart <批次编号>   停掉这一批在跑的作业，跟上主分支、用现在装的工厂接着做；做完的工单和改到一半的都留着
    factory auto on|off        我不在，按推荐定：撤不回的、花钱的、业务规则仍然等你
    factory report             哪个模块的构建和测试慢、钱花在哪一步、评审最常指出什么

submit、todo、confirm、answer、standing、withdraw、restart、auto、report、verify、modules 针对当前目录所在的项目；不在项目里就是登记的第一个。submit 到 auto 这几个要后台服务在运行。
factory 命令由 install 放到 ~/.local/bin；没装服务时用 python3 engine/cli.py 代替。
"""
import hashlib
import json
import os
import re
import shutil
import subprocess
import sys
import time
import urllib.error
import urllib.request
import webbrowser
from pathlib import Path
from xml.sax.saxutils import escape

import build
import config
import git
import gate
import job
import records
import resources
import scheduler
import store
import web

ENGINE = Path(__file__).resolve().parent
LABEL = "local.ai-factory"
LAUNCHER = Path.home() / ".local/bin/factory"
PLIST = Path.home() / "Library/LaunchAgents" / f"{LABEL}.plist"


def _projects(change) -> None:
    store.HOME.mkdir(parents=True, exist_ok=True)
    with store.locked(store.HOME):
        store.write_json(store.HOME / "projects.json", sorted(change({str(p) for p in scheduler.projects()})))


def add(folder: str) -> str:
    project = Path(folder).resolve()
    if not (project / ".git").exists():
        raise ValueError(f"{project} 不是 git 仓库")
    git.hide_state(project)
    fresh = not (project / "factory.toml").is_file()
    if fresh:
        branch = git.sh(project, "symbolic-ref", "--short", "HEAD")[1] or "main"
        store.write_text(project / "factory.toml", (ENGINE.parent / "templates/factory.toml").read_text(encoding="utf-8").replace('main = "main"', f"main = {json.dumps(branch)}", 1))
    _projects(lambda known: known | {str(project)})
    return f"已登记 {project}" + ("。放了一份 factory.toml 模板，照项目的实际情况改好并提交，工厂自己接着开工。\n工作间是从主分支拉的干净副本，没有 node_modules、.venv 这类忽略掉的依赖目录：在 setup 或 build 里装" if fresh else "")


KEEP = 7 * 86400     # 换下来的旧副本留多久：在跑的作业用开工时的那一份做完


def _release() -> Path:
    """把工厂的代码整份复制到 ~/.factory/releases/<内容哈希>，服务和它派的作业都从那里跑：改原件不影响在跑的，重新 install 才换。
    就地改正在用的程序，跑到一半的会读到半新半旧的。"""
    source, parts = build.source(), ("engine", "skills", "rules", "hooks", "templates")
    if not (source / "engine/scheduler.py").is_file():
        raise ValueError(f"工厂代码的原件不在 {source} 了（搬走或改名了？）：到它现在的位置运行 python3 engine/cli.py install。在跑的服务没有动")
    files = sorted(f for p in parts for f in (source / p).rglob("*") if f.is_file() and "__pycache__" not in f.parts)
    digest = hashlib.sha256(str(source).encode())
    for f in files:
        digest.update(f"\0{f.relative_to(source)}\0".encode() + f.read_bytes())
    home = store.HOME / "releases"
    target = home / digest.hexdigest()[:12]
    if not target.is_dir():
        fresh = home / f".{target.name}-{os.getpid()}"
        for f in files:
            (fresh / f.relative_to(source)).parent.mkdir(parents=True, exist_ok=True)
            shutil.copy2(f, fresh / f.relative_to(source))
        store.write_text(fresh / "SOURCE", str(source))
        os.rename(fresh, target)
    now, current = time.time(), store.read_json(home / "current.json")
    for old in home.iterdir():
        if old.is_dir() and old != target:
            if old.name == current:     # 从换下来这一刻算起
                os.utime(old)
            elif now - old.stat().st_mtime > KEEP:
                shutil.rmtree(old, ignore_errors=True)
    store.write_json(home / "current.json", target.name)
    return target / "engine"


def install() -> str:
    if subprocess.run(["python3", "-c", "import tomllib"], env={**os.environ, **_service_env()}, stderr=subprocess.DEVNULL).returncode != 0:
        raise ValueError("PATH 里的 python3 低于 3.11，会话自测要用它：把 3.11 以上的放到 PATH 前面再装")
    (store.HOME / "logs").mkdir(parents=True, exist_ok=True)
    PLIST.parent.mkdir(parents=True, exist_ok=True)
    engine = _release()
    args = "".join(f"<string>{a}</string>" for a in (sys.executable, str(engine / "scheduler.py")))
    PLIST.write_text(f"""<?xml version="1.0" encoding="UTF-8"?>
<!DOCTYPE plist PUBLIC "-//Apple//DTD PLIST 1.0//EN" "http://www.apple.com/DTDs/PropertyList-1.0.dtd">
<plist version="1.0"><dict>
<key>Label</key><string>{LABEL}</string>
<key>ProgramArguments</key><array>{args}</array>
<key>EnvironmentVariables</key><dict>{"".join(f"<key>{k}</key><string>{escape(v)}</string>" for k, v in _service_env().items())}</dict>
<key>RunAtLoad</key><true/><key>KeepAlive</key><true/>
<key>StandardOutPath</key><string>{store.HOME / "logs/service.log"}</string>
<key>StandardErrorPath</key><string>{store.HOME / "logs/service.log"}</string>
</dict></plist>
""")
    subprocess.run(["launchctl", "unload", str(PLIST)], stderr=subprocess.DEVNULL)
    rc = subprocess.run(["launchctl", "load", str(PLIST)]).returncode
    return (f"后台服务已安装并启动（用的是这个终端的 PATH、JAVA_HOME 等环境，换了 JDK 或工具后重新 install）。"
            f"打开页面：factory open。{_launcher(engine)}" if rc == 0
            else "launchctl 没有装成，看上面的报错")


# 后台服务拿不到终端里设的环境：项目的构建命令要用的 JDK、Maven、Node 都靠这些找到。安装时照抄当前终端的
CARRIED = ("JAVA_HOME", "MAVEN_HOME", "M2_HOME", "MAVEN_OPTS", "GRADLE_HOME", "NVM_DIR", "SDKMAN_DIR", "PNPM_HOME", "LANG", "LC_ALL",
           "GOPATH", "GOROOT", "CARGO_HOME", "RUSTUP_HOME", "PYENV_ROOT", "UV_CACHE_DIR", "MISE_DATA_DIR", "ASDF_DIR", "ASDF_DATA_DIR")
# 照抄不全的（按目录选版本的工具、要先激活的环境），项目在 factory.toml 里写 env 或 setup，每条项目命令都带上


def _service_env() -> dict[str, str]:
    claude = str(Path(shutil.which("claude") or "/usr/local/bin/claude").parent)
    # 沙箱里读不到的目录不带：里面要是有和系统同名的命令（别的工具套在 rm 外面的壳这类），项目命令一用就报没有权限
    mine = [p for p in os.environ.get("PATH", "").split(os.pathsep) if p and not config.secret(p)]
    path = list(dict.fromkeys([claude, *mine, "/opt/homebrew/bin", "/usr/local/bin", "/usr/bin", "/bin"]))
    return {"PATH": os.pathsep.join(path), "LANG": "zh_CN.UTF-8",
            **{k: os.environ[k] for k in CARRIED if os.environ.get(k)}}


def _launcher(engine: Path) -> str:
    """放一个 factory 命令，说明里写的命令照敲就能用。"""
    LAUNCHER.parent.mkdir(parents=True, exist_ok=True)
    LAUNCHER.write_text(f'#!/bin/sh\nexec "{sys.executable}" "{engine / "cli.py"}" "$@"\n')
    LAUNCHER.chmod(0o755)
    on_path = str(LAUNCHER.parent) in os.environ.get("PATH", "").split(os.pathsep)
    return f"命令 factory 放在 {LAUNCHER}" + ("" if on_path else f"；{LAUNCHER.parent} 不在 PATH 里，把它加进 shell 的配置")


def uninstall() -> str:
    subprocess.run(["launchctl", "unload", str(PLIST)], stderr=subprocess.DEVNULL)
    PLIST.unlink(missing_ok=True)
    LAUNCHER.unlink(missing_ok=True)
    return "后台服务已卸载。在跑的作业会把手上这一批做完；项目里的状态都还在"


def budget(args: list[str]) -> str:
    f = store.HOME / "budget.json"
    if args == ["off"]:
        f.unlink(missing_ok=True)
        return "不设上限了"
    try:
        limit, since = float(args[0]), args[1]
        time.strptime(since, "%Y-%m-%d %H:%M")
    except (ValueError, IndexError):
        return __doc__
    store.write_json(f, {"limit": limit, "since": since})
    return f"每周最多花折合 {limit:.0f} 美元，从 {since} 起每 7 天重置"


def _here() -> Path | None:
    """当前目录所在的项目；不在哪个项目里就是登记的第一个。"""
    known = scheduler.projects()
    return next((p for p in known if Path.cwd().resolve().is_relative_to(p)), known[0] if known else None)


def _api(what: str, body: dict | None = None) -> dict:
    """和页面走同一个入口：不给 body 是读页面的全部内容，给了是做一个操作。"""
    url = f"http://127.0.0.1:{web.PORT}/api/" + (what if body is not None else f"state?project={urllib.request.quote(str(_here() or ''))}")
    data = json.dumps({**body, "project": str(_here() or "")}).encode() if body is not None else None
    try:
        with urllib.request.urlopen(urllib.request.Request(url, data=data, headers={"Content-Type": "application/json", "X-Factory-Token": store.token()}), timeout=30) as r:
            return json.loads(r.read())
    except urllib.error.HTTPError as e:
        raise ValueError(json.loads(e.read() or b"{}").get("error") or f"服务拒绝了：{e.code}")
    except OSError:
        raise ValueError("连不上后台服务。先 factory install，或 factory run")


def submit(args: list[str]) -> str:
    mistake, args = "--mistake" in args, [a for a in args if a != "--mistake"]
    redo = args[args.index("--redo") + 1] if "--redo" in args else ""
    text = " ".join(a for i, a in enumerate(args) if a != "--redo" and (i == 0 or args[i - 1] != "--redo"))
    _api("requirement", {"text": text, "redo": redo, "mistake": mistake})
    return "已提交，分析好了会出现在待确认里（factory todo）"


def _source(q: dict) -> str:
    """依据是项目文档的，附上原文（建问题时核对过）。"""
    return f"，{q['source']['file']}：“{q['source']['quote']}”" if q["basis"] == "项目已有文档" and q.get("source") else ""


def todo() -> str:
    s, lines = _api("state"), []
    if s["stopped"]["stopped"]:
        lines.append(s["stopped"]["why"])
    for r in s["pending"]:
        lines += [f"{r['id']} 需求待确认：{r['title']}", *(f"  - {c}" for c in r["clear"])]
        lines += [f"  有歧义 {i}：{u['point']}——{u['question']}\n    推荐：{u['recommend']}（{u['reason']}）" for i, u in enumerate(r["unclear"], 1)]
        lines += [f"  确认即授权：{g['what']}（{g['why']}）{'：' + '、'.join(g['paths']) if g.get('paths') else ''}" for g in r["grants"]]
        lines += [f"  小需求，确认后直接开工，只许改：{'、'.join(r['paths'])}"] if r["paths"] else []
        lines += ["  验收场景：", *(f"    {line}" for line in s["scenarios"][r["id"]].splitlines()), f"  确认：factory confirm {r['id']}" + " <回答>" * len(r["unclear"])]
    for q in s["questions"]:
        lines += [f"{q['id']} {q['batch'] or q['requirement'] or '全局'}：{q['title']}", *(f"  {line}" for line in q["detail"].splitlines())]
        lines += [f"  {i}. {o['label']}：{o['effect']}{'  ← 推荐' if i == q['recommend'] else ''}" for i, o in enumerate(q["options"])]
        lines += [f"  理由：{q['reason']}（依据：{q['basis']}{_source(q)}）", f"  代价：{q['cost']}；{'能' if q['reversible'] else '不能'}撤回；{'要' if q['costs_money'] else '不'}花钱{'；影响业务结果' if q.get('business') else ''}",
                  f"  回答：factory answer {q['id']} <第几个选项>"]
    return "\n".join(lines) or "没有等你处理的事"


def confirm(rid: str, answers: list[str]) -> str:
    r = next((r for r in _api("state")["pending"] if r["id"] == rid), None)
    if not r:
        return f"{rid} 不在待确认"
    at = answers.index("--always") if "--always" in answers else len(answers)
    always = [int(n) - 1 for n in ",".join(answers[at + 1:]).split(",") if n]
    if not all(0 <= n < len(r["unclear"]) for n in always):
        raise ValueError(f"--always 写第几条有歧义的（1 到 {len(r['unclear'])}），几条用逗号隔开")
    answers = answers[:at]
    given = answers + ["-"] * (len(r["unclear"]) - len(answers))
    _api("confirm", {"id": rid, "answers": [u["recommend"] if a == "-" else a for u, a in zip(r["unclear"], given)], "always": always})
    return f"{rid} 已确认，开始做了"


def answer(qid: str, choice: str, words: list[str]) -> str:
    _api("answer", {"id": qid, "choice": int(choice), "note": " ".join(w for w in words if w != "--always"), "always": "--always" in words})
    return f"{qid} 已回答"


def standing(args: list[str]) -> str:
    s = _api("state")
    kept = s["standing"]
    if args[:1] == ["--drop"]:
        _api("forget", {"text": kept[int(args[1])]})
        return f"不再照此办：{kept[int(args[1])]}"
    auto = ["按推荐替你定的：", *(f"  {q['id']} {q['owner']}：{q['title']} → {q['choice']}（{q['reason']}）" for q in s["auto_answered"])] if s["auto_answered"] else []
    return "\n".join([*(f"{n}. {t}" for n, t in enumerate(kept)), *auto]) or "还没有以后都照此办的决定"


def withdraw(rid: str) -> str:
    _api("withdraw", {"id": rid})
    back = any(r["id"] == rid for r in _api("state")["pending"])
    return f"{rid} 已撤回到待确认" if back else f"{rid} 不做了"


def restart(bid: str) -> str:
    _api("restart", {"id": bid})
    return f"{bid} 停掉了，马上接着做"


def auto(switch: str) -> str:
    if switch not in ("on", "off"):
        raise ValueError("写 on 或 off")
    _api("auto", {"on": switch == "on"})
    return "打开了：待决策问题按推荐定" if switch == "on" else "关了：问题都等你答"


def open_page() -> str:
    """口令放在地址的 # 后面：浏览器不把它发出去，页面存进本机的浏览器。"""
    webbrowser.open(f"http://127.0.0.1:{web.PORT}/#{store.token()}")
    return "已在浏览器里打开"


def verify() -> str:
    """用户同意跑一次全量：记给调度，由它按每日检查的办法去跑（规格 1.3 第 3 条，全量只在用户同意时跑）。"""
    project = _here()
    if not project:
        return "先登记项目：factory add <项目目录>"
    f = store.state(project) / "daily.json"
    store.update(f, lambda d: d.update(whole=store.now(), date=""))
    return f"记下了：后台服务会把 {project} 主分支的全部模块验一遍，结果看 factory status"


def modules() -> str:
    """按项目的 discover 命令，写出 factory.toml 里还没有的模块段，照抄进去就行：模块多的项目不用一个个手写。"""
    project = _here()
    cfg = config.committed(project) if project else {}
    if not cfg.get("discover"):
        return "先登记项目，并在 factory.toml 里写好 discover（怎么从构建工具读出模块和依赖）、提交"
    found, text = gate.discover(project, cfg, git.pinned(project, "discover", cfg["main"]))
    if found is None:
        return f"discover 命令没跑成：{text[-500:]}"
    known = {m["path"] for m in cfg["modules"].values()}
    key = lambda n: n if re.fullmatch(r"[\w-]+", n, re.A) else json.dumps(n)
    return "\n".join(f"[modules.{key(n)}]\npath = {json.dumps(m['path'])}\ndeps = {json.dumps(m.get('deps') or [])}\n"
                     for n, m in found.items() if config.folder(m["path"]) not in known) or "没有要加的模块"


def _verified(project: Path) -> str:
    last = store.read_json(store.state(project) / "daily.json") or {}
    if last.get("whole"):
        return "主分支等着完整验一遍"
    if not last.get("whole_at"):
        return "主分支还没完整验过，以前就有的问题要等批次碰到才发现：factory verify"
    return f"主分支 {last['whole_at']} 完整验过" + ("" if last.get("ok") else f"，{'、'.join(last['waiting'])} 正在修，修完再验" if last.get("waiting") and last["waiting"] == last["bad"] else "，最近一次检查没过")


def status() -> str:
    lines = ["打开页面：factory open", records.over_budget() or ("已暂停" if job.paused() else "运行中（服务没装或没启动时什么都不会做）")]
    if plan := records.plan():
        lines.append(f"套餐本周用了 {plan['used']:.0%}，{time.strftime('%m-%d %H:%M', time.localtime(plan['resets']))} 重置（{plan['at']} 会话报的）")
    for p in scheduler.projects():
        working = [j for j in store.every(p, "jobs") if j["state"] == "running"]
        done = records.progress(p, resources.capacity())["requirements"]
        lines.append(f"{p}：{len(working)} 个作业在跑。{_verified(p)}" + "".join(f"\n  {r['id']} {r['title']}：工单 {r['done']} / {r['total']}" + (f"，约剩 {max(1, round(r['left'] / 60))} 分钟" if r["left"] else "") for r in done if r["state"] not in ("delivered", "withdrawn")) + "".join(f"\n  提醒：{n}" for n in scheduler.notes(p))
                     + "".join(f"\n  {j['id']} {records.KINDS[j['kind']]} {j['target']}：{j.get('doing', '')}" for j in working))
    return "\n".join(lines)


OPTIONS = {"submit": {"--redo", "--mistake"}, "confirm": {"--always", "-"}, "answer": {"--always"}, "standing": {"--drop"}}
ALONE = {"install", "uninstall", "run", "pause", "resume", "open", "verify", "modules", "status", "todo", "report"}      # 后面不带东西的


def _odd(cmd: str, args: list[str]) -> str:
    """不认识的写法：宁可停下，不能当成内容提交上去、或当没看见照样执行。notify 后面是用户自己的命令，不管。"""
    if cmd == "notify":
        return ""
    if odd := [a for a in args if a.startswith("-") and not re.search(r"\s", a) and a not in OPTIONS.get(cmd, ())]:
        return f"{cmd} 没有 {odd[0]} 这个选项，什么都没做。用法：factory --help"
    if cmd in ALONE and args:
        return f"{cmd} 后面不用带东西，什么都没做。用法：factory --help"
    return f"{cmd} 后面要写上需求的内容，什么都没做。用法：factory --help" if cmd == "submit" and not any(a.strip() for a in args) else ""


def main(argv: list[str]) -> int:
    cmd, args = (argv[0], argv[1:]) if argv else ("", [])
    if {"-h", "--help"} & set(argv[:2] if cmd == "notify" else argv):
        print(__doc__)
        return 0
    if odd := _odd(cmd, args):
        print(odd)
        return 1
    if cmd == "remove" and args:
        _projects(lambda known: known - {str(Path(args[0]).resolve())})
    elif cmd == "add" and args or cmd in ("install", "modules"):
        try:
            print(add(args[0]) if cmd == "add" else install() if cmd == "install" else modules())
        except ValueError as e:
            print(e)
            return 1
    elif cmd == "uninstall":
        print(uninstall())
    elif cmd == "run":
        scheduler.main()
    elif cmd in ("pause", "resume"):
        job.service(paused=cmd == "pause")
    elif cmd == "notify" and args:
        job.service(notify="" if args == ["off"] else " ".join(args))
    elif cmd in ("submit", "todo", "confirm", "answer", "withdraw", "restart", "auto", "standing"):
        run = {"submit": lambda: submit(args), "todo": todo, "confirm": lambda: confirm(args[0], args[1:]), "withdraw": lambda: withdraw(args[0]), "restart": lambda: restart(args[0]),
               "answer": lambda: answer(args[0], args[1], args[2:]), "auto": lambda: auto(args[0]), "standing": lambda: standing(args)}
        try:
            print(run[cmd]())
        except (ValueError, IndexError) as e:
            print(e if isinstance(e, ValueError) and str(e) else __doc__)
            return 1
    elif cmd == "report":
        print(records.report(_here()) if _here() else "先登记项目：factory add <项目目录>")
    elif cmd == "budget" and args:
        print(budget(args))
    elif cmd == "open":
        print(open_page())
    elif cmd == "verify":
        print(verify())
    elif cmd == "status":
        print(status())
    else:
        print(__doc__)
        return 2
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
