"""构建索引：按内容指纹决定跳过还是重跑（规格 5.3）。测试结果各条线共用；构建产物只认本工作间的。"""
import contextlib
import hashlib
import os
import re
import shlex
import shutil
import signal
import subprocess
import time
from pathlib import Path
from xml.etree import ElementTree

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


def _groups(files, cfg: dict) -> tuple[dict[str, list[str]], set[str]]:
    """一次把全部文件分到模块里：每个模块的文件、不属于模块的非文档文件（config.shared）。
    归这个模块的文件：嵌套的子模块的不算（子模块改了父模块不用重来）；工厂写的需求和设计文档（factory/）不算；
    整个仓库是一个模块（path 为空）时，根目录的说明文档、许可证也不算。模块里的 .txt、图片这类可能是测试资源，照算。"""
    mine: dict[str, list[str]] = {n: [] for n in cfg["modules"]}
    shared = set()
    for f in files:
        n = config.owner(cfg, f)
        if n is None:
            for m in config.users(cfg, f):
                mine[m].append(f)
            if config.shared(cfg, f, owned=False):
                shared.add(f)
        elif not f.startswith("factory/") and (cfg["modules"][n]["path"] or "/" in f
                                               or not (f.lower().endswith(config.DOCS) or f.upper().startswith("LICENSE"))):
            mine[n].append(f)
    return mine, shared


def _own(files, cfg: dict, name: str) -> list[str]:
    return _groups(files, cfg)[0][name]


def content(wt: Path, cfg: dict, name: str) -> str:
    """模块内容的指纹：git 管理的文件和没提交的改动，加上不属于任何模块的非文档文件（config.shared）和它依赖的模块。
    被忽略的生成物不算，不看文件时间。"""
    return _content(_snapshot(wt), cfg, name)


def _content(snap: dict, cfg: dict, name: str) -> str:
    if name not in snap["content"]:
        files, m = snap["files"], cfg["modules"][name]
        if "groups" not in snap:
            snap["groups"] = _groups(files, cfg)
        mine = sorted(set(snap["groups"][0][name]) | snap["groups"][1])
        h = hashlib.sha256("".join(f"{f}\0{files[f]}\n" for f in mine).encode())
        for dep in sorted(m["deps"]):
            h.update(_content(snap, cfg, dep).encode())
        snap["content"][name] = h.hexdigest()
    return snap["content"][name]


FACTORY = Path(__file__).resolve().parent.parent
SANDBOX = shutil.which("sandbox-exec")      # macOS 自带；别的系统上没有，命令不隔离（规格 5.6）
# 主目录下不许读的：凭据、登录信息、浏览器数据。~/.m2/settings.xml、~/.npmrc、~/.docker 构建要用，不在里面（规格 5 节写着剩下的口子）
SECRETS = (".ssh", ".aws", ".gnupg", ".azure", ".kube", ".config/gh", ".config/gcloud", ".claude", ".netrc", ".git-credentials",
           "Library/Keychains", "Library/Cookies", "Library/Application Support/Google/Chrome", "Library/Application Support/Firefox",
           "Library/Safari")
UNSANDBOXABLE = 71      # sandbox-exec 套不上（已经在别的沙箱里）时的退出码


