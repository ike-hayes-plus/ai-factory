"""等用户定的问题：存取、回答、登记正在跑的线。队列模式、待办页（hub.py）、命令行共用这一份。

每个问题一个文件 <工作间>/.ai-factory/state/autopilot/questions/<编号>.json，答案单独存 <编号>.answer.json：
答案文件用硬链接原子创建，同一个问题只认第一次回答，不管从网页、命令行还是对话里答。
问题的 state：open 等回答；applied 队列模式已按答案续跑；closed 不用答了（批次已被别的办法处理）。
"""
from __future__ import annotations

import datetime as _dt
import json
import os
import tempfile
from pathlib import Path

KINDS = ("decision", "approval", "line")
HUB_DIR = Path(os.path.expanduser(os.environ.get("AIF_HUB_DIR") or "~/.ai-factory/hub"))


class AnswerError(ValueError):
    """回答不合法，或问题已经处理过。"""


def now() -> str:
    return f"{_dt.datetime.now():%Y-%m-%d %H:%M:%S}"


def write_text(path: Path, text: str, sync: bool = True) -> None:
    """先写完整再换上去，断电、死机不会留下半截文件。"""
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp = tempfile.mkstemp(dir=path.parent, prefix=".tmp-")
    with os.fdopen(fd, "w", encoding="utf-8") as f:
        f.write(text)
        if sync:
            f.flush()
            os.fsync(f.fileno())
    os.replace(tmp, path)


def write_json(path: Path, data, sync: bool = True) -> None:
    write_text(path, json.dumps(data, ensure_ascii=False, indent=2), sync)


def read_json(path: Path):
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None


def ap_dir(wt: Path) -> Path:
    return wt / ".ai-factory/state/autopilot"


def qdir(wt: Path) -> Path:
    return ap_dir(wt) / "questions"


def clean_asks(data) -> list[dict]:
    """校验问题清单；不合格式返回空列表。"""
    if not isinstance(data, dict) or not isinstance(data.get("asks"), list):
        return []
    asks = []
    for a in data["asks"]:
        opts = a.get("options") if isinstance(a, dict) else None
        if not isinstance(opts, list) or not str(a.get("question") or "").strip():
            return []
        options = [{"label": str(o["label"]).strip(), "detail": str(o.get("detail") or "").strip(),
                    "recommended": bool(o.get("recommended")), "action": str(o.get("action") or "").strip()}
                   for o in opts if isinstance(o, dict) and str(o.get("label") or "").strip()]
        if not options:
            return []
        asks.append({"question": str(a["question"]).strip(), "background": str(a.get("background") or "").strip(), "options": options})
    return asks


def create(wt: Path, batch: str, stage: str, kind: str, title: str, asks: list[dict], detail: str = "", redo: str = "", env: bool = False) -> dict:
    """redo：用户的哪个回答没落实成才问的，选重试就重新落实它。env：环境问题，换一批做也会撞上。"""
    asks = clean_asks({"asks": asks})   # 补齐选项字段
    assert kind in KINDS and asks
    base = f"{batch}-{_dt.datetime.now():%m%d-%H%M%S}"
    qid, n = base, 1
    while (qdir(wt) / f"{qid}.json").exists():
        n += 1
        qid = f"{base}-{n}"
    q = {"id": qid, "batch": batch, "stage": stage, "kind": kind, "title": title, "asks": asks, "detail": detail,
         "created": now(), "state": "open", "redo": redo, "env": env}
    write_json(qdir(wt) / f"{qid}.json", q)
    return q


def load_all(wt: Path) -> list[dict]:
    out = []
    for f in sorted(qdir(wt).glob("*.json")) if qdir(wt).is_dir() else []:
        if f.name.endswith(".answer.json") or f.name.startswith("."):
            continue
        q = read_json(f)
        if isinstance(q, dict) and q.get("id") == f.stem:
            q["answer"] = read_json(qdir(wt) / f"{q['id']}.answer.json")
            q["worktree"] = str(wt)
            out.append(q)
    return sorted(out, key=lambda q: q["created"])


