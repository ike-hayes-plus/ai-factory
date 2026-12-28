"""构建索引：按内容指纹决定跳过还是重跑（规格 5.3）。测试结果各条线共用；构建产物只认本工作间的。"""
import contextlib
import hashlib
import os
import re
import shlex
import shutil
import signal
import subprocess
import threading
import time
from pathlib import Path
from xml.etree import ElementTree

import channels
import config
import questions
import records
import store
import watchdog

LABEL = {"build": "构建", "test": "测试", "quick": "快测", "full": "合入前完整检查", "lint": "静态检查"}
PICKED = ("quick", "full")      # 拿得到改动清单、按改动挑着跑的两步：通过记录算上清单
ASK_SECONDS = 60      # container_if 命令最长跑多久
TIMED_OUT = "超过时限"
KILLED = (-9, -15, 137, 143)      # 命令是被系统结束的（内存不够、被别的程序停掉），不是它自己报没过
UNTRIED = "没挑到相关的测试，一个用例都没跑：只说明编译得过，不算测过"      # 快测过了、可报告里没有用例的，结果里带着这句
BROKEN = 75     # 模块的命令用这个退出码表示环境坏了（容器没起、端口被占、连不上依赖的服务），不是代码的问题


class Moved(BaseException):
    """排队的时候主分支动了：现在跑的话，比的是旧的。"""


_here = threading.local()


@contextlib.contextmanager
def latest(moved):
    """这段时间里本线程的检查，每次排到通道先问 moved(这几个模块)：动了的抛出 Moved，换成最新的重来。
    测试跑起来以后不再问：跑完的结果不扔。"""
    _here.moved = moved
    try:
        yield
    finally:
        _here.moved = None


def _turn(names: list[str], step: str) -> None:
    """排到通道了，马上要跑这几个模块的这一步。"""
    moved = getattr(_here, "moved", None)
    if moved and moved(names):
        raise Moved
    if step not in ("build", "lint"):
        _here.moved = None