def jail(project: Path, own: Path, readable=()) -> list[str]:
    """项目命令（构建、测试、范围命令、合入后命令）放进沙箱跑的前缀。命令跑的是开发写的代码，不能比开发会话的权限大：
    工厂的状态目录（验收场景、别的会话的日志）和工厂自己的代码不许碰，项目主目录和别的工作间不许写，主目录下的凭据不许读；
    own 是它自己的工作间（都在状态目录里），连同它的 git 目录随便读写；readable 是工厂交给它读的文件。
    依赖仓库要联网、~/.m2 这类缓存要写，网络和其余位置不限。"""
    if not SANDBOX:     # 这台机器没有沙箱：用户在这台机器上明说同意了才不隔离跑（factory unsandboxed on），不悄悄降级
        if (store.HOME / "unsandboxed").is_file():
            return []
        raise questions.Stuck("这台机器上没有 sandbox-exec，项目命令（开发写的代码）没法隔离：不隔离的话，测试能读到验收场景和主目录下的凭据。"
                              "确认要不隔离跑，运行 factory unsandboxed on", scope="global")
    real = lambda p: os.path.realpath(str(p))
    state, own = real(store.state(project)), real(own)
    params = {"P": real(project), "S": state, "F": real(FACTORY), "O": own}
    params["H"] = real(store.HOME)      # 全机的排队记录、线数、花费上限：伪造一条排队记录就能让全机构建一直等着
    rules = ['(deny file-write* (subpath (param "P")))', '(deny file-read* file-write* (subpath (param "S")))',
             '(deny file-write* (subpath (param "F")))', '(deny file-write* (subpath (param "H")))']
    for i, other in enumerate(store.read_json(store.HOME / "projects.json") or []):      # 别的已登记项目：不许写，状态目录不许读
        params[f"Q{i}"], params[f"T{i}"] = real(other), real(Path(other) / ".factory")
        rules += [f'(deny file-write* (subpath (param "Q{i}")))', f'(deny file-read* file-write* (subpath (param "T{i}")))']
    for i, name in enumerate(SECRETS):
        params[f"K{i}"] = real(Path.home() / name)
        rules.append(f'(deny file-read* file-write* (subpath (param "K{i}")))')
    # 自己的工作间，和它在项目 .git 里的 git 目录（命令里跑 git 要写它）
    params["G"] = real(_git(Path(own), "rev-parse", "--path-format=absolute", "--git-dir").strip())
    rules += ['(allow file-read* file-write* (subpath (param "O")))', '(allow file-read* file-write* (subpath (param "G")))',
              '(allow file-read-metadata)']     # 看得到路径在不在（git 找工作间要逐级看上面的目录），看不到内容
    # 工作间指向 git 目录的文件和 git 目录里的指向、配置不许改：改了，引擎在沙箱外跑 git 时会照伪造的配置执行命令
    for i, f in enumerate([Path(own) / ".git"] + [Path(params["G"]) / n for n in ("commondir", "gitdir", "config", "config.worktree")]):
        params[f"L{i}"] = str(f)
        rules.append(f'(deny file-write* (literal (param "L{i}")))')
    # 钥匙串服务：文件拦住了，命令（security find-generic-password）还能经服务取出登录凭据
    rules.append('(deny mach-lookup (global-name "com.apple.SecurityServer") (global-name "com.apple.securityd.xpc"))')
    for i, f in enumerate(readable):
        params[f"R{i}"] = real(f)
        rules.append(f'(allow file-read* (literal (param "R{i}")))')
    profile = "(version 1)\n(allow default)\n" + "\n".join(rules)
    return [SANDBOX, "-p", profile, *(x for k, v in params.items() for x in ("-D", f"{k}={v}"))]


