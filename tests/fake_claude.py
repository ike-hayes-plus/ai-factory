#!/usr/bin/env python3
"""测试用的假 claude：按提示词认出是哪一步，照剧本改文件，按 stream-json 格式输出。每次调用在 $BOX/calls 记一行。"""
import json
import os
import re
import subprocess
import sys
import time
from pathlib import Path

prompt = sys.argv[2]
state, box = Path(".ai-factory/state"), Path(os.environ["BOX"])
needs = state / "autopilot/needs"


def called(what: str) -> int:
    with open(box / "calls", "a") as f:
        f.write(what + "\n")
    return (box / "calls").read_text().splitlines().count(what)


def emit(row: dict) -> None:
    print(json.dumps(row, ensure_ascii=False), flush=True)


def end(text: str) -> None:
    again = "--resume" in sys.argv      # 接着做时报的是整个对话的累计用量
    emit({"type": "result", "is_error": False, "result": text, "num_turns": 1, "session_id": sys.argv[sys.argv.index("--resume") + 1] if again else f"s{os.getpid()}",
          "modelUsage": {"fake": {"inputTokens": 1, "outputTokens": 10, "costUSD": 1.0 if again else 0.5}}})
    sys.exit()


def asks(batch: str, *options: dict) -> None:
    (needs / f"{batch}.asks.json").write_text(json.dumps({"title": f"{batch} 怎么办", "asks": [
        {"question": f"{batch} 怎么办？", "options": list(options)}]}, ensure_ascii=False))


def put(path: str, text: str = "x") -> None:
    Path(path).parent.mkdir(parents=True, exist_ok=True)
    Path(path).write_text(text)


if (box / "logout").exists():       # 没登录：一上来就报错
    called("logout")
    emit({"type": "result", "is_error": True, "result": "Not logged in · Please run /login", "num_turns": 1, "session_id": "x"})
    sys.exit(1)

emit({"type": "assistant", "message": {"id": "m1", "usage": {"output_tokens": 3},
                                       "content": [{"type": "tool_use", "name": "Read", "input": {"file_path": "/a/b.txt"}}]}})

if prompt == "排队":
    subprocess.run([sys.executable, ".ai-factory/scripts/with_lock.py", str(box / "lock"), str(box / "lock.log"), "true"])
    end("ok")
if prompt == "断网" or prompt.startswith("刚才连接断了"):
    if called("断网") < 3:      # 头一次做到一半断开，再试还没恢复
        emit({"type": "result", "is_error": True, "result": "API Error: Can't reach the API server — check your internet or DNS (ENOTFOUND)",
              "num_turns": 1, "session_id": "net"})
        sys.exit(1)
    end("接上了" if "--resume" in sys.argv and "net" in sys.argv else "从头做了")
if prompt == "卡死":
    subprocess.Popen(["sleep", "600"])
    time.sleep(600)

if m := re.search(r"规划步骤，本次只处理批次 ([\w-]+)", prompt):
    b = m[1]
    called(f"plan {b}")
    if b == "Ask" and not Path("docs/decision.md").exists():
        (needs / f"{b}.md").write_text("详情")
        asks(b, {"label": "加", "recommended": True}, {"label": "不加"})
        end("AUTOPILOT_PLAN: NEEDS_USER 缺规则")
    if b == "Skip" and not Path("src/Dep.txt").exists():
        end("AUTOPILOT_PLAN: SKIP Dep 还没合入")
    if b == "Vague":
        end("AUTOPILOT_PLAN: SKIP 定稿还没写定")
    put(f".ai-factory/contracts/CONTRACT-{b}-x.md")
    path = {"Key": "key/k.txt", "Add": "src/list.txt", "Moved": "src/list.txt"}.get(b, "src" if b.startswith("DAILY") else f"src/{b}.txt")
    (state / "BACKLOG.yaml").write_text(f'batch_id: "{b}"\ntasks:\n  - id: "{b}-01"\n    title: "写文件: 一"\n    status: "pending"\n'
                                        f'    depends_on: []\n    allowed_paths: ["{path}"]\n    acceptance: ["有文件"]\n')
    end("AUTOPILOT_PLAN: READY")
if "修检查脚本步骤" in prompt:
    copy = Path(re.search(r"脚本的副本在 (\S+)，", prompt)[1])
    if m := re.search(r"批次：(Wide|Loose|Tool)", prompt):
        called(f"repair {m[1]}")
        put(str(copy / "gate.sh"), "! grep -rq 坏 src\n")
        if m[1] == "Wide":
            put(str(copy / "other.sh"), "越界")
    end("AUTOPILOT_REPAIR: DONE 放行 " + m[1])
if "检查脚本审核步骤" in prompt:
    end("AUTOPILOT_REPAIR_REVIEW: " + ("FAIL 放宽了" if "批次：Loose" in prompt else "PASS") if "+! grep -rq 坏" in prompt else "没看到改动")
