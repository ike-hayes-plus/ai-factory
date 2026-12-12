#!/usr/bin/env python3
"""AI 研发工厂调度与状态机引擎（V0.2 核心执行与安全提交版）"""

import hashlib
import json
import os
import re
import subprocess
import sys
import tempfile
from datetime import datetime
from pathlib import Path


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


def load_tasks(backlog_path: Path) -> tuple[str, list[dict]]:
    if not backlog_path.exists():
        return "INIT-V01", []
    raw = backlog_path.read_text(encoding="utf-8")
    batch_match = re.search(r'^batch_id:\s*"?([^"\n]+)"?', raw, re.M)
    batch_id = batch_match.group(1).strip() if batch_match else "BATCH-DEFAULT"
    tasks: list[dict] = []
    current: dict | None = None
    for line in raw.splitlines():
        m_id = re.match(r'^\s*-\s+id:\s*"?([^"\n]+)"?\s*$', line)
        if m_id:
            if current:
                tasks.append(current)
            current = {
                "id": m_id.group(1).strip(),
                "title": "",
                "status": "pending",
                "depends_on": [],
                "allowed_paths": [],
                "retry_count": 0,
                "error_fingerprint": None,
            }
            continue
        if current is None:
            continue
        m_kv = re.match(r'^\s+([a-zA-Z0-9_]+):\s*(.*)$', line)
        if m_kv:
            k, v = m_kv.group(1), m_kv.group(2).strip()
            if k in ("title", "status"):
                current[k] = v.strip('"')
            elif k == "retry_count":
                try:
                    current[k] = int(v)
                except ValueError:
                    current[k] = 0
            elif k == "error_fingerprint":
                current[k] = None if v in ("null", "~", "") else v.strip('"')
            elif k in ("depends_on", "allowed_paths"):
                if v.startswith("[") and v.endswith("]"):
                    inner = v[1:-1].strip()
                    current[k] = [x.strip().strip('"').strip("'") for x in inner.split(",") if x.strip()]
    if current:
        tasks.append(current)
    return batch_id, tasks


def save_tasks(backlog_path: Path, batch_id: str, tasks: list[dict]) -> None:
    lines = [
        'version: "1.0"',
        f'batch_id: "{batch_id}"',
        "tasks:",
    ]
    if not tasks:
        lines.append("  []")
    else:
        for t in tasks:
            fp = "null" if not t.get("error_fingerprint") else f'"{t["error_fingerprint"]}"'
            deps = ", ".join(f'"{d}"' for d in t.get("depends_on", []))
            paths = ", ".join(f'"{p}"' for p in t.get("allowed_paths", []))
            lines.extend([
                f'  - id: "{t["id"]}"',
                f'    title: "{t.get("title", "")}"',
                f'    status: "{t.get("status", "pending")}"',
                f'    depends_on: [{deps}]',
                f'    allowed_paths: [{paths}]',
                f'    retry_count: {int(t.get("retry_count", 0))}',
                f'    error_fingerprint: {fp}',
            ])
    atomic_write(backlog_path, "\n".join(lines) + "\n")


def update_task_state(state_path: Path, batch_id: str, tasks: list[dict], active_task: str, note: str) -> None:
    done_cnt = sum(1 for t in tasks if t.get("status") == "done")
    blocked_cnt = sum(1 for t in tasks if t.get("status") == "blocked")
    now = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
    content = (
        "# .ai-factory/state/TASK_STATE.md\n"
        f"- **更新时间**：{now}\n"
        f"- **当前批次**：{batch_id}\n"
        f"- **工单统计**：总计 {len(tasks)} | 完成 {done_cnt} | 阻塞 {blocked_cnt}\n"
        f"- **当前活跃工单**：{active_task or '无'}\n"
        f"- **状态说明**：{note}\n"
    )
    atomic_write(state_path, content)