def execute(project: Path, job: str, command: str, cwd: Path, env: dict, limit: int, log: Path, *, own: Path,
            heavy: bool = False) -> tuple[int, int, bool]:
    """在自己的进程组里、套着沙箱（jail，own 是它能写的目录）跑一条项目命令，输出写进 log。返回 (退出码, 用了几秒, 是不是超时停掉的)。
    跑的期间作业没有别的动静：告诉看门狗最晚什么时候该有，进程记进作业的子进程；这段时间不算进会话的时限。
    超时连它起的进程一起停掉。沙箱套不上的抛出 Stuck：不能悄悄不隔离就跑。"""
    started = time.time()
    readable = [env[k] for k in ("FACTORY_CHANGED", "FACTORY_LAST_FAILURE") if env.get(k)]
    prefix = jail(project, own, readable)
    try:        # 项目配的环境（env）和每条命令前先跑的（setup，比如 eval "$(mise env)"）：后台服务拿不到终端里激活的环境
        cfg = config.committed(project)
        env, command = {**env, **cfg["env"]}, f"{cfg['setup']}\n{command}" if cfg["setup"] else command
    except (OSError, ValueError):
        pass
    log.parent.mkdir(parents=True, exist_ok=True)
    with open(log, "w") as out:
        p = subprocess.Popen([*prefix, "bash", "-c", command], cwd=cwd, env=env, stdout=out, stderr=subprocess.STDOUT,
                             start_new_session=True, preexec_fn=(lambda: os.nice(10)) if heavy else None)
        if job:
            store.change(project, "jobs", job, lambda j: j.update(
                deadline=time.time() + limit + 60, building={"since": started, "pid": p.pid, "session": env.get("FACTORY_SESSION", "")},
                children=watchdog.living(j.get("children", [])) + [p.pid]))
        timed_out = False
        try:
            code = p.wait(limit)
        except subprocess.TimeoutExpired:
            code, timed_out = None, True
            out.write(f"\n{TIMED_OUT} {limit} 秒，已停掉\n")
        finally:        # 超时、调用它的进程被停掉（会话超时时自测收到 SIGTERM），或命令自己结束了但留下后台进程（起的服务）：
            try:            # 整个进程组一起停，不留没人管的进程
                os.killpg(p.pid, signal.SIGKILL)
            except OSError:
                pass
            p.wait()
        code = p.returncode if code is None else code
    seconds = round(time.time() - started)
    if job:
        store.change(project, "jobs", job, lambda j: j.update(building=None, waited=j.get("waited", 0) + seconds))
    if prefix and code == UNSANDBOXABLE and "sandbox_apply" in log.read_text(encoding="utf-8", errors="replace")[:2000]:
        raise questions.Stuck("项目命令套不上沙箱（工厂是不是跑在别的沙箱里？），不能不隔离就跑开发写的代码：换个不在沙箱里的终端装服务", scope="global")
    return code, seconds, timed_out


RUNTIME_SECONDS = 60
_RUNTIMES: dict[str, str] = {}      # 运行环境命令 → 它的输出；一个进程里只问一次


def _missing(command: str, cwd: Path, env: dict) -> bool:
    """命令本身（第一个词）找不到或不能执行：多半是服务的环境里缺东西，改代码没用。
    命令找得到、是它里面调的东西找不到的（开发写的脚本调错了命令），退出码一样是 126、127，那是代码的问题。"""
    try:
        words = [w for w in shlex.split(command) if "=" not in w.split("/")[0]]
    except ValueError:
        return False
    if not words:
        return False
    first = words[0]
    if "/" in first:
        target = Path(first) if first.startswith("/") else cwd / first
        return not (target.is_file() and os.access(target, os.X_OK))
    return shutil.which(first, path=env.get("PATH")) is None and first not in BUILTINS


BUILTINS = {"cd", "exec", "eval", "source", ".", "test", "[", "true", "false", "exit", "export", "set", "command"}


def _uses(cfg: dict, wt: Path, name: str) -> str:
    """这个模块用的别的项目的构件（[[uses]]）：配了 version 命令的用它的输出（所用构件的版本或哈希），没配的用那个项目上次装出构件的记号。
    那边换了构件，这边以前的通过不再沿用。"""
    if not cfg.get("uses"):
        return ""
    project = _project(wt)
    out = []
    for u in config.used(project, cfg):
        if name in u["modules"]:
            out.append(f"{u['name']}={_probe(u['version'], wt, project, u['stamp']) if u['version'] else u['stamp']}")
    return "\n".join(out)


_PROJECTS: dict[str, Path] = {}


def _project(wt: Path) -> Path:
    """工作间属于哪个项目（它的 git 公共目录的上一级）。"""
    if str(wt) not in _PROJECTS:
        _PROJECTS[str(wt)] = _find_project(wt)
    return _PROJECTS[str(wt)]


def _find_project(wt: Path) -> Path:
    common = subprocess.run(["git", "-C", str(wt), "rev-parse", "--path-format=absolute", "--git-common-dir"],
                            stdout=subprocess.PIPE, text=True).stdout.strip()
    return Path(common).parent if common else wt


