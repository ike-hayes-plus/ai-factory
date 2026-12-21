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
import config
import questions
import records
import store
import watchdog

LABEL = {"build": "构建", "test": "测试", "quick": "快测", "lint": "静态检查"}
TIMED_OUT = "超过时限"
BROKEN = 75     # 模块的命令用这个退出码表示环境坏了（容器没起、端口被占、连不上依赖的服务），不是代码的问题


def _git(wt: Path, *args: str, text: str | None = None) -> str:
    return subprocess.run(["git", "-C", str(wt), *args], input=text, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
                          text=True, check=True).stdout


_SNAPSHOTS: dict[str, dict] = {}     # 工作间 → 各文件的内容哈希；工作间变了自动重算，跑过命令的也作废（forget）


_STEADY: set[str] = set()


@contextlib.contextmanager
def steady(wt: Path):
    """这段时间里工作间只会被这里跑的命令改（命令跑完会 forget）：算过的直接用，不再每次去看 git status。"""
    _STEADY.add(str(wt))
    try:
        yield
    finally:
        _STEADY.discard(str(wt))


def forget(wt: Path) -> None:
    """工作间里的文件可能变了：下次算指纹重新读。"""
    _SNAPSHOTS.pop(str(wt), None)


def _token(wt: Path) -> tuple[tuple, list[str]]:
    """工作间现在的样子：提交位置、没提交的改动清单和它们的大小、修改时间。只用来判断上次算的还能不能接着用，不进指纹。"""
    head = subprocess.run(["git", "-C", str(wt), "rev-parse", "-q", "--verify", "HEAD"], stdout=subprocess.PIPE, text=True).stdout.strip()
    dirty = [e[3:] for e in _git(wt, "status", "--porcelain", "-z", "--untracked-files=all", "--no-renames").split("\0") if len(e) > 3]
    stamp = lambda f: (lambda st: (st.st_size, st.st_mtime_ns))((wt / f).stat()) if (wt / f).is_file() else None
    return (head, tuple((f, stamp(f)) for f in dirty)), dirty


def _snapshot(wt: Path) -> dict:
    """整个工作间一次读完：已提交又没改的文件直接用 git 记着的哈希，只有改过的、新加的才重新算。
    工作间没变的接着用上次算的。"""
    key = str(wt)
    if key in _STEADY and key in _SNAPSHOTS:     # 一次门禁当中：除了跑命令（跑完就 forget），没人动工作间
        return _SNAPSHOTS[key]
    token, dirty_paths = _token(wt)
    if key in _SNAPSHOTS and _SNAPSHOTS[key]["token"] == token:
        return _SNAPSHOTS[key]
    hashes = {}
    for entry in _git(wt, "ls-files", "-s", "-z").split("\0"):
        if entry:
            meta, path = entry.split("\t", 1)
            mode, blob = meta.split()[:2]
            if mode != "160000":        # 子模块不算
                hashes[path] = blob
    dirty = []
    for path in dirty_paths:
        hashes.pop(path, None)
        if (wt / path).is_file():
            dirty.append(path)
    if dirty:
        hashes.update(zip(dirty, _git(wt, "hash-object", "--stdin-paths", text="\n".join(dirty) + "\n").split()))
    _SNAPSHOTS[key] = snap = {"token": token, "files": hashes, "content": {}}
    return snap


def _own(files: dict, path: str) -> list[str]:
    return [f for f in files if not path or f == path or f.startswith(path + "/")]


def content(wt: Path, cfg: dict, name: str) -> str:
    """模块内容的指纹：git 管理的文件和没提交的改动，加上不属于任何模块的非文档文件（config.shared）和它依赖的模块。
    被忽略的生成物不算，不看文件时间。"""
    return _content(_snapshot(wt), cfg, name)


def _content(snap: dict, cfg: dict, name: str) -> str:
    if name not in snap["content"]:
        files, m = snap["files"], cfg["modules"][name]
        if "shared" not in snap:
            snap["shared"] = {f for f in files if config.shared(cfg, f)}
        mine = sorted(set(_own(files, m["path"])) | snap["shared"])
        h = hashlib.sha256("".join(f"{f}\0{files[f]}\n" for f in mine).encode())
        for dep in sorted(m["deps"]):
            h.update(_content(snap, cfg, dep).encode())
        snap["content"][name] = h.hexdigest()
    return snap["content"][name]


