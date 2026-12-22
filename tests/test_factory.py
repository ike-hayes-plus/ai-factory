#!/usr/bin/env python3
"""工厂的回归测试：python3 tests/test_factory.py。用假的 claude（fake_claude.py），不花额度。"""
import fcntl
import json
import os
import shutil
import signal
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from types import SimpleNamespace
from unittest import mock
from pathlib import Path

SRC = Path(__file__).resolve().parent.parent
TMP = Path(tempfile.mkdtemp(prefix="factory-test-")).resolve()
(TMP / "bin").mkdir()
shutil.copy(SRC / "tests/fake_claude.py", TMP / "bin/claude")
(TMP / "bin/claude").chmod(0o755)
os.environ.update(SRC=str(SRC), PATH=f"{TMP / 'bin'}:{os.environ['PATH']}", PYTHONDONTWRITEBYTECODE="1", FACTORY_RETRY_SECONDS="1",
                  GIT_AUTHOR_NAME="t", GIT_AUTHOR_EMAIL="t@t", GIT_COMMITTER_NAME="t", GIT_COMMITTER_EMAIL="t@t")
sys.dont_write_bytecode = True
sys.path.insert(0, str(SRC / "engine"))
import channels  # noqa: E402
import build  # noqa: E402
import cli  # noqa: E402
import config  # noqa: E402
import gate  # noqa: E402
import git as engine_git  # noqa: E402
import job  # noqa: E402
import questions  # noqa: E402
import records  # noqa: E402
import resources  # noqa: E402
import scheduler  # noqa: E402
import session  # noqa: E402
import store  # noqa: E402
import watchdog  # noqa: E402
import web  # noqa: E402
from stages import deliver, design, requirement, review  # noqa: E402

TOML = '''main = "main"
push = true

[modules.app]
path = "app"
test = 'echo run >> "$BOX/runs"; ! grep -rq 坏 src'
'''


def git(cwd: Path, *args: str) -> str:
    return subprocess.run(["git", "-C", str(cwd), *args], check=True, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True).stdout


def ticket(tid: str, *script: list[str], depends_on: tuple = ()) -> dict:
    return {"id": tid, "title": f"工单 {tid}", "role": "backend", "status": "todo", "acceptance": ["做对"], "allowed_paths": ["app/"],
            "depends_on": list(depends_on), "script": list(script)}


def until(cond, seconds: float = 10) -> None:
    """等条件成立，最长等 seconds 秒。不用固定时长：机器忙时也不会偶发失败。"""
    end = time.time() + seconds
    while not cond():
        if time.time() > end:
            raise AssertionError("等了 %s 秒条件还没成立" % seconds)
        time.sleep(0.05)