def _probe(command: str, wt: Path, project: Path, extra: str = "") -> str:
    """在工作间里、沙箱里跑一条只输出版本的命令。同一个工作间、同一个提交（和 extra）只问一次。"""
    head = subprocess.run(["git", "-C", str(wt), "rev-parse", "-q", "--verify", "HEAD"], stdout=subprocess.PIPE, text=True).stdout.strip()
    key = f"{command}\0{wt}\0{head}\0{extra}"
    if key not in _RUNTIMES:
        try:
            done = subprocess.run([*jail(project, wt), "bash", "-c", command], cwd=wt, text=True, stdout=subprocess.PIPE,
                                  stderr=subprocess.STDOUT, timeout=RUNTIME_SECONDS, errors="replace")
            _RUNTIMES[key] = f"{done.returncode}\n{done.stdout}"
        except subprocess.TimeoutExpired:
            _RUNTIMES[key] = "超时"
    return _RUNTIMES[key]


def runtime(cfg: dict, wt: Path) -> str:
    """项目配的运行环境命令（runtime，比如 java -version; node -v）的输出。换了 JDK、Node 的，以前的通过记录不能再沿用。
    在工作间里跑：mise、asdf、.nvmrc、rust-toolchain.toml 这类按目录选版本的，读的是工作间里的配置。
    那些配置开发改得到（有的能带钩子执行命令），所以一样套沙箱。同一个工作间、同一个提交只问一次。"""
    command = cfg.get("runtime") or ""
    return _probe(command, wt, _project(wt)) if command else ""


def fingerprint(wt: Path, cfg: dict, name: str, kind: str, changed=()) -> str:
    """模块内容、这条命令和运行环境；快测按改动挑着跑，要验的改动也算进去：同样的内容换了一批改动要验，不能拿上一批的结果跳过。"""
    picked = "".join(f"{f}\n" for f in sorted(changed)) if kind == "quick" else ""
    together = cfg.get("together", {}).get(kind, "")
    return hashlib.sha256(f"{content(wt, cfg, name)}\n{cfg['modules'][name][kind]}\n{together}\n{picked}\n{runtime(cfg, wt)}\n{_uses(cfg, wt, name)}"
                          .encode()).hexdigest()[:32]


def _products(wt: Path) -> Path:
    """本工作间里已经构建出来的产物对应哪个指纹；放在工作间自己的 git 目录里，工作间没了它也没了。"""
    return Path(_git(wt, "rev-parse", "--path-format=absolute", "--git-dir").strip()) / "factory-built.json"


UPSTREAM = "~upstream"      # 只为下游构建的产物（项目可能跳过了检查插件）：要验它自己时得重新构建


def _passed(project: Path, wt: Path, cfg: dict, name: str, kind: str, changed, upstream: bool = False) -> bool:
    if kind == "build":
        fp, built = fingerprint(wt, cfg, name, kind), (store.read_json(_products(wt)) or {}).get(name)
        return built == fp or upstream and built == fp + UPSTREAM
    done = lambda k: bool((store.read_json(store.state(project) / "build" / f"{name}-{k}-{fingerprint(wt, cfg, name, k, changed)}.json") or {}).get("ok"))
    return done(kind) or kind == "quick" and done("test")       # 整套测试过了的内容，快测不用再跑


def _cases(folder: Path, pattern: str, since: float) -> dict[str, str]:
    """这次跑出来的测试报告（JUnit XML，各语言的测试工具都能出）里的用例：用例 → passed、skipped、failed。只看这次写的报告文件。"""
    out: dict[str, str] = {}
    for f in sorted(folder.glob(pattern)) if pattern else []:
        try:
            if f.stat().st_mtime < since - 1:
                continue
            for case in ElementTree.parse(f).getroot().iter("testcase"):
                kids = {c.tag for c in case}
                key = f"{case.get('classname') or case.get('file') or f.stem}#{case.get('name')}"
                out[key] = "skipped" if "skipped" in kids else "failed" if kids & {"failure", "error"} else "passed"
        except (OSError, ElementTree.ParseError):
            continue
    return out


def _baseline(project: Path, name: str) -> Path:
    return store.state(project) / "build" / "cases" / f"{name}.json"


