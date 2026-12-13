#!/usr/bin/env python3
"""ai-factory 队列模式（自动驾驶）：按批次队列无人值守地起草契约、拆工单、跑工厂、评审、合入。

工厂（run-factory.sh）只管一批之内的工单；队列模式在它外面补上取批次、规划、评审、合入四步，一批接一批往下跑。

用法（在终端里跑；在工作分支的工作间里，工厂在受保护分支上拒绝运行）：
    python3 .ai-factory/engine/autopilot.py [工作间目录，缺省当前目录]
    python3 .ai-factory/engine/autopilot.py --status [工作间目录]   只读地看进度：在不在跑、队列、当前工单做了多久、要用户处理的事

队列：<工作间>/.ai-factory/state/autopilot/QUEUE，一行一个批次编号，编号后可写一句说明，# 开头是注释。
每批依次走四步，状态记在 .ai-factory/state/autopilot/status/<批次>：
  planned   规划：查重、起草契约并自动冻结、拆工单
  built     工厂：逐张做工单，整批收尾跑 full 门禁；工厂中途退出且没有阻塞的工单时自动重启一次
  reviewed  评审：审一轮，只修阻断项，改了代码再过 full 门禁
  merged    合入：变基到主分支、快进合入主目录，再跑画像里的合入后命令
暂停：touch .ai-factory/state/PAUSE，工厂做完当前工单、队列模式走完当前一步就停（不要直接杀进程）；删掉它再启动，接着往下跑。
要用户定的事：批次置 needs-user，详情写进 needs/<批次>.md，汇总在 NEEDS_USER.md。规划阶段卡住的批次跳过、接着跑别的批次；
工厂、评审、合入阶段卡住就整条停下。用户处理完删掉该批的状态文件再启动。进度写在 LOG.md 和 STATUS.md；需要用户时发系统通知。

项目专属的内容都在画像 .ai-factory/project-profile.yaml 的 autopilot 一节（见 project-profile.template.yaml）。
"""
from __future__ import annotations

import datetime as _dt
import fcntl
import importlib.util
import os
import re
import subprocess
import sys
from pathlib import Path

DEFAULT_TIMEOUT = 2400
DEFAULT_LOCK_DIR = "~/.ai-factory/locks"

# 工厂控制面：由 ai-factory 同步进来、以主分支为准的文件
FRAMEWORK_PATHS = tuple(f".ai-factory/{d}/" for d in ("rules", "skills", "templates", "hooks", "scripts", "engine")) + (
    ".ai-factory/contracts/CONTRACT.template.md",)

STATUSES = ("planned", "built", "reviewed", "merged", "needs-user")


class Stop(Exception):
    """整条流水线停下，等用户处理。"""


class Paused(Exception):
    """用户要求暂停，走完当前一步停下，不算出问题。"""


