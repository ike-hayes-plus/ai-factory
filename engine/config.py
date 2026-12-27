"""读项目的 factory.toml：有哪些模块、模块间的依赖、各自的命令（规格 5.3）。"""
import fnmatch
import os
import json
import re
import subprocess
import tomllib
from pathlib import Path


# 主目录下不许读的：凭据、登录信息、浏览器数据。~/.m2/settings.xml、~/.npmrc、~/.docker 构建要用，不在里面（结构 7.11 写着剩下的口子）
SECRETS = (".ssh", ".aws", ".gnupg", ".azure", ".kube", ".config/gh", ".config/gcloud", ".claude", ".netrc", ".git-credentials",
           "Library/Keychains", "Library/Cookies", "Library/Application Support/Google/Chrome", "Library/Application Support/Firefox",
           "Library/Safari")
STARTUP = (".gitconfig", ".config/git", ".zshrc", ".zshenv", ".zprofile", ".zlogin", ".bashrc", ".bash_profile", ".profile", ".config/fish",
           ".local/bin", "bin", "Library/LaunchAgents")       # 用户登录、开终端、跑 git 时会照着执行的位置：项目命令写得了就能逃出沙箱
WRITABLE = ("Library", "go")        # 主目录下，除了点开头的，还有这几个是各种工具放缓存和数据的；其余的（文档、别的仓库）项目命令不许写
# 引擎跑 git 都用这个：不执行项目的钩子。钩子放在工作间里的（core.hooksPath 写相对路径），开发改得了，引擎又在沙箱外
GIT = ("git", "-c", "core.hooksPath=/dev/null", "-c", "core.fsmonitor=false")
MODELS = {"strong": "opus", "cheap": "sonnet"}      # 默认：需求、架构、评审、挑漏、核对规则用强的，开发用省的（结构 7.10）


TOP = {"main", "modules", "models", "run", "push", "after_merge", "protected", "scope", "runtime", "not_secret", "docs_index",
       "ignore", "affected", "common_names", "together", "prebuild", "uses", "limits", "rules_files",
       "remote", "env", "setup", "discover", "containers", "read", "rules", "numbers", "defaults", "lookup", "interrupted", "pages"}
STEPS = {"lint", "build", "test", "quick", "full"}        # 能几个模块合成一次调用的步骤
USES = {"project", "version", "modules"}
RULES = {"paths", "file", "for"}
READERS = {"code", "review", "design"}         # 规则给谁看：写代码的、评审的、做设计的
RULES_LONG = 6000       # 一份规则超过这么多字符就提醒精简：又长又全的，写代码的抓不住重点，每张工单都多花额度
LIMITS = {"run", "scope", "after_merge"}       # 评审运行项目、范围和下游和整理命令、合入后命令最长跑几秒
MODULE = {"path", "deps", "used_by", "build", "test", "quick", "full", "lint", "role", "limit", "checks", "reports", "desc", "inputs", "sync", "sync_files",
          "heavy_lint", "lint_alone", "container_memory", "container_if", "business", "one", "again", "daily"}


class Missing(ValueError):
    """主分支上还没有 factory.toml。和写了却读不懂的分开。"""


