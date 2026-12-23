"""用户定下的、以后都算数的事（规格 1.3 第 7、9 条）：长期决定、指出过的错的提醒、验证范围、两句规则留哪句。
存在项目仓库的 factory/decisions.json，跟着项目走，换电脑、换账号都在。改动先排队，和已有的规则比对过、没有矛盾才写进去（stages/rulebook.py）。"""
import json
from pathlib import Path

import config
import git
import store

FILE = config.DECISIONS
LESSON_LONG = 200       # 一条提醒最多多少字


def queue_file(project: Path) -> Path:
    """排队的改动（queue），和上次比对过的规则各是什么内容（checked）。只管这台电脑上做到哪了，丢了重新比对一次。"""
    return store.state(project) / "rules.json"


def label(e: dict) -> str:
    """给用户看的一句话，也用它认出是哪一条。"""
    if e["kind"] == "lesson":
        return f"{e['id']} 你指出过的错 → {e['text']}"
    if e["kind"] == "scope":
        return f"{'每日检查' if e['where'] == 'daily' else '整批门禁'}碰到改了 {e['file']} → {'验全部模块' if e['wide'] else '只验改到的模块'}"
    if e["kind"] == "ignored":
        return f"{e['from']} 里的这一句不带给 AI → {e['text']}"
    if e["kind"] == "fine":
        return f"你说过不矛盾的两句 → {e['texts'][0]} ｜ {e['texts'][1]}"
    return e["text"]


def _key(e: dict) -> tuple:
    """同一件事只留一条：后来的换掉以前的。"""
    return (e["kind"], e["where"], e["file"]) if e["kind"] == "scope" else (e["kind"], e["id"]) if e["kind"] == "lesson" else (e["kind"], label(e).split(" → ")[0] if e["kind"] == "decision" else label(e))


def apply(entries: list[dict], ops: list[dict]) -> list[dict]:
    for op in ops:
        if e := op.get("add"):
            gone = {_key(e), ("lesson", e.get("same_as"))}
            entries = [x for x in entries if _key(x) not in gone] + [e]
        elif "drop" in op:
            entries = [x for x in entries if label(x) != op["drop"]]
    return entries


def read(project: Path, rev: str) -> list[dict]:
    """rev 上提交的那一份。没有这个文件的是空的；读不出来的报错，不当成没有。"""
    code, text = git.sh(project, "show", f"{rev}:{FILE}")
    if code != 0:
        return []
    try:
        found = json.loads(text)
        [(_key(e), label(e)) for e in found]
        return found
    except (ValueError, KeyError, TypeError, IndexError) as e:
        raise ValueError(f"{FILE} 读不出来，多半是手工改坏了：{e}") from None


def entries(project: Path, queued: bool = False) -> list[dict]:
    """已经生效的；queued 是连排着队、还没比对的一起算。"""
    try:
        main = config.committed(project)["main"]
    except (OSError, ValueError):
        main = "HEAD"
    found = read(project, main)
    return apply(found, (store.read_json(queue_file(project)) or {}).get("queue") or []) if queued else found


def queue(project: Path, *ops: dict) -> None:
    store.update(queue_file(project), lambda s: s.setdefault("queue", []).extend(ops))


def keep(project: Path, text: str) -> None:
    """用户说以后都照此办的。同一个问题后来改了主意的，换掉旧的。"""
    queue(project, {"add": {"kind": "decision", "text": text}})


def forget(project: Path, text: str, **more) -> None:
    """删掉一条（文字和 kept 列出的一样）。more 一起记在排队的改动上。"""
    for e in entries(project, queued=True):
        if label(e) == text and e["kind"] == "lesson" and store.load(project, "requirements", e["id"]):
            store.change(project, "requirements", e["id"], lambda r: r["lesson"].update(dropped=True))
    queue(project, {"drop": text, **more})


def lessons(project: Path, queued: bool = False) -> list[dict]:
    """用户指出过、还要提醒的错。拦它的检查已经合入的（rooted）不再提醒。"""
    return [e for e in entries(project, queued) if e["kind"] == "lesson"
            and not (e.get("rooted") and (store.load(project, "requirements", e["id"]) or {}).get("state") == "delivered")]


def kept(project: Path) -> list[str]:
    """用户能看能删的全部，连刚定、还在比对的。"""
    live = {e["id"] for e in lessons(project, queued=True)}
    return [label(e) for e in entries(project, queued=True) if e["kind"] != "lesson" or e["id"] in live]


def told(project: Path) -> str:
    """长期决定写成给会话看的一段话；没有就是空串。"""
    lines = [e["text"] for e in entries(project) if e["kind"] == "decision"]
    return "用户以前定下、以后都照此办的，照着做、不再问；这次的原话和它冲突的，列成有歧义的问用户：\n" + "\n".join(f"- {t}" for t in lines) if lines else ""


def scopes(project: Path, where: str) -> dict[str, bool]:
    """用户说过改了这些文件要不要验全部模块：文件 → 要不要。"""
    return {e["file"]: e["wide"] for e in entries(project, queued=True) if e["kind"] == "scope" and e["where"] == where}
