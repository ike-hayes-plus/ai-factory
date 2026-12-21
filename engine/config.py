"""读项目的 factory.toml：有哪些模块、模块间的依赖、各自的命令（规格 5.3）。"""
import tomllib
from pathlib import Path


MODELS = {"strong": "opus", "cheap": "sonnet"}      # 默认：需求、架构、评审、挑漏用强的，开发用省的（规格第 3 节）


TOP = {"main", "modules", "models", "run", "push", "after_merge", "protected", "global_files"}
MODULE = {"path", "deps", "build", "test", "quick", "lint", "role", "limit"}


def load(root: Path) -> dict:
    """读出来并查一遍：拼错的键、缺的路径、没声明的依赖、成环的依赖，都在这里报出来，不等跑到一半才崩。"""
    raw = tomllib.loads((Path(root) / "factory.toml").read_text(encoding="utf-8"))
    problems = [f"不认识的配置项 {k}" for k in sorted(set(raw) - TOP)]
    for name, m in raw.get("modules", {}).items():
        problems += [f"模块 {name} 不认识的配置项 {k}" for k in sorted(set(m) - MODULE)]
        problems += [f"模块 {name} 没写 path"] if not m.get("path") else []
    if problems:
        raise ValueError("factory.toml：" + "；".join(problems))
    modules = {name: {"path": m["path"].strip("/"), "deps": list(m.get("deps", [])), "build": m.get("build", ""),
                      "test": m.get("test", ""), "quick": m.get("quick", ""), "lint": m.get("lint", ""),
                      "role": m.get("role", "backend"), "limit": int(m.get("limit", 0))}
               for name, m in raw.get("modules", {}).items()}
    for name, m in modules.items():
        missing = [d for d in m["deps"] if d not in modules]
        if missing:
            raise ValueError(f"factory.toml：模块 {name} 依赖的 {missing} 没有声明")
    loop = _cycle(modules)
    if loop:
        raise ValueError(f"factory.toml：模块依赖成环：{' → '.join(loop)}")
    return {"main": raw.get("main", "main"), "modules": modules, "models": {**MODELS, **raw.get("models", {})},
            "run": raw.get("run", ""), "push": bool(raw.get("push", False)), "after_merge": raw.get("after_merge", ""),
            "protected": [str(p) for p in raw.get("protected", [])],
            "global_files": [str(p).strip("/") for p in raw.get("global_files", [])]}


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


def is_global(cfg: dict, path: str) -> bool:
    """项目声明的、影响全部模块的文件（根构建配置这类）。"""
    return any(path == g or path.startswith(g + "/") for g in cfg["global_files"])


def owner(cfg: dict, path: str) -> str | None:
    """文件属于哪个模块；模块目录有嵌套时取最深的。不属于任何模块的（文档、根目录文件）返回 None。"""
    hits = [n for n, m in cfg["modules"].items() if path == m["path"] or path.startswith(m["path"] + "/")]
    return max(hits, key=lambda n: len(cfg["modules"][n]["path"])) if hits else None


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
