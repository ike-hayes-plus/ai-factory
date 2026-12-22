#!/usr/bin/env python3
"""门禁和自测的同一个入口（规格 5.2、5.3、5.6）：先查改动合不合规，再按模块查构建索引，该跑的才跑。

开发会话自测时在工作间里直接运行本文件；引擎在工单做完、整批做完、变基之后调用 check()。
"""
import os
import re
import signal
import sys
from pathlib import Path

import build
import channels
import config
import git
import questions
import records
import store

SECRET = re.compile(rb"(AKIA[0-9A-Z]{16}|-----BEGIN (RSA |EC |OPENSSH |DSA |PGP )?PRIVATE KEY"
                    rb"|(^|[^a-zA-Z0-9])sk-[a-zA-Z0-9_-]{20,}|ghp_[a-zA-Z0-9]{30,}|xox[baprs]-[a-zA-Z0-9-]{10,})")
FROZEN = ("factory/requirements/", "factory/design/", "factory.toml")     # 已确认的需求、契约和项目配置，开发不许改
TEST_FILE = re.compile(r"(^|/)(tests?|__tests__|spec)/|(^|/)test_[^/]*$|(Test|Tests|IT|_test|\.test|\.spec)\.[^/.]+$")
ASSERTION = re.compile(r"\b(assert\w*|expect|verify|should\w*|check(That)?)\b")


SKIP = re.compile(r"@Disabled\b|@Ignore\b|\b(it|describe|test)\.(skip|todo)\(|\bx(it|describe|test)\(|@pytest\.mark\.skip|@unittest\.skip|\bpytest\.skip\(|\bt\.Skip\(")
BUILD_CONFIG = re.compile(r"(^|/)(pom\.xml|build\.gradle(\.kts)?|package\.json|(jest|vitest|karma|playwright)\.config\.[^/]+|pytest\.ini|pyproject\.toml|setup\.cfg|tox\.ini)$")


def _weakened(wt: Path, main: str, f: str) -> str:
    """这张工单（没提交的改动）有没有为了过门禁削弱已有的测试：删改拉出工作间时主分支上已有的断言行、给已有测试加跳过标记、
    在构建配置里跳过或排除测试。返回原因，没有是空串。
    已有的按分叉点算：别的批次后来往主分支加的、本批前面的工单新加或合法改过的，都不算这张工单删的。"""
    if not (TEST_FILE.search(f) or BUILD_CONFIG.search(f)):
        return ""
    code, base = git.sh(wt, "merge-base", main, "HEAD")
    base = base if code == 0 else main
    code, before = git.sh(wt, "show", f"{base}:{f}")
    if code != 0:
        return ""
    old = set(line.strip() for line in before.splitlines())
    diff = git.sh(wt, "diff", "--no-renames", "-U0", "HEAD", "--", f)[1].splitlines()
    removed = [line[1:].strip() for line in diff if line.startswith("-") and not line.startswith("---")]
    added = [line[1:] for line in diff if line.startswith("+") and not line.startswith("+++")]
    if TEST_FILE.search(f):
        if any(ASSERTION.search(line) and line in old for line in removed):
            return "删掉或改了已有的测试断言"
        if any(SKIP.search(line) for line in added):
            return "给已有的测试加了跳过标记"
        return ""
    if any(re.search(r"test|spec", line, re.I) and re.search(r"skip|exclude|ignore", line, re.I) for line in added):
        return "在构建配置里跳过或排除了测试"
    return ""


def violations(wt: Path, files: set[str], allowed: list[str], main: str = "main", assertions: list[str] = ()) -> list[str]:
    """assertions 是工单写明要改断言的旧测试（行为本来就要变的）；别的已有断言为了过门禁改掉，程序拦下。"""
    out = []
    for f in sorted(files):
        p = wt / f
        if p.is_file() and SECRET.search(p.read_bytes()):
            out.append(f"{f} 里有疑似密钥")
        if f.startswith(FROZEN):
            out.append(f"{f} 是已确认的文档或项目配置，不许改")
        elif not git.within(f, allowed):
            out.append(f"{f} 超出本工单允许修改的范围：{' '.join(allowed)}")
        elif not git.within(f, list(assertions)) and (why := _weakened(wt, main, f)):
            out.append(f"{f} {why}：工单没写明这条旧行为要变，不许为了过门禁削弱已有的测试，改代码让它通过")
    return out


