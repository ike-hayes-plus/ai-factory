#!/usr/bin/env python3
"""读项目画像（只支持画像和工单文件用到的 YAML 写法，不依赖第三方库），执行画像里的门禁命令。"""

from __future__ import annotations

import json
import re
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


def verify(root: Path, level: str) -> int:
    """依次执行 verify_commands。命令找不到按环境问题退出 10，别的失败原样返回。"""
    cmds = [str(c).strip() for c in load_profile(root).get("verify_commands") or [] if str(c or "").strip()]
    if not cmds:
        print("ENV_CHECK_FAIL: 画像 .ai-factory/project-profile.yaml 里没有配 verify_commands，拒绝空门禁", file=sys.stderr)
        return 10
    for cmd in cmds:
        print(f"[VERIFY] {cmd}", flush=True)
        rc = subprocess.run(["bash", "-lc", cmd], cwd=root).returncode
        if rc in (126, 127):
            print(f"ENV_CHECK_FAIL: 命令找不到或不能执行（{rc}）：{cmd}", file=sys.stderr)
            return 10
        if rc != 0:
            print(f"VERIFY_FAIL: 退出码 {rc}：{cmd}", file=sys.stderr)
            return rc
    print(f"[VERIFY_DONE] level={level}")
    return 0


if __name__ == "__main__":
    if len(sys.argv) != 3 or sys.argv[1] != "verify":
        sys.exit("用法: profile_helper.py verify <quick|full|daily>")
    sys.exit(verify(Path.cwd(), sys.argv[2]))
