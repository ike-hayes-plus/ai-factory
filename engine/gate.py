#!/usr/bin/env python3
"""门禁和自测的同一个入口（规格 5.2、5.3、5.6）：先查改动合不合规，再按模块查构建索引，该跑的才跑。

开发会话自测时在工作间里直接运行本文件；引擎在工单做完、整批做完、变基之后调用 check()。
"""
import os
import re
import sys
from pathlib import Path

import build
import config
import git
import questions
import store

SECRET = re.compile(rb"(AKIA[0-9A-Z]{16}|-----BEGIN (RSA |EC |OPENSSH |DSA |PGP )?PRIVATE KEY"
                    rb"|(^|[^a-zA-Z0-9])sk-[a-zA-Z0-9_-]{20,}|ghp_[a-zA-Z0-9]{30,}|xox[baprs]-[a-zA-Z0-9-]{10,})")
FROZEN = ("factory/requirements/", "factory/design/", "factory.toml")     # 已确认的需求、契约和项目配置，开发不许改


def violations(wt: Path, files: set[str], allowed: list[str]) -> list[str]:
    out = []
    for f in sorted(files):
        p = wt / f
        if p.is_file() and SECRET.search(p.read_bytes()):
            out.append(f"{f} 里有疑似密钥")
        if f.startswith(FROZEN):
            out.append(f"{f} 是已确认的文档或项目配置，不许改")
        elif not git.within(f, allowed):
            out.append(f"{f} 超出本工单允许修改的范围：{' '.join(allowed)}")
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
    """模块里有没有提到这些名字（整词）。"""
    words = {w for w in words if w.lower() not in COMMON}
    return bool(words) and git.sh(wt, "grep", "-q", "-w", "-F", *(x for w in sorted(words) for x in ("-e", w)), "--", cfg["modules"][name]["path"])[0] == 0


def allowed(batch: dict, ticket: str = "") -> list[str]:
    """一张工单允许改的路径；不指定工单就是整批的。"""
    return sorted({p for t in batch["tickets"] if not ticket or t["id"] == ticket for p in t["allowed_paths"]})


def _verify(project: Path, wt: Path, cfg: dict, plan: list[tuple[str, str]], job: str, heavy: bool, changed: set[str],
            every: bool = False) -> tuple[bool, str, str]:
    """按顺序跑这些模块的这些步骤。返回 (通过, 说明, 第一个没过的模块)。
    工单的遇到没过的就停，开发改一处验一处。整批的（heavy）和静态检查（every，几分钟就跑完）一轮把错报全：测试没过的接着跑别的模块，
    构建没过的只跳过它自己的测试和依赖它的模块——一轮只报一个模块，修一轮暴露下一个，一批要排十几轮整批门禁。"""
    with build.steady(wt):
        return _run_plan(project, wt, cfg, plan, job, heavy, changed, every)


def _run_plan(project: Path, wt: Path, cfg: dict, plan: list[tuple[str, str]], job: str, heavy: bool, changed: set[str],
              every: bool) -> tuple[bool, str, str]:
    lines, failures, broken = [], [], set()
    for name, kind in plan:
        if not cfg["modules"][name][kind]:
            continue
        stopped = broken & ({name} | config.upstream(cfg, {name}))
        if stopped:
            lines.append(f"[{name} {build.LABEL[kind]}] {'、'.join(sorted(stopped))} 没构建出来，没跑")
            continue
        ok, out, skipped = build.run(project, wt, cfg, name, kind, job, heavy=heavy, changed=changed)
        if not ok and build.TIMED_OUT in out[-200:]:
            # 超时多半是机器忙，不是代码错：先原样再跑一次，还超时才算没过，交给接手的人时说明是超时
            ok, out, skipped = build.run(project, wt, cfg, name, kind, job, heavy=heavy, changed=changed)
            out += "\n（连续两次超时：先看是不是测试本身太慢或卡住，不一定是代码逻辑错）" if not ok and build.TIMED_OUT in out[-200:] else ""
        lines.append(f"[{name} {build.LABEL[kind]}] " + ("内容没变，上次已通过，跳过" if skipped else "通过" if ok else "没过"))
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