def unauthorized(paths: list[str], cfg: dict, requirement: dict | None) -> list[str]:
    """这些允许修改的路径里，碰到项目受保护的路径、而用户没有在这个需求上授权的。"""
    granted = [p for g in (requirement or {}).get("grants") or [] for p in g.get("paths") or []]
    touches = lambda a: any(git.within(a, [p]) or git.within(p.rstrip("/"), [a]) for p in cfg["protected"])
    return [a for a in paths if touches(a.rstrip("/")) and not git.within(a.rstrip("/"), granted)]


# 几乎每个模块都有的文件名：拿它们去搜，下游全被拉进来跑测试，等于没判断
COMMON = {"package", "index", "pom", "build", "settings", "application", "main", "app", "config", "readme", "init", "__init__",
          "module", "mod", "lib", "utils", "util", "types", "constants", "common", "test", "tests", "gradle", "tsconfig", "vite"}


def _mentioned(wt: Path, cfg: dict, name: str, words: set[str]) -> bool:
    """模块里有没有提到这些名字（整词）。项目可以在 common_names 里补自己的常见名。"""
    common = COMMON | {w.lower() for w in cfg.get("common_names", [])}
    words = {w for w in words if w.lower() not in common}
    return bool(words) and git.sh(wt, "grep", "-q", "-w", "-F", *(x for w in sorted(words) for x in ("-e", w)), "--", cfg["modules"][name]["path"])[0] == 0


def allowed(batch: dict, ticket: str = "", key: str = "allowed_paths") -> list[str]:
    """一张工单允许改的路径（key 是 assertions 时：写明要改断言的旧测试）；不指定工单就是整批的。"""
    return sorted({p for t in batch["tickets"] if not ticket or t["id"] == ticket for p in t.get(key) or []})


def _verify(project: Path, wt: Path, cfg: dict, plan: list[tuple[str, str]], job: str, heavy: bool, changed: set[str],
            every: bool = False, allow=(), baseline: bool = False, upstream=frozenset()) -> tuple[bool, str, str]:
    """按顺序跑这些模块的这些步骤。返回 (通过, 说明, 第一个没过的模块)。
    工单的遇到没过的就停，开发改一处验一处。整批的（heavy）和静态检查（every，几分钟就跑完）一轮把错报全：测试没过的接着跑别的模块，
    构建没过的只跳过它自己的测试和依赖它的模块——一轮只报一个模块，修一轮暴露下一个，一批要排十几轮整批门禁。"""
    with build.steady(wt):
        return _run_plan(project, wt, cfg, plan, job, heavy, changed, every, allow, baseline, upstream)


