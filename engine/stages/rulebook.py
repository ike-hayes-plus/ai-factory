"""核对规则（规格 1.3 第 9 条）：规则有变动，先和已有的比对，有矛盾的由用户选一句、另一句当场改掉，比对过了才派活。
用户新定的事（decisions.queue）也在这里写进项目仓库。"""
import re
import zlib
from pathlib import Path

import channels
import config
import decisions
import git
import questions
import records
import session
import store

OURS = "工厂："       # 工厂自己的规则，来源以它打头
PUSHES = 3


def _name(e: dict) -> str:
    return f"用户定下的〔{zlib.crc32(decisions.label(e).encode()):08x}〕"


def sources(project: Path, cfg: dict, entries: list[dict]) -> dict[str, str]:
    """会话会收到的全部规则：来源 → 内容。"""
    main, out = cfg["main"], {}
    for f in [session.FACTORY / "rules/redlines.md", *sorted((session.FACTORY / "skills").glob("*/SKILL.md"))]:
        if f.parent.name != "rulebook":
            out[OURS + f.relative_to(session.FACTORY).as_posix()] = f.read_text(encoding="utf-8")
    out |= session.beyond(project, entries)
    files = git.sh(project, "ls-tree", "-r", "--name-only", main)[1].splitlines()
    named = [f for f in files if Path(f).name == "CLAUDE.md" or re.fullmatch(r"factory/skills/[^/]+/SKILL\.md", f)]
    out |= session.committed_rules(project, main, [*named, *cfg["rules_files"]])
    for v in cfg["rules"]:
        out[v["file"]] = git.sh(project, "show", f"{main}:{v['file']}")[1]
    for e in entries:
        if e["kind"] in ("decision", "lesson"):
            out[_name(e)] = e["text"]
    return out


def _state(project: Path) -> dict:
    return store.read_json(decisions.queue_file(project)) or {}


def _open(project: Path) -> list[dict]:
    return [q for q in questions.waiting(project) if q.get("rules")]


def _hashes(found: dict[str, str]) -> dict[str, int]:
    return {n: zlib.crc32(t.encode()) for n, t in found.items()}


def _changed(now: dict[str, int], before: dict[str, int]) -> list[str]:
    return [n for n, h in now.items() if before.get(n) != h]


def _asked(state: dict) -> list[dict]:
    """排着队的里，不是在回答“两句留哪句”的：比对时已经算进去的。"""
    return [o for o in state.get("queue") or [] if not o.get("answer")]


_seen: dict[str, tuple] = {}        # 项目 → (看的时候各处是什么样, 要不要核对)：调度每 3 秒问一次，没动过的不重读


def due(project: Path) -> bool:
    """有没有要核对、要写进仓库的。等用户选留哪句的时候不用，除非规则又变了。"""
    for e in decisions.entries(project):        # 拦它的检查合入了：提醒撤掉
        drop = {"drop": decisions.label(e)}
        if e["kind"] == "lesson" and e.get("rooted") and drop not in (_state(project).get("queue") or []) \
                and (store.load(project, "requirements", e["id"]) or {}).get("state") == "delivered":
            decisions.queue(project, drop)
    cfg, state, waiting = config.committed(project), _state(project), bool(_open(project))
    key = (git.sh(project, "rev-parse", cfg["main"])[1], repr(state), waiting, tuple((str(f), f.stat().st_mtime) for f in session.above(project)))
    if _seen.get(str(project), ("",))[0] != key:
        now = _hashes(sources(project, cfg, decisions.apply(decisions.entries(project), _asked(state))))
        _seen[str(project)] = key, bool(_changed(now, state.get("checked") or {}) or state.get("queue") and not waiting)
    return _seen[str(project)][1]


def run(job) -> None:
    project = job.project
    found = sources(project, job.cfg, decisions.apply(decisions.entries(project), _asked(_state(project))))
    now = _hashes(found)
    # 问过的、选好还没改的：两边都没再变过的照旧算数，不重问；变过的作废，重新比对
    live = lambda x: all(now.get(n) == h for n, h in x["seen"].items())
    for q in _open(project):
        if not live(q):
            store.change(project, "questions", q["id"], {"state": "answered", "choice": 0, "by": "factory", "note": "规则又变了，重新比对"})
    state = store.update(decisions.queue_file(project), lambda s: s.update(queue=[o for o in s.get("queue") or [] if not o.get("answer") or live(o)]))
    if changed := _changed(now, state.get("checked") or {}):
        entries = decisions.apply(decisions.entries(project), _asked(state))
        settled = [q["texts"] for q in _open(project)] + [o["texts"] for o in state["queue"] if o.get("answer")]
        for c in _compare(job, found, changed, entries, settled) if any(not n.startswith(OURS) for n in found) else []:
            questions.ask(project, {**_question(c, entries), "texts": [c["a"]["quote"], c["b"]["quote"]], "seen": {x["from"]: now[x["from"]] for x in (c["a"], c["b"])}}, scope="global")
        store.update(decisions.queue_file(project), lambda s: s.update(checked=now, strikes=0))
    if not _open(project):
        _save(job, state["queue"], now)


