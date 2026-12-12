#!/usr/bin/env python3
"""AI 研发工厂统一画像解析、运行时探测与门禁校验助手（纯标准库实现）"""

from __future__ import annotations

import json
import os
import re
import shlex
import shutil
import subprocess
import sys
from pathlib import Path
from typing import Any


def _strip_comment(line: str) -> str:
    in_single = False
    in_double = False
    escaped = False
    for i, ch in enumerate(line):
        if escaped:
            escaped = False
            continue
        if ch == "\\" and in_double:
            escaped = True
            continue
        if ch == "'" and not in_double:
            in_single = not in_single
        elif ch == '"' and not in_single:
            in_double = not in_double
        elif ch == "#" and not in_single and not in_double:
            if i == 0 or line[i - 1].isspace():
                return line[:i].rstrip()
    return line.rstrip()


def _parse_scalar(val: str) -> Any:
    s = val.strip()
    if s in ("", "null", "~", "None"):
        return None
    if s == "true":
        return True
    if s == "false":
        return False
    if s == "[]":
        return []
    if s == "{}":
        return {}
    if s.startswith("[") and s.endswith("]"):
        return _parse_inline_list(s[1:-1])
    if (s.startswith('"') and s.endswith('"')) or (s.startswith("'") and s.endswith("'")):
        if s.startswith('"'):
            try:
                return json.loads(s)
            except Exception:
                return s[1:-1]
        return s[1:-1].replace("''", "'")
    if re.fullmatch(r"-?\d+", s):
        try:
            return int(s)
        except ValueError:
            pass
    return s


def _parse_inline_list(inner: str) -> list[Any]:
    items: list[Any] = []
    cur: list[str] = []
    in_single = False
    in_double = False
    escaped = False
    for ch in inner:
        if escaped:
            cur.append(ch)
            escaped = False
            continue
        if ch == "\\" and in_double:
            cur.append(ch)
            escaped = True
            continue
        if ch == "'" and not in_double:
            in_single = not in_single
            cur.append(ch)
        elif ch == '"' and not in_single:
            in_double = not in_double
            cur.append(ch)
        elif ch == "," and not in_single and not in_double:
            token = "".join(cur).strip()
            if token:
                items.append(_parse_scalar(token))
            cur = []
        else:
            cur.append(ch)
    tail = "".join(cur).strip()
    if tail:
        items.append(_parse_scalar(tail))
    return items


def parse_yaml_text(text: str) -> Any:
    tokens: list[tuple[int, str]] = []
    for raw in text.splitlines():
        cleaned = _strip_comment(raw)
        if not cleaned.strip():
            continue
        indent = len(cleaned) - len(cleaned.lstrip(" "))
        tokens.append((indent, cleaned.strip()))

    if not tokens:
        return {}

    def parse_block(idx: int, min_indent: int) -> tuple[Any, int]:
        if idx >= len(tokens):
            return {}, idx
        indent, content = tokens[idx]
        if content.startswith("- "):
            return parse_list(idx, indent)
        return parse_dict(idx, indent)

    def parse_list(idx: int, list_indent: int) -> tuple[list[Any], int]:
        result: list[Any] = []
        while idx < len(tokens):
            indent, content = tokens[idx]
            if indent < list_indent or not content.startswith("- "):
                break
            if indent > list_indent:
                break
            item_str = content[2:].strip()
            # 形如 "- key: val" 的字典列表项
            m_kv = re.match(r"^([a-zA-Z0-9_.-]+)\s*:(?:\s+(.*))?$", item_str)
            if m_kv and not (item_str.startswith('"') or item_str.startswith("'")):
                item_dict: dict[str, Any] = {}
                k = m_kv.group(1)
                v_raw = m_kv.group(2)
                if v_raw is None or v_raw == "":
                    if idx + 1 < len(tokens) and tokens[idx + 1][0] > indent + 1:
                        sub_val, idx = parse_block(idx + 1, indent + 2)
                        item_dict[k] = sub_val
                    else:
                        item_dict[k] = None
                        idx += 1
                else:
                    item_dict[k] = _parse_scalar(v_raw)
                    idx += 1
                # 读取同属该列表项的后续缩进键
                if idx < len(tokens) and tokens[idx][0] > indent and not tokens[idx][1].startswith("- "):
                    extra, idx = parse_dict(idx, tokens[idx][0])
                    if isinstance(extra, dict):
                        item_dict.update(extra)
                result.append(item_dict)
            elif item_str == "":
                if idx + 1 < len(tokens) and tokens[idx + 1][0] > indent:
                    sub_val, idx = parse_block(idx + 1, indent + 1)
                    result.append(sub_val)
                else:
                    result.append(None)
                    idx += 1
            else:
                result.append(_parse_scalar(item_str))
                idx += 1
        return result, idx

    def parse_dict(idx: int, dict_indent: int) -> tuple[dict[str, Any], int]:
        result: dict[str, Any] = {}
        while idx < len(tokens):
            indent, content = tokens[idx]
            if indent < dict_indent or content.startswith("- "):
                break
            if indent > dict_indent:
                break
            m_kv = re.match(r"^([a-zA-Z0-9_.-]+)\s*:(?:\s*(.*))?$", content)
            if not m_kv:
                idx += 1
                continue
            k = m_kv.group(1)
            v_raw = (m_kv.group(2) or "").strip()
            if v_raw == "":
                if idx + 1 < len(tokens):
                    next_indent, next_content = tokens[idx + 1]
                    if next_indent > indent or (next_indent == indent and next_content.startswith("- ")):
                        sub_val, idx = parse_block(idx + 1, next_indent)
                        result[k] = sub_val
                        continue
                result[k] = None
                idx += 1
            else:
                result[k] = _parse_scalar(v_raw)
                idx += 1
        return result, idx

    parsed, _ = parse_block(0, 0)
    return parsed