if m := re.search(r"诊断步骤。批次 (\w+)", prompt):
    put("src/stray.txt")       # 越界改动，应当被撤掉
    if m[1] == "Typo":
        f = state / "BACKLOG.yaml"
        f.write_text(f.read_text().replace('- "src/Typo.txt"', '- "src/Typo.txt"\n      - "src/Typo2.txt"'))
        end("AUTOPILOT_LESSON: 白名单写全\nAUTOPILOT_DIAGNOSE: FIXED Typo-01：补了 Typo2.txt")
    if m[1] == "Whole":     # 换成不用全量的做法；这张工单停下时是 pending，不是 blocked
        f = state / "BACKLOG.yaml"
        f.write_text(f.read_text().replace('"有文件"', '"不改总配置"'))
        end("AUTOPILOT_LESSON: 无\nAUTOPILOT_DIAGNOSE: FIXED Whole-01：换了做法")
    if m[1] in ("Tool", "Wide", "Loose") and "AUTOPILOT_DIAGNOSE: TOOL" in prompt:
        end("AUTOPILOT_DIAGNOSE: TOOL 误判")
    asks(m[1], {"label": "补白名单", "recommended": True}, {"label": "先不做", "action": "hold"})
    end("好")
if "提前检查步骤" in prompt:
    called("ahead")
    if "- Late：" in prompt:
        (needs / "Late.md").write_text("详情")
        asks("Late", {"label": "加", "recommended": True}, {"label": "不加"})
    put("src/stray.txt")       # 越界改动，应当被撤掉
    end("AUTOPILOT_AHEAD: DONE")
if m := re.search(r"落实步骤。批次 (\w+)", prompt):
    if m[1] == "Late":
        put("docs/late.md", "加")
        end("AUTOPILOT_ANSWER: PLAN 写进文档")
    if m[1] == "Ask":
        put("docs/decision.md", "加")
        if called("answer Ask") == 1:
            put("README.md", "越界")        # 第一次越界，应当撤掉并重来
        end("AUTOPILOT_ANSWER: PLAN 写进文档")
    f = state / "BACKLOG.yaml"
    f.write_text(f.read_text().replace('- "src/Stop.txt"', '- "src/Stop.txt"\n      - "src/Stop2.txt"'))
    end("AUTOPILOT_ANSWER: BUILD 补了白名单")
if m := re.search(r"评审步骤，批次 ([\w-]+)", prompt):
    called(f"review {m[1]}")
    end("AUTOPILOT_REVIEW: PASS")
if prompt.startswith("整批 full 门禁没过"):
    if "撞" in Path("src/list.txt").read_text():
        called("fix full")
    put("src/list.txt", Path("src/list.txt").read_text().replace("撞", "好"))
    end("AUTOPILOT_REVIEW: PASS")

if prompt.startswith("变基后门禁没过"):
    called("fix rebased")
    put("src/list.txt", Path("src/list.txt").read_text().replace("撞", "好"))
    end("改好了")
if m := re.search(r"合并步骤。批次 (\w+)", prompt):
    called(f"merge {m[1]}")
    if m[1] == "Clash":
        end("AUTOPILOT_MERGE: CONFLICT 两边的费率不一样")
    if "<<<<<<<" not in Path("src/Both.txt").read_text():
        end("没看到冲突标记")
    put("src/Both.txt", "主分支和本批\n")
    put("README.md", "越界")
    put("src/stray.txt")       # 越界改动，应当被撤掉
    end("AUTOPILOT_MERGE: DONE")

b = re.search(r"执行工单 ([\w-]+)-01", prompt)[1]
n = called(f"ticket {b}")
if b.startswith("DAILY"):
    put(f"src/{b}.txt", "好")
    put("src/Low.txt", "好")
    end("ok")
if b == "Stop":
    if "Stop2.txt" not in prompt:
        put("src/Stop.txt", "做了一半")
        end("还要改 Stop2.txt\nAIF_STOP: 白名单缺 src/Stop2.txt")
    put("src/Stop2.txt", Path("src/Stop.txt").read_text())     # 半成品没恢复就会读不到
    end("ok")
if b == "Typo":
    if "Typo2.txt" not in prompt:
        end("AIF_STOP: 白名单缺 src/Typo2.txt")
    put("src/Typo2.txt")
    end("ok")
if b == "Whole":
    put("src/Whole.txt", "小改" if "不改总配置" in prompt else "总配置")
    end("ok")
if b == "Kill":
    if n == 1:
        put("src/Kill.txt", "做了一半")
        time.sleep(600)
    put("src/Kill.txt", Path("src/Kill.txt").read_text() + "，做完" + ("" if "上一次" in prompt else "（没提示接着做）"))
    end("ok")
if b == "Add":       # 自己和主分支往同一份清单末尾各加一行
    main = Path("../repo/src/list.txt")
    put(str(main), main.read_text() + "撞\n")
    subprocess.run(["git", "-C", "../repo", "commit", "-qam", "别的线合入"], check=True)
    put("src/list.txt", Path("src/list.txt").read_text() + "Add\n")
    end("ok")
if b == "Moved":
    put("src/list.txt", Path("src/list.txt").read_text() + "Add\n")
    end("ok")
if b in ("Both", "Clash"):       # 自己和主分支各自新建同一个文件
    put(f"../repo/src/{b}.txt", "主分支\n")
    subprocess.run(["git", "-C", "../repo", "add", "src"], check=True)
    subprocess.run(["git", "-C", "../repo", "commit", "-qm", "别的线新建"], check=True)
    put(f"src/{b}.txt", "本批\n")
    end("ok")
if b == "Fix":
    # 没过门禁时，接着上次的对话、带着错误来改
    put("src/Fix.txt", "好" if "--resume" in sys.argv and "src/Fix.txt" in prompt else "坏")
    end("ok")
put("key/k.txt" if b == "Key" else f"src/{b}.txt")
end("ok")