def _compare(job, found: dict[str, str], changed: list[str], entries: list[dict], settled: list) -> list[dict]:
    """这次变动带来的矛盾。settled 是正在问用户、或他选好了还没改的那几对。"""
    fine = [e["texts"] for e in entries if e["kind"] == "fine"]
    bare = lambda t: "".join(t.split())
    same = lambda one, two: one in two or two in one
    # 用户说过不矛盾的，要一字不差才算：句子改过，意思可能就变了
    known = lambda a, b: {bare(a), bare(b)} in [{bare(x), bare(y)} for x, y in fine] or any(same(a, x) and same(b, y) or same(a, y) and same(b, x) for x, y in settled)

    def side(s) -> str:
        if not isinstance(s, dict) or not all(isinstance(s.get(k), str) for k in ("from", "quote", "fix")) or not s["quote"].strip():
            return "a 和 b 都要有 from、quote、fix"
        if s["from"] not in found:
            return f"没有这个来源：{s['from']}"
        n = found[s["from"]].count(s["quote"])
        return "" if n == 1 else f"“{s['quote'][:60]}”在 {s['from']} 里出现了 {n} 次，要照抄到只有一处对得上"

    def flaws(d: dict) -> list[str]:
        if not isinstance(d.get("conflicts"), list):
            return ["缺 conflicts，没有矛盾的给空列表"]
        out = []
        for c in d["conflicts"]:
            if not isinstance(c, dict) or not all(isinstance(c.get(k), str) and c[k].strip() for k in ("why", "reason")) or c.get("recommend") not in ("a", "b"):
                out.append("每一对要有 why、reason，recommend 是 a 或 b")
                continue
            if bad := side(c.get("a")) or side(c.get("b")):
                out.append(bad)
                continue
            a, b = c["a"], c["b"]
            ours = [x["from"].startswith(OURS) for x in (a, b)]
            out += [why for wrong, why in (
                (all(ours), "两句都是工厂自己的：用户改不了，不报"),
                (any(ours) and not ours["ab".index(c["recommend"])], "和工厂的规则矛盾的，只能留工厂那边"),
                (not {a["from"], b["from"]} & set(changed) and not known(a["quote"], b["quote"]), "两句都不在这次变动的来源里，以前比对过了"),
                (a["from"] == b["from"] and same(a["quote"], b["quote"]), "a 和 b 是同一句"),
                (any(x["fix"] == x["quote"] for x in (a, b) if not x["from"].startswith(OURS)), "fix 和原文一样，等于没改"),
            ) if wrong]
        return out

    scope = {f: Path(f).parent.as_posix() + "/" for f in found if f.endswith("/CLAUDE.md") and not f.startswith(session.ABOVE)} | {v["file"]: "、".join(v["paths"]) for v in job.cfg["rules"]}
    project, main = job.project, job.cfg["main"]
    everywhere = session.committed_rules(project, main, ["CLAUDE.md", *job.cfg["rules_files"]])
    for f in [f for f in scope if f.endswith("/CLAUDE.md")]:        # 只管一个目录的那份引入的，也只管那个目录
        for g in session.committed_rules(project, main, [f]):
            if g not in everywhere:
                scope.setdefault(g, scope[f])
    data, _, why = session.ask(
        project, "\n\n".join([
            "这次变动的来源：" + "、".join(changed),
            *(["用户说过不矛盾、或已经在处理的，不再报：\n" + "\n".join(f"- {x} ｜ {y}" for x, y in [*fine, *settled])] if fine or settled else []),
            *(f"===== 来源：{n} =====\n{f'（这份只管 {scope[n]}）{chr(10)}' if n in scope else ''}{t}" for n, t in found.items())]),
        check=flaws, skill="rulebook", models=job.cfg["models"], tools=session.READ_ONLY, limit=records.limit(project, "compare"), env={"FACTORY_PROJECT": str(project)},
        log=store.state(project) / "logs" / f"rules-{job.id}.log", beat=lambda doing, **more: job.beat(f"核对规则 {doing}", **more),
        record=lambda ok, use: records.add(project, step="compare", ok=ok, **use))
    if data is None:
        raise questions.Stuck(f"规则有没有矛盾没比对出来：{why}", scope="global")
    return [c for c in data["conflicts"] if not known(c["a"]["quote"], c["b"]["quote"])]