def _lost(project: Path, name: str, cases: dict[str, str], allow) -> list[str]:
    """主分支上通过的已有用例，这次跑了它所在的类、它自己却没跑或被跳过的：多半是为了过门禁删了或跳过了测试。
    只比这次跑到的类（快测只挑一部分）；工单写明要改的旧测试（allow，测试文件路径）所在的类放行。
    已有的以每日检查在主分支上跑整套测试的报告为准。"""
    known = store.read_json(_baseline(project, name)) or {}
    ran = {c.split("#")[0] for c in cases}
    free = {Path(a).stem for a in allow}
    return sorted(c for c, st in known.items() if st == "passed" and c.split("#")[0] in ran and cases.get(c) not in ("passed", "failed")
                  and not set(re.split(r"[./\\]", c.split("#")[0])) & free)


def _lost_text(lost: list[str]) -> str:
    return ("这些原来通过的测试用例这次没跑或被跳过了（删了、改名了、加了跳过标记）：\n" + "\n".join(f"- {c}" for c in lost[:30])
            + "\n工单没写明这些旧测试要变：不许为了过门禁削弱已有的测试，恢复它们，改代码让它们通过")


def _seen(cfg: dict, name: str, kind: str, changed) -> set[str]:
    """快测只拿这个模块看得到的改动（它自己的、上游的、不属于模块的）：别的模块的改动不该让它重跑。"""
    if kind != "quick":
        return set(changed)
    seen = {name} | config.upstream(cfg, {name})
    return {f for f in changed if config.users(cfg, f) & seen or config.shared(cfg, f)}


def _skip(project: Path, wt: Path, cfg: dict, name: str, kind: str, job: str, changed, allow, upstream: bool):
    """内容没变、上次通过的：返回跳过的结果；不能跳过的返回 None。"""
    if not _passed(project, wt, cfg, name, kind, changed, upstream):
        return None
    fp = fingerprint(wt, cfg, name, kind, changed)
    stored = (store.read_json(store.state(project) / "build" / f"{name}-{kind}-{fp}.json") or {}).get("cases") or {}
    if lost := (_lost(project, name, stored, allow) if stored else []):      # 同样的内容上次过了，可这回的工单没写明要改这些测试：照样拦
        return False, _lost_text(lost), True, False
    records.add(project, step=kind, module=name, job=job, ok=True, skipped=True, seconds=0, wait_seconds=0)
    return True, "", True, False


def _settle(project: Path, wt: Path, cfg: dict, name: str, kind: str, job: str, changed, allow, baseline: bool, upstream: bool,
            ok: bool, text: str, started: float, fp: str, seconds: int, wait: int, timed_out: bool, retry: bool, together: bool = False):
    """一个模块跑完以后：比测试用例、记账、记通过。返回 (通过, 输出)。"""
    cases = _cases(wt / cfg["modules"][name]["path"], cfg["modules"][name]["reports"], started) if kind in ("test", "quick") else {}
    if baseline and kind == "test" and cases:
        store.write_json(_baseline(project, name), cases)
    if ok and cases and (lost := _lost(project, name, cases, allow)):
        ok, text = False, text + "\n\n" + _lost_text(lost)
    # 命令自己往模块里写了 git 不忽略的文件：下次指纹对不上，同样的代码每次都白跑。记下来，报表里提示项目把生成物加进 .gitignore
    dirtied = fingerprint(wt, cfg, name, kind, changed) != fp
    records.add(project, step=kind, module=name, job=job, ok=ok, skipped=False, seconds=seconds, wait_seconds=wait,
                dirtied=dirtied, timed_out=timed_out, fingerprint=fp, retry=retry, **({"together": True} if together else {}))
    if ok and kind == "build":
        store.write_json(_products(wt), {**(store.read_json(_products(wt)) or {}), name: fp + (UPSTREAM if upstream else "")})
    elif ok:
        store.write_json(store.state(project) / "build" / f"{name}-{kind}-{fp}.json",
                         {"ok": True, "at": store.now(), "job": job, "seconds": seconds, **({"cases": cases} if cases else {})})
    return ok, text