def run_cmd(cmd: list[str], cwd: Path) -> tuple[int, str]:
    proc = subprocess.run(cmd, cwd=str(cwd), text=True, capture_output=True)
    out = (proc.stdout or "") + (proc.stderr or "")
    return proc.returncode, out


def snapshot_dirty_files(root: Path) -> set[str]:
    rc, out = run_cmd(["git", "status", "--porcelain"], root)
    if rc != 0:
        return set()
    dirty: set[str] = set()
    for line in out.splitlines():
        if len(line) >= 4:
            path_part = line[3:].strip()
            if " -> " in path_part:
                path_part = path_part.split(" -> ", 1)[1].strip()
            dirty.add(path_part)
    return dirty


def commit_task_changes(root: Path, task: dict, preexisting_dirty: set[str]) -> tuple[bool, str]:
    rc, out = run_cmd(["git", "status", "--porcelain"], root)
    if rc != 0:
        return True, "非 Git 仓库，跳过本地提交"

    allow_paths = task.get("allowed_paths", [])
    to_stage: list[str] = []
    for line in out.splitlines():
        if len(line) < 4:
            continue
        path_part = line[3:].strip()
        if " -> " in path_part:
            path_part = path_part.split(" -> ", 1)[1].strip()
        # 严格排除工单开始前就存在的用户未提交改动
        if path_part in preexisting_dirty:
            continue
        if path_part.startswith(".ai-factory/runtime/"):
            continue
        if allow_paths and not any(path_part.startswith(p) for p in allow_paths):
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


def maybe_push_batch(root: Path, tasks: list[dict]) -> str:
    if not tasks or not all(t.get("status") == "done" for t in tasks):
        return "批次尚未全部完成，暂不推送"

    rc_branch, branch_out = run_cmd(["git", "rev-parse", "--abbrev-ref", "HEAD"], root)
    if rc_branch != 0:
        return "无法获取当前 Git 分支，跳过推送"
    branch = branch_out.strip()
    if branch in ("main", "master", "HEAD"):
        return f"当前分支 [{branch}] 受保护，禁止自动推送"

    rc_push, out_push = run_cmd(["git", "push", "origin", branch], root)
    if rc_push != 0:
        return f"git push 失败（不影响已完成工单）: {out_push.strip()}"
    return f"批次全绿，已推送分支 [{branch}]"


def invoke_claude_code(root: Path, task: dict, attempt: int, last_error: str) -> tuple[int, str]:
    prompt = (
        f"你正在无人值守流水线中直接执行工单 {task['id']}（{task.get('title', '')}）。"
        f"请严格遵守 CLAUDE.md 与 .ai-factory/rules/，直接创建或修改文件完成交付，禁止反问或等待确认。"
        f"仅允许修改路径: {task.get('allowed_paths', [])}。"
        f"当前为第 {attempt} 次执行。"
        + (f" 上一次门禁或执行错误摘要:\n{last_error[-1200:]}" if last_error else "")
    )
    rc_which, _ = run_cmd(["which", "claude"], root)
    if rc_which != 0:
        return 127, "CLAUDE_CLI_MISSING: 未检测到 claude 命令，请先安装并登录 Claude Code CLI"
    return run_cmd(["claude", "-p", "--dangerously-skip-permissions", prompt], root)


def extract_fingerprint(log_text: str) -> str:
    for line in log_text.splitlines():
        if re.search(r"(ERROR|Exception|FAIL|FAILED|DIFF_GUARD_FAIL|cannot find symbol|Connection refused|CLAUDE_CLI_MISSING)", line):
            digest = hashlib.md5(line.strip().encode("utf-8")).hexdigest()[:8]
            return f"fp-{digest}"
    return "fp-unknown"


