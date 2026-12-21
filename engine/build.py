"""构建索引：按内容指纹决定跳过还是重跑（规格 5.3）。测试结果各条线共用；构建产物只认本工作间的。"""
import contextlib
import hashlib
import os
import shutil
import signal
import subprocess
import time
from pathlib import Path

import channels
import questions
import records
import store
import watchdog

LABEL = {"build": "构建", "test": "测试", "quick": "快测", "lint": "静态检查"}
BROKEN = 75     # 模块的命令用这个退出码表示环境坏了（容器没起、端口被占、连不上依赖的服务），不是代码的问题


def _git(wt: Path, *args: str, text: str | None = None) -> str:
    return subprocess.run(["git", "-C", str(wt), *args], input=text, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
                          text=True, check=True).stdout


def content(wt: Path, cfg: dict, name: str) -> str:
    """模块内容的指纹：git 管理的文件和没提交的改动，加上它依赖的模块。被忽略的生成物不算，不看文件时间。"""
    m = cfg["modules"][name]
    listed = _git(wt, "ls-files", "-co", "--exclude-standard", "-z", "--", m["path"]).split("\0")
    files = sorted(f for f in listed if f and (wt / f).is_file())
    hashes = _git(wt, "hash-object", "--stdin-paths", text="\n".join(files) + "\n").split() if files else []
    h = hashlib.sha256("".join(f"{f}\0{x}\n" for f, x in zip(files, hashes)).encode())
    for dep in sorted(m["deps"]):
        h.update(content(wt, cfg, dep).encode())
    return h.hexdigest()


def fingerprint(wt: Path, cfg: dict, name: str, kind: str) -> str:
    return hashlib.sha256(f"{content(wt, cfg, name)}\n{cfg['modules'][name][kind]}".encode()).hexdigest()[:32]


def _products(wt: Path) -> Path:
    """本工作间里已经构建出来的产物对应哪个指纹；放在工作间自己的 git 目录里，工作间没了它也没了。"""
    return Path(_git(wt, "rev-parse", "--path-format=absolute", "--git-dir").strip()) / "factory-built.json"


def _passed(project: Path, wt: Path, cfg: dict, name: str, kind: str) -> bool:
    if kind == "build":
        return (store.read_json(_products(wt)) or {}).get(name) == fingerprint(wt, cfg, name, kind)
    done = lambda k: bool((store.read_json(store.state(project) / "build" / f"{name}-{k}-{fingerprint(wt, cfg, name, k)}.json") or {}).get("ok"))
    return done(kind) or kind == "quick" and done("test")       # 整套测试过了的内容，快测不用再跑


def run(project: Path, wt: Path, cfg: dict, name: str, kind: str, job: str = "", *, heavy: bool = False, changed=()) -> tuple[bool, str, bool]:
    """跑一个模块的构建（build）、整套测试（test）、工单用的快测（quick）或静态检查（lint）。返回 (通过, 输出, 是不是跳过的)。
    FACTORY_FINGERPRINT 是这个模块连同上游内容和这条命令的指纹：别的工作间构建过同样内容的，构建命令可以按它取回产物，不用重编。
    heavy 是整批的：只用一部分构建通道、降低优先级，给工单的让路。changed 是这次要验的改动，命令从 FACTORY_CHANGED 指的文件里读得到；
    同一个作业上次没过的输出在 FACTORY_LAST_FAILURE 指的文件里。命令报告环境坏了的抛出 Stuck：让谁改代码都没用，全部停下等用户处理。"""
    fp = fingerprint(wt, cfg, name, kind)
    if _passed(project, wt, cfg, name, kind):
        records.add(project, step=kind, module=name, job=job, ok=True, skipped=True, seconds=0, wait_seconds=0)
        return True, "", True
    queued, limit = time.time(), cfg["modules"][name]["limit"] or records.limit(project, kind, name)
    log = store.state(project) / "logs" / f"{kind}-{name}-{job or 'manual'}.log"
    listing, failed = log.with_suffix(".changed"), log.with_suffix(".failed")
    store.write_text(listing, "".join(f"{f}\n" for f in sorted(changed)))
    env = {**os.environ, "FACTORY_CHANGED": str(listing), "FACTORY_FINGERPRINT": fp,
           **({"FACTORY_LAST_FAILURE": str(failed)} if failed.is_file() else {})}
    with channels.build(project, job, heavy) if kind != "lint" else contextlib.nullcontext():     # 静态检查不构建，不排队
        started = time.time()
        with open(log, "w") as out:
            p = subprocess.Popen(["bash", "-c", cfg["modules"][name][kind]], cwd=wt / cfg["modules"][name]["path"], env=env,
                                 stdout=out, stderr=subprocess.STDOUT, start_new_session=True, preexec_fn=(lambda: os.nice(10)) if heavy else None)
            if job:     # 构建期间没有别的动静：告诉看门狗最晚什么时候该有；构建有自己的时限，这段时间不算进会话的时限
                store.change(project, "jobs", job, lambda j: j.update(deadline=time.time() + limit + 60, building={"since": started, "pid": p.pid},
                                                                      children=watchdog.living(j.get("children", [])) + [p.pid]))
            try:
                code = p.wait(limit)
            except subprocess.TimeoutExpired:
                os.killpg(p.pid, signal.SIGKILL)
                code = p.wait()
                out.write(f"\n超过时限 {limit} 秒，已停掉\n")
        seconds, ok = round(time.time() - started), code == 0
        if job:
            store.change(project, "jobs", job, lambda j: j.update(building=None, waited=j.get("waited", 0) + seconds))
    text = log.read_text(encoding="utf-8", errors="replace")
    failed.unlink(missing_ok=True) if ok else shutil.copy(log, failed)
    # 命令自己往模块里写了 git 不忽略的文件：下次指纹对不上，同样的代码每次都白跑。记下来，报表里提示项目把生成物加进 .gitignore
    dirtied = fingerprint(wt, cfg, name, kind) != fp
    records.add(project, step=kind, module=name, job=job, ok=ok, skipped=False, seconds=seconds, wait_seconds=round(started - queued), dirtied=dirtied)
    if ok and kind == "build":
        store.write_json(_products(wt), {**(store.read_json(_products(wt)) or {}), name: fp})
    elif ok:
        store.write_json(store.state(project) / "build" / f"{name}-{kind}-{fp}.json",
                         {"ok": True, "at": store.now(), "job": job, "seconds": seconds})
    if code == BROKEN:
        raise questions.Stuck(f"模块 {name} 的{LABEL[kind]}命令报告环境坏了，不是代码的问题：\n{text[-1500:]}", scope="global")
    return ok, text, False