def committed(project: Path) -> dict:
    """主分支上已经提交的配置。用户改到一半、还没提交的不算，主目录停在别的分支上时那个分支的也不算：工作间从主分支拉，派活也按它。
    主分支叫什么写在配置里：先按主目录当前的读出名字，再读主分支上的。"""
    show = lambda rev: subprocess.run([*GIT, "show", f"{rev}:factory.toml"], cwd=project, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
    p = show("HEAD")
    p = show(parse(p.stdout)["main"] if p.returncode == 0 else "main")      # 主目录停在没有配置的分支上：按默认的主分支名找
    if p.returncode != 0:
        raise Missing(f"factory.toml 还没提交到主分支：{p.stderr.strip()[-200:]}")
    cfg = parse(p.stdout)
    kind = lambda path: subprocess.run([*GIT, "cat-file", "-t", f"{cfg['main']}:{path}"], cwd=project, stdout=subprocess.PIPE,
                                       stderr=subprocess.DEVNULL, text=True).stdout.strip()
    if missing := [f"{n}（{m['path']}）" for n, m in cfg["modules"].items() if m["path"] and kind(m["path"]) != "tree"]:
        raise ValueError("factory.toml：这些模块的目录在主分支上不存在：" + "、".join(missing))
    if missing := [v["file"] for v in cfg["rules"] if kind(v["file"]) != "blob"]:
        raise ValueError("factory.toml：[[rules]] 写的这些规则文件在主分支上不存在：" + "、".join(missing))
    return cfg


def unlisted(text: str, fresh: str) -> str:
    """fresh（需求新加的模块段）里 factory.toml 还没有的那些段：已经写进去的不再接一遍，同名的段写两次就读不通了。"""
    known = set(tomllib.loads(text).get("modules", {}))
    parts = re.split(r"(?m)^(?=[ \t]*\[\s*modules\s*\.)", fresh)
    return "".join(p for p in parts if set(tomllib.loads(p).get("modules", {})) - known)


def load(root: Path, fresh: str = "") -> dict:
    """读工作间（或测试里给的目录）里的配置。模块目录写错（不存在）的报出来：不然它的文件全变成不属于模块的，每批都问要不要验全部。
    fresh 是需求确认时同意新加、还没写进 factory.toml 的模块：目录已经建出来的算上，写它的那张工单当场就验得到。"""
    text = (Path(root) / "factory.toml").read_text(encoding="utf-8")
    cfg = parse(text)
    if fresh := unlisted(text, fresh):
        known, cfg = set(cfg["modules"]), parse(text + "\n" + fresh)
        gone = {n for n, m in cfg["modules"].items() if n not in known and not (Path(root) / m["path"]).is_dir()}
        cfg["modules"] = {n: {**m, "deps": [d for d in m["deps"] if d not in gone]} for n, m in cfg["modules"].items() if n not in gone}
    if missing := [f"{n}（{m['path']}）" for n, m in cfg["modules"].items() if m["path"] and not (Path(root) / m["path"]).is_dir()]:
        raise ValueError("factory.toml：这些模块的目录不存在：" + "、".join(missing))
    cfg["_root"] = str(root)        # stray 要看目录里有没有构建清单
    return cfg


def folder(path) -> str:
    """模块目录的统一写法：空、"." 是整个仓库，记成空串。"""
    return "" if str(path).strip("/") in ("", ".") else str(path).strip("/")


def parse(text: str) -> dict:
    """读出来并查一遍：拼错的键、缺的路径、没声明的依赖、成环的依赖，都在这里报出来，不等跑到一半才崩。"""
    try:
        raw = tomllib.loads(text)
    except tomllib.TOMLDecodeError as e:
        raise ValueError(f"factory.toml 写得不对：{e}") from e
    problems = [f"不认识的配置项 {k}" for k in sorted(set(raw) - TOP)]
    for table, keys in (("together", STEPS), ("models", set(MODELS)), ("defaults", MODULE - {"path", "deps", "used_by"})):
        if (extra := set(raw.get(table, {})) - keys):
            problems.append(f"[{table}] 不认识的项：{'、'.join(sorted(extra))}，能写的：{'、'.join(sorted(keys))}")
    if not all(isinstance(p, str) and p.strip() for p in raw.get("numbers", {}).values()):
        problems.append("[numbers] 每项是 登记的文件或目录 = 编号前缀")
    raw["modules"] = {n: {**raw.get("defaults", {}), **m} for n, m in raw.get("modules", {}).items()}
    for name, m in raw.get("modules", {}).items():
        problems += [f"模块 {name} 不认识的配置项 {k}" for k in sorted(set(m) - MODULE)]
        problems += [f"模块 {name} 没写 path"] if not m.get("path") else []
    for u in raw.get("uses", []):
        if not isinstance(u, dict) or not u.get("project"):
            problems.append("[[uses]] 每项要写 project（用的那个项目的目录）")
        elif extra := set(u) - USES:
            problems.append(f"[[uses]] 不认识的项：{'、'.join(sorted(extra))}")
    for u in raw.get("uses", []):
        if isinstance(u, dict) and (bad := set(u.get("modules", [])) - set(raw.get("modules", {}))):
            problems.append(f"[[uses]] 的 modules 里有没声明的模块：{'、'.join(sorted(bad))}")
    for v in raw.get("rules", []):
        if (not isinstance(v, dict) or not v.get("paths") or not v.get("file") or set(v) - RULES or not isinstance(v.get("for", []), list)
                or set(v.get("for", [])) - READERS):
            problems.append("[[rules]] 每项写 paths（改到哪些路径）、file（规则文件），可选 for（给谁看：code、review、design，默认前两个）")
    if extra := set(raw.get("limits", {})) - LIMITS:
        problems.append(f"[limits] 不认识的项：{'、'.join(sorted(extra))}，能写的：{'、'.join(sorted(LIMITS))}")
    if raw.get("pages") and not raw.get("run"):
        problems.append("写了 pages 就要写 run：靠它把页面跑起来截图")
    if problems:
        raise ValueError("factory.toml：" + "；".join(problems))
    modules = {name: {"path": folder(m["path"]), "deps": list(m.get("deps", [])), "build": m.get("build", ""),
                      "test": m.get("test", ""), "quick": m.get("quick", ""), "full": m.get("full", ""), "lint": m.get("lint", ""), "one": str(m.get("one", "")), "again": str(m.get("again", "")),
                      "role": m.get("role", "backend"), "limit": int(m.get("limit", 0)), "checks": bool(m.get("checks", False)),
                      "reports": str(m.get("reports", "")), "desc": str(m.get("desc", "")),
                      "inputs": [str(p) for p in m.get("inputs", [])], "sync": str(m.get("sync", "")),
                      "sync_files": [str(p) for p in m.get("sync_files", [])], "heavy_lint": bool(m.get("heavy_lint", False)), "daily": bool(m.get("daily", False)), "container_memory": float(m.get("container_memory", 0)), "container_if": str(m.get("container_if", "")), "lint_alone": bool(m.get("lint_alone", False)), "business": bool(m.get("business", False)),
                      # 没用 [defaults] 里那条、写了自己的命令的步骤：和别的模块不是一种工具，不合进 [together]
                      "alone": [k for k in sorted(STEPS) if raw.get("defaults", {}).get(k) and m.get(k) != raw["defaults"][k]]}
               for name, m in raw.get("modules", {}).items()}
    for name, m in raw.get("modules", {}).items():      # 新加的模块自己说谁用它：不用去改那些模块的段
        if missing := [u for u in m.get("used_by", []) if u not in modules]:
            raise ValueError(f"factory.toml：模块 {name} 的 used_by 里的 {missing} 没有声明")
        for u in m.get("used_by", []):
            modules[u]["deps"] += [name] if name not in modules[u]["deps"] else []
    for name, m in modules.items():
        missing = [d for d in m["deps"] if d not in modules]
        if missing:
            raise ValueError(f"factory.toml：模块 {name} 依赖的 {missing} 没有声明")
    loop = _cycle(modules)
    if loop:
        raise ValueError(f"factory.toml：模块依赖成环：{' → '.join(loop)}")
    return {"main": raw.get("main", "main"), "modules": modules, "models": {**MODELS, **raw.get("models", {})},
            "run": raw.get("run", ""), "push": bool(raw.get("push", False)), "after_merge": raw.get("after_merge", ""),
            "protected": [str(p) for p in raw.get("protected", [])], "scope": raw.get("scope", ""), "runtime": raw.get("runtime", ""), "docs_index": str(raw.get("docs_index", "")),
            "ignore": [str(p) for p in raw.get("ignore", [])], "pages": [str(p) for p in raw.get("pages", [])], "affected": str(raw.get("affected", "")),
            "interrupted": [str(w) for w in raw.get("interrupted", []) if str(w).strip()],
            "common_names": [str(w) for w in raw.get("common_names", [])],
            "together": {k: str(v) for k, v in raw.get("together", {}).items() if v},
            "prebuild": bool(raw.get("prebuild", True)),
            "uses": [{"project": str(u["project"]), "version": str(u.get("version", "")), "modules": [str(m) for m in u.get("modules", [])]}
                     for u in raw.get("uses", []) if isinstance(u, dict) and u.get("project")],
            "limits": {k: int(v) for k, v in raw.get("limits", {}).items()},
            "rules_files": [str(p) for p in raw.get("rules_files", [])],
            "numbers": {str(p).strip("/"): str(v) for p, v in raw.get("numbers", {}).items()},
            "read": [str(p) for p in raw.get("read", [])],
            "rules": [{"paths": [str(p) for p in v["paths"]], "file": str(v["file"]), "for": list(v.get("for") or ("code", "review"))} for v in raw.get("rules", [])],
            "remote": str(raw.get("remote", "origin")), "env": {str(k): str(v) for k, v in raw.get("env", {}).items()},
            "setup": str(raw.get("setup", "")), "containers": bool(raw.get("containers", False)), "discover": str(raw.get("discover", "")), "lookup": str(raw.get("lookup", "")),
            "not_secret": [str(p) for p in raw.get("not_secret", [])]}


def _cycle(modules: dict) -> list[str]:
    """找一个依赖环，没有返回空。"""
    state: dict[str, int] = {}      # 1 正在走，2 走完了

    def walk(n: str, path: list[str]) -> list[str]:
        state[n] = 1
        for d in modules[n]["deps"]:
            if state.get(d) == 1:
                return path[path.index(d):] + [d] if d in path else [n, d]
            if not state.get(d):
                found = walk(d, path + [d])
                if found:
                    return found
        state[n] = 2
        return []

    for n in sorted(modules):
        if not state.get(n):
            found = walk(n, [n])
            if found:
                return found
    return []


TEST_FILE = re.compile(r"(^|/)(tests?|__tests__|spec)/|(^|/)(test_[^/]*|conftest\.py)$|(Test|Tests|IT|_test|_unittest|_spec|\.test|\.spec|\.cy|\.e2e)\.[^/.]+$")       # 测试文件
DATA = re.compile(r"\.(xml|json|toml|ya?ml|ini|cfg|conf|properties|lock|txt|csv|sql|html|css|scss|less|snap)$", re.I)       # 数据和配置，不是代码
DOCS = (".md", ".rst", ".adoc", ".png", ".jpg", ".jpeg", ".gif", ".svg")
PAPERS = ("factory/requirements/", "factory/design/", "factory/skills/")       # 工厂写的需求、设计和项目自带的职责说明
DECISIONS = "factory/decisions.json"       # 用户定下的、以后都算数的事（decisions.py）
OWN = ("factory.toml", ".gitignore")       # 工厂自己的配置（命令算在指纹里）、忽略规则（只影响哪些文件算进来）


def matches(path: str, patterns) -> bool:
    """路径落在这些目录里，或合这些通配符（* 不跨目录，** 跨任意层）。"""
    return any(path == p.rstrip("/") or path.startswith(p.rstrip("/") + "/") or _glob(path.split("/"), p.split("/")) for p in patterns)


def idle(cfg: dict, files: list[str]) -> list[str]:
    """配置里写了、主分支上却一个文件都对不上的路径：多半写错了，保护和规则其实没生效。"""
    said = [("protected", p) for p in cfg["protected"]] + [("ignore", p) for p in cfg["ignore"]] + [("not_secret", p) for p in cfg["not_secret"]] + [("pages", p) for p in cfg["pages"]]
    said += [(f"模块 {n} 的 {k}", p) for n, m in cfg["modules"].items() for k in ("inputs", "sync_files") for p in m[k]]
    said += [("[[rules]] 的 paths", p) for v in cfg["rules"] for p in v["paths"]] + [("[[rules]] 的 file", v["file"]) for v in cfg["rules"]]
    said += [("[numbers]", p) for p in cfg["numbers"]] + [("rules_files", p) for p in cfg["rules_files"]]
    return [f"{where}：{p}" for where, p in dict.fromkeys(said) if not any(matches(f, [p]) for f in files)]


def reaches(allowed, patterns, files) -> bool:
    """允许改的路径（文件或目录）里，会不会改到合这些通配符的文件。files 是已有的文件。目录里有这种文件、或通配符写明了管这个目录的算会；
    目录里还没有代码（空的、只有说明文档），不知道会写什么，通配符可能落在里面的都算会。"""
    def folder(p: str) -> str:      # 通配符前面写死的目录
        head = re.split(r"[*?\[]", p)[0]
        return p.rstrip("/") if head == p else head.rpartition("/")[0]
    fixed, known = [folder(p) for p in patterns], set(files)
    for a in ("" if a.strip("/") == "." else a.strip("/") for a in allowed):
        if matches(a, patterns):
            return True
        if a in known:
            continue
        under = [f for f in files if not a or f.startswith(a + "/")]
        if any(matches(f, patterns) for f in under) or any(f and (not a or f.startswith(a + "/")) for f in fixed):
            return True
        if not under and "." in a.rsplit("/", 1)[-1]:       # 还没建的文件：只看它自己合不合
            continue
        if any(f and (a == f or a.startswith(f + "/")) for f in fixed) or "" in fixed and not [f for f in under if not f.lower().endswith(DOCS)]:
            return True
    return False


def _glob(parts: list[str], pattern: list[str]) -> bool:
    if not pattern:
        return not parts
    if pattern[0] == "**":
        return any(_glob(parts[i:], pattern[1:]) for i in range(len(parts) + 1))
    return bool(parts) and fnmatch.fnmatchcase(parts[0], pattern[0]) and _glob(parts[1:], pattern[1:])


def users(cfg: dict, path: str) -> set[str]:
    """改了这个文件要验的模块：它所在的模块；不在模块里的，把它当输入的模块（inputs、sync_files）。"""
    n = owner(cfg, path)
    return {n} if n else {m for m, v in cfg["modules"].items() if _inputs(v) and matches(path, _inputs(v))}


def _inputs(m: dict) -> list[str]:
    """模块目录以外、算这个模块输入的文件：声明的 inputs，加它的整理命令写的 sync_files（根目录的锁文件这类）。"""
    return m["inputs"] + m.get("sync_files", [])


LICENSE = re.compile(r"(^|/)(license|licence|copying|notice)([-_.](mit|apache|bsd|gpl|lgpl|mpl)[-.\d]*)?(\.txt)?$", re.I)


def paper(path: str) -> bool:
    """工厂写的需求、设计文档，用户定下的事；这些目录里的代码和数据照算。"""
    return path == DECISIONS or path.startswith(PAPERS) and path.lower().endswith(DOCS)


def note(path: str) -> bool:
    """说明文档、图片、许可证：改了不影响任何模块。"""
    return path.lower().endswith(DOCS) or bool(LICENSE.search(path))


CASE = re.compile(r"(^|/)(test_[^/]*|[^/]*(Test|Tests|IT|_test|_spec))\.[^/.]+$")      # 名字像测试用例的：还得放在测试目录里才算
CASE_ANYWHERE = re.compile(r"(_test\.go|\.(test|spec|cy|e2e)\.[^/.]+)$")      # 放在哪都是测试用例的
HELPER = re.compile(r"abstract|(?<!data)base|util|helper|support|fixture|common|mock|stub", re.I)     # 测试的基类、工具：别的模块可能在用


def case(cfg: dict, name: str, path: str) -> bool:
    """这个文件是模块 name 自己的测试用例，下游用不到：改了它，下游不用重来。拿不准的一律不算：测试目录里的工具、基类、数据
    （下游可能经测试包引用），主代码里名字像测试的（@SliceTest、LoadTest）。"""
    rest = path[len(cfg["modules"][name]["path"]):].lstrip("/")
    if HELPER.search(rest.rsplit("/", 1)[-1]) or DATA.search(rest) or "main" in rest.split("/")[:-1]:
        return False
    return bool(CASE_ANYWHERE.search(rest) or CASE.search(rest) and re.search(r"(^|/)(tests?|__tests__|spec)/", rest))


UNITS = ("pom.xml", "build.gradle", "build.gradle.kts", "package.json", "pyproject.toml", "Cargo.toml", "go.mod")      # 有它的目录自己是一个构建单元


def stray(cfg: dict, path: str) -> bool:
    """没登记成模块的构建单元自己的测试（登记漏了的、示例工程的）：登记了的模块构建、测试都用不到它，把它们全验一遍也验不到它。
    只认最近的构建单元；它下面还有登记了的模块的不算（根目录、父目录的公共测试代码，下面的模块可能在用），
    整个单元就叫 tests 这类的也不算（多半是给别人用的测试工具）。主代码和构建清单不算：登记了的模块可能依赖它。
    只有从工作间读的配置（load）判断得了，别的照旧从严。"""
    if not cfg.get("_root") or not TEST_FILE.search(path) or owner(cfg, path) is not None:
        return False
    known, unit = cfg.setdefault("_units", {}), path
    while "/" in unit:
        unit = unit.rsplit("/", 1)[0]
        if unit not in known:
            known[unit] = any((Path(cfg["_root"]) / unit / f).is_file() for f in UNITS)
        if known[unit]:
            return bool(TEST_FILE.search(path[len(unit) + 1:])) and not any(m["path"].startswith(unit + "/") for m in cfg["modules"].values())
    return False


def shared(cfg: dict, path: str, owned: bool = True) -> bool:
    """不属于任何模块、又不是文档的文件（根构建配置、共用的质量规则这类）：可能影响全部模块，影响到哪些程序判断不了。
    默认从严：没声明成模块的都算，免得改坏了没人验。工厂写的需求和设计文档（PAPERS）不算；
    项目声明了不影响任何模块的（ignore，比如 .github/、只给人用的脚本）、只影响某几个模块的（模块的 inputs）不算；
    没登记的构建单元自己的测试（stray）也不算。"""
    return ((not owned or owner(cfg, path) is None) and not note(path) and not paper(path)
            and path not in OWN and not matches(path, cfg.get("ignore", []))
            and not any(_inputs(m) and matches(path, _inputs(m)) for m in cfg["modules"].values())
            and not stray(cfg, path))


def _index(cfg: dict) -> dict[str, str]:
    """模块目录 → 模块名。同一份配置只建一次。"""
    cached = cfg.get("_paths")
    if cached is None or len(cached) != len(cfg["modules"]):
        cached = cfg["_paths"] = {m["path"]: n for n, m in cfg["modules"].items()}
    return cached


def missed(cfg: dict, found) -> dict[str, list[str]]:
    """构建工具说有、factory.toml 漏登记的依赖：模块 → 漏了哪些。只管两边都登记了的模块；加上会成环的不加（只供测试用的互相引用），照旧由每日对照报出来。"""
    if not isinstance(found, dict) or not all(isinstance(v, dict) for v in found.values()):
        return {}
    mine, out = {m["path"]: n for n, m in cfg["modules"].items()}, {}
    deps = {n: {"deps": list(m["deps"])} for n, m in cfg["modules"].items()}
    for v in found.values():
        name = mine.get(folder(v.get("path", "")))
        for d in sorted({mine.get(folder(found[d].get("path", ""))) for d in v.get("deps", []) if d in found} - {None, name}) if name else ():
            if d not in deps[name]["deps"]:
                deps[name]["deps"].append(d)
                if _cycle(deps):
                    deps[name]["deps"].remove(d)
                else:
                    out.setdefault(name, []).append(d)
    return out


def with_deps(text: str, more: dict[str, list[str]]) -> str:
    """把漏登记的依赖写进 factory.toml 的文字里，别的一个字不动。"""
    for name, extra in more.items():
        head = re.search(rf'^\[modules\.(?:"{re.escape(name)}"|{re.escape(name)})\][^\n]*\n', text, re.M)
        if not head:
            raise ValueError(f"factory.toml 里找不到 [modules.{name}] 这一段")
        end = m.start() if (m := re.compile(r"^\[", re.M).search(text, head.end())) else len(text)
        body = text[head.end():end]
        old = re.search(r"^deps\s*=\s*\[[^\]]*\]", body, re.M)
        had = tomllib.loads(old[0])["deps"] if old else []
        line = f"deps = {json.dumps(had + [d for d in extra if d not in had], ensure_ascii=False)}"
        text = text[:head.end()] + (body[:old.start()] + line + body[old.end():] if old else f"{line}\n{body}") + text[end:]
    parse(text)
    return text


def compare(cfg: dict, found) -> list[str]:
    """构建工具说的模块和依赖（discover 命令的输出：{"模块名": {"path": "目录", "deps": [...]}}）和 factory.toml 对不上的地方。
    只按目录对：名字可以不同。只报不改：抄错了指纹和上下游跟着错，改不改由用户定。"""
    if not isinstance(found, dict) or not all(isinstance(v, dict) for v in found.values()):
        return ["discover 的输出不是 {模块名: {path, deps}}"]
    mine = {m["path"]: n for n, m in cfg["modules"].items()}
    theirs = {folder(v.get("path", "")): k for k, v in found.items()}
    out = [f"构建工具有模块 {theirs[p]}（{p or '.'}），factory.toml 里没有" for p in sorted(set(theirs) - set(mine))]
    out += [f"factory.toml 的模块 {mine[p]}（{p or '.'}），构建工具里没有" for p in sorted(set(mine) - set(theirs))]
    for p in sorted(set(mine) & set(theirs)):
        said = {mine.get(folder(found[d].get("path", "")), d) for d in found[theirs[p]].get("deps", []) if d in found}
        if said != set(cfg["modules"][mine[p]]["deps"]):
            out.append(f"模块 {mine[p]} 的依赖：factory.toml 写的是 {sorted(cfg['modules'][mine[p]]['deps'])}，构建工具说的是 {sorted(said)}")
    return out


def producers(project: Path, cfg: dict | None = None) -> list[Path]:
    """这个项目读得到谁装进本机仓库的构件：它自己，加 [[uses]] 里的项目（相对本项目目录写的按本项目目录算）。"""
    try:
        cfg = cfg or load(project)
    except (OSError, ValueError):
        cfg = {"uses": []}
    return [Path(project).resolve()] + [(Path(project) / u["project"]).resolve() for u in cfg["uses"]]


def _inside(child: str, parent: str) -> bool:
    return child == parent or child.startswith(parent.rstrip(os.sep) + os.sep)


def secret(path: str) -> bool:
    """在不许读的目录（SECRETS）里：沙箱里的项目命令打不开它。"""
    home = os.path.realpath(Path.home())
    return any(_inside(os.path.realpath(path), os.path.join(home, s)) for s in SECRETS)


def readable(project: Path, cfg: dict) -> list[str]:
    """会话在工作间以外还能读的目录（read）：依赖的平台的文档、解开的依赖源码这类，返回真实路径。
    会读到凭据、工厂状态目录或磁盘根的不许声明：目录里的东西会话都搜得到，写宽了等于没有护栏。"""
    out, home = [], os.path.realpath(Path.home())
    for p in cfg["read"]:
        real = os.path.realpath(Path(project) / Path(p).expanduser())
        if _inside(home, real) or secret(real) or any(_inside(os.path.join(home, s), real) for s in SECRETS) or ".factory" in real.split(os.sep) or os.path.isdir(os.path.join(real, ".factory")):
            raise ValueError(f"factory.toml：read 里的 {p} 会让会话读到凭据或工厂的状态目录，写到具体的资料目录")
        out.append(real)
    return out


def used(project: Path, cfg: dict) -> list[dict]:
    """[[uses]] 的每一项，加上那个项目的目录、名字（目录名）和它上次装出构件的记号（合入后命令成功时写的）。"""
    out = []
    for u in cfg["uses"]:
        where = (Path(project) / u["project"]).resolve()
        try:
            stamp = (where / ".factory" / "published").read_text().strip()
        except OSError:
            stamp = ""
        out.append({**u, "path": where, "name": where.name, "stamp": stamp, "modules": u["modules"] or list(cfg["modules"])})
    return out


MAP_LIMIT = 30      # 模块比这多的，地图只细列这次涉及的模块和它们的上下游，别的只列名字


def overview(cfg: dict, roles: bool = False, focus=()) -> str:
    """交给会话的项目地图：模块、目录、一句话说明，文档索引在哪。会话照它按需去读，不用先把仓库扫一遍。
    focus 是这次涉及的模块：模块很多时只细列它们和上下游，提示不随模块数涨。"""
    near = set(focus) | upstream(cfg, set(focus)) | downstream(cfg, set(focus)) if focus and len(cfg["modules"]) > MAP_LIMIT else set(cfg["modules"])
    lines = [f"- {n}：{m['path'] or '.'}" + (f"（{m['role']}）" if roles else "") + (f" —— {m['desc']}" if m["desc"] else "")
             for n, m in cfg["modules"].items() if n in near]
    if rest := [n for n in cfg["modules"] if n not in near]:
        lines.append(f"- 其余 {len(rest)} 个模块（和这次的需求不相邻，要看再查 factory.toml）：{'、'.join(rest)}")
    index = cfg.get("docs_index")
    return "项目的模块：\n" + "\n".join(lines) + (f"\n\n文档索引在 {index}" if index else "")


def owner(cfg: dict, path: str) -> str | None:
    """文件属于哪个模块；模块目录有嵌套时取最深的。不属于任何模块的（文档、根目录文件）返回 None。
    从文件往上逐级查目录：耗时只和目录深度有关，和模块多少无关（大仓库每个文件都要问一次）。"""
    index, p = _index(cfg), path
    while True:
        if p in index:
            return index[p]
        if not p:
            return None
        p = p.rsplit("/", 1)[0] if "/" in p else ""


def downstream(cfg: dict, names: set[str]) -> set[str]:
    """这些模块，加上直接或间接依赖它们的模块。"""
    out = set(names)
    while True:
        more = {n for n, m in cfg["modules"].items() if n not in out and out & set(m["deps"])}
        if not more:
            return out
        out |= more


def upstream(cfg: dict, names: set[str]) -> set[str]:
    """这些模块直接或间接依赖的模块，不含它们自己。"""
    out, todo = set(), list(names)
    while todo:
        for d in cfg["modules"][todo.pop()]["deps"]:
            if d not in out:
                out.add(d)
                todo.append(d)
    return out - set(names)


def ordered(cfg: dict, names: set[str]) -> list[str]:
    """被依赖的排前面。"""
    done: list[str] = []

    def visit(n: str) -> None:
        if n not in done:
            for d in cfg["modules"][n]["deps"]:
                visit(d)
            done.append(n)

    for n in sorted(cfg["modules"]):
        visit(n)
    return [n for n in done if n in names]