def load_profile(root: Path) -> dict[str, Any]:
    path = root / ".ai-factory/project-profile.yaml"
    if not path.exists():
        return {}
    data = parse_yaml_text(path.read_text(encoding="utf-8"))
    return data if isinstance(data, dict) else {}


def _probe_cmd(cmd: list[str], pattern: str) -> str | None:
    if not shutil.which(cmd[0]):
        return None
    try:
        proc = subprocess.run(cmd, text=True, capture_output=True, timeout=10)
        text = (proc.stdout or "") + "\n" + (proc.stderr or "")
        m = re.search(pattern, text)
        return m.group(1) if m else None
    except Exception:
        return None


def cmd_detect_runtime(profile_path: Path) -> int:
    if not profile_path.exists():
        print(f"错误: 画像文件不存在: {profile_path}", file=sys.stderr)
        return 1

    detected = {
        "java_version": _probe_cmd(["java", "-version"], r'version\s+"([^"]+)"'),
        "maven_version": _probe_cmd(["mvn", "-v"], r"Apache Maven\s+([0-9][^\s]+)"),
        "node_version": _probe_cmd(["node", "-v"], r"v?([0-9]+\.[0-9]+\.[0-9]+)"),
        "mysql_version": _probe_cmd(["mysql", "--version"], r"(?:Ver|Distrib)\s+([0-9]+\.[0-9]+\.[0-9]+[^\s,]*)"),
    }

    lines = profile_path.read_text(encoding="utf-8").splitlines()
    out: list[str] = []
    in_runtime = False
    cur_tool: str | None = None
    cur_val: str | None = None

    for line in lines:
        stripped = line.strip()
        indent = len(line) - len(line.lstrip(" "))
        if indent == 0 and stripped.startswith("runtime:"):
            in_runtime = True
            cur_tool = None
            out.append(line)
            continue
        if in_runtime and indent == 0 and stripped and not stripped.startswith("#"):
            in_runtime = False
            cur_tool = None

        if in_runtime:
            m_tool = re.match(r"^\s{2}([a-z_]+):\s*$", line)
            if m_tool and m_tool.group(1) in detected:
                cur_tool = m_tool.group(1)
                cur_val = detected[cur_tool]
                out.append(line)
                continue
            if cur_tool and cur_val:
                if re.match(r"^\s{4}value:\s*null\b", line):
                    out.append(f'    value: "{cur_val}"')
                    continue
                if re.match(r'^\s{4}source:\s*"?pending_detection"?', line):
                    out.append('    source: "environment_detection"')
                    continue
                if re.match(r"^\s{4}verified:\s*false\b", line):
                    out.append("    verified: true")
                    continue
        out.append(line)

    profile_path.write_text("\n".join(out) + "\n", encoding="utf-8")
    found = {k: v for k, v in detected.items() if v}
    print(f"RUNTIME_DETECTED: {json.dumps(found, ensure_ascii=False)}")
    return 0


def _has_files(directory: Path, suffixes: tuple[str, ...]) -> bool:
    if not directory.is_dir():
        return False
    for p in directory.rglob("*"):
        if p.is_file() and p.suffix in suffixes and "node_modules" not in p.parts and "target" not in p.parts:
            return True
    return False