def execute(project: Path, job: str, command: str, cwd: Path, env: dict, limit: int, log: Path, *, heavy: bool = False) -> tuple[int, int, bool]:
    """在自己的进程组里跑一条项目命令，输出写进 log。返回 (退出码, 用了几秒, 是不是超时停掉的)。
    跑的期间作业没有别的动静：告诉看门狗最晚什么时候该有，进程记进作业的子进程；这段时间不算进会话的时限。
    超时连它起的进程一起停掉。"""
    started = time.time()
    with open(log, "w") as out:
        p = subprocess.Popen(["bash", "-c", command], cwd=cwd, env=env, stdout=out, stderr=subprocess.STDOUT,
                             start_new_session=True, preexec_fn=(lambda: os.nice(10)) if heavy else None)
        if job:
            store.change(project, "jobs", job, lambda j: j.update(
                deadline=time.time() + limit + 60, building={"since": started, "pid": p.pid},
                children=watchdog.living(j.get("children", [])) + [p.pid]))
        timed_out = False
        try:
            code = p.wait(limit)
        except subprocess.TimeoutExpired:
            code, timed_out = None, True
            out.write(f"\n{TIMED_OUT} {limit} 秒，已停掉\n")
        finally:        # 超时，或调用它的进程被停掉（会话超时时自测收到 SIGTERM）：连它起的进程一起停，不留没人管的构建
            if p.poll() is None or timed_out:
                try:
                    os.killpg(p.pid, signal.SIGKILL)
                except OSError:
                    pass
                p.wait()
        code = p.returncode if code is None else code
    seconds = round(time.time() - started)
    if job:
        store.change(project, "jobs", job, lambda j: j.update(building=None, waited=j.get("waited", 0) + seconds))
    return code, seconds, timed_out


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
        return True, "", True, False
    queued, limit = time.time(), cfg["modules"][name]["limit"] or records.limit(project, kind, name)
    log = store.state(project) / "logs" / f"{kind}-{name}-{job or 'manual'}.log"
    listing, failed = log.with_suffix(".changed"), log.with_suffix(".failed")
    store.write_text(listing, "".join(f"{f}\n" for f in sorted(changed)))
    # 只有快测拿改动清单：整套测试（test）要跑全，它的通过记录是每日兜底跳过的依据，按改动挑着跑的话兜底就失效了
    env = {**os.environ, "FACTORY_FINGERPRINT": fp, "FACTORY_WORKTREE": wt.name,
           **({"FACTORY_CHANGED": str(listing)} if kind == "quick" else {}),
           **({"FACTORY_LAST_FAILURE": str(failed)} if failed.is_file() else {})}
    if kind == "build":     # 构建到一半没过，产物可能半新半旧：先作废记录，成功了再记
        store.write_json(_products(wt), {k: v for k, v in (store.read_json(_products(wt)) or {}).items() if k != name})
    with channels.build(project, job, heavy) if kind != "lint" else contextlib.nullcontext() as lane:     # 静态检查不构建，不排队
        env["FACTORY_LANE"] = str(lane or 0)        # 同时跑的构建各自一个号：测试拿它错开端口和库名
        started = time.time()
        code, seconds, timed_out = execute(project, job, cfg["modules"][name][kind], wt / cfg["modules"][name]["path"], env, limit, log, heavy=heavy)
        forget(wt)
    ok = code == 0
    text = log.read_text(encoding="utf-8", errors="replace")
    failed.unlink(missing_ok=True) if ok else shutil.copy(log, failed)
    # 命令自己往模块里写了 git 不忽略的文件：下次指纹对不上，同样的代码每次都白跑。记下来，报表里提示项目把生成物加进 .gitignore
    dirtied = fingerprint(wt, cfg, name, kind) != fp
    records.add(project, step=kind, module=name, job=job, ok=ok, skipped=False, seconds=seconds, wait_seconds=round(started - queued),
                dirtied=dirtied, timed_out=timed_out)
    if ok and kind == "build":
        store.write_json(_products(wt), {**(store.read_json(_products(wt)) or {}), name: fp})
    elif ok:
        store.write_json(store.state(project) / "build" / f"{name}-{kind}-{fp}.json",
                         {"ok": True, "at": store.now(), "job": job, "seconds": seconds})
    if code in (BROKEN, 126, 127):      # 126、127 是命令找不到、不能执行：多半是服务的环境里缺东西，改代码没用
        raise questions.Stuck(f"模块 {name} 的{LABEL[kind]}命令报告环境坏了，不是代码的问题：\n{text[-1500:]}", scope="global")
    return ok, text, False, timed_out