def _run_plan(project: Path, wt: Path, cfg: dict, plan: list[tuple[str, str]], job: str, heavy: bool, changed: set[str],
              every: bool, allow=(), baseline: bool = False, upstream=frozenset()) -> tuple[bool, str, str]:
    lines, failures, broken, early = [], [], set(), {}
    plan = [(n, k) for n, k in plan if cfg["modules"][n][k]]
    for i, (name, kind) in enumerate(plan):
        stopped = broken & ({name} | config.upstream(cfg, {name}))
        if stopped:
            lines.append(f"[{name} {build.LABEL[kind]}] {'、'.join(sorted(stopped))} 没构建出来，没跑")
            continue
        if kind in cfg["together"] and (name, kind) not in early:
            # 项目配了一次跑几个模块的命令：接下来连着的同一步合成一次调用；定不下来的（说不清哪个没过）照常逐个跑
            group = []
            for n, k in plan[i:]:
                if k != kind:
                    break
                if not broken & ({n} | config.upstream(cfg, {n})):
                    group.append(n)
            done = build.run_many(project, wt, cfg, group, kind, job, heavy=heavy, changed=changed, allow=allow, baseline=baseline,
                                  upstream=upstream)
            early |= {(n, kind): done.get(n) for n in group}
        hit = early.pop((name, kind), None)
        ok, out, skipped, timed_out = hit or build.run(project, wt, cfg, name, kind, job, heavy=heavy, changed=changed, allow=allow,
                                                       baseline=baseline, upstream=name in upstream)
        flaky = False
        if timed_out:
            # 超时多半是机器忙，不是代码错：再跑一次，还超时才算没过，交给接手的人时说明是超时
            ok, out, skipped, timed_out = build.run(project, wt, cfg, name, kind, job, heavy=heavy, changed=changed, allow=allow, baseline=baseline, retry=True,
                                                      upstream=name in upstream)
            out += "\n（连续两次超时：先看是不是测试本身太慢或卡住，不一定是代码逻辑错）" if timed_out else ""
        elif not ok and heavy and kind in ("test", "quick"):
            # 整批门禁和每日检查的测试没过：原样再跑一次，过了的是不稳定的测试，不让模型白修一轮、不替用户提修复需求，记进报表。
            # 自测和工单门禁不重跑：开发要拿到真报错
            ok, again, skipped, timed_out = build.run(project, wt, cfg, name, kind, job, heavy=heavy, changed=changed, allow=allow, baseline=baseline, retry=True,
                                                      upstream=name in upstream)
            flaky, out = ok, out if ok else again
            if flaky:
                records.add(project, step="flaky", module=name, kind=kind, job=job)
        lines.append(f"[{name} {build.LABEL[kind]}] " + ("内容没变，上次已通过，跳过" if skipped else
                                                        "第一次没过、原样重跑通过：测试不稳定，报表里列着" if flaky else "通过" if ok else "没过"))
        if not ok:
            failures.append((name, kind, out))
            if kind == "build":
                broken.add(name)
            if not (heavy or every):
                break
    if not failures:
        return True, "\n".join(lines) or "没有改到需要构建或测试的模块", ""
    share = 6000 // len(failures)       # 交给模型的总长不变，每个没过的模块分一份末尾
    return False, "\n".join(lines) + "".join(f"\n\n[{n} {build.LABEL[k]}]\n{out[-share:]}" for n, k, out in failures), failures[0][0]


def everything(project: Path, wt: Path, since: str, wide: bool | None, job: str = "", used=frozenset()) -> tuple[bool, str, str]:
    """每日检查（全局兜底）：上次通过以后（since）主分支改到的模块和依赖它们的全部模块，静态检查、构建并跑整套测试，
    内容没变、上次通过的跳过。改到不属于模块的文件的，和整批门禁一样按范围命令或用户的决定（wide）定范围，说不清就停下问：
    兜底也不自己跑全量。返回 (通过, 说明, 没过的模块)。"""
    build.forget(wt)
    cfg = config.load(wt)
    code, out = git.sh(wt, "diff", "--name-only", "--no-renames", f"{since}..HEAD")
    if code != 0:       # 上次通过的提交不在了（主分支被改写过）：改了什么说不清，按改到全部根文件处理
        out = "\n".join(f for f in git.sh(wt, "ls-files")[1].splitlines() if config.shared(cfg, f)) or "factory.toml"
    files = set(out.splitlines())
    names = {n for f in files for n in config.users(cfg, f)}
    names |= {m for u in config.used(project, cfg) if u["name"] in used for m in u["modules"]}       # 用的别的项目装出了新构件
    common = sorted(f for f in files if config.shared(cfg, f) or code != 0)
    if common:
        names |= _scope(project, wt, cfg, common, wide, job, daily=True)
    names |= config.downstream(cfg, names)
    plan, feeding = _plan(cfg, names, set(), lambda n: ("lint", "build", "test"))
    return _verify(project, wt, cfg, plan, job, True, set(), baseline=True, upstream=feeding)