class FactoryTest(unittest.TestCase):
    def setUp(self) -> None:
        """一个带远程仓库的项目，里面有一个模块 app；other 是别人的一份克隆。"""
        self.box = TMP / self._testMethodName
        self.repo, self.remote, self.other = self.box / "repo", self.box / "remote.git", self.box / "other"
        (self.repo / "app/src").mkdir(parents=True)
        (self.repo / "app/src/list.txt").write_text("原有\n")
        (self.repo / "factory.toml").write_text(TOML)
        git(self.box, "init", "-q", "--bare", "-b", "main", str(self.remote))
        git(self.repo, "init", "-q", "-b", "main")
        git(self.repo, "add", "-A")
        git(self.repo, "commit", "-qm", "初始")
        git(self.repo, "remote", "add", "origin", str(self.remote))
        git(self.repo, "push", "-q", "origin", "main")
        git(self.box, "clone", "-q", str(self.remote), str(self.other))
        os.environ.update(BOX=str(self.box), FACTORY_HOME=str(self.box / "home"))
        store.HOME = self.box / "home"
        self.env = dict(os.environ)
        load, resources.load_percent = resources.load_percent, lambda: 50      # 机器真实的负载忽高忽低：通道的用例不受它影响
        self.addCleanup(lambda: setattr(resources, "load_percent", load))

    def batch(self, *tickets: dict, **scripts) -> str:
        store.save(self.repo, "batches", "B1", {"id": "B1", "state": "ready", "tickets": list(tickets), **scripts})
        return job.new(self.repo, "batch", "B1")

    def start(self, key: str) -> subprocess.Popen:
        out = open(self.box / "console.log", "a")
        p = subprocess.Popen([sys.executable, str(SRC / "engine/job.py"), str(self.repo), key], env=self.env, stdout=out, stderr=out, start_new_session=True)
        out.close()
        self.addCleanup(lambda: p.poll() is None and os.killpg(p.pid, signal.SIGKILL))
        return p

    def run_job(self, key: str) -> dict:
        self.start(key).wait(120)
        return store.load(self.repo, "batches", "B1")

    def lines(self, name: str) -> list[str]:
        f = self.box / name
        return f.read_text().splitlines() if f.exists() else []

    def test_ticket_to_push(self):
        """两张工单做完，合入主分支并推到远程；自测跑过的内容，工单门禁、整批门禁、变基后再验都不重跑。"""
        key = self.batch(ticket("T1", ["put app/src/a.txt 好", "selftest"]), ticket("T2", ["put app/src/b.txt 好", "selftest"], depends_on=("T1",)))
        b = self.run_job(key)
        self.assertEqual((b["state"], b["note"], b["worktree"]), ("delivered", "", ""))
        self.assertEqual(git(self.remote, "log", "--format=%s", "main").splitlines(), ["T2: 工单 T2", "T1: 工单 T1", "初始"])
        self.assertTrue((self.repo / "app/src/b.txt").is_file())                    # 主目录的文件也跟上了
        self.assertEqual(len(self.lines("runs")), 2)                                # 两份不同的内容各跑一次测试
        tests = [r for r in records.rows(self.repo) if r["step"] == "test"]
        self.assertEqual([r["skipped"] for r in tests], [False, True, False, True, True, True])
        self.assertEqual(self.lines("calls"), ["T1 new", "T2 new", "review new"])     # 两张工单评审一次
        self.assertEqual(store.load(self.repo, "jobs", key)["state"], "done")
        self.assertEqual(git(self.repo, "status", "--porcelain"), "")              # 状态目录没有弄脏项目
        self.assertNotIn("factory/B1", git(self.repo, "branch"))

    def test_fix_continues_session(self):
        """门禁没过，接着原来的会话修，不重开。"""
        b = self.run_job(self.batch(ticket("T1", ["put app/src/a.txt 坏"], ["put app/src/a.txt 好", "selftest"])))
        self.assertEqual(b["state"], "delivered")
        self.assertEqual(self.lines("calls"), ["T1 new", "T1 resume", "review new"])
        self.assertEqual(b["tickets"][0]["attempts"], 2)
        # 接着同一个对话做时命令行报的是累计用量（假 claude 也这样报）：两次各 0.5，不是 0.5 + 1.0
        self.assertEqual(sum(r.get("cost", 0) for r in records.rows(self.repo) if r["step"] == "ticket"), 1.0)

    def test_same_error_goes_up(self):
        """同一个错连续出现，不等修满 3 次就交给架构；架构也解决不了的进待决策池，本批搁置，半截改动存成补丁撤出工作间。"""
        b = self.run_job(self.batch(ticket("T1", ["put app/src/a.txt 坏"])))
        self.assertEqual(b["state"], "held")
        self.assertIn("同一个错连续出现", b["note"])
        self.assertEqual(self.lines("calls"), ["T1 new", "T1 resume", "architect new"])
        q = store.load(self.repo, "questions", b["question"])
        self.assertEqual((q["batch"], q["state"], q["basis"], q["recommend"]), ("B1", "open", "没有依据", 0))    # 架构没起草问题：用工厂自己的，明说没有依据
        self.assertTrue((self.repo / ".factory/patches/T1.patch").is_file())
        self.assertEqual(git(self.repo / ".factory/worktrees" / b["worktree"], "status", "--porcelain"), "")
        self.assertEqual(git(self.remote, "log", "--format=%s", "main").splitlines(), ["初始"])

    def test_stop_goes_up(self):
        """开发说做不了的，不重试。"""
        b = self.run_job(self.batch(ticket("T1", ["stop 契约自相矛盾"])))
        self.assertEqual((b["state"], self.lines("calls")), ("held", ["T1 new", "architect new"]))
        self.assertIn("契约自相矛盾", b["note"])

    def test_killed_then_continues(self):
        """作业进程做到一半被杀，重启后接着做：做完的工单不重做，半截的接着改。"""
        key = self.batch(ticket("T1", ["put app/src/a.txt 好", "selftest"]),
                         ticket("T2", ["put app/src/b.txt 半", "hang"], ["put app/src/b.txt 好", "selftest"]))
        p = self.start(key)
        end = time.time() + 60
        while not (self.box / "pid").exists():
            self.assertLess(time.time(), end, "等不到第二张工单开始")
            time.sleep(0.1)
        os.killpg(p.pid, signal.SIGKILL)
        os.kill(int((self.box / "pid").read_text()), signal.SIGKILL)
        p.wait()
        (self.box / "go").touch()
        b = self.run_job(key)
        self.assertEqual(b["state"], "delivered")
        self.assertEqual(self.lines("calls"), ["T1 new", "T2 new", "T2 new leftover", "review new"])
        self.assertEqual((self.repo / "app/src/b.txt").read_text(), "好\n")
        self.assertEqual(len(git(self.remote, "log", "--format=%s", "main").splitlines()), 3)

    def test_remote_moved(self):
        """做的时候远程主分支有了新提交、还改到同一个文件的末尾：跟上、变基、两边新增的都留下、内容变了所以再验一次、再推。"""
        b = self.run_job(self.batch(ticket("T1", ["append app/src/list.txt 我加的", "selftest", "remote app/src/list.txt 别人加的"])))
        self.assertEqual((b["state"], b["note"]), ("delivered", ""))
        self.assertEqual(git(self.remote, "show", "main:app/src/list.txt"), "原有\n别人加的\n我加的\n")
        self.assertEqual(git(self.remote, "log", "--format=%s", "main").splitlines(), ["T1: 工单 T1", "别人的提交", "初始"])
        self.assertEqual(len(self.lines("runs")), 2)

    def test_architect_takes_over(self):
        """开发修不过的，架构接手一次改好，这一批接着走完。"""
        b = self.run_job(self.batch(ticket("T1", ["put app/src/a.txt 坏"]), architect_script=[["put app/src/a.txt 好", "selftest"]]))
        self.assertEqual(b["state"], "delivered")
        self.assertEqual(self.lines("calls"), ["T1 new", "T1 resume", "architect new", "review new"])
        self.assertEqual(git(self.remote, "show", "main:app/src/a.txt"), "好\n")

    def test_review_sends_back(self):
        """评审的阻断项交回开发、接着原会话修；复审接着评审的会话；指不出违反哪一处的不交回修。"""
        found = {"blocking": [{"ticket": "T1", "file": "app/src/a.txt:1", "problem": "少了一行", "violates": "工单 T1 验收标准第 1 条"},
                              {"file": "app/src/a.txt", "problem": "换个写法更好看"}], "suggestions": []}
        b = self.run_job(self.batch(ticket("T1", ["put app/src/a.txt 好", "selftest"], ["append app/src/a.txt 补上", "selftest"]),
                                    review_script=[["say " + json.dumps(found, ensure_ascii=False)], []]))
        self.assertEqual(b["state"], "delivered")
        self.assertEqual(self.lines("calls"), ["T1 new", "review new", "T1 resume", "review resume"])
        self.assertEqual((b["review"]["round"], b["review"]["passed"]), (2, True))
        self.assertEqual(git(self.remote, "log", "--format=%s", "main").splitlines()[:2], ["T1: 改评审指出的问题", "T1: 工单 T1"])
        self.assertEqual(git(self.remote, "show", "main:app/src/a.txt"), "好\n补上\n")

    def test_question_holds_then_resumes(self):
        """架构起草的问题进池，这一批搁置；用户答了以后回到就绪，带着决定接着做。没有推荐的问题被拒收。"""
        q = {"title": "接口返回什么", "detail": "契约没写", "options": [{"label": "返回列表", "effect": "前端不用改", "change": False}],
             "recommend": 0, "basis": "业内通行做法", "reason": "通行做法", "cost": "无", "reversible": True, "costs_money": False}
        key = self.batch(ticket("T1", ["stop 契约没写清"], ["put app/src/a.txt 好", "selftest"]),
                         architect_script=[["say " + json.dumps({"question": q}, ensure_ascii=False)]])
        b = self.run_job(key)
        self.assertEqual(b["state"], "held")
        asked = store.load(self.repo, "questions", b["question"])
        self.assertEqual((asked["title"], asked["batch"]), ("接口返回什么", "B1"))
        with self.assertRaises(ValueError):
            questions.ask(self.repo, {k: v for k, v in q.items() if k != "recommend"})
        questions.answer(self.repo, asked["id"], 0, note="按列表来")
        self.assertEqual(store.load(self.repo, "batches", "B1")["state"], "ready")
        b = self.run_job(job.new(self.repo, "batch", "B1"))
        self.assertEqual(b["state"], "delivered")
        self.assertEqual(self.lines("calls"), ["T1 new", "architect new", "T1 new decided", "review new decided"])

    def test_auto_recommend(self):
        """“我不在，按推荐定”：同一批最多 2 次；撤不回的、全局的不自动。"""
        q = {"title": "t", "detail": "d", "options": [{"label": "a", "effect": "e"}], "recommend": 0, "basis": "模型自己的判断", "reason": "r",
             "cost": "c", "reversible": True, "costs_money": False}
        store.save(self.repo, "batches", "B1", {"id": "B1", "state": "held", "tickets": []})
        self.requirement("held")
        ids = [questions.ask(self.repo, q, batch="B1") for _ in range(3)] + [questions.ask(self.repo, {**q, "reversible": False}, batch="B2"),
                                                                           questions.ask(self.repo, q, requirement="R-001"), questions.ask(self.repo, q, scope="global")]
        self.assertEqual(questions.auto(self.repo), [])                             # 开关没开
        store.write_json(self.repo / ".factory/settings.json", {"auto_recommend": True})
        self.assertEqual(questions.auto(self.repo), ids[:2] + ids[4:5])             # 设计阶段的问题也按推荐定；全局的不自动
        self.assertEqual([q["id"] for q in questions.waiting(self.repo)], [ids[2], ids[3], ids[5]])
        self.assertEqual(self.state("requirements", "R-001"), "confirmed")

    # ---------- 需求和设计 ----------
    def requirement(self, state: str = "new", **more) -> str:
        store.save(self.repo, "requirements", "R-001", {"id": "R-001", "text": "加一个列表", "state": state, **more})
        return "R-001"

    def run_kind(self, kind: str, target: str) -> None:
        self.start(job.new(self.repo, kind, target)).wait(120)

    FOUND = {"title": "加列表", "clear": ["有一个列表"], "unclear": [], "scenarios": ["打开能看到列表"], "grants": [], "modules": ["app"], "depends": []}
    POINT = {"point": "排序", "question": "按什么排", "recommend": "按时间", "reason": "常见做法"}
    CONFIRMED = {**FOUND, "unclear": [{**POINT, "answer": "按时间"}]}
    TICKET = {"title": "写列表", "role": "backend", "acceptance": ["能列出来"], "allowed_paths": ["app/"]}

    def say(self, data: dict) -> list[str]:
        return ["say " + json.dumps(data, ensure_ascii=False)]

    def test_requirement_two_kinds(self):
        """需求分两类，挑漏补上漏问的；有歧义的没答完不放行。验收场景单独存，不进需求文档。"""
        rid = self.requirement(requirement_script=[self.say({**self.FOUND, "unclear": [self.POINT]})],
                               critic_script=[self.say({"missed": [{**self.POINT, "point": "分页"}]})])
        self.run_kind("requirement", rid)
        r = store.load(self.repo, "requirements", rid)
        self.assertEqual((r["state"], [u["by"] for u in r["unclear"]]), ("pending", ["requirement", "critic"]))
        self.assertEqual(self.lines("calls"), ["requirement new", "critic new scenarios"])     # 挑漏看得到验收场景，查它覆盖全没有
        self.assertIn("打开能看到列表", (self.repo / ".factory/scenarios/R-001.md").read_text())
        with self.assertRaises(ValueError):
            requirement.confirm(self.repo, rid, ["按时间"])
        self.assertEqual(store.load(self.repo, "requirements", rid)["state"], "pending")
        requirement.confirm(self.repo, rid, ["按时间", "不分页"])
        r = store.load(self.repo, "requirements", rid)
        self.assertEqual(r["state"], "confirmed")
        self.assertNotIn("打开能看到列表", requirement.document(r))

    def test_small_requirement_still_critic(self):
        """没有歧义、只涉及一个模块的小需求也挑漏（验收场景要有人查覆盖全没有）；结论不合格的退回原会话重给。"""
        rid = self.requirement(requirement_script=[self.say({**self.FOUND, "scenarios": []}), self.say(self.FOUND)])
        self.run_kind("requirement", rid)
        self.assertEqual(store.load(self.repo, "requirements", rid)["state"], "pending")
        self.assertEqual(self.lines("calls"), ["requirement new", "requirement resume", "critic new scenarios"])

    def test_design_to_delivery(self):
        """设计：超过大小上限的批次被退回重拆；合格的进批次池，文档合入主分支。开发看不到验收场景，评审看得到。"""
        big = {"design_doc": "factory/design/R-001.md", "batches": [{"title": "全部", "tickets": [self.TICKET] * 10}]}
        good = {"design_doc": "factory/design/R-001.md", "batches": [{"title": "后端", "tickets": [self.TICKET, {**self.TICKET, "depends_on": [0]}]},
                                                                  {"title": "收尾", "depends": [0], "tickets": [self.TICKET]}]}
        rid = self.requirement("confirmed", **self.CONFIRMED, architect_script=[["put factory/design/R-001.md 契约", *self.say(big)], self.say(good)])
        store.write_text(self.repo / ".factory/scenarios/R-001.md", "- 打开能看到列表\n")
        self.run_kind("design", rid)
        self.assertEqual(self.lines("calls"), ["architect new", "architect resume"])
        r, b1, b2 = store.load(self.repo, "requirements", rid), store.load(self.repo, "batches", "B-001"), store.load(self.repo, "batches", "B-002")
        self.assertEqual((r["state"], r["worktree"], r["plan"]), ("running", "", None))
        self.assertEqual((b1["state"], b1["final"], b2["depends"], b1["tickets"][1]["depends_on"]), ("waiting", False, ["B-001"], ["B-001-T1"]))
        self.assertIn("按什么排 → 按时间", git(self.remote, "show", "main:factory/requirements/R-001.md"))
        self.assertEqual(git(self.remote, "show", "main:factory/design/R-001.md"), "契约\n")
        self.run_kind("batch", "B-001")
        self.assertEqual(store.load(self.repo, "batches", "B-001")["state"], "delivered")
        self.assertEqual(self.lines("calls")[2:], ["B-001-T1 new", "B-001-T2 new", "review new scenarios"])

    def test_design_asks_first(self):
        """设计里要用户定的技术决策，开工前一次进池；答完接着原来的设计会话出批次。"""
        q = {"title": "存哪", "detail": "两种都行", "options": [{"label": "文件", "effect": "简单"}, {"label": "数据库", "effect": "要建表"}],
             "recommend": 0, "basis": "项目已有文档", "reason": "现在就是文件", "cost": "无", "reversible": True, "costs_money": False}
        rid = self.requirement("confirmed", **self.CONFIRMED, architect_script=[self.say({"questions": [q]}), [
            "put factory/design/R-001.md 契约", *self.say({"design_doc": "factory/design/R-001.md", "batches": [{"title": "做", "tickets": [self.TICKET]}]})]])
        self.run_kind("design", rid)
        asked = questions.waiting(self.repo)
        self.assertEqual((store.load(self.repo, "requirements", rid)["state"], [x["requirement"] for x in asked]), ("held", [rid]))
        self.assertEqual(store.every(self.repo, "batches"), [])
        questions.answer(self.repo, asked[0]["id"], 0)
        self.assertEqual(store.load(self.repo, "requirements", rid)["state"], "confirmed")
        self.run_kind("design", rid)
        self.assertEqual(self.lines("calls"), ["architect new", "architect resume decided"])
        self.assertEqual((store.load(self.repo, "requirements", rid)["state"], store.load(self.repo, "batches", "B-001")["final"]), ("running", True))

    def test_withdraw(self):
        """还没开工的需求可以撤回到待确认池，它的批次撤掉；改了回答再确认，重新设计。已经开工的撤不了。"""
        plan = {"design_doc": "factory/design/R-001.md", "batches": [{"title": "做", "tickets": [self.TICKET]}]}
        rid = self.requirement("confirmed", **self.CONFIRMED, architect_script=[["put factory/design/R-001.md 契约", *self.say(plan)]] * 2)
        self.run_kind("design", rid)
        self.assertTrue(requirement.can_withdraw(self.repo, store.load(self.repo, "requirements", rid)))
        requirement.withdraw(self.repo, rid)
        self.assertEqual((self.state("requirements", rid), self.state("batches", "B-001")), ("pending", "withdrawn"))
        self.assertEqual((scheduler.tick(self.repo, 1), records.progress(self.repo, 1)["batches"]), ([], []))     # 撤回的不派、不算进度
        requirement.confirm(self.repo, rid, ["按名字"])
        self.run_kind("design", rid)
        self.assertEqual(self.lines("calls"), ["architect new", "architect new"])
        self.assertEqual((self.state("batches", "B-002"), store.load(self.repo, "batches", "B-002")["final"]), ("waiting", True))
        self.assertIn("按什么排 → 按名字", git(self.remote, "show", "main:factory/requirements/R-001.md"))
        store.change(self.repo, "batches", "B-002", lambda b: b["tickets"][0].update(status="done"))
        with self.assertRaises(ValueError):
            requirement.withdraw(self.repo, rid)

    def test_apply_decision(self):
        """用户的回答要改东西的：没做的工单直接改，另补一张修正工单，然后这一批回到就绪。"""
        q = {"title": "t", "detail": "d", "options": [{"label": "改", "effect": "e", "change": True}], "recommend": 0, "basis": "模型自己的判断",
             "reason": "r", "cost": "c", "reversible": True, "costs_money": False}
        self.batch(ticket("T1"), architect_script=[self.say({"tickets": [{**self.TICKET, "id": "T1", "title": "改过的"}, self.TICKET]})])
        store.change(self.repo, "batches", "B1", {"state": "held", "review": {"blocking": [{"problem": "照旧内容提的"}], "head": "x", "round": 3}})
        questions.answer(self.repo, questions.ask(self.repo, q, batch="B1"), 0)
        self.assertEqual(store.load(self.repo, "batches", "B1")["state"], "held")          # 要改的先不放开
        self.assertEqual(store.load(self.repo, "batches", "B1")["review"], {"head": "x"})  # 照旧内容提的评审意见作废
        self.run_kind("apply", "B1")
        b = store.load(self.repo, "batches", "B1")
        self.assertEqual((b["state"], [t["title"] for t in b["tickets"]], "pending_change" in b), ("ready", ["改过的", "写列表"], False))

    def test_whole_check(self):
        """多批次的需求全部合入后整体检查一次：有问题的交回设计出修正批次。"""
        found = {"blocking": [{"file": "app/src/a.txt", "problem": "两批各写了一份", "violates": "验收场景第 1 条"}]}
        rid = self.requirement("checking", **self.CONFIRMED, base=git(self.repo, "rev-parse", "main").strip(), review_script=[self.say(found)])
        store.write_text(self.repo / ".factory/scenarios/R-001.md", "- 打开能看到列表\n")
        self.run_kind("check", rid)
        r = store.load(self.repo, "requirements", rid)
        self.assertEqual((r["state"], r["findings"][0]["problem"], r["checks"]), ("confirmed", "两批各写了一份", 1))

    # ---------- 调度、名额、看门狗 ----------
    def drive(self, until, what: str, seconds: int = 60):
        """像后台服务那样一遍遍调度（只给 1 条线），直到条件成立。"""
        end = time.time() + seconds
        while time.time() < end:
            scheduler.tick(self.repo, 1)
            if until():
                return
            time.sleep(0.2)
        self.fail(f"等不到：{what}\n" + "\n".join(f.read_text()[-1500:] for f in sorted((self.repo / ".factory/logs").glob("J-*.log"))))

    def state(self, kind: str, key: str) -> str:
        return (store.load(self.repo, kind, key) or {}).get("state", "")

    def test_scheduler_runs_everything(self):
        """用户只做两件事：提需求、确认。其余自动：分析、设计、做、评审、交付；单批次的需求不做整体检查。"""
        plan = {"design_doc": "factory/design/R-001.md", "batches": [{"title": "做", "tickets": [self.TICKET]}]}
        rid = requirement.submit(self.repo, "加一个列表")
        store.change(self.repo, "requirements", rid, {"requirement_script": [self.say(self.FOUND)],
                                                      "architect_script": [["put factory/design/R-001.md 契约", *self.say(plan)]]})
        self.drive(lambda: self.state("requirements", rid) == "pending", "需求进待确认池")
        self.assertEqual(scheduler.tick(self.repo, 1), [])                          # 没确认：什么都不派
        requirement.confirm(self.repo, rid, [])
        self.drive(lambda: self.state("requirements", rid) == "delivered", "需求交付")
        self.assertEqual([j["kind"] for j in store.every(self.repo, "jobs")], ["requirement", "design", "batch"])
        self.assertEqual(self.lines("calls"), ["requirement new", "critic new scenarios", "architect new", "B-001-T1 new", "review new scenarios"])
        self.assertTrue(git(self.remote, "log", "--format=%s", "main").startswith("B-001-T1: 写列表"))

    def test_held_batch_does_not_block_others(self):
        """一批搁置，别的批照常做；都被它卡住时才算整体停下，并指出先答哪个问题。"""
        store.save(self.repo, "batches", "B1", {"id": "B1", "state": "ready", "tickets": [ticket("T1", ["stop 定不了"])]})
        store.save(self.repo, "batches", "B2", {"id": "B2", "state": "ready", "tickets": [ticket("T2", ["put app/src/a.txt 好", "selftest"])]})
        store.save(self.repo, "batches", "B3", {"id": "B3", "state": "waiting", "depends": ["B1"], "tickets": [ticket("T3")]})
        self.drive(lambda: self.state("batches", "B1") == "held" and self.state("batches", "B2") == "delivered", "B1 搁置、B2 交付")
        view = scheduler.overview(self.repo)
        self.assertEqual((view["stopped"], view["answer_first"]), (True, store.load(self.repo, "batches", "B1")["question"]))
        self.assertIn("能放开 2 个", view["why"])
        self.assertEqual(self.state("batches", "B3"), "waiting")

    def test_build_queue_gives_up_slot(self):
        """构建在排队：这条线让出名额，调度器拿它先做不用构建的活；排到了接着做，排队时间记下来。"""
        (store.HOME / "channels").mkdir(parents=True)
        lanes = [open(store.HOME / "channels" / f"build-{i}.lock", "a") for i in range(channels.BUILD_LANES)]
        self.addCleanup(lambda: [f.close() for f in lanes])
        for f in lanes:
            fcntl.flock(f, fcntl.LOCK_EX)                                           # 构建通道都被别人占着
        self.batch(ticket("T1", ["put app/src/a.txt 好", "selftest"]))
        store.change(self.repo, "jobs", "J-001", {"state": "done"})                # 这个测试由调度器自己派
        running = lambda: next((j for j in store.every(self.repo, "jobs") if j["kind"] == "batch" and j["state"] == "running"), {})
        self.drive(lambda: running().get("waiting_since"), "批次开始排队")
        self.assertFalse(running()["holds_slot"])
        rid = requirement.submit(self.repo, "加一个列表")
        store.change(self.repo, "requirements", rid, {"requirement_script": [self.say(self.FOUND)]})
        self.drive(lambda: self.state("requirements", rid) == "pending", "只有 1 条线，批次排队时需求照样做完")
        waiting = running()
        self.assertTrue(waiting["waiting_since"])
        for f in lanes:
            f.close()
        self.drive(lambda: self.state("batches", "B1") == "delivered", "批次排到构建后做完")
        self.assertGreater(store.load(self.repo, "jobs", waiting["id"])["waited"], 0)
        self.assertGreater(max(r["wait_seconds"] for r in records.rows(self.repo) if r["step"] == "test"), 0)

    def test_stuck_job_is_stopped_and_redone(self):
        """执行者没了动静超过时限：连它起的进程一起结束，批次交还，新作业从断的地方接着做。"""
        self.batch(ticket("T1", ["put app/src/b.txt 半", "hang"], ["put app/src/b.txt 好", "selftest"]))
        store.change(self.repo, "jobs", "J-001", {"state": "done"})
        self.drive(lambda: (self.box / "pid").exists(), "工单开始")
        j = next(j for j in store.every(self.repo, "jobs") if j["state"] == "running")
        child = int((self.box / "pid").read_text())
        os.kill(j["pid"], signal.SIGSTOP)                                           # 作业整个僵住
        store.save(self.repo, "jobs", j["id"], {**store.load(self.repo, "jobs", j["id"]), "deadline": time.time() - 1})
        self.assertEqual(watchdog.sweep(self.repo), [j["id"]])
        self.assertFalse(watchdog.alive(j["pid"]) or watchdog.alive(child))
        b = store.load(self.repo, "batches", "B1")
        self.assertEqual((b["state"], b["strikes"], store.load(self.repo, "jobs", j["id"])["state"]), ("ready", 1, "failed"))
        (self.box / "go").touch()
        self.drive(lambda: self.state("batches", "B1") == "delivered", "接着做完")
        self.assertEqual(self.lines("calls"), ["T1 new", "T1 new leftover", "review new"])

    def test_change_requirement_midway(self):
        """做到一半改需求：还没开工的批次直接改内容；进行中、被新需求作废的，做完手上这张就停，做完的留下，没开始的不做了。"""
        store.save(self.repo, "batches", "B-001", {"id": "B-001", "title": "旧的", "state": "ready", "tickets": [
            ticket("T1", ["put app/src/a.txt 好", "hang", "selftest"]), ticket("T2")]})
        store.save(self.repo, "batches", "B-002", {"id": "B-002", "title": "还没开工的", "state": "waiting", "depends": ["B-001"], "tickets": [ticket("T3")]})
        self.drive(lambda: (self.box / "pid").exists(), "B-001 开工")
        plan = {"design_doc": "factory/design/R-001.md", "stop": ["B-001"], "revise": [{"batch": "B-002", "tickets": [{**self.TICKET, "title": "改后的"}]}],
                "batches": [{"title": "新的", "depends": ["B-001"], "tickets": [self.TICKET]}]}
        rid = self.requirement("confirmed", **self.CONFIRMED, architect_script=[["put factory/design/R-001.md 契约", *self.say(plan)]])
        self.run_kind("design", rid)
        self.assertEqual([t["title"] for t in store.load(self.repo, "batches", "B-002")["tickets"]], ["改后的"])
        self.assertNotIn("revising", store.load(self.repo, "batches", "B-002"))     # 放出新工单后不再占着
        (self.box / "go").touch()
        self.drive(lambda: all(b["state"] == "delivered" for b in store.every(self.repo, "batches")), "三个批次都交付")
        self.assertEqual([t["id"] for t in store.load(self.repo, "batches", "B-001")["tickets"]], ["T1"])       # T2 没开始，不做了
        self.assertEqual(store.load(self.repo, "requirements", rid)["follows"], ["B-002"])
        self.assertNotIn("T2 new", self.lines("calls"))
        store.write_text(self.repo / ".factory/scenarios/R-001.md", "- 打开能看到列表\n")
        self.drive(lambda: self.state("requirements", rid) == "delivered", "它管着两个批次，整体检查后交付")
        self.assertEqual(store.every(self.repo, "jobs")[-1]["kind"], "check")

    # ---------- 断在半路、卡住、合不了 ----------
    QUESTION = {"title": "t", "detail": "d", "options": [{"label": "改", "effect": "e", "change": True}], "recommend": 0, "basis": "模型自己的判断",
                "reason": "r", "cost": "c", "reversible": True, "costs_money": False}

    def dead_job(self, kind: str, target: str, state: str = "running", **more) -> str:
        """一个进程已经没了的作业。"""
        p = subprocess.Popen(["true"])
        p.wait()
        key = job.new(self.repo, kind, target)
        store.change(self.repo, "jobs", key, {"state": state, "pid": p.pid, **more})
        return key

    def test_conflict_resolved_by_architect(self):
        """两边改到同一处、自动合不了：交给架构合；它顺手改的别的文件不要，变基照样接得下去。"""
        b = self.run_job(self.batch(ticket("T1", ["put app/src/list.txt 我改的", "selftest", "remote app/src/list.txt 别人加的"]),
                                    architect_script=[["put app/src/list.txt 合好的", "append factory.toml # 顺手改的"]]))
        self.assertEqual((b["state"], b["note"]), ("delivered", ""))
        self.assertEqual(git(self.remote, "show", "main:app/src/list.txt").strip(), "合好的")
        self.assertNotIn("顺手改的", git(self.remote, "show", "main:factory.toml"))

    def test_main_moves_while_verifying(self):
        """再验的那几分钟里有人往本地主分支提交了：不推，重新变基再验，推上去的和本地合进来的是同一个提交，远程和本地不分叉。"""
        wt = self.repo / ".factory/worktrees/W1"
        git(self.repo, "worktree", "add", "-q", "-b", "factory/B1", str(wt), "main")
        (wt / "app/src/b.txt").write_text("好\n")
        git(wt, "add", "-A")
        git(wt, "commit", "-qm", "B1")
        rounds = []

        def verified(base: str) -> bool:
            if not rounds:
                (self.repo / "README.md").write_text("用户自己改的\n")
                git(self.repo, "add", "-A")
                git(self.repo, "commit", "-qm", "用户的提交")
            rounds.append(base)
            return True
        job_ = type("J", (), {"cfg": config.load(self.repo), "target": "B1", "wt": wt, "project": self.repo, "id": "", "kind": "batch",
                              "beat": lambda self, *a, **k: None})()
        self.assertEqual(deliver.land(job_, verified)[:2], (True, ""))
        self.assertEqual((len(rounds), git(self.repo, "rev-parse", "main"), git(self.remote, "log", "--format=%s", "-2", "main").splitlines()),
                         (2, git(self.remote, "rev-parse", "main"), ["B1", "用户的提交"]))

    def test_conflict_without_markers(self):
        """主分支改了、本批删了同一个文件：没有冲突标记，架构没处理就不算合好，搁置问用户，本批的提交不丢。"""
        key = self.batch(ticket("T1", ["hang", "put app/src/b.txt 好", "selftest"]))
        p = self.start(key)
        end = time.time() + 60
        while not (self.box / "pid").exists():
            self.assertLess(time.time(), end)
            time.sleep(0.1)
        (self.repo / ".factory/worktrees/W1/app/src/list.txt").unlink()
        with open(self.other / "app/src/list.txt", "a") as f:
            f.write("别人改的\n")
        git(self.other, "commit", "-qam", "别人的提交")
        git(self.other, "push", "-q", "origin", "main")
        (self.box / "go").touch()
        p.wait(120)
        b = store.load(self.repo, "batches", "B1")
        self.assertEqual(b["state"], "held")
        self.assertIn("合不到一起", b["note"])
        self.assertEqual(git(self.repo, "log", "--format=%s", "factory/B1").splitlines()[0], "T1: 工单 T1")
        self.assertEqual(git(self.remote, "show", "main:app/src/list.txt"), "原有\n别人改的\n")

    def test_patch_that_does_not_apply(self):
        """半截改动打不回去：工作间保持原样，不留冲突标记，内容交给接手的会话。"""
        f, patch = self.repo / "app/src/list.txt", self.box / "x.patch"
        f.write_text("我的半截\n")
        engine_git.save_patch(self.repo, patch)
        f.write_text("别人的\n")
        git(self.repo, "commit", "-qam", "别的")
        self.assertIn("我的半截", engine_git.restore_patch(self.repo, patch))
        self.assertEqual((f.read_text(), git(self.repo, "status", "--porcelain")), ("别人的\n", ""))

    def test_failed_apply_waits_for_user(self):
        """决定没落实成：问用户，答之前不再派；答完再落实一次，不跳过落实直接开工。"""
        self.batch(ticket("T1"))
        store.change(self.repo, "jobs", "J-001", {"state": "done"})
        store.change(self.repo, "batches", "B1", {"state": "held"})
        questions.answer(self.repo, questions.ask(self.repo, self.QUESTION, batch="B1"), 0)
        self.run_kind("apply", "B1")
        self.assertEqual((scheduler._wanted(self.repo), len(questions.waiting(self.repo))), ([], 1))
        questions.answer(self.repo, questions.waiting(self.repo)[0]["id"], 0, note="这样改")
        self.assertEqual((self.state("batches", "B1"), scheduler._wanted(self.repo)), ("held", [("apply", "B1")]))

    def test_answer_after_review_is_used(self):
        """评审到头问了用户：答完带着用户的话再修，不会把以前修过的当成这次已经修了。"""
        found = self.say({"blocking": [{"ticket": "T1", "file": "app/src/a.txt", "problem": "不对", "violates": "验收标准第 1 条"}]})
        fix = lambda n: [f"append app/src/a.txt 第{n}次", "selftest"]
        self.run_job(self.batch(ticket("T1", ["put app/src/a.txt 好", "selftest"], fix(1), fix(2), fix(3)), review_script=[found, found, found, []]))
        b = store.load(self.repo, "batches", "B1")
        self.assertEqual(b["state"], "held")
        questions.answer(self.repo, b["question"], 0, note="加第三行")
        self.assertEqual(self.run_job(job.new(self.repo, "batch", "B1"))["state"], "delivered")
        self.assertEqual(self.lines("calls")[-2:], ["T1 resume decided", "review new decided"])

    def test_fixed_but_not_recorded(self):
        """评审的问题改完提交了、没记账就断了：重启后不再交回去改，直接复审。"""
        key = self.batch(ticket("T1", ["put app/src/a.txt 好", "selftest"]))
        wt = engine_git.take(self.repo, "batches", "B1", "main")
        head = git(wt, "rev-parse", "HEAD").strip()
        (wt / "app/src/a.txt").write_text("好\n")
        git(wt, "add", "-A")
        git(wt, "commit", "-qm", "T1: 改评审指出的问题")
        store.change(self.repo, "batches", "B1", lambda b: (b["tickets"][0].update(status="done"), b.update(
            review={"round": 1, "head": head, "session": "s1", "blocking": [{"ticket": "T1", "problem": "p", "violates": "v"}]})))
        self.assertEqual(self.run_job(key)["state"], "delivered")
        self.assertEqual(self.lines("calls"), ["review resume"])

    def test_sweep_respects_real_state(self):
        """作业没了：派出去没起来的也算；没开工就倒下的也计次数；活已经做完、只是没记账的不退回去；别的进程碰巧占了开机前的编号，不误杀。"""
        self.requirement("running")
        done = self.dead_job("design", "R-001")
        self.assertEqual((watchdog.sweep(self.repo), self.state("requirements", "R-001")), ([done], "running"))
        store.save(self.repo, "batches", "B1", {"id": "B1", "state": "ready", "tickets": [ticket("T1")]})
        for _ in range(watchdog.STRIKES):
            self.dead_job("batch", "B1", state="queued")
            watchdog.sweep(self.repo)
        self.assertEqual((self.state("batches", "B1"), len(questions.waiting(self.repo))), ("held", 1))
        lost = job.new(self.repo, "requirement", "R-001")                           # 建了作业还没起进程就断电
        self.assertEqual(watchdog.sweep(self.repo), [])
        store.change(self.repo, "jobs", lost, {"created": time.time() - watchdog.START - 1})
        self.assertEqual(watchdog.sweep(self.repo), [lost])
        other = subprocess.Popen(["sleep", "60"], start_new_session=True)
        self.addCleanup(lambda: (other.kill(), other.wait()))
        old = job.new(self.repo, "requirement", "R-001")
        store.change(self.repo, "jobs", old, {"state": "running", "pid": other.pid, "created": watchdog.booted() - 60, "deadline": time.time() + 999})
        self.assertGreater(watchdog.booted(), 0)
        self.assertEqual((watchdog.sweep(self.repo), other.poll()), ([old], None))

    def test_dead_waiter_is_cleared(self):
        """排队等构建的自测被停掉：排队标记作废，名额收回，时限照常算。"""
        key = self.dead_job("batch", "B1")
        waiter = subprocess.Popen(["true"])
        waiter.wait()
        store.change(self.repo, "jobs", key, {"pid": os.getpid(), "waiting_since": time.time() - 5, "waiter": waiter.pid, "holds_slot": False})
        job.Job(self.repo, key).beat("接着做")
        j = store.load(self.repo, "jobs", key)
        self.assertEqual((j["holds_slot"], j["waiting_since"], j["waited"] >= 5), (True, 0, True))

    def test_release_interrupted(self):
        """建批次建到一半断了：空批次不派、不算交付，重来时补上工单，不重复建。"""
        plan = {"design_doc": "factory/design/R-001.md", "stamp": "s", "batches": [{"title": "做", "tickets": [self.TICKET]}]}
        rid = self.requirement("designing", plan=plan)
        store.create(self.repo, "batches", "B", {"requirement": rid, "title": "做", "state": "building", "plan": "s", "index": 0, "final": True, "tickets": []})
        self.assertEqual(scheduler._wanted(self.repo), [])
        key = job.new(self.repo, "design", rid)
        design.release(job.Job(self.repo, key))
        rows = store.every(self.repo, "batches")
        self.assertEqual([(b["state"], len(b["tickets"])) for b in rows], [("waiting", 1)])

    def test_offline_has_limit(self):
        """连不上：页面顶部显示；等到上限还不恢复，当成环境问题问用户。额度用完的一直等到恢复，不问。"""
        key, saved = self.batch(ticket("T1")), (session._once, session.OFFLINE_LIMIT, session.RETRY_SECONDS)
        self.addCleanup(lambda: [setattr(session, n, v) for n, v in zip(("_once", "OFFLINE_LIMIT", "RETRY_SECONDS"), saved)])
        session.OFFLINE_LIMIT, session.RETRY_SECONDS = 0.3, 0.1
        store.change(self.repo, "jobs", key, {"state": "running"})
        run = lambda: session.run(self.repo, "x", skill="backend", models={}, tools=[], limit=1, log=self.box / "l", beat=job.Job(self.repo, key).beat)
        session._once = lambda *a: (1, "API Error: Connection error.", {"tools": 0, "session": ""})
        with self.assertRaises(questions.Stuck) as stuck:
            run()
        self.assertEqual(stuck.exception.scope, "global")
        self.assertIn(session.OFFLINE, scheduler.overview(self.repo)["why"])
        replies = [(1, "You've hit your weekly limit · resets Dec 22", {"tools": 0, "session": ""})] * 5 + [(0, "好了", {"tools": 1, "session": "s"})]
        session._once = lambda *a: replies.pop(0)
        self.assertEqual(run()[0], 0)

    def configure(self, toml: str) -> None:
        (self.repo / "factory.toml").write_text(toml)
        git(self.repo, "add", "-A")
        git(self.repo, "commit", "-qm", "配置")
        git(self.repo, "push", "-q", "origin", "main")

    def test_upstream_built_once(self):
        """要验的模块依赖的模块先构建出来，不跑它的测试；内容没变的不再构建。"""
        (self.repo / "lib").mkdir()
        (self.repo / "lib/a.txt").write_text("库\n")
        self.configure(TOML + 'deps = ["lib"]\n\n[modules.lib]\npath = "lib"\nbuild = \'echo lib >> "$BOX/builds"\'\ntest = \'echo lib >> "$BOX/runs"\'\n')
        b = self.run_job(self.batch(ticket("T1", ["put app/src/a.txt 好", "selftest"]), ticket("T2", ["put app/src/b.txt 好", "selftest"])))
        self.assertEqual((b["state"], self.lines("builds"), self.lines("runs")), ("delivered", ["lib"], ["run", "run"]))

    def test_ticket_gate_compiles_dependents(self):
        """工单改到被依赖的模块：工单门禁把直接依赖它的模块编译一遍（接口改坏了当场拦住），不跑它们的测试。"""
        (self.repo / "lib").mkdir()
        (self.repo / "lib/a.txt").write_text("库\n")
        self.configure(TOML + 'build = \'echo app >> "$BOX/builds"\'\ndeps = ["lib"]\n\n[modules.lib]\npath = "lib"\n'
                       'build = \'echo lib >> "$BOX/builds"\'\ntest = \'echo lib >> "$BOX/runs"\'\n')
        (self.repo / "lib/a.txt").write_text("库改了\n")
        self.assertTrue(gate.check(self.repo, self.repo, {"lib/a.txt"})[0])
        self.assertEqual((self.lines("builds"), self.lines("runs")), (["lib", "app"], ["lib"]))

    def test_checks_module_follows_what_it_checks(self):
        """检查别的模块的模块（checks）：它检查的模块改了就跟着跑快测，快测拿得到改动清单、只挑相关的检查。"""
        (self.repo / "rules").mkdir()
        (self.repo / "rules/r.txt").write_text("规则\n")
        self.configure(TOML + '\n[modules.rules]\npath = "rules"\ndeps = ["app"]\nchecks = true\ntest = "true"\n'
                       'quick = \'echo rules >> "$BOX/runs"; cat "$FACTORY_CHANGED" >> "$BOX/seen"\'\n')
        (self.repo / "app/src/a.txt").write_text("好\n")
        self.assertTrue(gate.check(self.repo, self.repo, {"app/src/a.txt"})[0])
        self.assertEqual((self.lines("runs"), self.lines("seen")), (["run", "rules"], ["app/src/a.txt"]))

    def test_lost_test_cases_blocked(self):
        """按测试报告比用例：主分支上每日检查跑整套测试时通过的用例，这次跑了它所在的类、它自己却没了或被跳过，算没过；
        工单写明要改的旧测试放行。没配报告的模块不比。"""
        (self.repo / "app/rep.sh").write_text('mkdir -p rep\nprintf \'<testsuite><testcase classname="x.ATest" name="a"/>%s</testsuite>\' '
                                              '"$(cat "$BOX/b" 2>/dev/null)" > rep/r.xml\n')
        (self.repo / ".gitignore").write_text("rep/\n")
        self.configure(TOML.replace("test = ", "reports = \"rep/*.xml\"\nquick = \"bash rep.sh\"\ntest = "))
        cfg = config.load(self.repo)
        cfg["modules"]["app"]["test"] = "bash rep.sh"
        (self.box / "b").write_text('<testcase classname="x.ATest" name="b"/>')
        self.assertTrue(build.run(self.repo, self.repo, cfg, "app", "test", baseline=True)[0])      # 每日检查：记下 a、b
        (self.box / "b").write_text('<testcase classname="x.ATest" name="b"><skipped/></testcase>')
        (self.repo / "app/src/a.txt").write_text("改了\n")
        ok, out, _, _ = build.run(self.repo, self.repo, cfg, "app", "quick", changed={"app/src/a.txt"})
        self.assertEqual((ok, "x.ATest#b" in out), (False, True))
        self.assertTrue(build.run(self.repo, self.repo, cfg, "app", "quick", changed={"app/src/a.txt"}, allow=["app/test/ATest.java"])[0])
        (self.box / "b").write_text("")         # 整个用例删了：同样拦
        (self.repo / "app/src/a.txt").write_text("又改了\n")
        self.assertFalse(build.run(self.repo, self.repo, cfg, "app", "quick", changed={"app/src/a.txt"})[0])

    def test_tidy_state(self):
        """一天收拾一次：结束了一周的作业挪进归档，调度只读在用的；报表照样找得到；编号不撞。旧日志删掉。"""
        old, now = job.new(self.repo, "batch", "B1"), job.new(self.repo, "batch", "B2")
        store.change(self.repo, "jobs", old, {"state": "done", "ended": time.time() - 8 * 86400})
        log = store.state(self.repo) / "logs" / "old.log"
        store.write_text(log, "x")
        os.utime(log, (time.time() - 31 * 86400,) * 2)
        store.tidy(self.repo)
        self.assertEqual(([j["id"] for j in store.every(self.repo, "jobs")], len(store.every(self.repo, "jobs", archived=True)), log.exists()),
                         ([now], 2, False))
        (store.state(self.repo) / "jobs" / ".next-J").unlink()
        self.assertEqual(job.new(self.repo, "batch", "B3"), "J-003")

    def test_declared_inputs(self):
        """不属于模块的文件：声明了 ignore 的不影响任何模块，声明成某模块 inputs 的只影响它（进它的指纹、改了验它），都不算影响全部。"""
        cfg = config.parse('main = "main"\nignore = [".github/", "scripts/*.sh"]\n[modules.app]\npath = "app"\ntest = "x"\ninputs = ["tools/gen/**/*.py"]\n'
                           '[modules.web]\npath = "web"\ntest = "x"\n')
        self.assertEqual([(config.users(cfg, f), config.shared(cfg, f)) for f in
                          (".github/ci.yml", "scripts/a.sh", "scripts/x/a.sh", "tools/gen/a/b.py", "pom.xml")],
                         [(set(), False), (set(), False), (set(), True), ({"app"}, False), (set(), True)])
        self.assertEqual(build._groups({"tools/gen/a/b.py": 1, "pom.xml": 1, ".github/ci.yml": 1}, cfg), ({"app": ["tools/gen/a/b.py"], "web": []}, {"pom.xml"}))

    def test_affected_command(self):
        """配了下游命令（affected）的，整批门禁照它说的测下游，不按文件名搜；它说 all 或没跑成，下游全测。"""
        for name in ("web", "mail"):
            (self.repo / name).mkdir()
            (self.repo / name / "a.txt").write_text("和它没关系\n")
        module = lambda n: f'\n[modules.{n}]\npath = "{n}"\ndeps = ["app"]\nbuild = "true"\ntest = \'echo {n} >> "$BOX/runs"\'\n'
        self.configure(TOML.replace('push = true', 'push = true\naffected = \'grep -q app/ "$FACTORY_CHANGED" && echo mail\'') + module("web") + module("mail"))
        b = self.run_job(self.batch(ticket("T1", ["put app/src/a.txt 好", "selftest"])))
        self.assertEqual((b["state"], self.lines("runs")), ("delivered", ["run", "mail"]))

    def test_sync_before_gate(self):
        """改到的模块配了整理命令（sync）的，过门禁前先跑：它写出的锁文件、格式化结果在模块目录里或 sync_files 里的，算工单份内的、一起提交；
        写到别处的照常按白名单拦。"""
        self.configure(TOML + 'sync = \'echo 锁 > ../app.lock; echo 格式化 > src/fmt.txt\'\nsync_files = ["app.lock"]\n')
        b = self.run_job(self.batch(ticket("T1", ["put app/src/a.txt 好", "selftest"])))
        self.assertEqual(b["state"], "delivered")
        self.assertEqual(sorted(git(self.repo, "show", "--name-only", "--format=", "main").split()), ["app.lock", "app/src/a.txt", "app/src/fmt.txt"])
        self.configure(TOML + 'sync = "echo 别处 > ../other.txt"\n')
        engine_git.hide_state(self.repo)
        (self.repo / "app/src/b.txt").write_text("好\n")
        ok, files, made, _ = gate.sync(self.repo, self.repo, {"app/src/b.txt"})
        self.assertEqual((ok, made), (True, []))
        self.assertFalse(gate.check(self.repo, self.repo, files, allowed=["app/"] + made)[0])

    def test_together_one_call(self):
        """配了一次跑几个模块的命令（together）：连着的同一步合成一次调用，各模块分别记通过；
        没过时命令用 FACTORY-FAILED 说是哪个，那个算没过；说不清的逐个重跑。"""
        (self.repo / "lib").mkdir()
        (self.repo / "lib/a.txt").write_text("库\n")
        self.configure(TOML.replace('push = true', 'push = true\n[together]\nbuild = \'echo "$FACTORY_MODULES" >> "$BOX/many"; '
                                    'test ! -e "$BOX/bad" || { echo "FACTORY-FAILED $(cat "$BOX/bad")"; exit 1; }\'\n')
                       + 'build = \'echo app >> "$BOX/builds"\'\ndeps = ["lib"]\n\n[modules.lib]\npath = "lib"\nbuild = \'echo lib >> "$BOX/builds"\'\ntest = "true"\n')
        engine_git.hide_state(self.repo)
        (self.repo / "lib/a.txt").write_text("库改了\n")
        self.assertTrue(gate.check(self.repo, self.repo, {"lib/a.txt"})[0])
        self.assertEqual((self.lines("many"), self.lines("builds")), (["lib app"], []))
        self.assertTrue(gate.check(self.repo, self.repo, {"lib/a.txt"})[0])           # 内容没变：都跳过
        self.assertEqual(self.lines("many"), ["lib app"])
        (self.repo / "lib/a.txt").write_text("又改了\n")
        (self.box / "bad").write_text("lib")
        ok, text = gate.check(self.repo, self.repo, {"lib/a.txt"})
        self.assertEqual((ok, "[lib 构建] 没过" in text, self.lines("builds")), (False, True, []))
        (self.box / "bad").write_text("说不清")      # 说不出是哪个：逐个跑
        self.assertTrue(gate.check(self.repo, self.repo, {"lib/a.txt"})[0])
        self.assertEqual(self.lines("builds"), ["lib", "app"])

    def test_upstream_role(self):
        """只为下游构建的上游拿到 FACTORY_ROLE=upstream（项目可以跳过检查插件）；之后要验它自己时，这份产物不算数，重新构建。
        prebuild = false 的不先构建上游。"""
        (self.repo / "lib").mkdir()
        (self.repo / "lib/a.txt").write_text("库\n")
        lib = '\n[modules.lib]\npath = "lib"\nbuild = \'echo "lib $FACTORY_ROLE" >> "$BOX/builds"\'\ntest = "true"\n'
        self.configure(TOML + 'deps = ["lib"]\n' + lib)
        engine_git.hide_state(self.repo)
        (self.repo / "app/src/a.txt").write_text("好\n")
        self.assertTrue(gate.check(self.repo, self.repo, {"app/src/a.txt"})[0])
        self.assertTrue(gate.check(self.repo, self.repo, {"lib/a.txt"})[0])
        self.assertEqual(self.lines("builds"), ["lib upstream", "lib verify"])
        self.configure(TOML.replace('push = true', 'push = true\nprebuild = false') + 'deps = ["lib"]\n' + lib)
        engine_git.hide_state(self.repo)
        (self.repo / "app/src/a.txt").write_text("又改了\n")
        self.assertTrue(gate.check(self.repo, self.repo, {"app/src/a.txt"})[0])
        self.assertEqual(self.lines("builds"), ["lib upstream", "lib verify"])

    def test_project_env_and_setup(self):
        """项目配的 env 和 setup 每条项目命令都带上（后台服务拿不到终端里激活的环境）；模块目录写错的报出来。"""
        self.configure(TOML.replace('push = true', 'push = true\nsetup = "export FROM_SETUP=有"\nremote = "upstream"\n[env]\nFROM_ENV = "也有"')
                       .replace('test = \'echo run', 'test = \'echo "$FROM_SETUP $FROM_ENV" >> "$BOX/env"; echo run'))
        self.assertEqual(config.committed(self.repo)["remote"], "upstream")
        self.assertTrue(build.run(self.repo, self.repo, config.load(self.repo), "app", "test")[0])
        self.assertEqual(self.lines("env"), ["有 也有"])
        (self.repo / "factory.toml").write_text(TOML + '\n[modules.web]\npath = "web"\ntest = "x"\n')
        with self.assertRaisesRegex(ValueError, "web（web）"):
            config.load(self.repo)

    def test_requirement_adds_module(self):
        """需求要新建模块：用户确认需求时同意，工单把目录建出来以后，引擎在交付前把它写进 factory.toml、单独提交，整批门禁照新配置验它。"""
        store.save(self.repo, "requirements", "R-001", {"id": "R-001", "state": "running",
                                                        "new_modules": '[modules.web]\npath = "web"\ntest = \'echo web >> "$BOX/runs"\'\n'})
        store.save(self.repo, "batches", "B1", {"id": "B1", "state": "ready", "requirement": "R-001",
                                                "tickets": [{**ticket("T1", ["put web/a.txt 页", "selftest"]), "allowed_paths": ["web/"]}]})
        b = self.run_job(job.new(self.repo, "batch", "B1"))
        self.assertEqual(b["state"], "delivered")
        self.assertIn("[modules.web]", git(self.repo, "show", "main:factory.toml"))
        self.assertIn("web", self.lines("runs"))
        self.assertIn("新加模块 web", git(self.repo, "log", "--format=%s", "main"))
        fake = SimpleNamespace(project=self.repo, cfg=config.committed(self.repo))
        self.assertEqual([bool(requirement._new_modules(fake, t)) for t in
                          ('[modules.api]\npath = "api"\ntest = "x"\ndeps = ["app"]\n', '[modules.app]\npath = "x"\n', 'push = false\n',
                           '[modules.api]\npath = "api"\ntest = "x"\ndeps = ["nope"]\n')], [False, True, True, True])

    def test_discover_compare(self):
        """构建工具说的模块和依赖跟 factory.toml 对不上的报出来：多了、少了、依赖不同；名字可以不同，按目录对。"""
        cfg = config.parse('main = "main"\n[modules.app]\npath = "app"\ntest = "x"\ndeps = ["lib"]\n[modules.lib]\npath = "lib"\ntest = "x"\n')
        same = {"a": {"path": "app", "deps": ["l"]}, "l": {"path": "lib/", "deps": []}}
        self.assertEqual(config.compare(cfg, same), [])
        self.assertEqual(config.compare(cfg, {"a": {"path": "app", "deps": []}, "l": {"path": "lib"}, "w": {"path": "web"}}),
                         ["构建工具有模块 w（web），factory.toml 里没有", "模块 app 的依赖：factory.toml 写的是 ['lib']，构建工具说的是 []"])

    def test_review_after_gate_fix_only_delta(self):
        """评审通过后整批门禁没过、架构修过：复审只看修的那部分。"""
        rv = {"passed_head": "abc", "round": 1, "head": "abc"}
        with mock.patch.object(review, "_verdict", return_value=({"blocking": []}, "s", "")) as v:
            review._review(SimpleNamespace(wt=self.repo, cfg=config.committed(self.repo), beat=lambda *a, **k: None,
                                           project=self.repo), {"id": "B1", "tickets": []}, rv)
        self.assertIn("git diff abc..HEAD", v.call_args[0][1])

    def test_module_files(self):
        """模块的文件：嵌套的子模块的不算；factory/ 不算；整个仓库一个模块时根目录的说明和许可证不算，模块里的文本、图片照算。"""
        cfg = config.parse('main = "main"\n[modules.p]\npath = "p"\ntest = "x"\n[modules.c]\npath = "p/c"\ntest = "x"\n')
        self.assertEqual(build._groups({"p/a.java": 1, "p/c/b.java": 1, "factory/d.md": 1}, cfg)[0]["p"], ["p/a.java"])
        cfg = config.parse('main = "main"\n[modules.all]\npath = "."\ntest = "x"\n')
        self.assertEqual(build._groups({"README.md": 1, "LICENSE": 1, "src/a.py": 1, "src/data.txt": 1, "factory/d.md": 1}, cfg)[0]["all"],
                         ["src/a.py", "src/data.txt"])

    def test_missing_command_vs_code(self):
        """退出码 126、127：命令本身找不到才算环境坏了；找得到、是它里面调错了的，交给开发改。"""
        env = dict(os.environ)
        self.assertTrue(build._missing("no-such-tool-xyz test", self.repo, env))
        self.assertTrue(build._missing("./run.sh", self.repo, env))
        self.assertFalse(build._missing("bash -c 'no-such-tool-xyz'", self.repo, env))
        self.assertFalse(build._missing("FOO=1 true", self.repo, env))

    def test_broken_environment_stops_everything(self):
        """测试命令报告环境坏了：不让开发改代码、不交给架构，全部停下等用户；修好后接着做，改到一半的还在。"""
        self.configure('main = "main"\n\n[modules.app]\npath = "app"\ntest = \'test ! -e "$BOX/broken" || exit 75\'\n')
        (self.box / "broken").touch()
        b = self.run_job(self.batch(ticket("T1", ["put app/src/a.txt 好", "selftest"])))
        q = store.load(self.repo, "questions", b["question"])
        self.assertEqual((b["state"], q["scope"], self.lines("calls")), ("held", "global", ["T1 new"]))
        (self.box / "broken").unlink()
        questions.answer(self.repo, q["id"], 0)
        b = self.run_job(job.new(self.repo, "batch", "B1"))
        self.assertEqual((b["state"], self.lines("calls")), ("delivered", ["T1 new", "T1 new leftover decided", "review new decided"]))

    def test_architect_adds_missed_path(self):
        """拆工单时漏了路径：开发改不了，架构接手时补进白名单，不用问用户。需求、契约、项目配置补不进去。"""
        b = self.run_job(self.batch(ticket("T1", ["put app/src/a.txt 好", "put registry/list.txt 登记"]),
                                    architect_script=[["say " + json.dumps({"allow": ["registry/", "factory.toml"]})]]))
        self.assertEqual((b["state"], self.lines("calls")), ("delivered", ["T1 new", "T1 resume", "architect new", "review new"]))
        self.assertEqual(b["tickets"][0]["allowed_paths"], ["app/", "registry/"])
        self.assertTrue((self.repo / "registry/list.txt").is_file())

    def test_no_push_by_default(self):
        """项目没打开推送：只合入本地的主分支，远程不动。"""
        self.configure(TOML.replace("push = true\n", ""))
        before = git(self.remote, "rev-parse", "main")
        b = self.run_job(self.batch(ticket("T1", ["put app/src/a.txt 好", "selftest"])))
        self.assertEqual((b["state"], b["note"], git(self.remote, "rev-parse", "main")), ("delivered", "", before))
        self.assertEqual(git(self.repo, "log", "--format=%s", "-1", "main").strip(), "T1: 工单 T1")

    def test_after_merge(self):
        """合入后命令在主目录里跑，拿得到批次号；没成只告诉用户，不撤回合入。"""
        self.configure(TOML.replace("main = \"main\"\n", 'main = "main"\nafter_merge = \'git log -1 --format=%s >> "$BOX/merged"; echo "$FACTORY_BATCH $FACTORY_MODULES" >> "$BOX/merged"; cat "$FACTORY_CHANGED" >> "$BOX/merged"\'\n'))
        b = self.run_job(self.batch(ticket("T1", ["put app/src/a.txt 好", "selftest"])))
        self.assertEqual((b["state"], b["note"], self.lines("merged")), ("delivered", "", ["T1: 工单 T1", "B1 app", "app/src/a.txt"]))
        self.configure(TOML.replace("main = \"main\"\n", 'main = "main"\nafter_merge = "echo 装不上; exit 1"\n'))
        b = self.run_job(self.batch(ticket("T2", ["put app/src/b.txt 好", "selftest"])))
        self.assertEqual(b["state"], "delivered")
        self.assertIn("合入后命令没成", b["note"])
        self.assertIn("装不上", b["note"])

    def test_only_affected_downstream(self):
        """整批门禁：依赖本批改动的模块一律构建；提到了本批改过的已有文件的才跑测试。"""
        for name, text in (("web", "页面用到 list 这个文件\n"), ("mail", "和它没关系\n")):
            (self.repo / name).mkdir()
            (self.repo / name / "a.txt").write_text(text)
        module = lambda n: f'\n[modules.{n}]\npath = "{n}"\ndeps = ["app"]\nbuild = \'echo {n} >> "$BOX/builds"\'\ntest = \'echo {n} >> "$BOX/runs"\'\n'
        self.configure(TOML + module("web") + module("mail"))
        b = self.run_job(self.batch(ticket("T1", ["append app/src/list.txt 改了", "put app/src/new.txt 新加的", "selftest"])))
        self.assertEqual((b["state"], self.lines("builds"), self.lines("runs")), ("delivered", ["mail", "web"], ["run", "web"]))

    def test_whole_reports_every_failure(self):
        """整批门禁一轮把错报全：测试没过的接着验别的模块，构建没过的只跳过依赖它的；工单的遇到没过的就停。"""
        for name in ("lib", "mid"):
            (self.repo / name).mkdir()
            (self.repo / name / "a.txt").write_text("有\n")
        self.configure(TOML + '\n[modules.lib]\npath = "lib"\nbuild = "echo 库没编过; exit 1"\ntest = "true"\n'
                       '\n[modules.mid]\npath = "mid"\ndeps = ["lib"]\nbuild = "true"\ntest = "true"\n')
        (self.repo / "app/src/a.txt").write_text("坏\n")
        files = {"app/src/a.txt", "lib/a.txt", "mid/a.txt"}
        ok, text = gate.check(self.repo, self.repo, files, whole=True)
        self.assertFalse(ok)
        self.assertIn("[app 测试] 没过", text)
        self.assertIn("库没编过", text)
        self.assertIn("[mid 构建] lib 没构建出来，没跑", text)
        ok, text = gate.check(self.repo, self.repo, files, allowed=["app/", "lib/", "mid/"])
        self.assertNotIn("库没编过", text)

    def test_whole_gate_fixed_in_rounds(self):
        """整批门禁没过（下游模块的测试）：架构修，每次的错不一样就接着修（最多 3 次），修好就交付，不一次没过就找用户。"""
        (self.repo / "web").mkdir()
        (self.repo / "web/page.txt").write_text("用到 list\n")
        self.configure('main = "main"\npush = true\n\n[modules.app]\npath = "app"\ntest = "true"\n'
                       '\n[modules.web]\npath = "web"\ndeps = ["app"]\ntest = \'cat ../app/src/list.txt; ! grep -rq 坏 ../app/src\'\n')
        b = self.run_job(self.batch(ticket("T1", ["put app/src/list.txt 坏一", "selftest"]),
                                    architect_script=[["put app/src/list.txt 坏二"], ["put app/src/list.txt 好"]]))
        self.assertEqual((b["state"], b["gate_fixes"]["count"]), ("delivered", 2))
        self.assertEqual(git(self.remote, "show", "main:app/src/list.txt"), "好\n")

    def test_whole_gate_same_error_goes_up(self):
        """整批门禁修完还是同一个错：不等次数用完，停下问用户。"""
        (self.repo / "web").mkdir()
        (self.repo / "web/page.txt").write_text("用到 list\n")
        self.configure('main = "main"\npush = true\n\n[modules.app]\npath = "app"\ntest = "true"\n'
                       '\n[modules.web]\npath = "web"\ndeps = ["app"]\ntest = \'cat ../app/src/list.txt; ! grep -rq 坏 ../app/src\'\n')
        b = self.run_job(self.batch(ticket("T1", ["put app/src/list.txt 坏", "selftest"]), architect_script=[["put app/src/b.txt 别的"]]))
        self.assertEqual((b["state"], b["gate_fixes"]["count"]), ("held", 1))
        self.assertIn("同一个错连续出现", b["note"])

    def test_command_that_dirties_module(self):
        """测试命令往模块里写了 git 不忽略的文件：同样的代码下次还得重跑，报表里提示。"""
        self.configure(TOML.replace("test = '", "test = 'date > out.txt; "))
        gate.check(self.repo, self.repo, {"app/src/list.txt"})
        self.assertIn("命令跑完模块内容变了", records.report(self.repo))
        self.assertIn("  app test 1 次", records.report(self.repo))

    def test_fixed_after_rebase(self):
        """整批门禁过了，变基后和主分支新进来的改动对不上：架构当场修好就交付，不退回评审、不重排整批。"""
        self.configure('main = "main"\npush = true\n\n[modules.app]\npath = "app"\n'
                       'test = \'echo run >> "$BOX/runs"; ! { test -e src/mine.txt && test -e src/theirs.txt && ! test -e src/glue.txt; }\'\n')
        git(self.other, "pull", "-q")
        b = self.run_job(self.batch(ticket("T1", ["put app/src/mine.txt 我的", "selftest", "remote app/src/theirs.txt 别人的"]),
                                    architect_script=[["put app/src/glue.txt 接上"]]))
        self.assertEqual((b["state"], b["rebase_fixes"]["count"]), ("delivered", 1))
        self.assertEqual(self.lines("calls"), ["T1 new", "review new", "architect new"])
        self.assertEqual(git(self.remote, "show", "main:app/src/glue.txt"), "接上\n")

    def test_rebase_fix_limited(self):
        """变基后架构当场修不好的，停下问用户，本批不合进主分支。"""
        self.configure('main = "main"\npush = true\n\n[modules.app]\npath = "app"\n'
                       'test = \'! { test -e src/mine.txt && test -e src/theirs.txt; }\'\n')
        git(self.other, "pull", "-q")
        b = self.run_job(self.batch(ticket("T1", ["put app/src/mine.txt 我的", "selftest", "remote app/src/theirs.txt 别人的"]),
                                    architect_script=[["put app/src/other.txt 没用"]]))
        self.assertEqual(b["state"], "held")
        self.assertNotIn("mine.txt", git(self.remote, "ls-tree", "-r", "--name-only", "main"))

    def test_protected_needs_grant(self):
        """受保护的路径：需求确认时没授权的，工单白名单里不许有；设计时问了、用户同意的才放开，这类问题不自动按推荐定。"""
        self.configure(TOML.replace("push = true\n", 'push = true\nprotected = ["docs/api/"]\n'))
        rid, cfg = self.requirement("designing", **self.CONFIRMED), config.load(self.repo)
        locked = lambda paths: gate.unauthorized(paths, cfg, store.load(self.repo, "requirements", rid))
        self.assertEqual(locked(["app/", "docs/api/a.md", "docs/", "docs/other.md"]), ["docs/api/a.md", "docs/"])
        key = job.new(self.repo, "design", rid)
        design_job = job.Job(self.repo, key)
        design_job.cfg = cfg
        self.assertIn("受保护的路径", "".join(design._ticket_flaws(design_job, {**self.TICKET, "allowed_paths": ["docs/api/"]}, "工单", rid)))
        qid = questions.ask(self.repo, {
            "title": "要改接口文档", "detail": "新字段要写进去", "options": [{"label": "同意", "effect": "改文档", "change": True, "grant": ["docs/api/a.md"]}],
            "recommend": 0, "basis": "项目已有文档", "reason": "文档要和接口一致", "cost": "无", "reversible": True, "costs_money": False}, requirement=rid)
        store.write_json(self.repo / ".factory/settings.json", {"auto_recommend": True})
        self.assertEqual(questions.auto(self.repo), [])
        questions.answer(self.repo, qid, 0)
        self.assertEqual(locked(["docs/api/a.md", "docs/api/b.md"]), ["docs/api/b.md"])

    def test_quick_for_tickets(self):
        """模块配了快测：工单和整批都用快测（改了什么测什么），整套测试由每日检查兜底。快测读得到这次改了哪些文件；上次没过的，下一次读得到那次的输出。"""
        (self.box / "quick.sh").write_text('echo quick >> "$BOX/quick"; cat "$FACTORY_CHANGED" >> "$BOX/changed"\n'
                                           'test -z "$FACTORY_LAST_FAILURE" || grep -c 坏 "$FACTORY_LAST_FAILURE" >> "$BOX/again"\n! grep -r 坏 src\n')
        self.configure(TOML + 'quick = \'bash "$BOX/quick.sh"\'\n')
        b = self.run_job(self.batch(ticket("T1", ["put app/src/a.txt 坏"], ["put app/src/a.txt 好", "selftest"])))
        self.assertEqual((b["state"], self.lines("quick"), self.lines("runs")), ("delivered", ["quick", "quick"], []))
        self.assertEqual((set(self.lines("changed")), self.lines("again")), ({"app/src/a.txt"}, ["1"]))

    def test_build_lanes(self):
        """整批的构建留一条通道不用，工单的不用排在它后面；内存吃紧时一次只跑一个构建。"""
        lane = lambda i: store.HOME / "channels" / f"build-{i}.lock"
        entered = []

        def enter(tag: str, heavy: bool) -> threading.Thread:
            def body() -> None:
                with channels.build(self.repo, heavy=heavy):
                    entered.append(tag)
            t = threading.Thread(target=body, daemon=True)
            t.start()
            return t

        free, resources.free_percent = resources.free_percent, lambda: 50
        self.addCleanup(lambda: setattr(resources, "free_percent", free))
        lane(0).parent.mkdir(parents=True)
        first = open(lane(0), "a")
        fcntl.flock(first, fcntl.LOCK_EX)                   # 一个构建在跑
        heavy = enter("整批", True)
        enter("工单", False).join(5)
        self.assertEqual(entered, ["工单"])                 # 工单的用第二条通道；整批的只能等第一条
        resources.free_percent = lambda: 5
        tight = enter("内存紧", False)
        time.sleep(3 * channels.POLL)                       # 要证明的是“没进去”，只能等几轮看它不进
        self.assertEqual(entered, ["工单"])                 # 第二条通道空着，但内存吃紧、别的构建还在跑：等
        first.close()
        heavy.join(5)
        tight.join(5)
        self.assertEqual(sorted(entered), ["内存紧", "工单", "整批"])

    def test_build_queue_first_come(self):
        """构建通道先来先跑：整批的先排上，通道一空就归它，后来的工单不抢；整批用不了的那条通道工单照用。"""
        lane = lambda i: store.HOME / "channels" / f"build-{i}.lock"
        free, resources.free_percent = resources.free_percent, lambda: 50
        self.addCleanup(lambda: setattr(resources, "free_percent", free))
        lane(0).parent.mkdir(parents=True)
        busy = [open(lane(i), "a") for i in range(2)]
        for f in busy:
            fcntl.flock(f, fcntl.LOCK_EX)                   # 两条通道都有构建在跑
        entered, done = [], threading.Event()

        def enter(tag: str, heavy: bool) -> threading.Thread:
            def body() -> None:
                with channels.build(self.repo, heavy=heavy):
                    entered.append(tag)
                    done.wait(10)
            t = threading.Thread(target=body, daemon=True)
            t.start()
            return t

        queue = store.HOME / "channels/queue/build"
        enter("整批", True)
        until(lambda: len(list(queue.glob("*.json"))) == 1)  # 排上了再放下一个：先来后到要分得清
        enter("工单", False)
        until(lambda: len(list(queue.glob("*.json"))) == 2)
        busy[0].close()                                     # 整批能用的那条空了：归先排上的整批
        until(lambda: entered)
        self.assertEqual(entered, ["整批"])
        busy[1].close()                                     # 另一条空了：工单用它，不用等整批做完
        until(lambda: len(entered) == 2)
        self.assertEqual(entered, ["整批", "工单"])
        done.set()

    def test_lint_first_and_all_at_once(self):
        """静态检查先跑、不排构建通道，要验的模块一次查完报全；没过就不构建也不测。"""
        (self.repo / "lib").mkdir()
        (self.repo / "lib/a.txt").write_text("有\n")
        self.configure(TOML + 'lint = "echo app 行太长; exit 1"\nbuild = \'echo app >> "$BOX/builds"\'\n'
                       '\n[modules.lib]\npath = "lib"\nlint = "echo lib 缩进不对; exit 1"\ntest = "true"\n')
        ok, text = gate.check(self.repo, self.repo, {"app/src/list.txt", "lib/a.txt"}, allowed=["app/", "lib/"])
        self.assertFalse(ok)
        self.assertIn("app 行太长", text)
        self.assertIn("lib 缩进不对", text)
        self.assertEqual((self.lines("builds"), self.lines("runs")), ([], []))

    def test_build_gets_fingerprint(self):
        """构建命令拿得到模块内容的指纹：内容一样就一样，别的工作间构建过的可以按它取回产物。"""
        self.configure(TOML + 'build = \'echo "$FACTORY_FINGERPRINT" >> "$BOX/builds"\'\n')
        build.run(self.repo, self.repo, config.load(self.repo), "app", "build")
        (self.repo / "app/src/list.txt").write_text("改了\n")
        build.run(self.repo, self.repo, config.load(self.repo), "app", "build")
        first, second = self.lines("builds")
        self.assertEqual((len(first), first != second), (32, True))

    def test_daily_check(self):
        """每日检查：主分支变过，一天验一次全部模块；没过的替用户提一条需求去修，等用户确认。头一回只记下现在的样子。"""
        self.assertEqual((scheduler.tick(self.repo, 0), self.lines("runs")), ([], []))
        daily = self.repo / ".factory/daily.json"
        store.write_json(daily, {**store.read_json(daily), "date": "2000-01-01"})
        self.assertEqual(scheduler.tick(self.repo, 0), [])                              # 主分支没变过：不验
        (self.repo / "app/src/b.txt").write_text("坏\n")
        git(self.repo, "add", "-A")
        git(self.repo, "commit", "-qm", "有人直接改坏了主分支")
        store.write_json(daily, {**store.read_json(daily), "date": "2000-01-01"})
        key, = scheduler.tick(self.repo, 0)                                             # 不占名额：没有空线也派
        self.drive(lambda: self.state("jobs", key) == "done", "每日检查做完")
        r, = store.every(self.repo, "requirements")
        self.assertIn("每日检查没过", r["text"])
        self.assertIn("没有交付过改到它或它上游的批次", r["text"])
        self.assertEqual([x["module"] for x in records.rows(self.repo) if x["step"] == "backstop_miss"], ["app"])
        self.assertEqual((store.read_json(daily)["ok"], self.lines("runs"), git(self.repo, "status", "--porcelain")), (False, ["run", "run"], ""))     # 没过的原样重跑一次（不稳定的过得去）

    def test_uses_other_project(self):
        """用别的项目装出的构件（[[uses]]）：那边合入后命令装出新构件，这边以前的通过作废、补一次每日检查，只验用它的模块；
        这边的需求可以依赖那边的需求，那边交付了才设计。"""
        producer = self.box / "producer"
        (producer / ".factory").mkdir(parents=True)
        (self.repo / "web").mkdir()
        (self.repo / "web/a.txt").write_text("页\n")
        self.configure(TOML.replace('push = true', 'push = true\n[[uses]]\nproject = "../producer"\nmodules = ["app"]')
                       + '\n[modules.web]\npath = "web"\ntest = \'echo web >> "$BOX/runs"\'\n')
        cfg = config.load(self.repo)
        before = build.fingerprint(self.repo, cfg, "app", "test"), build.fingerprint(self.repo, cfg, "web", "test")
        self.assertEqual(scheduler.tick(self.repo, 0), [])          # 头一回只记下
        daily = self.repo / ".factory/daily.json"
        store.write_json(daily, {**store.read_json(daily), "date": "2000-01-01"})
        self.assertEqual(scheduler.tick(self.repo, 0), [])          # 两边都没变：不验
        (producer / ".factory/published").write_text("B-001 装出\n")
        self.assertEqual((build.fingerprint(self.repo, cfg, "app", "test") != before[0], build.fingerprint(self.repo, cfg, "web", "test")),
                         (True, before[1]))
        store.write_json(daily, {**store.read_json(daily), "date": "2000-01-01"})
        key, = scheduler.tick(self.repo, 0)
        self.drive(lambda: self.state("jobs", key) == "done", "每日检查做完")
        self.assertEqual((store.read_json(daily)["ok"], self.lines("runs")), (True, ["run"]))
        store.write_json(producer / ".factory/requirements/R-001.json", {"id": "R-001", "state": "running"})
        self.assertFalse(scheduler._elsewhere(self.repo, "producer:R-001"))
        store.write_json(producer / ".factory/requirements/R-001.json", {"id": "R-001", "state": "delivered"})
        self.assertTrue(scheduler._elsewhere(self.repo, "producer:R-001"))

    def test_artifact_locks_per_producer(self):
        """换构件的独占锁按产出项目分开：别的项目在换构件，不用它的项目照常构建；用它的（自己、[[uses]] 写了它的）要等。"""
        other = self.box / "other-project"
        other.mkdir()
        lock, gate = channels._artifacts(other)
        held = channels._grab(lock)
        for f in channels._share(self.repo):
            f.close()
        self.configure(TOML.replace('push = true', 'push = true\n[[uses]]\nproject = "../other-project"'))
        self.assertIsNone(channels._share(self.repo))
        held.close()
        with channels.number() as a, channels.number() as b:
            self.assertEqual((a, b), (channels.BUILD_LANES + 1, channels.BUILD_LANES + 2))

    def test_daily_yields_in_queue(self):
        """排构建通道时，交付路径上的排在每日检查前面：每日检查先来的，后来的工单也不用等它。"""
        queue = store.HOME / "channels" / "queue" / "test"
        queue.mkdir(parents=True, exist_ok=True)
        now, pid = time.time(), os.getpid()
        daily, ticket = queue / f"2{now:017.6f}-{pid}.json", queue / f"1{now + 5:017.6f}-{pid}.json"
        store.write_json(daily, ["build-0.lock"])
        store.write_json(ticket, ["build-1.lock"])
        self.assertEqual((channels._ahead(queue, ticket), channels._ahead(queue, daily)), (set(), {"build-1.lock"}))

    def test_daily_check_scope(self):
        """每日检查只验上次通过以后改到的模块和它的下游，不把没改过的也跑一遍；改到根文件又说不清范围的，停下问，答了按答案验。"""
        (self.repo / "lib").mkdir()
        (self.repo / "lib/a.txt").write_text("库\n")
        (self.repo / "web").mkdir()
        (self.repo / "web/a.txt").write_text("页\n")
        self.configure(TOML + 'deps = ["lib"]\n\n[modules.lib]\npath = "lib"\ntest = \'echo lib >> "$BOX/runs"\'\n'
                       '\n[modules.web]\npath = "web"\ntest = \'echo web >> "$BOX/runs"\'\n')
        scheduler.tick(self.repo, 0)                                                    # 头一回只记下现在的样子
        daily = self.repo / ".factory/daily.json"

        def check(message: str, path: str) -> None:
            (self.repo / path).write_text(message + "\n")
            git(self.repo, "add", "-A")
            git(self.repo, "commit", "-qm", message)
            store.write_json(daily, {**store.read_json(daily), "date": "2000-01-01"})
            key, = scheduler.tick(self.repo, 0)
            self.drive(lambda: self.state("jobs", key) in ("done", "failed"), "每日检查做完")
        check("改库", "lib/b.txt")
        self.assertEqual(sorted(self.lines("runs")), ["lib", "run"])                    # 库和依赖它的 app；web 没改，不验
        check("改根文件", "pom.xml")
        q, = questions.waiting(self.repo)
        self.assertTrue(q["daily"])
        self.assertEqual(scheduler.tick(self.repo, 0), [])                              # 等用户定范围时不再派
        questions.answer(self.repo, q["id"], 1)                                         # 只验改到的：这回没有改到模块的
        key, = scheduler.tick(self.repo, 0)
        self.drive(lambda: self.state("jobs", key) == "done", "每日检查做完")
        self.assertEqual((sorted(self.lines("runs")), store.read_json(daily)["ok"]), (["lib", "run"], True))

    def test_notify_once(self):
        """配了通知命令：有新的事等用户时运行一次，同一件事不重复说。暂停和通知命令互不覆盖。"""
        cli.main(["notify", 'echo "$FACTORY_MESSAGE"', '>>', '"$BOX/told"'])
        cli.main(["pause"])
        self.assertEqual((job.paused(), bool(job.service()["notify"])), (True, True))
        self.requirement("pending", title="加列表")
        for _ in range(3):
            scheduler.tick(self.repo, 1)
        until(lambda: self.lines("told"))
        time.sleep(0.5)                                     # 要证明的是“不重复说”：再等一会儿看有没有第二条
        self.assertEqual(self.lines("told"), ["repo 有 1 件事等你：", "R-001 需求待确认：加列表"])

    def test_cli_instead_of_page(self):
        """不在电脑前：命令行里看得到等自己处理的事，确认需求（不写回答的按推荐）、回答问题；报表列出慢的、花钱的、常犯的。"""
        cli._projects(lambda known: known | {str(self.repo)})
        real = cli._api
        cli._api = lambda what, body=None: web.view(self.repo) if body is None else web.act(self.repo, what, body)
        self.addCleanup(lambda: setattr(cli, "_api", real))
        rid = self.requirement("pending", **{**self.FOUND, "unclear": [self.POINT]})
        store.write_text(self.repo / ".factory/scenarios/R-001.md", "- 打开能看到列表\n")
        store.save(self.repo, "batches", "B1", {"id": "B1", "state": "held", "tickets": []})
        qid = questions.ask(self.repo, {"title": "接口返回什么", "detail": "契约没写", "options": [{"label": "返回列表", "effect": "前端不用改", "change": False}],
                                        "recommend": 0, "basis": "业内通行做法", "reason": "通行做法", "cost": "无", "reversible": True, "costs_money": False}, batch="B1")
        text = cli.todo()
        for part in ("R-001 需求待确认：加列表", "有歧义 1：排序——按什么排", "推荐：按时间", "打开能看到列表", f"{qid} B1：接口返回什么", "0. 返回列表：前端不用改  ← 推荐"):
            self.assertIn(part, text)
        self.assertEqual((cli.main(["confirm", rid]), cli.main(["answer", qid, "0", "照", "这个"])), (0, 0))
        r, q = store.load(self.repo, "requirements", rid), store.load(self.repo, "questions", qid)
        self.assertEqual((r["state"], r["unclear"][0]["answer"], q["state"], q["note"], cli.todo()), ("confirmed", "按时间", "answered", "照 这个", "没有等你处理的事"))
        self.assertEqual(cli.main(["answer", qid, "0"]), 1)                             # 答过的不能再答
        records.add(self.repo, step="test", module="app", ok=True, skipped=False, seconds=120, wait_seconds=60)
        records.add(self.repo, step="ticket", ok=True, cost=1.5, seconds=60, attempt=1)
        records.add(self.repo, step="finding", violates="CLAUDE.md 不写空方法")
        store.change(self.repo, "batches", "B1", {"review": {"blocking": [], "suggestions": ["两处写法可以合成一处"]}})
        self.assertEqual(records.progress(self.repo, 1)["batches"][0]["suggestions"], ["两处写法可以合成一处"])
        report = records.report(self.repo)
        for part in ("app test 1 0 0 2.0 分 2.0 分 1.0 分", "ticket 1.50", "1 CLAUDE.md 不写空方法", "B1 两处写法可以合成一处"):
            self.assertIn(part, report)

    def test_weekly_budget(self):
        """这一周的花费到了上限：不派新活，在跑的做完手上这一步停下，页面顶部写明什么时候重置；上一周花的不算。"""
        cli._projects(lambda known: known | {str(self.repo)})
        self.batch(ticket("T1"))
        week = lambda days: time.strftime("%Y-%m-%d %H:%M", time.localtime(time.time() - days * 86400))
        store.append(self.repo / ".factory/records.jsonl", {"at": week(9) + ":00", "step": "ticket", "ok": True, "cost": 50})
        self.assertIn("每周最多花折合 10 美元", cli.budget(["10", week(8)]))
        self.assertEqual((records.over_budget(), job.paused()), ("", False))        # 九天前花的在上一周
        records.add(self.repo, step="ticket", ok=True, cost=10)
        self.assertEqual((job.paused(), scheduler.tick(self.repo, 1)), (True, []))
        self.assertIn("重置后自动接着做", scheduler.overview(self.repo)["why"])
        cli.budget(["off"])
        self.assertFalse(job.paused())

    def test_limits_per_module(self):
        """构建和测试的时限按模块各算各的：快的模块不会把慢模块的时限拉短。"""
        for module, seconds in (("fast", 10), ("fast", 10), ("slow", 3000)):
            records.add(self.repo, step="test", module=module, ok=True, skipped=False, seconds=seconds)
        self.assertEqual([records.limit(self.repo, "test", m) for m in ("fast", "slow", "new")], [900, 6000, 1800])

    def test_build_time_not_in_session_limit(self):
        """会话里跑构建的时间不算进会话的时限；构建进程已经没了的不算。"""
        key = self.dead_job("batch", "B1")
        gone = subprocess.Popen(["true"])
        gone.wait()
        store.change(self.repo, "jobs", key, {"building": {"since": time.time() - 5, "pid": os.getpid()}})
        self.assertGreaterEqual(job.Job(self.repo, key).waited(), 5)
        store.change(self.repo, "jobs", key, {"building": {"since": time.time() - 5, "pid": gone.pid}})
        self.assertLess(job.Job(self.repo, key).waited(), 1)

    def test_auto_skips_blind_retry(self):
        """“按推荐定”不替用户答“已处理好，重试”，也不答修不过时提的问题：没有新信息，只会原样再错一遍。"""
        store.save(self.repo, "batches", "B1", {"id": "B1", "state": "held", "tickets": []})
        questions.hold(self.repo, questions.Stuck("修不过"), batch="B1")
        q = {"title": "换个做法", "detail": "门禁一直没过", "options": [{"label": "换", "effect": "重写"}], "recommend": 0,
             "basis": "模型自己的判断", "reason": "原来的走不通", "cost": "一轮", "reversible": True, "costs_money": False, "repair": True}
        questions.hold(self.repo, questions.Stuck("修不过", q), batch="B1")        # 修不过时架构提的：自动答完多半接着撞同类错
        store.write_json(self.repo / ".factory/settings.json", {"auto_recommend": True})
        self.assertEqual(questions.auto(self.repo), [])

    def test_depends_only_on_earlier(self):
        """需求只能依赖比它早提的：写错编号的退回重给。"""
        rid = self.requirement(requirement_script=[self.say({**self.FOUND, "depends": ["R-009"]}), self.say(self.FOUND)])
        self.run_kind("requirement", rid)
        self.assertEqual((self.state("requirements", rid), self.lines("calls")), ("pending", ["requirement new", "requirement resume", "critic new scenarios"]))

    def test_check_limit_then_fix(self):
        """整体检查到了上限问用户；答完回去出修正批次，不是原样再查一遍。"""
        found = {"blocking": [{"file": "a", "problem": "缺一块", "violates": "验收场景第 1 条"}]}
        rid = self.requirement("checking", **self.CONFIRMED, checks=1, base=git(self.repo, "rev-parse", "main").strip(), review_script=[self.say(found)])
        store.write_text(self.repo / ".factory/scenarios/R-001.md", "- 打开能看到列表\n")
        self.run_kind("check", rid)
        self.assertEqual(self.state("requirements", rid), "held")
        questions.answer(self.repo, questions.waiting(self.repo)[0]["id"], 0)
        r = store.load(self.repo, "requirements", rid)
        self.assertEqual((r["state"], r["findings"][0]["problem"], r["checks"]), ("confirmed", "缺一块", 0))

    def test_pause(self):
        """暂停随时生效：不派新活，在跑的做完手上这张工单就停；恢复后接着做。进度和每批的统计能算出来。"""
        self.batch(ticket("T1", ["put app/src/a.txt 好", "hang", "selftest"]), ticket("T2"))
        store.change(self.repo, "jobs", "J-001", {"state": "done"})
        self.drive(lambda: (self.box / "pid").exists(), "开工")
        store.write_json(store.HOME / "service.json", {"paused": True})
        (self.box / "go").touch()
        self.drive(lambda: self.state("batches", "B1") == "ready" and not [j for j in store.every(self.repo, "jobs") if j["state"] == "running"], "停下")
        self.assertEqual(self.lines("calls"), ["T1 new"])
        view = records.progress(self.repo, 1)
        self.assertEqual((view["overall"]["done"], view["overall"]["total"], view["overall"]["left"]), (1, 2, records.expected(self.repo, "ticket")))   # 剩 1 张，按历史用时估
        self.assertEqual((view["overall"]["tickets"], view["overall"]["batches"]), ({"done": 1, "todo": 1}, {"ready": 1}))
        self.assertEqual([(t["id"], t["status"]) for t in view["batches"][0]["tickets"]], [("T1", "done"), ("T2", "todo")])
        self.assertEqual(scheduler.tick(self.repo, 1), [])
        store.write_json(store.HOME / "service.json", {"paused": False})
        self.drive(lambda: self.state("batches", "B1") == "delivered", "恢复后做完")
        stats = records.summary(self.repo)[0]
        self.assertEqual((stats["batch"], stats["tickets"], stats["first_pass"]), ("B1", 2, 2))

    def test_page(self):
        """页面的接口：登记项目、提需求、看两个池和进度、答问题；别的网站发来的请求不收。"""
        import socket
        import urllib.error
        import urllib.request
        with socket.socket() as s:
            s.bind(("127.0.0.1", 0))
            web.PORT = s.getsockname()[1]
        self.assertIn("已登记", cli.add(str(self.repo)))
        server = web.serve()
        self.addCleanup(server.shutdown)

        def call(path: str, body: dict | None = None, origin: str = "") -> tuple[int, dict]:
            req = urllib.request.Request(f"http://127.0.0.1:{web.PORT}{path}", data=json.dumps(body).encode() if body is not None else None,
                                         headers={"Content-Type": "application/json", **({"Origin": origin} if origin else {})})
            try:
                with urllib.request.urlopen(req) as r:
                    return r.status, json.loads(r.read() or b"{}")
            except urllib.error.HTTPError as e:
                return e.code, json.loads(e.read() or b"{}")

        self.assertEqual(call("/api/requirement", {"text": "加一个列表"}, origin="http://evil.example")[0], 403)
        self.assertEqual(call("/api/requirement", {"text": " "})[0], 400)
        self.assertEqual(call("/api/requirement", {"text": "加一个列表"}, origin=f"http://127.0.0.1:{web.PORT}")[0], 200)
        store.change(self.repo, "requirements", "R-001", {**self.FOUND, "unclear": [self.POINT], "state": "pending"})
        store.write_text(self.repo / ".factory/scenarios/R-001.md", "- 打开能看到列表\n")
        qid = questions.hold(self.repo, questions.Stuck("环境坏了", scope="global"))
        state = call("/api/state")[1]
        self.assertEqual((state["projects"], [r["id"] for r in state["pending"]], [q["id"] for q in state["questions"]]), ([str(self.repo)], ["R-001"], [qid]))
        self.assertEqual((state["stopped"]["stopped"], state["stopped"]["answer_first"]), (True, qid))
        self.assertEqual(call("/api/confirm", {"id": "R-001", "answers": []})[0], 400)         # 有歧义的没答
        self.assertEqual(call("/api/confirm", {"id": "R-001", "answers": ["按时间"]})[0], 200)
        self.assertEqual(call("/api/answer", {"id": qid, "choice": 0})[0], 200)
        self.assertEqual(call("/api/answer", {"id": qid, "choice": 0})[0], 400)                # 答过了
        self.assertEqual((self.state("requirements", "R-001"), call("/api/state")[1]["stopped"]["stopped"]), ("confirmed", False))
        self.assertEqual(call("/api/pause", {"on": True})[0], 200)
        self.assertTrue(job.paused())

    def test_lines(self):
        """加线减线：三条都满足加 1，任何一条不满足减 1；每次只变 1，变完观察 5 分钟；上限是核数的一半。"""
        decide = resources.decide
        self.assertEqual(decide(1, 400, 30, 50, 9999, 12), 2)
        self.assertEqual(decide(1, 100, 30, 50, 9999, 12), 1)       # 刚变过，还在观察
        self.assertEqual(decide(6, 400, 30, 50, 9999, 12), 6)       # 到上限
        self.assertEqual(decide(3, 400, 90, 50, 9999, 12), 2)       # 负载高
        self.assertEqual(decide(3, 400, 30, 10, 9999, 12), 2)       # 内存紧
        self.assertEqual(decide(3, 400, 30, 50, 60, 12), 2)         # 刚被限流
        self.assertEqual(decide(1, 400, 90, 10, 60, 12), 1)         # 不低于 1
        self.assertEqual(decide(3, 400, 78, 20, 9999, 12), 3)       # 夹在中间：不加也不减
        self.assertEqual(decide(1, 400, 30, 50, 9999, 12, False), 1)  # 线没占满：不加

    def test_violations(self):
        """改动合规检查：超出白名单、疑似密钥、改已确认的文档。"""
        (self.repo / "factory/design").mkdir(parents=True)
        for path, text in (("other.txt", "x"), ("app/key.txt", "AKIA" + "A" * 16), ("factory/design/c.md", "x")):
            (self.repo / path).write_text(text)
        bad = gate.violations(self.repo, {"other.txt", "app/key.txt", "factory/design/c.md", "app/src/list.txt"}, ["app/"])
        self.assertEqual(len(bad), 3)
        self.assertTrue(any("超出" in b for b in bad) and any("密钥" in b for b in bad) and any("已确认" in b for b in bad))

    def test_config_checked(self):
        """配置写错的读的时候就报出来：拼错的键、依赖成环。"""
        for toml, word in ((TOML + 'qiuck = "x"\n', "不认识的配置项 qiuck"),
                           ('[modules.a]\npath = "a"\ndeps = ["b"]\n[modules.b]\npath = "b"\ndeps = ["a"]\n', "成环")):
            (self.repo / "factory.toml").write_text(toml)
            with self.assertRaises(ValueError) as e:
                config.load(self.repo)
            self.assertIn(word, str(e.exception))

    def test_numbers_and_broken_files(self):
        """删过文件编号也不撞；坏了的状态文件不照空的覆盖，报出来，不悄悄当它不存在。"""
        keys = [store.create(self.repo, "requirements", "R", {"text": str(i)}) for i in range(3)]
        (self.repo / ".factory/requirements/R-003.json").unlink()
        self.assertEqual((keys, store.create(self.repo, "requirements", "R", {"text": "新"})), (["R-001", "R-002", "R-003"], "R-004"))
        bad = self.repo / ".factory/requirements/R-001.json"
        bad.write_text("{坏了")
        with self.assertRaises(ValueError):
            store.change(self.repo, "requirements", "R-001", {"state": "x"})
        self.assertEqual((bad.read_text(), [r["id"] for r in store.every(self.repo, "requirements")]), ("{坏了", ["R-002", "R-004"]))
        self.assertIn("R-001.json", scheduler.ready(self.repo))                     # 读不出来的报出来，这个项目不派新活

    def test_shared_files(self):
        """不属于任何模块的非文档文件（根构建配置）默认算影响全部模块：进每个模块的指纹；整批门禁说不清影响哪些时停下问用户，
        不自己跑全量，问题不自动按推荐定；用户同意了才验全部。文档改了不触发。"""
        (self.repo / "pom.xml").write_text("<project/>\n")
        (self.repo / "README.md").write_text("说明\n")
        (self.repo / "lib").mkdir()
        (self.repo / "lib/a.txt").write_text("有\n")
        self.configure(TOML + '\n[modules.lib]\npath = "lib"\ntest = \'echo lib >> "$BOX/runs"\'\n')
        cfg = config.load(self.repo)
        first = build.fingerprint(self.repo, cfg, "app", "test")
        (self.repo / "README.md").write_text("改了说明\n")
        self.assertEqual(build.fingerprint(self.repo, cfg, "app", "test"), first)
        self.assertEqual(gate.check(self.repo, self.repo, {"README.md"}, allowed=["README.md"]), (True, "没有改到需要构建或测试的模块"))
        (self.repo / "pom.xml").write_text("<project>改了</project>\n")
        self.assertNotEqual(build.fingerprint(self.repo, cfg, "app", "test"), first)
        self.assertEqual(gate.check(self.repo, self.repo, {"pom.xml"}, allowed=["pom.xml"]), (True, "没有改到需要构建或测试的模块"))     # 工单不铺开
        with self.assertRaises(questions.Stuck) as e:
            gate.check(self.repo, self.repo, {"pom.xml"}, whole=True)
        self.assertTrue(any("wide" in o for o in e.exception.draft["options"]) and not questions.flaws(e.exception.draft))
        store.save(self.repo, "batches", "B1", {"id": "B1", "state": "held", "tickets": []})
        store.write_json(store.state(self.repo) / "settings.json", {"auto_recommend": True})
        qid = questions.hold(self.repo, e.exception, batch="B1")
        self.assertEqual(questions.auto(self.repo), [])                          # 要不要跑全量不替用户定
        questions.answer(self.repo, qid, 0)
        wide = [d["wide"] for d in store.load(self.repo, "batches", "B1")["decisions"]]
        self.assertEqual(gate.check(self.repo, self.repo, {"pom.xml"}, whole=True, wide=wide[-1])[0], True)
        self.assertEqual(sorted(self.lines("runs")), ["lib", "run"])
        self.configure('scope = "echo app"\n' + TOML + '\n[modules.lib]\npath = "lib"\ntest = \'echo lib >> "$BOX/runs"\'\n')
        (self.box / "runs").unlink()
        (self.repo / "pom.xml").write_text("<project>又改了</project>\n")
        self.assertEqual(gate.check(self.repo, self.repo, {"pom.xml"}, whole=True)[0], True)    # 范围命令说只影响 app：不问
        self.assertEqual(self.lines("runs"), ["run"])

    def test_whole_repo_module(self):
        """模块路径写成 "." 就是整个仓库：改哪都归它，指纹跟着变。"""
        self.configure(TOML.replace('path = "app"', 'path = "."'))
        cfg = config.load(self.repo)
        first = build.fingerprint(self.repo, cfg, "app", "test")
        (self.repo / "app/src/list.txt").write_text("改了\n")
        self.assertEqual((config.owner(cfg, "app/src/list.txt"), build.fingerprint(self.repo, cfg, "app", "test") != first), ("app", True))

    def test_renamed_counts_both(self):
        """本批把文件从一个模块挪到另一个：两个模块都要验。"""
        git(self.repo, "checkout", "-qb", "factory/B1")
        (self.repo / "lib").mkdir()
        git(self.repo, "mv", "app/src/list.txt", "lib/list.txt")
        git(self.repo, "commit", "-qm", "挪")
        self.assertEqual(engine_git.batch_files(self.repo, "main"), {"app/src/list.txt", "lib/list.txt"})

    def test_failed_build_forgets_products(self):
        """构建到一半没过：本工作间的产物记录作废，内容改回去也要重新构建，不拿半新半旧的产物接着用。"""
        self.configure(TOML + 'build = \'echo b >> "$BOX/builds"; ! grep -rq 坏 src\'\n')
        cfg = config.load(self.repo)
        build.run(self.repo, self.repo, cfg, "app", "build")
        (self.repo / "app/src/list.txt").write_text("坏\n")
        build.run(self.repo, self.repo, cfg, "app", "build")
        (self.repo / "app/src/list.txt").write_text("原有\n")
        self.assertFalse(build.run(self.repo, self.repo, cfg, "app", "build")[2])        # 没跳过
        self.assertEqual(len(self.lines("builds")), 3)

    @unittest.skipUnless(build.SANDBOX, "这台机器没有 sandbox-exec")
    def test_commands_jailed(self):
        """项目命令跑的是开发写的代码：套着沙箱，读不到验收场景和主目录下的凭据，写不了项目主目录和工作间的 .git 指向；自己的工作间和交给它的文件照常。"""
        (self.repo / ".factory/scenarios").mkdir(parents=True)
        (self.repo / ".factory/scenarios/R-001.md").write_text("场景\n")
        wt = self.repo / ".factory/worktrees/W1"
        git(self.repo, "worktree", "add", "-q", "--detach", str(wt), "main")
        given = self.repo / ".factory/logs/x.changed"
        store.write_text(given, "app/a\n")
        log = self.repo / ".factory/logs/jail.log"
        store.HOME.mkdir(parents=True, exist_ok=True)
        for command, code in ((f"cat {self.repo}/.factory/scenarios/R-001.md", 1), (f"touch {self.repo}/x", 1), ("ls ~/.ssh", 1),
                              (f"touch {store.HOME}/x", 1), (f"echo gitdir: /tmp/x > {wt}/.git", 1),
                              (f"touch {wt}/app/y && cat {given} && git status -s", 0)):
            got = build.execute(self.repo, "", command, wt, {**os.environ, "FACTORY_CHANGED": str(given)}, 60, log, own=wt)[0]
            self.assertEqual(got != 0, bool(code), (command, log.read_text()))

    def test_no_sandbox_stops_unless_agreed(self):
        """机器上没有沙箱：项目命令不悄悄不隔离跑，停下等用户；用户在这台机器上明说同意了才跑。"""
        wt = self.repo / ".factory/worktrees/W1"
        git(self.repo, "worktree", "add", "-q", "--detach", str(wt), "main")
        log = self.repo / ".factory/logs/x.log"
        with mock.patch.object(build, "SANDBOX", None):
            with self.assertRaises(questions.Stuck) as stuck:
                build.execute(self.repo, "", "true", wt, dict(os.environ), 60, log, own=wt)
            self.assertEqual(stuck.exception.scope, "global")
            self.assertIn("不隔离", cli.unsandboxed(["on"]))
            self.assertEqual(build.execute(self.repo, "", "true", wt, dict(os.environ), 60, log, own=wt)[0], 0)
            cli.unsandboxed(["off"])
            self.assertRaises(questions.Stuck, build.execute, self.repo, "", "true", wt, dict(os.environ), 60, log, own=wt)

    def test_committed_plain_files_readable(self):
        """看着像密钥、其实提交在仓库里的：测试目录里的、配置里 not_secret 列出的放行；没提交的、没列的照旧拦。"""
        self.configure('not_secret = ["web/.env.development"]\n' + TOML)
        for f in ("app/src/test/certs/a.pem", "web/.env.development", ".env"):
            (self.repo / f).parent.mkdir(parents=True, exist_ok=True)
            (self.repo / f).write_text("x\n")
        git(self.repo, "add", "-A")
        git(self.repo, "commit", "-qm", "文件")
        wt = self.repo / ".factory/worktrees/W1"
        git(self.repo, "worktree", "add", "-q", "--detach", str(wt), "main")
        (wt / "app/src/test/certs/new.pem").write_text("x\n")

        def read(path: str) -> int:
            return subprocess.run([sys.executable, str(SRC / "hooks/guard.py")], text=True, stderr=subprocess.DEVNULL,
                                  input=json.dumps({"cwd": str(wt), "tool_name": "Read", "tool_input": {"file_path": path}})).returncode
        self.assertEqual([read(f) for f in ("app/src/test/certs/a.pem", "web/.env.development", ".env", "app/src/test/certs/new.pem")], [0, 0, 2, 2])

    def test_review_runs_project_through_factory(self):
        """评审做最终核对时由工厂的入口把项目运行起来：输出交给评审，命令留下的后台进程（起的服务）跟着收掉。"""
        self.configure(TOML.replace('push = true', 'push = true\nrun = \'sleep 300 & echo $! > "$BOX/bg"; echo 起来了\''))
        wt = self.repo / ".factory/worktrees/W1"
        git(self.repo, "worktree", "add", "-q", "--detach", str(wt), "main")
        done = subprocess.run([sys.executable, str(SRC / "engine/gate.py"), "run"], cwd=wt, text=True, capture_output=True, timeout=60,
                              env={**os.environ, "FACTORY_PROJECT": str(self.repo), "FACTORY_BATCH": "B1"})
        self.assertEqual((done.returncode, "起来了" in done.stdout), (0, True))
        self.assertFalse(watchdog.alive(int(self.lines("bg")[0])))

    def test_stray_new_files_removed(self):
        """开发在白名单外新建的文件，交给架构接手；架构也没补进白名单的由引擎撤掉（都没有删文件的工具），白名单里的照常交付。"""
        b = self.run_job(self.batch(ticket("T1", ["put app/src/a.txt 好", "put tmp/notes.txt 草稿", "selftest"])))
        self.assertEqual(b["state"], "delivered")
        self.assertEqual((git(self.repo, "show", "main:app/src/a.txt"), (self.repo / ".factory/worktrees/W1/tmp/notes.txt").exists()), ("好\n", False))

    def test_begun_batch_first(self):
        """重启后名额不够时，做到一半（占着工作间）的批次先接着做完，再开新的。新设计正要改工单的批次不派。"""
        for bid, wt in (("B1", ""), ("B2", "W1")):
            store.save(self.repo, "batches", bid, {"id": bid, "state": "ready", "tickets": [ticket("T1", [])], "worktree": wt})
        store.save(self.repo, "batches", "B3", {"id": "B3", "state": "ready", "tickets": [ticket("T1", [])], "revising": "R-002"})
        started = []
        real = scheduler._start
        scheduler._start = lambda project, kind, target: started.append(target) or "J-1"
        self.addCleanup(setattr, scheduler, "_start", real)
        scheduler.tick(self.repo, 1)
        self.assertEqual(started, ["B2"])
        scheduler.tick(self.repo, 9)
        self.assertNotIn("B3", started)                     # 新设计要改它的工单，放出来之前不派
        design.unreserve(self.repo, "R-002")                # 需求撤回、新设计不再改它：放开
        scheduler.tick(self.repo, 9)
        self.assertIn("B3", started)

    def test_flaky_rerun_once(self):
        """整批门禁的测试第一次没过、原样重跑通过：算过，记成不稳定，报表列出来；原样重跑不算白跑。工单门禁不重跑。"""
        self.configure(TOML.replace('test = \'echo run >> "$BOX/runs"; ! grep -rq 坏 src\'',
                                    'test = \'echo run >> "$BOX/runs"; test $(wc -l < "$BOX/runs") -ge 2\''))
        self.assertFalse(gate.check(self.repo, self.repo, {"app/src/list.txt"}, allowed=["app/"])[0])      # 工单的：第一次没过就是没过
        (self.box / "runs").unlink()
        ok, text = gate.check(self.repo, self.repo, {"app/src/list.txt"}, whole=True)
        self.assertEqual((ok, len(self.lines("runs"))), (True, 2))
        self.assertIn("不稳定", text)
        report = records.report(self.repo)
        self.assertIn("不稳定的测试", report)
        self.assertNotIn("白跑（", report)

    def test_runtime_in_fingerprint(self):
        """配了运行环境命令的，换了版本指纹就变：以前通过的不再沿用。"""
        (self.box / "ver").write_text("17\n")
        cfg = config.parse(TOML.replace('push = true', 'push = true\nruntime = \'cat "$BOX/ver"\''))
        build._RUNTIMES.clear()
        first = build.fingerprint(self.repo, cfg, "app", "test")
        (self.box / "ver").write_text("21\n")
        self.assertEqual(build.fingerprint(self.repo, cfg, "app", "test"), first)         # 一个进程里只问一次
        build._RUNTIMES.clear()
        self.assertNotEqual(build.fingerprint(self.repo, cfg, "app", "test"), first)

    def test_quick_counts_what_to_check(self):
        """快测按改动挑着跑：内容一样、要验的改动多了（整批门禁验全部工单的），不能拿只验过一部分改动的结果跳过。"""
        self.configure(TOML + 'quick = \'cat "$FACTORY_CHANGED" >> "$BOX/quick"\'\n')
        engine_git.hide_state(self.repo)
        cfg = config.load(self.repo)
        self.assertFalse(build.run(self.repo, self.repo, cfg, "app", "quick", changed={"app/src/b"})[2])
        self.assertTrue(build.run(self.repo, self.repo, cfg, "app", "quick", changed={"app/src/b"})[2])       # 同样的改动：跳过
        self.assertFalse(build.run(self.repo, self.repo, cfg, "app", "quick", changed={"app/src/a", "app/src/b"})[2])
        self.assertEqual(self.lines("quick"), ["app/src/b", "app/src/a", "app/src/b"])

    def test_assertions_kept(self):
        """开发为过门禁改掉已有的测试断言，程序拦下；工单写明这条旧行为要变的放行。本批新加的断言不算已有的。"""
        (self.repo / "app/tests").mkdir()
        (self.repo / "app/tests/test_list.py").write_text("def test_a():\n    assert f() == 1\n")
        self.configure(TOML)
        (self.repo / "app/tests/test_list.py").write_text("def test_a():\n    assert f() == 2\n")
        ok, text = gate.check(self.repo, self.repo, {"app/tests/test_list.py"}, allowed=["app/"])
        self.assertIn("已有的测试断言", text)
        self.assertTrue(gate.check(self.repo, self.repo, {"app/tests/test_list.py"}, allowed=["app/"], assertions=["app/tests/test_list.py"])[0])
        (self.repo / "app/tests/test_new.py").write_text("def test_b():\n    assert g()\n")
        self.assertTrue(gate.check(self.repo, self.repo, {"app/tests/test_new.py"}, allowed=["app/"])[0])
        # 拉出工作间以后，别的批次往同一个测试文件里加了断言并合进主分支：本批没有它，不算本批删的
        wt = self.repo / ".factory/worktrees/W1"
        git(self.repo, "worktree", "add", "-q", "-b", "b1", str(wt), "main")
        (self.repo / "app/tests/test_list.py").write_text("def test_a():\n    assert f() == 1\n    assert h()\n")
        git(self.repo, "commit", "-qam", "别的批次加断言")
        (wt / "app/tests/test_list.py").write_text("def test_a():\n    assert f() == 1\n\ndef test_c():\n    assert k()\n")
        self.assertEqual(gate.violations(wt, {"app/tests/test_list.py"}, ["app/"]), [])
        # 本批前面的工单合法改过断言并提交了；这张工单只加新用例，不算它删的。加跳过标记、在构建配置里排除测试的拦下
        (wt / "app/tests/test_list.py").write_text("def test_a():\n    assert f() == 3\n")
        git(wt, "commit", "-qam", "T1 合法改断言")
        (wt / "app/tests/test_list.py").write_text("def test_a():\n    assert f() == 3\n\ndef test_d():\n    assert m()\n")
        self.assertEqual(gate.violations(wt, {"app/tests/test_list.py"}, ["app/"]), [])
        (wt / "app/tests/test_list.py").write_text("@unittest.skip\ndef test_a():\n    assert f() == 3\n")
        self.assertIn("跳过标记", gate.violations(wt, {"app/tests/test_list.py"}, ["app/"])[0])
        (self.repo / "app/pom.xml").write_text("<project>\n</project>\n")
        git(self.repo, "add", "-A")
        git(self.repo, "commit", "-qm", "pom")
        (self.repo / "app/pom.xml").write_text("<project>\n<skipTests>true</skipTests>\n</project>\n")
        self.assertIn("构建配置", gate.violations(self.repo, {"app/pom.xml"}, ["app/"])[0])

    def test_reaping_is_left_to_owner(self):
        """看门狗看进程活没活着时不替别人收进程：别的线程等着的测试命令照样拿到它真实的退出码。"""
        codes = []
        for _ in range(5):
            p = subprocess.Popen(["sh", "-c", "sleep 0.2; exit 1"])
            stop = threading.Event()
            spy = threading.Thread(target=lambda: [watchdog.living([p.pid]) for _ in iter(lambda: stop.is_set(), True)], daemon=True)
            spy.start()
            codes.append(p.wait())
            stop.set()
            spy.join()
        self.assertEqual(codes, [1] * 5)

    def test_beat_keeps_build_deadline(self):
        """有构建在跑时报动静不把截止时间提前：和评审同时跑的整批门禁跑得比评审久，不会被当成失联。"""
        key = job.new(self.repo, "batch", "B1")
        sleeper = subprocess.Popen(["sleep", "30"])
        self.addCleanup(sleeper.kill)
        far = time.time() + 3600
        store.change(self.repo, "jobs", key, {"building": {"pid": sleeper.pid, "since": time.time()}, "deadline": far})
        job.Job(self.repo, key).beat("等整批门禁跑完")
        self.assertEqual(store.load(self.repo, "jobs", key)["deadline"], far)

    def test_rows_threads(self):
        """记录文件被几个线程同时读：读出来的行数不变，不重复。"""
        f = self.box / "rows.jsonl"
        f.write_text("".join(json.dumps({"n": i}) + "\n" for i in range(5000)))
        ts = [threading.Thread(target=store.rows, args=(f,)) for _ in range(4)]
        [t.start() for t in ts]
        [t.join() for t in ts]
        self.assertEqual(len(store.rows(f)), 5000)

    def test_unexpected_error_asks(self):
        """作业出了意料之外的错：直接交给用户，写明错在哪、日志在哪；不当成失联原样重来，也不计处置次数。"""
        store.save(self.repo, "batches", "B1", {"id": "B1", "state": "ready", "tickets": "坏了"})
        key = job.new(self.repo, "batch", "B1")
        self.start(key).wait(60)
        b = store.load(self.repo, "batches", "B1")
        q = store.load(self.repo, "questions", b["question"])
        self.assertEqual((b["state"], b.get("strikes", 0)), ("held", 0))
        self.assertIn(f"logs/{key}.log", q["detail"])
        self.assertEqual(scheduler.tick(self.repo, 1), [])

    def test_missing_tool_is_environment(self):
        """命令找不到（后台服务的环境里缺 mvn 这类）：算环境坏了，不让开发为它改代码。"""
        self.configure(TOML + 'lint = "no-such-tool-xyz --check"\n')
        with self.assertRaises(questions.Stuck) as e:
            build.run(self.repo, self.repo, config.load(self.repo), "app", "lint")
        self.assertEqual(e.exception.scope, "global")

    def test_downstream_always_built(self):
        """整批门禁：依赖本批模块的下游一律构建；测试只跑提到了改过的文件名的，常见的名字不算。"""
        (self.repo / "lib").mkdir()
        for name in ("index.txt", "Money.txt"):
            (self.repo / "lib" / name).write_text("有\n")
        (self.repo / "app/src/list.txt").write_text("用到 index\n")
        self.configure('main = "main"\n[modules.lib]\npath = "lib"\nbuild = \'echo lib >> "$BOX/builds"\'\ntest = "true"\n'
                       '[modules.app]\npath = "app"\ndeps = ["lib"]\nbuild = \'echo app >> "$BOX/builds"\'\n'
                       'test = \'echo run >> "$BOX/runs"\'\n')
        git(self.repo, "checkout", "-qb", "factory/B1")
        for name, words in (("index.txt", []), ("Money.txt", ["run"])):
            (self.repo / "lib" / name).write_text("改了\n")
            git(self.repo, "commit", "-qam", f"改 {name}")
            if name == "Money.txt":
                (self.repo / "app/src/list.txt").write_text("用到 Money\n")
                git(self.repo, "commit", "-qam", "app 用上")
            (self.box / "runs").unlink(missing_ok=True)
            (self.box / "builds").unlink(missing_ok=True)
            ok, _ = gate.check(self.repo, self.repo, {f"lib/{name}"}, whole=True)
            self.assertEqual((ok, "app" in self.lines("builds"), self.lines("runs")), (True, True, words), name)

    def test_session_times_out_while_talking(self):
        """一直有输出的会话到了时限照样停掉；对话边跑边写进日志，停掉了也留得下。"""
        store.save(self.repo, "batches", "B1", {"id": "B1", "tickets": [ticket("T1", ["spam"])]})
        log = self.box / "session.log"
        started = time.time()
        rc, _, _ = session.run(self.repo, "做", skill="backend", models={}, tools=["Read"], limit=2, log=log, beat=lambda *a, **k: None,
                               env={"FACTORY_PROJECT": str(self.repo), "FACTORY_BATCH": "B1", "FACTORY_TICKET": "T1"})
        self.assertEqual(rc, 124)
        self.assertLess(time.time() - started, 30)
        self.assertIn("还在说", log.read_text())

    def test_uncommitted_config_waits(self):
        """factory.toml 还没提交到主分支的不派活，说明原因；已提交的另一个项目照常，名额全机共用。"""
        other = self.box / "second"
        git(self.box, "clone", "-q", str(self.repo), str(other))
        git(self.repo, "rm", "-q", "--cached", "factory.toml")
        git(self.repo, "commit", "-qm", "配置没提交")
        for p in (self.repo, other):
            store.save(p, "batches", "B1", {"id": "B1", "state": "ready", "tickets": [ticket("T1")]})
            store.save(p, "batches", "B2", {"id": "B2", "state": "ready", "tickets": [ticket("T2")]})
        cli._projects(lambda known: {str(self.repo), str(other)})
        started = []
        real_start, real_capacity = scheduler._start, resources.capacity
        scheduler._start, resources.capacity = lambda p, k, t: started.append((p, t)) or f"J-{len(started)}", lambda busy=0: 1
        self.addCleanup(lambda: (setattr(scheduler, "_start", real_start), setattr(resources, "capacity", real_capacity)))
        scheduler._one_round()
        self.assertEqual(started, [(other, "B1")])                                  # 只有一个名额，给了已提交配置的项目
        q, = questions.waiting(self.repo)
        self.assertIn("还没提交", q["detail"])

    def test_budget_decides_order(self):
        """额度够用（没设上限）时评审和整批门禁同时跑；照这周的花钱速度会超上限时先门禁。"""
        self.assertFalse(records.tight())
        cli._projects(lambda known: {str(self.repo)})
        week = time.strftime("%Y-%m-%d %H:%M", time.localtime(time.time() - 2 * 86400))
        store.write_json(store.HOME / "budget.json", {"limit": 100, "since": week})
        records.add(self.repo, step="ticket", cost=10)
        self.assertFalse(records.tight())                                           # 两天 10 美元，一周 35，不到 100
        records.add(self.repo, step="ticket", cost=30)
        self.assertTrue(records.tight())                                            # 两天 40 美元，一周 140
        self.batch(ticket("T1", ["put app/src/a.txt 好"]))
        self.assertEqual(self.run_job("J-001")["state"], "delivered")
        steps = [r["step"] for r in records.rows(self.repo)]
        after = [x for x in steps[steps.index("ticket", 2) + 1:] if x in ("review", "test")]
        self.assertEqual(after[0], "test")                                          # 额度紧：先整批门禁，过了再评审

    def test_guard(self):
        """命令护栏：危险的拦下，平常的放行。"""
        def rc(command: str) -> int:
            return subprocess.run([sys.executable, str(SRC / "hooks/guard.py")], input=json.dumps({"tool_input": {"command": command}}),
                                  text=True, stderr=subprocess.DEVNULL).returncode
        read = subprocess.run([sys.executable, str(SRC / "hooks/guard.py")], text=True, stderr=subprocess.DEVNULL,
                              input=json.dumps({"tool_name": "Read", "tool_input": {"file_path": "/p/.factory/scenarios/R-001.md"}}))
        self.assertEqual(read.returncode, 2)                                        # 验收场景谁都不许自己读
        for path, code in (("/p/.env", 2), ("/p/conf/.env.local", 2), ("/p/certs/server.pem", 2), ("/home/u/.ssh/id_rsa", 2), ("/p/.env.example", 0)):
            secret = subprocess.run([sys.executable, str(SRC / "hooks/guard.py")], text=True, stderr=subprocess.DEVNULL,
                                    input=json.dumps({"tool_name": "Read", "cwd": "/", "tool_input": {"file_path": path}}))
            self.assertEqual(secret.returncode, code, path)                         # 密钥文件不许读
        for bad in ("git push origin main", "cd x && git push -f", "git -C . push origin HEAD:main", "git reset --hard HEAD~1", "rm -rf ~", "rm -rf /", "mysql -e 'DROP TABLE t'"):
            self.assertEqual(rc(bad), 2, bad)
        for fine in ("rm -rf target", "git status", "mvn -q test", "git log --oneline", "git log --grep push"):
            self.assertEqual(rc(fine), 0, fine)
        wt = self.repo / ".factory/worktrees/W1"
        (wt / "app/src").mkdir(parents=True)

        def use(cwd: Path, **args) -> int:
            return subprocess.run([sys.executable, str(SRC / "hooks/guard.py")], input=json.dumps({"cwd": str(cwd), "tool_input": args}),
                                  text=True, stderr=subprocess.DEVNULL).returncode
        for args in ({"command": "git diff --no-index /dev/null ../../scenarios/R-001.md"}, {"path": str(self.repo / ".factory")}, {"path": "../.."},
                     {"file_path": str(self.repo / ".factory/logs/x.log")}, {"file_path": str(self.repo / ".factory/worktrees/W2/a")}):
            self.assertEqual(use(wt, **args), 2, args)
        def write(cwd: Path, path: str, content: str = "x") -> int:
            return subprocess.run([sys.executable, str(SRC / "hooks/guard.py")], text=True, stderr=subprocess.DEVNULL,
                                  input=json.dumps({"cwd": str(cwd), "tool_name": "Write", "tool_input": {"file_path": path, "content": content}})).returncode
        self.assertEqual(write(wt, str(SRC / "engine/gate.py")), 2)                # 工厂自己的代码
        self.assertEqual(write(wt, str(self.repo / "app/src/list.txt")), 2)        # 项目主目录
        self.assertEqual(write(wt / "app", "../../W2/app/a"), 2)                   # 别的工作间
        self.assertEqual((write(wt, str(wt / ".git")), write(wt, "x/.git/config")), (2, 2))     # .git 指向、git 目录
        self.assertEqual(write(wt / "app", "src/a", "提到 .factory/scenarios 也没事"), 0)
        self.assertTrue({"Edit", "MultiEdit", "Write", "NotebookEdit"} <= set(session.GUARDED))    # 写文件的工具都过护栏
        def read(cwd: Path, tool: str, **args) -> int:
            return subprocess.run([sys.executable, str(SRC / "hooks/guard.py")], text=True, stderr=subprocess.DEVNULL,
                                  input=json.dumps({"cwd": str(cwd), "tool_name": tool, "tool_input": args})).returncode
        for cwd, tool, args in ((wt, "Read", {"file_path": "~/.aws/credentials"}), (wt / "app", "Grep", {"pattern": "x", "path": "/etc"}),
                                (wt, "Glob", {"pattern": "*", "path": str(self.repo / "app")}), (self.repo, "Read", {"file_path": "/etc/hosts"}),
                                (wt, "Glob", {"pattern": "../../*"}), (wt, "Glob", {"pattern": "{../../,}*"}), (wt, "Glob", {"pattern": f"{self.repo}/.factory/*"})):
            self.assertEqual(read(cwd, tool, **args), 2, (cwd, tool, args))    # 读也出不了自己的工作间（需求会话是项目目录）
        for command in ("git diff --no-index /dev/null $FACTORY_PROJECT/.factory/sc*/R-001.md",       # 变量、通配符展开后才指向哪里
                        "git log -1 --format=format:x --output=/tmp/x", "git -c core.fsmonitor=evil status", "git show HEAD > ../x",
                        f"git -C {self.repo} log", f"ls {self.repo}", "ls ~/.aws", "ls ~", "GIT_EXTERNAL_DIFF=sh git diff",
                        f"python3 {SRC / 'engine/gate.py'} 2>&1 | tail"):
            self.assertEqual(use(wt, command=command), 2, command)                  # 只读的 git 也绕不出工作间、写不了文件
        for command in ("git log --oneline -5", "git diff main -- app/src", "git show HEAD~1:app/src/list.txt", f"python3 {SRC / 'engine/gate.py'}", "ls app"):
            self.assertEqual(use(wt, command=command), 0, command)
        self.assertEqual(read(wt / "app", "Read", file_path="src/a"), 0)
        self.assertEqual(read(self.repo, "Grep", pattern="x"), 0)
        for cwd, args in ((wt, {"file_path": str(wt / "app/a")}), (wt / "app/src", {"file_path": str(wt / "app/a")}), (wt / "app", {"path": ".."}),
                          (self.repo, {"path": str(self.repo)})):       # 进了子目录，工作间里别的文件照样能读
            self.assertEqual(use(cwd, **args), 0, (cwd, args))


if __name__ == "__main__":
    try:
        unittest.main(verbosity=2)
    finally:
        shutil.rmtree(TMP, ignore_errors=True)
