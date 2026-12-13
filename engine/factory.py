#!/usr/bin/env python3
"""AI 研发工厂调度与状态机引擎（V1.0 无人值守批量执行、安全回滚与门禁闭环版）"""

from __future__ import annotations

import fnmatch
import hashlib
import json
import os
import re
import subprocess
import sys
import tempfile
from datetime import datetime
from pathlib import Path
from typing import Any

sys.dont_write_bytecode = True

# 导入共享画像与 YAML 解析助手
_SCRIPTS_CANDIDATES = [
    Path.cwd() / ".ai-factory/scripts",
    Path(__file__).resolve().parent.parent / "scripts",
]
for _p in _SCRIPTS_CANDIDATES:
    if (_p / "profile_helper.py").is_file():
        sys.path.insert(0, str(_p))
        break

from profile_helper import load_profile, parse_yaml_text  # noqa: E402


def atomic_write(path: Path, content: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp_name = tempfile.mkstemp(prefix=f".{path.name}.", dir=str(path.parent))
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            f.write(content)
            f.flush()
            os.fsync(f.fileno())
        os.replace(tmp_name, path)
    except Exception:
        if os.path.exists(tmp_name):
            os.unlink(tmp_name)
        raise


def _ensure_str_list(val: Any) -> list[str]:
    if val is None:
        return []
    if isinstance(val, list):
        return [str(x).strip() for x in val if x is not None and str(x).strip()]
    s = str(val).strip()
    return [s] if s else []


def load_backlog(backlog_path: Path) -> tuple[dict[str, Any], list[dict[str, Any]]]:
    if not backlog_path.exists():
        return {"version": "1.0", "batch_id": "INIT-V01"}, []
    raw = backlog_path.read_text(encoding="utf-8")
    parsed = parse_yaml_text(raw)
    if not isinstance(parsed, dict):
        return {"version": "1.0", "batch_id": "BATCH-DEFAULT"}, []

    meta = {k: v for k, v in parsed.items() if k != "tasks"}
    meta.setdefault("version", "1.0")
    meta.setdefault("batch_id", "BATCH-DEFAULT")

    raw_tasks = parsed.get("tasks")
    tasks: list[dict[str, Any]] = []
    if isinstance(raw_tasks, list):
        for item in raw_tasks:
            if not isinstance(item, dict) or not item.get("id"):
                continue
            t = dict(item)
            t["id"] = str(t["id"]).strip()
            t["title"] = str(t.get("title") or "").strip()
            t["status"] = str(t.get("status") or "pending").strip()
            t["depends_on"] = _ensure_str_list(t.get("depends_on"))
            t["allowed_paths"] = _ensure_str_list(t.get("allowed_paths"))
            try:
                t["retry_count"] = int(t.get("retry_count") or 0)
            except (TypeError, ValueError):
                t["retry_count"] = 0
            fp = t.get("error_fingerprint")
            t["error_fingerprint"] = None if fp in (None, "", "null", "~") else str(fp)
            tasks.append(t)
    return meta, tasks


def _yaml_scalar(val: Any) -> str:
    if val is None:
        return "null"
    if isinstance(val, bool):
        return "true" if val else "false"
    if isinstance(val, int):
        return str(val)
    return json.dumps(str(val), ensure_ascii=False)


def _dump_kv(lines: list[str], key: str, val: Any, indent: int) -> None:
    pad = " " * indent
    if isinstance(val, list):
        if not val:
            lines.append(f"{pad}{key}: []")
        elif all(not isinstance(x, (dict, list)) for x in val) and len(val) <= 6 and sum(len(str(x)) for x in val) <= 80:
            inner = ", ".join(_yaml_scalar(x) for x in val)
            lines.append(f"{pad}{key}: [{inner}]")
        else:
            lines.append(f"{pad}{key}:")
            for item in val:
                if isinstance(item, dict):
                    first = True
                    for ik, iv in item.items():
                        if first:
                            if isinstance(iv, (dict, list)):
                                lines.append(f"{pad}  - {ik}:")
                                _dump_nested(lines, iv, indent + 6)
                            else:
                                lines.append(f"{pad}  - {ik}: {_yaml_scalar(iv)}")
                            first = False
                        else:
                            _dump_kv(lines, ik, iv, indent + 4)
                else:
                    lines.append(f"{pad}  - {_yaml_scalar(item)}")
    elif isinstance(val, dict):
        if not val:
            lines.append(f"{pad}{key}: {{}}")
        else:
            lines.append(f"{pad}{key}:")
            for dk, dv in val.items():
                _dump_kv(lines, dk, dv, indent + 2)
    else:
        lines.append(f"{pad}{key}: {_yaml_scalar(val)}")


def _dump_nested(lines: list[str], val: Any, indent: int) -> None:
    pad = " " * indent
    if isinstance(val, dict):
        for dk, dv in val.items():
            _dump_kv(lines, dk, dv, indent)
    elif isinstance(val, list):
        for item in val:
            lines.append(f"{pad}- {_yaml_scalar(item)}")


def save_backlog(backlog_path: Path, meta: dict[str, Any], tasks: list[dict[str, Any]]) -> None:
    lines: list[str] = []
    meta_order = ["version", "batch_id"]
    for k in meta_order:
        if k in meta:
            _dump_kv(lines, k, meta[k], 0)
    for k, v in meta.items():
        if k not in meta_order:
            _dump_kv(lines, k, v, 0)

    if not tasks:
        lines.append("tasks: []")
    else:
        lines.append("tasks:")
        preferred_order = [
            "id",
            "title",
            "status",
            "depends_on",
            "allowed_paths",
            "out_of_scope",
            "acceptance",
            "spec",
            "retry_count",
            "error_fingerprint",
        ]
        for t in tasks:
            keys = [k for k in preferred_order if k in t] + [k for k in t if k not in preferred_order]
            first = True
            for k in keys:
                v = t[k]
                if first:
                    lines.append(f"  - {k}: {_yaml_scalar(v)}")
                    first = False
                else:
                    _dump_kv(lines, k, v, 4)

    atomic_write(backlog_path, "\n".join(lines) + "\n")


def update_task_state(state_path: Path, batch_id: str, tasks: list[dict[str, Any]], active_task: str, note: str) -> None:
    done_cnt = sum(1 for t in tasks if t.get("status") == "done")
    blocked_cnt = sum(1 for t in tasks if t.get("status") == "blocked")
    pending_cnt = sum(1 for t in tasks if t.get("status") == "pending")
    now = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
    content = (
        "# .ai-factory/state/TASK_STATE.md\n"
        f"- **更新时间**：{now}\n"
        f"- **当前批次**：{batch_id}\n"
        f"- **工单统计**：总计 {len(tasks)} | 完成 {done_cnt} | 待执行 {pending_cnt} | 阻塞 {blocked_cnt}\n"
        f"- **当前活跃工单**：{active_task or '无'}\n"
        f"- **状态说明**：{note}\n"
    )
    atomic_write(state_path, content)


def _as_text(val: Any) -> str:
    if val is None:
        return ""
    if isinstance(val, (bytes, bytearray)):
        return bytes(val).decode("utf-8", errors="replace")
    return str(val)


def run_cmd(cmd: list[str], cwd: Path, timeout: int | None = None) -> tuple[int, str]:
    try:
        proc = subprocess.run(cmd, cwd=str(cwd), text=True, capture_output=True, timeout=timeout)
        out = (proc.stdout or "") + (proc.stderr or "")
        return proc.returncode, out
    except subprocess.TimeoutExpired as exc:
        # 超时时 text=True 也可能拿到 bytes（子进程被杀时没解码），统一转成文本
        out = _as_text(exc.stdout) + _as_text(exc.stderr)
        return 124, f"{out}\nCOMMAND_TIMEOUT: 命令超时（{timeout}s）: {' '.join(cmd)}"


def _parse_porcelain_entries(out: str) -> list[tuple[str, str]]:
    entries: list[tuple[str, str]] = []
    for line in out.splitlines():
        if len(line) < 4:
            continue
        status_code = line[:2]
        path_part = line[3:].strip()
        if " -> " in path_part:
            path_part = path_part.split(" -> ", 1)[1].strip()
        if path_part.startswith('"') and path_part.endswith('"') and len(path_part) >= 2:
            path_part = path_part[1:-1]
        if path_part:
            entries.append((status_code, path_part))
    return entries


def snapshot_dirty_files(root: Path) -> set[str]:
    rc, out = run_cmd(["git", "-c", "core.quotepath=false", "status", "--porcelain", "-uall"], root)
    if rc != 0:
        return set()
    return {path for _, path in _parse_porcelain_entries(out)}


def _path_in_allow_list(path_part: str, allow_paths: list[str]) -> bool:
    if not allow_paths:
        return False
    for p in allow_paths:
        norm = p.rstrip("/")
        if not norm:
            continue
        if path_part == norm or path_part.startswith(norm + "/"):
            return True
    return False


def rollback_task_changes(root: Path, preexisting_dirty: set[str]) -> list[str]:
    """安全回滚本工单产生的工作区变更，绝不动 preexisting_dirty 与 .ai-factory/{state,runtime}"""
    rc, out = run_cmd(["git", "-c", "core.quotepath=false", "status", "--porcelain", "-uall"], root)
    if rc != 0:
        return []

    reverted: list[str] = []
    for status_code, path_part in _parse_porcelain_entries(out):
        if path_part in preexisting_dirty:
            continue
        if path_part.startswith(".ai-factory/runtime/") or path_part.startswith(".ai-factory/state/"):
            continue
        if status_code == "??":
            target = root / path_part
            if target.is_file() or target.is_symlink():
                target.unlink()
                reverted.append(path_part)
            elif target.is_dir():
                for child in sorted(target.rglob("*"), reverse=True):
                    if child.is_file() or child.is_symlink():
                        child.unlink()
                    elif child.is_dir():
                        child.rmdir()
                target.rmdir()
                reverted.append(path_part)
        else:
            run_cmd(["git", "reset", "-q", "HEAD", "--", path_part], root)
            run_cmd(["git", "checkout", "--", path_part], root)
            reverted.append(path_part)
    return reverted


# 用户要求暂停的标记：引擎做完当前工单就停，剩下的下次启动接着做
PAUSE_FILE = ".ai-factory/state/PAUSE"


def stopped_patch_path(root: Path, tid: str) -> Path:
    return root / ".ai-factory/runtime/stopped" / f"{tid}.patch"


def save_task_patch(root: Path, preexisting_dirty: set[str], tid: str) -> list[str]:
    """执行者声明做不了时，回滚前把本工单的半成品存成补丁；用户处理完重跑时恢复，不从头重写。返回存进去的文件。"""
    rc, out = run_cmd(["git", "-c", "core.quotepath=false", "status", "--porcelain", "-uall"], root)
    if rc != 0:
        return []
    paths, untracked = [], []
    for status_code, path_part in _parse_porcelain_entries(out):
        if path_part in preexisting_dirty or path_part.startswith((".ai-factory/runtime/", ".ai-factory/state/")):
            continue
        paths.append(path_part)
        if status_code == "??":
            untracked.append(path_part)
    if not paths:
        return []
    if untracked:
        run_cmd(["git", "add", "-N", "--", *untracked], root)
    rc, diff = run_cmd(["git", "diff", "--binary", "HEAD", "--", *paths], root)
    if untracked:
        run_cmd(["git", "reset", "-q", "--", *untracked], root)
    if rc != 0 or not diff.strip():
        return []
    patch = stopped_patch_path(root, tid)
    patch.parent.mkdir(parents=True, exist_ok=True)
    patch.write_text(diff if diff.endswith("\n") else diff + "\n", encoding="utf-8")
    return paths


def restore_task_patch(root: Path, tid: str) -> list[str]:
    """把上次停下时存的半成品打回工作区；打不上就留着补丁改名备查，工单从头做。返回恢复的文件。"""
    patch = stopped_patch_path(root, tid)
    if not patch.is_file():
        return []
    rc, files = run_cmd(["git", "apply", "--numstat", str(patch)], root)
    rc_apply, out = run_cmd(["git", "apply", "--binary", str(patch)], root)
    if rc_apply != 0:
        patch.rename(patch.with_suffix(".rejected"))
        print(f"WARN: {tid} 上次停下时的半成品打不回去（{out.strip()[:200]}），从头做；补丁留在 {patch.with_suffix('.rejected').relative_to(root)}")
        return []
    patch.unlink()
    return [line.split("\t", 2)[-1] for line in files.splitlines() if line.count("\t") >= 2]


def get_git_config(root: Path) -> dict[str, Any]:
    profile = load_profile(root)
    git_cfg = profile.get("git") if isinstance(profile.get("git"), dict) else {}
    top_protected = profile.get("protected_branches")
    protected = git_cfg.get("protected_branches") or top_protected or ["main", "master", "release/*"]
    return {
        "auto_commit_on_green_gate": bool(git_cfg.get("auto_commit_on_green_gate", True)),
        "exclude_preexisting_dirty_files": bool(git_cfg.get("exclude_preexisting_dirty_files", True)),
        "auto_push_on_batch_done": bool(git_cfg.get("auto_push_on_batch_done", True)),
        "allowed_push_branches": _ensure_str_list(git_cfg.get("allowed_push_branches") or ["dev", "feat/*"]),
        "protected_branches": _ensure_str_list(protected),
        "forbid_force_push": bool(git_cfg.get("forbid_force_push", True)),
    }


def commit_task_changes(root: Path, task: dict[str, Any], preexisting_dirty: set[str], exclude_preexisting: bool) -> tuple[bool, str]:
    rc, out = run_cmd(["git", "-c", "core.quotepath=false", "status", "--porcelain", "-uall"], root)
    if rc != 0:
        return True, "非 Git 仓库，跳过本地提交"

    allow_paths = task.get("allowed_paths", [])
    to_stage: list[str] = []
    for _, path_part in _parse_porcelain_entries(out):
        if exclude_preexisting and path_part in preexisting_dirty:
            continue
        if path_part.startswith(".ai-factory/runtime/"):
            continue
        if not _path_in_allow_list(path_part, allow_paths):
            continue
        to_stage.append(path_part)

    if not to_stage:
        return False, "NO_CHANGES_PRODUCED: 工单未在白名单路径下产生任何文件变更"

    rc_add, out_add = run_cmd(["git", "add", "--"] + to_stage, root)
    if rc_add != 0:
        return False, f"git add 失败: {out_add}"

    msg = f"feat({task['id']}): {task.get('title') or 'complete task'}"
    rc_commit, out_commit = run_cmd(["git", "commit", "-m", msg], root)
    if rc_commit != 0:
        return False, f"git commit 失败: {out_commit}"
    return True, f"已提交 {len(to_stage)} 个文件: {msg}"


def _matches_any_pattern(branch: str, patterns: list[str]) -> bool:
    return any(fnmatch.fnmatch(branch, pat) for pat in patterns)


def maybe_push_batch(root: Path, tasks: list[dict[str, Any]], git_cfg: dict[str, Any]) -> str:
    if not tasks or not all(t.get("status") == "done" for t in tasks):
        return "批次尚未全部完成，暂不推送"
    if not git_cfg.get("auto_push_on_batch_done", True):
        return "配置已关闭自动推送（auto_push_on_batch_done=false）"

    rc_branch, branch_out = run_cmd(["git", "rev-parse", "--abbrev-ref", "HEAD"], root)
    if rc_branch != 0:
        return "无法获取当前 Git 分支，跳过推送"
    branch = branch_out.strip()
    if branch == "HEAD" or _matches_any_pattern(branch, git_cfg.get("protected_branches", [])):
        return f"当前分支 [{branch}] 受保护，禁止自动推送"

    allowed = git_cfg.get("allowed_push_branches", [])
    if allowed and not _matches_any_pattern(branch, allowed):
        return f"当前分支 [{branch}] 未命中 allowed_push_branches {allowed}，跳过推送"

    rc_push, out_push = run_cmd(["git", "push", "origin", branch], root)
    if rc_push != 0:
        return f"git push 失败（不影响已完成工单）: {out_push.strip()}"
    return f"批次全绿，已推送分支 [{branch}]"


def _find_task_spec(root: Path, task: dict[str, Any]) -> str | None:
    if task.get("spec"):
        spec_p = root / str(task["spec"])
        if spec_p.is_file():
            return str(task["spec"])
    tid = task["id"]
    for rel in (
        f".ai-factory/specs/SPEC-{tid}.md",
        f".ai-factory/templates/SPEC-{tid}.md",
        f"templates/SPEC-{tid}.md",
    ):
        if (root / rel).is_file():
            return rel
    return None


def invoke_claude_code(root: Path, task: dict[str, Any], attempt: int, last_error: str) -> tuple[int, str]:
    rc_which, _ = run_cmd(["which", "claude"], root)
    if rc_which != 0:
        return 127, "CLAUDE_CLI_MISSING: 未检测到 claude 命令，请先安装并登录 Claude Code CLI"

    spec_rel = _find_task_spec(root, task)
    parts = [
        f"你正在无人值守流水线中直接执行工单 {task['id']}（{task.get('title', '')}）。",
        "请先阅读 CLAUDE.md、.ai-factory/project-profile.yaml、.ai-factory/rules/ 与 .ai-factory/contracts/ 下相关契约（若存在 .ai-factory/PROJECT_BASELINE.md 也请先阅读）。",
    ]
    if spec_rel:
        parts.append(f"工单规格书路径: {spec_rel}，请严格按其中目标与验收标准实现。")
    if task.get("acceptance"):
        parts.append(f"验收标准: {json.dumps(task['acceptance'], ensure_ascii=False)}。")
    if task.get("out_of_scope"):
        parts.append(f"明确不做（Out of Scope）: {json.dumps(task['out_of_scope'], ensure_ascii=False)}。")
    parts.append(f"仅允许修改路径白名单: {task.get('allowed_paths', [])}。直接创建或修改文件完成交付，禁止反问或等待确认。")
    allow_arg = " ".join(task.get("allowed_paths", []))
    parts.append(
        "交付前先自己跑门禁并在本次会话里修到通过："
        f"`bash .ai-factory/scripts/gate.sh quick \"{allow_arg}\"`。"
        "门禁失败按输出末尾的错误摘要修改；退出码 10 是环境问题或需要全量构建，不改代码，直接结束并写明原因。"
        "互不依赖的读取和检查放在同一轮里一起调用。"
    )
    parts.append(
        "本工单在白名单和约束内确实做不了的（情形见 .ai-factory/rules/workflow.md 第 3 条），别改文件、别反复尝试："
        f"写清卡在哪和建议的解法，最后单独一行写 `{STOP_MARKER} <一句话原因>` 后结束。能做的就做完，不要用它逃避可以解决的错误。"
    )
    parts.append(f"当前为第 {attempt} 次执行。")
    if attempt > 1 or last_error:
        parts.append("工作区里可能已有本工单上一次留下的改动：先看 `git status`、`git diff`，在它的基础上接着改，不要从头重写。")
    if last_error:
        parts.append(f"上一次门禁或执行错误摘要:\n{last_error[-1500:]}")

    timeout_sec = int(os.environ.get("CLAUDE_TIMEOUT_SECONDS", "1200"))
    cmd = ["claude", "-p", "\n".join(parts), "--permission-mode", "acceptEdits"]
    claude_cfg = load_profile(root).get("claude")
    claude_cfg = claude_cfg if isinstance(claude_cfg, dict) else {}
    allowed_tools = _ensure_str_list(claude_cfg.get("allowed_tools"))
    if allowed_tools:
        # 自跑门禁是提示词要求的步骤，白名单里总是放行它
        gate_tool = "Bash(bash .ai-factory/scripts/gate.sh:*)"
        if gate_tool not in allowed_tools:
            allowed_tools.append(gate_tool)
        cmd += ["--allowedTools", ",".join(allowed_tools)]
    model = str(claude_cfg.get("model") or "").strip()
    if model:
        cmd += ["--model", model]
    return run_cmd(cmd, root, timeout=timeout_sec)


def run_gate_once(root: Path, gate_script: Path, allow_paths: str) -> tuple[int, str]:
    """跑 quick 门禁；执行者在会话里已对同一份代码跑过并通过的，直接认可，不重复构建。"""
    pass_file = root / ".ai-factory/runtime/gate-quick.pass"
    if pass_file.is_file():
        rc_state, state = run_cmd(["bash", str(gate_script), "state", allow_paths], root)
        recorded = pass_file.read_text(encoding="utf-8").strip()
        if rc_state == 0 and state.strip() and state.strip() == recorded:
            return 0, "[GATE_PASS] 执行者已对当前改动跑过 quick 门禁并通过，沿用结果"
    return run_cmd(["bash", str(gate_script), "quick", allow_paths], root)


STOP_MARKER = "AIF_STOP:"
_STOP_RE = re.compile(r"^\W*AIF_STOP[:：]\s*(.+?)\W*$", re.MULTILINE)
# claude CLI 每次启动都会把设置里的权限规则提示打到输出里，与工单无关，喂回模型和写进诊断前去掉
_NOISE_RE = re.compile(r"^Permission (deny|allow|ask) rule \(.*$\n?", re.MULTILINE)


def clean_exec_output(text: str) -> str:
    return _NOISE_RE.sub("", text)


def stop_reason(exec_output: str) -> str | None:
    """执行者按约定声明做不了时返回原因（取最后一处），否则返回 None。"""
    found = _STOP_RE.findall(exec_output)
    return found[-1].strip() if found else None


def extract_fingerprint(log_text: str) -> str:
    for line in log_text.splitlines():
        if re.search(
            r"(ERROR|Exception|FAIL|FAILED|DIFF_GUARD_FAIL|VERIFY_FAIL|ENV_CHECK_FAIL|SyntaxError|Compilation failure|cannot find symbol|Connection refused|Access denied|COMMAND_TIMEOUT|CLAUDE_CLI_MISSING)",
            line,
        ):
            digest = hashlib.md5(line.strip().encode("utf-8")).hexdigest()[:8]
            return f"fp-{digest}"
    return "fp-unknown"


def cascade_blocked(tasks: list[dict[str, Any]]) -> None:
    blocked_ids = {t["id"] for t in tasks if t.get("status") == "blocked"}
    changed = True
    while changed:
        changed = False
        for t in tasks:
            if t.get("status") == "pending" and any(dep in blocked_ids for dep in t.get("depends_on", [])):
                t["status"] = "blocked"
                blocked_ids.add(t["id"])
                changed = True


def _pick_next_task(tasks: list[dict[str, Any]]) -> dict[str, Any] | None:
    done_ids = {t["id"] for t in tasks if t.get("status") == "done"}
    for t in tasks:
        if t.get("status") == "pending" and all(dep in done_ids for dep in t.get("depends_on", [])):
            return t
    return None


def main(argv: list[str] | None = None) -> int:
    args = argv if argv is not None else sys.argv[1:]
    once_mode = "--once" in args
    # 进度行要实时出现在终端和队列模式里，输出接到管道时也逐行刷新
    sys.stdout.reconfigure(line_buffering=True)

    root = Path.cwd()
    backlog_path = root / ".ai-factory/state/BACKLOG.yaml"
    state_path = root / ".ai-factory/state/TASK_STATE.md"
    errors_path = root / ".ai-factory/state/ERRORS_ACTIVE.md"
    gate_script = root / ".ai-factory/scripts/gate.sh"

    # 受保护分支上不跑：工单门禁通过就自动提交，不能直接落到 main 这类分支上
    rc_branch, branch_out = run_cmd(["git", "rev-parse", "--abbrev-ref", "HEAD"], root)
    if rc_branch == 0:
        branch = branch_out.strip()
        protected = get_git_config(root).get("protected_branches", [])
        if branch == "HEAD" or _matches_any_pattern(branch, protected):
            print(f"REFUSED: 当前分支 [{branch}] 受保护或处于游离状态，工厂会自动提交，请切到工作分支后再跑。")
            return 1

    meta, tasks = load_backlog(backlog_path)
    batch_id = str(meta.get("batch_id") or "BATCH-DEFAULT")

    # 恢复因上次异常中断留在 running 状态的工单
    recovered = []
    for t in tasks:
        if t.get("status") == "running":
            t["status"] = "pending"
            recovered.append(t["id"])
    if recovered:
        print(f"WARN: 检测到未正常结束的 running 工单 {recovered}，已重置为 pending 继续调度。")

    cascade_blocked(tasks)
    save_backlog(backlog_path, meta, tasks)

    while True:
        if (root / PAUSE_FILE).exists():
            update_task_state(state_path, batch_id, tasks, "无", "按要求暂停，剩下的工单下次启动接着做")
            print("PAUSED: 按要求暂停，剩下的工单下次启动接着做")
            return 0
        next_task = _pick_next_task(tasks)
        if not next_task:
            break

        tid = next_task["id"]
        if not next_task.get("allowed_paths"):
            next_task["status"] = "blocked"
            cascade_blocked(tasks)
            save_backlog(backlog_path, meta, tasks)
            err_doc = (
                "# .ai-factory/state/ERRORS_ACTIVE.md\n"
                f"- **阻塞工单**：{tid}\n"
                "- **原因类型**：工单缺少 allowed_paths 白名单（Fail-Closed 拒绝派发）\n"
            )
            atomic_write(errors_path, err_doc)
            update_task_state(state_path, batch_id, tasks, "无", f"工单 {tid} 缺少 allowed_paths，已置 blocked。")
            print(f"TASK_BLOCKED: {tid} missing allowed_paths")
            if once_mode:
                return 1
            continue

        allow_paths = " ".join(next_task.get("allowed_paths", []))
        restored = restore_task_patch(root, tid)
        preexisting_dirty = snapshot_dirty_files(root)
        resumed_note = ""
        if restored:
            preexisting_dirty -= set(restored)
            resumed_note = (
                f"RESUMED: 本工单上次执行者声明做不了而停下，当时的半成品已恢复（{', '.join(sorted(restored)[:10])}）。"
                "停下的原因已由用户处理（白名单、验收可能改过，以本工单当前内容为准）。先看 git diff，接着做完并修到门禁通过，不从头重写。"
            )
            print(f"RESUME: {tid} 恢复上次停下时的 {len(restored)} 个文件接着做")
        if tid in recovered:
            # 上次执行中断（超时、进程退出）留下的半成品：白名单内的改动算本工单的，接着做；熔断时一并回滚
            own = {f for f in preexisting_dirty if _path_in_allow_list(f, next_task.get("allowed_paths", []))}
            if own:
                preexisting_dirty -= own
                resumed_note = (
                    f"RESUMED: 本工单上次执行中断，白名单内留有 {len(own)} 个文件的半成品改动"
                    f"（{', '.join(sorted(own)[:10])}）。先看 git diff，接着做完并修到门禁通过。"
                )
                print(f"RESUME: {tid} 接着上次中断留下的 {len(own)} 个文件做")
        pre_list_path = root / ".ai-factory/runtime/preexisting.list"
        atomic_write(pre_list_path, "\n".join(sorted(preexisting_dirty)) + ("\n" if preexisting_dirty else ""))

        next_task["status"] = "running"
        save_backlog(backlog_path, meta, tasks)
        update_task_state(state_path, batch_id, tasks, tid, f"执行工单 {tid}: {next_task.get('title', '')}")

        last_error = resumed_note
        task_succeeded = False

        # 初次执行（attempt=1） + 最多 2 次修复（attempt=2,3）
        for attempt in range(1, 4):
            print(f"PROGRESS: {tid} " + ("开始执行" if attempt == 1 else f"第 {attempt - 1} 次修复") + f"：{next_task.get('title', '')}")
            rc_exec, out_exec = invoke_claude_code(root, next_task, attempt, last_error)
            out_exec = clean_exec_output(out_exec)
            exec_log = root / f".ai-factory/runtime/logs/task-{tid}-attempt{attempt}.log"
            exec_log.parent.mkdir(parents=True, exist_ok=True)
            exec_log.write_text(f"[EXIT] {rc_exec}\n{out_exec}", encoding="utf-8")
            if rc_exec == 127:
                next_task["status"] = "pending"
                save_backlog(backlog_path, meta, tasks)
                update_task_state(state_path, batch_id, tasks, "无", f"工单 {tid} 暂停：未检测到 claude CLI")
                print(out_exec)
                return 1

            reason = stop_reason(out_exec)
            if reason:
                saved = save_task_patch(root, preexisting_dirty, tid)
                reverted = rollback_task_changes(root, preexisting_dirty)
                next_task["status"] = "blocked"
                next_task["error_fingerprint"] = "stop-" + hashlib.md5(reason.encode("utf-8")).hexdigest()[:8]
                cascade_blocked(tasks)
                save_backlog(backlog_path, meta, tasks)
                err_doc = (
                    "# .ai-factory/state/ERRORS_ACTIVE.md\n"
                    f"- **阻塞工单**：{tid}\n"
                    "- **原因类型**：执行者声明本工单在白名单和约束内做不了，未重试\n"
                    f"- **执行者给的原因**：{reason}\n"
                    f"- **尝试次数**：{attempt}\n"
                    f"- **已回滚工单文件**：{reverted or '无'}\n"
                    + (f"- **半成品已存**：{stopped_patch_path(root, tid).relative_to(root)}，工单改回 pending 重跑时自动恢复\n" if saved else "")
                    + f"- **执行输出**：{exec_log.relative_to(root)}\n"
                    f"- **执行者的说明（末尾）**：\n```\n{out_exec[-1500:]}\n```\n"
                )
                atomic_write(errors_path, err_doc)
                update_task_state(state_path, batch_id, tasks, "无", f"工单 {tid} 执行者声明做不了：{reason}")
                print(f"TASK_STOPPED: {tid} {reason}")
                break

            changed_now = snapshot_dirty_files(root) - preexisting_dirty
            if not changed_now:
                rc_gate, out_gate = 1, (
                    "NO_CHANGES: 执行者结束时没有改动任何文件，未跑门禁。"
                    "如果是查不到依赖里的类或接口，用 javap、unzip -l 查依赖包；仍做不了就写明卡在哪，最后单独一行写 AIF_STOP: 原因。"
                    f"（执行输出见 {exec_log.relative_to(root)}）"
                )
            else:
                print(f"PROGRESS: {tid} 执行完，跑 quick 门禁")
                rc_gate, out_gate = run_gate_once(root, gate_script, allow_paths)
            combined = out_exec + "\n" + out_gate

            # 退出码 10 为环境故障（缺依赖/缺工具/缺配置），严禁修改业务代码重修
            if rc_gate == 10:
                reverted = rollback_task_changes(root, preexisting_dirty)
                next_task["status"] = "pending"
                save_backlog(backlog_path, meta, tasks)
                err_doc = (
                    "# .ai-factory/state/ERRORS_ACTIVE.md\n"
                    f"- **环境阻塞工单**：{tid}\n"
                    "- **原因类型**：环境探活或依赖缺失（exit=10，已保留工单为 pending 未触发代码重修）\n"
                    f"- **已回滚工单文件**：{reverted or '无'}\n"
                    f"- **诊断摘要**：\n```\n{combined[-1500:]}\n```\n"
                )
                atomic_write(errors_path, err_doc)
                update_task_state(state_path, batch_id, tasks, "无", f"工单 {tid} 因环境检查失败暂停（exit=10），请修复环境后重跑。")
                print(f"ENV_BLOCKED: {tid}")
                return 1

            if rc_exec == 0 and rc_gate == 0:
                git_cfg = get_git_config(root)
                next_task["status"] = "done"
                next_task["error_fingerprint"] = None
                save_backlog(backlog_path, meta, tasks)
                update_task_state(state_path, batch_id, tasks, "无", f"工单 {tid} 门禁通过")

                if git_cfg["auto_commit_on_green_gate"]:
                    ok_commit, commit_msg = commit_task_changes(
                        root,
                        next_task,
                        preexisting_dirty,
                        git_cfg["exclude_preexisting_dirty_files"],
                    )
                    if not ok_commit:
                        next_task["status"] = "blocked"
                        save_backlog(backlog_path, meta, tasks)
                        cascade_blocked(tasks)
                        save_backlog(backlog_path, meta, tasks)
                        atomic_write(errors_path, (
                            "# .ai-factory/state/ERRORS_ACTIVE.md\n"
                            f"- **提交失败工单**：{tid}\n"
                            f"- **原因**：{commit_msg}\n"
                            f"- **执行输出**：{exec_log.relative_to(root)}\n"
                        ))
                        update_task_state(state_path, batch_id, tasks, "无", f"工单 {tid} 提交失败: {commit_msg}")
                        print(f"COMMIT_FAILED: {commit_msg}")
                        return 1
                else:
                    commit_msg = "配置已关闭自动提交（auto_commit_on_green_gate=false）"

                update_task_state(state_path, batch_id, tasks, "无", f"工单 {tid} 完成（{commit_msg}）")
                print(f"TASK_DONE: {tid} | {commit_msg}")
                task_succeeded = True
                break

            last_error = combined
            fp = extract_fingerprint(combined)
            prev_fp = next_task.get("error_fingerprint")
            if attempt == 1:
                next_task["error_fingerprint"] = fp
                next_task["retry_count"] = 0
            else:
                if fp == prev_fp:
                    next_task["retry_count"] = int(next_task.get("retry_count", 0)) + 1
                else:
                    next_task["error_fingerprint"] = fp
                    next_task["retry_count"] = 0

            # 达到同根因 2 次修复失败，或第 3 次尝试仍未通过，均立即熔断并安全回滚
            if next_task["retry_count"] >= 2 or attempt == 3:
                reverted = rollback_task_changes(root, preexisting_dirty)
                next_task["status"] = "blocked"
                cascade_blocked(tasks)
                save_backlog(backlog_path, meta, tasks)
                err_doc = (
                    "# .ai-factory/state/ERRORS_ACTIVE.md\n"
                    f"- **熔断工单**：{tid}\n"
                    f"- **错误指纹**：{fp}\n"
                    f"- **尝试次数**：{attempt}（同根因连续修复 {next_task['retry_count']} 次，已熔断）\n"
                    f"- **已安全回滚本工单变更**：{reverted or '无'}\n"
                    f"- **执行输出**：.ai-factory/runtime/logs/task-{tid}-attempt*.log\n"
                    f"- **诊断摘要**：\n```\n{combined[-1500:]}\n```\n"
                )
                atomic_write(errors_path, err_doc)
                update_task_state(state_path, batch_id, tasks, "无", f"工单 {tid} 触发熔断置 blocked 并已安全回滚。")
                print(f"TASK_BLOCKED: {tid} fingerprint={fp} reverted={len(reverted)}")
                break

            save_backlog(backlog_path, meta, tasks)

        if once_mode:
            return 0 if task_succeeded else 1

    # 批次收尾：若全部工单 done，执行 full 门禁后再按配置决定是否推送
    all_done = len(tasks) > 0 and all(t.get("status") == "done" for t in tasks)
    has_blocked = any(t.get("status") == "blocked" for t in tasks)

    if all_done and (root / PAUSE_FILE).exists():
        print("PAUSED: 工单全部完成，按要求暂停，整批 full 门禁下次启动再跑")
        return 0
    if all_done:
        print(f"PROGRESS: 工单全部完成，跑整批 full 门禁")
        rc_full, out_full = run_cmd(["bash", str(gate_script), "full", ""], root)
        if rc_full != 0:
            err_doc = (
                "# .ai-factory/state/ERRORS_ACTIVE.md\n"
                "- **批次总门禁失败**：gate.sh full 未通过，已阻止推送\n"
                f"- **诊断摘要**：\n```\n{out_full[-1500:]}\n```\n"
            )
            atomic_write(errors_path, err_doc)
            update_task_state(state_path, batch_id, tasks, "无", f"批次 {batch_id} 总门禁 full 失败，已停止推送。")
            print(f"FULL_GATE_FAILED:\n{out_full[-1000:]}")
            return 1

        git_cfg = get_git_config(root)
        push_msg = maybe_push_batch(root, tasks, git_cfg)
        msg = f"批次 {batch_id} 全部完成。{push_msg}"
        update_task_state(state_path, batch_id, tasks, "无", msg)
        print(msg)
        return 0

    msg = "当前没有可调度的 pending 工单（存在阻塞或队列为空）。" if has_blocked or not tasks else "批次未完全完成。"
    update_task_state(state_path, batch_id, tasks, "无", msg)
    print(msg)
    return 1 if has_blocked else 0


if __name__ == "__main__":
    sys.exit(main())