FAILED_LINE = re.compile(r"^FACTORY-FAILED (\S+)\s*$", re.M)


def run_many(project: Path, wt: Path, cfg: dict, names: list[str], kind: str, job: str = "", *, heavy: bool = False, changed=(),
             allow=(), baseline: bool = False, upstream=frozenset()) -> dict[str, tuple[bool, str, bool, bool]]:
    """几个模块的同一步合成一次调用（项目配的 together 命令：mvn -pl、gradle、pnpm --filter、cargo -p、go test 这类），
    省掉每个模块各起一次工具的开销。命令在工作间根目录跑，模块在 FACTORY_MODULES（按依赖排好）、目录在 FACTORY_PATHS，
    只为下游构建的在 FACTORY_UPSTREAM。返回能定下来的模块的结果，没在里面的由调用方逐个跑：
    全过的都算过；没过的，命令在输出里用 FACTORY-FAILED <模块> 说是哪几个，那几个算没过，别的这回不算数（输出是开发写的代码打的，
    “过了”不能听它说）；说不出是哪个、超时的，全部逐个重跑。"""
    results, todo = {}, []
    for n in names:
        seen = _seen(cfg, n, kind, changed)
        if (hit := _skip(project, wt, cfg, n, kind, job, seen, allow, n in upstream)) is not None:
            results[n] = hit
        else:
            todo.append(n)
    if len(todo) < 2:
        return results
    picked = {n: _seen(cfg, n, kind, changed) for n in todo}
    fps = {n: fingerprint(wt, cfg, n, kind, picked[n]) for n in todo}
    queued = time.time()
    limit = sum(cfg["modules"][n]["limit"] or records.limit(project, kind, n) for n in todo)
    log = store.state(project) / "logs" / f"{kind}-together-{job or 'manual'}.log"
    listing = log.with_suffix(".changed")
    store.write_text(listing, "".join(f"{f}\n" for f in sorted(set().union(*picked.values()))))
    env = {**os.environ, "FACTORY_MODULES": " ".join(todo), "FACTORY_PATHS": " ".join(cfg["modules"][n]["path"] or "." for n in todo),
           "FACTORY_UPSTREAM": " ".join(n for n in todo if n in upstream), "FACTORY_WORKTREE": wt.name, "FACTORY_ROOT": str(wt),
           "FACTORY_CPUS": str(max(1, (os.cpu_count() or 1) // channels.BUILD_LANES)),
           **({"FACTORY_CHANGED": str(listing)} if kind == "quick" else {})}
    if kind == "build":
        store.write_json(_products(wt), {k: v for k, v in (store.read_json(_products(wt)) or {}).items() if k not in todo})
    with channels.build(project, job, heavy) as lane:
        env["FACTORY_LANE"] = str(channels.BUILD_LANES if lane is None else lane)
        started = time.time()
        code, seconds, timed_out = execute(project, job, cfg["together"][kind], wt, env, limit, log, own=wt, heavy=heavy)
        forget(wt)
    text = log.read_text(encoding="utf-8", errors="replace")
    if code == BROKEN or code in (126, 127) and _missing(cfg["together"][kind], wt, env):
        raise questions.Stuck(f"几个模块一起跑的{LABEL[kind]}命令报告环境坏了，不是代码的问题：\n{text[-1500:]}", scope="global")
    failed = set(FAILED_LINE.findall(text)) & set(todo) if code != 0 and not timed_out else set()
    share, wait = round(seconds / len(todo)), round(started - queued)
    if code == 0 and not timed_out:
        for n in todo:
            results[n] = (*_settle(project, wt, cfg, n, kind, job, picked[n], allow, baseline, n in upstream, True, text, started, fps[n],
                                   share, wait, False, False, together=True), False, False)
    for n in failed:
        results[n] = (*_settle(project, wt, cfg, n, kind, job, picked[n], allow, baseline, n in upstream, False, text, started, fps[n],
                               share, wait, False, False, together=True), False, False)
    return results


def run(project: Path, wt: Path, cfg: dict, name: str, kind: str, job: str = "", *, heavy: bool = False, changed=(),
        retry: bool = False, allow=(), baseline: bool = False, upstream: bool = False) -> tuple[bool, str, bool, bool]:
    """跑一个模块的构建（build）、整套测试（test）、工单用的快测（quick）或静态检查（lint）。返回 (通过, 输出, 是不是跳过的, 是不是超时停掉的)。
    FACTORY_FINGERPRINT 是这个模块连同上游内容和这条命令的指纹：别的工作间构建过同样内容的，构建命令可以按它取回产物，不用重编。
    heavy 是整批的：只用一部分构建通道、降低优先级，给工单的让路。changed 是这次要验的改动，命令从 FACTORY_CHANGED 指的文件里读得到；
    同一个作业上次没过的输出在 FACTORY_LAST_FAILURE 指的文件里。retry 是有意原样再跑（超时、不稳定），报表不算白跑。命令报告环境坏了的抛出 Stuck：让谁改代码都没用，全部停下等用户处理。
    模块配了测试报告（reports）的，测试跑完比用例：原来通过的用例少了或被跳过，算没过（allow 是工单写明要改的旧测试）；
    baseline 是每日检查在主分支上跑的，整套测试的用例记成以后比的依据。"""
    changed = _seen(cfg, name, kind, changed)
    if (hit := _skip(project, wt, cfg, name, kind, job, changed, allow, upstream)) is not None:
        return hit
    fp = fingerprint(wt, cfg, name, kind, changed)
    queued, limit = time.time(), cfg["modules"][name]["limit"] or records.limit(project, kind, name)
    log = store.state(project) / "logs" / f"{kind}-{name}-{job or 'manual'}.log"
    listing, failed = log.with_suffix(".changed"), log.with_suffix(".failed")
    store.write_text(listing, "".join(f"{f}\n" for f in sorted(changed)))
    # 只有快测拿改动清单：整套测试（test）要跑全，它的通过记录是每日兜底跳过的依据，按改动挑着跑的话兜底就失效了
    env = {**os.environ, "FACTORY_FINGERPRINT": fp, "FACTORY_WORKTREE": wt.name, "FACTORY_MODULE": name, "FACTORY_ROOT": str(wt),
           "FACTORY_CPUS": str(max(1, (os.cpu_count() or 1) // channels.BUILD_LANES)), "FACTORY_ROLE": "upstream" if upstream else "verify",
           **({"FACTORY_CHANGED": str(listing)} if kind == "quick" else {}),
           **({"FACTORY_LAST_FAILURE": str(failed)} if failed.is_file() else {})}
    if kind == "build":     # 构建到一半没过，产物可能半新半旧：先作废记录，成功了再记
        store.write_json(_products(wt), {k: v for k, v in (store.read_json(_products(wt)) or {}).items() if k != name})
    light = kind == "lint" and not cfg["modules"][name]["heavy_lint"]     # 静态检查不构建，不排队；要类型信息、和构建一样重的（tsc 这类）照样排
    with channels.reading(project, job) if light else channels.build(project, job, heavy) as lane:
        env["FACTORY_LANE"] = str(channels.BUILD_LANES if lane is None else lane)       # 同时跑的构建各自一个号，测试拿它错开端口和库名；不排队的静态检查另一个号
        started = time.time()
        code, seconds, timed_out = execute(project, job, cfg["modules"][name][kind], wt / cfg["modules"][name]["path"], env, limit, log,
                                           own=wt, heavy=heavy)
        forget(wt)
    text = log.read_text(encoding="utf-8", errors="replace")
    ok, text = _settle(project, wt, cfg, name, kind, job, changed, allow, baseline, upstream, code == 0, text, started, fp,
                       seconds, round(started - queued), timed_out, retry)
    failed.unlink(missing_ok=True) if ok else shutil.copy(log, failed)
    if code == BROKEN or code in (126, 127) and _missing(cfg["modules"][name][kind], wt / cfg["modules"][name]["path"], env):
        raise questions.Stuck(f"模块 {name} 的{LABEL[kind]}命令报告环境坏了，不是代码的问题：\n{text[-1500:]}", scope="global")
    return ok, text, False, timed_out