class Autopilot:
    def __init__(self, worktree: Path) -> None:
        self.wt = worktree.resolve()
        self.rebased_from = ""   # 最近一次变基前的分叉点，合入前判断要不要重跑门禁
        self.ap = self.wt / ".ai-factory/state/autopilot"
        self.status_dir = self.ap / "status"
        self.needs_dir = self.ap / "needs"
        self.reports_dir = self.ap / "reports"
        self.archive_dir = self.ap / "archive"
        for d in (self.status_dir, self.needs_dir, self.reports_dir, self.archive_dir):
            d.mkdir(parents=True, exist_ok=True)
        self.backlog_path = self.wt / ".ai-factory/state/BACKLOG.yaml"
        self.engine = self._load_engine()
        rc, common = self.sh(["git", "rev-parse", "--path-format=absolute", "--git-common-dir"], log=False)
        if rc != 0:
            raise SystemExit(f"错误: {self.wt} 不是 Git 工作间")
        self.main_repo = Path(common.strip()).parent
        rc, branch = self.sh(["git", "rev-parse", "--abbrev-ref", "HEAD"], log=False)
        self.branch = branch.strip()
        self.repo_name = self.main_repo.name
        rc, main_branch = self.sh(["git", "-C", str(self.main_repo), "rev-parse", "--abbrev-ref", "HEAD"], log=False)
        self.main_branch = main_branch.strip() or "main"
        cfg = self.engine.load_profile(self.wt).get("autopilot")
        self.cfg: dict = cfg if isinstance(cfg, dict) else {}
        self.model = str(self.cfg.get("model") or "").strip()
        self.timeout = int(os.environ.get("AIF_AUTOPILOT_CLAUDE_TIMEOUT") or self.cfg.get("claude_timeout_seconds") or DEFAULT_TIMEOUT)
        self.lock_dir = Path(os.path.expanduser(str(self.cfg.get("lock_dir") or DEFAULT_LOCK_DIR)))

    def cfg_list(self, key: str) -> list[str]:
        val = self.cfg.get(key)
        if isinstance(val, list):
            return [str(v) for v in val if str(v).strip()]
        return [str(val)] if isinstance(val, str) and val.strip() else []

    def bullets(self, items: list[str], indent: str = "") -> str:
        return "\n".join(f"{indent}- {self.fill(i)}" for i in items) if items else f"{indent}- （画像里没有配）"

    def fill(self, text: str) -> str:
        """画像里的命令和说明可用 {main_repo} {branch} {worktree} 占位。"""
        return text.replace("{main_repo}", str(self.main_repo)).replace("{branch}", self.branch).replace("{worktree}", str(self.wt))

    # ---------- 基础 ----------
    def _load_engine(self):
        path = self.wt / ".ai-factory/engine/factory.py"
        sys.path.insert(0, str(path.parent))
        sys.path.insert(0, str(self.wt / ".ai-factory/scripts"))
        spec = importlib.util.spec_from_file_location("aif_engine", path)
        mod = importlib.util.module_from_spec(spec)
        assert spec.loader is not None
        spec.loader.exec_module(mod)
        return mod

    def sh(self, cmd: list[str], cwd: Path | None = None, timeout: int | None = None, log: bool = True) -> tuple[int, str]:
        try:
            p = subprocess.run(cmd, cwd=cwd or self.wt, stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                               text=True, timeout=timeout)
            rc, out = p.returncode, p.stdout
        except subprocess.TimeoutExpired as e:
            raw = e.stdout or ""
            rc, out = 124, raw.decode("utf-8", errors="replace") if isinstance(raw, (bytes, bytearray)) else raw
            out += f"\n[AUTOPILOT] 超时 {timeout} 秒"
        if log and rc != 0:
            self.log(f"命令失败（{rc}）：{' '.join(cmd)[:200]}\n```\n{out[-1500:]}\n```")
        return rc, out

    # 工厂输出里要实时报给用户的行：每张工单开始、修复、跑门禁、完成、阻塞，整批 full 门禁
    FACTORY_PROGRESS = ("PAUSED:", "PROGRESS:", "TASK_", "RESUME:", "ENV_BLOCKED:", "FULL_GATE_FAILED", "WARN:", "REFUSED:", "COMMIT_FAILED:")

    FACTORY_WORDS = {"PAUSED:": "", "PROGRESS:": "", "TASK_DONE:": "完成 ", "TASK_STOPPED:": "执行者声明做不了，阻塞 ",
                     "TASK_BLOCKED:": "修不过，阻塞 ", "RESUME:": "续做 ", "ENV_BLOCKED:": "环境问题，暂停 ",
                     "FULL_GATE_FAILED:": "整批 full 门禁没过", "COMMIT_FAILED:": "提交失败 ", "WARN:": "", "REFUSED:": "拒绝运行："}

    def run_factory(self, batch: str) -> tuple[int, str]:
        """跑工厂，边跑边把进度行写进终端和 LOG.md；返回退出码和完整输出。"""
        proc = subprocess.Popen(["bash", ".ai-factory/scripts/run-factory.sh"], cwd=self.wt, stdout=subprocess.PIPE,
                                stderr=subprocess.STDOUT, text=True, errors="replace", bufsize=1)
        lines = []
        assert proc.stdout is not None
        for line in proc.stdout:
            lines.append(line)
            text = line.strip()
            if text.startswith(self.FACTORY_PROGRESS):
                for tag, word in self.FACTORY_WORDS.items():
                    if text.startswith(tag):
                        text = word + text[len(tag):].strip()
                        break
                self.log(f"{batch} {text}")
        return proc.wait(), "".join(lines)

    def log(self, msg: str) -> None:
        line = f"- {_dt.datetime.now():%Y-%m-%d %H:%M:%S} {msg}"
        print(line, flush=True)
        with open(self.ap / "LOG.md", "a", encoding="utf-8") as f:
            f.write(line + "\n")

    def notify(self, title: str, msg: str) -> None:
        import shutil
        if not shutil.which("osascript"):
            return
        esc = lambda t: t.replace("\\", "\\\\").replace('"', '\\"')
        script = f'display notification "{esc(msg[:180])}" with title "{esc(title[:60])}"'
        subprocess.run(["osascript", "-e", script], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)

    def status(self, batch: str) -> str:
        f = self.status_dir / batch
        return f.read_text(encoding="utf-8").strip() if f.is_file() else ""

    def set_status(self, batch: str, st: str) -> None:
        assert st in STATUSES
        (self.status_dir / batch).write_text(st + "\n", encoding="utf-8")
        self.log(f"{batch} → {st}")

    def needs_user(self, batch: str, reason: str, detail: str = "") -> None:
        f = self.needs_dir / f"{batch}.md"
        head = f"# {batch} 等用户处理\n\n- 时间：{_dt.datetime.now():%Y-%m-%d %H:%M}\n- 原因：{reason}\n"
        if detail:
            head += f"\n{detail}\n"
        if f.is_file():
            # 规划或评审步骤已写好问题清单的，原因放在最前面，清单保留在后面
            head += "\n---\n\n" + f.read_text(encoding="utf-8")
        f.write_text(head, encoding="utf-8")
        self.set_status(batch, "needs-user")
        self.write_needs_summary()
        self.notify(f"自动驾驶：{batch} 要你处理", reason)

    def write_needs_summary(self) -> None:
        lines = ["# 等用户处理的批次", "", "处理完删掉 `status/<批次>` 再启动自动驾驶；工厂阻塞的，按 `ERRORS_ACTIVE.md` 处理后把 `BACKLOG.yaml` 里阻塞的工单改回 `pending`。", ""]
        for f in sorted(self.needs_dir.glob("*.md")):
            b = f.stem
            if self.status(b) == "needs-user":
                first = next((l for l in f.read_text(encoding="utf-8").splitlines() if l.startswith("- 原因：")), "")
                lines.append(f"- `{b}`：{first.removeprefix('- 原因：')}（详情 `needs/{b}.md`）")
        (self.ap / "NEEDS_USER.md").write_text("\n".join(lines) + "\n", encoding="utf-8")

    def queue(self) -> list[tuple[str, str]]:
        qf = self.ap / "QUEUE"
        if not qf.is_file():
            raise SystemExit(f"错误: 没有队列文件 {qf}")
        items = []
        for raw in qf.read_text(encoding="utf-8").splitlines():
            s = raw.strip()
            if not s or s.startswith("#"):
                continue
            batch, _, note = s.partition(" ")
            items.append((batch, note.strip()))
        return items

    # ---------- 状态检查 ----------
    def tasks(self) -> tuple[dict, list[dict]]:
        return self.engine.load_backlog(self.backlog_path)

    def reset_backlog(self) -> None:
        self.engine.save_backlog(self.backlog_path, {"version": "1.0", "batch_id": "NONE"}, [])
        err = self.wt / ".ai-factory/state/ERRORS_ACTIVE.md"
        if err.is_file():
            err.write_text("# .ai-factory/state/ERRORS_ACTIVE.md\n", encoding="utf-8")

    def dirty(self) -> list[str]:
        rc, out = self.sh(["git", "-c", "core.quotepath=false", "status", "--porcelain", "-uall"], log=False)
        return [l[3:] for l in out.splitlines() if l.strip()]

    def factory_running(self) -> bool:
        rc, out = self.sh(["pgrep", "-f", ".ai-factory/engine/factory.py"], log=False)
        for pid in out.split():
            rc2, cwd = self.sh(["lsof", "-a", "-p", pid, "-d", "cwd", "-Fn"], log=False)
            if any(l == f"n{self.wt}" for l in cwd.splitlines()):
                return True
        return False

    def union_paths(self) -> list[str]:
        _, tasks = self.tasks()
        seen: list[str] = []
        for t in tasks:
            for p in t.get("allowed_paths", []):
                if p not in seen:
                    seen.append(p)
        return seen

    def contract_of(self, batch: str) -> str:
        hits = sorted((self.wt / ".ai-factory/contracts").glob(f"CONTRACT-{batch}-*.md"))
        hits += sorted((self.wt / ".ai-factory/contracts").glob(f"CONTRACT-{batch}.md"))
        return str(hits[0].relative_to(self.wt)) if hits else ""

    @staticmethod
    def marker(out: str, name: str) -> tuple[str, str]:
        for line in reversed(out.strip().splitlines()):
            m = re.match(rf"^\W*{name}:\s*(\w+)\s*(.*)$", line.strip())
            if m:
                return m.group(1).upper(), m.group(2).strip()
        return "", ""

    def claude(self, prompt: str, tools: list[str]) -> tuple[int, str]:
        cmd = ["claude", "-p", prompt, "--permission-mode", "acceptEdits", "--allowedTools", ",".join(tools)]
        if self.model:
            cmd += ["--model", self.model]
        return self.sh(cmd, timeout=self.timeout)

    def profile_tools(self) -> list[str]:
        cfg = self.engine.load_profile(self.wt).get("claude")
        tools = list(cfg.get("allowed_tools", [])) if isinstance(cfg, dict) else []
        for t in ("Read", "Grep", "Glob", "Edit", "Write", "Agent", "Bash(bash .ai-factory/scripts/gate.sh:*)"):
            if t not in tools:
                tools.append(t)
        return tools

    def rebase_main(self, batch: str) -> bool:
        """变基到 main；返回 main 是否带来了新提交。冲突就停。"""
        rc, before = self.sh(["git", "rev-parse", "HEAD"], log=False)
        rc, base_before = self.sh(["git", "merge-base", "HEAD", self.main_branch], log=False)
        rc, main_head = self.sh(["git", "rev-parse", self.main_branch], log=False)
        if base_before.strip() == main_head.strip():
            return False
        self.rebased_from = base_before.strip()
        rc, out = self.sh(["git", "rebase", self.main_branch], log=False)
        resolved: set[str] = set()
        # 工厂控制面（同步进来的 ai-factory 文件）以主分支为准：工作分支上同步过旧版本、主分支又同步了新版本时，
        # 变基会在这些文件上冲突，取主分支的版本接着变基；别处有冲突照旧停下交用户
        while rc != 0:
            _, conflicted = self.sh(["git", "-c", "core.quotepath=false", "diff", "--name-only", "--diff-filter=U"], log=False)
            files = [f for f in conflicted.splitlines() if f.strip()]
            if not files or not all(f.startswith(FRAMEWORK_PATHS) for f in files):
                self.sh(["git", "rebase", "--abort"], log=False)
                self.needs_user(batch, f"变基到 {self.main_branch} 有冲突，已放弃变基", f"```\n{out[-2000:]}\n```")
                raise Stop(f"{batch} 变基冲突")
            if self.sh(["git", "checkout", "--ours", "--", *files])[0] != 0 or self.sh(["git", "add", "--", *files])[0] != 0:
                self.sh(["git", "rebase", "--abort"], log=False)
                raise Stop(f"{batch} 变基时取主分支的工厂文件失败")
            resolved.update(files)
            staged, _ = self.sh(["git", "diff", "--cached", "--quiet"], log=False)
            # 取主分支版本后这个提交没剩改动（纯同步提交）就跳过它
            step = ["rebase", "--skip"] if staged == 0 else ["-c", "core.editor=true", "rebase", "--continue"]
            rc, out = self.sh(["git", *step], log=False)
        if resolved:
            self.log(f"{batch} 变基时 {len(resolved)} 个工厂文件冲突，按 {self.main_branch} 的版本处理")
        self.log(f"{batch} 已变基到 {self.main_branch} {main_head.strip()[:8]}")
        return True

    # ---------- 四步 ----------
    def step_plan(self, batch: str, note: str) -> str:
        """返回 READY / SKIP / NEEDS_USER。"""
        meta, tasks = self.tasks()
        if tasks and meta.get("batch_id") == batch:
            self.log(f"{batch} 已有工单，沿用")
            self.set_status(batch, "planned")
            return "READY"
        if tasks and any(t.get("status") != "done" for t in tasks):
            raise Stop(f"工单队列里还有别的批次 {meta.get('batch_id')} 没做完")
        if self.dirty():
            raise Stop(f"工作间有未提交的改动：{self.dirty()[:5]}")
        self.reset_backlog()
        self.rebase_main(batch)
        prompt = PLAN_PROMPT.format(batch=batch, note=note or "见计划文件", main=self.main_branch,
                                    read_first=self.bullets(self.cfg_list("rules_files") + self.cfg_list("plan_inputs")),
                                    needs_user=self.bullets(self.cfg_list("needs_user"), indent="   "),
                                    self_decide=self.fill(str(self.cfg.get("self_decide") or "")),
                                    needs=f".ai-factory/state/autopilot/needs/{batch}.md",
                                    today=f"{_dt.date.today():%Y-%m-%d}")
        tools = ["Read", "Grep", "Glob", "Edit", "Write", "Agent", "Bash(git log:*)", "Bash(git show:*)",
                 "Bash(git diff:*)", "Bash(git status:*)", "Bash(git grep:*)", "Bash(ls:*)"] + self.cfg_list("plan_tools")
        self.log(f"{batch} 规划开始")
        rc, out = self.claude(prompt, tools)
        verdict, why = self.marker(out, "AUTOPILOT_PLAN")
        stray = [p for p in self.dirty() if not p.startswith(".ai-factory/contracts/")]
        if verdict != "READY":
            for p in self.dirty():
                if p.startswith(".ai-factory/contracts/"):
                    (self.wt / p).unlink(missing_ok=True)
            self.reset_backlog()
            if stray:
                self.needs_user(batch, f"规划步骤改了不该改的文件：{stray[:5]}")
                raise Stop(f"{batch} 规划改了契约以外的文件")
        if verdict == "SKIP":
            self.log(f"{batch} 跳过：{why}")
            return "SKIP"
        if verdict == "NEEDS_USER":
            self.needs_user(batch, why or "规划时发现要用户定的事")
            return "NEEDS_USER"
        if verdict != "READY":
            self.needs_user(batch, f"规划步骤没有给出结论（退出码 {rc}）", f"```\n{out[-2000:]}\n```")
            return "NEEDS_USER"
        if stray:
            self.needs_user(batch, f"规划步骤改了契约以外的文件：{stray[:5]}")
            raise Stop(f"{batch} 规划改了契约以外的文件")
        meta, tasks = self.tasks()
        bad = [t.get("id") for t in tasks if not t.get("allowed_paths") or not t.get("acceptance")]
        if meta.get("batch_id") != batch or not tasks or bad or not self.contract_of(batch):
            self.reset_backlog()
            self.needs_user(batch, "规划结果不完整（契约缺失、工单为空或缺白名单、验收标准）",
                            f"batch_id={meta.get('batch_id')} 工单数={len(tasks)} 缺字段={bad}")
            return "NEEDS_USER"
        self.sh(["git", "add", ".ai-factory/contracts"])
        rc, _ = self.sh(["git", "commit", "-q", "-m", f"契约({batch}): 自动驾驶起草并冻结，拆 {len(tasks)} 张工单"])
        if rc != 0:
            raise Stop(f"{batch} 契约提交失败")
        self.set_status(batch, "planned")
        return "READY"

    def step_build(self, batch: str) -> None:
        if self.factory_running():
            raise Stop("这个工作间里已有工厂在跑，等它结束再启动自动驾驶")
        for run in (1, 2):
            self.log(f"{batch} 工厂开始" if run == 1 else f"{batch} 工厂中途退出，留下做了一半的工单，自动重启一次")
            rc, out = self.run_factory(batch)
            meta, tasks = self.tasks()
            blocked = [t["id"] for t in tasks if t.get("status") == "blocked"]
            pending = [t["id"] for t in tasks if t.get("status") in ("pending", "running")]
            # 引擎正常退出不会留下 running 的工单；留下了说明它中途死了（被杀、崩溃），重启一次，引擎接着中断的工单做。
            # 阻塞、环境问题（工单留在 pending）照常找人。
            if not any(t.get("status") == "running" for t in tasks):
                break
        if "PAUSED:" in out and not blocked:
            raise Paused(f"{batch} 工厂做完当前工单")
        errors = (self.wt / ".ai-factory/state/ERRORS_ACTIVE.md")
        err_text = errors.read_text(encoding="utf-8") if errors.is_file() else ""
        if blocked or pending:
            self.needs_user(batch, f"工厂没做完：阻塞 {blocked}，未做 {pending}",
                            f"## ERRORS_ACTIVE\n\n{err_text[-3000:]}\n\n## 工厂输出末尾\n\n```\n{out[-1500:]}\n```")
            raise Stop(f"{batch} 工厂阻塞")
        full_log = self.wt / ".ai-factory/runtime/logs/gate-full.log"
        flag = self.ap / f"fullfail-{batch}.log"
        if rc != 0:
            flag.write_text(full_log.read_text(encoding="utf-8") if full_log.is_file() else out, encoding="utf-8")
            self.log(f"{batch} 工单全部完成，整批 full 门禁没过，交评审步骤修")
        else:
            flag.unlink(missing_ok=True)
        self.set_status(batch, "built")

    def full_gate(self) -> tuple[int, str]:
        return self.sh(["bash", ".ai-factory/scripts/gate.sh", "full", ""], log=False)

    def step_review(self, batch: str) -> None:
        union = self.union_paths()
        contract = self.contract_of(batch)
        flag = self.ap / f"fullfail-{batch}.log"
        report = f".ai-factory/state/autopilot/reports/{batch}-review.md"
        tools = self.profile_tools()
        fail_log = flag.read_text(encoding="utf-8")[-3000:] if flag.is_file() else ""
        for attempt in (1, 2):
            prompt = REVIEW_PROMPT.format(
                batch=batch, contract=contract or "（无）", union=" ".join(union), main=self.main_branch,
                read_first=self.bullets(self.cfg_list("rules_files")),
                review_focus=self.bullets(self.cfg_list("review_focus")),
                needs_user=self.bullets(self.cfg_list("needs_user"), indent="  "),
                report=report, needs=f".ai-factory/state/autopilot/needs/{batch}.md",
                full_fail=(f"\n整批 full 门禁没过，先修好它（日志末尾）：\n```\n{fail_log}\n```\n" if fail_log else ""))
            self.log(f"{batch} 评审第 {attempt} 轮开始")
            rc, out = self.claude(prompt, tools)
            verdict, why = self.marker(out, "AUTOPILOT_REVIEW")
            outside = [p for p in self.dirty()
                       if not any(p == a.rstrip("/") or p.startswith(a.rstrip("/") + "/") for a in union)]
            if outside:
                self.needs_user(batch, f"评审改了白名单以外的文件：{outside[:5]}")
                raise Stop(f"{batch} 评审越界")
            changed = bool(self.dirty())
            if changed:
                self.sh(["git", "add", "-A"])
                self.sh(["git", "commit", "-q", "-m", f"评审修正({batch}): 修阻断项（自动驾驶）"])
            if verdict == "NEEDS_USER":
                self.needs_user(batch, why or "评审发现要用户定的事", f"评审报告：`{report}`")
                raise Stop(f"{batch} 评审要用户定")
            if verdict != "PASS":
                self.needs_user(batch, f"评审步骤没有给出结论（退出码 {rc}）", f"```\n{out[-2000:]}\n```")
                raise Stop(f"{batch} 评审无结论")
            if not changed and not fail_log:
                # 评审没改代码，工厂收尾时 full 门禁已过，不重复构建
                self.set_status(batch, "reviewed")
                return
            rc_full, out_full = self.full_gate()
            if rc_full == 0:
                flag.unlink(missing_ok=True)
                self.set_status(batch, "reviewed")
                return
            if rc_full == 10:
                self.needs_user(batch, "full 门禁报环境问题或需要全量构建（退出码 10）", f"```\n{out_full[-2000:]}\n```")
                raise Stop(f"{batch} full 门禁要人处理")
            fail_log = out_full[-3000:]
            self.log(f"{batch} 评审后 full 门禁没过（第 {attempt} 轮）")
        self.needs_user(batch, "评审修了两轮，full 门禁仍没过", f"```\n{fail_log}\n```")
        raise Stop(f"{batch} full 门禁修不过")

    def area_of(self, path: str) -> str | None:
        """改动归哪一片：前端（顶层目录有 package.json）、文档、后端；工厂控制面不算。"""
        top = path.split("/", 1)[0]
        if top == ".ai-factory":
            return None
        docs_dirs = self.cfg_list("docs_dirs") or ["docs"]
        if top in docs_dirs or ("/" not in path and path.endswith(".md")):
            return "docs"
        if "/" in path and (self.wt / top / "package.json").is_file():
            return "web:" + top
        return "backend"

    def overlap_with_main(self, old_base: str) -> set[str]:
        """变基后，主分支从 old_base 起新进来的改动与本批改动共同涉及的片区。"""
        def areas(rng: str) -> set[str]:
            _, out = self.sh(["git", "-c", "core.quotepath=false", "diff", "--name-only", rng], log=False)
            return {a for a in (self.area_of(f) for f in out.splitlines() if f.strip()) if a}
        return areas(f"{old_base}..{self.main_branch}") & areas(f"{self.main_branch}...HEAD")

    def approval_hits(self) -> list[str]:
        """画像 autopilot.merge_approval.paths_file 列的关键目录：本批改到的文件。没配就不拦。"""
        ma = self.cfg.get("merge_approval")
        rel = str(ma.get("paths_file") or "").strip() if isinstance(ma, dict) else ""
        conf = self.main_repo / rel if rel else None
        if conf is None or not conf.is_file():
            return []
        prefixes = [l.strip() for l in conf.read_text(encoding="utf-8").splitlines()
                    if l.strip() and not l.lstrip().startswith("#")]
        rc, out = self.sh(["git", "-c", "core.quotepath=false", "diff", "--name-only", f"{self.main_branch}...HEAD"], log=False)
        return [f for f in out.splitlines() if any(f.startswith(p.rstrip("/")) for p in prefixes)]

    def step_merge(self, batch: str) -> None:
        # 同一仓库的几个工作间轮流合入；在主目录上直接提交的工具（例如同步工厂）也拿这把锁
        lock_path = self.lock_dir / f"aif-merge-{self.repo_name}.lock"
        self.lock_dir.mkdir(parents=True, exist_ok=True)
        with open(lock_path, "w") as lock:
            fcntl.flock(lock, fcntl.LOCK_EX)
            moved = self.rebase_main(batch)
            overlap = self.overlap_with_main(self.rebased_from) if moved else set()
            if overlap - {"docs"}:
                rc, out = self.sh(["bash", ".ai-factory/scripts/gate.sh", "quick", ""], log=False)
            elif "docs" in overlap:
                docs_check = str(self.cfg.get("docs_check_command") or "").strip()
                if docs_check:
                    rc, out = self.sh(["bash", "-c", self.fill(docs_check)], log=False)
                else:
                    rc, out = self.sh(["bash", ".ai-factory/scripts/gate.sh", "quick", ""], log=False)
            else:
                rc, out = 0, ""
                if moved:
                    self.log(f"{batch} {self.main_branch} 新进来的改动和本批不在同一片代码，不重跑 quick 门禁")
            if moved:
                if rc != 0:
                    self.needs_user(batch, f"变基到新的 {self.main_branch} 后门禁没过", f"```\n{out[-2000:]}\n```")
                    raise Stop(f"{batch} 变基后门禁没过")
            hits = self.approval_hits()
            if hits:
                ma = self.cfg.get("merge_approval") or {}
                hint = self.fill(str(ma.get("register_hint") or "").strip()) if isinstance(ma, dict) else ""
                self.needs_user(batch, "改到关键目录，合入前要用户确认并登记",
                                "关键文件：\n" + "\n".join(f"- `{h}`" for h in hits[:30]) +
                                (f"\n\n登记：`{hint}`" if hint else ""))
                raise Stop(f"{batch} 关键目录待登记")
            rc, out = self.sh(["git", "-C", str(self.main_repo), "merge", "--ff-only", self.branch])
            if rc != 0:
                self.needs_user(batch, "快进合入失败", f"```\n{out[-2000:]}\n```")
                raise Stop(f"{batch} 合入失败")
            self.log(f"{batch} 已合入 {self.repo_name} {self.main_branch}")
            # 合入后命令（例如重装本机快照）：失败只通知，不挡流水线
            for cmd in self.cfg_list("after_merge"):
                rc, out = self.sh(["bash", "-c", self.fill(cmd)])
                if rc != 0:
                    self.notify("自动驾驶：合入后命令失败", cmd[:120])
        _, tasks = self.tasks()
        self.engine.save_backlog(self.archive_dir / f"{batch}-BACKLOG.yaml", {"version": "1.0", "batch_id": batch}, tasks)
        self.reset_backlog()
        self.set_status(batch, "merged")

    # ---------- 主循环 ----------
    def run(self) -> int:
        if self.factory_running():
            print("这个工作间里已有工厂在跑，等它结束再启动自动驾驶。")
            return 1
        lock = open(self.ap / ".lock", "w")
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            print("这个工作间已有一个自动驾驶在跑。")
            return 1
        self.log(f"自动驾驶启动：{self.wt}（分支 {self.branch}）")
        try:
            while True:
                progressed = False
                for batch, note in self.queue():
                    st = self.status(batch)
                    if st in ("merged", "needs-user"):
                        continue
                    self.check_pause()
                    if st == "":
                        r = self.step_plan(batch, note)
                        if r != "READY":
                            continue
                        st = "planned"
                        self.check_pause()
                    if st == "planned":
                        self.step_build(batch)
                        st = "built"
                        self.check_pause()
                    if st == "built":
                        self.step_review(batch)
                        st = "reviewed"
                        self.check_pause()
                    if st == "reviewed":
                        self.step_merge(batch)
                        progressed = True
                if not progressed:
                    break
        except Paused as e:
            self.log(f"按要求暂停（{e}）；删掉 .ai-factory/state/PAUSE 再启动就接着跑")
            self.write_status()
            self.notify("自动驾驶已暂停", str(e))
            return 0
        except Stop as e:
            self.log(f"停下：{e}")
            self.write_status()
            self.notify("自动驾驶停下了", str(e))
            return 2
        self.write_status()
        left = [b for b, _ in self.queue() if self.status(b) != "merged"]
        msg = "队列全部合入" if not left else f"这一轮跑完，未合入：{' '.join(left)}"
        self.log(msg)
        self.notify("自动驾驶跑完一轮", msg)
        return 0

    def paused(self) -> bool:
        return (self.wt / ".ai-factory/state/PAUSE").exists()

    def check_pause(self) -> None:
        if self.paused():
            raise Paused("在两步之间")

    def write_status(self) -> None:
        lines = [f"# 自动驾驶状态（{_dt.datetime.now():%Y-%m-%d %H:%M}）", "", f"工作间 `{self.wt}`，分支 `{self.branch}`。", "",
                 "| 批次 | 状态 | 说明 |", "| :--- | :--- | :--- |"]
        for b, note in self.queue():
            lines.append(f"| {b} | {self.status(b) or '待规划'} | {note} |")
        lines += ["", "要用户处理的见 `NEEDS_USER.md`，过程见 `LOG.md`。"]
        (self.ap / "STATUS.md").write_text("\n".join(lines) + "\n", encoding="utf-8")
        self.write_needs_summary()