PHASE = {"lint": 0, "build": 1, "quick": 2, "test": 2}


def _plan(cfg: dict, names: set[str], compiled: set[str], steps) -> tuple[list[tuple[str, str]], set[str]]:
    """要验的模块（names）跑 steps 给的几步，只构建的下游（compiled）只构建，它们依赖的模块先构建出来（feeding：只为下游构建，
    命令拿到 FACTORY_ROLE=upstream，可以跳过检查插件）。项目说上游不用先构建的（prebuild = false：Cargo、Go 这类自己会编依赖），不排它们。
    配了一次跑几个模块的命令（together）的，同一步排在一起：先全部静态检查，再全部构建，再全部测试，好合成一次调用。"""
    feeding = config.upstream(cfg, names | compiled) - names - compiled if cfg["prebuild"] else set()
    plan = [(n, k) for n in config.ordered(cfg, names | compiled | feeding) for k in (steps(n) if n in names else ("build",))]
    return (sorted(plan, key=lambda p: PHASE[p[1]]) if cfg["together"] else plan), feeding


def check(project: Path, wt: Path, files: set[str], *, allowed: list[str] | None = None, assertions: list[str] = (),
          whole: bool = False, wide: bool | None = None, job: str = "") -> tuple[bool, str]:
    """files 是要验的改动。allowed 给了就查白名单和已有断言（工单）；whole 是整批：依赖它们的模块也一起验。
    依赖它们的模块一律构建（接口、签名改坏了编译就拦住）；测试只跑提到了本批改过或删掉的已有文件名字的，常见的文件名不算。
    改到不属于任何模块的非文档文件（根构建配置这类，config.shared）的，影响到哪些模块程序判断不了：
    项目配了范围命令（scope）的按它说的加进来；没配或它说不清的，按用户的决定（wide），没决定过就停下问。
    要验的模块依赖的模块先构建出来，本工作间里已有同样内容的产物就跳过。
    模块配了快测的用快测（工单和整批都是，改了什么测什么），整套测试由每日检查兜底。配了静态检查的先跑它。"""
    build.forget(wt)        # 会话、合冲突都可能改过文件
    cfg = config.load(wt)
    bad = violations(wt, files, allowed, cfg["main"], assertions) if allowed is not None else []
    if bad:
        return False, "改动不合规：\n" + "\n".join(f"- {b}" for b in bad)
    names = {n for f in files for n in config.users(cfg, f)}
    common = sorted(f for f in files if config.shared(cfg, f))
    if whole and common:
        names |= _scope(project, wt, cfg, common, wide, job)
    # 检查别的模块的模块（架构规则、接口兼容、登记核对这类，checks）：它依赖的模块改了就跟着验，它的快测按改动挑要跑的检查
    names |= {n for n, m in cfg["modules"].items() if m["checks"] and config.upstream(cfg, {n}) & names}
    # 只构建、不跑测试的下游。工单门禁编译直接依赖改动模块的：接口、签名改坏了当场拦住，不等整批
    compiled = {n for n, m in cfg["modules"].items() if set(m["deps"]) & names} - names
    if whole:
        below = config.downstream(cfg, names) - names
        if cfg["affected"]:         # 项目自己说哪些下游要测（按包、按模块路径引用的语言，搜文件名会漏）
            said = _ask(project, wt, cfg, cfg["affected"], sorted(files), job, "affected")
            tested = below if said is None else said & below
        else:
            old = {Path(f).stem for f in git.sh(wt, "diff", "--name-only", "--no-renames", "--diff-filter=MD", f"{cfg['main']}...HEAD")[1].splitlines()}
            tested = {n for n in below if _mentioned(wt, cfg, n, old)}
        names |= tested
        compiled = below - names
    # 静态检查不用构建、不排队，几分钟就能报出格式和规范问题：先把要验的模块都查完、一次报全，没过就不进构建排队
    ok, text, _ = _verify(project, wt, cfg, [(n, "lint") for n in config.ordered(cfg, names)], job, whole, files, every=True)
    if not ok:
        return False, text
    plan, feeding = _plan(cfg, names, compiled, lambda n: ("build", "quick" if cfg["modules"][n]["quick"] else "test"))
    return _verify(project, wt, cfg, plan, job, whole, files, allow=assertions, upstream=feeding)[:2]


