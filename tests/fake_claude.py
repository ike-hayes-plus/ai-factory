#!/usr/bin/env python3
"""测试用的假 claude：照工单里的剧本（script 字段，每次调用用一段）改文件，按流式格式输出。不花额度。
每次调用在 $BOX/calls 记一行：工单号、是新会话还是接着做、提示里有没有说到半截改动。"""
import json
import os
import re
import subprocess
import sys
import time
from pathlib import Path

box = Path(os.environ["BOX"])
prompt = sys.stdin.read()      # 工厂从标准输入给提示
(box / "last_prompt").write_text(prompt)
resumed, handed = "--resume" in sys.argv, "--fork-session" in sys.argv
if handed and (box / "gone").exists():       # 要接的会话已经没了
    sys.exit("No conversation found with session ID")
role = re.search(r"^name: (\w+)", sys.argv[sys.argv.index("--append-system-prompt") + 1], re.M)[1]
if role == "rulebook":       # 核对规则不属于哪个批次、需求：剧本在 $BOX/rules_script，每行一次的回复
    with open(box / "calls", "a") as f:
        f.write("rulebook resume\n" if resumed else "rulebook new\n")
    (box / "rules_prompt").write_text(prompt)
    said = (box / "rules_script").read_text().splitlines() if (box / "rules_script").exists() else ['{"conflicts": []}']
    n = sum(line.startswith("rulebook") for line in (box / "calls").read_text().splitlines())
    print(json.dumps({"type": "result", "is_error": False, "result": said[min(n, len(said)) - 1], "num_turns": 1, "session_id": "rules",
                      "modelUsage": {"fake": {"inputTokens": 1, "outputTokens": 1, "costUSD": 0.5}}}, ensure_ascii=False))
    sys.exit()
kind, key = ("batches", os.environ["FACTORY_BATCH"]) if os.environ.get("FACTORY_BATCH") else ("requirements", os.environ["FACTORY_REQUIREMENT"])
batch = json.loads((Path(os.environ["FACTORY_PROJECT"]) / ".factory" / kind / f"{key}.json").read_text())      # 批次，或需求
who = os.environ.get("FACTORY_TICKET") if role in ("developer", "backend", "frontend") else role
# 工单的剧本在工单上；别的职责的在批次或需求上（<职责>_script），没写就是：评审通过、架构解决不了
if who != role:     # 设计拆出来的工单没有剧本：在允许的路径里写一个文件，自测
    mine = next(t for t in batch["tickets"] if t["id"] == who)
    script = mine.get("script") or [[f"put {mine['allowed_paths'][0].rstrip('/')}/src/{who}.txt 好", "selftest"]]
else:
    script = batch.get(f"{role}_script") or [[]]

with open(box / "calls", "a") as f:
    f.write(f"{who} {'resume' if resumed else 'new'}{' handed' if handed else ''}{' leftover' if '没做完的改动' in prompt else ''}{' decided' if '做过的决定' in prompt else ''}{' scenarios' if '验收场景' in prompt else ''}\n")
n = sum(line.split()[0] == who for line in (box / "calls").read_text().splitlines())


def emit(row: dict) -> None:
    print(json.dumps(row, ensure_ascii=False), flush=True)


def put(path: str, text: str, mode: str = "w") -> None:
    Path(path).parent.mkdir(parents=True, exist_ok=True)
    with open(path, mode) as f:
        f.write(text + "\n")


emit({"type": "assistant", "message": {"id": "m1", "usage": {"output_tokens": 3},
                                       "content": [{"type": "tool_use", "name": "Read", "input": {"file_path": "/a/b.txt"}}]}})
final = ('{"blocking": [], "suggestions": []}' if role == "review" else '{"missed": []}' if role == "critic"
         else "解决不了" if role == "architect" else "做完了")