PLAN_PROMPT = """你是 ai-factory 队列模式的规划步骤，本次只处理批次 {batch}（{note}）。无人值守：不要反问，不要等确认。对用户可见的文字一律用简体中文。

先读（互不依赖的读取同一轮并发；大范围搜索派只读子代理，指定 sonnet 或 haiku 模型）：
- 本仓库 CLAUDE.md、.ai-factory/rules/、.ai-factory/contracts/ 下已有契约（格式照 CONTRACT.template.md 和已有契约）
{read_first}

按顺序判断，命中就停：
1. 依赖没就绪：本批依赖的批次还没合入 {main}（看 git log {main} 和代码），或它要用的定稿还没写定 → 不写任何文件，最后一行输出 `AUTOPILOT_PLAN: SKIP <一句话原因>`。
2. 要用户定：本批挡在用户没定过的事上，包括：
{needs_user}
   → 把每个问题写进 {needs}：问题、推荐（放第一位）、理由、代价、能不能撤回；不写契约和工单；最后一行输出 `AUTOPILOT_PLAN: NEEDS_USER <一句话>`。{self_decide}
3. 否则起草并拆单：
   - 查重：已经实现的不重做，契约写明现状。
   - 契约写进 .ai-factory/contracts/CONTRACT-{batch}-<英文短名>.md，状态写"Frozen（自动驾驶冻结，{today}）"，写清依据的文档章节和登记编号、范围、不做的事、接口与数据结构、错误码、验收标准、自定事项。
   - 工单写进 .ai-factory/state/BACKLOG.yaml（整份覆盖），格式：
     version: "1.0"
     batch_id: "{batch}"
     tasks:
       - id: "{batch}-01"
         title: "{batch} <做什么>"
         status: "pending"
         depends_on: []
         allowed_paths: ["<目录或文件>", ...]
         out_of_scope: ["<不做的事>", ...]
         acceptance: ["要读：<文件列表>；要改：<文件列表>", "<验收条目>", ..., "quick 门禁通过"]
         retry_count: 0
         error_fingerprint: null
     粒度、白名单（含受影响的旧测试）、依赖按 .ai-factory/rules/workflow.md 第 5 条；先拆契约测试骨架工单，实现工单 depends_on 它；acceptance 第一条写清要读、要改的文件，让执行者少翻代码；要同步的文档随功能放进对应工单。
   - 只写这两类文件（契约和 BACKLOG.yaml），不改代码、不提交。
   - 最后一行输出 `AUTOPILOT_PLAN: READY`。
"""