def _resolve_stack_cwd(root: Path, configured_root: str, build_files: tuple[str, ...], src_suffixes: tuple[str, ...]) -> tuple[Path | None, str | None]:
    sub = root / configured_root
    for bf in build_files:
        if (sub / bf).is_file():
            return sub, None
    for bf in build_files:
        if (root / bf).is_file():
            return root, None
    if _has_files(sub, src_suffixes):
        return None, f"检测到 {configured_root}/ 存在源码但缺少构建文件 {build_files}"
    return None, None


_SHELL_BUILTINS = {
    "cd",
    "echo",
    "printf",
    "true",
    "false",
    "export",
    "unset",
    "set",
    "test",
    "[",
    "source",
    ".",
    "exit",
    "return",
    "pwd",
}


def _extract_cmd_bins(cmd_str: str) -> list[str]:
    """从复合 shell 命令中提取每个子句主可执行文件名，跳过环境变量赋值与内建命令。"""
    lexer = shlex.shlex(cmd_str, posix=True, punctuation_chars=";&|")
    lexer.whitespace_split = True
    try:
        tokens = list(lexer)
    except ValueError:
        tokens = cmd_str.split()

    bins: list[str] = []
    expect_cmd = True
    for tok in tokens:
        if tok in (";", "&", "|", "&&", "||"):
            expect_cmd = True
            continue
        if not expect_cmd:
            continue
        if "=" in tok and not tok.startswith((".", "/")) and re.match(r"^[A-Za-z_][A-Za-z0-9_]*=", tok):
            continue
        if tok in ("env", "command", "nohup"):
            continue
        bins.append(tok)
        expect_cmd = False
    return bins


def _check_cmd_bins(cmd_str: str, cwd: Path, label: str) -> int:
    """校验待执行命令的主二进制是否存在且可执行；缺失时返回 exit 10 归类为环境故障。"""
    for bin_name in _extract_cmd_bins(cmd_str):
        if bin_name in _SHELL_BUILTINS:
            continue
        if "/" in bin_name:
            cand = Path(bin_name) if os.path.isabs(bin_name) else (cwd / bin_name)
            if not (cand.is_file() and os.access(cand, os.X_OK)):
                print(
                    f"ENV_CHECK_FAIL: [{label}] 可执行文件不存在或不可执行: {bin_name} (cwd={cwd})",
                    file=sys.stderr,
                )
                return 10
        elif shutil.which(bin_name) is None:
            print(
                f"ENV_CHECK_FAIL: [{label}] 缺失可执行命令 '{bin_name}' (cwd={cwd})",
                file=sys.stderr,
            )
            return 10
    return 0


def _run_verify_cmd(cmd_str: str, cwd: Path, label: str) -> int:
    rc_pre = _check_cmd_bins(cmd_str, cwd, label)
    if rc_pre != 0:
        return rc_pre
    print(f"[VERIFY] {label} (cwd={cwd}): {cmd_str}")
    proc = subprocess.run(["bash", "-lc", cmd_str], cwd=str(cwd), text=True, capture_output=True)
    if proc.stdout:
        print(proc.stdout.rstrip())
    if proc.stderr:
        print(proc.stderr.rstrip(), file=sys.stderr)
    if proc.returncode in (126, 127):
        print(f"ENV_CHECK_FAIL: {label} 命令未找到或不可执行 (exit={proc.returncode})", file=sys.stderr)
        return 10
    if proc.returncode != 0:
        print(f"VERIFY_FAIL: {label} 退出码={proc.returncode}", file=sys.stderr)
        return proc.returncode
    print(f"[VERIFY_OK] {label}")
    return 0