SCOPE_SECONDS = 300     # 范围命令、下游命令、整理命令最长跑多久


def sync(project: Path, wt: Path, files: set[str], job: str = "") -> tuple[bool, set[str], list[str], str]:
    """工单的改动过门禁之前，先跑改到的模块的整理命令（sync：更新锁文件、自动格式化、代码生成）。开发会话只有改文件的工具，
    这些事做不了；放进构建命令里顺带做，又会被判越界、记成白跑。返回 (成没成, 整理后的改动, 整理命令写出、算工单份内的文件, 没成时的输出)。
    整理命令写出的文件在模块目录里、或模块的 sync_files 里列了的（根目录的锁文件这类），算工单份内的；别处的照常按白名单查。"""
    cfg = config.load(wt)
    todo = [n for n in config.ordered(cfg, {n for f in files for n in config.users(cfg, f)}) if cfg["modules"][n]["sync"]]
    if not todo:
        return True, files, [], ""
    for name in todo:
        m = cfg["modules"][name]
        log = store.state(project) / "logs" / f"sync-{name}-{job or wt.name}.log"
        listing = log.with_suffix(".changed")
        store.write_text(listing, "".join(f"{f}\n" for f in sorted(files)))
        with channels.reading(project, job):
            code, _, timed_out = build.execute(project, job, m["sync"], wt / m["path"], {**os.environ, "FACTORY_CHANGED": str(listing),
                                               "FACTORY_MODULE": name, "FACTORY_ROOT": str(wt)}, cfg["limits"].get("scope", SCOPE_SECONDS), log, own=wt)
        build.forget(wt)
        if code != 0 or timed_out:
            return False, files, [], f"[{name} 整理]没过：\n{log.read_text(encoding='utf-8', errors='replace')[-3000:]}"
    after = set(git.changed(wt))
    mine = sorted(f for f in after - files if any((not cfg["modules"][n]["path"] or git.within(f, [cfg["modules"][n]["path"]]))
                                                  or config.matches(f, cfg["modules"][n]["sync_files"]) for n in todo))
    return True, after, mine, ""


def _ask(project: Path, wt: Path, cfg: dict, command: str, files: list[str], job: str, kind: str) -> set[str] | None:
    """问项目的命令（范围命令 scope、下游命令 affected）这些改动影响到哪些模块。它从 FACTORY_CHANGED 读改动，输出模块名，
    说不清就输出 all。没跑成、超时、输出 all 的返回 None。"""
    log = store.state(project) / "logs" / f"{kind}-{job or wt.name}.log"
    listing = log.with_suffix(".changed")
    store.write_text(listing, "".join(f"{f}\n" for f in files))
    with channels.reading(project, job):
        code, _, timed_out = build.execute(project, job, command, wt, {**os.environ, "FACTORY_CHANGED": str(listing)},
                                           cfg["limits"].get("scope", SCOPE_SECONDS), log, own=wt)
    said = set(log.read_text(encoding="utf-8", errors="replace").split()) if code == 0 and not timed_out else {"all"}
    if "all" in said:
        return None
    if unknown := said - set(cfg["modules"]):
        raise questions.Stuck(f"{'范围' if kind == 'scope' else '下游'}命令说的模块 {sorted(unknown)} 在 factory.toml 里没有声明：先修好这条命令", scope="global")
    return said