REVIEW_PROMPT = """你是 ai-factory 队列模式的评审步骤，批次 {batch} 的工单已由工厂做完并逐张提交（看 `git log {main}..HEAD`、`git diff {main}...HEAD`）。契约：{contract}。无人值守：不要反问，不要等确认。对用户可见的文字一律用简体中文。
{full_fail}
先读本仓库 CLAUDE.md、契约，以及：
{read_first}

评审一轮：正确性、是否符合契约和项目文档、边界与异常、并发与幂等、安全与租户隔离、测试是否真实（含不该成功的一定失败的反向用例）、文档是否同步、命名和结构。另外：
{review_focus}
- 仓库 .claude/agents/ 下有评审类子代理（文件名含 reviewer）的，各审一遍。
- 大范围搜索派只读子代理，指定 sonnet 或 haiku 模型。

处理：
- 只修阻断项（会出错、不符合契约或项目文档、有安全口子、测试假通过）。不许删改已有测试断言来迁就代码。
- 只改这些路径：{union}。不要提交，提交由队列模式做。
- 改完跑 `bash .ai-factory/scripts/gate.sh quick "{union}"` 修到通过。
- 评审报告写进 {report}：阻断项和怎么修的、没修的建议（留给下一批）。
- 发现必须用户定的事，包括：
{needs_user}
  写进报告，也写进 {needs}（问题、推荐、理由、代价、能不能撤回），最后一行输出 `AUTOPILOT_REVIEW: NEEDS_USER <一句话>`。
- 否则最后一行输出 `AUTOPILOT_REVIEW: PASS`。
"""