for step in script[min(n, len(script)) - 1]:
    cmd, _, rest = step.partition(" ")
    if cmd == "put":
        put(*rest.split(" ", 1))
    elif cmd == "append":
        put(*rest.split(" ", 1), mode="a")
    elif cmd == "selftest":
        subprocess.run([sys.executable, str(Path(os.environ["SRC"]) / "engine/gate.py")], stdout=subprocess.DEVNULL)
    elif cmd in ("delete", "move", "claim", "test"):
        subprocess.run([sys.executable, str(Path(os.environ["SRC"]) / "engine/gate.py"), cmd, *rest.split()], stdout=subprocess.DEVNULL)
    elif cmd == "until":        # 等 $BOX 下出现这个文件
        while not (box / rest).exists():
            time.sleep(0.05)
    elif cmd == "say":          # 最后的回复
        final = rest
    elif cmd == "stop":
        final = f"做不了。\nFACTORY_STOP: {rest}"
    elif cmd == "spam":         # 一直说个不停，直到被停掉
        while True:
            emit({"type": "assistant", "message": {"id": "m2", "content": [{"type": "text", "text": "还在说"}]}})
            time.sleep(0.2)
    elif cmd == "hang":         # 卡在这里，直到测试放行
        (box / "pid").write_text(str(os.getpid()))
        while not (box / "go").exists():
            time.sleep(0.1)
    elif cmd == "remote":       # 别人这时往远程推了一个提交
        other = box / "other"
        path, text = rest.split(" ", 1)
        put(str(other / path), text, mode="a")
        for args in (["add", "-A"], ["commit", "-qm", "别人的提交"], ["push", "-q", "origin", "main"]):
            subprocess.run(["git", "-C", str(other), *args], check=True)
if role == "review" and "把项目运行起来" in prompt and "norun" not in script[min(n, len(script)) - 1]:       # 照提示运行一次，剧本写了不运行的除外
    subprocess.run([sys.executable, str(Path(os.environ["SRC"]) / "engine/gate.py"), "run"], stdout=subprocess.DEVNULL)
if role == "review" and final.startswith("{") and "checked" not in final:        # 剧本没写证据的，逐条引一段真有的
    said = json.loads(final)
    asked = re.search(r"这次要逐条给证据的（checked）：(.*)", prompt)
    if asked:
        (box / "asked").write_text(asked[1])
    ids = re.findall(r"[\w-]+\.[SA]?\d+", (box / "asked").read_text())       # 退回重给的，还是原来那几条
    git = lambda *a: subprocess.run(["git", *a], capture_output=True, text=True).stdout.splitlines()
    mine = set(git("diff", "--name-only", "main...HEAD"))
    spots = []      # 先引改到的，不够再引没改过的；各条引各的
    for f in sorted(git("ls-files"), key=lambda f: (f not in mine, f)):
        text = Path(f).read_text(errors="replace") if Path(f).is_file() and not f.startswith(("factory/", "factory.toml")) else ""
        lines = [x for x in dict.fromkeys(text.splitlines()) if len("".join(x.split())) > 2]
        spots += [{"file": f, "quote": q, **({} if f in mine else {"unchanged": "本来就有，不用改"})} for q in lines or [text]] if text.strip() else []
    said["checked"] = [{"id": i, **spots[n % len(spots)]} for n, i in enumerate(ids)] if spots else []
    final = json.dumps(said, ensure_ascii=False)
# 和真的命令行一样：接着同一个对话做时，报的是整个对话的累计用量
sid = sys.argv[sys.argv.index("--resume") + 1] if resumed else f"s{os.getpid()}"
with open(box / "sessions", "a") as f:
    f.write(sid + "\n")
times = (box / "sessions").read_text().split().count(sid)
if handed:      # 另开一份：换个会话号，用量接着原来的累计
    sid = f"s{os.getpid()}"
    with open(box / "sessions", "a") as f:
        f.write(f"{sid}\n" * times)
emit({"type": "result", "is_error": False, "result": final, "num_turns": 1, "session_id": sid,
      "modelUsage": {"fake": {"inputTokens": times, "outputTokens": 10 * times, "costUSD": 0.5 * times}}})