def main() -> int:
    root = Path.cwd()
    backlog_path = root / ".ai-factory/state/BACKLOG.yaml"
    state_path = root / ".ai-factory/state/TASK_STATE.md"
    errors_path = root / ".ai-factory/state/ERRORS_ACTIVE.md"
    gate_script = root / ".ai-factory/scripts/gate.sh"

    batch_id, tasks = load_tasks(backlog_path)
    done_ids = {t["id"] for t in tasks if t.get("status") == "done"}
    blocked_ids = {t["id"] for t in tasks if t.get("status") == "blocked"}

    for t in tasks:
        if t.get("status") == "pending" and any(dep in blocked_ids for dep in t.get("depends_on", [])):
            t["status"] = "blocked"
            blocked_ids.add(t["id"])

    save_tasks(backlog_path, batch_id, tasks)

    next_task = None
    for t in tasks:
        if t.get("status") == "pending" and all(dep in done_ids for dep in t.get("depends_on", [])):
            next_task = t
            break

    if not next_task:
        push_msg = maybe_push_batch(root, tasks)
        all_done = len(tasks) > 0 and all(t.get("status") == "done" for t in tasks)
        msg = f"批次 {batch_id} 全部完成。{push_msg}" if all_done else "当前没有可调度的 pending 工单。"
        update_task_state(state_path, batch_id, tasks, "无", msg)
        print(msg)
        return 0

    tid = next_task["id"]
    allow_paths = " ".join(next_task.get("allowed_paths", []))
    preexisting_dirty = snapshot_dirty_files(root)
    pre_list_path = root / ".ai-factory/runtime/preexisting.list"
    atomic_write(pre_list_path, "\n".join(sorted(preexisting_dirty)) + ("\n" if preexisting_dirty else ""))

    next_task["status"] = "running"
    save_tasks(backlog_path, batch_id, tasks)
    update_task_state(state_path, batch_id, tasks, tid, f"执行工单 {tid}: {next_task.get('title', '')}")

    # 初次执行 + 最多 2 次同根因修复（共最多 3 次尝试）
    last_error = ""
    for attempt in range(1, 4):
        rc_exec, out_exec = invoke_claude_code(root, next_task, attempt, last_error)
        rc_gate, out_gate = run_cmd(["bash", str(gate_script), "quick", allow_paths], root)
        combined = out_exec + "\n" + out_gate

        if rc_exec == 0 and rc_gate == 0:
            ok_commit, commit_msg = commit_task_changes(root, next_task, preexisting_dirty)
            if not ok_commit:
                next_task["status"] = "blocked"
                save_tasks(backlog_path, batch_id, tasks)
                update_task_state(state_path, batch_id, tasks, "无", f"工单 {tid} 提交失败: {commit_msg}")
                print(f"COMMIT_FAILED: {commit_msg}")
                return 1
            next_task["status"] = "done"
            next_task["error_fingerprint"] = None
            save_tasks(backlog_path, batch_id, tasks)
            push_msg = maybe_push_batch(root, tasks)
            update_task_state(state_path, batch_id, tasks, "无", f"工单 {tid} 完成（{commit_msg}；{push_msg}）")
            print(f"TASK_DONE: {tid} | {commit_msg} | {push_msg}")
            return 0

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

        if next_task["retry_count"] >= 2:
            next_task["status"] = "blocked"
            save_tasks(backlog_path, batch_id, tasks)
            err_doc = (
                "# .ai-factory/state/ERRORS_ACTIVE.md\n"
                f"- **熔断工单**：{tid}\n"
                f"- **错误指纹**：{fp}\n"
                f"- **同根因修复次数**：{next_task['retry_count']}（已触发熔断）\n"
                f"- **诊断摘要**：\n```\n{combined[-1500:]}\n```\n"
            )
            atomic_write(errors_path, err_doc)
            update_task_state(state_path, batch_id, tasks, "无", f"工单 {tid} 同根因连续修复 2 次失败，已熔断置 blocked。")
            print(f"TASK_BLOCKED: {tid} fingerprint={fp}")
            return 1

        save_tasks(backlog_path, batch_id, tasks)

    return 1


if __name__ == "__main__":
    sys.exit(main())