# ---------- 只读看进度（--status） ----------
STATUS_NAME = {"planned": "已规划", "built": "工单做完", "reviewed": "已评审", "merged": "已合入", "needs-user": "等你处理"}
# 工单粒度约 10 分钟（rules/workflow.md 第 5 条），做到 1.5 倍还没完就提示
TICKET_WARN_MINUTES = 15
_LOG_RE = re.compile(r"^- (\d{4}-\d{2}-\d{2} \d{2}:\d{2}:\d{2}) (.*)$")


def _git(wt: Path, *args: str) -> str:
    p = subprocess.run(["git", "-C", str(wt), *args], stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, text=True)
    return p.stdout.strip() if p.returncode == 0 else ""


def _running_here(wt: Path) -> tuple[bool, bool]:
    """(队列模式在跑, 工厂在跑)：按进程命令行和当前目录判断。"""
    p = subprocess.run(["pgrep", "-fl", "engine/autopilot.py|engine/factory.py"], stdout=subprocess.PIPE,
                       stderr=subprocess.DEVNULL, text=True)
    ap_on = fac_on = False
    for line in p.stdout.splitlines():
        pid, _, cmdline = line.partition(" ")
        if "--status" in cmdline:
            continue
        q = subprocess.run(["lsof", "-a", "-p", pid, "-d", "cwd", "-Fn"], stdout=subprocess.PIPE,
                           stderr=subprocess.DEVNULL, text=True)
        cwd = next((l[1:] for l in q.stdout.splitlines() if l.startswith("n")), "")
        if cwd != str(wt):
            continue
        ap_on = ap_on or "autopilot.py" in cmdline
        fac_on = fac_on or "factory.py" in cmdline
    return ap_on, fac_on