def everything(project: Path, wt: Path, job: str = "") -> tuple[bool, str, str]:
    """每日检查：主分支上全部模块静态检查、构建并跑整套测试，内容没变、上次通过的跳过。返回 (通过, 说明, 没过的模块)。"""
    build.forget(wt)
    cfg = config.load(wt)
    return _verify(project, wt, cfg, [(n, k) for n in config.ordered(cfg, set(cfg["modules"])) for k in ("lint", "build", "test")], job, True, set())


def check(project: Path, wt: Path, files: set[str], *, allowed: list[str] | None = None, whole: bool = False, job: str = "") -> tuple[bool, str]:
    """files 是要验的改动。allowed 给了就查白名单（工单）；whole 是整批：依赖它们的模块也一起验。
    依赖它们的模块一律构建（接口、签名改坏了编译就拦住）；测试只跑提到了本批改过或删掉的已有文件名字的，
    常见的文件名不算。改到项目声明的全局文件（global_files）的，全部模块都要验。
    要验的模块依赖的模块先构建出来，本工作间里已有同样内容的产物就跳过。
    模块配了快测的，工单用快测，整批才跑整套测试。配了静态检查的先跑它。"""
    build.forget(wt)        # 会话、合冲突都可能改过文件
    cfg = config.load(wt)
    bad = violations(wt, files, allowed) if allowed is not None else []
    if bad:
        return False, "改动不合规：\n" + "\n".join(f"- {b}" for b in bad)
    names = set(cfg["modules"]) if any(config.is_global(cfg, f) for f in files) else {n for n in (config.owner(cfg, f) for f in files) if n}
    compiled = set()        # 只构建、不跑测试的下游
    if whole:
        old = {Path(f).stem for f in git.sh(wt, "diff", "--name-only", "--no-renames", "--diff-filter=MD", f"{cfg['main']}...HEAD")[1].splitlines()}
        below = config.downstream(cfg, names) - names
        tested = {n for n in below if _mentioned(wt, cfg, n, old)}
        names |= tested
        compiled = below - tested
    # 静态检查不用构建、不排队，几分钟就能报出格式和规范问题：先把要验的模块都查完、一次报全，没过就不进构建排队
    ok, text, _ = _verify(project, wt, cfg, [(n, "lint") for n in config.ordered(cfg, names)], job, whole, files, every=True)
    if not ok:
        return False, text
    test = lambda n: "test" if whole or not cfg["modules"][n]["quick"] else "quick"
    plan = [(n, k) for n in config.ordered(cfg, names | compiled | config.upstream(cfg, names | compiled))
            for k in (("build", test(n)) if n in names else ("build",))]
    return _verify(project, wt, cfg, plan, job, whole, files)[:2]


def main() -> int:
    """开发会话的自测：验当前工单没提交的改动。"""
    project, batch, ticket = (os.environ.get(k) for k in ("FACTORY_PROJECT", "FACTORY_BATCH", "FACTORY_TICKET"))
    if not (project and batch):
        print("只能在工厂派的活里运行")
        return 2
    wt, job, broken = Path.cwd(), os.environ.get("FACTORY_JOB", ""), ""
    try:
        ok, text = check(Path(project), wt, set(git.changed(wt)), allowed=allowed(store.load(Path(project), "batches", batch), ticket or ""), job=job)
    except questions.Stuck as stuck:
        ok, text, broken = False, f"{stuck.why}\n\n这不是代码的问题，不要为它改代码，现在就结束。", stuck.why
    if job:     # 留给引擎：会话结束后由它停下来等用户处理
        store.change(Path(project), "jobs", job, {"environment": broken})
    print(text)
    return build.BROKEN if broken else 0 if ok else 1


if __name__ == "__main__":
    sys.exit(main())