def _scope(project: Path, wt: Path, cfg: dict, common: list[str], wide: bool | None, job: str = "", daily: bool = False) -> set[str]:
    """改到的非模块文件影响到哪些模块。真正的全量要用户同意（规格 1.3 第 3 条），所以说不清时不自己铺开。"""
    if cfg["scope"]:
        said = _ask(project, wt, cfg, cfg["scope"], common, job, "scope")
        if said is not None:
            return said
    if wide is None:
        n = len(cfg["modules"])
        who = "主分支上次每日检查通过以后" if daily else "本批"
        rest = ("其余模块这回不验，下回每日检查只看再改到的；它们要是被弄坏了，要等后续批次的门禁或你自己发现" if daily
                else "其余模块交给每日检查兜底，有问题自动提修复需求")
        raise questions.Stuck(f"{who}改到了不属于任何模块的文件：{'、'.join(common)}", draft={
            "title": f"{who}改了影响全部模块的文件，要不要验全部模块",
            "detail": f"改到的文件：{'、'.join(common)}。工厂判断不了它们影响哪些模块" + ("（范围命令也没说清）" if cfg["scope"] else "（项目没配范围命令 scope）") + "。",
            "options": [{"label": f"验全部 {n} 个模块", "effect": ("每日检查" if daily else "整批门禁") + "构建并测试全部模块，会慢不少", "change": False, "wide": True},
                        {"label": "只验改到的模块", "effect": rest, "change": False, "wide": False}],
            "recommend": 0, "basis": "业内通行做法", "reason": "根构建配置改坏了，往往是别的模块先坏；" + ("兜底这一回验全最稳" if daily else "交付前验全最稳"),
            "cost": "验全部要多花构建时间，不花额度；常改这类文件的，给项目配一条范围命令就不用每次问",
            "reversible": True, "costs_money": False})
    return set(cfg["modules"]) if wide else set()


RUN_SECONDS = 540       # 评审把项目运行起来核对，最长跑多久：要在会话 Bash 工具的上限（10 分钟）里跑完


def main() -> int:
    """开发会话的自测：验当前工单没提交的改动。带 run 参数的是评审做最终核对：把项目运行起来（项目配的 run 命令）。
    两样都由这里跑，不让会话直接执行项目命令：跑的是开发写的代码，要套沙箱、有时限，起的进程跟着收掉。"""
    project, batch, ticket = (os.environ.get(k) for k in ("FACTORY_PROJECT", "FACTORY_BATCH", "FACTORY_TICKET"))
    if not (project and batch):
        print("只能在工厂派的活里运行")
        return 2
    # 会话被停掉时（超时、作业被处置）这里收到 SIGTERM：抛出去，在跑的构建跟着停（build.execute 收尾时停掉它的进程组）
    for sig in (signal.SIGTERM, signal.SIGHUP):
        signal.signal(sig, lambda *_: sys.exit(143))
    wt, job, broken = Path.cwd(), os.environ.get("FACTORY_JOB", ""), ""
    if sys.argv[1:] == ["run"]:
        log = store.state(Path(project)) / "logs" / f"run-{job or batch}.log"
        cfg = config.load(wt)
        with channels.reading(Path(project), job), channels.number() as lane:
            code = build.execute(Path(project), job, cfg["run"], wt, {**os.environ, "FACTORY_LANE": str(lane)},
                                 min(cfg["limits"].get("run", RUN_SECONDS), RUN_SECONDS), log, own=wt)[0]
        print(log.read_text(encoding="utf-8", errors="replace")[-6000:])
        return code
    b = store.load(Path(project), "batches", batch)
    try:
        ok, files, made, text = sync(Path(project), wt, set(git.changed(wt)), job)
        if ok:
            ok, text = check(Path(project), wt, files, allowed=allowed(b, ticket or "") + made, assertions=allowed(b, ticket or "", "assertions"), job=job)
    except questions.Stuck as stuck:
        ok, text, broken = False, f"{stuck.why}\n\n这不是代码的问题，不要为它改代码，现在就结束。", stuck.why
    if job:     # 留给引擎：会话结束后由它停下来等用户处理
        store.change(Path(project), "jobs", job, {"environment": broken})
    print(text)
    return build.BROKEN if broken else 0 if ok else 1


if __name__ == "__main__":
    sys.exit(main())