def _minutes(since: _dt.datetime) -> int:
    return int((_dt.datetime.now() - since).total_seconds() // 60)


def print_status(wt: Path) -> int:
    wt = wt.resolve()
    ap = wt / ".ai-factory/state/autopilot"
    branch = _git(wt, "branch", "--show-current")
    dirty = len(_git(wt, "status", "--porcelain").splitlines())
    ap_on, fac_on = _running_here(wt)
    print(f"## {wt.name}（分支 {branch}，未提交改动 {dirty} 个）")
    paused = (wt / ".ai-factory/state/PAUSE").exists()
    print(f"- 队列模式：{'在跑' if ap_on else '没在跑'}；工厂：{'在跑' if fac_on else '没在跑'}"
          + ("；**已要求暂停**（走完当前一步就停；删掉 .ai-factory/state/PAUSE 再启动接着跑）" if paused else ""))

    queue = []
    if (ap / "QUEUE").is_file():
        for line in (ap / "QUEUE").read_text(encoding="utf-8").splitlines():
            if line.strip() and not line.lstrip().startswith("#"):
                b = line.split()[0]
                st = (ap / "status" / b).read_text().strip() if (ap / "status" / b).is_file() else ""
                queue.append((b, st))
    if queue:
        merged = sum(1 for _, st in queue if st == "merged")
        active = [f"{b}（{STATUS_NAME.get(st, st)}）" for b, st in queue if st and st not in ("merged", "needs-user")]
        nxt = next((b for b, st in queue if not st), "无")
        print(f"- 队列：共 {len(queue)} 批，已合入 {merged} 批；进行中 {'、'.join(active) or '无'}；下一批 {nxt}")
    else:
        print("- 队列：没有（这个工作间不走队列模式）")

    log_lines = []
    if (ap / "LOG.md").is_file():
        for line in (ap / "LOG.md").read_text(encoding="utf-8").splitlines():
            m = _LOG_RE.match(line)
            if m:
                log_lines.append((_dt.datetime.strptime(m.group(1), "%Y-%m-%d %H:%M:%S"), m.group(2)))

    backlog = wt / ".ai-factory/state/BACKLOG.yaml"
    tasks: list[dict] = []
    meta: dict = {}
    if backlog.is_file():
        sys.path.insert(0, str(wt / ".ai-factory/scripts"))
        spec = importlib.util.spec_from_file_location("aif_engine_status", wt / ".ai-factory/engine/factory.py")
        mod = importlib.util.module_from_spec(spec)
        assert spec.loader is not None
        spec.loader.exec_module(mod)
        meta, tasks = mod.load_backlog(backlog)
    if tasks:
        cnt: dict[str, int] = {}
        for t in tasks:
            cnt[t.get("status", "?")] = cnt.get(t.get("status", "?"), 0) + 1
        blocked = [t["id"] for t in tasks if t.get("status") == "blocked"]
        print(f"- 当前批次 {meta.get('batch_id', '')}：工单 {len(tasks)} 张，完成 {cnt.get('done', 0)}，待做 {cnt.get('pending', 0)}"
              + (f"，阻塞 {'、'.join(blocked)}" if blocked else ""))
        exec_limit = int(os.environ.get("CLAUDE_TIMEOUT_SECONDS", "1200")) // 60
        for t in (t for t in tasks if t.get("status") == "running"):
            tid = t["id"]
            mine = [(ts, msg) for ts, msg in log_lines if f" {tid} " in f" {msg} "]
            starts = [ts for ts, msg in mine if f"{tid} 开始执行" in msg]
            if not (fac_on and starts and mine):
                print(f"- 正在做：{tid} {t.get('title', '')}" + ("" if fac_on else "（工厂没在跑，下次启动接着做）"))
                continue
            total = _minutes(starts[-1])
            phase_at, phase_msg = mine[-1]
            phase = phase_msg.split(tid, 1)[1].lstrip("：: ")
            phase = "跑 quick 门禁" if "门禁" in phase else (phase.split("：")[0] if "修复" in phase else "执行中")
            print(f"- 正在做：{tid} {t.get('title', '')}")
            print(f"  已做 {total} 分钟；当前{phase}，{_minutes(phase_at)} 分钟")
            warns = []
            if total >= TICKET_WARN_MINUTES:
                warns.append(f"超过 {TICKET_WARN_MINUTES} 分钟（工单粒度约 10 分钟）")
            if phase != "跑 quick 门禁" and _minutes(phase_at) >= exec_limit:
                warns.append(f"这一次执行已到 {exec_limit} 分钟时限，引擎会按超时处理")
            if phase == "跑 quick 门禁" and _minutes(phase_at) >= 10:
                warns.append("门禁跑了 10 分钟以上，可能在排队等构建锁或构建变慢")
            if warns:
                print(f"  **注意：{'；'.join(warns)}**")
    if log_lines:
        ts, msg = log_lines[-1]
        print(f"- 最近一条（{_minutes(ts)} 分钟前）：{ts:%H:%M:%S} {msg}")
    waiting = [b for b, st in queue if st == "needs-user"]
    if waiting:
        print(f"- **要你处理：{'、'.join(waiting)}**，详情见 {ap / 'NEEDS_USER.md'}")
    return 0


def ensure_claude_on_path() -> bool:
    """终端的 PATH 里不一定有 claude（例如从应用的终端面板启动）；找到后放进 PATH，工厂引擎也靠它。"""
    import shutil
    if shutil.which("claude"):
        return True
    for d in (Path.home() / ".local/bin", Path.home() / ".claude/local", Path("/opt/homebrew/bin"), Path("/usr/local/bin")):
        if (d / "claude").exists():
            os.environ["PATH"] = f"{d}{os.pathsep}{os.environ.get('PATH', '')}"
            return True
    return False


def main() -> int:
    if len(sys.argv) >= 2 and sys.argv[1] == "--status":
        return print_status(Path(sys.argv[2] if len(sys.argv) > 2 else "."))
    if len(sys.argv) > 2 or (len(sys.argv) == 2 and sys.argv[1] in ("-h", "--help")):
        print(__doc__)
        return 1
    if not ensure_claude_on_path():
        print("错误: 找不到 claude 命令，先安装并登录 Claude Code 命令行")
        return 1
    return Autopilot(Path(sys.argv[1] if len(sys.argv) == 2 else ".")).run()


if __name__ == "__main__":
    sys.exit(main())
