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
    factory unsandboxed on|off 没有沙箱的机器上，同意（或撤回同意）不隔离跑项目命令
    factory notify <命令> | off   有新的事等你时运行这条命令（要说的话在环境变量 FACTORY_MESSAGE 里）；不配就不通知
    factory status
    factory submit <需求> [--redo <已交付的需求编号>]   提一条需求；--redo 表示它是回头改那个已交付的需求
    factory todo               等你处理的：待确认的需求、待决定的问题
    factory confirm <需求编号> [回答 ...]   确认需求。有歧义的按顺序一条一个回答，不写或写 - 的按推荐
    factory answer <问题编号> <第几个选项，从 0 数> [补充说明]
    factory report             哪个模块的构建和测试慢、钱花在哪一步、评审最常指出什么

submit、todo、confirm、answer、report 针对当前目录所在的项目；不在项目里就是登记的第一个。前四个要后台服务在运行。
factory 命令由 install 放到 ~/.local/bin；没装服务时用 python3 engine/cli.py 代替。
"""
import json
import os
import shutil
import subprocess
import sys
import time
import urllib.error
import urllib.request
from pathlib import Path
from xml.sax.saxutils import escape

import job
import records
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
        return f"{project} 不是 git 仓库"
    fresh = not (project / "factory.toml").is_file()
    if fresh:
        shutil.copy(ENGINE.parent / "templates/factory.toml", project / "factory.toml")
    _projects(lambda known: known | {str(project)})
    return f"已登记 {project}" + ("。放了一份 factory.toml 模板，照项目的实际情况改好并提交后工厂才会开工" if fresh else "")


def install() -> str:
    if sys.platform != "darwin":
        return "自动安装只支持 macOS；别的系统用自己的服务管理器运行：python3 " + str(ENGINE / "scheduler.py")
    (store.HOME / "logs").mkdir(parents=True, exist_ok=True)
    PLIST.parent.mkdir(parents=True, exist_ok=True)
    args = "".join(f"<string>{a}</string>" for a in (sys.executable, str(ENGINE / "scheduler.py")))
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
            f"页面：http://127.0.0.1:{web.PORT}。{_launcher()}" if rc == 0
            else "launchctl 没有装成，看上面的报错")


# 后台服务拿不到终端里设的环境：项目的构建命令要用的 JDK、Maven、Node 都靠这些找到。安装时照抄当前终端的
CARRIED = ("JAVA_HOME", "MAVEN_HOME", "M2_HOME", "MAVEN_OPTS", "GRADLE_HOME", "NVM_DIR", "SDKMAN_DIR", "PNPM_HOME", "LANG", "LC_ALL",
           "GOPATH", "GOROOT", "CARGO_HOME", "RUSTUP_HOME", "PYENV_ROOT", "UV_CACHE_DIR", "MISE_DATA_DIR", "ASDF_DIR", "ASDF_DATA_DIR")
# 照抄不全的（按目录选版本的工具、要先激活的环境），项目在 factory.toml 里写 env 或 setup，每条项目命令都带上


def _service_env() -> dict[str, str]:
    claude = str(Path(shutil.which("claude") or "/usr/local/bin/claude").parent)
    path = list(dict.fromkeys([claude, *os.environ.get("PATH", "").split(os.pathsep), "/opt/homebrew/bin", "/usr/local/bin", "/usr/bin", "/bin"]))
    return {"PATH": os.pathsep.join(p for p in path if p), "LANG": "zh_CN.UTF-8",
            **{k: os.environ[k] for k in CARRIED if os.environ.get(k)}}


def _launcher() -> str:
    """放一个 factory 命令，说明里写的命令照敲就能用。"""
    LAUNCHER.parent.mkdir(parents=True, exist_ok=True)
    LAUNCHER.write_text(f'#!/bin/sh\nexec "{sys.executable}" "{ENGINE / "cli.py"}" "$@"\n')
    LAUNCHER.chmod(0o755)
    on_path = str(LAUNCHER.parent) in os.environ.get("PATH", "").split(os.pathsep)
    return f"命令 factory 放在 {LAUNCHER}" + ("" if on_path else f"；{LAUNCHER.parent} 不在 PATH 里，把它加进 shell 的配置")


def uninstall() -> str:
    subprocess.run(["launchctl", "unload", str(PLIST)], stderr=subprocess.DEVNULL)
    PLIST.unlink(missing_ok=True)
    LAUNCHER.unlink(missing_ok=True)
    return "后台服务已卸载。在跑的作业会做完手上的会话；项目里的状态都还在"


def unsandboxed(args: list[str]) -> str:
    """没有沙箱的机器上，用户明说同意不隔离跑项目命令（规格 5 节）。"""
    f = store.HOME / "unsandboxed"
    if args == ["on"]:
        store.write_text(f, time.strftime("%Y-%m-%d %H:%M") + " 用户同意不隔离跑项目命令\n")
        return "这台机器上项目命令不隔离跑了：开发写的测试能读到验收场景和主目录下的凭据"
    if args == ["off"]:
        f.unlink(missing_ok=True)
        return "恢复成没有沙箱就停下"
    return __doc__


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
        with urllib.request.urlopen(urllib.request.Request(url, data=data, headers={"Content-Type": "application/json"}), timeout=30) as r:
            return json.loads(r.read())
    except urllib.error.HTTPError as e:
        raise ValueError(json.loads(e.read() or b"{}").get("error") or f"服务拒绝了：{e.code}")
    except OSError:
        raise ValueError("连不上后台服务。先 factory install，或 factory run")


def submit(args: list[str]) -> str:
    redo = args[args.index("--redo") + 1] if "--redo" in args else ""
    text = " ".join(a for i, a in enumerate(args) if a != "--redo" and (i == 0 or args[i - 1] != "--redo"))
    _api("requirement", {"text": text, "redo": redo})
    return "已提交，分析好了会出现在待确认里（factory todo）"


def todo() -> str:
    s, lines = _api("state"), []
    if s["stopped"]["stopped"]:
        lines.append(s["stopped"]["why"])
    for r in s["pending"]:
        lines += [f"{r['id']} 需求待确认：{r['title']}", *(f"  - {c}" for c in r["clear"])]
        lines += [f"  有歧义 {i}：{u['point']}——{u['question']}\n    推荐：{u['recommend']}（{u['reason']}）" for i, u in enumerate(r["unclear"], 1)]
        lines += [f"  确认即授权：{g['what']}（{g['why']}）{'：' + '、'.join(g['paths']) if g.get('paths') else ''}" for g in r["grants"]]
        lines += ["  验收场景：", *(f"    {line}" for line in s["scenarios"][r["id"]].splitlines()), f"  确认：factory confirm {r['id']}" + " <回答>" * len(r["unclear"])]
    for q in s["questions"]:
        lines += [f"{q['id']} {q['batch'] or q['requirement'] or '全局'}：{q['title']}", *(f"  {line}" for line in q["detail"].splitlines())]
        lines += [f"  {i}. {o['label']}：{o['effect']}{'  ← 推荐' if i == q['recommend'] else ''}" for i, o in enumerate(q["options"])]
        lines += [f"  理由：{q['reason']}（依据：{q['basis']}）", f"  代价：{q['cost']}；{'能' if q['reversible'] else '不能'}撤回；{'要' if q['costs_money'] else '不'}花钱",
                  f"  回答：factory answer {q['id']} <第几个选项>"]
    return "\n".join(lines) or "没有等你处理的事"


def confirm(rid: str, answers: list[str]) -> str:
    r = next((r for r in _api("state")["pending"] if r["id"] == rid), None)
    if not r:
        return f"{rid} 不在待确认"
    given = answers + ["-"] * (len(r["unclear"]) - len(answers))
    _api("confirm", {"id": rid, "answers": [u["recommend"] if a == "-" else a for u, a in zip(r["unclear"], given)]})
    return f"{rid} 已确认，开始做了"


def answer(qid: str, choice: str, note: str) -> str:
    _api("answer", {"id": qid, "choice": int(choice), "note": note})
    return f"{qid} 已回答"


def status() -> str:
    lines = [f"页面：http://127.0.0.1:{web.PORT}", records.over_budget() or ("已暂停" if job.paused() else "运行中（服务没装或没启动时什么都不会做）")]
    for p in scheduler.projects():
        working = [j for j in store.every(p, "jobs") if j["state"] == "running"]
        lines.append(f"{p}：{len(working)} 个作业在跑" + "".join(f"\n  {j['id']} {j['kind']} {j['target']}：{j.get('doing', '')}" for j in working))
    return "\n".join(lines)


def main(argv: list[str]) -> int:
    cmd, args = (argv[0], argv[1:]) if argv else ("", [])
    if cmd == "add" and args:
        print(add(args[0]))
    elif cmd == "remove" and args:
        _projects(lambda known: known - {str(Path(args[0]).resolve())})
    elif cmd == "install":
        print(install())
    elif cmd == "uninstall":
        print(uninstall())
    elif cmd == "run":
        scheduler.main()
    elif cmd in ("pause", "resume"):
        job.service(paused=cmd == "pause")
    elif cmd == "notify" and args:
        job.service(notify="" if args == ["off"] else " ".join(args))
    elif cmd in ("submit", "todo", "confirm", "answer"):
        try:
            print(submit(args) if cmd == "submit" else todo() if cmd == "todo" else confirm(args[0], args[1:]) if cmd == "confirm"
                  else answer(args[0], args[1], " ".join(args[2:])))
        except (ValueError, IndexError) as e:
            print(e if isinstance(e, ValueError) and str(e) else __doc__)
            return 1
    elif cmd == "report":
        print(records.report(_here()) if _here() else "先登记项目：factory add <项目目录>")
    elif cmd == "budget" and args:
        print(budget(args))
    elif cmd == "unsandboxed" and args:
        print(unsandboxed(args))
    elif cmd == "status":
        print(status())
    else:
        print(__doc__)
        return 2
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