def _question(c: dict, entries: list[dict]) -> dict:
    """两句留哪句。选项里带着另一句怎么改，用户选了程序照着改，不再开会话。"""
    names = {_name(e): decisions.label(e) for e in entries}
    said = lambda s: "你以前定下的" if s["from"] in names else s["from"]

    def without(s: dict) -> tuple[dict, str]:
        if s["from"] in names:
            return {"drop": names[s["from"]]}, "你以前定下的这一条删掉"
        if s["from"].startswith(session.ABOVE):
            return {"add": {"kind": "ignored", "from": s["from"], "text": s["quote"]}}, "工厂不再把这一句带给 AI，你的文件不动。这句话会记进项目仓库，不想公开的选别的"
        return {"edit": {"file": s["from"], "old": s["quote"], "new": s["fix"]}}, f"{s['from']} 里的这一句" + (f"改成：{s['fix']}" if s["fix"].strip() else "删掉")

    options = []
    for key, keep, lose in (("a", c["a"], c["b"]), ("b", c["b"], c["a"])):
        if not lose["from"].startswith(OURS):
            op, effect = without(lose)
            options.append({"label": f"留：{keep['quote']}", "effect": f"另一句（{lose['quote']}）：{effect}", "rule": op, "keep": key})
    recommend = next(i for i, o in enumerate(options) if o["keep"] == c["recommend"])
    options.append({"label": "其实不矛盾，都留着", "effect": "两句照旧都带给 AI，以后不再问", "rule": {"add": {"kind": "fine", "texts": [c["a"]["quote"], c["b"]["quote"]]}}})
    return {"rules": True, "title": "两句规则互相矛盾，留哪句", "detail": f"{c['why']}\n一句来自 {said(c['a'])}：{c['a']['quote']}\n另一句来自 {said(c['b'])}：{c['b']['quote']}",
            "options": options, "recommend": recommend, "basis": "模型自己的判断", "reason": c["reason"], "cost": "选完就改，不花额度；选之前这个项目不派新活",
            "reversible": True, "costs_money": False, "business": True}


def _save(job, ops: list[dict], now: dict[str, int]) -> None:
    """把排队的改动写进项目仓库，合进主分支。now 是比对过的规则。"""
    project = job.project
    job.beat("等合入")
    with channels.landing(project, job.id):
        for _ in range(PUSHES):
            if why := git.sync_main(project, job.cfg["main"]):
                raise questions.Stuck(why, scope="global")
            cfg = config.committed(project)
            main, before = cfg["main"], decisions.entries(project)
            if _changed(_hashes(sources(project, cfg, decisions.apply(before, [o for o in ops if not o.get("answer")]))), now):
                return      # 比对以后主分支上的规则又变了：重新比对
            wt = git.pinned(project, "rules", main)
            after, paths, lost = decisions.apply(before, ops), set(), False
            for e in (o["edit"] for o in ops if "edit" in o):
                f = wt / e["file"]
                try:        # 按字节读写：换行符照原样
                    text = f.read_bytes().decode("utf-8") if f.is_file() else ""
                except UnicodeDecodeError:
                    raise questions.Stuck(f"{e['file']} 不是 UTF-8，改不了：转成 UTF-8 提交后会重新比对", scope="global") from None
                end = "\r\n" if "\r\n" in text else "\n"
                old, new = e["old"].replace("\n", end), e["new"].replace("\n", end)
                if text.count(old) != 1:       # 前面一处改动碰到了它：重新比对
                    lost = True
                    continue
                line = rf"(?m)^[ \t]*(?:[-*+]|\d+[.)、])?[ \t]*{re.escape(old.strip())}[ \t]*(?:\r?\n|\Z)"       # 整行都不要了的，列表符号也不留
                f.write_bytes((text.replace(old, new) if new.strip() or not re.search(line, text) else re.sub(line, "", text)).encode())
                paths.add(e["file"])
            if after != before:
                store.write_json(wt / decisions.FILE, after)
                paths.add(decisions.FILE)
            pushing = ""
            if paths:
                if clash := git.blocking(project, main, paths):
                    raise questions.Stuck(f"项目主目录停在 {main} 上，有没提交的改动碰到要写的文件：{'、'.join(clash)}。提交或挪开后重试", scope="global")
                ok, out = git.commit(wt, "规则：记下用户的决定", paths)
                if not ok:
                    raise questions.Stuck(f"用户的决定提交不了：{out[-500:]}", scope="global")
                head = git.sh(wt, "rev-parse", "HEAD")[1]
                state, out = git.push(project, main, head)
                if state == "rejected" or git.merge(project, main, head):
                    continue
                pushing = f"已合入本地 {main}，但推送远程失败：{out}" if state == "failed" else ""
            again = lost or any(e["kind"] == "fine" for e in before if e not in after)      # 说过不矛盾的又删掉了：重新比对
            checked = {} if again else _hashes(sources(project, cfg, after))
            store.update(decisions.queue_file(project), lambda s: s.update(queue=(s.get("queue") or [])[len(ops):], checked=checked, strikes=0))
            if pushing:
                questions.hold(project, questions.Stuck(pushing, scope="global"))
            return
    raise questions.Stuck(f"用户的决定写不进 {job.cfg['main']}：一直有新提交", scope="global")
