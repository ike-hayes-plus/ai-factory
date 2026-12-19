"""构建索引：按内容指纹决定跳过还是重跑（规格 5.3）。测试结果各条线共用；构建产物只认本工作间的。"""
import hashlib
import os
import signal
import subprocess
import time
from pathlib import Path

import channels
import records
import store
import watchdog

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


def _passed(project: Path, wt: Path, name: str, kind: str, fp: str) -> bool:
    if kind == "build":
        return (store.read_json(_products(wt)) or {}).get(name) == fp
    return bool((store.read_json(store.state(project) / "build" / f"{name}-{kind}-{fp}.json") or {}).get("ok"))


def run(project: Path, wt: Path, cfg: dict, name: str, kind: str, job: str = "") -> tuple[bool, str, bool]:
    """跑一个模块的构建（kind=build）或测试（kind=test）。返回 (通过, 输出, 是不是跳过的)。"""
    fp = fingerprint(wt, cfg, name, kind)
    if _passed(project, wt, name, kind, fp):
        records.add(project, step=kind, module=name, job=job, ok=True, skipped=True, seconds=0, wait_seconds=0)
        return True, "", True
    queued, limit = time.time(), records.limit(project, kind)
    with channels.build(project, job):
        started = time.time()
        log = store.state(project) / "logs" / f"{kind}-{name}-{job or 'manual'}.log"
        log.parent.mkdir(parents=True, exist_ok=True)
        with open(log, "w") as out:
            p = subprocess.Popen(["bash", "-c", cfg["modules"][name][kind]], cwd=wt / cfg["modules"][name]["path"],
                                 stdout=out, stderr=subprocess.STDOUT, start_new_session=True)
            if job:     # 构建期间没有别的动静：告诉看门狗最晚什么时候该有
                store.change(project, "jobs", job, lambda j: j.update(deadline=time.time() + limit + 60, children=watchdog.living(j.get("children", [])) + [p.pid]))
            try:
                ok = p.wait(limit) == 0
            except subprocess.TimeoutExpired:
                os.killpg(p.pid, signal.SIGKILL)
                p.wait()
                ok = False
                out.write(f"\n超过时限 {limit} 秒，已停掉\n")
        seconds = round(time.time() - started)
    text = log.read_text(encoding="utf-8", errors="replace")
    records.add(project, step=kind, module=name, job=job, ok=ok, skipped=False, seconds=seconds, wait_seconds=round(started - queued))
    if ok and kind == "build":
        store.write_json(_products(wt), {**(store.read_json(_products(wt)) or {}), name: fp})
    elif ok:
        store.write_json(store.state(project) / "build" / f"{name}-{kind}-{fp}.json",
                         {"ok": True, "at": store.now(), "job": job, "seconds": seconds})
    return ok, text, False