def waiting(wt: Path) -> list[dict]:
    """还没回答的。"""
    return [q for q in load_all(wt) if q["state"] == "open" and not q["answer"]]


def answered(wt: Path) -> list[dict]:
    """回答了、队列模式还没处理的。"""
    return [q for q in load_all(wt) if q["state"] == "open" and q["answer"]]


def set_state(wt: Path, qid: str, state: str, note: str = "") -> None:
    f = qdir(wt) / f"{qid}.json"
    q = read_json(f)
    if isinstance(q, dict):
        q.update(state=state, closed=now(), note=note)
        write_json(f, q)


def answer(wt: Path, qid: str, choices: list[dict], via: str) -> dict:
    """choices 与 asks 一一对应：{"option": 序号（从 0 起）或 None, "text": 补充说明}。"""
    q = next((x for x in load_all(wt) if x["id"] == qid), None)
    if q is None:
        raise AnswerError(f"没有这个问题：{qid}")
    if q["answer"] or q["state"] != "open":
        raise AnswerError("这个问题已经处理过了，这次回答没有生效")
    if not isinstance(choices, list) or len(choices) != len(q["asks"]):
        raise AnswerError(f"这里有 {len(q['asks'])} 个问题，要逐个回答")
    clean = []
    for c, a in zip(choices, q["asks"]):
        opt = c.get("option") if isinstance(c, dict) else None
        text = str(c.get("text") or "").strip()[:4000] if isinstance(c, dict) else ""
        if opt is not None and (isinstance(opt, bool) or not isinstance(opt, int) or not 0 <= opt < len(a["options"])):
            raise AnswerError("选项序号不对")
        if opt is None and (not text or q["kind"] != "decision"):
            raise AnswerError("每个问题都要选一项" + ("，或写明你的决定" if q["kind"] == "decision" else ""))
        clean.append({"option": opt, "label": a["options"][opt]["label"] if opt is not None else "", "text": text})
    ans = {"choices": clean, "via": via, "at": now()}
    target = qdir(wt) / f"{qid}.answer.json"
    tmp = qdir(wt) / f".answer-{qid}-{os.getpid()}-{os.urandom(4).hex()}"
    write_json(tmp, ans)
    try:
        os.link(tmp, target)
    except FileExistsError:
        raise AnswerError("这个问题已经处理过了，这次回答没有生效") from None
    finally:
        tmp.unlink(missing_ok=True)
    return ans


def answer_text(q: dict) -> str:
    return "；".join("，".join(x for x in (c["label"], c["text"]) if x) for c in (q.get("answer") or {}).get("choices", []))


# ---------- 正在跑的线：队列模式启动时登记，待办页和看门狗按它找工作间 ----------
def pid_alive(pid, word: str) -> bool:
    import subprocess
    if not isinstance(pid, int) or pid <= 0:
        return False
    p = subprocess.run(["ps", "-o", "command=", "-p", str(pid)], stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, text=True)
    return word in p.stdout


def register_line(wt: Path) -> None:
    f = HUB_DIR / "lines" / (str(wt).strip("/").replace("/", "-") + ".json")
    write_json(f, {"worktree": str(wt), "at": now()})


def lines() -> list[Path]:
    out = []
    for f in sorted((HUB_DIR / "lines").glob("*.json")) if (HUB_DIR / "lines").is_dir() else []:
        d = read_json(f)
        wt = Path(d["worktree"]) if isinstance(d, dict) and d.get("worktree") else None
        if wt and ap_dir(wt).is_dir():
            out.append(wt)
    return out


def hub_alive() -> bool:
    d = read_json(HUB_DIR / "hub.json")
    return isinstance(d, dict) and pid_alive(d.get("pid"), "hub.py")


def set_engine(wt: Path, state: str, note: str = "") -> None:
    """队列模式的运行状态：running、waiting、paused、finished、stopped。进程没了但还停在前两种，就是意外退出。"""
    write_json(ap_dir(wt) / "engine.json", {"pid": os.getpid(), "state": state, "note": note, "at": now()})
