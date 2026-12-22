#!/usr/bin/env python3
"""引擎回归测试：python3 tests/test_engine.py。改了 engine/ 或 scripts/ 才跑；用假的 claude（fake_claude.py），不花用量。"""
import fcntl
import os
import shutil
import signal
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from pathlib import Path

SRC = Path(__file__).resolve().parent.parent
BOX = Path(tempfile.mkdtemp(prefix="aif-test-")).resolve()
(BOX / "bin").mkdir()
shutil.copy(SRC / "tests/fake_claude.py", BOX / "bin/claude")
(BOX / "bin/claude").chmod(0o755)
os.environ.update(BOX=str(BOX), AIF_HUB_DIR=str(BOX / "hub"), AIF_DEPS_POLL="1", AIF_RETRY_SECONDS="1", PATH=f"{BOX / 'bin'}:{os.environ['PATH']}", PYTHONDONTWRITEBYTECODE="1",
                  GIT_AUTHOR_NAME="t", GIT_AUTHOR_EMAIL="t@t", GIT_COMMITTER_NAME="t", GIT_COMMITTER_EMAIL="t@t")
# 测试不弹系统通知
(BOX / "bin/osascript").write_text("#!/bin/sh\n")
(BOX / "bin/osascript").chmod(0o755)
sys.dont_write_bytecode = True
sys.path.insert(0, str(SRC / "engine"))
import autopilot  # noqa: E402
import factory  # noqa: E402
import hub  # noqa: E402
import questions as qs  # noqa: E402
import runner  # noqa: E402


def git(cwd: Path, *args: str) -> str:
    return subprocess.run(["git", "-C", str(cwd), *args], check=True, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True).stdout


def wait_for(cond, what: str, seconds: int = 40):
    end = time.time() + seconds
    while time.time() < end:
        got = cond()
        if got:
            return got
        time.sleep(0.2)
    raise AssertionError(f"等不到：{what}\n" + "".join(f.read_text()[-3500:] for f in BOX.glob("*/console.log")))