def cmd_verify(root: Path, level: str) -> int:
    profile = load_profile(root)
    if not profile:
        print("ENV_CHECK_FAIL: 无法读取 .ai-factory/project-profile.yaml", file=sys.stderr)
        return 10

    paths = profile.get("paths") or {}
    commands = profile.get("commands") or {}
    backend_root = str(paths.get("backend_root") or "backend")
    frontend_root = str(paths.get("frontend_root") or "frontend")
    executed_count = 0

    # 1. 后端构建与测试校验
    b_build = str(commands.get("backend_build") or "").strip()
    b_test = str(commands.get("backend_test") or "").strip()
    if b_build or b_test:
        b_cwd, b_err = _resolve_stack_cwd(
            root,
            backend_root,
            ("pom.xml", "build.gradle", "build.gradle.kts"),
            (".java", ".kt"),
        )
        if b_err:
            print(f"VERIFY_FAIL: {b_err}", file=sys.stderr)
            return 1
        if b_cwd is None:
            print("[VERIFY_SKIP] 未检测到后端构建文件，跳过后端构建与测试")
        else:
            if b_build:
                rc = _run_verify_cmd(b_build, b_cwd, "backend_build")
                if rc != 0:
                    return rc
                executed_count += 1
            if b_test:
                rc = _run_verify_cmd(b_test, b_cwd, "backend_test")
                if rc != 0:
                    return rc
                executed_count += 1

    # 2. 前端构建与测试校验
    f_build = str(commands.get("frontend_build") or "").strip()
    f_test = str(commands.get("frontend_test") or "").strip()
    if f_build or f_test:
        f_cwd, f_err = _resolve_stack_cwd(
            root,
            frontend_root,
            ("package.json",),
            (".ts", ".tsx", ".js", ".jsx"),
        )
        if f_err:
            print(f"VERIFY_FAIL: {f_err}", file=sys.stderr)
            return 1
        if f_cwd is None:
            print("[VERIFY_SKIP] 未检测到前端 package.json，跳过前端构建与测试")
        else:
            if not (f_cwd / "node_modules").exists():
                print(f"ENV_CHECK_FAIL: {f_cwd}/node_modules 不存在，请先安装前端依赖（npm install / pnpm install）", file=sys.stderr)
                return 10
            if f_build:
                rc = _run_verify_cmd(f_build, f_cwd, "frontend_build")
                if rc != 0:
                    return rc
                executed_count += 1
            if f_test:
                rc = _run_verify_cmd(f_test, f_cwd, "frontend_test")
                if rc != 0:
                    return rc
                executed_count += 1

    # 3. 兼容额外自定义的 verify_commands
    extra_cmds = profile.get("verify_commands") or []
    if isinstance(extra_cmds, list):
        for idx, cmd_str in enumerate(extra_cmds, start=1):
            c = str(cmd_str or "").strip()
            if c:
                rc = _run_verify_cmd(c, root, f"verify_commands[{idx}]")
                if rc != 0:
                    return rc
                executed_count += 1

    if executed_count == 0:
        if profile.get("allow_empty_verify") is True:
            print("[VERIFY_SKIP] allow_empty_verify=true，显式允许空门禁通过")
        else:
            print(
                "ENV_CHECK_FAIL: 未执行任何有效构建或测试命令，拒绝空门禁假绿。"
                "请在 .ai-factory/project-profile.yaml 中配置 commands/verify_commands，或显式设置 allow_empty_verify: true。",
                file=sys.stderr,
            )
            return 10

    print(f"[VERIFY_DONE] level={level}")
    return 0


def cmd_git_config(root: Path) -> int:
    profile = load_profile(root)
    git_cfg = profile.get("git") if isinstance(profile.get("git"), dict) else {}
    top_protected = profile.get("protected_branches")
    default_protected = ["main", "master", "release/*"]
    protected = git_cfg.get("protected_branches") or top_protected or default_protected
    out = {
        "auto_commit_on_green_gate": bool(git_cfg.get("auto_commit_on_green_gate", True)),
        "exclude_preexisting_dirty_files": bool(git_cfg.get("exclude_preexisting_dirty_files", True)),
        "auto_push_on_batch_done": bool(git_cfg.get("auto_push_on_batch_done", True)),
        "allowed_push_branches": list(git_cfg.get("allowed_push_branches") or ["dev", "feat/*"]),
        "protected_branches": list(protected),
        "forbid_force_push": bool(git_cfg.get("forbid_force_push", True)),
    }
    print(json.dumps(out, ensure_ascii=False))
    return 0


def cmd_protected_paths(root: Path) -> int:
    profile = load_profile(root)
    paths_cfg = profile.get("paths") if isinstance(profile.get("paths"), dict) else {}
    protected = paths_cfg.get("protected_paths") or []
    if isinstance(protected, list):
        for p in protected:
            s = str(p or "").strip()
            if s:
                print(s)
    return 0


def main() -> int:
    if len(sys.argv) < 2:
        print("用法: profile_helper.py <verify|git-config|protected-paths|detect-runtime> ...", file=sys.stderr)
        return 2
    subcmd = sys.argv[1]
    root = Path.cwd()
    if subcmd == "verify":
        level = sys.argv[2] if len(sys.argv) > 2 else "quick"
        return cmd_verify(root, level)
    if subcmd == "git-config":
        return cmd_git_config(root)
    if subcmd == "protected-paths":
        return cmd_protected_paths(root)
    if subcmd == "detect-runtime":
        target = Path(sys.argv[2]) if len(sys.argv) > 2 else (root / ".ai-factory/project-profile.yaml")
        return cmd_detect_runtime(target)
    print(f"未知子命令: {subcmd}", file=sys.stderr)
    return 2


if __name__ == "__main__":
    sys.exit(main())