def _git(wt: Path, *args: str, text: str | None = None) -> str:
    return subprocess.run([*config.GIT, "-C", str(wt), *args], input=text, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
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
    head = subprocess.run([*config.GIT, "-C", str(wt), "rev-parse", "-q", "--verify", "HEAD"], stdout=subprocess.PIPE, text=True).stdout.strip()
    dirty = [e[3:] for e in _git(wt, "status", "--porcelain", "-z", "--untracked-files=all", "--no-renames").split("\0") if len(e) > 3]
    stamp = lambda f: (lambda st: (st.st_size, st.st_mtime_ns, st.st_mode))((wt / f).stat()) if (wt / f).is_file() else _submodule(wt / f)
    return (head, tuple((f, stamp(f)) for f in dirty)), dirty


def _submodule(folder: Path) -> str:
    """子模块现在停在哪个提交、里面有没有没提交的改动；不是子模块的是空串。"""
    if not (folder / ".git").exists():
        return ""
    head, dirty = _git(folder, "rev-parse", "HEAD").strip(), _git(folder, "diff", "HEAD")
    return head + (hashlib.sha256(dirty.encode()).hexdigest() if dirty else "")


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
            hashes[path] = blob + ("x" if mode == "100755" else "")        # 能不能执行也算内容；子模块是它停在的提交
    dirty = []
    for path in dirty_paths:
        hashes.pop(path, None)
        if (wt / path).is_file():
            dirty.append(path)
        elif at := _submodule(wt / path):
            hashes[path] = at
    if dirty:
        blobs = _git(wt, "hash-object", "--stdin-paths", text="\n".join(dirty) + "\n").split()
        hashes.update({f: b + ("x" if os.access(wt / f, os.X_OK) else "") for f, b in zip(dirty, blobs)})
    _SNAPSHOTS[key] = snap = {"token": token, "files": hashes, "content": {}}
    return snap


def _groups(files, cfg: dict) -> tuple[dict[str, list[str]], set[str]]:
    """一次把全部文件分到模块里：每个模块的文件、不属于模块的非文档文件（config.shared）。
    归这个模块的文件：嵌套的子模块的不算（子模块改了父模块不用重来）；工厂写的需求和设计文档（config.PAPERS）不算；
    整个仓库是一个模块（path 为空）时，根目录的说明文档、许可证也不算。模块里的图片这类可能是测试资源，照算。"""
    mine: dict[str, list[str]] = {n: [] for n in cfg["modules"]}
    shared = set()
    for f in files:
        n = config.owner(cfg, f)
        if n is None:
            for m in config.users(cfg, f):
                mine[m].append(f)
            if config.shared(cfg, f, owned=False):
                shared.add(f)
        elif not config.paper(f) and (cfg["modules"][n]["path"] or "/" in f
                                               or not config.note(f)):
            mine[n].append(f)
    return mine, shared


def content(wt: Path, cfg: dict, name: str) -> str:
    """模块内容的指纹：git 管理的文件和没提交的改动，加上不属于任何模块的非文档文件（config.shared）和它依赖的模块
    （上游自己的测试用例不算，config.case；检查别的模块的模块要看它们的测试，照算）。被忽略的生成物不算，不看文件时间。"""
    return _content(_snapshot(wt), cfg, name, True, cfg["modules"][name]["checks"])


def _content(snap: dict, cfg: dict, name: str, cases: bool, deep: bool) -> str:
    """cases 是算不算它自己的测试用例，deep 是算不算它上游的。"""
    key = (name, cases, deep)
    if key not in snap["content"]:
        files, m = snap["files"], cfg["modules"][name]
        if "groups" not in snap:
            snap["groups"] = _groups(files, cfg)
        mine = sorted({f for f in snap["groups"][0][name] if cases or not config.case(cfg, name, f)} | snap["groups"][1])
        h = hashlib.sha256("".join(f"{f}\0{files[f]}\n" for f in mine).encode())
        for dep in sorted(m["deps"]):
            h.update(f"{_content(snap, cfg, dep, deep, deep)}{cfg['modules'][dep]['build']}".encode())
        snap["content"][key] = h.hexdigest()
    return snap["content"][key]


FACTORY = Path(__file__).resolve().parent.parent


def source() -> Path:
    """工厂代码的原件在哪：装成服务后跑的是 ~/.factory/releases/ 下的一份副本，副本里记着它是从哪装的。"""
    try:
        return Path((FACTORY / "SOURCE").read_text(encoding="utf-8"))
    except OSError:
        return FACTORY


SANDBOX = "/usr/bin/sandbox-exec"      # macOS 自带（规格 5.6）
# 容器引擎的入口：连得上它，就能把任何目录挂进容器里读写，等于没有沙箱
CONTAINERS = ("/var/run/docker.sock", "~/.docker/run", "~/.colima", "~/.orbstack", "~/.rd", "~/.lima", "~/.local/share/containers")
UNSANDBOXABLE = 71      # sandbox-exec 套不上（已经在别的沙箱里）时的退出码


def jail(project: Path, own: Path, readable=(), containers: bool = False) -> list[str]:
    """项目命令（构建、测试、范围命令、合入后命令）放进沙箱跑的前缀。命令跑的是开发写的代码，不能比开发会话的权限大：
    工厂的状态目录（验收场景、别的会话的日志）和工厂自己的代码不许碰，项目主目录和别的工作间不许写，主目录下的凭据不许读；
    own 是它自己的工作间（都在状态目录里），连同它的 git 目录随便读写；readable 是工厂交给它读的文件。
    主目录下只有工具放缓存的位置（点开头的、config.WRITABLE）写得了。依赖仓库要联网、主目录以外的不限，只有工厂自己的页面、没声明要用（containers）的容器引擎连不上。"""
    real = lambda p: os.path.realpath(str(p))
    state, own = real(store.state(project)), real(own)
    params = {"P": real(project), "S": state, "F": real(source()), "O": own, "U": real(Path.home())}
    params["H"] = real(store.HOME)      # 全机的排队记录、线数、花费上限、页面的口令：伪造一条排队记录就能让全机构建一直等着，拿到口令就能替用户点确认
    rules = ['(deny file-write* (subpath (param "U")))', f'(allow file-write* (regex #"^{re.escape(params["U"])}/\\.[^/]+"))']
    for i, name in enumerate(config.WRITABLE):
        params[f"W{i}"] = real(Path.home() / name)
        rules.append(f'(allow file-write* (subpath (param "W{i}")))')
    rules += ['(deny file-write* (subpath (param "P")))', '(deny file-read* file-write* (subpath (param "S")))',
             '(deny file-write* (subpath (param "F")))', '(deny file-read* file-write* (subpath (param "H")))',
             f'(deny network-outbound (remote ip "localhost:{store.PORT}"))']       # 页面的接口能替用户答问题、确认需求
    if not containers:
        for i, sock in enumerate(CONTAINERS):
            params[f"C{i}"] = real(Path(sock).expanduser())
            rules.append(f'(deny network-outbound (remote unix-socket (subpath (param "C{i}"))))')
    for i, other in enumerate(store.read_json(store.HOME / "projects.json") or []):      # 别的已登记项目：不许写，状态目录不许读
        params[f"Q{i}"], params[f"T{i}"] = real(other), real(Path(other) / ".factory")
        rules += [f'(deny file-write* (subpath (param "Q{i}")))', f'(deny file-read* file-write* (subpath (param "T{i}")))']
    for i, name in enumerate(config.SECRETS):
        params[f"K{i}"] = real(Path.home() / name)
        rules.append(f'(deny file-read* file-write* (subpath (param "K{i}")))')
    for i, name in enumerate(config.STARTUP):
        params[f"B{i}"] = real(Path.home() / name)
        rules.append(f'(deny file-write* (subpath (param "B{i}")))')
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


def _around(project: Path) -> tuple[dict, str, bool]:
    """项目配的环境（env）、每条命令前先跑的（setup，比如 eval "$(mise env)"：后台服务拿不到终端里激活的环境）、要不要起容器（containers）。
    配置读不懂的抛出 Stuck，不能丢掉这些设置接着跑：用错了编译器版本，会当成代码错去改。
    多半是配置里用了新版工厂才认识的项、这个作业还是旧版的：隔一会儿自动重来，新起的作业就是新版了。"""
    try:
        cfg = config.committed(project)
    except config.Missing:
        return {}, "", False
    except (OSError, ValueError) as e:
        raise questions.Stuck(f"读不懂主分支上的配置，项目命令没法照它的设置跑：{e}", scope="global", passing=True)
    return cfg["env"], cfg["setup"], cfg["containers"]


def execute(project: Path, job: str, command: str, cwd: Path, env: dict, limit: int, log: Path, *, own: Path,
            heavy: bool = False) -> tuple[int, int, bool]:
    """在自己的进程组里、套着沙箱（jail，own 是它能写的目录）跑一条项目命令，输出写进 log。返回 (退出码, 用了几秒, 是不是超时停掉的)。
    跑的期间作业没有别的动静：告诉看门狗最晚什么时候该有，进程记进作业的子进程；这段时间不算进会话的时限。
    超时连它起的进程一起停掉。沙箱套不上的抛出 Stuck：不能悄悄不隔离就跑。"""
    started = time.monotonic()        # 电脑睡着的时间不算
    readable = [env[k] for k in ("FACTORY_CHANGED", "FACTORY_LAST_FAILURE", "FACTORY_TESTS") if env.get(k)]
    extra, setup, containers = _around(project)
    env = {"FACTORY_ROOT": str(own), **env, **extra}
    prefix = jail(project, own, readable, containers)
    command = f"{setup}\nset -o pipefail\n{command}"      # 管道里前面的没过就是没过：只看最后一段的话，mvn test | tail 永远算通过
    log.parent.mkdir(parents=True, exist_ok=True)
    with open(log, "w") as out:
        p = subprocess.Popen([*prefix, "bash", "-c", command], cwd=cwd, env=env, stdout=out, stderr=subprocess.STDOUT,
                             start_new_session=True, preexec_fn=(lambda: os.nice(10)) if heavy else None)
        if job:
            store.change(project, "jobs", job, lambda j: j.update(
                deadline=time.time() + limit + 60, building={"since": time.time(), "pid": p.pid, "session": env.get("FACTORY_SESSION", "")},
                children=watchdog.living(j.get("children", [])) + [p.pid]))
        timed_out = dropped = False
        try:
            code = None
            while code is None and not timed_out and not dropped:
                try:
                    code = p.wait(min(1, max(0, limit - (time.monotonic() - started))))
                except subprocess.TimeoutExpired:
                    dropped, timed_out = channels.cancelled(), time.monotonic() - started >= limit
            if timed_out:
                out.write(f"\n{TIMED_OUT} {limit} 秒，已停掉\n")
        finally:        # 超时、调用它的进程被停掉（会话超时时自测收到 SIGTERM），或命令自己结束了但留下后台进程（起的服务）：
            try:            # 整个进程组一起停，不留没人管的进程
                os.killpg(p.pid, signal.SIGKILL)
            except OSError:
                pass
            p.wait()
        code = p.returncode if code is None else code
    seconds = round(time.monotonic() - started)
    if job:
        store.change(project, "jobs", job, lambda j: j.update(building=None, waited=j.get("waited", 0) + seconds))
    if dropped and not timed_out:
        records.add(project, step="cancelled", job=job, what=log.stem, seconds=seconds)
        raise channels.Cancelled
    if code == UNSANDBOXABLE and "sandbox_apply" in log.read_text(encoding="utf-8", errors="replace")[:2000]:
        raise questions.Stuck("项目命令套不上沙箱（工厂是不是跑在别的沙箱里？），不能不隔离就跑开发写的代码：换个不在沙箱里的终端装服务", scope="global")
    return code, seconds, timed_out


RUNTIME_SECONDS = 60
_RUNTIMES: dict[str, str] = {}      # 运行环境命令 → 它的输出；一个进程里只问一次


def broken(command: str, wt: Path, cwd: Path, code: int, text: str, what: str) -> None:
    """命令报告环境坏了（退出码 75）、或命令本身就找不到的：抛出 Stuck。让谁改代码都没用；75 的先自己重试几次。"""
    if code == BROKEN or code in (126, 127) and _missing(command, wt, cwd):
        raise questions.Stuck(f"{what}报告环境坏了，不是代码的问题：\n{text[-1500:]}", scope="global", passing=code == BROKEN)


RUNNERS = {"bash", "sh", "zsh", "python", "python3", "node", "ruby", "perl"}


def _missing(command: str, wt: Path, cwd: Path) -> bool:
    """命令本身（第一个词，或 bash、python3 这类后面的脚本）找不到或不能执行：多半是服务的环境里缺东西、配置写错了，改代码没用。
    命令找得到、是它里面调的东西找不到的（开发写的脚本调错了命令），退出码一样是 126、127，那是代码的问题。"""
    try:
        words = [w for w in shlex.split(command) if "=" not in w.split("/")[0]]
    except ValueError:
        return False
    if not words:
        return False
    first = words[0]
    if first in RUNNERS and len(words) > 1 and not words[1].startswith("-"):
        return not (cwd / words[1]).is_file()
    if "/" in first:
        target = Path(first) if first.startswith("/") else cwd / first
        return not (target.is_file() and os.access(target, os.X_OK))
    return _quiet(f"command -v {shlex.quote(first)}", wt).returncode != 0


def _uses(cfg: dict, wt: Path, name: str) -> str:
    """这个模块用的别的项目的构件（[[uses]]）：配了 version 命令的用它的输出（所用构件的版本或哈希），没配的用那个项目上次装出构件的记号。
    那边换了构件，这边以前的通过不再沿用。"""
    if not cfg.get("uses"):
        return ""
    project = _project(wt)
    out = []
    for u in config.used(project, cfg):
        if name in u["modules"]:
            out.append(f"{u['name']}={_probe(u['version'], wt, u['stamp']) if u['version'] else u['stamp']}")
    return "\n".join(out)


_PROJECTS: dict[str, Path] = {}


def _project(wt: Path) -> Path:
    """工作间属于哪个项目（它的 git 公共目录的上一级）。"""
    if str(wt) not in _PROJECTS:
        _PROJECTS[str(wt)] = _find_project(wt)
    return _PROJECTS[str(wt)]


def _find_project(wt: Path) -> Path:
    common = subprocess.run([*config.GIT, "-C", str(wt), "rev-parse", "--path-format=absolute", "--git-common-dir"],
                            stdout=subprocess.PIPE, text=True).stdout.strip()
    return Path(common).parent if common else wt


def _quiet(command: str, wt: Path) -> subprocess.CompletedProcess:
    """在工作间里、沙箱里跑一条查询用的命令，和别的项目命令用同样的环境（env、setup；setup 自己打的字不算进输出）。"""
    project = _project(wt)
    extra, setup, _ = _around(project)
    env = {**os.environ, "FACTORY_ROOT": str(wt), **extra}
    line = f"{{ {setup}\n}} >/dev/null 2>&1\n{command}" if setup else command
    try:
        return subprocess.run([*jail(project, wt), "bash", "-c", line], cwd=wt, env=env, text=True, stdout=subprocess.PIPE,
                              stderr=subprocess.STDOUT, timeout=RUNTIME_SECONDS, errors="replace")
    except subprocess.TimeoutExpired:
        return subprocess.CompletedProcess(command, BROKEN, f"{RUNTIME_SECONDS} 秒没跑完")


def _probe(command: str, wt: Path, extra: str = "") -> str:
    """跑一条只输出版本的命令。同一个工作间、同一个提交（和 extra）只问一次。没跑成的停下：报错不能当成版本号记进指纹。"""
    head = subprocess.run([*config.GIT, "-C", str(wt), "rev-parse", "-q", "--verify", "HEAD"], stdout=subprocess.PIPE, text=True).stdout.strip()
    key = f"{command}\0{wt}\0{head}\0{extra}"
    if key not in _RUNTIMES:
        done = _quiet(command, wt)
        if done.returncode != 0:
            raise questions.Stuck(f"查运行环境版本的命令没跑成（{command}）：\n{done.stdout[-1000:]}", scope="global", passing=done.returncode == BROKEN)
        _RUNTIMES[key] = done.stdout
    return _RUNTIMES[key]


def lacking(wt: Path, names: list[str]) -> list[str]:
    """这些命令行工具里，这台电脑上、按项目的环境找不到的。"""
    done = _quiet("; ".join(f"command -v {shlex.quote(n)} > /dev/null || echo {shlex.quote(n)}" for n in names) or "true", wt)
    return [n for n in names if n in done.stdout.split()]


def runtime(cfg: dict, wt: Path) -> str:
    """项目配的运行环境命令（runtime，比如 java -version; node -v）的输出。换了 JDK、Node 的，以前的通过记录不能再沿用。
    在工作间里跑：mise、asdf、.nvmrc、rust-toolchain.toml 这类按目录选版本的，读的是工作间里的配置。
    那些配置开发改得到（有的能带钩子执行命令），所以一样套沙箱。同一个工作间、同一个提交只问一次。"""
    command = cfg.get("runtime") or ""
    return _probe(command, wt) if command else ""


def _committed(wt: Path, commit: str) -> dict:
    """某个提交的快照，和 _snapshot 一样的写法。"""
    rows = (e.split("\t", 1) for e in _git(wt, "ls-tree", "-r", "-z", commit).split("\0") if e)
    return {"files": {path: meta.split()[2] + ("x" if meta.startswith("100755") else "") for meta, path in rows}, "content": {}}


def originals(wt: Path, cfg: dict, names: set[str]) -> dict[str, str]:
    """这些模块在拉出工作间时的主分支上的构建指纹。改动影响不到它们，那时的产物照样能给下游用，不用因为上游变了就重编一遍。"""
    if not names:
        return {}
    snap = _committed(wt, _git(wt, "merge-base", cfg["main"], "HEAD").strip())
    return {n: fingerprint(wt, cfg, n, "build", snap=snap) for n in names}


def fingerprint(wt: Path, cfg: dict, name: str, kind: str, changed=(), snap: dict | None = None) -> str:
    """模块内容、这条命令和运行环境；快测按改动挑着跑，要验的改动也算进去：同样的内容换了一批改动要验，不能拿上一批的结果跳过。
    snap 是要算的那份内容，不给就是工作间现在的。"""
    picked = "".join(f"{f}\n" for f in sorted(changed)) if kind in PICKED else ""
    together = cfg.get("together", {}).get(kind, "")
    return hashlib.sha256(f"{_content(snap or _snapshot(wt), cfg, name, True, cfg['modules'][name]['checks'])}\n{cfg['modules'][name][kind]}\n{together}\n{picked}\n{runtime(cfg, wt)}\n{_uses(cfg, wt, name)}\n{cfg['setup']}\n{sorted(cfg['env'].items())}"
                          .encode()).hexdigest()[:32]


def _products(wt: Path) -> Path:
    """本工作间里已经构建出来的产物对应哪个指纹；放在工作间自己的 git 目录里，工作间没了它也没了。"""
    return Path(_git(wt, "rev-parse", "--path-format=absolute", "--git-dir").strip()) / "factory-built.json"


UPSTREAM = "~upstream"      # 只为下游构建的产物（项目可能跳过了检查插件）：要验它自己时得重新构建


def _passed(project: Path, wt: Path, cfg: dict, name: str, kind: str, changed, upstream: bool = False) -> bool:
    if kind == "build":
        fp, built = fingerprint(wt, cfg, name, kind), (store.read_json(_products(wt)) or {}).get(name)
        return built == fp or upstream and built == fp + UPSTREAM
    if cfg.get("fresh"):        # 要看现在的环境（gate.original）：以前的通过不算
        return False
    done = lambda k: bool((store.read_json(_proof(project, name, k, fingerprint(wt, cfg, name, k, changed))) or {}).get("ok"))
    return done(kind) or kind == "quick" and (done("test") or done("full"))       # 整套测试、完整检查过了的内容，快测不用再跑


def passed(project: Path, wt: Path, cfg: dict, name: str, kind: str, changed) -> bool:
    """同样的内容以前过没过这一步，不管 fresh。"""
    return _passed(project, wt, {**cfg, "fresh": False}, name, kind, _seen(cfg, name, kind, changed))


def _proof(project: Path, name: str, kind: str, fp: str) -> Path:
    """这样的内容通过过这一步的凭据，全项目共用。"""
    return store.state(project) / "build" / f"{name}-{kind}-{fp}.json"


def roled(wt: Path, cfg: dict, name: str) -> bool:
    """这个模块的构建命令分不分 FACTORY_ROLE（看命令和它直接提到的脚本）。不分的，只编译和完整构建是一回事，分开跑反而多构建一次。
    看不出来的当作不分：照常完整构建，只会慢，不会漏。"""
    return _mentions(wt, cfg, name, "FACTORY_ROLE")


def mixes(wt: Path, cfg: dict, name: str) -> bool:
    """合成一次的构建命令认不认 FACTORY_ROLES：认的，要验的和只为它们构建的能放进同一次调用，不用按依赖切成很多次。"""
    return _mentions(wt, cfg, name, "FACTORY_ROLES")


def _mentions(wt: Path, cfg: dict, name: str, word: str) -> bool:
    commands = " ".join([cfg["modules"][name]["build"], cfg["together"].get("build", ""), cfg["setup"]])
    if word in commands:
        return True
    paths = {p.lstrip("/") for p in re.findall(r"[\w./-]+", re.sub(r"\$\{?FACTORY_ROOT\}?", "", commands)) if "/" in p or "." in p}
    return any(f.is_file() and word in f.read_text(encoding="utf-8", errors="replace")
               for p in paths for f in (wt / p, wt / cfg["modules"][name]["path"] / p) if not f.is_absolute() or wt in f.parents)


def ready(project: Path, wt: Path, cfg: dict, name: str, kind: str, changed, upstream: bool) -> bool:
    """这个模块这一步不用再跑：同样的内容通过过，要用的产物也在。"""
    return _passed(project, wt, cfg, name, kind, _seen(cfg, name, kind, changed), upstream)


def standing(wt: Path, cfg: dict) -> set[str]:
    """本工作间里产物就是现在内容的模块。变基前记下来，变基后给 carry 用。"""
    built = store.read_json(_products(wt)) or {}
    return {n for n in built if n in cfg["modules"] and built[n].removesuffix(UPSTREAM) == fingerprint(wt, cfg, n, "build")}


def carry(wt: Path, cfg: dict, names: set[str]) -> None:
    """变基带进来的改动影响不到的模块：变基前的产物接着给下游用。只当下游要的产物，要验它们自己时照样重新构建。"""
    if names := names & set(cfg["modules"]):
        store.write_json(_products(wt), {**(store.read_json(_products(wt)) or {}), **{n: fingerprint(wt, cfg, n, "build") + UPSTREAM for n in names}})


def unneeded(project: Path, wt: Path, cfg: dict, plan: list[tuple[str, str]], changed, upstream, light, used=frozenset()) -> set[str]:
    """哪些模块这次不用构建：后面没有要真跑的步骤用到它的产物，而且同样的内容构建通过过（只为下游构建的不用凭据）。
    used 是计划跑完后还有别的命令要用产物的（单跑一个测试、单独对照几个用例），不能省。
    light 是只编译、不跑检查插件的（_passed 的 upstream）。"""
    needed, out = set(used), set()
    built = lambda n, fp: _proof(project, n, "build", fp).is_file() or n in light and _proof(project, n, "build", fp + UPSTREAM).is_file()
    for n, kind in reversed(plan):
        if kind == "build" and n not in needed and (n in upstream or built(n, fingerprint(wt, cfg, n, kind))):
            out.add(n)
        elif not _passed(project, wt, cfg, n, kind, _seen(cfg, n, kind, changed), n in light):
            needed |= config.upstream(cfg, {n}) | ({n} if kind not in ("build", "lint") else set())
    return out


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


def _faults(folder: Path, pattern: str, since: float) -> dict[str, str]:
    """这次没过的用例各报了什么错（测试报告里的原话）。"""
    out: dict[str, str] = {}
    for f in sorted(folder.glob(pattern)) if pattern else []:
        try:
            if f.stat().st_mtime < since - 1:
                continue
            for case in ElementTree.parse(f).getroot().iter("testcase"):
                if (bad := next((c for c in case if c.tag in ("failure", "error")), None)) is not None:
                    out[f"{case.get('classname') or case.get('file') or f.stem}#{case.get('name')}"] = (bad.get("message") or bad.text or "").strip()
        except (OSError, ElementTree.ParseError):
            continue
    return out


def _brief(fault: str, most: int) -> str:
    """一个用例的报错太长时留开头和结尾：违反了什么常在开头，一条条的明细常在结尾。"""
    return fault if len(fault) <= most else f"{fault[:most // 3]}……（中间略）……{fault[most // 3 - most:]}"


def _baseline(project: Path, name: str) -> Path:
    return store.state(project) / "build" / "cases" / f"{name}.json"


def _retired(project: Path, name: str, case: str) -> bool:
    """主分支自己已经去掉的用例：现在的源码里没有它的名字，历史里有过。清单是上次每日检查的，之后合入的改动可能已经正当地删了、改了名。
    先在和测试类同名的文件里找（别的测试里可能有同名的用例），再在整个模块里找（用例写在父类里的）。
    名字在源码里从来没出现过的（拼出来的）认不出，不算去掉。"""
    owner, _, title = case.partition("#")
    word = re.split(r"[(\[]", title)[0].strip()
    try:
        cfg = config.committed(project)
        main, path = cfg["main"], cfg["modules"][name]["path"] or "."
    except (OSError, ValueError, KeyError):
        return False
    look = lambda *args: subprocess.run([*config.GIT, *args], cwd=project, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, text=True)
    gone = lambda *where: (look("grep", "-qF", "-e", word, main, "--", *where).returncode == 1
                           and bool(look("log", "-1", "--format=%h", f"-S{word}", main, "--", *where).stdout.strip()))
    stems = set(re.split(r"[./\\$]", owner))
    own = [f for f in look("ls-tree", "-r", "-z", "--name-only", main, "--", path).stdout.split("\0") if Path(f).stem in stems and config.TEST_FILE.search(f)]
    return bool(word) and (bool(own) and gone(*own) or gone(path))


def _lost(project: Path, name: str, cases: dict[str, str], allow) -> list[str]:
    """主分支上通过的已有用例，这次跑了它所在的类、它自己却没跑或被跳过的：多半是为了过门禁删了或跳过了测试。
    只比这次跑到的类（快测只挑一部分）；工单写明要改的旧测试（allow，测试文件路径）所在的类放行。
    已有的以每日检查在主分支上跑通整套测试那次的报告为准，之后主分支自己去掉的不算（_retired）。"""
    known = store.read_json(_baseline(project, name)) or {}
    ran = {c.split("#")[0] for c in cases}
    free = {Path(a).stem for a in allow}
    return sorted(c for c, st in known.items() if st == "passed" and c.split("#")[0] in ran and cases.get(c) not in ("passed", "failed")
                  and not set(re.split(r"[./\\]", c.split("#")[0])) & free and not _retired(project, name, c))


def _lost_text(lost: list[str]) -> str:
    return ("这些原来通过的测试用例这次没跑或被跳过了（删了、改名了、加了跳过标记）：\n" + "\n".join(f"- {c}" for c in lost[:30])
            + "\n工单没写明这些旧测试要变：不许为了过门禁削弱已有的测试，恢复它们，改代码让它们通过")


def _seen(cfg: dict, name: str, kind: str, changed) -> set[str]:
    """快测和完整检查只拿这个模块看得到的改动（它自己的、上游的、不属于模块的）：别的模块的改动不该让它重跑。"""
    if kind not in PICKED:
        return set(changed)
    seen = {name} | config.upstream(cfg, {name})
    return {f for f in changed if config.users(cfg, f) & seen or config.shared(cfg, f)}


def sees(cfg: dict, name: str, files: set[str]) -> bool:
    """这些改动里有没有这个模块看得到的。"""
    return bool(_seen(cfg, name, "full", files))


def _skip(project: Path, wt: Path, cfg: dict, name: str, kind: str, job: str, changed, allow, upstream: bool):
    """内容没变、上次通过的：返回跳过的结果；不能跳过的返回 None。"""
    if not _passed(project, wt, cfg, name, kind, changed, upstream):
        return None
    said = lambda k: store.read_json(_proof(project, name, k, fingerprint(wt, cfg, name, k, changed))) or {}
    stored = said(kind).get("cases") or {}
    if lost := (_lost(project, name, stored, allow) if stored else []):      # 同样的内容上次过了，可这回的工单没写明要改这些测试：照样拦
        return False, _lost_text(lost), True, False
    records.add(project, step=kind, module=name, job=job, ok=True, skipped=True, seconds=0, wait_seconds=0)
    hollow = said(kind).get("untried") and not said("test").get("ok") and not said("full").get("ok")
    return True, UNTRIED if hollow else "", True, False


def _silent(wt: Path, cfg: dict, name: str) -> bool:
    """模块配了测试报告、也有测试文件，却一份带用例的报告都没有（以前留下的也没有：增量构建没重写的不算）。"""
    return _testable(wt, cfg, name) and not _cases(wt / cfg["modules"][name]["path"], cfg["modules"][name]["reports"], 0)


def _testable(wt: Path, cfg: dict, name: str) -> bool:
    """模块配了测试报告，也有测试文件：跑没跑到用例看得出来。"""
    m = cfg["modules"][name]
    return bool(m["reports"]) and any(
        config.TEST_FILE.search(f) and not config.DATA.search(f) and not f.lower().endswith(config.DOCS) for f in _git(wt, "ls-files", "--cached", "--others", "--exclude-standard", "--", m["path"] or ".").splitlines())


def _settle(project: Path, wt: Path, cfg: dict, name: str, kind: str, job: str, changed, allow, baseline: bool, upstream: bool,
            ok: bool, text: str, started: float, fp: str, seconds: int, wait: int, timed_out: bool, retry: bool, whole: bool, together: bool = False,
            original: str = "", cut: bool = False):
    """一个模块跑完以后：比测试用例、记账、记通过。返回 (通过, 输出)。cut 是没跑完就被停掉了：报告里没过的说明不了什么。"""
    cases = _cases(wt / cfg["modules"][name]["path"], cfg["modules"][name]["reports"], started) if kind in ("test", "quick", "full") else {}
    if kind in ("test", "quick", "full"):
        store.write_json(_ran(project, wt, name, kind, job), sorted({c.split("#")[0] for c in cases}))
    few = {}
    whole_run = text.rstrip().rsplit("\n", 1)[-1].strip() == ONLY_TESTS
    if not ok and (whole_run or not cut) and cfg["modules"][name]["again"] and 0 < list(cases.values()).count("failed") <= FEW:
        few = {"cases": cases, "faults": _faults(wt / cfg["modules"][name]["path"], cfg["modules"][name]["reports"], started)}
        store.write_json(_halfway(project, name, kind, job, fp), few | {"partial": not whole_run})
        few = few if whole_run else {}      # 没说都跑完的，后面可能还有没跑到的：不能告诉和主分支比的“只差这几个”
    if kind in ("test", "quick", "full"):
        store.write_json(_bad(project, wt, name, kind, job), {"faults": few["faults"], "alone": False} if few else {})
    # 没跑通的不当对照：分几轮跑的，前一轮没过后面的就不跑了，报告只有一半，拿去和跑完的比会误报少了用例；接着用上次跑通时记的
    if ok and baseline and kind == "test" and cases:
        store.write_json(_baseline(project, name), cases)
    if ok and not cases and kind in ("test", "full") and _silent(wt, cfg, name):
        ok, text = False, text + "\n\n命令退出码是 0，可配置的测试报告（reports）里一个用例都没有：测试没真跑起来，或 reports 的路径写错了"
    if ok and cases and (lost := _lost(project, name, cases, allow)):
        ok, text = False, text + "\n\n" + _lost_text(lost)
    empty = {"untried": True} if ok and kind == "quick" and not cases and _testable(wt, cfg, name) else {}
    # 命令自己往模块里写了 git 不忽略的文件：下次指纹对不上，同样的代码每次都白跑。记下来，报表里提示项目把生成物加进 .gitignore
    dirtied = fingerprint(wt, cfg, name, kind, changed) != fp
    records.add(project, step=kind, module=name, job=job, ok=ok, skipped=False, seconds=seconds, wait_seconds=wait,
                dirtied=dirtied, timed_out=timed_out, fingerprint=fp, retry=retry, whole=whole, worktree=wt.name, **empty, **({"upstream": True} if upstream else {}),
                **({} if ok or timed_out else {"why": records.reasons(text)}), **({"together": True} if together else {}))
    text += f"\n{UNTRIED}" if empty else ""
    if ok and kind == "build":
        store.write_json(_products(wt), {**(store.read_json(_products(wt)) or {}), name: fp + (UPSTREAM if upstream else "")})
    fp += UPSTREAM if kind == "build" and upstream else ""      # 可能跳过了检查插件：只算编译得过，不算它自己通过
    if ok and not original:     # 可能取的是主分支上的产物，没真编过现在的内容：不留凭据
        store.write_json(_proof(project, name, kind, fp),
                         {"ok": True, **empty, **({"cases": cases} if cases else {})})
    return ok, text


# 各种工具都这么报的环境问题。代码写错了也可能报出这几句，所以只拿来决定要不要再跑一次、要不要到主分支上现跑一次比（develop.blame）
ENVIRONMENT = re.compile(r"Connection refused|ECONNREFUSED|UnknownHostException|ENOTFOUND|Could not resolve host|Temporary failure in name resolution"
                         r"|No space left on device|ENOSPC|Cannot connect to the Docker daemon|Could not find a valid Docker environment|Too many open files|EMFILE"
                         r"|Address already in use|EADDRINUSE")


def _interrupted(cfg: dict, code: int | None, text: str) -> bool:
    """没过是因为机器忙、测试进程被停掉（项目在 interrupted 里写了这时会打的字样），或像是环境的问题：和被系统结束的一样，
    独占着再跑一次，不当成代码错。构建工具常把测试进程被停掉包成普通的没过，退出码看不出来。"""
    return code != 0 and (bool(ENVIRONMENT.search(text)) or any(w in text for w in cfg["interrupted"]))


def _ran(project: Path, wt: Path, name: str, kind: str, job: str) -> Path:
    return store.state(project) / "logs" / f"{kind}-{name}-{job or 'manual'}-{wt.name}.ran.json"


def ran(project: Path, wt: Path, name: str, label: str, job: str) -> list[str]:
    """这个作业在这个工作间里最近一次跑这一步（label 是报错里的叫法），测试报告里有哪些类的用例；没配报告的是空的。"""
    return store.read_json(_ran(project, wt, name, next(k for k, v in LABEL.items() if v == label), job)) or []


def _bad(project: Path, wt: Path, name: str, kind: str, job: str) -> Path:
    return _ran(project, wt, name, kind, job).with_suffix(".bad.json")


def bad(project: Path, wt: Path, name: str, label: str, job: str) -> dict:
    """这个作业在这个工作间里最近一次跑这一步，没过的几个用例各报了什么（faults），alone 是它们单独重跑也没过。
    说不准就是这几个的（没配 again、太多、没跑完）是空的。"""
    return store.read_json(_bad(project, wt, name, next(k for k, v in LABEL.items() if v == label), job)) or {}


def _left(project: Path, wt: Path, name: str, kind: str, job: str) -> dict:
    """这一步没过时留下的：跑到了哪些类、没过的是哪几个用例。和没过的输出一起记，直接给上次的输出时放回去。"""
    return {"ran": store.read_json(_ran(project, wt, name, kind, job)) or [], "bad": store.read_json(_bad(project, wt, name, kind, job)) or {}}


def _containers(project: Path, cfg: dict, names: list[str], step: str, wt: Path | None = None, job: str = "", listing: Path | None = None) -> float:
    """这条命令的测试起的容器最多占多少内存（GB）。几个模块合着跑是一个接一个测的，按最大的算。
    看主分支上写的：改了数马上对所有工作间都算，不等各批跟上。主分支上还没有的模块看工作间的。
    快测和整批的完整检查可能按改动挑着跑，常常一个起容器的用例都没挑到：配了 container_if 的先问它（listing 是改动清单），用不到的不占。"""
    if step in ("build", "lint", "sync"):
        return 0
    try:
        main = config.committed(project)["modules"]
    except (OSError, ValueError):
        main = {}
    found = {n: main.get(n, cfg["modules"][n]) for n in names}
    return max((m["container_memory"] for n, m in found.items()
                if step not in PICKED or not listing or not m["container_memory"] or not m.get("container_if") or _starts(project, wt, cfg, n, m, step, job, listing)), default=0)


def _starts(project: Path, wt: Path, cfg: dict, name: str, m: dict, step: str, job: str, listing: Path) -> bool:
    """模块的 container_if 命令说这次（FACTORY_STEP：quick 或 full）起不起容器：和 grep 一样，退出码 0 是要起，1 是用不到。别的退出码、超时都当要起：少占了会挤掉别人的容器。"""
    log = store.state(project) / "logs" / f"containers-{name}-{job or 'manual'}.log"
    with channels.reading(project, job):
        code, _, timed_out = execute(project, job, m["container_if"], wt / cfg["modules"][name]["path"], {**os.environ, "FACTORY_CHANGED": str(listing), "FACTORY_MODULE": name, "FACTORY_STEP": step},
                                     ASK_SECONDS, log, own=wt)
    return timed_out or code != 1


def _call(project: Path, wt: Path, cfg: dict, name: str, step: str, job: str, more: dict, **lane_how) -> tuple[int, str, dict[str, str], dict]:
    """跑模块配的一条只跑几个测试的命令（one、again）。返回 (退出码，超时的是 None, 输出, 这次报告里的用例, 要记的账)。"""
    m, queued = cfg["modules"][name], time.time()
    log = store.state(project) / "logs" / f"{step}-{name}-{job or 'manual'}.log"
    env = {**os.environ, **more, "FACTORY_MODULE": name, "FACTORY_CPUS": str(max(1, (os.cpu_count() or 1) // channels.BUILD_LANES))}
    with channels.build(project, job, seconds=records.expected(project, step, name), memory=_containers(project, cfg, [name], step), **lane_how) as lane:
        _turn([name], step)
        started = time.time()
        code, seconds, timed_out = execute(project, job, m[step], wt / m["path"], {**env, "FACTORY_LANE": str(lane)}, m["limit"] or records.limit(project, step, name), log,
                                           own=wt, heavy=lane_how.get("heavy", False))
        forget(wt)
    text = log.read_text(encoding="utf-8", errors="replace")
    broken(m[step], wt, wt / m["path"], code, text, f"模块 {name} 的{records.STEPS[step]}命令")
    return None if timed_out else code, text, _cases(wt / m["path"], m["reports"], started), dict(
        step=step, module=name, job=job, skipped=False, seconds=seconds, wait_seconds=round(started - queued), timed_out=timed_out)


def one(project: Path, wt: Path, cfg: dict, name: str, case: str, job: str = "") -> tuple[bool, str]:
    """开发要单跑的一个测试（模块配的 one 命令，要跑哪个在 FACTORY_TEST 里）：先复现、改到一半看结果用。
    只记账，不算通过：自测和门禁照样要过。"""
    code, text, cases, row = _call(project, wt, cfg, name, "one", job, {"FACTORY_TEST": case})
    none = code == 0 and bool(cfg["modules"][name]["reports"]) and not cases
    records.add(project, case=case, ok=code == 0 and not none, **row)
    return code == 0 and not none, text + (f"\n\n一个用例都没跑到：看看 {case} 这个名字写对没有" if none else "")


ONLY_TESTS = "FACTORY-ONLY-TESTS"     # 命令输出的最后一行是它：该跑的全跑完了，没过的只有测试报告里那几个用例
FEW = 20        # 没过的用例不超过这么多个才只重跑它们
AGAIN = "没过的用例单独重跑"


def _halfway(project: Path, name: str, kind: str, job: str, fp: str) -> Path:
    """没过、但除了几个用例都跑完了的那一次的全部用例：重跑时只跑没过的，和它合起来算。"""
    return _before(project, name, kind, job, fp)[0].with_suffix(".cases.json")


BRISK = 300     # 不到这么多秒就没过的，原样再跑一次不值得等独占：等的时候全机都空着
BUSY = re.compile(r"time[ds]?[ -]?out|超时|deadline", re.I)       # 机器忙也会这么报
PASSED_LINE = re.compile(r"^(?:\x1b\[[\d;]*m|\s)*(?:[✓✔√]|ok \d|PASS(?:ED)?\b|--- PASS).*$", re.M)       # 过了的用例那一行：名字里常有“超时”
FRAME = re.compile(r"^\s*(?:\[?\w*\]?\s*)?at \S.*(?::\d+\)?|\((?:Native Method|Unknown Source)\))\s*$|^\s*File \".+\", line \d+", re.M)      # 调用栈的一行（Java、JS、Python）


def _busy(text: str) -> bool:
    """报错像是机器忙造成的超时。不看调用栈：测试框架自己就有叫 Timeout 的类，几乎每条报错都带着；不看过了的用例：测超时处理的，名字里就有。"""
    return bool(BUSY.search(PASSED_LINE.sub("", FRAME.sub("", text))))


def _same(cfg: dict, before: dict[str, str], now: dict[str, str]) -> bool:
    """有用例连着两次报一模一样的错，又不是超时、连不上、测试进程被停掉这类：是真问题，再跑多少次都过不了。"""
    return any(said and before.get(case) == said and not _busy(said) and not _interrupted(cfg, 1, said) for case, said in now.items())


def _alike(before: str, now: str) -> bool:
    """两次的输出除了数字（用时、时刻）一模一样。"""
    return re.sub(r"[\d.]+", "", before) == re.sub(r"[\d.]+", "", now)


def _cleared(bad: list[str], cases: dict[str, str]) -> bool:
    """上次没过的这次都真跑过、都过了。整个类没起来的（报告里没有用例名），看这个类这次有用例过、没有没过的。"""
    def fine(key: str) -> bool:
        cls, _, case = key.partition("#")
        mine = [v for k, v in cases.items() if k.split("#")[0] == cls]
        return "passed" in mine and "failed" not in mine and (cases.get(key) == "passed" or case in ("", "None", cls, cls.rsplit(".", 1)[-1]))
    return all(map(fine, bad))


def _again(project: Path, wt: Path, cfg: dict, name: str, kind: str, job: str, fp: str, allow, heavy: bool, baseline: bool) -> tuple[bool, str] | None:
    """只重跑上次没过的几个用例（模块配的 again 命令，一行一个写在 FACTORY_TESTS 指的文件里），别的上次都跑过、过了。
    先和别人一起跑，还没过再独占着跑一次：机器忙造成的不算代码错，也不为几个用例先停下全机。
    报的错和上次一模一样的（_same）不等独占，直接交出去修。
    那次没说都跑完了的（partial）：这几个还没过就是没过，不用整套重跑；过了也说明不了整套，返回 None。
    返回 (通过, 输出)；不能只跑这几个、或跑完说明不了问题的返回 None，照旧整套重跑。"""
    at = _halfway(project, name, kind, job, fp)
    last = store.read_json(at) or {}
    before = last.get("cases")
    at.unlink(missing_ok=True)
    if not before or not cfg["modules"][name]["again"]:
        return None
    bad = sorted(k for k, v in before.items() if v == "failed")
    listing = store.state(project) / "logs" / f"again-{name}-{job or 'manual'}.tests"
    store.write_text(listing, "".join(f"{k}\n" for k in bad))
    same = False
    for alone in (False, True):
        since = time.time()
        code, text, cases, row = _call(project, wt, cfg, name, "again", job, {"FACTORY_TESTS": str(listing)}, heavy=heavy, alone=alone)
        ok = code == 0 and _cleared(bad, cases)
        records.add(project, kind=kind, ok=ok, cases=len(bad), **row)
        if ok:
            if last.get("partial"):
                return None
            break
        if code in (None, 0, *KILLED) or "failed" not in cases.values():       # 没跑成、名字对不上：说明不了是测试没过
            return None
        faults = _faults(wt / cfg["modules"][name]["path"], cfg["modules"][name]["reports"], since)
        store.write_json(_bad(project, wt, name, kind, job), {"faults": faults, "alone": True} if set(bad) <= set(cases) and not last.get("partial") else {})
        if same := _same(cfg, last.get("faults") or {}, faults):
            break
    told = (f"{AGAIN}（{len(bad)} 个）：{'、'.join(bad[:10])}\n" + ("和上次报的错一模一样，是真问题，不是偶发\n" if same else "")
            + ("那次没说全跑完了，后面可能还有没跑到的用例\n" if last.get("partial") else "") + text)
    if not ok and (unrun := [k for k in bad if k not in cases]):      # 重跑命令没跑到的不是过了（工具分几组跑，前一组没过后面就不跑了）：把它们上次的报错一起交出去，不然修的人只看见跑到的那几个
        told += f"\n\n这次没跑到、仍算没过的（{len(unrun)} 个），上次报的错：\n" + "\n".join(f"{k}：{_brief((last.get('faults') or {}).get(k, ''), max(300, 6000 // len(unrun)))}" for k in unrun)
    every = {**{k: v for k, v in before.items() if v != "failed"}, **cases}
    if ok and (lost := _lost(project, name, every, allow)):
        return False, told + "\n\n" + _lost_text(lost)
    if ok:
        store.write_json(_proof(project, name, kind, fp), {"ok": True, "cases": every})
        if baseline and kind == "test":
            store.write_json(_baseline(project, name), every)
    return ok, told


def recheck(project: Path, wt: Path, cfg: dict, name: str, cases: list[str], job: str) -> dict[str, str] | None:
    """在这个工作间里只跑这几个用例，返回没过的各报了什么；没跑成、有的没跑到、像是机器忙或环境问题的说明不了，返回 None。只记账，不算通过。"""
    listing, since = store.state(project) / "logs" / f"again-{name}-{job or 'manual'}-{wt.name}.tests", time.time()
    store.write_text(listing, "".join(f"{c}\n" for c in cases))
    code, _, seen, row = _call(project, wt, cfg, name, "again", job, {"FACTORY_TESTS": str(listing)}, heavy=True)
    faults = _faults(wt / cfg["modules"][name]["path"], cfg["modules"][name]["reports"], since)
    records.add(project, ok=code == 0, cases=len(cases), worktree=wt.name, **row)
    if code in (None, *KILLED) or (code != 0) != ("failed" in seen.values()) or code and set(cases) - set(seen) or any(_busy(f) or _interrupted(cfg, 1, f) for f in faults.values()):
        return None
    return faults


def _before(project: Path, name: str, kind: str, job: str, fp: str) -> tuple[Path, dict]:
    """同一个作业里，同样的内容这一步以前没过的记录（没有是空的）和它放在哪。"""
    f = store.state(project) / "logs" / f"{kind}-{name}-{job or 'manual'}-{fp[:12]}.failed.json"
    return f, store.read_json(f) or {}


def _near(wt: Path, cfg: dict, text: str) -> dict[str, str]:
    """这个模块的指纹管不到、检查却可能读了的文件现在的内容：报错里提到的，和不属于任何模块的（连同项目说谁都不影响的 ignore）。"""
    files, root = _snapshot(wt)["files"], f"{wt}/"
    said = {re.sub(r"^(\.{1,2}/)+", "", w.removeprefix(root)) for w in set(re.split(r"[\s:,;'\"`()\[\]<>|=：，。；、“”（）]+", text))}
    return {f: h for f, h in files.items() if f in said or config.owner(cfg, f) is None and not config.paper(f)}


def _unseen(wt: Path, cfg: dict, before: dict) -> list[str]:
    """内容指纹没变，上次没过以后这些文件却变了：检查要是读了没登记的文件，上次的报错就是旧的，不能再当成现在的。"""
    was, now = before.get("near") or {}, _near(wt, cfg, before["text"]) if "near" in before else {}
    return sorted(f for f in was.keys() | now.keys() if was.get(f) != now.get(f))


FAILED_LINE = re.compile(r"^FACTORY-FAILED (\S+)\s*$", re.M)


def run_many(project: Path, wt: Path, cfg: dict, names: list[str], kind: str, job: str = "", *, heavy: bool = False, changed=(),
             allow=(), baseline: bool = False, upstream=frozenset(), original=None) -> dict[str, tuple[bool, str, bool, bool]]:
    """几个模块的同一步合成一次调用（项目配的 together 命令：mvn -pl、gradle、pnpm --filter、cargo -p、go test 这类），
    省掉每个模块各起一次工具的开销。命令在工作间根目录跑，模块在 FACTORY_MODULES（按依赖排好）、目录在 FACTORY_PATHS、
    指纹在 FACTORY_FINGERPRINTS（一一对应，同样内容的产物可以按它取回，和逐个跑时的 FACTORY_FINGERPRINT 一样），
    FACTORY_ROLE 和逐个跑时一样（upstream 是这几个模块都只为下游构建，有一个要验的就是 verify），FACTORY_ROLES 是每个模块各自的。
    original 是改动影响不到的模块在主分支上的指纹（originals）：FACTORY_ORIGINALS 一一对应给出，没有的是 -；没有同样内容的产物时可以取那一份。返回能定下来的模块的结果，没在里面的由调用方再跑（gate._run_plan）：
    全过的都算过；没过的，命令在输出里用 FACTORY-FAILED <模块> 说是哪几个，那几个算没过，别的这回不算数（输出是开发写的代码打的，
    “过了”不能听它说）；说不出是哪个、超时的，全部逐个重跑。"""
    results, todo = {}, []
    for n in names:
        seen = _seen(cfg, n, kind, changed)
        if (hit := _skip(project, wt, cfg, n, kind, job, seen, allow, n in upstream)) is not None:
            results[n] = hit
        elif not _before(project, n, kind, job, fingerprint(wt, cfg, n, kind, seen))[1]:       # 没过过的由 run 处理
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
           "FACTORY_FINGERPRINTS": " ".join(fps[n] for n in todo), "FACTORY_ROOT": str(wt),
           "FACTORY_ROLE": "upstream" if set(todo) <= set(upstream) else "verify", "FACTORY_ROLES": " ".join("upstream" if n in upstream else "verify" for n in todo),
           "FACTORY_ORIGINALS": " ".join((original or {}).get(n, "-") for n in todo),
           "FACTORY_CPUS": str(max(1, (os.cpu_count() or 1) // channels.BUILD_LANES)),
           **({"FACTORY_CHANGED": str(listing)} if kind in PICKED else {})}
    if kind == "build":
        store.write_json(_products(wt), {k: v for k, v in (store.read_json(_products(wt)) or {}).items() if k not in todo})
    light = kind == "lint" and not any(cfg["modules"][n]["heavy_lint"] for n in todo)      # 和逐个跑时一样：静态检查不排队
    with channels.reading(project, job) if light else channels.build(project, job, heavy, seconds=sum(records.expected(project, kind, n) for n in todo), memory=_containers(project, cfg, todo, kind, wt, job, listing)) as lane:
        env["FACTORY_LANE"] = str(channels.BUILD_LANES if lane is None else lane)
        _turn(todo, kind)
        started = time.time()
        code, seconds, timed_out = execute(project, job, cfg["together"][kind], wt, env, limit, log, own=wt, heavy=heavy)
        forget(wt)
    text = log.read_text(encoding="utf-8", errors="replace")
    broken(cfg["together"][kind], wt, wt, code, text, f"几个模块一起跑的{LABEL[kind]}命令")
    failed = set(FAILED_LINE.findall(text)) & set(todo) if code != 0 and not timed_out and not _interrupted(cfg, code, text) else set()
    share, wait = round(seconds / len(todo)), round((started - queued) / len(todo))
    if (code != 0 or timed_out) and not failed:       # 说不出是哪个：这一次的用时也要记账
        records.add(project, step=kind, module="几个模块一起", job=job, ok=False, skipped=False, seconds=seconds, wait_seconds=round(started - queued), timed_out=timed_out)
    if code == 0 and not timed_out:
        for n in todo:
            results[n] = (*_settle(project, wt, cfg, n, kind, job, picked[n], allow, baseline, n in upstream, True, text, started, fps[n],
                                   share, wait, False, False, heavy, together=True, original=(original or {}).get(n, "")), False, False)
    for n in failed:
        results[n] = (*_settle(project, wt, cfg, n, kind, job, picked[n], allow, baseline, n in upstream, False, text, started, fps[n],
                               share, wait, False, False, heavy, together=True), False, False)
        store.write_json(_before(project, n, kind, job, fps[n])[0], {"final": light, "text": results[n][1], "near": _near(wt, cfg, results[n][1])})
    return results


def run(project: Path, wt: Path, cfg: dict, name: str, kind: str, job: str = "", *, heavy: bool = False, changed=(),
        retry: bool = False, allow=(), baseline: bool = False, upstream: bool = False, original: str = "") -> tuple[bool, str, bool, bool]:
    """跑一个模块的构建（build）、整套测试（test）、快测（quick）、合入前完整检查（full）或静态检查（lint）。返回 (通过, 输出, 是不是跳过的, 是不是超时停掉或被系统结束的)。
    FACTORY_FINGERPRINT 是这个模块连同上游内容和这条命令的指纹：别的工作间构建过同样内容的，构建命令可以按它取回产物，不用重编；
    取不到、而改动影响不到它的，可以取 FACTORY_ORIGINAL（主分支上那份的指纹，没有就是 -）。
    heavy 是整批的：只用一部分构建通道、降低优先级，给工单的让路。changed 是这次要验的改动，命令从 FACTORY_CHANGED 指的文件里读得到；
    同一个作业上次没过的输出在 FACTORY_LAST_FAILURE 指的文件里。retry 是有意原样再跑（超时、不稳定），报表不算白跑。命令报告环境坏了的抛出 Stuck：让谁改代码都没用。
    同一个作业里同样的内容没过的，再来只重跑一次（测试独占着跑，过了是测试不稳定；编译和静态检查的错和机器忙不忙无关，不等独占；几十秒就没过的先不等独占，见 _alike），还没过就直接给上次的输出，不一遍遍地跑。
    模块配了测试报告（reports）的，测试跑完比用例：原来通过的用例少了或被跳过，算没过（allow 是工单写明要改的旧测试）；
    baseline 是每日检查在主分支上跑的，整套测试的用例记成以后比的依据。"""
    changed = _seen(cfg, name, kind, changed)
    if (hit := _skip(project, wt, cfg, name, kind, job, changed, allow, upstream)) is not None:
        return hit
    fp = fingerprint(wt, cfg, name, kind, changed)
    said, before = _before(project, name, kind, job, fp)
    moved = _unseen(wt, cfg, before) if before.get("final") else []
    if moved:
        before = {}
    if before.get("final"):
        store.write_json(_ran(project, wt, name, kind, job), before.get("ran") or [])
        store.write_json(_bad(project, wt, name, kind, job), before.get("bad") or {})
        return False, before["text"], True, False
    asked, retry = retry, retry or bool(before)
    if retry and (done := _again(project, wt, cfg, name, kind, job, fp, allow, heavy, baseline)) is not None:
        if done[0]:
            said.unlink(missing_ok=True)
            if before and not asked:
                records.add(project, step="flaky", module=name, kind=kind, job=job)
        else:
            store.write_json(said, {"final": True, "text": done[1], "near": _near(wt, cfg, done[1]), **_left(project, wt, name, kind, job)})
        return *done, False, False
    # 很快就没过、又看不出和机器忙有关的：先和别人一起再跑一次，输出一模一样就是真问题；不一样才等独占
    said_so = before.get("text", "")
    brisk = bool(before) and kind not in ("build", "lint") and before.get("seconds", BRISK) < BRISK and not _busy(said_so) and not _interrupted(cfg, 1, said_so)
    queued, limit = time.time(), cfg["modules"][name]["limit"] or records.limit(project, kind, name)
    log = store.state(project) / "logs" / f"{kind}-{name}-{job or 'manual'}.log"
    listing, failed = log.with_suffix(".changed"), log.with_suffix(".failed")
    store.write_text(listing, "".join(f"{f}\n" for f in sorted(changed)))
    # 只有快测和完整检查拿改动清单：整套测试（test）要跑全，它的通过记录是每日兜底跳过的依据，按改动挑着跑的话兜底就失效了
    env = {**os.environ, "FACTORY_FINGERPRINT": fp, "FACTORY_MODULE": name, "FACTORY_ROOT": str(wt),
           "FACTORY_CPUS": str(max(1, (os.cpu_count() or 1) // channels.BUILD_LANES)), "FACTORY_ROLE": "upstream" if upstream else "verify",
           "FACTORY_ORIGINAL": original or "-",
           **({"FACTORY_CHANGED": str(listing)} if kind in PICKED else {}),
           **({"FACTORY_LAST_FAILURE": str(failed)} if failed.is_file() else {})}
    if kind == "build":     # 构建到一半没过，产物可能半新半旧：先作废记录，成功了再记
        store.write_json(_products(wt), {k: v for k, v in (store.read_json(_products(wt)) or {}).items() if k != name})
    light = kind == "lint" and not cfg["modules"][name]["heavy_lint"]     # 静态检查不构建，不排队；要类型信息、和构建一样重的（tsc 这类）照样排
    with channels.reading(project, job) if light else channels.build(project, job, heavy, alone=not brisk and (asked or retry and kind not in ("build", "lint")), seconds=records.expected(project, kind, name), memory=_containers(project, cfg, [name], kind, wt, job, listing)) as lane:
        env["FACTORY_LANE"] = str(channels.BUILD_LANES if lane is None else lane)       # 同时跑的构建各自一个号，测试拿它错开端口和库名；不排队的静态检查另一个号
        _turn([name], kind)
        started = time.time()
        code, seconds, timed_out = execute(project, job, cfg["modules"][name][kind], wt / cfg["modules"][name]["path"], env, limit, log,
                                           own=wt, heavy=heavy)
        forget(wt)
    text = log.read_text(encoding="utf-8", errors="replace")
    broken(cfg["modules"][name][kind], wt, wt / cfg["modules"][name]["path"], code, text, f"模块 {name} 的{LABEL[kind]}命令")     # 环境坏了的不记成没过
    cut = timed_out or code in KILLED or code != 0 and any(w in text for w in cfg["interrupted"])
    timed_out = cut or _interrupted(cfg, code, text)
    ok, text = _settle(project, wt, cfg, name, kind, job, changed, allow, baseline, upstream, code == 0, text, started, fp,
                       seconds, round(started - queued), timed_out, retry, heavy, original=original, cut=cut)
    if ok:
        failed.unlink(missing_ok=True)
        said.unlink(missing_ok=True)
        if before and not asked:
            records.add(project, step="flaky", module=name, kind=kind, job=job)
        if moved:       # 只有这些文件变了就过了：检查读了它们，提醒登记
            records.add(project, step="unseen", module=name, kind=kind, job=job, files=moved[:FEW])
    else:
        shutil.copy(log, failed)
        if brisk and (timed_out or not _alike(said_so, text)):
            said.unlink(missing_ok=True)
            return run(project, wt, cfg, name, kind, job, heavy=heavy, changed=changed, allow=allow, baseline=baseline, retry=True, upstream=upstream, original=original)
        if not timed_out and code != 0:     # 命令过了、只是用例比原来少的不记：工单补写了要改的旧测试，再验就过
            store.write_json(said, {"final": retry or light, "text": text, "seconds": seconds, "near": _near(wt, cfg, text), **_left(project, wt, name, kind, job)})
    return ok, text, False, timed_out