class EngineTest(unittest.TestCase):
    def project(self, *batches: str) -> tuple[Path, Path]:
        """建一个接好工厂的项目，返回 (主目录, 工作间)。"""
        root = BOX / self._testMethodName
        repo, wt = root / "repo", root / "wt"
        for d in ("docs", "src"):
            (repo / d).mkdir(parents=True)
            (repo / d / ".keep").touch()
        (repo / "README.md").write_text("原文\n")
        (repo / "critical.txt").write_text("key\n")
        subprocess.run(["bash", str(SRC / "sync.sh"), str(repo)], check=True, stdout=subprocess.DEVNULL)
        (repo / ".ai-factory/engine/old.py").write_text("1\n")
        (repo / ".ai-factory/project-profile.yaml").write_text(
            'verify_commands:\n  - "! grep -r 坏 src"\nautopilot:\n  lock_dir: "%s"\n  merge_approval:\n    paths_file: "critical.txt"\n' % (root / "locks"))
        git(repo, "init", "-q", "-b", "main")
        git(repo, "add", "-A")
        git(repo, "commit", "-qm", "初始")
        git(repo, "worktree", "add", "-q", "-b", "work", str(wt))
        (wt / ".ai-factory/state/autopilot").mkdir(parents=True)
        (wt / ".ai-factory/state/autopilot/QUEUE").write_text("# 队列\n" + "".join(f"{b} 说明\n" for b in batches))
        return repo, wt

    def start(self, wt: Path) -> subprocess.Popen:
        out = open(wt.parent / "console.log", "a")
        p = subprocess.Popen([sys.executable, ".ai-factory/engine/autopilot.py"], cwd=wt, stdout=out, stderr=out, start_new_session=True)
        out.close()
        self.addCleanup(lambda: p.poll() is None and os.killpg(p.pid, signal.SIGKILL))
        return p

    def question(self, wt: Path, batch: str) -> dict:
        return wait_for(lambda: next((q for q in qs.waiting(wt) if q["batch"] == batch), None), f"{batch} 的问题")

    def choose(self, wt: Path, batch: str, option: int = 0) -> None:
        qs.answer(wt, self.question(wt, batch)["id"], [{"option": option}], "测试")

    def finish(self, p: subprocess.Popen, wt: Path) -> None:
        self.assertEqual(p.wait(60), 0, (wt.parent / "console.log").read_text()[-3000:])

    def calls(self, what: str) -> int:
        return (BOX / "calls").read_text().splitlines().count(what)

    def test_ask_answer_and_merge(self):
        """规划要人定、工单阻塞，答完都从该接的那一步续跑，最后全部合入。"""
        repo, wt = self.project("Ask", "Stop", "Fix")
        # 工作分支改过、主分支删掉的工厂文件：变基以主分支为准
        (wt / ".ai-factory/engine/old.py").write_text("2\n")
        git(wt, "commit", "-qam", "旧的同步")
        git(repo, "rm", "-q", ".ai-factory/engine/old.py")
        git(repo, "commit", "-qm", "新的同步")
        p = self.start(wt)
        self.assertEqual([o["label"] for o in self.question(wt, "Stop")["asks"][0]["options"]], ["补白名单", "先不做"])
        self.assertFalse((wt / "src/stray.txt").exists())
        self.choose(wt, "Ask")
        self.choose(wt, "Stop")
        self.finish(p, wt)
        self.assertEqual((repo / "src/Stop2.txt").read_text(), "做了一半")
        self.assertEqual((repo / "src/Fix.txt").read_text(), "好")
        self.assertTrue((repo / "docs/decision.md").exists() and (repo / "src/Ask.txt").exists())
        self.assertEqual((repo / "README.md").read_text(), "原文\n")
        self.assertFalse((repo / ".ai-factory/engine/old.py").exists())
        self.assertEqual((self.calls("plan Stop"), self.calls("answer Ask"), self.calls("ticket Fix")), (1, 2, 2))
        st = autopilot.collect_status(wt)
        self.assertEqual({q["status"] for q in st["queue"]}, {"merged"})
        fix = next(s for s in st["stats"] if s["batch"] == "Fix")
        self.assertEqual((fix["tickets"], fix["first_pass"], fix["cost"]), (1, 0, 2.0))   # 规划、两次执行、评审各 0.5

    def test_learns(self):
        """计划写错的自己改好接着做，不问用户，并记给后面的规划；犯过两次的规则写进工单提示；慢的、白跑的门禁能查到，但不打扰人。"""
        repo, wt = self.project("Typo", "Two")
        self.finish(self.start(wt), wt)
        self.assertEqual({q["status"] for q in autopilot.collect_status(wt)["queue"]}, {"merged"})
        self.assertTrue((repo / "src/Typo2.txt").exists() and not (repo / "src/stray.txt").exists())
        self.assertEqual(qs.load_all(wt), [])
        runner.add_plan_lesson(wt, "白名单写全")
        self.assertEqual(runner.plan_lessons(repo), "- 白名单写全")      # 记过的不再记
        rules = runner.broken_rules("[WARNING] src/A.java:[15,9] (metrics) Cyclo: 圈复杂度 12\n  471:9  error  Bad name  @ts/naming")
        self.assertEqual(rules, {"Cyclo": "圈复杂度 12", "@ts/naming": "Bad name"})
        gate = lambda item, seconds, **more: runner.record(wt, time.time() - seconds, step="gate", batch="B", item=item, level="quick", ok=False, **more)
        gate("B-1", 1, rules=rules)
        self.assertEqual((runner.lessons(wt), hub.slow_gates(wt)), ("", []))
        gate("B-2", 400, rules={"Cyclo": "圈复杂度 11"}, steps={"maven": 390})
        self.assertEqual(runner.lessons(repo), "- Cyclo：圈复杂度 11")
        self.assertIn("maven 6 分钟", hub.slow_gates(wt)[0])
        gate("B-3", 40, repeats={"mod-a": 40})
        self.assertIn("白跑了 40 秒", hub.slow_gates(wt)[1])
        self.assertEqual(hub.line_alerts(wt, autopilot.collect_status(wt)), [])     # 慢不用人处理，不打扰

    def test_scope_only(self):
        """只给已有工单的白名单补 docs/ 以外的文件、验收跟着补的，另算次数；碰 docs/、删路径、改别的、加工单的都不算。"""
        old = [{"id": "A-1", "title": "t", "status": "blocked", "allowed_paths": ["src/a"], "acceptance": ["x"]}, {"id": "A-2", "title": "u", "allowed_paths": []}]
        new = lambda **more: [{**old[0], **more}, old[1]]
        self.assertTrue(autopilot.scope_only(old, new(allowed_paths=["src/a", "src/b.yaml"], acceptance=["x", "登记 b"], status="pending")))
        self.assertFalse(autopilot.scope_only(old, old))                                       # 什么都没补
        self.assertFalse(autopilot.scope_only(old, new(allowed_paths=["src/a", "docs/01.md"])))  # 改规则
        self.assertFalse(autopilot.scope_only(old, new(allowed_paths=["src/b"])))               # 删了原来的
        self.assertFalse(autopilot.scope_only(old, new(allowed_paths=["src/a", "src/b"], title="改了")))
        self.assertFalse(autopilot.scope_only(old, [*new(allowed_paths=["src/a", "src/b"]), {"id": "A-3"}]))

    def test_static_fail_is_not_a_round(self):
        """整批门禁在静态检查就停下的不占评审轮次，最多让两次；真正的失败照常算轮。"""
        repo, wt = self.project("Style")
        (repo / "src/list.txt").write_text("好")
        (repo / "check.sh").write_text('[ "$AIF_GATE_LEVEL" = full ] || exit 0\nn=$(cat $BOX/full 2>/dev/null || echo 0); echo $((n+1)) > $BOX/full\n'
                                       'case $n in 0|2) echo "STATIC_FAIL: 规范"; exit 1;; 1|3) echo 用例没过; exit 1;; esac\n')
        profile = repo / ".ai-factory/project-profile.yaml"
        profile.write_text(profile.read_text().replace('"! grep -r 坏 src"', '"bash check.sh"'))
        git(repo, "add", "-A")
        git(repo, "commit", "-qm", "检查")
        self.finish(self.start(wt), wt)
        self.assertEqual(((BOX / "full").read_text().strip(), qs.load_all(wt)), ("5", []))
        self.assertEqual({q["status"] for q in autopilot.collect_status(wt)["queue"]}, {"merged"})

    def test_watchdog(self):
        """排队、没进展各有各的界限；单张工单的门禁另看比平时慢不慢，整批的只看进展。正常的不打扰。"""
        _, wt = self.project()
        log = wt / ".ai-factory/runtime/logs/verify-full-maven.log"
        log.parent.mkdir(parents=True)
        live = {"started": 1.0, "item": "", "doing": "跑 full 门禁", "seconds": 1800, "wait_seconds": 0, "queueing": False, "quiet_seconds": 0}
        st = {"engine": {"state": "running", "pid": os.getpid()}, "last": {"at": "x", "minutes": 50, "text": "评审"}}
        kinds = lambda **more: [a["kind"] for a in hub.line_alerts(wt, {**st, "live": {**live, **more}}, {"quick": 34})]
        def write(text):
            with open(log, "a", encoding="utf-8") as f:
                f.write(text)
        def later(minutes):
            f = wt / hub.PROGRESS_FILE
            d = qs.read_json(f)
            qs.write_json(f, {**d, "at": d["at"] - minutes * 60})
        alive, qs.pid_alive = qs.pid_alive, lambda *_: True
        try:
            write("[INFO] --- surefire:3:test (default-test) @ a ---\n")
            self.assertEqual(kinds(seconds=9000), [])               # 整批跑得久不算
            later(16)
            write("12:00 INFO 应用日志还在刷\n[INFO] Tests run: 3, Time")
            self.assertEqual(kinds(), ["stall"])                    # 只有应用日志，测试类没跑完
            self.assertEqual(kinds(seconds=300), [])
            write(" elapsed: 9 s -- in a.B\n")
            self.assertEqual(kinds(), [])
            later(16)
            log.write_text("✓ a.test.ts\n", encoding="utf-8")       # 下一步重新写
            self.assertEqual(kinds(), [])
            later(16)
            self.assertEqual(kinds(seconds=0, wait_seconds=80 * 60, queueing=True), [])
            self.assertEqual(kinds(), [])                           # 排队的时间不算没进展
            self.assertEqual(kinds(seconds=0, wait_seconds=91 * 60, queueing=True), ["queue"])
            later(16)
            self.assertEqual(kinds(), ["stall"])
            self.assertEqual(kinds(started=2.0), [])                # 换了一次门禁，重新算
            later(16)
            (log.parent / "verify-full-other.log").write_text("别的工具的输出\n", encoding="utf-8")
            self.assertEqual(kinds(started=2.0), [])
            self.assertEqual(kinds(doing="跑 quick 门禁", seconds=2100), [])         # 合入前复查
            self.assertEqual(kinds(doing="跑 quick 门禁", seconds=2100, item="A-01"), ["slow"])
            self.assertEqual(kinds(doing="改 A.java"), [])
            self.assertEqual(kinds(doing="改 A.java", quiet_seconds=960), ["stall"])
            self.assertEqual([a["kind"] for a in hub.line_alerts(wt, {**st, "live": None})], ["stall"])
        finally:
            qs.pid_alive = alive
        with open(wt / runner.RUNS, "a") as f:
            for i in range(20):
                f.write('{"at": "%02d", "step": "gate", "level": "quick", "item": "A-01", "ok": true, "seconds": %d}\n' % (i, 60 * (i + 1)))
                f.write('{"at": "%02d", "step": "gate", "level": "quick", "item": "", "ok": true, "seconds": 9999}\n' % i)
        self.assertEqual(hub.usual_minutes([wt]), {"quick": 19 * 1.5})

    def test_failed_gate_stops(self):
        """已经没过的门禁不把后面的步骤跑完，连它起的进程一起停；没报没过的照常跑完。"""
        _, wt = self.project()
        profile = wt / ".ai-factory/project-profile.yaml"
        (wt / "check.sh").write_text('echo "VERIFY_FAIL: maven 退出码 1"; echo 断言不对; sleep 611 & sleep 611; echo 不该跑到\n')
        profile.write_text(profile.read_text().replace('"! grep -r 坏 src"', '"bash check.sh"'))
        git(wt, "add", "-A")
        git(wt, "commit", "-qm", "检查")
        grace, runner.DOOMED_SECONDS = runner.DOOMED_SECONDS, 1
        try:
            began = time.time()
            rc, out = runner.gate(wt, "full", "", "T")
            self.assertLess(time.time() - began, 30)
            self.assertEqual((rc, "断言不对" in out, "不该跑到" in out, "停掉了" in out), (1, True, False, True))
            self.assertEqual(subprocess.run(["pgrep", "-f", "^sleep 611"], stdout=subprocess.PIPE).stdout, b"")
            self.assertFalse(runner.runs(wt)[-1]["ok"])
            (wt / "check.sh").write_text("sleep 3; echo 好\n")
            git(wt, "commit", "-qam", "改好")
            self.assertEqual(runner.gate(wt, "full", "", "T")[0], 0)
        finally:
            runner.DOOMED_SECONDS = grace

    def test_waiting_chain(self):
        """A 等 B、B 等 C：C 在干活就是正常排队；C 没在跑、几条线互相等，才算异常。"""
        def line(name, batch, state, note=""):
            return {"name": name, "autopilot": state != "off", "engine": {"state": state, "note": note, "at": "x"}, "queue": [{"batch": batch, "status": ""}]}
        a, b = line("a", "A", "depends", "B"), line("b", "B", "depends", "C")
        self.assertEqual(hub.stuck_deps([a, b, line("c", "C", "running")]), [])
        self.assertEqual({x["line"] for x in hub.stuck_deps([a, b, line("c", "C", "off")])}, {"a", "b"})
        self.assertEqual({x["line"] for x in hub.stuck_deps([a, b, line("c", "C", "depends", "A")])}, {"a", "b", "c"})

    def test_unknown_status_is_not_skipped(self):
        """模型补的工单状态写错了（如 todo）当成待做，不悄悄跳过。"""
        f = BOX / "unknown-status.yaml"
        f.write_text('batch_id: "A"\ntasks:\n  - id: "A-01"\n    status: "done"\n  - id: "A-02"\n    status: "todo"\n', encoding="utf-8")
        self.assertEqual([t["status"] for t in factory.load_backlog(f)[1]], ["done", "pending"])

    def test_spending_by_step(self):
        """按步骤汇总花费；门禁、没有费用的记录不算。"""
        root = BOX / "spending"
        rows = [("plan", 1, 2.0), ("ticket", 1, 5.0), ("ticket", 2, 0.5), ("diagnose", 1, 1.0), ("answer", 1, 0.75), ("merge", 1, 0.25)]
        for step, attempt, cost in rows:
            runner.record(root, time.time(), step=step, batch="A", attempt=attempt, cost=cost)
        runner.record(root, time.time(), step="gate", batch="A", ok=True)
        self.assertEqual(list(runner.spending(root).items()), [("写工单", 5.0), ("规划", 2.0), ("停下来问", 1.75), ("返工", 0.5), ("其他", 0.25)])

    def test_plan_fixed_when_gate_needs_full(self):
        """门禁要全量时停下的工单是 pending：诊断步骤换好做法的照样算数，接着做，不问用户。"""
        repo, wt = self.project("Whole")
        profile = repo / ".ai-factory/project-profile.yaml"
        profile.write_text(profile.read_text().replace("autopilot:", '  - "! grep -rq 总配置 src || { echo NEED_FULL; exit 10; }"\nautopilot:', 1))
        git(repo, "commit", "-qam", "全量")
        git(wt, "rebase", "-q", "main")
        self.finish(self.start(wt), wt)
        self.assertEqual(((repo / "src/Whole.txt").read_text(), qs.load_all(wt)), ("小改", []))

    def test_unusable_claude_stops_once(self):
        """没登录这类一上来就报错的：整条线只停一次，不算工单阻塞，不一批一批地问；好了接着跑。"""
        repo, wt = self.project("U1", "U2")
        (BOX / "logout").touch()
        self.addCleanup(lambda: (BOX / "logout").unlink(missing_ok=True))
        p = self.start(wt)
        q = self.question(wt, autopilot.LINE)
        self.assertIn("Not logged in", q["title"])
        time.sleep(3)
        self.assertEqual((len(qs.load_all(wt)), self.calls("logout")), (1, 1))
        task = {"id": "T-01", "title": "t", "allowed_paths": ["src"], "acceptance": [], "out_of_scope": [], "depends_on": []}
        (wt / "src/half.txt").write_text("半成品")
        self.assertEqual(factory.run_task(wt, "T", task, set(), ""), "env")
        self.assertEqual((self.calls("logout"), factory.changed_files(wt)), (2, {}))       # 只试一次，半成品存好、不留在原地
        self.assertEqual(factory.restore_patch(wt, "T-01"), {"src/half.txt"})
        factory.discard(wt, {"src/half.txt"})
        (BOX / "logout").unlink()
        self.choose(wt, autopilot.LINE)
        self.finish(p, wt)
        self.assertTrue((repo / "src/U1.txt").exists() and (repo / "src/U2.txt").exists())

    def test_skip_without_dependency_asks(self):
        """规划说还不能做、又没说等哪一批：问用户，不悄悄当成跑完。"""
        _, wt = self.project("Vague")
        p = self.start(wt)
        self.assertEqual(self.question(wt, "Vague")["kind"], "decision")
        (wt / ".ai-factory/state/PAUSE").touch()
        self.finish(p, wt)

    def test_crash_leftovers(self):
        """死机、断电留下的半截东西：没提交的契约重新规划，评审改到一半的接着审，写了半行的运行记录跳过，都不找用户。"""
        repo, wt = self.project("P1", "R1")
        state = wt / ".ai-factory/state"
        (wt / ".ai-factory/contracts/CONTRACT-P1-x.md").write_text("写了一半")
        (state / "BACKLOG.yaml").write_text('batch_id: "P1"\ntasks:\n  - id: "P1-01"\n    title: "半截"\n    status: "pending"\n    allowed_paths: ["docs"]\n')
        (state / "runs.jsonl").write_text('{"step": "ga')
        self.finish(self.start(wt), wt)
        self.assertEqual((self.calls("plan P1"), (repo / "src/P1.txt").exists(), qs.load_all(wt)), (1, True, []))
        self.assertIn(".ai-factory/contracts/CONTRACT-P1-x.md", git(repo, "ls-files"))
        self.assertEqual({s["batch"] for s in autopilot.collect_status(wt)["stats"]}, {"P1", "R1"})

        (state / "autopilot/QUEUE").write_text("R2 说明\n")
        (state / "BACKLOG.yaml").write_text('batch_id: "R2"\ntasks:\n  - id: "R2-01"\n    title: "写"\n    status: "done"\n    allowed_paths: ["src"]\n    acceptance: ["有"]\n')
        (state / "autopilot/status/R2").write_text("built\n")
        (wt / ".ai-factory/contracts/CONTRACT-R2-x.md").write_text("契约")
        git(wt, "add", ".ai-factory/contracts")
        git(wt, "commit", "-qm", "契约(R2): 起草")
        (wt / "src/R1.txt").write_text("评审改到一半")
        (wt / "README.md").write_text("越界")
        (repo / "src/other.txt").write_text("别的线")
        git(repo, "add", "-A")
        git(repo, "commit", "-qm", "别的线合入")
        self.finish(self.start(wt), wt)
        self.assertEqual(((repo / "src/R1.txt").read_text(), (repo / "README.md").read_text(), qs.load_all(wt)), ("评审改到一半", "原文\n", []))

    def test_killed_while_unparking(self):
        """取回搁着的批次、落实用户决定，做到一半被杀：重启后重来，不在半路的分支上开别的批次，也不重复问用户。"""
        _, wt = self.project("A", "B")
        ap = autopilot.Autopilot(wt)
        (wt / "src/a.txt").write_text("本批")
        git(wt, "add", "-A")
        git(wt, "commit", "-qm", "feat(A-01)")
        factory.save_backlog(ap.backlog_path, {"batch_id": "A"}, [{"id": "A-01", "title": "t", "status": "blocked", "allowed_paths": ["src"]}])
        self.assertTrue(ap.park("A", "build"))
        self.assertEqual((ap.holding(), (wt / "src/a.txt").exists()), ("", False))
        reset, ap.drop_parked = ap.drop_parked, lambda b: (_ for _ in ()).throw(KeyboardInterrupt)
        self.assertRaises(KeyboardInterrupt, ap.unpark, "A")
        ap.drop_parked = reset
        self.assertEqual(ap.holding(), "A")
        ap.finish_moving()
        self.assertEqual((ap.holding(), (wt / "src/a.txt").exists(), ap.parked("A")), ("A", True, False))

        ap.reset_backlog()
        ap.status_dir.joinpath("Ask").write_text("needs-user\n")
        q = qs.create(wt, "Ask", "plan", "decision", "问", [{"question": "问", "options": [{"label": "加"}]}])
        qs.answer(wt, q["id"], [{"option": 0}], "测试")
        resume, ap.resume_at = ap.resume_at, lambda *a: (_ for _ in ()).throw(KeyboardInterrupt)
        self.assertRaises(KeyboardInterrupt, ap.apply_answer, qs.answered(wt)[0])
        ap.resume_at = resume
        self.assertEqual([x["id"] for x in qs.answered(wt)], [q["id"]])
        ap.apply_answers()
        self.assertEqual((qs.answered(wt), qs.waiting(wt), ap.status("Ask")), ([], [], ""))

    def test_half_done_work_survives_main_moving(self):
        """半成品存着时主分支又改了同一个文件：不同处的合上；同一处的不丢，告诉执行者补丁在哪。"""
        _, wt = self.project()
        f, lines = wt / "src/f.txt", [f"第{i}行" for i in range(12)]
        write = lambda **at: f.write_text("\n".join(at.get(f"l{i}", l) for i, l in enumerate(lines)) + "\n")
        write()
        git(wt, "add", "-A")
        git(wt, "commit", "-qm", "原")
        write(l5="本单改的")
        self.assertTrue(factory.save_patch(wt, {"src/f.txt"}, factory.stopped_patch(wt, "T-01")))
        write(l7="主分支改的")
        git(wt, "commit", "-qam", "近处变了")
        self.assertEqual(factory.restore_patch(wt, "T-01"), {"src/f.txt"})
        self.assertTrue("本单改的" in f.read_text() and "主分支改的" in f.read_text() and "<<<" not in f.read_text())
        factory.save_patch(wt, {"src/f.txt"}, factory.stopped_patch(wt, "T-01"))
        write(l5="主分支也改了这一行")
        git(wt, "commit", "-qam", "同一处变了")
        self.assertEqual((factory.restore_patch(wt, "T-01"), git(wt, "status", "--porcelain", "-uno")), (set(), ""))
        self.assertTrue(factory.rejected_patch(wt, "T-01").is_file())

    def test_repairs_gate(self):
        """停在检查脚本上：自己修好并单独提交，接着做；改了名单外的、审核没过的不采用，照旧问用户。"""
        tools = BOX / self._testMethodName / "tools"
        tools.mkdir(parents=True)
        bad = "! ls src | grep -qE 'Tool|Wide|Loose' || { echo NEED_FULL; exit 10; }\n"
        (tools / "gate.sh").write_text(bad)
        (tools / "other.sh").write_text("原\n")
        git(tools, "init", "-q", "-b", "main")
        git(tools, "add", "-A")
        git(tools, "commit", "-qm", "初始")
        repo, wt = self.project("Wide", "Loose", "Tool")
        profile = repo / ".ai-factory/project-profile.yaml"
        profile.write_text(profile.read_text().replace("autopilot:", f'  - "bash {tools}/gate.sh"\nautopilot:\n  gate_repair:\n    repo: "{tools}"\n'
                                                       '    paths: ["gate.sh"]\n    check: "bash -n gate.sh"', 1))
        git(repo, "commit", "-qam", "会修脚本")
        git(wt, "rebase", "-q", "main")
        p = self.start(wt)
        for b in ("Wide", "Loose"):
            self.question(wt, b)
        wait_for(lambda: (repo / "src/Tool.txt").exists(), "Tool 合入")
        self.assertEqual((git(tools, "log", "--format=%s").splitlines(), (tools / "other.sh").read_text(), git(tools, "status", "--short")),
                         (["检查脚本(Tool): 自动驾驶修，已审核", "初始"], "原\n", ""))
        self.assertIn("Tool-01 接着上次留下的 1 个文件做", (wt / ".ai-factory/state/autopilot/LOG.md").read_text())     # 停在检查脚本上，写好的代码不丢
        self.assertEqual((len(git(tools, "worktree", "list").splitlines()), self.calls("repair Wide"), self.calls("repair Loose")), (1, 1, 1))
        (wt / ".ai-factory/state/PAUSE").touch()
        self.finish(p, wt)

    def test_auto_answer(self):
        """到点前不问人：按推荐项定；撤不回的、要全量的、建议放着的、合入前确认的留着；同一批同一个问题最多几次，换了问题照样定；关了就不动。"""
        _, wt = self.project("A")
        ask = lambda detail, action="": [{"question": "？", "options": [{"label": "甲", "detail": detail, "recommended": True, "action": action}, {"label": "乙"}]}]
        add = lambda b, detail="可撤回，不用跑全量", kind="decision", action="", title="": qs.create(wt, b, "plan", kind, title or b, ask(detail, action))
        for b, detail in (("OK", "可撤回，不用跑全量"), ("Undo", "撤不回"), ("Full", "要跑一次全量")):
            add(b, detail)
        add("Hold", action="hold")
        add("Key", kind="approval")
        self.addCleanup(lambda: hub.cmd_auto(["off"]))
        self.assertEqual(hub.auto_answer(wt), [])
        hub.cmd_auto([time.strftime("%H:%M", time.localtime(time.time() + 3600))])
        self.assertEqual(len(hub.auto_answer(wt)), 1)
        self.assertEqual({q["batch"] for q in qs.waiting(wt)}, {"Undo", "Full", "Hold", "Key"})
        for _ in range(hub.AUTO_PER_BATCH):
            add("OK")
            hub.auto_answer(wt)
        self.assertIn("OK", {q["batch"] for q in qs.waiting(wt)})
        add("OK", title="另一个问题")
        self.assertEqual(len(hub.auto_answer(wt)), 1)
        self.assertEqual([q["title"] for q in qs.waiting(wt) if q["batch"] == "OK"], ["OK"])

    def test_holding_batch_first(self):
        """重启时有做了一半的批次，先做完它，再开排在它前面的。"""
        repo, wt = self.project("First", "Half")
        (wt / ".ai-factory/state/autopilot/status").mkdir()
        (wt / ".ai-factory/state/autopilot/status/Half").write_text("planned\n")
        (wt / ".ai-factory/state/BACKLOG.yaml").write_text(
            'batch_id: "Half"\ntasks:\n  - id: "Half-01"\n    title: "写"\n    status: "pending"\n    depends_on: []\n'
            '    allowed_paths: ["src/Half.txt"]\n    acceptance: ["有文件"]\n')
        self.finish(self.start(wt), wt)
        self.assertTrue((repo / "src/Half.txt").exists() and (repo / "src/First.txt").exists())
        self.assertEqual(qs.load_all(wt), [])

    def test_park_and_ask_ahead(self):
        """后面几批要定的提前问；卡住的搁到一边，先做不依赖它的；答完取回来，半成品、别的批次的决定都不丢；搁到一半被杀能收尾。"""
        repo, wt = self.project("Stop", "After [Stop]", "Late", "Two")
        profile = repo / ".ai-factory/project-profile.yaml"
        profile.write_text(profile.read_text().replace("autopilot:", "autopilot:\n  ask_ahead: 8", 1))
        git(repo, "commit", "-qam", "提前问")
        git(wt, "rebase", "-q", "main")
        p = self.start(wt)
        self.question(wt, "Late")
        wait_for(lambda: (repo / "src/Two.txt").exists(), "Stop 搁着时 Two 合入")
        self.question(wt, "Stop")
        self.assertFalse((repo / "src/After.txt").exists() or (repo / "src/stray.txt").exists() or (wt / "src/Stop.txt").exists())
        self.assertTrue((wt / ".ai-factory/state/autopilot/parked/Stop/BACKLOG.yaml").exists())
        (wt / ".ai-factory/state/PAUSE").touch()
        self.finish(p, wt)
        ap = autopilot.Autopilot(wt)
        (wt / ".ai-factory/state/BACKLOG.yaml").write_bytes((ap.parked_dir / "Stop/BACKLOG.yaml").read_bytes())     # 搁到一半被杀
        p = self.start(wt)
        wait_for(lambda: "先搁到一边" not in (wt / ".ai-factory/state/autopilot/LOG.md").read_text().split("取回来接着做")[-1]
                 and "取回来接着做" in (wt / ".ai-factory/state/autopilot/LOG.md").read_text(), "收尾")
        self.choose(wt, "Late")
        self.choose(wt, "Stop")
        self.finish(p, wt)
        self.assertEqual({q["status"] for q in autopilot.collect_status(wt)["queue"]}, {"merged"})
        self.assertEqual((repo / "src/Stop2.txt").read_text(), "做了一半")
        self.assertTrue((repo / "docs/late.md").exists() and (repo / "src/Late.txt").exists() and (repo / "src/After.txt").exists())
        self.assertEqual((self.calls("ahead"), list(ap.parked_dir.iterdir()), git(wt, "for-each-ref", "refs/aif")), (1, [], ""))

    def test_unpark_conflict_and_line_wait(self):
        """取回搁着的批次时和用户决定的提交冲突：合好接着做；合不了只停一次，没答它就一直等。"""
        repo, wt = self.project("A")
        (repo / "docs").mkdir(exist_ok=True)
        (repo / "docs/v.md").write_text("头\n原文\n尾\n")
        git(repo, "add", "-A")
        git(repo, "commit", "-qm", "文档")
        git(wt, "rebase", "-q", "main")
        ap = autopilot.Autopilot(wt)
        def commit(text, title):
            (wt / "docs/v.md").write_text(text)
            git(wt, "commit", "-qam", title)
        commit("头\n本批改的\n尾\n", "feat(A-01)")
        git(wt, "update-ref", "refs/aif/parked/A", "HEAD")
        git(wt, "reset", "-q", "--hard", "main")
        commit("头\n用户定的\n尾\n", "用户决定(B): 甲")
        extra, before = ap.extra_commits("A"), git(wt, "rev-parse", "HEAD")
        ap.merge_by_model = lambda *a: "两边矛盾"
        self.assertRaises(autopilot.Stop, ap.move_to, "A", "refs/aif/parked/A", extra)
        self.assertEqual((git(wt, "rev-parse", "HEAD"), git(wt, "status", "--porcelain", "-uno")), (before, ""))
        def merged(batch, files, session):
            (wt / files[0]).write_text("头\n本批改的，用户定的\n尾\n")
            git(wt, "add", files[0])
            return ""
        ap.merge_by_model = merged
        ap.move_to("A", "refs/aif/parked/A", extra)
        self.assertEqual(git(wt, "log", "--format=%s", "-2").split("\n")[:2], ["用户决定(B): 甲", "feat(A-01)"])
        self.assertIn("本批改的，用户定的", (wt / "docs/v.md").read_text())

        asks = [{"question": "？", "options": [{"label": "甲", "recommended": True}]}]
        done = qs.create(wt, "A", "build", "decision", "没落实成的", asks)
        qs.answer(wt, done["id"], [{"option": 0}], "测试")
        ap.on_stop("停了")
        t = threading.Thread(target=ap.wait_for_answer, daemon=True)
        t.start()
        t.join(3)
        self.assertTrue(t.is_alive())
        qs.answer(wt, next(q["id"] for q in qs.waiting(wt) if q["kind"] == "line"), [{"option": 0}], "测试")
        t.join(5)
        self.assertFalse(t.is_alive())

    def test_daily_due(self):
        """每日检查的钟点：配了 daily_at 的，最近一个这个钟点之后没跑过才跑；没配的满一天才跑。"""
        import datetime as dt
        at = lambda d, h, m=0: dt.datetime(2026, 12, d, h, m).timestamp()
        due = autopilot.Autopilot.daily_due
        self.assertFalse(due(at(22, 18), 5, at(22, 23)))        # 傍晚跑过，夜里不到点
        self.assertFalse(due(at(22, 18), 5, at(23, 4, 59)))
        self.assertTrue(due(at(22, 18), 5, at(23, 5)))          # 过了 5 点
        self.assertTrue(due(at(22, 18), "5", at(23, 14)))       # 5 点时没有线空着，之后头一次开新批次补上
        self.assertFalse(due(at(23, 5, 30), 5, at(23, 14)))     # 今天跑过了
        self.assertFalse(due(at(23, 5, 30), 5, at(24, 4)))
        self.assertTrue(due(0, 5, at(23, 1)))                   # 从没跑过
        self.assertFalse(due(at(22, 18), None, at(23, 5)))      # 没配：满一天
        self.assertTrue(due(at(22, 18), "", at(23, 18)))

    def test_daily_check(self):
        """每日检查：没过的排一批去修，起点留在上次通过的地方；修好后下次通过，没到时间不跑。"""
        repo, wt = self.project("One")
        profile = repo / ".ai-factory/project-profile.yaml"
        (repo / "daily.sh").write_text('[ "$AIF_GATE_LEVEL" != daily ] || { echo "$AIF_BASE" >> ../daily; ! grep -q 低 src/Low.txt; }\n')
        profile.write_text(profile.read_text().replace("autopilot:", '  - "bash daily.sh"\nautopilot:\n  daily_check: true', 1))
        git(repo, "add", "-A")
        git(repo, "commit", "-qm", "起点")
        git(wt, "rebase", "-q", "main")
        first = git(repo, "rev-parse", "HEAD").strip()
        self.finish(self.start(wt), wt)
        self.assertFalse((wt.parent / "daily").exists())       # 第一次只记起点
        (repo / "src/Low.txt").write_text("低")
        git(repo, "add", "-A")
        git(repo, "commit", "-qm", "弄坏下游")
        queue, book = wt / ".ai-factory/state/autopilot/QUEUE", wt.parent / "locks/aif-daily-repo.json"
        factory.atomic_write(queue, queue.read_text() + "Two 说明\n")
        self.finish(self.start(wt), wt)
        self.assertFalse((wt.parent / "daily").exists())       # 没到一天
        qs.write_json(book, {**qs.read_json(book), "at": 0})
        factory.atomic_write(queue, queue.read_text() + "Three 说明\n")
        self.finish(self.start(wt), wt)
        self.assertRegex(queue.read_text(), r"^DAILY-\d{8} ")
        self.assertEqual(((repo / "src/Low.txt").read_text(), qs.read_json(book)["passed"]), ("好", first))
        qs.write_json(book, {**qs.read_json(book), "at": 0})
        factory.atomic_write(queue, queue.read_text() + "Four 说明\n")
        self.finish(self.start(wt), wt)
        self.assertEqual((wt.parent / "daily").read_text().split(), [first, first])
        self.assertNotEqual(qs.read_json(book)["passed"], first)

    def test_two_lines(self):
        """双方都是新增的冲突自动合、合完没过门禁接着修；依赖在另一条线上的原地等，合入后接着跑。"""
        repo, wt = self.project("Add", "Skip", "Next [Dep]")
        (repo / "src/list.txt").write_text("原\n")
        profile = repo / ".ai-factory/project-profile.yaml"
        profile.write_text(profile.read_text().replace("autopilot:", '  - "! (grep -q Add src/list.txt && grep -q 撞 src/list.txt)"\nautopilot:', 1))
        git(repo, "add", "-A")
        git(repo, "commit", "-qm", "清单")
        other = wt.parent / "wt2"
        git(repo, "worktree", "add", "-q", "-b", "work2", str(other))
        (other / ".ai-factory/state/autopilot").mkdir(parents=True)
        (other / ".ai-factory/state/autopilot/QUEUE").write_text("Dep 说明\n")
        qs.register_line(other)
        p = self.start(wt)
        wait_for(lambda: (qs.read_json(wt / ".ai-factory/state/autopilot/engine.json") or {}).get("state") == "depends", "等依赖")
        self.assertEqual((repo / "src/list.txt").read_text(), "原\n好\nAdd\n")
        self.assertEqual((self.calls("review Add"), self.calls("fix full"), self.calls("plan Skip"), self.calls("plan Next")), (1, 1, 1, 0))
        lines = [autopilot.collect_status(w) for w in (wt, other)]
        self.assertEqual([a["kind"] for a in hub.stuck_deps(lines)], ["deps"])     # 另一条线没在跑
        self.finish(self.start(other), other)
        self.finish(p, wt)
        self.assertEqual({q["status"] for q in autopilot.collect_status(wt)["queue"]}, {"merged"})
        self.assertEqual((self.calls("plan Skip"), self.calls("plan Next")), (2, 1))

    def test_fixed_after_rebase(self):
        """整批 full 过了之后主分支才动：变基合出来的门禁没过，当场修、再跑 quick 就合入，不退回评审步骤重跑 full。"""
        repo, wt = self.project("Moved")
        (repo / "src/list.txt").write_text("原\n")
        # 第二次门禁（整批 full）跑的时候，别的线往主分支的同一份清单加了一行
        (repo / "move.sh").write_text('n=$(cat ../n 2>/dev/null || echo 0); echo $((n + 1)) > ../n; [ "$n" != 1 ] && exit 0\n'
                                      'echo 撞 >> ../repo/src/list.txt && git -C ../repo commit -qam 别的线合入\n')
        profile = repo / ".ai-factory/project-profile.yaml"
        profile.write_text(profile.read_text().replace(
            "autopilot:", '  - "bash move.sh"\n  - "! (grep -q Add src/list.txt && grep -q 撞 src/list.txt)"\nautopilot:', 1))
        git(repo, "add", "-A")
        git(repo, "commit", "-qm", "清单")
        self.finish(self.start(wt), wt)
        log = (wt / ".ai-factory/state/autopilot/LOG.md").read_text()
        self.assertEqual((repo / "src/list.txt").read_text(), "原\n好\nAdd\n")
        self.assertEqual((self.calls("review Moved"), self.calls("fix rebased"), log.count("当场修"), log.count("退回评审步骤")), (1, 1, 1, 0))

    def test_new_engine_without_stopping(self):
        """主分支上换了引擎：在跑的线做完手上这批就自己换上，不用停线；新引擎起不来的不换，旧的接着跑。"""
        repo, wt = self.project("NewA [DepA]", "NewB [DepB]")
        other = wt.parent / "wt2"                                             # 依赖排在另一条没在跑的线上
        git(repo, "worktree", "add", "-q", "-b", "work2", str(other))
        (other / ".ai-factory/state/autopilot").mkdir(parents=True)
        (other / ".ai-factory/state/autopilot/QUEUE").write_text("DepA 说明\nDepB 说明\n")
        qs.register_line(other)
        engine, queue = repo / ".ai-factory/engine/autopilot.py", wt / ".ai-factory/state/autopilot/QUEUE"
        log, good = wt / ".ai-factory/state/autopilot/LOG.md", engine.read_text()

        def deliver(text: str, dep: str) -> None:
            engine.write_text(text)
            git(repo, "commit", "-qam", f"引擎 {dep}")
            factory.atomic_write(queue, queue.read_text().replace(f" [{dep}]", ""))     # 依赖去掉，下一批马上能做

        p = self.start(wt)
        wait_for(lambda: (qs.read_json(wt / ".ai-factory/state/autopilot/engine.json") or {}).get("state") == "depends", "等依赖")
        deliver("raise SystemExit('坏的引擎')\n", "DepA")
        wait_for(lambda: "NewA → merged" in log.read_text(), "坏引擎不影响接着做")
        self.assertEqual((log.read_text().count("新引擎起不来"), log.read_text().count("自动驾驶启动")), (1, 1))
        deliver(good + "# 新的\n", "DepB")
        self.finish(p, wt)                                                    # 同一个进程跑到底
        self.assertEqual((log.read_text().count("换上新引擎"), log.read_text().count("自动驾驶启动")), (1, 2))
        self.assertTrue((repo / "src/NewB.txt").exists())

    def test_dep_merged_in_between(self):
        """过完一遍队列才合入的依赖：回头再过一遍，不当成没事可做就收工。"""
        _, wt = self.project("Ready")
        self.assertTrue(autopilot.Autopilot(wt).wait_for_deps())
        (wt / ".ai-factory/state/autopilot/status").mkdir(exist_ok=True)
        (wt / ".ai-factory/state/autopilot/status/Ready").write_text("merged")
        self.assertFalse(autopilot.Autopilot(wt).wait_for_deps())

    def test_batch_moved_away(self):
        """在跑的时候把后面的批次挪给别的线：这条线不再做它。"""
        repo, wt = self.project("MoveA", "MoveB")
        queue, log = wt / ".ai-factory/state/autopilot/QUEUE", wt / ".ai-factory/state/autopilot/LOG.md"
        p = self.start(wt)
        wait_for(lambda: log.is_file() and "MoveA 规划开始" in log.read_text(), "第一批开工")
        factory.atomic_write(queue, "MoveA 说明\n")
        self.finish(p, wt)
        self.assertEqual((self.calls("plan MoveA"), (repo / "src/MoveB.txt").exists()), (1, False))
        self.assertNotIn("MoveB 规划开始", log.read_text())

    def test_conflict_merged_by_model(self):
        """改到同一处的冲突让模型合，越界改动撤掉；两边要求矛盾的才找用户；变基到一半被杀，重启后重来。"""
        repo, wt = self.project("Both", "Clash")
        p = self.start(wt)
        self.question(wt, "Clash")
        self.assertIn("两边的费率不一样", (wt / ".ai-factory/state/autopilot/needs/Clash.md").read_text())
        self.assertEqual((repo / "src/Both.txt").read_text(), "主分支和本批\n")
        self.assertEqual(((repo / "README.md").read_text(), (repo / "src/stray.txt").exists()), ("原文\n", False))
        (wt / ".ai-factory/state/PAUSE").touch()
        self.finish(p, wt)
        self.assertNotEqual(subprocess.run(["git", "-C", str(wt), "rebase", "main"], capture_output=True).returncode, 0)
        self.assertEqual(autopilot.Autopilot(wt).branch, "work")
        p = self.start(wt)
        wait_for(lambda: git(wt, "rev-parse", "--abbrev-ref", "HEAD").strip() == "work", "退回变基前")

    def test_union_only_when_both_added(self):
        m = autopilot.MARK_SIZE
        hunk = lambda base, main="甲", mine="乙": f"头\n{'<' * m} 2\n{main}\n{'|' * m} 1\n{base}{'=' * m}\n{mine}\n{'>' * m} 3\n尾\n"
        self.assertEqual(autopilot.union_added(hunk("")), "头\n甲\n乙\n尾\n")
        self.assertIsNone(autopilot.union_added(hunk("原\n")))
        self.assertIsNone(autopilot.union_added(hunk("", "<dep>\n  甲\n</dep>", "<dep>\n  乙\n</dep>")))     # 成段的配置直接拼会拼坏
        self.assertEqual(autopilot.union_added(hunk("版本 v6.9\n", "版本 v6.10", "版本 v6.9.1")), None)
        self.assertEqual(autopilot.union_added(hunk("版本 v6.8\n", "版本 v6.10", "版本 v6.9")), "头\n版本 v6.10\n尾\n")
        self.assertEqual(autopilot.union_added(hunk("x.hasSize(79);\n", "x.hasSize(81);", "x.hasSize(80);")), "头\nx.hasSize(82);\n尾\n")
        self.assertIsNone(autopilot.union_added(hunk("x.hasSize(79);\n", "x.hasSize(78);", "x.hasSize(80);")))
        self.assertIsNone(autopilot.union_added(hunk("port=8080\n", "port=8081", "port=8082")))

    def test_killed_then_resumed(self):
        """做到一半全被杀：自动重启，接着半成品做。"""
        repo, wt = self.project("Kill")
        p = self.start(wt)
        wait_for(lambda: (wt / "src/Kill.txt").exists(), "工单做到一半")
        live = wait_for(lambda: autopilot.collect_status(wt)["live"], "实时动态")
        self.assertIn("读 b.txt", live["text"])
        claude = subprocess.run(["pgrep", "-f", f"{BOX}/bin/claude.*Kill-01"], stdout=subprocess.PIPE, text=True).stdout.split()
        os.killpg(p.pid, signal.SIGKILL)
        for pid in claude:
            os.kill(int(pid), signal.SIGKILL)
        p.wait()
        self.assertEqual([a["kind"] for a in hub.line_alerts(wt, autopilot.collect_status(wt))], ["crash"])
        # 看门狗自动重启；已要求暂停的不动
        data = {"lines": [autopilot.collect_status(wt)], "alerts": hub.line_alerts(wt, autopilot.collect_status(wt))}
        self.assertEqual(hub.revive({**data, "lines": [{**data["lines"][0], "paused": True}]}), [])
        self.assertEqual(hub.revive(data), [wt.name])
        wait_for(lambda: autopilot.collect_status(wt)["queue"][0]["status"] == "merged", "重启后合入", 60)
        self.assertEqual((repo / "src/Kill.txt").read_text(), "做了一半，做完")

    def test_approval_and_pause(self):
        """改到关键目录要确认才合入；等待时能暂停，重启后问题还在。"""
        repo, wt = self.project("Key")
        p = self.start(wt)
        self.assertEqual(self.question(wt, "Key")["kind"], "approval")
        (wt / ".ai-factory/state/PAUSE").touch()
        self.finish(p, wt)
        self.assertFalse((repo / "key").exists())
        p = self.start(wt)
        self.choose(wt, "Key")
        self.finish(p, wt)
        self.assertTrue((repo / "key/k.txt").exists())
        self.assertEqual(self.calls("review Key"), 1)

    def test_time_limit_excludes_queueing(self):
        """排队等构建锁不算工时；真卡死的到时限连子进程一起停掉。"""
        _, wt = self.project()
        ask = lambda prompt: runner.claude(wt, prompt, tools=[], model="", timeout=3, batch="T", item="T", log=BOX / "t.log")
        lock = open(BOX / "lock", "w")
        fcntl.flock(lock, fcntl.LOCK_EX)
        threading.Timer(7, lock.close).start()
        began = time.time()
        rc, out, _ = ask("排队")
        self.assertEqual((rc, out), (0, "ok"))
        self.assertGreater(runner.waited(wt, began), 5)
        rc, out, _ = ask("卡死")
        self.assertEqual(rc, 124)
        self.assertEqual(subprocess.run(["pgrep", "-f", f"{BOX}/bin/claude"]).returncode, 1)

    def test_retry_keeps_decision(self):
        """用户的决定没落实成，选重试后重新落实它，不丢掉直接往下跑。"""
        _, wt = self.project("B")
        ap = autopilot.Autopilot(wt)
        ask = lambda label, action="", **more: qs.create(wt, "B", "plan", "decision", "问", [{"question": "问", "options": [
            {"label": label, "action": action}]}], **more)["id"]
        first = ask("加")
        qs.answer(wt, first, [{"option": 0}], "测试")
        qs.set_state(wt, first, "closed")
        again = ask("重试", "retry", redo=first)
        qs.answer(wt, again, [{"option": 0}], "测试")
        ap.apply_answer(qs.answered(wt)[0])
        self.assertEqual([(q["id"], qs.answer_text(q)) for q in qs.answered(wt)], [(first, "加")])

    def test_waits_until_reachable(self):
        """连不上 Claude 不算失败：等恢复后接着那次对话做；登录失效这类等也没用的照常报错。"""
        _, wt = self.project()
        said: list[str] = []
        rc, out, _ = runner.claude(wt, "断网", tools=[], model="", timeout=30, batch="T", item="T", log=BOX / "t.log", say=said.append)
        self.assertEqual((rc, out, self.calls("断网")), (0, "接上了", 3))
        self.assertEqual(len(said), 2)
        for text in ("API Error: 529 Overloaded", "API Error: Connection error.", "API Error: 500 Internal server error",
                     "You've hit your weekly limit · resets 3am"):
            self.assertRegex(text, runner.UNREACHABLE)
        for text in ("API Error: 401 Invalid authentication", "API Error: 400 prompt is too long", "已处理 API Error: 529 的重试", "Not logged in"):
            self.assertNotRegex(text, runner.UNREACHABLE)

    def test_build_lanes(self):
        """两条道的构建能同时跑，同一条道排队；内存不够就等别的跑完。"""
        box = BOX / self._testMethodName
        box.mkdir()
        out = box / "out"

        def run(name: str, *opts: str, hold: float = 3) -> subprocess.Popen:
            return subprocess.Popen([sys.executable, str(SRC / "scripts/with_lock.py"), *opts, str(box / f"{name}.log"), "sh", "-c",
                                     f"echo +{name} >> {out}; sleep {hold}; echo -- -{name} >> {out}"], cwd=box)
        marks = lambda: out.read_text().replace("-- ", "").split() if out.exists() else []
        shared = ["--shared", str(box / "build")]
        ps = [run("a", *shared, str(box / "full"))]
        wait_for(lambda: "+a" in marks(), "a 开跑")
        ps.append(run("b", *shared, "--min-free", "1", str(box / "quick"), hold=1))
        wait_for(lambda: "+b" in marks(), "b 同时跑")
        self.assertNotIn("-a", marks())
        ps.append(run("c", *shared, "--min-free", "101", str(box / "low")))      # 内存永远不够：只能等没有别人在跑
        self.assertEqual([p.wait(40) for p in ps], [0] * 3)
        self.assertEqual(marks()[-2:], ["+c", "-c"])

    def test_borrow_idle_lane(self):
        """自己那条道有人在跑，另一条空着就借来用；那条道的主人在排队时不借。"""
        box = BOX / self._testMethodName
        box.mkdir()
        out = box / "out"
        quick, full = str(box / "quick"), str(box / "full")

        def run(name: str, *opts: str, hold: float = 1) -> subprocess.Popen:
            return subprocess.Popen([sys.executable, str(SRC / "scripts/with_lock.py"), *opts, str(box / f"{name}.log"), "sh", "-c",
                                     f"echo +{name} >> {out}; sleep {hold}; echo -- -{name} >> {out}"], cwd=box)
        marks = lambda: out.read_text().replace("-- ", "").split() if out.exists() else []
        ps = [run("a", "--spare", full, quick, hold=9)]
        wait_for(lambda: "+a" in marks(), "a 开跑")
        ps.append(run("b", "--spare", full, quick, hold=4))
        wait_for(lambda: "+b" in marks(), "b 借用 full 道")
        ps.append(run("f", full))
        time.sleep(1)
        ps.append(run("c", "--spare", full, quick))
        self.assertEqual([p.wait(40) for p in ps], [0] * 4)
        got = marks()
        self.assertLess(got.index("+b"), got.index("-a"))
        self.assertLess(got.index("-b"), got.index("+f"))
        self.assertLess(got.index("+f"), got.index("+c"))       # f 先来排队，c 不插它的队

    def test_lane_is_first_come_first_served(self):
        """先来的先跑；一次门禁的几步连着跑，中间不让别人插进来；名下的进程没了，票作废。"""
        box = BOX / self._testMethodName
        box.mkdir()
        out, full = box / "out", str(box / "full")
        marks = lambda: out.read_text().split() if out.exists() else []

        def step(name: str, *opts: str, hold: float = 0.1) -> list[str]:
            return [sys.executable, str(SRC / "scripts/with_lock.py"), *opts, full, str(box / f"{name}.log"), "sh", "-c", f"echo {name} >> {out}; sleep {hold}"]
        (box / "full.line").mkdir()
        (box / "full.line/99999999").write_text('{"since": 1, "born": "早没了", "waiting": true}')
        one = " ".join(f"'{x}'" if " " in x else x for x in step("a1", "--owner", "$$", "--keep", hold=3)) + "; sleep 3; " \
            + " ".join(f"'{x}'" if " " in x else x for x in step("a2", "--owner", "$$"))
        ps = [subprocess.Popen(["sh", "-c", one + "; sleep 3"], cwd=box)]
        wait_for(lambda: marks(), "第一步开跑")
        for n in ("b", "c", "d"):       # 轮询的时刻各不相同，没有名单就看谁碰巧先问到
            ps.append(subprocess.Popen(step(n, hold=1), cwd=box))
            time.sleep(0.7)
        self.assertEqual([p.wait(60) for p in ps], [0] * 4)
        self.assertEqual(marks(), ["a1", "a2", "b", "c", "d"])
        self.assertEqual(list((box / "full.line").iterdir()), [])

    def test_work_ahead_while_queueing(self):
        """排队时先跑一步：占着位置但不挡别人；轮到自己了还没开跑就不跑。"""
        box = BOX / self._testMethodName
        box.mkdir()
        full, quick = str(box / "full"), str(box / "quick")
        lock = lambda *a: [sys.executable, str(SRC / "scripts/with_lock.py"), *a]
        ahead = lambda: subprocess.Popen(lock("--ahead-of", full, quick, str(box / "x.log"), "touch", str(box / "ran")), cwd=box)
        self.assertEqual((ahead().wait(20), (box / "ran").exists()), (75, False))       # 道空着，直接去跑正事
        busy = subprocess.Popen(lock(full, str(box / "f.log"), "sleep", "8"), cwd=box)
        wait_for(lambda: (box / "f.log").exists(), "道被占着")
        self.assertEqual((ahead().wait(20), (box / "ran").exists()), (0, True))
        (box / "ran").unlink()
        other = subprocess.Popen(lock(quick, str(box / "q.log"), "sleep", "20"), cwd=box)      # 这一步也在排队，等到那边空出来
        wait_for(lambda: (box / "q.log").exists(), "短道被占着")
        self.assertEqual((ahead().wait(20), (box / "ran").exists()), (75, False))
        self.assertEqual((busy.wait(20), other.wait(40)), (0, 0))

    def test_first_answer_wins(self):
        _, wt = self.project()
        q = qs.create(wt, "A", "plan", "decision", "t", [{"question": "q", "options": [{"label": "a"}, {"label": "b"}]}])
        results = []

        def one(i: int) -> None:
            try:
                qs.answer(wt, q["id"], [{"option": i % 2}], "测试")
                results.append(True)
            except qs.AnswerError:
                results.append(False)

        ts = [threading.Thread(target=one, args=(i,)) for i in range(5)]
        [t.start() for t in ts]
        [t.join() for t in ts]
        self.assertEqual(results.count(True), 1)

    def test_diff_guard(self):
        """白名单外的改动、疑似密钥过不了门禁。"""
        _, wt = self.project()
        gate = lambda allow: subprocess.run(["bash", runner.GATE, "quick", allow], cwd=wt, stdout=subprocess.PIPE, stderr=subprocess.STDOUT).returncode
        (wt / "src/a.txt").write_text("ike-task-scheduler-service-implementation")
        self.assertEqual((gate("src"), gate("docs"), gate("")), (0, 1, 1))
        (wt / "src/a.txt").write_text("key = sk-" + "a" * 24)
        self.assertEqual(gate("src"), 1)


if __name__ == "__main__":
    try:
        unittest.main(verbosity=1)
    finally:
        shutil.rmtree(BOX, ignore_errors=True)
