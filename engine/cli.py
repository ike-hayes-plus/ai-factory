#!/usr/bin/env python3
"""命令入口（结构第 1、7.9 节）：登记项目、安装和卸载后台服务、暂停和恢复、看状态。其余的事都在页面上做。

    factory add <项目目录>     登记项目；没有 factory.toml 的放一份模板进去
    factory remove <项目目录>
    factory install            装成开机自启的后台服务（macOS）
    factory uninstall
    factory run                不装服务，在前台运行
    factory pause | resume     暂停：不派新活，在跑的做完手上这一步停下
    factory budget <上限> <起算时刻>   每周花费上限，折合美元；起算时刻是周额度哪天几点重置，如 "2026-12-21 12:00"。到了上限停下，重置后自动接着做
    factory budget off         不设上限
    factory status
"""
import shutil
import subprocess
import sys
import time
from pathlib import Path

import job
import records
import scheduler
import store
import web

ENGINE = Path(__file__).resolve().parent
LABEL = "local.ai-factory"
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
<key>EnvironmentVariables</key><dict><key>PATH</key><string>{Path(shutil.which("claude") or "/usr/local/bin/claude").parent}:/opt/homebrew/bin:/usr/local/bin:/usr/bin:/bin</string></dict>
<key>RunAtLoad</key><true/><key>KeepAlive</key><true/>
<key>StandardOutPath</key><string>{store.HOME / "logs/service.log"}</string>
<key>StandardErrorPath</key><string>{store.HOME / "logs/service.log"}</string>
</dict></plist>
""")
    subprocess.run(["launchctl", "unload", str(PLIST)], stderr=subprocess.DEVNULL)
    rc = subprocess.run(["launchctl", "load", str(PLIST)]).returncode
    return f"后台服务已安装并启动。页面：http://127.0.0.1:{web.PORT}" if rc == 0 else "launchctl 没有装成，看上面的报错"


def uninstall() -> str:
    subprocess.run(["launchctl", "unload", str(PLIST)], stderr=subprocess.DEVNULL)
    PLIST.unlink(missing_ok=True)
    return "后台服务已卸载。在跑的作业会做完手上的会话；项目里的状态都还在"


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
        store.write_json(store.HOME / "service.json", {"paused": cmd == "pause"})
    elif cmd == "budget" and args:
        print(budget(args))
    elif cmd == "status":
        print(status())
    else:
        print(__doc__)
        return 2
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
