#!/usr/bin/env python3
"""工厂的回归测试：python3 tests/test_factory.py。用假的 claude（fake_claude.py），不花额度。"""
import io
import contextlib
import fcntl
import json
import os
import copy
import random
import shutil
import signal
import subprocess
import sys
import tempfile
import threading
import time
import tomllib
import unittest
from graphlib import TopologicalSorter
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
import decisions  # noqa: E402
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
from stages import checkup, deliver, design, develop, requirement, review, rulebook  # noqa: E402

scheduler.DAILY_AT = 0      # 几点跑测试都一样；到没到钟点由 test_daily_waits_for_hour 单独测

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
        idle, resources.idle_percent = resources.idle_percent, lambda: 50      # 机器真实的空闲忽高忽低：通道的用例不受它影响
        self.real_idle = idle
        self.addCleanup(lambda: setattr(resources, "idle_percent", idle))
        self.due = rulebook.due         # 核对规则有自己的用例；别的用例里不插进来，也不受跑测试的人自己的 CLAUDE.md 影响
        rulebook.due = lambda project: False
        self.addCleanup(lambda: setattr(rulebook, "due", self.due))

    def batch(self, *tickets: dict, **scripts) -> str:
        store.save(self.repo, "batches", "B1", {"id": "B1", "state": "ready", "tickets": list(tickets), **scripts})
        return job.new(self.repo, "batch", "B1")

    def start(self, key: str) -> subprocess.Popen:
        out = open(self.box / "console.log", "a")
        run = ("import runpy, sys; sys.path.insert(0, sys.argv[1].rpartition('/')[0]); import resources; resources.idle_percent = lambda: 50; "
               "sys.argv = sys.argv[1:]; runpy.run_path(sys.argv[0], run_name='__main__')")      # 作业自己的进程里也不受机器真实的忙闲影响
        p = subprocess.Popen([sys.executable, "-c", run, str(SRC / "engine/job.py"), str(self.repo), key], env=self.env, stdout=out, stderr=out, start_new_session=True)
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
        self.assertEqual([r["skipped"] for r in tests], [False, True, False, True, True])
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
        """同一个错连续出现，不等修满 3 次就交给架构；架构退回去再改一次也解决不了的进待决策池，本批搁置，半截改动存成补丁撤出工作间。"""
        b = self.run_job(self.batch(ticket("T1", ["put app/src/a.txt 坏"])))
        self.assertEqual(b["state"], "held")
        self.assertIn("同一个错连续出现", b["note"])
        self.assertEqual(self.lines("calls"), ["T1 new", "T1 resume", "architect new", "architect resume"])
        q = store.load(self.repo, "questions", b["question"])
        self.assertEqual((q["batch"], q["state"], q["basis"], q["recommend"]), ("B1", "open", "没有依据", 0))    # 架构没起草问题：用工厂自己的，明说没有依据
        self.assertTrue((self.repo / ".factory/patches/T1.patch").is_file())
        self.assertEqual(git(self.repo / ".factory/worktrees" / b["worktree"], "status", "--porcelain"), "")
        self.assertEqual(git(self.remote, "log", "--format=%s", "main").splitlines(), ["初始"])

    def test_stop_goes_up(self):
        """开发一直说做不了的：架构也没解决，来回满了就停下，不接着重试。"""
        b = self.run_job(self.batch(ticket("T1", ["stop 契约自相矛盾"])))
        self.assertEqual((b["state"], self.lines("calls")), ("held", ["T1 new"] + ["architect new", "T1 resume"] * develop.HANDBACKS))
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

    def test_stopped_ticket_goes_back(self):
        """开发没做完就停下的：架构只改了契约，工单不算做完，还给开发接着原会话写完；一直停的不来回转，问用户。"""
        store.write_text(self.repo / "factory/design/x.md", "列表用现成的翻页\n")
        git(self.repo, "add", "-A")
        git(self.repo, "commit", "-qm", "契约")
        b = self.run_job(self.batch(ticket("T1", ["stop 翻页不支持按名称排"], ["put app/src/a.txt 好", "selftest"]), contract="factory/design/x.md",
                                    architect_script=[["put factory/design/x.md 列表自己组游标", 'say 改了契约 {"contract": "翻页改成自己组"}']]))
        self.assertEqual((b["state"], self.lines("calls")), ("delivered", ["T1 new", "architect new", "T1 resume", "review new"]))
        self.assertEqual(git(self.repo, "show", "main:app/src/a.txt"), "好\n")
        self.assertEqual((b["contract_changed"], git(self.repo, "log", "--format=%s", "-1", "main").strip()), ("翻页改成自己组", "T1: 工单 T1"))
        (self.box / "calls").unlink()
        b = self.run_job(self.batch(ticket("T2", ["stop 还是不行"]), architect_script=[[f"put app/src/{n}.txt 好", "selftest"] for n in range(5)]))
        self.assertEqual((b["state"], b["tickets"][0]["status"]), ("held", "doing"))
        self.assertEqual([c.split()[0] for c in self.lines("calls")], ["T2", "architect"] * develop.HANDBACKS + ["T2"])

    def test_stop_settled_without_changes(self):
        """架构查清、实测过了，不用改代码：也算解决，结论还给开发接着做，不停下来问用户。"""
        b = self.run_job(self.batch(ticket("T1", ["stop 看不到工作间外的文件"], ["put app/src/a.txt 好", "selftest"]), architect_script=[["say 用测试进程看过了，文件在"]]))
        self.assertEqual((b["state"], self.lines("calls")), ("delivered", ["T1 new", "architect new", "T1 resume", "review new"]))

    def test_review_sends_back(self):
        """评审的阻断项交回开发、接着原会话修；复审接着评审的会话；指不出违反哪一处的不交回修。"""
        found = {"blocking": [{"ticket": "T1", "file": "app/src/a.txt:1", "problem": "少了一行", "violates": "T1.1"},
                              {"file": "app/src/a.txt", "problem": "换个写法更好看"}], "suggestions": []}
        b = self.run_job(self.batch(ticket("T1", ["put app/src/a.txt 好", "selftest"], ["append app/src/a.txt 补上", "selftest"]),
                                    review_script=[["say " + json.dumps(found, ensure_ascii=False)], []]))
        self.assertEqual(b["state"], "delivered")
        self.assertEqual(self.lines("calls"), ["T1 new", "review new", "T1 resume", "review resume"])
        self.assertEqual((b["review"]["round"], b["review"]["passed"]), (2, True))
        self.assertEqual(git(self.remote, "log", "--format=%s", "main").splitlines()[:2], ["T1: 改评审指出的问题", "T1: 工单 T1"])
        self.assertEqual(git(self.remote, "show", "main:app/src/a.txt"), "好\n补上\n")

    def test_review_finding_without_change(self):
        """评审指出的问题不用改文件、只差补跑一次的：开发补跑后说明，复审核对，不当成没做完一路升级到用户。"""
        found = {"blocking": [{"ticket": "T1", "file": "app/src/a.txt:1", "problem": "没有单跑的记录", "violates": "T1.1"}], "suggestions": []}
        self.configure(TOML + self.ONE)
        b = self.run_job(self.batch(ticket("T1", ["put app/src/a.txt 好", "selftest"], ["test app ATest", "say 补跑了。\nFACTORY_ALREADY: 单跑过了"]),
                                    review_script=[["say " + json.dumps(found, ensure_ascii=False)], []]))
        self.assertEqual((b["state"], self.lines("calls")), ("delivered", ["T1 new", "review new", "T1 resume", "review resume"]))
        self.assertEqual((b["tickets"][0]["already"], self.lines("one")), ("单跑过了", ["ATest"]))

    def test_question_holds_then_resumes(self):
        """架构起草的问题进池，这一批搁置；用户答了以后回到就绪，带着决定接着做。没有推荐的问题被拒收。"""
        q = {"title": "接口返回什么", "detail": "契约没写", "options": [{"label": "返回列表", "effect": "前端不用改", "change": False}],
             "recommend": 0, "basis": "业内通行做法", "reason": "通行做法", "cost": "无", "reversible": True, "costs_money": False, "business": False}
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
        """“我不在，按推荐定”：同一个问题最多 2 次；撤不回的、全局的不自动。"""
        q = {"title": "t", "detail": "d", "options": [{"label": "a", "effect": "e"}], "recommend": 0, "basis": "模型自己的判断", "reason": "r",
             "cost": "c", "reversible": True, "costs_money": False, "business": False}
        store.save(self.repo, "batches", "B1", {"id": "B1", "state": "held", "tickets": []})
        self.requirement("held")
        ids = [questions.ask(self.repo, q, batch="B1") for _ in range(3)] + [questions.ask(self.repo, {**q, "reversible": False}, batch="B2"),
                                                                           questions.ask(self.repo, q, requirement="R-001"), questions.ask(self.repo, q, scope="global")]
        self.assertEqual(questions.auto(self.repo), [])                             # 开关没开
        store.write_json(self.repo / ".factory/settings.json", {"auto_recommend": True})
        self.assertEqual(questions.auto(self.repo), ids[:2] + ids[4:5])             # 设计阶段的问题也按推荐定；全局的不自动
        self.assertEqual([q["id"] for q in questions.waiting(self.repo)], [ids[2], ids[3], ids[5]])
        self.assertEqual(self.state("requirements", "R-001"), "confirmed")

    def test_auto_counts_same_question(self):
        """自动定的次数按同一个问题算：前一个问题答过 2 次，不耽误后面不同的问题；一批里加起来也有上限。"""
        q = {"title": "第 1 次：名字用哪个", "detail": "d", "options": [{"label": "a", "effect": "e"}], "recommend": 0, "basis": "模型自己的判断", "reason": "r",
             "cost": "c", "reversible": True, "costs_money": False, "business": False}
        store.save(self.repo, "batches", "B1", {"id": "B1", "state": "held", "tickets": []})
        store.write_json(self.repo / ".factory/settings.json", {"auto_recommend": True})
        ask = lambda title: questions.ask(self.repo, {**q, "title": title}, batch="B1")
        first = [ask(f"第 {n} 次：名字用哪个") for n in range(3)]
        self.assertEqual(questions.auto(self.repo), first[:2])
        rest = [ask(f"问题{c}怎么放") for c in "甲乙丙丁戊"]
        self.assertEqual(questions.auto(self.repo), rest[:questions.AUTO_ALL - 2])

    # ---------- 体检 ----------
    VAGUE = {"title": "B1 卡住了", "detail": "工单 T1 同一个错连续出现", "options": [{"label": "已处理好，重试", "effect": "接着做"}], "recommend": 0,
             "basis": "没有依据", "reason": "r", "cost": "c", "reversible": True, "costs_money": False, "business": False}
    CAUSE = {"normal": False, "cause": "先做的那张要用后做的那张的东西", "root": "拆工单时写清先后", "where": "plan", "same_as": "",
             "proof": [{"file": "factory.toml", "quote": "[modules.app]"}],
             "question": {"title": "T1 先等 T2 做完", "detail": "背景", "options": [{"label": "先做 T2", "effect": "T1 接着能过", "change": False, "note": "T2 先做"}], "recommend": 0,
                          "basis": "模型自己的判断", "reason": "r", "cost": "c", "reversible": True, "costs_money": False, "business": False}}

    def sick(self, said: dict, **more) -> tuple[str, str]:
        """一批卡住了，说不出原因；体检的会话给出 said。返回 (问题号, 作业的结论)。"""
        store.save(self.repo, "batches", "B1", {"id": "B1", "state": "held", "tickets": [ticket("T1"), ticket("T2")], "checkup_script": [self.say(said)], **more})
        qid = questions.ask(self.repo, self.VAGUE, batch="B1")
        store.change(self.repo, "batches", "B1", {"question": qid})
        self.assertEqual((checkup.due(self.repo), checkup.examining(self.repo)), (qid, {qid}))        # 查完再通知用户
        key = job.new(self.repo, "checkup", qid)
        self.run_job(key)
        return qid, store.load(self.repo, "jobs", key)["note"]

    def test_checkup_settles_itself(self):
        """卡住了说不出原因的：派会话查清，撤得回、不花钱、不影响业务的自己处理，不用等用户；同一件只查一次。"""
        qid, note = self.sick(self.CAUSE)
        q, b = store.load(self.repo, "questions", qid), store.load(self.repo, "batches", "B1")
        self.assertEqual((q["state"], q["by"], b["state"], b["decisions"][0]["note"]), ("answered", "checkup", "ready", "T2 先做"))
        self.assertIn("已自己处理：先做 T2", note)
        self.assertEqual((checkup.due(self.repo), checkup.examining(self.repo)), ("", set()))
        self.assertIn("先做的那张要用后做的那张的东西", records.report(self.repo))

    def test_checkup_leaves_serious_to_user(self):
        """影响业务的、要动环境和配置的：把原因写清楚，仍由用户定；编出来的证据退回，几次都不对就保持原样。"""
        for change in ({"question": {**self.CAUSE["question"], "business": True}}, {"where": "environment"}):
            qid, note = self.sick({**self.CAUSE, **change})
            q = store.load(self.repo, "questions", qid)
            self.assertEqual((q["state"], q["title"], self.state("batches", "B1")), ("open", "T1 先等 T2 做完", "held"))
            self.assertIn("先做的那张要用后做的那张的东西", q["detail"])
            self.assertEqual(checkup.examining(self.repo), set())       # 查过了，该通知用户了
            store.change(self.repo, "questions", qid, {"state": "answered", "choice": 0, "note": ""})
        qid, note = self.sick({**self.CAUSE, "proof": [{"file": "factory.toml", "quote": "这份文件里没有这一句"}]})
        self.assertEqual((store.load(self.repo, "questions", qid)["title"], note[:4]), ("B1 卡住了", "没查出来"))

    def test_checkup_respects_answer_and_limits(self):
        """查的时候用户已经答了的，照用户的；同一批自己处理过两次还卡的交给用户；一天查够次数不再查。"""
        qid, _ = self.sick(self.CAUSE)
        for _ in range(2):
            qid, note = self.sick(self.CAUSE)
        self.assertEqual((store.load(self.repo, "questions", qid)["state"], note[-9:-1]), ("open", f"要你定：{qid}"[-8:]))
        questions.answer(self.repo, qid, 0, "我来定")
        self.assertEqual(checkup._settle(self.repo, store.load(self.repo, "questions", qid), None, 0, self.CAUSE, "B1"), "你已经答了，照你的做")
        self.assertEqual(store.load(self.repo, "questions", qid)["note"], "我来定")
        qid = questions.ask(self.repo, self.VAGUE, batch="B1")
        for _ in range(checkup.MOST):
            store.create(self.repo, "checkups", "H", {"target": "Q", "began": time.time()})
        self.assertEqual(checkup.due(self.repo), "")

    def test_checkup_stops_hopeless_ticket(self):
        """一张工单很久没有一步做成：查出照这样做不成的，停下来、存好半截改动、照查出来的办；正常的慢不动它。"""
        key = self.batch(ticket("T1", ["put app/src/half.txt 半截", "hang"]))
        p = self.start(key)
        until((self.box / "pid").exists)
        self.assertEqual(checkup.due(self.repo), "")
        store.change(self.repo, "jobs", key, {"created": time.time() - checkup.QUIET - 60})
        self.assertEqual(checkup.due(self.repo), key)
        records.add(self.repo, step="quick", module="app", job=key, ok=True, skipped=False, seconds=1, wait_seconds=0)
        self.assertEqual(checkup.due(self.repo), "")                                 # 刚做成了一步
        j = store.load(self.repo, "jobs", key)
        self.assertEqual(checkup._halt(self.repo, j, 0, {**self.CAUSE["question"], "repair": False}), "")          # 查的时候有了进展：不动
        store.change(self.repo, "batches", "B1", {"checkup_script": [self.say({"normal": True, "cause": "慢", "root": "快", "where": "code", "proof": []}), self.say(self.CAUSE)]})
        self.run_job(job.new(self.repo, "checkup", key))
        self.assertEqual((self.state("batches", "B1"), p.poll()), ("running", None))
        self.run_job(job.new(self.repo, "checkup", key))
        p.wait(10)
        b = store.load(self.repo, "batches", "B1")
        self.assertEqual((b["state"], store.load(self.repo, "questions", b["question"])["by"], self.state("jobs", key)), ("ready", "checkup", "failed"))
        self.assertIn("半截", (self.repo / ".factory/patches/T1.patch").read_text())
        self.assertFalse(watchdog.alive(int((self.box / "pid").read_text())))
        self.assertEqual((watchdog.sweep(self.repo), questions.waiting(self.repo)), ([], []))

    def test_checkup_told_review_result(self):
        """查原因的看得到评审结论：没通过的列出问题，不会当成评过了。"""
        self.assertIn("T1 a.txt 少了一行", checkup._reviewed({"review": {"blocking": [{"ticket": "T1", "file": "a.txt", "problem": "少了一行"}]}}))
        self.assertIn("已经通过", checkup._reviewed({"review": {"passed": True, "blocking": []}}))

    def test_checkup_signs(self):
        """只看记录就看得出来的：后面没需求了、全做完了、互相等住了、反复跑到时限、同样的内容重跑太久、同一个原因又出现。持续够久才说，好了就撤。"""
        def look() -> dict:
            store.update(self.repo / ".factory/checkup.json", lambda d: d.update(at=0, since={k: 0 for k in d.get("since") or {}}))
            checkup.look(self.repo)
            return checkup.notes(self.repo)
        store.save(self.repo, "batches", "B1", {"id": "B1", "state": "running", "tickets": []})
        store.save(self.repo, "batches", "B2", {"id": "B2", "state": "waiting", "depends": ["B1"], "tickets": []})
        self.assertEqual(look(), {})                                                 # 刚开始，再等等看
        self.assertIn("该排新需求了", look()["idle"])
        self.assertIn("还剩 2 批、0 张工单", look()["idle"])
        self.assertIn("该排新需求了", "".join(scheduler.notes(self.repo)))
        self.assertEqual(sum(r["step"] == "checkup" for r in records.rows(self.repo)), 1)
        self.requirement("pending")                                                 # 后面有活了
        self.assertEqual(look(), {})
        store.save(self.repo, "requirements", "R-002", {"id": "R-002", "state": "confirmed", "title": "加表", "depends": ["R-001"]})
        look()                                                                      # 确认了的在等没确认的：不会自己开工
        self.assertIn("R-002（加表）确认了却开不了工：它在等 R-001", look()["held R-002 R-001"])
        store.change(self.repo, "requirements", "R-001", {"state": "running"})
        self.assertEqual(look(), {})
        store.change(self.repo, "requirements", "R-002", {"state": "withdrawn"})
        store.change(self.repo, "batches", "B1", {"state": "withdrawn"})
        look()
        self.assertIn("B2 在等 B1", look()["dead"])
        store.change(self.repo, "batches", "B2", {"state": "delivered"})
        store.change(self.repo, "requirements", "R-001", {"state": "delivered"})
        look()
        self.assertIn("提过的需求全部做完了", look()["empty"])
        store.change(self.repo, "requirements", "R-001", {"state": "withdrawn"})
        run = lambda **r: records.add(self.repo, **{"step": "test", "module": "app", "ok": False, "skipped": False, "seconds": 400, "wait_seconds": 0, "fingerprint": "x", **r})
        run(timed_out=True, retry=True)
        self.assertEqual(look(), {})
        run(timed_out=True, retry=True)
        self.assertIn("连着 2 次跑到时限", look()["slow app test"])
        run(ok=True, retry=True)
        self.assertEqual(look(), {})
        run(), run()
        self.assertIn("13 分钟", look()["waste"])
        for same in ("", "H-001"):
            store.create(self.repo, "checkups", "H", {"target": "Q", "began": 0, "cause": "先后排反了", "root": "写清先后", "same_as": same})
        self.assertIn("出现 2 次了：先后排反了", look()["root H-001"])

    def test_checkup_says_where_time_goes(self):
        """每批从派出到合入变慢了、或多半在排队，体检自己说出来，写明花在哪；批数太少不下结论，正常的不说。"""
        now = time.time()
        stamp = lambda t: time.strftime("%Y-%m-%d %H:%M:%S", time.localtime(t))

        def rows(n: int, ago: float, waits: int, ran: int) -> list[dict]:
            out = []
            for i in range(n):
                b, end = f"B-{ago}-{i}", now - ago - i
                out += [{"at": stamp(end - waits - ran), "step": "dispatch", "batch": b, "wait_seconds": 9000},
                        {"at": stamp(end), "step": "test", "batch": b, "module": "app", "ok": True, "seconds": ran, "wait_seconds": 0},
                        {"at": stamp(end), "step": "landing", "batch": b, "wait_seconds": waits}, {"at": stamp(end), "step": "finish", "batch": b, "ok": True, "seconds": 1}]
            return out
        old = rows(6, 8 * 3600, 60, 1140)
        self.assertEqual(checkup._pace(self.repo, old + rows(6, 60, 60, 1140)), {})
        self.assertEqual(checkup._pace(self.repo, old + rows(4, 60, 3000, 1140)), {})
        self.assertEqual(checkup._pace(self.repo, rows(6, 60, 60, 1140)), {})
        slow = checkup._pace(self.repo, old + rows(6, 60, 60, 2940))
        self.assertEqual(list(slow), ["pace slower"])
        self.assertIn("从 20 分钟变成 50 分钟", slow["pace slower"])
        queue = checkup._pace(self.repo, rows(6, 60, 1200, 1200))
        self.assertEqual(list(queue), ["pace queue"])
        self.assertIn("排队占了 50%", queue["pace queue"])
        self.assertIn("平均 40 分钟，其中 等合入 20 分", queue["pace queue"])

    def test_number_never_repeats(self):
        """几个工作间同时往一张登记表里加，取到的编号不一样；补零的照补；主分支上新进来的、文件名里的都算。"""
        (self.repo / "docs").mkdir()
        (self.repo / "docs/list.md").write_text("| D-529 | 甲 |\n| AD-900 | 不是它 |\n")
        (self.repo / "db").mkdir()
        (self.repo / "db/V007__a.sql").write_text("select 1\n")
        self.configure(TOML)
        other = self.box / "w2"
        git(self.repo, "worktree", "add", "-q", "--detach", str(other))

        def take(wt: Path, *args: str) -> str:
            out = io.StringIO()
            with contextlib.redirect_stdout(out):
                gate._number(self.repo, wt, list(args))
            return out.getvalue().strip()
        self.assertEqual([take(self.repo, "docs/list.md", "D-"), take(other, "docs/list.md", "D-"), take(other, "db", "V")], ["D-530", "D-531", "V008"])
        (self.repo / "docs/list.md").write_text("| D-600 | 乙 |\n")
        git(self.repo, "commit", "-qam", "别人加的")
        self.assertEqual(take(other, "docs/list.md", "D-"), "D-601")
        self.assertIn("不在工作间里", take(other, "../x", "D-"))

    def test_killed_command_runs_again(self):
        """命令被系统结束（内存不够这类）的原样再跑一次，不当成代码的错交给开发。"""
        self.configure(TOML + "build = '''[ -e \"$BOX/once\" ] || { touch \"$BOX/once\"; kill -9 $$; }'''\n")
        b = self.run_job(self.batch(ticket("T1", ["put app/src/a.txt 好"])))
        self.assertEqual((b["state"], b["tickets"][0]["attempts"], self.lines("calls")), ("delivered", 1, ["T1 new", "review new"]))

    def test_new_release_takes_over_between_tickets(self):
        """做到一半装了新版工厂：做完手上这张工单就交还，不带着旧版的毛病做到底；没装新版、直接从仓库里跑的不受影响。"""
        self.assertFalse(job.renewed())
        engine = cli._release()
        key = self.batch(ticket("T1", ["put app/src/a.txt 好", "hang", "selftest"]), ticket("T2", ["put app/src/b.txt 好", "selftest"]))
        with open(self.box / "console.log", "a") as out:
            p = subprocess.Popen([sys.executable, str(engine / "job.py"), str(self.repo), key], env=self.env, stdout=out, stderr=out, start_new_session=True)
        self.addCleanup(lambda: p.poll() is None and os.killpg(p.pid, signal.SIGKILL))
        self.drive(lambda: (self.box / "pid").exists(), "开工")
        store.write_json(store.HOME / "releases/current.json", "新的那份")
        (self.box / "go").touch()
        p.wait(60)
        b, j = store.load(self.repo, "batches", "B1"), store.load(self.repo, "jobs", key)
        self.assertEqual((b["state"], [t["status"] for t in b["tickets"]], j["state"], j["note"]), ("ready", ["done", "todo"], "done", "工厂装了新版，换成新版接着做"))

    def test_restart_keeps_the_work(self):
        """停掉重来：作业和它起的进程都没了，做完的工单、改到一半的都在，跟上主分支接着做，不算失败过；没在跑的说清楚。"""
        key = self.batch(ticket("T1", ["put app/src/a.txt 好", "selftest"]), ticket("T2", ["put app/src/b.txt 半截", "hang", "selftest"]))
        self.assertRaises(ValueError, watchdog.restart, self.repo, "B1")
        p = self.start(key)
        self.drive(lambda: (self.box / "pid").exists(), "开工")
        watchdog.restart(self.repo, "B1")
        p.wait(10)
        b = store.load(self.repo, "batches", "B1")
        self.assertEqual((b["state"], b["behind"], b.get("strikes", 0), [t["status"] for t in b["tickets"]]), ("ready", True, 0, ["done", "doing"]))
        self.assertFalse(watchdog.alive(int((self.box / "pid").read_text())))
        self.assertEqual((store.state(self.repo) / "worktrees" / b["worktree"] / "app/src/b.txt").read_text().strip(), "半截")

    def test_service_runs_from_copy(self):
        """服务跑的是装的时候那份副本：原件改了，在跑的不受影响，重新装才换；换下来的留 7 天，从副本里再装找得到原件。"""
        box = self.box / "src"
        for part in ("engine", "skills", "rules", "hooks", "templates"):
            shutil.copytree(SRC / part, box / part, ignore=shutil.ignore_patterns("__pycache__"))
        was, build.FACTORY = build.FACTORY, box
        self.addCleanup(lambda: setattr(build, "FACTORY", was))
        first = cli._release()
        self.assertEqual((cli._release(), (first / "gate.py").read_text()), (first, (box / "engine/gate.py").read_text()))
        with open(box / "engine/gate.py", "a") as f:
            f.write("# 改了\n")
        self.assertNotIn("# 改了", (first / "gate.py").read_text())
        build.FACTORY = first.parent
        self.assertEqual(build.source(), box)
        second = cli._release()
        self.assertNotEqual(first, second)
        self.assertTrue(first.is_dir())
        os.utime(first.parent, (1, 1))
        cli._release()
        self.assertEqual((first.is_dir(), second.is_dir()), (False, True))

    def test_auto_never_guesses_business(self):
        """影响业务结果的问题：有没有依据都等用户定：文档里那句话管不管这件事，程序判断不了。"""
        q = {"title": "手续费怎么舍入", "detail": "d", "options": [{"label": "四舍五入", "effect": "e"}], "recommend": 0, "reason": "r", "cost": "c",
             "reversible": True, "costs_money": False, "business": True}
        store.save(self.repo, "batches", "B1", {"id": "B1", "state": "held", "tickets": []})
        store.write_json(self.repo / ".factory/settings.json", {"auto_recommend": True})
        for basis in ("模型自己的判断", "业内通行做法"):
            questions.ask(self.repo, {**q, "basis": basis}, batch="B1")
        questions.ask(self.repo, {**q, "basis": "项目已有文档", "source": {"file": "factory.toml", "quote": 'main = "main"'}}, batch="B1")
        self.assertEqual(questions.auto(self.repo), [])
        self.assertRaises(ValueError, questions.ask, self.repo, {k: v for k, v in q.items() if k != "business"} | {"basis": "业内通行做法"})

    # ---------- 需求和设计 ----------
    def requirement(self, state: str = "new", **more) -> str:
        store.save(self.repo, "requirements", "R-001", {"id": "R-001", "text": "加一个列表", "state": state, **more})
        return "R-001"

    def run_kind(self, kind: str, target: str) -> None:
        self.start(job.new(self.repo, kind, target)).wait(120)

    FOUND = {"title": "加列表", "clear": ["有一个列表"], "unclear": [], "scenarios": ["打开能看到列表"], "grants": [], "modules": ["app"], "depends": []}
    POINT = {"point": "排序", "question": "按什么排", "recommend": "按时间", "reason": "常见做法"}
    CONFIRMED = {**FOUND, "unclear": [{**POINT, "answer": "按时间"}]}
    TICKET = {"title": "写列表", "role": "backend", "acceptance": ["能列出来"], "allowed_paths": ["app/"], "covers": ["C1", "D1"]}
    CONTRACT = "契约：改哪些模块、数据怎么流、接口的路径和字段、错误怎么报、复用现有的哪些能力，逐项写明；" * 3

    def say(self, data: dict) -> list[str]:
        return ["say " + json.dumps(data, ensure_ascii=False)]

    def test_missing_tools_are_told_before_confirming(self):
        """要用、这台电脑上还没有的工具，确认需求时就列出来；有的不提；乱写的名字退回。"""
        tool = lambda n: {"name": n, "why": "签名用，2.x"}
        rid = self.requirement(requirement_script=[self.say({**self.FOUND, "tools": [tool("no-such-signer"), tool("git")]})],
                               critic_script=[self.say({"missed": [], "tools": [tool("no-such-scanner")]})])
        self.run_kind("requirement", rid)
        said = " ".join(g["what"] for g in store.load(self.repo, "requirements", rid)["grants"])
        self.assertTrue("no-such-signer" in said and "no-such-scanner" in said and "git" not in said, said)
        self.assertFalse(requirement._tools([tool("a; rm -rf x")]))

    def test_design_proves_what_it_relies_on(self):
        """设计说靠现有的什么能力，要引得出代码或配置里的原文；拿文档、笔记当证据的，和编出来的，退回。"""
        self.requirement("designing", **{k: v for k, v in self.CONFIRMED.items()})
        for f, body in {"factory/design/x.md": self.CONTRACT, "docs/a.md": "镜像里自带 curl 命令\n", "app/src/Api.java": "String find(long tenantId, String code)\n"}.items():
            store.write_text(self.repo / f, body)
        git(self.repo, "add", "-A")
        git(self.repo, "commit", "-qm", "现有的")
        fake = SimpleNamespace(project=self.repo, target="R-001", wt=self.repo, cfg=config.load(self.repo))
        plan = {"design_doc": "factory/design/x.md", "assumptions": [], "batches": [{"title": "做", "tickets": [self.TICKET]}]}
        flaws = lambda *relies: [f for f in design._plan_flaws(fake, {**plan, "relies": list(relies)}) if "relies" in f]
        real = {"what": "按编码查", "file": "app/src/Api.java:1", "quote": "find(long tenantId, String code)"}
        self.assertEqual(flaws(real), [])
        self.assertIn("没有引的这段原文", flaws({**real, "quote": "findByName(String name)"})[0])
        self.assertIn("证明不了", flaws({"what": "有 curl", "file": "docs/a.md", "quote": "自带 curl 命令"})[0])
        self.assertTrue([f for f in design._plan_flaws(fake, plan) if "relies 是列表" in f])
        lib = self.box / "platform"         # 依赖的代码不在这个仓库里：项目声明了 read 的认，没声明的、那边的文档不认
        store.write_text(lib / "src/Page.java", "enum SortKind { TIME, NUMBER }\n")
        store.write_text(lib / "README.md", "支持任意列排序\n")
        code = {"what": "能按时间排", "file": f"{lib}/src/Page.java:1", "quote": "SortKind { TIME, NUMBER }"}
        self.assertTrue(flaws(code))
        fake.cfg = {**fake.cfg, "read": [str(lib)]}
        self.assertEqual(flaws(code), [])
        self.assertTrue(flaws({**code, "quote": "SortKind { NAME }"}))
        self.assertTrue(flaws({"what": "随便排", "file": f"{lib}/README.md", "quote": "支持任意列排序"}))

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
        big = {"design_doc": "factory/design/R-001.md", "relies": [], "assumptions": [], "batches": [{"title": "全部", "tickets": [{**self.TICKET, "acceptance": ["能列出来" * 300]}] * 5}]}
        good = {"design_doc": "factory/design/R-001.md", "relies": [], "assumptions": [], "batches": [{"title": "后端", "tickets": [self.TICKET, {**self.TICKET, "depends_on": [0]}]},
                                                                  {"title": "收尾", "depends": [0], "tickets": [{**self.TICKET, "allowed_paths": ["other/"]}]}]}
        rid = self.requirement("confirmed", **self.CONFIRMED, architect_script=[[f"put factory/design/R-001.md {self.CONTRACT}", *self.say(big)], self.say(good)])
        store.write_text(self.repo / ".factory/scenarios/R-001.md", "- 打开能看到列表\n")
        self.run_kind("design", rid)
        self.assertEqual(self.lines("calls"), ["architect new", "architect resume"])
        r, b1, b2 = store.load(self.repo, "requirements", rid), store.load(self.repo, "batches", "B-001"), store.load(self.repo, "batches", "B-002")
        self.assertEqual((r["state"], r["worktree"], r["plan"]), ("running", "", None))
        self.assertEqual((b1["state"], b1["final"], b2["depends"], b1["tickets"][1]["depends_on"]), ("waiting", False, ["B-001"], ["B-001-T1"]))
        self.assertIn("按什么排 → 按时间", git(self.remote, "show", "main:factory/requirements/R-001.md"))
        self.assertEqual(git(self.remote, "show", "main:factory/design/R-001.md"), self.CONTRACT + "\n")
        self.run_kind("batch", "B-001")
        self.assertEqual(store.load(self.repo, "batches", "B-001")["state"], "delivered")
        self.assertEqual(self.lines("calls")[2:], ["B-001-T1 new", "B-001-T2 new", "review new scenarios"])

    def one(self, script: list | None = None, **more) -> str:
        """设计成一张工单，返回需求号。script 是这张工单的剧本。"""
        plan = {"design_doc": "factory/design/R-001.md", "relies": [], "assumptions": [], "batches": [{"title": "做", "tickets": [self.TICKET]}]}
        rid = self.requirement("confirmed", **self.CONFIRMED, architect_script=[[f"put factory/design/R-001.md {self.CONTRACT}", *self.say(plan)]], **more)
        self.run_kind("design", rid)
        if script:
            store.change(self.repo, "batches", "B-001", lambda b: b["tickets"][0].update(script=script))
        return rid

    def test_one_ticket_continues_the_design(self):
        """整个需求一张工单做完的：写代码接着设计的会话，另开一份、换成开发的职责；返修时也是。设计的会话不动，花掉的不重复算。"""
        rid = self.one([["put app/src/a.txt 坏"], ["put app/src/a.txt 好"]])
        before = store.load(self.repo, "requirements", rid)["design_session"]
        self.run_kind("batch", "B-001")
        self.assertEqual(self.state("batches", "B-001"), "delivered")
        self.assertEqual(self.lines("calls"), ["architect new", "B-001-T1 resume handed", "B-001-T1 resume handed", "review new"])
        self.assertEqual(store.load(self.repo, "requirements", rid)["design_session"], before)
        self.assertNotEqual(store.load(self.repo, "batches", "B-001")["tickets"][0]["session"], before)
        rows = [r for r in records.rows(self.repo) if r["step"] in ("design", "ticket")]
        self.assertEqual(len({r["cost"] for r in rows}), 1, rows)       # 假命令行每次花一样多

    def test_design_session_gone(self):
        """设计的会话接不上：照常新开一个会话做，不算修过一次，也不停工厂。"""
        self.one()
        (self.box / "gone").touch()
        self.run_kind("batch", "B-001")
        t = store.load(self.repo, "batches", "B-001")["tickets"][0]
        self.assertEqual((self.state("batches", "B-001"), t["attempts"], t["design_session"]), ("delivered", 1, ""))
        self.assertEqual(self.lines("calls"), ["architect new", "B-001-T1 new", "review new"])

    def test_findings_do_not_hand_over(self):
        """整体检查交回来的问题里有验收场景的话：修正的工单不接那个设计会话。"""
        self.one(findings=[{"file": "app/a", "problem": "列表没出来", "violates": "打开能看到列表"}])
        self.assertEqual(store.load(self.repo, "batches", "B-001")["tickets"][0]["design_session"], "")

    def test_same_place_same_batch(self):
        """会改到同一处代码的几批要合成一批，拆成几张都行；只是同一个目录、文档和配置的不算；和中间的批次会互相等的不合。"""
        self.configure(TOML + '[numbers]\n"app/db" = "V"\n')
        j = SimpleNamespace(cfg=config.load(self.repo))
        batch = lambda *paths, n=1, depends=(), chars=100: {"title": "做", "depends": list(depends), "tickets": [{"allowed_paths": list(paths), "acceptance": ["字" * chars]}] * n}
        flaws = lambda *batches: design._apart(j, list(batches), 1000)
        a, b = batch("app/src/A.java", "app/src/B.java"), batch("app/src/B.java")
        self.assertEqual(flaws(a, batch("app/src/C.java")), [])
        self.assertEqual(flaws(batch("app/x.md", "app/x.yml", "app/db/V1.java"), batch("app/x.md", "app/x.yml", "app/db/V1.java")), [])
        said = flaws(a, batch("other/D.java"), b, batch("app/src/"))
        self.assertEqual(len(said), 1)
        self.assertIn("第 0、2、3 批会改到同一处代码（app/src/B.java、app/src），合起来也不大：合成一批", said[0])
        self.assertIn("第 0、1、2、3、4 批", flaws(*[b] * 5)[0])
        self.assertEqual(flaws(batch("app/src/B.java", n=5)), [])                    # 同一处的 5 张小工单放一批：不因为张数多退回
        self.assertEqual(flaws(a, batch("other/D.java", depends=[0]), {**b, "depends": [1]}), [])        # 中间那批等前一批、后一批又等它：合不了，已经有先后

    def test_too_big_batch_is_split(self):
        """一批的活太多要拆开、写先后，拆完不再要求合回去：怎么拆，照着退回的话改一两次就过，不会来回。一张工单的不逼着拆。"""
        j = SimpleNamespace(cfg=config.load(self.repo))
        batch = lambda *chars, depends=(): {"title": "做", "depends": list(depends), "tickets": [{"allowed_paths": ["app/src/B.java"], "acceptance": ["字" * c]} for c in chars]}
        flaws = lambda *batches: design._apart(j, list(batches), 1000)
        said = flaws(batch(400, 400, 400))
        self.assertEqual((len(said), "验收标准合计 1200 字，最多 1000 字" in said[0]), (1, True))
        self.assertEqual(flaws(batch(1200)), [])
        self.assertIn("第 1 批的 depends 写上 0，不同时做", flaws(batch(400, 400), batch(400))[0])
        self.assertEqual(flaws(batch(400, 400), batch(400, depends=[0])), [])
        self.assertIn("第 0、1 批会改到同一处代码", flaws(batch(400), batch(400, depends=[0]), batch(400, depends=[1]))[0])     # 拆得太碎的，合到不超为止
        rng = random.Random(1)
        for _ in range(200):        # 随便怎么分，照退回的话做：该合的合、该写先后的写上，总会过
            now = [batch(*[rng.randint(50, 600)], depends=[d for d in range(i) if rng.random() < .3]) for i in range(rng.randint(2, 7))]
            for b in now:
                b["tickets"][0]["allowed_paths"] = [f"app/src/{rng.randint(1, 3)}.java"]
            for turn in range(9):
                groups, loose, _ = design._together(j.cfg, now, 1000)
                if not groups and not loose:
                    break
                if groups:
                    at = {i: next((g[0] for g in groups if i in g), i) for i in range(len(now))}
                    waits = {n: {at[d] for i in at if at[i] == n for d in now[i]["depends"]} - {n} for n in set(at.values())}
                    order = list(TopologicalSorter(waits).static_order())
                    now = [{"title": "做", "tickets": [t for i in at if at[i] == n for t in now[i]["tickets"]], "depends": sorted(order.index(d) for d in waits[n])} for n in order]
                else:
                    for i, d in loose:
                        now[i]["depends"].append(d)
            self.assertEqual(design._apart(j, now, 1000), [])

    def test_batch_limit_from_own_records(self):
        """一批多大算太大，照项目自己的记录：大到多半超过 4 小时的那一档；没有这样的记录用默认值；写代码慢的项目再按 3 小时收紧。"""
        self.assertEqual(design._room(self.repo), design.USUAL)
        done = [(n * 100, 3600, 60) for n in range(1, 31)]
        with mock.patch.object(records, "sizes", lambda p: done):
            self.assertEqual(design._room(self.repo), design.USUAL)
            done += [(n * 100, 5 * 3600, 60) for n in range(31, 41)]
            self.assertTrue(2500 <= design._room(self.repo) <= 3100)
            done[:] = [(1000, 3600, 5400)] * 10
            self.assertEqual(design._room(self.repo), 2000)
        store.save(self.repo, "batches", "B1", {"id": "B1", "state": "delivered", "tickets": [{"id": "T1", "acceptance": ["能列出来", "好"]}]})
        records.add(self.repo, step="dispatch", batch="B1")
        records.add(self.repo, step="ticket", batch="B1", ticket="T1", ok=False, seconds=600)
        records.add(self.repo, step="rescue", batch="B1", ticket="T1", ok=True, seconds=60)
        records.add(self.repo, step="finish", batch="B1", ok=True, seconds=1)
        self.assertEqual([(w, c) for w, _, c in records.sizes(self.repo)], [(5, 660)])

    def test_design_asks_first(self):
        """设计里要用户定的技术决策，开工前一次进池；答完接着原来的设计会话出批次。"""
        q = {"title": "存哪", "detail": "两种都行", "options": [{"label": "文件", "effect": "简单"}, {"label": "数据库", "effect": "要建表"}],
             "recommend": 0, "basis": "项目已有文档", "source": {"file": "factory.toml", "quote": "[modules.app]"}, "reason": "现在就是文件", "cost": "无", "reversible": True, "costs_money": False, "business": False}
        rid = self.requirement("confirmed", **self.CONFIRMED, architect_script=[self.say({"questions": [q]}), [
            f"put factory/design/R-001.md {self.CONTRACT}", *self.say({"design_doc": "factory/design/R-001.md", "relies": [], "assumptions": [], "batches": [{"title": "做", "tickets": [self.TICKET]}]})]])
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
        plan = {"design_doc": "factory/design/R-001.md", "relies": [], "assumptions": [], "batches": [{"title": "做", "tickets": [self.TICKET]}]}
        rid = self.requirement("confirmed", **self.CONFIRMED, architect_script=[[f"put factory/design/R-001.md {self.CONTRACT}", *self.say(plan)]] * 2)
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

    def test_withdraw_while_working(self):
        """正在设计的也能撤回：会话停掉，工作间交还，回到待确认，不算失联、不再派；正在分析的撤回就是不做了。停在问题上的，问题一起关掉。"""
        plan = {"design_doc": "factory/design/R-001.md", "relies": [], "assumptions": [], "batches": [{"title": "做", "tickets": [self.TICKET]}]}

        def stopped(kind: str, state: str, **more) -> None:
            (self.box / "pid").unlink(missing_ok=True)
            rid = self.requirement(state, **more)
            p, end = self.start(job.new(self.repo, kind, rid)), time.time() + 60
            while not (self.box / "pid").exists():
                self.assertLess(time.time(), end)
                time.sleep(0.1)
            self.assertTrue(requirement.can_withdraw(self.repo, store.load(self.repo, "requirements", rid)))
            requirement.withdraw(self.repo, rid)
            p.wait(20)
            self.assertFalse(watchdog.alive(int((self.box / "pid").read_text())))
            self.assertEqual(watchdog.sweep(self.repo), [])
        stopped("design", "confirmed", **self.CONFIRMED, architect_script=[["put factory/design/half.md 半截", "hang"], [f"put factory/design/R-001.md {self.CONTRACT}", *self.say(plan)]])
        r = store.load(self.repo, "requirements", "R-001")
        self.assertEqual((r["state"], r["worktree"], r.get("strikes", 0), scheduler._wanted(self.repo)), ("pending", "", 0, []))
        requirement.confirm(self.repo, "R-001", ["按名字"])
        self.run_kind("design", "R-001")
        self.assertEqual((self.state("requirements", "R-001"), self.state("batches", "B-001")), ("running", "waiting"))
        self.assertNotEqual(engine_git.sh(self.remote, "cat-file", "-e", "main:factory/design/half.md")[0], 0)

        stopped("requirement", "new", requirement_script=[["hang"]])
        self.assertEqual((self.state("requirements", "R-001"), scheduler._wanted(self.repo)), ("withdrawn", []))

        self.requirement("held", resume_as="confirmed", **self.CONFIRMED)
        store.change(self.repo, "batches", "B-001", {"state": "withdrawn"})
        questions.hold(self.repo, questions.Stuck("不清楚"), requirement="R-001")
        requirement.withdraw(self.repo, "R-001")
        self.assertEqual((self.state("requirements", "R-001"), questions.waiting(self.repo)), ("pending", []))

    def test_apply_decision(self):
        """用户的回答要改东西的：没做的工单直接改，另补一张修正工单，然后这一批回到就绪。"""
        q = {"title": "t", "detail": "d", "options": [{"label": "改", "effect": "e", "change": True}], "recommend": 0, "basis": "模型自己的判断",
             "reason": "r", "cost": "c", "reversible": True, "costs_money": False, "business": False}
        self.batch(ticket("T1"), architect_script=[self.say({"tickets": [{**self.TICKET, "id": "T1", "title": "改过的", "depends_on": []}, {**self.TICKET, "depends_on": []}]})])
        store.change(self.repo, "batches", "B1", {"state": "held", "review": {"blocking": [{"problem": "照旧内容提的"}], "head": "x", "round": 3}})
        questions.answer(self.repo, questions.ask(self.repo, q, batch="B1"), 0)
        self.assertEqual(store.load(self.repo, "batches", "B1")["state"], "held")          # 要改的先不放开
        self.assertEqual(store.load(self.repo, "batches", "B1")["review"], {"head": "x"})  # 照旧内容提的评审意见作废
        self.run_kind("apply", "B1")
        b = store.load(self.repo, "batches", "B1")
        self.assertEqual((b["state"], [t["title"] for t in b["tickets"]], "pending_change" in b), ("ready", ["改过的", "写列表"], False))

    def test_apply_changes_other_batches(self):
        """决定牵动别的批次的一并改：没开工的批次补工单、改先后，自己改成多等一批的先不开工；开了工的、别的需求的、互相等的不收。"""
        q = {"title": "t", "detail": "d", "options": [{"label": "挪到另一批", "effect": "e", "change": True}], "recommend": 0, "basis": "模型自己的判断",
             "reason": "r", "cost": "c", "reversible": True, "costs_money": False, "business": False}
        self.batch(ticket("B1-T1"), requirement="R-001", architect_script=[self.say({"tickets": [], "depends": ["B2"], "others": [
            {"batch": "B2", "tickets": [{**self.TICKET, "depends_on": []}, {"id": "B2-T1", "depends_on": [0]}]}]})])
        other = lambda bid, **more: store.save(self.repo, "batches", bid, {"id": bid, "title": bid, "state": "waiting", "requirement": "R-001", "tickets": [ticket(f"{bid}-T1")], **more})
        other("B2"), other("B3", state="running"), other("B4", requirement="R-002"), other("B5", depends=["B1"])
        store.change(self.repo, "batches", "B1", {"state": "held"})
        questions.answer(self.repo, questions.ask(self.repo, q, batch="B1"), 0)
        self.run_kind("apply", "B1")
        b1, b2 = (store.load(self.repo, "batches", i) for i in ("B1", "B2"))
        self.assertEqual((b1["state"], b1["depends"], "pending_change" in b1), ("waiting", ["B2"], False))
        self.assertEqual([(t["id"], t["depends_on"]) for t in b2["tickets"]], [("B2-T1", ["B2-T2"]), ("B2-T2", [])])
        here = SimpleNamespace(project=self.repo, wt=self.repo, cfg=config.load(self.repo), target="B1")
        flaws = lambda d: "".join(design._others_flaws(here, b1, d))
        self.assertEqual(flaws({"depends": ["B2"]}), "")
        self.assertIn("B3", flaws({"others": [{"batch": "B3"}]}))
        self.assertIn("B4", flaws({"others": [{"batch": "B4"}]}))
        self.assertIn("B9", flaws({"depends": ["B9"]}))
        self.assertIn("互相等", flaws({"depends": ["B5"]}))

    def test_fix_first(self):
        """选了“先另做一个修复”的：自动提成一条需求，批次等它交付再放开；断了重来不重复提；撤回了也放开；写编号的等已有的那条。"""
        q = {"title": "登记文件缺字段", "detail": "主分支上本来就缺", "options": [{"label": "先单独修", "effect": "修好再接着做", "first": "补齐登记文件的 name"}, {"label": "顺手改", "effect": "e"}],
             "recommend": 0, "basis": "模型自己的判断", "reason": "r", "cost": "c", "reversible": True, "costs_money": False, "business": False}
        self.assertIn("first", questions.flaws({**q, "options": [{"label": "a", "effect": "e", "first": ["x"]}]})[0])
        self.assertIn("R-999", questions.flaws({**q, "options": [{"label": "a", "effect": "e", "first": "R-999"}]}, self.repo)[0])
        batch = lambda: store.load(self.repo, "batches", "B1")
        wanted = lambda: [t for k, t in scheduler._wanted(self.repo) if k in ("batch", "apply")]
        store.save(self.repo, "batches", "B1", {"id": "B1", "state": "held", "tickets": [], "requirement": ""})
        done = questions.answer(self.repo, questions.ask(self.repo, q, batch="B1"), 0, "只补名字")
        questions._apply(self.repo, done)
        made = store.every(self.repo, "requirements")
        self.assertEqual((len(made), made[0]["state"], batch()["state"], batch()["after"]), (1, "new", "waiting", [made[0]["id"]]))
        self.assertTrue("补齐登记文件的 name" in made[0]["text"] and "只补名字" in made[0]["text"])
        self.assertIn(made[0]["id"], batch()["note"])
        self.assertEqual(wanted(), [])
        store.change(self.repo, "requirements", made[0]["id"], {"state": "delivered"})
        self.assertEqual((wanted(), batch()["state"], batch()["note"], batch()["behind"]), (["B1"], "ready", "", True))

        store.save(self.repo, "requirements", "R-050", {"id": "R-050", "state": "confirmed", "text": "x"})       # 已经有人在修；这一项还要改工单
        store.change(self.repo, "batches", "B1", {"state": "held"})
        self.assertIn("also", questions.flaws({**q, "options": [{"label": "a", "effect": "e", "first": "x", "also": "y"}]})[0])
        also = {**q, "options": [{"label": "等它", "effect": "e", "first": "R-050", "change": True}]}
        questions.answer(self.repo, questions.ask(self.repo, also, batch="B1"), 0)
        self.assertEqual((len(store.every(self.repo, "requirements")), wanted()), (2, []))
        store.change(self.repo, "requirements", "R-050", {"state": "withdrawn"})
        self.assertEqual((wanted(), [k for k, t in scheduler._wanted(self.repo) if t == "B1"]), (["B1"], ["apply"]))

        store.save(self.repo, "requirements", "R-060", {"id": "R-060", "state": "held", "resume_as": "confirmed", "text": "x"})      # 设计阶段的问题一样
        questions.answer(self.repo, questions.ask(self.repo, q, requirement="R-060"), 0)
        self.assertNotIn(("design", "R-060"), scheduler._wanted(self.repo))
        store.change(self.repo, "requirements", store.load(self.repo, "requirements", "R-060")["after"][0], {"state": "delivered"})
        self.assertIn(("design", "R-060"), scheduler._wanted(self.repo))

    def test_apply_orders_old_after_new(self):
        """落实决定时补的新工单，没做的旧工单可以等它；没写明的打回，写错的、互相等的不收。"""
        old = [{"id": "B-001-T1", "status": "done", "depends_on": []}, {"id": "B-001-T2", "status": "doing", "depends_on": ["B-001-T1"]},
               {"id": "B-001-T3", "status": "todo", "depends_on": ["B-001-T2"]}]
        new = {"title": "补的", "depends_on": []}
        self.assertEqual(len(design._order_flaws("B-001", old, [new])), 2)                                       # T2、T3 都没说要不要等
        self.assertEqual(design._order_flaws("B-001", old, [{"id": "B-001-T2", "title": "只改名"}]), [])            # 没补新的，不用说
        given = [new, {"id": "B-001-T2", "depends_on": ["B-001-T1", 0]}, {"id": "B-001-T3", "depends_on": ["B-001-T2"]}]
        self.assertEqual(design._order_flaws("B-001", old, given), [])
        self.assertEqual(design._order("B-001", old, given), {"B-001-T1": [], "B-001-T2": ["B-001-T1", "B-001-T4"], "B-001-T3": ["B-001-T2"], "B-001-T4": []})
        self.assertIn("互相等", design._order_flaws("B-001", old, [{**new, "depends_on": ["B-001-T3"]}, *given[1:]])[0])
        self.assertIn("B-009-T1", design._order_flaws("B-001", old, [{**new, "depends_on": ["B-009-T1"]}, *given[1:]])[0])

        q = {"title": "t", "detail": "d", "options": [{"label": "改", "effect": "e", "change": True}], "recommend": 0, "basis": "模型自己的判断",
             "reason": "r", "cost": "c", "reversible": True, "costs_money": False, "business": False}
        self.batch(ticket("B1-T1"), architect_script=[self.say({"tickets": [{**self.TICKET, "depends_on": []}, {"id": "B1-T1", "depends_on": [0]}]})])
        store.change(self.repo, "batches", "B1", {"state": "held"})
        questions.answer(self.repo, questions.ask(self.repo, q, batch="B1"), 0)
        self.run_kind("apply", "B1")
        b = store.load(self.repo, "batches", "B1")
        self.assertEqual((b["state"], [(t["id"], t["title"], t["depends_on"]) for t in b["tickets"]]),
                         ("ready", [("B1-T1", "工单 B1-T1", ["B1-T2"]), ("B1-T2", "写列表", [])]))

    def test_apply_keeps_acceptance(self):
        """落实决定时改已有的工单：没提到的验收标准一条不丢，去掉的要写第几条和理由；不用做的工单能删，新工单不撞号。"""
        old = {"id": "B1", "tickets": [{**ticket(f"B1-T{n}"), "acceptance": ["甲", "乙", "丙"], "depends_on": [f"B1-T{n - 1}"] if n > 1 else []} for n in (1, 2, 3)]}
        for t in old["tickets"]:
            t["status"] = "todo"
        b = copy.deepcopy(old)
        design._merge(b, [{"id": "B1-T1", "acceptance": ["丁", "甲"], "drop": [{"n": 2, "why": "并到丁"}]}], ["B1-T2"])
        self.assertEqual([(t["id"], t["acceptance"], t["depends_on"]) for t in b["tickets"]], [("B1-T1", ["甲", "丙", "丁"], []), ("B1-T3", ["甲", "乙", "丙"], [])])
        design._merge(b, [{**self.TICKET, "depends_on": []}])
        self.assertEqual([t["id"] for t in b["tickets"]], ["B1-T1", "B1-T3", "B1-T4"])
        job = SimpleNamespace(project=self.repo, cfg=config.load(self.repo))
        flaws = lambda given, remove=None: "".join(design._given_flaws(job, old, given, remove=remove))
        self.assertIn("drop 每项写 n", flaws([{"id": "B1-T1", "drop": [{"n": 4, "why": "x"}]}]))
        self.assertIn("drop 每项写 n", flaws([{"id": "B1-T1", "drop": [{"n": 1}]}]))
        self.assertIn("至少一条 acceptance", flaws([{"id": "B1-T1", "drop": [{"n": n, "why": "x"} for n in (1, 2, 3)]}]))
        self.assertIn("又改又删", flaws([{"id": "B1-T1", "title": "改"}], ["B1-T1"]))
        self.assertIn("remove 只写", flaws([], ["B1-T9"]))
        self.assertIn("全删了", flaws([], ["B1-T1", "B1-T2", "B1-T3"]))
        self.assertIn("2. 乙", design._shown(old["tickets"]))

    def test_whole_check(self):
        """多批次的需求全部合入后整体检查一次：有问题的交回设计出修正批次。"""
        found = {"blocking": [{"file": "factory.toml", "problem": "两批各写了一份", "violates": "R-001.S1"}]}
        rid = self.requirement("checking", **self.CONFIRMED, base=git(self.repo, "rev-parse", "main").strip(), review_script=[self.say(found)])
        store.write_text(self.repo / ".factory/scenarios/R-001.md", "- 打开能看到列表\n")
        self.run_kind("check", rid)
        r = store.load(self.repo, "requirements", rid)
        self.assertEqual((r["state"], r["findings"][0]["problem"], r["checks"]), ("confirmed", "两批各写了一份", 1))

    def test_whole_check_continues_from_last_time(self):
        """整体检查修完再查：上次核对过、引的文件没动过的场景不重看；查重复只列这个需求上次以后改的文件，别的需求改的不列。"""
        def put(path, text, message):
            store.write_text(self.repo / path, text)
            git(self.repo, "add", "-A", "--", path)
            git(self.repo, "commit", "-qm", message)
        base = git(self.repo, "rev-parse", "HEAD").strip()
        put("app/src/one.test.js", "第一批写的一行\n", "B1-T1: 第一批")
        put("app/src/two.txt", "第二批写的一行\n", "B2: 改评审指出的问题")
        put("app/src/far.txt", "别的需求写的\n", "B10-T1: 别的需求")
        for key, req in (("B1", "R-001"), ("B2", "R-001"), ("B10", "R-009")):
            store.save(self.repo, "batches", key, {"id": key, "requirement": req, "state": "delivered", "tickets": []})
        rid = self.requirement("checking", **self.CONFIRMED, base=base)
        store.write_text(self.repo / ".factory/scenarios/R-001.md", "- 第一条\n- 第二条\n- 第三条\n")
        job = SimpleNamespace(project=self.repo, wt=self.repo, cfg=config.load(self.repo), target=rid, id="J-1")
        bad = {"file": "app/src/two.txt", "problem": "两批各写了一份", "violates": "R-001.S2"}
        proofs = {"R-001.S1": [{"file": "app/src/one.test.js", "quote": "第一批写的一行"}], "R-001.S3": [{"file": "app/src/two.txt", "quote": "第二批写的一行"}]}
        asked = []
        said = iter([{"blocking": [bad], "checked": proofs}, {"blocking": [], "checked": {}}])
        with mock.patch.object(review, "_verdict", side_effect=lambda job, prompt, resume, step, name, runs, items, held, *a: asked.append((prompt, set(held))) or (next(said), "s", "")):
            review.check(job)
            put("app/src/two.txt", "修过的一行\n", "B2-T1: 修正")
            put("app/src/far.txt", "别的需求又写的\n", "B10-T1: 别的需求")
            review.check(job)
        self.assertEqual([held for _, held in asked], [set(), {"R-001.S1"}])
        self.assertIn("- app/src/one.test.js\n- app/src/two.txt", asked[0][0])
        self.assertNotIn("两批各写了一份", asked[0][0])
        self.assertIn("两批各写了一份", asked[1][0])
        self.assertIn("- app/src/two.txt", asked[1][0])
        self.assertNotIn("- app/src/one.test.js", asked[1][0])
        self.assertNotIn("far.txt", asked[0][0] + asked[1][0])
        self.assertEqual(self.state("requirements", rid), "delivered")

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
        plan = {"design_doc": "factory/design/R-001.md", "relies": [], "assumptions": [], "batches": [{"title": "做", "tickets": [{**self.TICKET, "covers": ["C1"]}]}]}
        rid = requirement.submit(self.repo, "加一个列表")
        store.change(self.repo, "requirements", rid, {"requirement_script": [self.say(self.FOUND)],
                                                      "architect_script": [[f"put factory/design/R-001.md {self.CONTRACT}", *self.say(plan)]]})
        self.drive(lambda: self.state("requirements", rid) == "pending", "需求进待确认池")
        self.assertEqual(scheduler.tick(self.repo, 1), [])                          # 没确认：什么都不派
        requirement.confirm(self.repo, rid, [])
        self.drive(lambda: self.state("requirements", rid) == "delivered", "需求交付")
        self.assertEqual([j["kind"] for j in store.every(self.repo, "jobs")], ["requirement", "design", "batch"])
        self.assertEqual(self.lines("calls"), ["requirement new", "critic new scenarios", "architect new", "B-001-T1 resume handed", "review new scenarios"])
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

    def test_waiting_for_the_copy_of_main_is_not_silence(self):
        """对照主分支的工作间别人正用着：算在排队，过了期限也不当失联停掉；轮到了接着做，期限重新算。"""
        key = store.create(self.repo, "jobs", "J", {"kind": "batch", "target": "B-1", "state": "running", "holds_slot": True, "pid": os.getpid(), "deadline": time.time() - 1})
        now, seen = lambda: store.load(self.repo, "jobs", key), []

        def use() -> None:
            gate._on_main(self.repo, "main", lambda old, cfg: seen.append(1), key)
        user = threading.Thread(target=use)
        with store.locked(self.repo / ".factory/worktrees/.baseline"):
            user.start()
            until(lambda: now().get("waiting_since"))
            self.assertEqual((watchdog.sweep(self.repo), now()["state"], now()["holds_slot"], seen), ([], "running", False, []))
        user.join(30)
        self.assertEqual((seen, now()["waiting_since"], now()["holds_slot"], now()["deadline"] > time.time()), ([1], 0, True, True))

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
        plan = {"design_doc": "factory/design/R-001.md", "relies": [], "assumptions": [], "stop": ["B-001"], "revise": [{"batch": "B-002", "tickets": [{**self.TICKET, "title": "改后的"}]}],
                "batches": [{"title": "新的", "depends": ["B-001"], "tickets": [self.TICKET]}]}
        rid = self.requirement("confirmed", **self.CONFIRMED, architect_script=[[f"put factory/design/R-001.md {self.CONTRACT}", *self.say(plan)]])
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
                "reason": "r", "cost": "c", "reversible": True, "costs_money": False, "business": False}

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

    def branch(self, *commits: dict[str, str]) -> Path:
        """工作间里的一批，一项一笔提交；随后主分支改了 list.txt 的同一行。"""
        wt = self.repo / ".factory/worktrees/W1"
        git(self.repo, "worktree", "add", "-q", "-b", "factory/B1", str(wt), "main")
        for where, rows in ((wt, commits), (self.repo, ({"app/src/list.txt": "主分支改的\n"},))):
            for n, files in enumerate(rows, 1):
                for f, text in files.items():
                    (where / f).write_text(text)
                git(where, "add", "-A", "app")
                git(where, "commit", "-qm", f"第 {n} 笔")
        return wt

    def test_conflict_leaves_lane_at_once(self):
        """合过冲突的反正要先复审：不占着合入通道先验一遍，评审结论当场作废。"""
        engine_git.hide_state(self.repo)
        store.save(self.repo, "batches", "B1", {"id": "B1", "state": "running", "tickets": [], "touched": ["app/src/list.txt"], "review": {"passed": True, "passed_head": "x"}})
        j = job.Job(self.repo, job.new(self.repo, "batch", "B1"))
        j.wt, j.cfg, broken = self.repo, config.load(self.repo), []
        ran, deliver._gate = deliver._gate, lambda *a, **k: self.fail("不该先验")
        self.addCleanup(lambda: setattr(deliver, "_gate", ran))
        self.assertFalse(deliver._rebased(j, "main", set(), broken))
        self.assertEqual((broken, store.load(self.repo, "batches", "B1")["review"]), ([], {"passed_head": "x"}))

    def test_config_reloaded_after_landing_rebase(self):
        """排队合入时别的批次在主分支上登记过依赖：变基后照新配置来，不把已经登记的再登记一遍（空改动提交不了，整批卡住）。"""
        toml = 'main = "main"\ndiscover = "cat found.json"\n[modules.app]\npath = "app"\ntest = "x"\n[modules.lib]\npath = "lib"\ntest = "x"\n'
        found = {"a": {"path": "app", "deps": ["l"]}, "l": {"path": "lib", "deps": []}}
        self.configure(toml, **{"found.json": json.dumps(found), "lib/pom.xml": "old"})
        engine_git.hide_state(self.repo)
        wt = self.repo / ".factory/worktrees/W1"
        git(self.repo, "worktree", "add", "-q", "-b", "factory/B1", str(wt), "main")
        (wt / "lib/pom.xml").write_text("new")
        git(wt, "commit", "-qam", "本批")
        store.save(self.repo, "batches", "B1", {"id": "B1", "state": "running", "tickets": []})
        j = SimpleNamespace(project=self.repo, wt=wt, cfg=config.load(wt), id="", target="B1", kind="batch", beat=lambda *a, **k: None)
        self.configure(config.with_deps(toml, {"app": ["lib"]}))
        self.assertFalse(deliver.land(j, lambda base, built: False)[0])
        deliver.add_deps(j)
        self.assertEqual((j.cfg["modules"]["app"]["deps"], git(wt, "rev-list", "--count", "main..HEAD").strip()), (["lib"], "1"))

    def test_same_conflict_resolved_once(self):
        """几笔提交反复改同一处的，只合一遍，看到的是最后的样子；前后不相干的提交照旧分开。"""
        listed, seen = "app/src/list.txt", []
        wt = self.branch({"app/src/a.txt": "a\n"}, {listed: "旧样子\n"}, {"app/src/b.txt": "b\n"}, {listed: "新样子\n"}, {"app/src/c.txt": "c\n"})

        def resolve(files: list[str]) -> str:
            seen.append((files, (wt / listed).read_text()))
            (wt / listed).write_text("合好的\n")
            git(wt, "add", listed)
            return ""
        self.assertEqual(engine_git.rebase(wt, "main", resolve, fold=True), "")
        self.assertEqual((len(seen), "新样子" in seen[0][1], "旧样子" in seen[0][1], seen[0][0]), (1, True, False, [listed]))
        self.assertEqual(git(wt, "log", "--reverse", "--format=%s", "main..HEAD").splitlines(), ["第 1 笔", "第 2 笔", "第 5 笔"])
        self.assertEqual(git(wt, "log", "-1", "--format=%b", "HEAD~1").split("\n")[:2], ["第 3 笔", "第 4 笔"])      # 并掉的几笔写在说明里
        self.assertEqual([(wt / f"app/src/{x}").read_text() for x in ("a.txt", "b.txt", "c.txt", "list.txt")], ["a\n", "b\n", "c\n", "合好的\n"])
        self.assertEqual(git(wt, "status", "--porcelain"), "")

    def test_failed_conflict_keeps_commits(self):
        """并过以后还是没合成的：退回变基前，原来那几笔提交一笔不少。"""
        wt = self.branch({"app/src/list.txt": "旧样子\n"}, {"app/src/list.txt": "新样子\n"})
        tip = git(wt, "rev-parse", "HEAD")
        self.assertEqual(engine_git.rebase(wt, "main", lambda files: "合不了", fold=True), "合不了")
        self.assertEqual((git(wt, "rev-parse", "HEAD"), git(wt, "rev-parse", "factory/B1"), git(wt, "status", "--porcelain")), (tip, tip, ""))

    def test_unfinished_batch_keeps_commits(self):
        """没做完的批次跟上主分支：按提交认进度，不并。"""
        wt = self.branch({"app/src/list.txt": "旧样子\n"}, {"app/src/list.txt": "新样子\n"})
        n = []

        def resolve(files: list[str]) -> str:
            n.append(1)
            (wt / files[0]).write_text(f"合好的 {len(n)}\n")
            git(wt, "add", *files)
            return ""
        self.assertEqual(engine_git.rebase(wt, "main", resolve), "")
        self.assertEqual((len(n), len(git(wt, "log", "--format=%s", "main..HEAD").splitlines())), (2, 2))

    def test_main_moves_while_verifying(self):
        """再验的那几分钟里有人往本地主分支提交了：不推，重新变基再验，推上去的和本地合进来的是同一个提交，远程和本地不分叉。"""
        wt = self.repo / ".factory/worktrees/W1"
        git(self.repo, "worktree", "add", "-q", "-b", "factory/B1", str(wt), "main")
        (wt / "app/src/b.txt").write_text("好\n")
        git(wt, "add", "-A")
        git(wt, "commit", "-qm", "B1")
        rounds = []

        def verified(base: str, built: set[str]) -> bool:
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

    def test_papers_do_not_wait(self):
        """别的批次正在再验：只改工厂文档的不等它，直接合入；那一批验完再变基一次就能合，进来几次文档都不算重来次数。改了代码的照旧排队。"""
        cfg, landed = config.load(self.repo), []

        def job_(key: str, path: str):
            wt = self.repo / f".factory/worktrees/{key}"
            git(self.repo, "worktree", "add", "-q", "-b", f"factory/{key}", str(wt), "main")
            (wt / path).parent.mkdir(parents=True, exist_ok=True)
            (wt / path).write_text(f"{key}\n")
            git(wt, "add", "-A")
            git(wt, "commit", "-qm", key)
            return type("J", (), {"cfg": cfg, "target": key, "wt": wt, "project": self.repo, "id": "", "kind": "batch",
                                  "beat": lambda self, *a, **k: None})()
        code, other = job_("B1", "app/src/b.txt"), job_("B2", "app/src/c.txt")
        waiting = threading.Thread(target=lambda: landed.append(deliver.land(other)[0]))

        def verified(base: str, built: set[str]) -> bool:
            n = len(rounds)
            rounds.append(base)
            if not n:
                waiting.start()
            if n <= deliver.PUSHES:
                done = []
                t = threading.Thread(target=lambda: done.append(deliver.land(job_(f"R{n}", f"factory/design/{n}.md"))[0]), daemon=True)
                t.start()
                t.join(20)
                self.assertEqual((done, landed), ([True], []))
            return True
        rounds = []
        self.assertEqual(deliver.land(code, verified)[:2], (True, ""))
        waiting.join(20)
        self.assertEqual((len(rounds), landed), (deliver.PUSHES + 2, [True]))
        self.assertEqual(git(self.repo, "log", "--format=%s", "-6", "main").splitlines(), ["B2", "B1", "R3", "R2", "R1", "R0"])
        self.assertEqual(git(self.repo, "rev-parse", "main"), git(self.remote, "rev-parse", "main"))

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
        found = self.say({"blocking": [{"ticket": "T1", "file": "app/src/a.txt", "problem": "不对", "violates": "T1.1"}]})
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
        plan = {"design_doc": "factory/design/R-001.md", "relies": [], "assumptions": [], "stamp": "s", "batches": [{"title": "做", "tickets": [self.TICKET]}]}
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

    def configure(self, toml: str, **files: str) -> None:
        for path, text in {**files, "factory.toml": toml}.items():
            (self.repo / path).parent.mkdir(parents=True, exist_ok=True)
            (self.repo / path).write_text(text)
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
        """工单改到被依赖的模块：工单门禁把直接依赖它、又用到了改动的模块编译一遍（接口改坏了当场拦住），不跑它们的测试；改回通过过的内容不重新构建。"""
        (self.repo / ".gitignore").write_text(".factory/\n")
        (self.repo / "lib").mkdir()
        (self.repo / "lib/a.txt").write_text("库\n")
        (self.repo / "app/src/use.sh").write_text("cat ../lib/a.txt\n")
        self.configure(TOML + 'build = \'echo app >> "$BOX/builds"\'\ndeps = ["lib"]\n\n[modules.lib]\npath = "lib"\n'
                       'build = \'echo lib >> "$BOX/builds"\'\ntest = \'echo lib >> "$BOX/runs"\'\n')
        (self.repo / "lib/a.txt").write_text("库改了\n")
        self.assertTrue(gate.check(self.repo, self.repo, {"lib/a.txt"})[0])
        self.assertEqual((self.lines("builds"), self.lines("runs")), (["lib", "app"], ["lib"]))
        (self.repo / "lib/a.txt").write_text("库\n新加一行\n")
        self.assertTrue(gate.check(self.repo, self.repo, {"lib/a.txt"})[0])
        self.assertEqual(self.lines("builds"), ["lib", "app"] * 2)
        (self.repo / "lib/a.txt").write_text("库改了\n")           # 改回通过过的内容：产物没了也不用再构建
        self.assertTrue(gate.check(self.repo, self.repo, {"lib/a.txt"})[0])
        self.assertEqual(self.lines("builds"), ["lib", "app"] * 2)
        (self.repo / "app/src/a.txt").write_text("好\n")          # 有要真跑的用到它：先构建出来
        self.assertTrue(gate.check(self.repo, self.repo, {"app/src/a.txt"})[0])
        self.assertEqual(self.lines("builds"), ["lib", "app"] * 3)

    def test_ticket_gate_only_compiles(self):
        """构建命令分 FACTORY_ROLE 的：工单门禁对下游只编译（upstream），整批再完整构建、验它们；只编译过不算它们自己通过。
        已经编译好的下游夹在中间，不把要验的切成几次调用。"""
        mods = {"lib": [], "a": ["lib"], "b": ["a", "lib"]}
        self.configure('main = "main"\n[together]\nbuild = "bash build.sh"\n' + "".join(
            f'[modules.{n}]\npath = "{n}"\ndeps = {d}\nbuild = "bash ../build.sh"\ntest = "true"\n' for n, d in mods.items()),
            **{"build.sh": 'echo "$FACTORY_ROLE ${FACTORY_MODULES:-$FACTORY_MODULE}" >> "$BOX/builds"\n', "lib/rates.txt": "1\n", "a/use.sh": "cat ../lib/rates.txt\n", "b/use.sh": "cat ../lib/rates.txt\n"})
        engine_git.hide_state(self.repo)
        (self.repo / "lib/rates.txt").write_text("2\n")
        for _ in range(2):      # 第二次内容没变，都不用重来
            self.assertTrue(gate.check(self.repo, self.repo, {"lib/rates.txt"})[0])
        self.assertEqual(self.lines("builds"), ["verify lib", "upstream a b"])
        self.assertTrue(gate.check(self.repo, self.repo, {"lib/rates.txt"}, whole=True)[0])
        self.assertEqual(self.lines("builds")[2:], ["verify a b"])

    def test_failure_comes_before_dependents(self):
        """改到的模块自己没过：当场交出报错，不先去编译下游；改好了再编译。"""
        self.configure(TOML + 'build = \'echo app >> "$BOX/builds"\'\ndeps = ["lib"]\n\n[modules.lib]\npath = "lib"\n'
                       'build = \'echo lib >> "$BOX/builds"\'\ntest = "! grep -q 坏 a.txt"\n', **{"lib/a.txt": "库\n", "app/src/use.sh": "cat ../lib/a.txt\n", ".gitignore": ".factory/\n"})
        (self.repo / "lib/a.txt").write_text("坏\n")
        ok, text = gate.check(self.repo, self.repo, {"lib/a.txt"})
        self.assertEqual((ok, "先不编译下游" in text, self.lines("builds")), (False, True, ["lib"]), text)
        (self.repo / "lib/a.txt").write_text("好\n")
        self.assertTrue(gate.check(self.repo, self.repo, {"lib/a.txt"})[0])
        self.assertEqual(self.lines("builds"), ["lib", "lib", "app"])

    def test_documents_do_not_reach_dependents(self):
        """顺带改了文档：文档里提到、声明的名字不拿去搜下游；声明成模块输入的文档照样算。"""
        toml = TOML + 'build = \'echo app >> "$BOX/builds"\'\ndeps = ["lib"]\n\n[modules.lib]\npath = "lib"\ntest = "true"\n'
        files = {"lib/Money.java": "class Money {}\n", "docs/guide.md": "旧\n", "app/src/use.sh": "Order\n"}
        self.configure(toml, **files)
        (self.repo / "lib/Money.java").write_text("class Money { int a; }\n")
        (self.repo / "docs/guide.md").write_text("class Order\n")
        self.assertTrue(gate.check(self.repo, self.repo, {"lib/Money.java", "docs/guide.md"})[0])
        self.assertEqual(self.lines("builds"), [])
        self.configure(toml + 'inputs = ["docs/guide.md"]\n')
        self.assertTrue(gate.check(self.repo, self.repo, {"docs/guide.md"})[0])
        self.assertEqual(self.lines("builds"), ["app"])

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

    def test_cases_retired_on_main_are_not_lost(self):
        """清单是上次每日检查的：之后主分支自己去掉的用例，不能怪到这一批头上、要它恢复；主分支上还在的照样拦。"""
        self.configure('main = "main"\n[modules.app]\npath = "app"\ntest = "true"\n', **{"app/tests/ATest.java": "void keeps() {}\nvoid leaves() {}\n"})
        store.write_json(build._baseline(self.repo, "app"), {f"x.ATest#{c}": "passed" for c in ("keeps", "leaves", "leaves(int)[1]", "made up")})
        lost = lambda: build._lost(self.repo, "app", {"x.ATest#other": "passed"}, [])
        self.assertEqual(len(lost()), 4)
        (self.repo / "app/tests/ATest.java").write_text("void keeps() {}\n")
        self.assertEqual(len(lost()), 4)            # 只在工作区里删了、主分支上还有：照样算少
        git(self.repo, "commit", "-qam", "正当地去掉一个")
        self.assertEqual(lost(), ["x.ATest#keeps", "x.ATest#made up"])      # 名字从没在源码里出现过的认不出，照样拦
        (self.repo / "app/tests/BTest.java").write_text("void leaves() {}\nvoid keeps() {}\n")
        git(self.repo, "add", "-A")
        git(self.repo, "commit", "-qm", "另一个测试类里有同名的用例")
        self.assertEqual(lost(), ["x.ATest#keeps", "x.ATest#made up"])      # 只看它自己的测试文件：别处同名的不算它还在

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

    def test_upstream_cases_keep_downstream(self):
        """改上游自己的测试用例，下游的指纹不变、它自己的变；改测试的工具、基类、数据，和主代码里名字像测试的，下游照样重来。
        检查别的模块的模块（checks）看得到上游的测试，也重来。"""
        case = ("lib/src/test/ATest.java", "lib/tests/test_a.py", "lib/a_test.go", "lib/src/a.spec.ts")
        used = ("lib/src/main/SliceTest.java", "lib/src/main/test/SliceTest.java", "lib/src/test/BaseTest.java", "lib/tests/test_utils.py", "lib/tests/conftest.py",
                "lib/tests/data.json", "lib/ab_test.py", "lib/src/a.ts")
        module = lambda n, deps, more="": f'\n[modules.{n}]\npath = "{n}"\ndeps = {deps}\ntest = "true"\n{more}'
        self.configure('main = "main"\n' + module("lib", []) + module("mid", ["lib"]) + module("web", ["mid"]) + module("rules", ["mid"], "checks = true\n"),
                       **{f: "1\n" for f in (*case, *used, "mid/a", "web/a", "rules/a")})
        cfg = config.load(self.repo)
        prints = lambda: [build.fingerprint(self.repo, cfg, n, "test") for n in ("lib", "mid", "web", "rules")]
        for f in case + used:
            before = prints()
            (self.repo / f).write_text("2\n")
            self.assertEqual([a != b for a, b in zip(prints(), before)], [True, f in used, f in used, True], f)

    def test_stray_tests(self):
        """没登记成模块的工程自己的测试：不进任何模块的指纹，整批门禁不问范围，说明白没验。它的主代码、构建清单，
        下面还有登记了的模块的父目录的测试，整个单元就是测试工具的，都照旧算影响全部；声明成 inputs 的照声明算。"""
        test, kept = "demo/src/test/java/ATest.java", ("demo/src/main/java/A.java", "demo/pom.xml", "group/src/test/Base.java", "tests/util.js", "conftest.py")
        toml = TOML + '\n[modules.lib]\npath = "group/lib"\ntest = "true"\n'
        self.configure(toml, **{f: "1\n" for f in (test, *kept, "group/pom.xml", "tests/package.json", "pom.xml", "group/lib/a.txt")})
        cfg = config.load(self.repo)
        self.assertEqual([f for f in (test, *kept) if not config.shared(cfg, f)], [test])
        prints = lambda: [build.fingerprint(self.repo, config.load(self.repo), n, "test") for n in ("app", "lib")]
        first = prints()
        (self.repo / test).write_text("2\n")
        self.assertEqual(prints(), first)
        ok, text = gate.check(self.repo, self.repo, {test}, whole=True)
        self.assertTrue(ok and test in text and "没有验" in text, text)
        (self.repo / kept[0]).write_text("2\n")
        self.assertFalse(set(prints()) & set(first))
        self.configure(toml + 'inputs = ["demo/src/test/**"]\n')
        first = prints()
        (self.repo / test).write_text("3\n")
        self.assertEqual([a == b for a, b in zip(prints(), first)], [True, False])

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
        (self.repo / "app/src/use.sh").write_text("cat ../lib/a.txt\n")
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

    def test_builds_grouped_by_role(self):
        """只为下游构建的和要验的在依赖图里交错：排的时候各归一堆，合成的调用最少，依赖的照样排在前面。没配合成构建的顺序不变。"""
        deps = {"a": [], "b": ["a"], "c": [], "d": ["b", "c"], "e": [], "f": ["d", "e"]}
        toml = lambda head: head + "".join(f'[modules.{n}]\npath = "{n}"\ndeps = {d}\nbuild = "x"\ntest = "x"\n' for n, d in deps.items())
        for head, want in (('main = "main"\n[together]\nbuild = "x"\n', ["a", "c", "e", "b", "d", "f"]), ('main = "main"\n', ["a", "b", "c", "d", "e", "f"])):
            plan, feeding = gate._plan(config.parse(toml(head)), {"b", "d"}, {"f"}, lambda n: ("build", "test"))
            self.assertEqual(([n for n, k in plan if k == "build"], feeding), (want, {"a", "c", "e"}))

    def test_lint_together(self):
        """静态检查也能几个模块合成一次调用，照样不排构建通道；没过的说得出是哪个，别的去掉它再合着查一次。"""
        lint = 'lint = \'echo "$FACTORY_MODULE" >> "$BOX/lints"\'\n'
        self.configure('main = "main"\n[together]\nlint = \'echo "$FACTORY_MODULES" >> "$BOX/many"; echo "$FACTORY_FINGERPRINTS" > "$BOX/fps"; for m in $FACTORY_MODULES; do ! grep -q 坏 $m/f || { echo "FACTORY-FAILED $m"; exit 1; }; done\'\n'
                       + "".join(f'[modules.{n}]\npath = "{n}"\ntest = "true"\n{lint}' for n in "abc"), **{f"{n}/f": "1\n" for n in "abc"})
        engine_git.hide_state(self.repo)
        files = {f"{n}/f" for n in "abc"}
        queued, channels.build = channels.build, lambda *a, **k: self.fail("静态检查排了构建通道") if "lint" in a else queued(*a, **k)
        self.addCleanup(lambda: setattr(channels, "build", queued))
        self.assertTrue(gate.check(self.repo, self.repo, files)[0])
        self.assertEqual((self.lines("many"), self.lines("lints")), (["a b c"], []))
        self.assertEqual(self.lines("fps"), [" ".join(build.fingerprint(self.repo, config.load(self.repo), n, "lint") for n in "abc")])      # 和模块一一对应
        for n in "abc":
            (self.repo / n / "f").write_text("坏\n" if n == "b" else "2\n")
        ok, text = gate.check(self.repo, self.repo, files)
        self.assertFalse(ok)
        self.assertIn("[b 静态检查] 没过", text)
        self.assertEqual((self.lines("many"), self.lines("lints")), (["a b c", "a b c", "a c"], []))

    def test_together_again_without_the_failed(self):
        """合着跑有没过的：去掉它和等着它的，其余的再合着跑，不逐个跑；每回都有新的没过，最多合着跑 TOGETHER 回，剩下的才逐个跑。"""
        names, deps = "abcdef", {"c": ["b"]}
        self.configure('main = "main"\n[together]\ntest = \'echo "$FACTORY_MODULES" >> "$BOX/many"; for m in $FACTORY_MODULES; do grep -q 坏 $m/f && { echo "FACTORY-FAILED $m"; exit 1; }; done; true\'\n'
                       + "".join(f'[modules.{n}]\npath = "{n}"\ndeps = {json.dumps(deps.get(n, []))}\ntest = \'echo "$FACTORY_MODULE" >> "$BOX/ones"; ! grep -q 坏 f\'\n' for n in names), **{f"{n}/f": "1\n" for n in names})
        engine_git.hide_state(self.repo)
        def run(bad):
            for n in names:
                (self.repo / n / "f").write_text(f"{bad} 坏\n" if n in bad else f"好 {bad}\n")
            for f in ("many", "ones"):
                (self.box / f).unlink(missing_ok=True)
            return gate.check(self.repo, self.repo, {f"{n}/f" for n in names}, whole=True)
        ok, text = run("b")
        self.assertEqual((ok, self.lines("many")), (False, ["a b c d e f", "a d e f"]))
        self.assertEqual(set(self.lines("ones")), {"b"})        # 没过的那个原样重跑一次，看是不是不稳定
        self.assertIn("[c 测试] b " + gate.UNTRIED, text)
        ok, text = run("abde")
        self.assertEqual((ok, len(self.lines("many"))), (False, gate.TOGETHER))
        self.assertTrue(all(f"[{n} 测试] 没过" in text for n in "abde"))
        self.assertIn("f", self.lines("ones"))

    def test_together_leaves_own_command(self):
        """没用 [defaults] 的命令、自己另写了一条的模块（后端项目里的前端）不塞进合并调用，单独跑；夹在中间也不隔断别的，依赖它的等它跑完。"""
        deps = {"a": [], "b": [], "c": [], "d": ["b"]}
        self.configure('main = "main"\n[together]\nbuild = \'echo "$FACTORY_MODULES" >> "$BOX/runs"\'\n[defaults]\nbuild = \'echo "逐个 $FACTORY_MODULE" >> "$BOX/runs"\'\ntest = "true"\n'
                       + "".join(f'[modules.{n}]\npath = "{n}"\ndeps = {json.dumps(d)}\n' + ('build = \'echo "自己的 b" >> "$BOX/runs"\'\n' if n == "b" else "") for n, d in deps.items()),
                       **{f"{n}/f": "1\n" for n in deps})
        engine_git.hide_state(self.repo)
        self.assertTrue(gate.check(self.repo, self.repo, {f"{n}/f" for n in deps})[0])
        self.assertEqual(self.lines("runs"), ["a c", "自己的 b", "逐个 d"])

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

    def test_unreadable_config_is_environment(self):
        """主分支上的配置读不懂（加了这一版不认识的项）：不能丢掉 env、setup 接着跑，算环境坏了，隔一会儿自动重来。"""
        self.configure('main = "main"\nsetup = "export WHICH=right"\n[modules.app]\npath = "app"\ntest = "true"\n')
        log = self.box / "x.log"
        run = lambda: build.execute(self.repo, "", 'echo "$WHICH"', self.repo, dict(os.environ), 60, log, own=self.repo)[0]
        self.assertEqual((run(), log.read_text().strip()), (0, "right"))
        text = (self.repo / "factory.toml").read_text()
        (self.repo / "factory.toml").write_text(text + 'later_version = true\n')
        git(self.repo, "commit", "-qam", "新版才认识的项")
        for ask in (run, lambda: build._quiet("true", self.repo)):
            with self.assertRaises(questions.Stuck) as e:
                ask()
            self.assertTrue(e.exception.passing)
            self.assertIn("later_version", e.exception.why)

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
        self.assertTrue([r for r in records.rows(self.repo) if r.get("module") == "web" and r.get("ticket") == "T1"])        # 工单自测当场就验到
        self.assertIn("新加模块 web", git(self.repo, "log", "--format=%s", "main"))
        store.save(self.repo, "batches", "B2", {"id": "B2", "state": "ready", "requirement": "R-001",
                                                "tickets": [{**ticket("T2", ["put web/b.txt 页", "selftest"]), "allowed_paths": ["web/"]}]})
        self.assertEqual(self.run_job(job.new(self.repo, "batch", "B2"))["state"], "delivered")      # 已经写进去的不再写一遍
        self.assertEqual(git(self.repo, "show", "main:factory.toml").count("[modules.web]"), 1)
        fake = SimpleNamespace(project=self.repo, cfg=config.committed(self.repo))
        self.assertEqual([bool(requirement._new_modules(fake, t)) for t in
                          ('[modules.api]\npath = "api"\ntest = "x"\ndeps = ["app"]\n', '[modules.app]\npath = "x"\n', 'push = false\n',
                           '[modules.api]\npath = "api"\ntest = "x"\ndeps = ["nope"]\n')], [False, True, True, True])

    def test_new_module_used_by_existing(self):
        """新加的模块写明哪些已有模块用它（used_by）：等于在它们的 deps 里加上它；目录还没建出来时不算；写错名字、绕成环的报出来。"""
        base = TOML + '\n[modules.top]\npath = "app"\ntest = "x"\n'
        lib = '[modules.lib]\npath = "lib"\ntest = "x"\nused_by = ["top"]\n'
        self.assertEqual(config.parse(base + lib)["modules"]["top"]["deps"], ["lib"])
        self.assertEqual(config.parse(base.replace('[modules.top]', '[modules.top]\ndeps = ["lib"]') + lib)["modules"]["top"]["deps"], ["lib"])       # 两边都写了只算一次
        self.assertRaisesRegex(ValueError, "used_by", config.parse, base + lib.replace("top", "nope"))
        self.assertRaisesRegex(ValueError, "成环", config.parse, base + lib + 'deps = ["top"]\n')
        (self.repo / "factory.toml").write_text(base)
        self.assertEqual(config.load(self.repo, lib)["modules"]["top"]["deps"], [])
        (self.repo / "lib").mkdir()
        self.assertEqual(config.load(self.repo, lib)["modules"]["top"]["deps"], ["lib"])
        two = lib + '\n[modules.more]\npath = "lib"\ntest = "x"\n'       # 一段已经写进去、一段还没有：只接没有的
        (self.repo / "factory.toml").write_text(base + lib)
        self.assertEqual(config.unlisted(base + lib, lib), "")
        self.assertIn("more", config.load(self.repo, two)["modules"])

    def test_missing_deps_are_registered(self):
        """这一批给已有模块加了依赖、factory.toml 没登记：自测当场算上，整批门禁前写进去；没改构建清单的不查，会成环的不加，别的字不动。"""
        toml = 'main = "main"\ndiscover = "cat found.json"\n[modules.app]  # 应用\npath = "app"\ntest = "x"\n[modules.lib]\npath = "lib"\ntest = "x"\ndeps = []      # 没有\n'
        found = {"a": {"path": "app", "deps": ["l"]}, "l": {"path": "lib", "deps": ["a"]}, "z": {"path": "zoo", "deps": ["a"]}}
        self.assertEqual(config.missed(config.parse(toml), found), {"app": ["lib"]})
        self.assertEqual(config.missed(config.parse(toml), "x"), {})
        text = config.with_deps(toml, {"app": ["lib"]})
        self.assertEqual(text, toml.replace('# 应用\n', '# 应用\ndeps = ["lib"]\n'))
        self.assertEqual(config.with_deps(toml, {"lib": ["app"]}), toml.replace("deps = []", 'deps = ["app"]'))
        (self.repo / "lib").mkdir()
        self.configure(toml, **{"found.json": json.dumps(found), "lib/a.txt": "x", "app/pom.xml": "old"})
        git(self.repo, "checkout", "-qb", "work")
        deps = lambda: gate._config(self.repo, self.repo, "")["modules"]["app"]["deps"]
        self.assertEqual(deps(), [])
        (self.repo / "app/pom.xml").write_text("new")
        self.assertEqual(deps(), ["lib"])
        git(self.repo, "commit", "-qam", "加依赖")
        j = SimpleNamespace(project=self.repo, wt=self.repo, cfg=config.load(self.repo), id="")
        deliver.add_deps(j)
        self.assertEqual((j.cfg["modules"]["app"]["deps"], git(self.repo, "diff", "--name-only", "HEAD~1").strip()), (["lib"], "factory.toml"))
        deliver.add_deps(j)
        self.assertEqual(git(self.repo, "rev-list", "--count", "main..HEAD").strip(), "2")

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
        """模块的文件：嵌套的子模块的不算；工厂写的需求和设计不算；整个仓库一个模块时根目录的说明和许可证不算，模块里的文本、图片照算。"""
        cfg = config.parse('main = "main"\n[modules.p]\npath = "p"\ntest = "x"\n[modules.c]\npath = "p/c"\ntest = "x"\n')
        self.assertEqual(build._groups({"p/a.java": 1, "p/c/b.java": 1, "factory/design/d.md": 1}, cfg)[0]["p"], ["p/a.java"])
        cfg = config.parse('main = "main"\n[modules.all]\npath = "."\ntest = "x"\n')
        self.assertEqual(build._groups({"README.md": 1, "LICENSE": 1, "src/a.py": 1, "src/data.txt": 1, "factory/design/d.md": 1, "factory/design/d.py": 1, "license_check.go": 1, "LICENSE-MIT.txt": 1}, cfg)[0]["all"],
                         ["src/a.py", "src/data.txt", "factory/design/d.py", "license_check.go"])

    def test_missing_command_vs_code(self):
        """退出码 126、127：命令本身找不到才算环境坏了；找得到、是它里面调错了的，交给开发改。"""
        self.assertTrue(build._missing("no-such-tool-xyz test", self.repo, self.repo))
        self.assertTrue(build._missing("./run.sh", self.repo, self.repo))
        self.assertFalse(build._missing("bash -c 'no-such-tool-xyz'", self.repo, self.repo))
        self.assertFalse(build._missing("FOO=1 true", self.repo, self.repo))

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

    def test_broken_environment_retries_itself(self):
        """环境坏了先自己隔一会儿重试，不通知用户、不记成用户的决定；同时撞上的算一轮；试满次数才要用户处理。"""
        self.configure('main = "main"\n\n[modules.app]\npath = "app"\ntest = \'test ! -e "$BOX/broken" || exit 75\'\n')
        (self.box / "broken").touch()
        b = self.run_job(self.batch(ticket("T1", ["put app/src/a.txt 好", "selftest"])))
        q = store.load(self.repo, "questions", b["question"])
        self.assertEqual((q["round"], q["retry_at"] > time.time()), (1, True))
        questions.retry(self.repo)
        self.assertEqual(store.load(self.repo, "batches", "B1")["state"], "held")                 # 还没到时间
        scheduler._notify(self.repo)
        self.assertFalse(store.read_json(store.state(self.repo) / "notified.json"))
        for _ in range(2):
            store.change(self.repo, "questions", b["question"], {"retry_at": time.time() - 1})
            questions.retry(self.repo)
            b = self.run_job(job.new(self.repo, "batch", "B1"))
        same = questions.hold(self.repo, questions.Stuck("另一批也撞上", scope="global", passing=True))
        self.assertEqual((store.load(self.repo, "questions", b["question"])["round"], store.load(self.repo, "questions", same)["round"]), (3, 3))
        (self.box / "broken").unlink()
        store.change(self.repo, "questions", b["question"], {"retry_at": time.time() - 1})
        questions.retry(self.repo)
        self.assertNotIn("retry_at", store.load(self.repo, "questions", questions.hold(self.repo, questions.Stuck("又坏了", scope="global", passing=True))))
        b = self.run_job(job.new(self.repo, "batch", "B1"))
        self.assertEqual((b["state"], b.get("decisions")), ("delivered", None))

    def test_delete_and_move(self):
        """开发能删除、改名允许范围里的文件；范围外的、工作间外的、需求和配置动不了。"""
        b = self.run_job(self.batch(ticket("T1", ["put app/src/a.txt 好", "move app/src/list.txt app/new/list.txt", "delete factory.toml", "put tmp/x 草稿", "delete tmp/x", "selftest"])))
        self.assertEqual((b["state"], self.lines("calls")), ("delivered", ["T1 new", "review new"]))
        self.assertEqual(git(self.repo, "ls-tree", "-r", "--name-only", "main").split(), ["app/new/list.txt", "app/src/a.txt", "factory.toml"])
        (self.box / "out.txt").write_text("外面的")
        (self.repo / "app/link").symlink_to(self.box)
        for verb, args in (("delete", ["../out.txt"]), ("delete", ["app/link/out.txt"]), ("delete", ["app/src"]), ("delete", [".git/config"]), ("delete", ["factory.toml"]),
                           ("move", ["app/src/a.txt", "app/new/list.txt"]), ("move", ["app/src/a.txt", "../a.txt"]), ("delete", [])):
            self.assertNotEqual(gate._files(self.repo, verb, args, None), 0, (verb, args))
        self.assertNotEqual(gate._files(self.repo, "delete", ["app/src/a.txt"], ["web/"]), 0)
        self.assertTrue((self.box / "out.txt").is_file() and (self.repo / "app/src/a.txt").is_file())

    def test_already_done(self):
        """验收标准已经满足、没东西可改的工单：说明在哪满足就算做完，交评审核对，不升级到用户。"""
        b = self.run_job(self.batch(ticket("T1", ["say 都有了。\nFACTORY_ALREADY: list.txt 第 1 行已经是这样"])))
        self.assertEqual((b["state"], self.lines("calls")), ("delivered", ["T1 new", "review new"]))
        self.assertIn("第 1 行已经是这样", b["tickets"][0]["already"])

    def test_architect_adds_changed_test(self):
        """拆工单时没写明会跟着变的旧测试：开发改断言被拦，架构接手写明理由后放行，理由交给评审；不写理由的照样拦。"""
        (self.repo / "app/tests").mkdir()
        (self.repo / "app/tests/test_list.py").write_text("assert f() == 3\nassert g() == 1\n")
        self.configure(TOML)
        why = {"assertions": [{"file": "app/tests/test_list.py", "why": "契约第 2 节改成四把"}]}
        change = ["put app/src/a.txt 好", "put app/tests/test_list.py assert f() == 4", "selftest"]
        b = self.run_job(self.batch(ticket("T1", change), architect_script=[["say " + json.dumps(why, ensure_ascii=False)]]))
        self.assertEqual((b["state"], b["tickets"][0]["assertions"]), ("delivered", ["app/tests/test_list.py"]))
        self.assertIn("契约第 2 节改成四把", review._tests(SimpleNamespace(wt=self.repo, cfg=config.load(self.repo)), b))
        (self.box / "calls").unlink()
        b = self.run_job(self.batch(ticket("T2", ["put app/tests/test_list.py 没有断言了", "selftest"]), architect_script=[["say {\"assertions\": [{\"file\": \"app/tests/test_list.py\"}]}"]]))
        self.assertEqual(b["state"], "held")

    def test_claim_missed_file(self):
        """工单漏列的文件，开发写明理由登记后就能改，不用停下等架构；理由交给评审。受保护的、配置、别的批次在改的登记不了。"""
        self.configure('protected = ["docs/"]\n' + TOML)
        other = ticket("X1", [])
        store.save(self.repo, "batches", "B2", {"id": "B2", "state": "held", "tickets": [{**other, "allowed_paths": ["busy/"]}]})
        b = self.run_job(self.batch(ticket("T1", ["put app/src/a.txt 好", "claim registry/list.md 新错误码要登记", "claim docs/a.md 想改", "claim factory.toml 想改",
                                                  "claim busy/a.txt 想改", "claim ../out.txt 想改", "claim app/src/list.txt 本来就能改", "put registry/list.md 登记", "selftest"])))
        self.assertEqual((b["state"], self.lines("calls")), ("delivered", ["T1 new", "review new"]))
        self.assertEqual((b["tickets"][0]["allowed_paths"], b["tickets"][0]["claimed"]), (["app/", "registry/list.md"], [{"file": "registry/list.md", "why": "新错误码要登记"}]))
        self.assertIn("新错误码要登记", review._tests(SimpleNamespace(wt=self.repo, cfg=config.load(self.repo)), b))
        full = {"id": "B3", "tickets": [{**other, "claimed": [{}] * gate.CLAIMS}]}
        self.assertEqual(gate._claim(self.repo, self.repo, full, "X1", ["registry/b.txt", "再来一个"]), 1)

    def test_efficiency_report(self):
        """报表列出高效的几个数和反复报的同一种错；同一种错在不同文件、不同行报出来算一种，一个作业里只算一次。"""
        self.run_job(self.batch(ticket("T1", ["put app/src/a.txt 坏"], ["put app/src/a.txt 好", "selftest"])))
        now = records.efficiency(self.repo)
        self.assertEqual((now["工单一次通过"], now["每张工单花费"], now["评审一轮就过"], now["交给架构接手的工单"]), (0.0, 1.0, 1.0, 0.0))
        self.assertGreater(now["每批花费"], 1.0)
        said = ["[WARN] src/a/A.java:[12,5] (sizes) LineLength: 本行字符数 140个，最多：120个", "[WARN] src/b/B.java:[7,1] (sizes) LineLength: 本行字符数 131个，最多：120个"]
        self.assertEqual(len(records.reasons("\n".join(said + ["Tests run: 6, Failures: 1", "退出码 1"]))), 1)
        for n in range(3):
            for _ in range(2):
                records.add(self.repo, step="lint", module="app", job=f"J{n}", ok=False, skipped=False, seconds=1, wait_seconds=0, why=records.reasons(said[n % 2]))
        self.assertEqual([n for _, n in records._common(records.rows(self.repo))], [3])
        self.assertIn("LineLength", records.report(self.repo))

    def test_architect_fixes_what_the_gate_finds(self):
        """架构接手解决了卡点，门禁还有别的没过：退回同一个会话再改一次，上次说过的放行还算；再不过才停下问用户。"""
        (self.repo / "app/tests").mkdir()
        (self.repo / "app/tests/test_list.py").write_text("assert f() == 3\nassert g() == 1\n")
        self.configure(TOML)
        why = {"assertions": [{"file": "app/tests/test_list.py", "why": "契约第 2 节改成四把"}]}
        change = ["put app/src/a.txt 坏", "put app/tests/test_list.py assert f() == 4", "selftest"]
        b = self.run_job(self.batch(ticket("T1", change), architect_script=[["say " + json.dumps(why, ensure_ascii=False)], ["put app/src/a.txt 好"]]))
        self.assertEqual((b["state"], b["tickets"][0]["assertions"]), ("delivered", ["app/tests/test_list.py"]))
        self.assertEqual(self.lines("calls")[-3:], ["architect new", "architect resume", "review new"])
        (self.box / "calls").unlink()
        b = self.run_job(self.batch(ticket("T2", ["put app/src/b.txt 坏"]), architect_script=[["put app/src/b.txt 坏"]] * 2))
        self.assertEqual((b["state"], self.lines("calls")[-2:]), ("held", ["architect new", "architect resume"]))

    def test_architect_adds_missed_path(self):
        """拆工单时漏了路径：开发改不了，架构接手时补进白名单，不用问用户。需求、契约、项目配置补不进去。"""
        b = self.run_job(self.batch(ticket("T1", ["put app/src/a.txt 好", "put registry/list.md 登记"]),
                                    architect_script=[["say " + json.dumps({"allow": [{"path": "registry/", "why": "新错误码要登记"}, {"path": "factory.toml", "why": "想顺手改配置"}]})]]))
        self.assertEqual((b["state"], self.lines("calls")), ("delivered", ["T1 new", "T1 resume", "architect new", "review new"]))
        self.assertEqual(b["tickets"][0]["allowed_paths"], ["app/", "registry/"])
        self.assertTrue((self.repo / "registry/list.md").is_file())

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
        """整批门禁：依赖本批模块、又提到了本批改过的文件的，才构建和跑测试。"""
        for name, text in (("web", "页面用到 list 这个文件\n"), ("mail", "和它没关系\n")):
            (self.repo / name).mkdir()
            (self.repo / name / "a.txt").write_text(text)
        module = lambda n: f'\n[modules.{n}]\npath = "{n}"\ndeps = ["app"]\nbuild = \'echo {n} >> "$BOX/builds"\'\ntest = \'echo {n} >> "$BOX/runs"\'\n'
        self.configure(TOML + module("web") + module("mail"))
        b = self.run_job(self.batch(ticket("T1", ["append app/src/list.txt 改了", "put app/src/new.txt 新加的", "selftest"])))
        self.assertEqual((b["state"], self.lines("builds"), self.lines("runs")), ("delivered", ["web"], ["run", "web"]))

    def test_whole_reports_every_failure(self):
        """整批门禁一轮把错报全：测试没过的接着验别的模块，构建没过的只跳过依赖它的；工单的也一样。"""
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
        self.assertIn("库没编过", text)
        self.assertIn("[app 测试] 没过", text)

    def test_downstream_waits_for_failed_upstream(self):
        """整批门禁：测试没过的，依赖它的这一轮先不跑测试（修完还得重跑），别的模块照跑；每日检查照样一次看全。"""
        module = lambda n, dep="": f'\n[modules.{n}]\npath = "{n}"\n{dep}test = \'echo {n} >> "$BOX/runs"\'\n'
        self.configure(TOML + module("web", 'deps = ["app"]\n') + module("mail"), **{"web/a.txt": "用到 list\n", "mail/a.txt": "有\n"})
        since = git(self.repo, "rev-parse", "HEAD").strip()
        self.configure((self.repo / "factory.toml").read_text(), **{"app/src/list.txt": "坏\n", "web/a.txt": "改\n", "mail/a.txt": "改\n"})
        ok, text = gate.check(self.repo, self.repo, {"app/src/list.txt", "web/a.txt", "mail/a.txt"}, whole=True)
        self.assertFalse(ok)
        self.assertIn(f"[web 测试] app {gate.UNTRIED}", text)
        self.assertEqual((self.lines("runs").count("web"), self.lines("runs").count("mail")), (0, 1))
        self.assertEqual(gate.everything(self.repo, self.repo, since, None)[2], ["app"])
        self.assertEqual(self.lines("runs").count("web"), 1)

    def test_downstream_checked_when_upstream_was_already_bad(self):
        """上游的测试是主分支上本来就没过的：放行之前，为它跳过的下游要补验，下游自己改坏了的不能混过去。"""
        for text, state in (("好", "delivered"), ("糟", "held")):
            with self.subTest(text):
                self.reported("! grep -rq 坏 src", **{"app/src/old.txt": "坏\n", "web/a.txt": "用到 new\n"})
                self.configure((self.repo / "factory.toml").read_text() + '\n[modules.web]\npath = "web"\ndeps = ["app"]\ntest = \'echo web >> "$BOX/web"; ! grep -q 糟 ../app/src/new.txt\'\n')
                b = self.run_job(self.batch(ticket("T1", [f"put app/src/new.txt {text}", "selftest"])))
                self.assertEqual((b["state"], bool(self.lines("web"))), (state, True))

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
        self.assertIn("  app 整套测试 1 次", records.report(self.repo))

    def test_fixed_after_rebase(self):
        """整批门禁过了，变基后和主分支新进来的改动对不上：让出合入通道去修，修的代码只复审动过的文件，评过才合进主分支。"""
        self.configure('main = "main"\npush = true\n\n[modules.app]\npath = "app"\n'
                       'test = \'echo run >> "$BOX/runs"; ! { test -e src/mine.txt && test -e src/theirs.txt && ! test -e src/glue.txt; }\'\n')
        git(self.other, "pull", "-q")
        p = self.start(self.batch(ticket("T1", ["put app/src/mine.txt 我的", "selftest", "remote app/src/theirs.txt 别人的"]),
                                  architect_script=[["until go", "put app/src/glue.txt 接上"]]))
        for _ in range(600):
            if "architect new" in self.lines("calls"):
                break
            time.sleep(0.1)
        lock = channels._grab(store.HOME / f"channels/merge-{channels._key(self.repo)}.lock")
        self.assertTrue(lock)
        lock.close()
        (self.box / "go").touch()
        p.wait(120)
        b = store.load(self.repo, "batches", "B1")
        self.assertEqual((b["state"], b["rebase_fixes"]["count"]), ("delivered", 1))
        self.assertEqual(self.lines("calls"), ["T1 new", "review new", "architect new", "review resume"])
        self.assertEqual(git(self.remote, "show", "main:app/src/glue.txt"), "接上\n")

    def stacked(self, after: str) -> tuple[dict, dict]:
        """B1 变基后再验到一半（等 go）时 B2 也做完了：B2 叠在 B1 上先验。after 是放行后 B1 那种内容的测试结果。返回两批最后的样子。"""
        self.configure('main = "main"\npush = true\n\n[modules.app]\npath = "app"\ntest = \'echo $(ls src) >> "$BOX/runs"; '
                       'if test -e src/a.txt && test -e src/theirs.txt; then until test -e "$BOX/go"; do sleep 0.1; done; ' + after + '; fi\'\n')
        git(self.other, "pull", "-q")
        first = self.start(self.batch(ticket("T1", ["put app/src/a.txt 一", "selftest", "remote app/src/theirs.txt 别人的"]),
                                      architect_script=[["put app/src/other.txt 没用"]]))
        until(lambda: "a.txt list.txt theirs.txt" in self.lines("runs"), 60)
        store.save(self.repo, "batches", "B2", {"id": "B2", "state": "ready", "tickets": [ticket("T2", ["put app/src/b.txt 二"])]})      # 不自测：自测是另一个进程，看的是机器真实的忙闲
        second = self.start(job.new(self.repo, "batch", "B2"))
        until(lambda: "a.txt b.txt list.txt theirs.txt" in self.lines("runs"), 60)       # B1 还没验完，B2 已经叠着在验
        (self.box / "go").touch()
        first.wait(120), second.wait(120)
        return store.load(self.repo, "batches", "B1"), store.load(self.repo, "batches", "B2")

    def test_next_batch_verified_ahead(self):
        """排第二的叠在前一批上同时验：前一批合进去了，它验过的直接算数，不再跑一遍。"""
        one, two = self.stacked("true")
        self.assertEqual((one["state"], two["state"], "stacked" in two), ("delivered", "delivered", False))
        self.assertEqual(self.lines("runs").count("a.txt b.txt list.txt theirs.txt"), 1)
        self.assertEqual(git(self.remote, "log", "--format=%s", "main").splitlines()[:2], ["T2: 工单 T2", "T1: 工单 T1"])

    def test_ahead_falls_back(self):
        """叠着的前一批没过：排第二的退回去照常变基、再验、合入，前一批的代码不跟着进主分支。"""
        one, two = self.stacked("test -e src/b.txt")
        self.assertEqual((one["state"], two["state"], "stacked" in two), ("held", "delivered", False))
        self.assertEqual(git(self.remote, "ls-tree", "-r", "--name-only", "main", "app/src").split(), ["app/src/b.txt", "app/src/list.txt", "app/src/theirs.txt"])

    def rollup(self, files: dict[str, dict[str, str]], during=lambda n: None, wreck: str = "") -> tuple[dict, list]:
        """几批都评审过、在等合入，主分支又新进来了别人的提交；放开合入通道。有 bad.txt 的内容测试不过。during(第几次) 在合着验的时候调用，
        wreck 是带头验到一半出错的那批。返回每批合入的结果，和每次合着验的记录。"""
        self.configure('main = "main"\npush = true\n[modules.app]\npath = "app"\ntest = \'echo $(ls src) >> "$BOX/runs"; ! test -e src/bad.txt\'\n')
        engine_git.hide_state(self.repo)
        jobs, out, n = {}, {}, []
        for b, texts in files.items():
            wt = self.repo / f".factory/worktrees/{b}"
            git(self.repo, "worktree", "add", "-q", "-b", f"factory/{b}", str(wt), "main")
            for f, text in texts.items():
                (wt / f).write_text(text)
            git(wt, "add", "-A")
            git(wt, "commit", "-qm", b)
            store.save(self.repo, "batches", b, {"id": b, "state": "running", "tickets": [],
                                                 "review": {"passed": True, "passed_head": git(wt, "rev-parse", "HEAD").strip(), "patches": engine_git.patches(wt, "main")}})
            j = jobs[b] = job.Job(self.repo, job.new(self.repo, "batch", b))
            j.wt, j.cfg = wt, config.load(wt)
            store.change(self.repo, "jobs", j.id, {"state": "running"})
        (self.repo / "app/src/theirs.txt").write_text("别人的\n")
        git(self.repo, "add", "-A")
        git(self.repo, "commit", "-qm", "别人的")
        check = gate.check

        def checked(project, wt, changed, **how):
            if how.get("group"):
                n.append(1)
                during(len(n))
                if jobs[wreck].wt == wt if wreck else False:
                    raise RuntimeError("断了")
            return check(project, wt, changed, **how)
        gate.check = checked
        self.addCleanup(setattr, gate, "check", check)

        def body(b: str) -> None:
            j = jobs[b]
            try:
                out[b] = deliver.land(j, lambda base, built: gate.check(self.repo, j.wt, engine_git.batch_files(j.wt, "main"), whole=True, job=j.id)[0])[0]
            except Exception as e:      # noqa: BLE001
                out[b] = str(e)
        lock = channels._grab(store.HOME / f"channels/merge-{channels._key(self.repo)}.lock")
        threads = []
        for i, b in enumerate(files, 1):
            threads.append(threading.Thread(target=body, args=(b,), daemon=True))
            threads[-1].start()
            until(lambda: len(channels.enlisted(self.repo)) == i)
        time.sleep(2 * channels.POLL)
        lock.close()
        for t in threads:
            t.join(90)
            self.assertFalse(t.is_alive())
        self.assertEqual((channels.enlisted(self.repo), [b["id"] for b in store.every(self.repo, "batches") if "stacked" in b]), ([], []))
        self.assertEqual(git(self.repo, "rev-parse", "main"), git(self.remote, "rev-parse", "main"))
        self.jobs = jobs
        return out, [(r["batches"], r["ok"]) for r in records.rows(self.repo) if r["step"] == "group"]

    def merged(self) -> list[str]:
        """主分支上“初始”和配置以后的提交，先进的在前。"""
        return git(self.repo, "log", "--reverse", "--format=%s", "main").splitlines()[2:]

    ONE_EACH = {b: {f"app/src/{b.lower()}.txt": f"{b}\n"} for b in ("B1", "B2", "B3")}

    def test_waiting_batches_land_together(self):
        """排着的几批叠在一起只验一次，过了按顺序一起进主分支；每批记的是自己改的文件，工作间停在自己那一笔上。"""
        out, groups = self.rollup(self.ONE_EACH)
        self.assertEqual((out, groups), ({"B1": True, "B2": True, "B3": True}, [(["B1", "B2", "B3"], True)]))
        self.assertEqual(self.merged(), ["别人的", "B1", "B2", "B3"])
        self.assertEqual(self.lines("runs"), ["b1.txt b2.txt b3.txt list.txt theirs.txt"])        # 验的就是合进去的那份，只验了这一次
        for b, j in self.jobs.items():
            self.assertEqual(store.load(self.repo, "jobs", j.id)["merged_files"], [f"app/src/{b.lower()}.txt"])
            self.assertEqual(git(j.wt, "log", "-1", "--format=%s").strip(), b)

    def test_bad_batch_does_not_hold_the_rest(self):
        """合着验没过：退回逐批合，好的照常合，坏的那批留在外面，它的代码不进主分支；没过过的不再凑在一起重来。"""
        out, groups = self.rollup({**self.ONE_EACH, "B2": {"app/src/bad.txt": "坏\n"}})
        self.assertEqual((out, groups), ({"B1": True, "B2": False, "B3": True}, [(["B1", "B2", "B3"], False)]))
        self.assertEqual(sorted(self.merged()), ["B1", "B3", "别人的"])
        self.assertEqual(git(self.jobs["B2"].wt, "log", "--format=%s", "main..HEAD").split(), ["B2"])

    def test_leader_breaks_midway(self):
        """带头的验到一半出了错：它退回只有自己的样子，它的代码不进主分支；别的几批另有人带，照常合。"""
        out, groups = self.rollup(self.ONE_EACH, wreck="B1")
        self.assertEqual(out, {"B1": "断了", "B2": True, "B3": True})
        self.assertEqual(sorted(self.merged()), ["B2", "B3", "别人的"])
        self.assertEqual(git(self.jobs["B1"].wt, "log", "-1", "--format=%s").strip(), "B1")
        self.assertEqual(git(self.jobs["B1"].wt, "diff", "--name-only", "main...HEAD").split(), ["app/src/b1.txt"])

    def test_conflicting_batch_left_out(self):
        """叠上去有冲突的不带，别的照样一起合；它轮到自己时照老办法变基、合冲突。"""
        resolve, design.resolve = design.resolve, lambda job, files: "合不了"
        self.addCleanup(setattr, design, "resolve", resolve)
        out, groups = self.rollup({**self.ONE_EACH, "B1": {"app/src/list.txt": "一改的\n"}, "B2": {"app/src/list.txt": "二改的\n"}})
        self.assertEqual((out["B1"], out["B3"], "合不了" in out["B2"], groups), (True, True, True, [(["B1", "B3"], True)]))
        self.assertEqual(self.merged(), ["别人的", "B1", "B3"])

    def test_main_moves_while_verifying_together(self):
        """合着验的那几分钟里有人往主分支提交了：不合没验过的，全组重新变基再验一次，一起合。"""
        def during(n: int) -> None:
            if n == 1:
                (self.repo / "app/src/user.txt").write_text("用户的\n")
                git(self.repo, "add", "-A")
                git(self.repo, "commit", "-qm", "用户的提交")
        out, groups = self.rollup(self.ONE_EACH, during)
        self.assertEqual((set(out.values()), len(groups)), ({True}, 2))
        self.assertEqual(self.merged(), ["别人的", "用户的提交", "B1", "B2", "B3"])
        self.assertEqual(self.lines("runs")[-1], "b1.txt b2.txt b3.txt list.txt theirs.txt user.txt")

    def test_withdrawn_while_verifying_together(self):
        """合着验的时候有一批撤回了：不带它，剩下的重新验过再合。"""
        out, groups = self.rollup(self.ONE_EACH, lambda n: store.change(self.repo, "batches", "B2", {"state": "withdrawn"}) if n == 1 else None)
        self.assertEqual([g for g, _ in groups], [["B1", "B2", "B3"], ["B1", "B3"]])
        self.assertEqual(self.merged()[:3], ["别人的", "B1", "B3"])

    def test_carried_batch_recognised_after_break(self):
        """被别的批次带着合进去、没来得及收尾就断了的：接着做时认得出已经合入，不再验，也不再合一遍。"""
        self.rollup(self.ONE_EACH)
        j = self.jobs["B2"]
        tip, start = git(j.wt, "rev-parse", "HEAD").strip(), git(j.wt, "rev-parse", "HEAD~1").strip()
        head = store.load(self.repo, "batches", "B2")["review"]["passed_head"]
        git(j.wt, "reset", "-q", "--hard", head)
        store.change(self.repo, "batches", "B2", {"grouped": {"head": head, "from": start, "tip": tip}})
        self.assertTrue(deliver.land(j, lambda base, built: self.fail("不该再验"))[0])
        self.assertEqual((len(self.merged()), git(j.wt, "rev-parse", "HEAD").strip()), (4, tip))

    def test_together_verifies_only_shared_reach(self):
        """几批合着验：只验一批以上、或主分支新进来的改动也影响得到的模块；一批自己验过、别人碰不到的不重验。说不清的全验。"""
        mods = {"one": [], "two": [], "both": ["one", "two"], "mine": ["one"]}
        self.configure('main = "main"\n' + "".join(f'[modules.{n}]\npath = "{n}"\ndeps = {d}\ntest = \'echo {n} >> "$BOX/runs"\'\n' for n, d in mods.items()),
                       **{"one/rates.txt": "1\n", "two/taxes.txt": "1\n", "both/use.sh": "cat ../one/rates.txt ../two/taxes.txt\n", "mine/use.sh": "cat ../one/rates.txt\n", "root.cfg": "1\n"})
        engine_git.hide_state(self.repo)
        wt, base = self.repo / ".factory/worktrees/W1", git(self.repo, "rev-parse", "main").strip()
        git(self.repo, "worktree", "add", "-q", "-b", "factory/B1", str(wt), "main")
        for f in ("one/rates.txt", "two/taxes.txt"):
            (wt / f).write_text("2\n")
            git(wt, "commit", "-qam", f)
        group = [({"one/rates.txt"}, base), ({"two/taxes.txt"}, base)]
        verify = lambda: gate.check(self.repo, wt, {"one/rates.txt", "two/taxes.txt"}, whole=True, wide=True, group=group)[0]
        self.assertTrue(verify())
        self.assertEqual(self.lines("runs"), ["both"])
        (self.repo / "root.cfg").write_text("2\n")
        git(self.repo, "commit", "-qam", "公共的")
        git(wt, "rebase", "-q", "main")
        self.assertTrue(verify())
        self.assertEqual(sorted(self.lines("runs")[1:]), ["both", "mine", "one", "two"])

    def test_stacked_undone_on_resume(self):
        """叠着先验时断了：接着做之前退回叠之前的样子，前一批的提交不留在本批里。"""
        key = self.batch(ticket("T1", ["put app/src/a.txt 好", "selftest"]))
        engine_git.hide_state(self.repo)
        wt = engine_git.take(self.repo, "batches", "B1", "main")
        head = git(wt, "rev-parse", "HEAD").strip()
        (wt / "app/src/other.txt").write_text("前一批的\n")
        git(wt, "add", "-A")
        git(wt, "commit", "-qm", "前一批的")
        store.change(self.repo, "batches", "B1", {"stacked": {"head": head, "onto": git(wt, "rev-parse", "HEAD").strip()}})
        self.assertEqual(self.run_job(key)["state"], "delivered")
        self.assertNotIn("other.txt", git(self.remote, "ls-tree", "-r", "--name-only", "main"))

    def test_rebase_without_changes_not_reviewed_again(self):
        """主分支上别人的改动和本批不冲突：变基只是换了位置，不再评一遍。"""
        git(self.other, "pull", "-q")
        b = self.run_job(self.batch(ticket("T1", ["put app/src/mine.txt 我的", "selftest", "remote app/src/theirs.txt 别人的"])))
        self.assertEqual((b["state"], self.lines("calls")), ("delivered", ["T1 new", "review new"]))

    def test_rebase_verifies_only_shared_reach(self):
        """变基后再验：只验两边的改动都影响得到的模块，别人的改动影响不到的，产物接着给下游用；别人改到公共文件的照旧全部再验。"""
        mods = {"mine": [], "theirs": [], "one": ["mine", "theirs"], "both": ["mine", "one", "theirs"]}
        self.configure('main = "main"\n' + "".join(
            f'[modules.{n}]\npath = "{n}"\ndeps = {d}\nbuild = \'echo "$FACTORY_ROLE $FACTORY_MODULE" >> "$BOX/builds"\'\ntest = \'echo {n} >> "$BOX/runs"\'\n' for n, d in mods.items()),
            **{"mine/rates.txt": "1\n", "theirs/taxes.txt": "1\n", "one/use.sh": "cat ../mine/rates.txt\n", "both/use.sh": "cat ../mine/rates.txt ../theirs/taxes.txt\n", "root.cfg": "1\n"})
        engine_git.hide_state(self.repo)
        wt, files = self.repo / ".factory/worktrees/W1", {"mine/rates.txt"}
        git(self.repo, "worktree", "add", "-q", "-b", "factory/B1", str(wt), "main")
        (wt / "mine/rates.txt").write_text("2\n")
        git(wt, "commit", "-qam", "本批的")

        def rebased(path: str) -> list[str]:
            since, built = git(self.repo, "rev-parse", "main").strip(), build.standing(wt, config.load(wt))
            (self.repo / path).write_text(since)
            git(self.repo, "commit", "-qam", "别人的")
            git(wt, "rebase", "-q", "main")
            n, m = len(self.lines("runs")), len(self.lines("builds"))
            self.assertTrue(gate.check(self.repo, wt, files, whole=True, wide=True, since=since, built=built)[0])
            return self.lines("runs")[n:], self.lines("builds")[m:]
        self.assertTrue(gate.check(self.repo, wt, files, whole=True)[0])
        self.assertEqual(self.lines("runs"), ["mine", "one", "both"])
        self.assertEqual(rebased("theirs/taxes.txt"), (["both"], ["upstream theirs", "verify both"]))      # one 的产物接着用
        self.assertTrue(gate.check(self.repo, wt, files, whole=True)[0])        # 不是变基后那一回的，没验过的照样验
        self.assertEqual((self.lines("runs")[-1], self.lines("builds")[-1]), ("one", "verify one"))
        self.assertEqual(rebased("root.cfg")[0], ["mine", "one", "both"])

    def test_full_before_merge(self):
        """模块配了完整检查：工单只跑快测，整批门禁跑完整检查；只验改到的模块，提到改动的下游照旧跑快测。"""
        self.configure('main = "main"\npush = true\n\n[modules.app]\npath = "app"\ntest = "true"\nquick = \'echo quick >> "$BOX/ran"\'\n'
                       'full = \'echo full >> "$BOX/ran"; cat "$FACTORY_CHANGED" >> "$BOX/changed"\'\n\n'
                       '[modules.web]\npath = "web"\ndeps = ["app"]\ntest = "true"\nquick = \'echo web >> "$BOX/ran"\'\nfull = \'echo web-full >> "$BOX/ran"\'\n',
                       **{"web/use.txt": "用到 list\n"})
        b = self.run_job(self.batch(ticket("T1", ["put app/src/list.txt 新的", "selftest"])))
        self.assertEqual((b["state"], self.lines("ran"), self.lines("changed")), ("delivered", ["quick", "full", "web"], ["app/src/list.txt"]))

    def test_only_tests_changed_runs_quick(self):
        """只改、只加了测试的模块，整批门禁跑快测，不跑完整检查；动了正式代码、删了测试、没配快测的照旧跑完整检查。"""
        module = lambda quick: f'main = "main"\n[modules.app]\npath = "app"\ntest = "true"\n{quick}full = \'echo full >> "$BOX/ran"\'\n'
        quick = 'quick = \'echo quick >> "$BOX/ran"\'\n'
        for config_text, files, ran in ((quick, {"app/tests/a.txt"}, "quick"), (quick, {"app/tests/a.txt", "app/src/b.txt"}, "full"),
                                        (quick, {"app/tests/gone.txt"}, "full"), ("", {"app/tests/a.txt"}, "full")):
            with self.subTest(files=files, quick=bool(config_text)):
                self.configure(module(config_text), **{"app/tests/a.txt": f"{len(self.lines('ran'))}\n", "app/src/b.txt": "有\n"})
                self.assertTrue(gate.check(self.repo, self.repo, files, whole=True, full=True)[0])
                self.assertEqual(self.lines("ran")[-1], ran)

    def partly(self, again: str, test: str = "", last: str = "echo FACTORY-ONLY-TESTS") -> dict:
        """整套测试 A 过、B 没过；again 是只重跑没过的那几个的命令，last 是命令结尾说的话。"""
        row = lambda n, bad="": f'<testcase classname="{n}" name="a">{bad}</testcase>'
        for f, body in (("one", row("ATest") + row("BTest", "<failure/>")), ("good", row("BTest")), ("bad", row("BTest", "<failure/>")), ("other", row("CTest"))):
            (self.box / f"{f}.xml").write_text(f"<testsuite>{body}</testsuite>")
        self.configure(f'main = "main"\n[modules.app]\npath = "app"\nreports = "out/*.xml"\nagain = \'cat "$FACTORY_TESTS" >> "$BOX/again"; mkdir -p out; {again}\'\n'
                       f'test = \'echo run >> "$BOX/runs"; mkdir -p out; {test or "cp $BOX/one.xml out/r.xml"}; echo Connection refused; echo 真错了; {last}; false\'\n',
                       **{".gitignore": "out/\n.factory/\n", "app/tests/ATest.java": "测试\n"})
        return config.load(self.repo)

    def test_only_failed_cases_run_again(self):
        """整套都跑完了、只有几个用例没过：只重跑这几个，过了算不稳定、合起来算通过，不再整套重跑。"""
        self.partly("cp $BOX/good.xml out/r.xml")
        ok, text = gate.check(self.repo, self.repo, {"app/src/list.txt"}, whole=True)
        self.assertTrue(ok)
        self.assertIn("测试不稳定", text)
        self.assertEqual((self.lines("runs"), self.lines("again")), (["run"], ["BTest#a"]))
        rows = records.rows(self.repo)
        self.assertEqual([r["step"] for r in rows], ["test", "again", "flaky"])
        self.assertTrue(gate.check(self.repo, self.repo, {"app/src/list.txt"}, whole=True)[0])
        self.assertEqual(self.lines("runs"), ["run"])       # 算通过了，同样的内容不再跑

    def test_failed_cases_still_failing(self):
        """只重跑的还没过：独占着再跑一次，还是没过就交出去修，整套不再重跑；报错里有真错。"""
        self.partly("cp $BOX/bad.xml out/r.xml; echo 还是错; false")
        ok, text = gate.check(self.repo, self.repo, {"app/src/list.txt"}, whole=True)
        self.assertFalse(ok)
        self.assertIn("还是错", text)
        self.assertEqual((self.lines("runs"), self.lines("again")), (["run"], ["BTest#a"] * 2))

    def test_rerun_missing_cases_are_reported(self):
        """只重跑没过的时，有的没跑到（前一组没过，后一组就不跑了）：不算过了，连同上次报的错一起交出去，不能只说跑到的那几个。"""
        bad = lambda name, said: f'<testcase classname="{name}" name="a"><failure message="{said}"/></testcase>'
        (self.box / "two.xml").write_text(f'<testsuite>{bad("ATest", "第 3 行写错了")}{bad("BTest", "漏了登记")}</testsuite>')
        (self.box / "first.xml").write_text(f'<testsuite>{bad("ATest", "第 3 行写错了")}</testsuite>')
        self.partly("cp $BOX/first.xml out/r.xml; echo 还是错; false", "cp $BOX/two.xml out/r.xml")
        ok, text = gate.check(self.repo, self.repo, {"app/src/list.txt"}, whole=True)
        self.assertFalse(ok)
        self.assertEqual(len(self.lines("runs")), 1)
        self.assertIn("没跑到、仍算没过的（1 个）", text)
        self.assertIn("BTest#a：漏了登记", text)

    def test_partial_run_still_failing(self):
        """没说都跑完了、报告里有几个没过：先只重跑这几个，还报同样的错就交出去修，不整套重跑；和主分支比时不当成只差这几个。
        输出里带着连不上这类字样的也一样：测试进程自己跑完了，那几行可能只是收尾时打的。"""
        report = '<testsuite><testcase classname="ATest" name="a"/><testcase classname="BTest" name="a"><failure message="第 3 行写错了"/></testcase></testsuite>'
        (self.box / "same.xml").write_text(report)
        self.partly("cp $BOX/same.xml out/r.xml; echo 还是错; false", "cp $BOX/same.xml out/r.xml", last="echo 前面就停了")
        cfg = config.load(self.repo)
        ran = lambda **more: build.run(self.repo, self.repo, cfg, "app", "test", "J-1", **more)
        self.assertFalse(ran()[0])
        self.assertEqual(build.bad(self.repo, self.repo, "app", build.LABEL["test"], "J-1"), {})
        ok, text = ran(retry=True)[:2]
        self.assertFalse(ok)
        self.assertIn("可能还有没跑到的", text)
        self.assertEqual((len(self.lines("runs")), len(self.lines("again"))), (1, 1))
        self.assertEqual(build.bad(self.repo, self.repo, "app", build.LABEL["test"], "J-1"), {})

    def test_same_error_twice_is_real(self):
        """连着两次报一模一样的错：是真问题，不等独占再跑，直接交出去修。错变了的、超时、连不上、测试进程被停掉的，照旧独占再跑一次。"""
        report = lambda said: f'<testsuite><testcase classname="ATest" name="a"/><testcase classname="BTest" name="a"><failure message="{said}"/></testcase></testsuite>'
        for n, (first, second, times) in enumerate((("第 3 行写错了", "第 3 行写错了", 1), ("第 3 行写错了", "第 4 行写错了", 2), ("Read timed out", "Read timed out", 2),
                                                    ("Connection refused", "Connection refused", 2), ("进程被停掉", "进程被停掉", 2), ("", "", 2))):
            with self.subTest(first=first, second=second):
                (self.repo / "app/src/list.txt").write_text(f"第 {n} 回\n")
                self.partly("cp $BOX/second.xml out/r.xml; echo 还是错; false", "cp $BOX/first.xml out/r.xml")
                cfg = config.load(self.repo) | {"interrupted": ["进程被停掉"]}
                (self.box / "first.xml").write_text(report(first))
                (self.box / "second.xml").write_text(report(second))
                runs, again = len(self.lines("runs")), len(self.lines("again"))
                ran = lambda **more: build.run(self.repo, self.repo, cfg, "app", "test", f"J-{n}", **more)
                self.assertFalse(ran()[0])
                ok, text = ran(retry=True)[:2]
                self.assertEqual((ok, len(self.lines("runs")) - runs, len(self.lines("again")) - again, "一模一样" in text), (False, 1, times, times == 1))

    def test_reruns_everything_when_unsure(self):
        """命令没说都跑完了、没过的太多、重跑的对不上名字：照旧整套重跑，不能拿几个用例当全部。"""
        many = "".join(f'<testcase classname="B{n}Test" name="a"><failure/></testcase>' for n in range(build.FEW + 1))
        for n, (again, how) in enumerate((("cp $BOX/good.xml out/r.xml", {"last": "echo 前面就停了"}),
                                          ("cp $BOX/good.xml out/r.xml", {"test": "cp $BOX/many.xml out/r.xml"}),
                                          ("cp $BOX/other.xml out/r.xml", {}), ("true", {}))):
            with self.subTest(n):
                (self.box / "many.xml").write_text(f"<testsuite>{many}</testsuite>")
                (self.repo / "app/src/list.txt").write_text(f"第 {n} 回\n")
                self.partly(again, **how)
                before = len(self.lines("runs"))
                self.assertFalse(gate.check(self.repo, self.repo, {"app/src/list.txt"}, whole=True)[0])
                self.assertEqual(len(self.lines("runs")) - before, 2)

    def test_review_findings_stop_the_whole_gate(self):
        """评审要改代码：同时在跑的整批门禁马上停（命令和它起的进程一起），不等它跑完；已经查出来的错一起交回去改；改完照样全部验过才合入。"""
        slow = "[ -e $BOX/fixed ] || { sleep 300 & echo $! > $BOX/child; wait; }"
        self.configure(TOML.replace("[modules.app]", f'[modules.app]\nquick = "true"\nfull = \'echo start >> "$BOX/full"; {slow}; echo end >> "$BOX/full"\'', 1))
        issue = {"ticket": "T1", "file": "app/src/a.txt:1", "problem": "写错了", "violates": "T1.1"}
        work = ticket("T1", ["put app/src/a.txt 一", "selftest"], ["put app/src/a.txt 二", f"put {self.box}/fixed 好", "selftest"])
        key = self.batch(work, review_script=[["until full", "say " + json.dumps({"blocking": [issue], "checked": [], "suggestions": []})], []])
        started = time.time()
        b = self.run_job(key)
        self.assertEqual((b["state"], self.lines("full")), ("delivered", ["start", "start", "end"]))
        self.assertLess(time.time() - started, 100)
        self.assertFalse(watchdog.alive(int(self.lines("child")[0])))
        self.assertEqual([r["what"].split("-")[0] for r in records.rows(self.repo) if r["step"] == "cancelled"], ["full"])

    def test_stopped_gate_leaves_the_queue(self):
        """还在排队的检查，叫停了就不排了，排队记录和占着的都放开。"""
        lanes, channels.BUILD_LANES = channels.BUILD_LANES, 1
        self.addCleanup(lambda: setattr(channels, "BUILD_LANES", lanes))
        lock = store.HOME / "channels" / "build-0.lock"
        lock.parent.mkdir(parents=True)
        busy, stop, out = open(lock, "a"), threading.Event(), []
        fcntl.flock(busy, fcntl.LOCK_EX)

        def body() -> None:
            try:
                with channels.cancellable(stop), channels.build(self.repo, heavy=True):
                    out.append("跑了")
            except channels.Cancelled:
                out.append("停了")
        t = threading.Thread(target=body, daemon=True)
        t.start()
        until(lambda: channels.waiting())
        stop.set()
        t.join(10)
        busy.close()
        self.assertEqual((out, channels.waiting()), (["停了"], []))

    def test_failures_found_before_the_stop_are_kept(self):
        """叫停时已经查出来的错照样报出来；一个错都没查出来的，不能说成过了。"""
        module = lambda n, test: f"\n[modules.{n}]\npath = \"{n}\"\ntest = '{test}'\n"
        for first, kept in (("echo 真错了; false", True), ("true", False)):
            with self.subTest(first):
                self.configure('main = "main"\n' + module("aa", first) + module("bb", f'echo 1 >> "$BOX/bb{int(kept)}"; sleep 300'), **{"aa/a.txt": first, "bb/a.txt": first})
                stop = threading.Event()
                threading.Thread(target=lambda: (until(lambda: self.lines(f"bb{int(kept)}"), 30), stop.set()), daemon=True).start()
                try:
                    with channels.cancellable(stop):
                        ok, text = gate.check(self.repo, self.repo, {"aa/a.txt", "bb/a.txt"}, whole=True)
                    self.assertEqual((ok, "真错了" in text, kept), (False, True, True))
                except channels.Cancelled:
                    self.assertFalse(kept)

    ONE = 'one = \'echo "$FACTORY_TEST" >> "$BOX/one"; ! grep -rq 坏 src\'\n'

    def test_single_test(self):
        """开发能单跑一个测试：结果记下来、不算通过，自测照样要跑；评审看得到先没过后过了，拿它当证据；没配的用不了。"""
        self.configure(TOML + self.ONE)
        work = ticket("T1", ["put app/src/a.txt 坏", "test app ATest", "put app/src/a.txt 好", "test app ATest", "test web ATest", "selftest"])
        rows = []
        real = review._records
        b = self.run_job(self.batch(work))
        self.assertEqual((b["state"], self.lines("one"), self.lines("runs")), ("delivered", ["ATest", "ATest"], ["run"]))
        ran = [r for r in records.rows(self.repo) if r["step"] == "one"]
        self.assertEqual([(r["case"], r["ok"]) for r in ran], [("ATest", False), ("ATest", True)])
        j = SimpleNamespace(project=self.repo, target="B1", wt=self.repo, cfg=config.load(self.repo))
        rows = real(j)
        self.assertTrue(any("ATest：没过" in r for r in rows) and rows[[("ATest：没过" in r) for r in rows].index(True) + 1].endswith("ATest：过了"))
        given = review._checks(j)
        flaws = lambda p, given=given: review._flaws(j, {"blocking": [], "checked": [{"id": "T1.1", **p}]}, {"T1.1": "先复现"}, {"T1.1"}, given, "main", {})
        self.assertEqual(flaws({"record": "- " + rows[0]}), [])
        self.assertIn("这一行，照抄", flaws({"record": "12-24 10:00 app 快测：过了"})[0])
        self.assertTrue(flaws({"record": "12-24 10:00 app 快测：过了"}, given + "\n- 12-24 10:00 app 快测：过了"))     # 没真跑过的
        self.assertTrue(flaws({"record": rows[0]}, ""))         # 没给它看过的
        # 过了的构建再多，也不把单跑的记录挤没
        for n in range(review.CHECKED + 5):
            records.add(self.repo, step="build", module=f"m{n}", job=ran[0]["job"], ok=True, seconds=1)
        self.assertTrue(rows[0] in real(j) and len(real(j)) == review.CHECKED and "没列的不等于没跑" in review._checks(j))
        # 评审时整批门禁还在跑，又记了很多条，给它看的那几行已经列不下了：它照抄的照样算数
        for n in range(review.CHECKED + 5):
            records.add(self.repo, step="full", module=f"m{n}", job=ran[0]["job"], ok=True, seconds=1)
        self.assertNotIn(rows[0], real(j))
        self.assertEqual(flaws({"record": rows[0]}), [])
        t = {**work, "allowed_paths": ["app/"]}
        self.assertIn("test <模块> <测试名>", session.single(j.cfg, {"app"}))
        self.assertIn(real(j)[0], review._prompt(j, {**b, "tickets": [{**t, "told": "先复现再改"}]}))
        self.assertEqual(session.single(config.parse(TOML)), "")

    def test_single_runs_use_fresh_upstream(self):
        """单跑一个测试、单独对照几个用例的命令不在计划里：依赖的模块内容变了照样先构建，不拿旧产物；没变的不重复构建。"""
        (self.repo / "lib").mkdir()
        (self.repo / "lib/a.txt").write_text("旧\n")
        run = 'echo "$(cat ../lib/out/a.txt)" >> "$BOX/used"; '
        self.configure(TOML + 'deps = ["lib"]\nreports = "out/*.xml"\n' + f"one = '{run}true'\nagain = '{run}false'\n"
                       + '\n[modules.lib]\npath = "lib"\nbuild = \'echo lib >> "$BOX/builds"; mkdir -p out; cp a.txt out/\'\n', **{".gitignore": "out/\n.factory/\n"})
        for text in ("旧", "旧", "新"):
            (self.repo / "lib/a.txt").write_text(text + "\n")
            git(self.repo, "add", "-A")
            git(self.repo, "commit", "-q", "--allow-empty", "-m", "库动了")
            gate.recheck(self.repo, "main", "app", ["ATest#a"], set(), "J1")
            with contextlib.redirect_stdout(io.StringIO()):
                gate._one(self.repo, self.repo, ["app", "ATest"], "J1")
        self.assertEqual(self.lines("used"), ["旧"] * 4 + ["新"] * 2)
        self.assertEqual(len(self.lines("builds")), 4)      # 两个工作间各构建两次：头一次，内容变了那次

    def test_old_failure_is_not_repeated_when_its_files_changed(self):
        """检查读了没登记的文件：同一个作业里那份文件改好了，要重新检查，不给上次的旧报错，并提醒登记；没变的照旧不重跑。"""
        self.configure('main = "main"\nignore = ["plan/**"]\n[modules.app]\npath = "app"\n'
                       'lint = """echo x >> $BOX/ran; ! grep -l 坏 ../plan/*.md"""\n', **{"plan/list.md": "坏\n"})
        cfg = config.load(self.repo)
        engine_git.hide_state(self.repo)
        run = lambda: build.run(self.repo, self.repo, cfg, "app", "lint", "J1")[0]
        (self.repo / "plan/list.md").write_text("坏了\n")
        self.assertEqual((run(), run(), len(self.lines("ran"))), (False, False, 1))
        (self.repo / "plan/list.md").write_text("好\n")
        self.assertEqual((run(), len(self.lines("ran"))), (True, 2))
        here = SimpleNamespace(project=self.repo, cfg=cfg)
        self.assertIn("app 读 plan/list.md", job._unseen(here))
        here.cfg["modules"]["app"]["inputs"] = ["plan/**"]
        self.assertEqual(job._unseen(here), "")

    def test_old_failure_is_not_repeated_when_the_error_names_no_file(self):
        """检查读了不归任何模块的脚本，报错里又没提是哪份：脚本改了也重新检查；只改了别的模块、工厂的设计文档的，照旧不重跑。"""
        self.configure('main = "main"\nignore = ["deploy/**"]\n[modules.app]\npath = "app"\n'
                       'lint = "echo x >> $BOX/ran; echo 恢复失败; ! grep -q 坏 ../deploy/run.sh"\n[modules.lib]\npath = "lib"\n',
                       **{"deploy/run.sh": "坏\n", "lib/a.txt": "一\n"})
        cfg = config.load(self.repo)
        engine_git.hide_state(self.repo)
        run = lambda: build.run(self.repo, self.repo, cfg, "app", "lint", "J1")[0]
        self.assertFalse(run())
        (self.repo / "lib/a.txt").write_text("二\n")
        store.write_text(self.repo / "factory/design/x.md", "设计\n")
        self.assertEqual((run(), len(self.lines("ran"))), (False, 1))
        (self.repo / "deploy/run.sh").write_text("还是坏的\n")
        self.assertEqual((run(), run(), len(self.lines("ran"))), (False, False, 2))
        (self.repo / "deploy/run.sh").write_text("好\n")
        self.assertEqual((run(), len(self.lines("ran"))), (True, 3))
        self.assertIn("app 读 deploy/run.sh", job._unseen(SimpleNamespace(project=self.repo, cfg=cfg)))

    def test_untried_is_not_called_a_pass(self):
        """快测一个用例都没跑到：说明白只验了编译，跳过时也不改口；跑到了的、整套测试过了的照常说通过。"""
        report = lambda n: f'mkdir -p out; echo "<testsuite>{"<testcase classname=\\\"ATest\\\" name=\\\"a\\\"/>" * n}</testsuite>" > out/r.xml'
        config_text = lambda n: f"main = \"main\"\n[modules.app]\npath = \"app\"\ntest = '{report(1)}'\nquick = '{report(n)}'\nreports = \"out/*.xml\"\n"
        said = lambda: gate.check(self.repo, self.repo, {"app/src/list.txt"}, whole=True)
        self.configure(config_text(0), **{"app/tests/ATest.java": "测试\n", ".gitignore": "out/\n.factory/\n"})
        for _ in range(2):
            ok, text = said()
            self.assertTrue(ok)
            self.assertIn("一个用例都没跑", text)
        self.assertIn("只验了编译", records.report(self.repo))
        self.assertTrue(build.run(self.repo, self.repo, config.load(self.repo), "app", "test")[0])
        self.assertNotIn("一个用例都没跑", said()[1])
        self.configure(config_text(1))
        self.assertNotIn("一个用例都没跑", said()[1])

    RULES = ('\n[[rules]]\npaths = ["**/*.java"]\nfile = "rules/java.md"\n\n[[rules]]\npaths = ["app/web/**"]\nfile = "rules/web.md"\n'
             '\n[[rules]]\npaths = ["app/pay/**"]\nfile = "rules/pay.md"\nfor = ["review"]\n\n[[rules]]\npaths = ["app/**"]\nfile = "rules/design.md"\nfor = ["design"]\n')
    RULE_FILES = {"rules/java.md": "一行最多 120 字\n", "rules/web.md": "页面用现成组件\n", "rules/pay.md": "金额不许用浮点数\n", "rules/design.md": "接口最多 5 个参数\n"}

    def test_rules_by_path(self):
        """规则按要改的路径给：只给对得上的那几份，写代码的和评审的看同一份；不写代码的不带。看主分支上的，本批改过的不算。"""
        self.configure(TOML + self.RULES, **self.RULE_FILES, **{"app/java/A.java": "x\n", "app/web/a.ts": "x\n"})
        cfg = config.committed(self.repo)

        def given(reader: str, *paths: str) -> str:
            text = session.rules(self.repo, cfg, reader, paths, self.repo)
            return "".join(k for k, said in (("J", "120 字"), ("W", "现成组件"), ("P", "浮点数"), ("D", "5 个参数")) if said in text)
        self.assertEqual([given("code", "app/java/"), given("code", "app/web/a.ts"), given("code", "app/java/New.java"), given("code", "docs/a.md"), given("code", "app/")],
                         ["J", "W", "J", "", "JW"])
        self.assertEqual([given("review", "app/pay/B.java"), given("code", "app/pay/B.java"), given("design", "app"), given("design", "docs/a.md")], ["JP", "J", "D", ""])
        self.assertEqual(given("code", "app/fresh"), "J")                     # 还没有文件的新目录：可能写 Java，不可能是 app/web 下的
        (self.repo / "rules/java.md").write_text("随便写\n")
        self.assertEqual(given("code", "app/java/"), "J")
        t = {**ticket("T1", []), "allowed_paths": ["app/java/"]}
        fake = SimpleNamespace(project=self.repo, wt=self.repo, cfg=cfg)
        said = develop._prompt(fake, {"id": "B1", "tickets": [t]}, t, False)
        self.assertIn("一行最多 120 字", said)
        self.assertNotIn("现成组件", said)
        self.assertNotIn("120 字", session.system("requirement", str(self.repo)))      # 需求会话不带写代码的规则
        self.assertRaises(ValueError, config.parse, '[[rules]]\npaths = ["a"]\n')
        self.assertRaises(ValueError, config.parse, '[[rules]]\npaths = ["a"]\nfile = "x"\nfor = ["所有人"]\n')
        self.configure(TOML + '\n[[rules]]\npaths = ["a"]\nfile = "没有.md"\n')
        self.assertRaises(ValueError, config.committed, self.repo)

    def test_habits_come_and_go(self):
        """几张工单反复犯的错自动提醒写新工单的，带着具体数字；后来的工单不再犯，自己就撤掉。"""
        def tried(n: int, text: str) -> None:
            records.add(self.repo, step="lint", module="app", job="J1", ticket=f"T{n}", ok=not text, skipped=False, seconds=1, wait_seconds=0, why=records.reasons(text))
        for n in range(3):
            self.assertEqual(records.habits(self.repo, {"app"}), [])
            tried(n, f"[WARN] src/a/A{n}.java:[12,5] LineLength: 本行字符数 14{n}个，最多：120个")
        self.assertEqual(records.habits(self.repo, {"app"}), ["[WARN] LineLength: 本行字符数 142个，最多：120个"])
        self.assertEqual(records.habits(self.repo, {"web"}), [])
        t = ticket("T9", [])
        self.assertIn("最多：120个", develop._prompt(SimpleNamespace(project=self.repo, wt=self.repo, cfg=config.committed(self.repo)), {"id": "B1", "tickets": [t]}, t, False))
        for n in range(10, 10 + records.LATELY):
            tried(n, "")
        self.assertEqual(records.habits(self.repo, {"app"}), [])

    def test_long_rules_reminded(self):
        """规则文件太长的，每日检查提醒精简。"""
        self.configure(TOML + '\n[[rules]]\npaths = ["app/**"]\nfile = "rules/a.md"\n', **{"rules/a.md": "长" * (config.RULES_LONG + 1)})
        fake = SimpleNamespace(wt=self.repo, cfg=config.committed(self.repo))
        self.assertIn("rules/a.md", job._long_rules(fake))
        (self.repo / "rules/a.md").write_text("短\n")
        self.assertEqual(job._long_rules(fake), "")

    def test_outside_material(self):
        """项目声明的外部资料目录：会话读得到、提示里写明；没声明的、藏着凭据或工厂状态的照旧不行。"""
        docs, wt = self.box / "platform/docs", self.repo / ".factory/worktrees/W1"
        docs.mkdir(parents=True)
        (docs / "api.md").write_text("接口\n")
        (docs / ".env").write_text("x\n")
        (self.box / "platform/.factory").mkdir()
        self.configure('read = ["../platform/docs"]\n' + TOML)
        git(self.repo, "worktree", "add", "-q", "--detach", str(wt), "main")

        def read(cwd: Path, path: Path, tool: str = "Read") -> int:
            return subprocess.run([sys.executable, str(SRC / "hooks/guard.py")], text=True, stderr=subprocess.DEVNULL,
                                  input=json.dumps({"cwd": str(cwd), "tool_name": tool, "tool_input": {"file_path" if tool == "Read" else "path": str(path)}})).returncode
        self.assertEqual([read(wt, docs / "api.md"), read(self.repo, docs, "Grep"), read(wt, docs / ".env"), read(wt, self.box / "platform/other.md")], [0, 0, 2, 2])
        self.assertIn(str(docs), session._rules(str(self.repo)))
        self.assertEqual(scheduler.ready(self.repo), "")
        for bad in ("../platform", "~", "~/.ssh/x", "/", str(self.repo / ".factory/scenarios")):
            self.assertRaises(ValueError, config.readable, self.repo, {"read": [bad]})

    def test_verify_whole_main(self):
        """接手已有项目：用户要求时把主分支的全部模块完整验一遍，以前就有的问题先提出来，不算到新批次头上。"""
        self.configure('main = "main"\n\n[modules.app]\npath = "app"\ntest = \'echo app >> "$BOX/ran"\'\n\n'
                       '[modules.old]\npath = "old"\ntest = \'echo old >> "$BOX/ran"; false\'\n', **{"old/a.txt": "x\n"})
        cli._projects(lambda known: known | {str(self.repo)})
        with mock.patch.object(cli, "_here", return_value=self.repo):
            self.assertIn("还没完整验过", cli._verified(self.repo))
            cli.verify()
        self.assertTrue(scheduler._daily_due(self.repo))
        self.run_kind("daily", "today")
        self.assertEqual(set(self.lines("ran")), {"app", "old"})
        self.assertIn("修好：模块 old", store.load(self.repo, "requirements", "R-001")["text"])
        self.assertIn("最近一次检查没过", cli._verified(self.repo))
        self.assertEqual(scheduler._daily_due(self.repo), "")

    def test_rebase_fix_limited(self):
        """变基后架构修不好的，停下问用户，本批不合进主分支。"""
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
        self.assertIn("受保护的路径", "".join(design.ticket_flaws(design_job, {**self.TICKET, "allowed_paths": ["docs/api/"]}, "工单", rid)))
        self.assertIn("只写路径", "".join(design.ticket_flaws(design_job, {**self.TICKET, "assertions": ["app/ATest.java（挪到别处）"]}, "工单", "R-001")))
        qid = questions.ask(self.repo, {
            "title": "要改接口文档", "detail": "新字段要写进去", "options": [{"label": "同意", "effect": "改文档", "change": True, "grant": ["docs/api/a.md"]}],
            "recommend": 0, "basis": "项目已有文档", "reason": "文档要和接口一致", "cost": "无", "reversible": True, "costs_money": False, "business": False}, requirement=rid)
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
        self.assertEqual((b["state"], self.lines("quick"), self.lines("runs")), ("delivered", ["quick"] * 2, []))
        self.assertEqual((set(self.lines("changed")), self.lines("again")), ({"app/src/a.txt"}, ["1"]))

    def test_memory_warning_still_counts_free(self):
        """系统报内存偏紧时按实际空闲的算，告急或读不到才当没有。"""
        for said, free in (("1\n60\n", 60), ("2\n44\n", 44), ("2\n9\n", 9), ("4\n44\n", 0), ("", 0)):
            with mock.patch.object(resources.subprocess, "run", return_value=SimpleNamespace(stdout=said)):
                self.assertEqual(resources.free_percent(), free, said)

    def test_build_lanes(self):
        """整批的构建留一条通道不用，工单的不用排在它后面；内存吃紧时一次只跑一个构建。"""
        lanes, channels.BUILD_LANES = channels.BUILD_LANES, 2      # 几条通道随机器变，这里固定成两条
        self.addCleanup(lambda: setattr(channels, "BUILD_LANES", lanes))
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

    def test_merging_uses_the_last_lane(self):
        """工单占着别的通道，留给工单的那条空着：正在合入的整批构建可以用，普通的整批构建照旧等。"""
        free, resources.free_percent = resources.free_percent, lambda: 50
        self.addCleanup(lambda: setattr(resources, "free_percent", free))
        lanes, channels.BUILD_LANES = channels.BUILD_LANES, 2
        self.addCleanup(lambda: setattr(channels, "BUILD_LANES", lanes))
        for key, merging in (("J-1", False), ("J-2", True)):
            store.save(self.repo, "jobs", key, {"id": key, "kind": "batch", "state": "running", "merging": merging})
        entered, waiting = threading.Event(), threading.Event()

        def enter(key: str, inside: threading.Event) -> threading.Thread:
            def body() -> None:
                with channels.build(self.repo, key, heavy=True):
                    inside.set()
            t = threading.Thread(target=body, daemon=True)
            t.start()
            return t
        with channels.build(self.repo):         # 工单占着第一条
            plain = enter("J-1", waiting)
            self.assertFalse(waiting.wait(3 * channels.POLL))
            merging = enter("J-2", entered)
            self.assertTrue(entered.wait(10))
            merging.join(5)
            self.assertFalse(waiting.is_set())
        plain.join(10)
        self.assertTrue(waiting.is_set())

    def test_busy_processor_runs_one_build(self):
        """处理器没空时一次只跑一个构建，有空了再放第二个；内存够也一样。"""
        free, resources.free_percent = resources.free_percent, lambda: 50
        self.addCleanup(lambda: setattr(resources, "free_percent", free))
        resources.idle_percent = lambda: 5
        inside = threading.Event()

        def second():
            with channels.build(self.repo):
                inside.set()
        with channels.build(self.repo):         # 没有别的在跑：再忙也放第一个进来
            t = threading.Thread(target=second)
            t.start()
            self.assertFalse(inside.wait(1.5))
            resources.idle_percent = lambda: 50
            self.assertTrue(inside.wait(5))
        t.join()

    def test_idle_is_what_the_processor_really_did(self):
        """空闲按最近一小段时间的计数算；刚开始看、读不到、隔了很久才又来看的都不当作有空。"""
        now, ticks = [100.0], [(0, 0)]
        for name, fake in (("_ticks", lambda: ticks[0]), ("_seen", []), ("time", type("T", (), {"monotonic": staticmethod(lambda: now[0])}))):
            self.addCleanup(setattr, resources, name, getattr(resources, name))
            setattr(resources, name, fake)

        def later(seconds: float, idle: int, total: int) -> float:
            now[0] += seconds
            ticks[0] = (ticks[0][0] + idle, ticks[0][1] + total)
            return self.real_idle()
        self.assertEqual(self.real_idle(), 0)
        self.assertEqual(later(1, 90, 100), 0)          # 才看了 1 秒
        self.assertEqual(later(9, 210, 900), 30)
        self.assertEqual(later(10, 0, 1000), 0)         # 早先的空闲不算数
        self.assertEqual(later(60, 5000, 6000), 0)      # 隔了一分钟：重新看起
        ticks[0] = None
        self.assertEqual(self.real_idle(), 0)

    def test_merging_builds_first(self):
        """占着合入位置的那批排构建通道时排最前，后面的都在等它；放开合入位置就不再优先。"""
        free, resources.free_percent = resources.free_percent, lambda: 50
        self.addCleanup(lambda: setattr(resources, "free_percent", free))
        lanes, channels.BUILD_LANES = channels.BUILD_LANES, 1
        self.addCleanup(lambda: setattr(channels, "BUILD_LANES", lanes))
        entered, queue = [], store.HOME / "channels/queue/build"

        def enter(tag: str, key: str) -> threading.Thread:
            def body() -> None:
                with channels.build(self.repo, key, heavy=False):
                    entered.append(tag)
            t = threading.Thread(target=body, daemon=True)
            t.start()
            return t
        for key in ("J-1", "J-2"):
            store.save(self.repo, "jobs", key, {"id": key, "kind": "batch", "state": "running"})
        with channels.merge(self.repo, "J-2"):
            self.assertTrue(store.load(self.repo, "jobs", "J-2")["merging"])
            with channels.build(self.repo, heavy=False):
                first = enter("普通的", "J-1")
                until(lambda: len(list(queue.glob("*.json"))) == 1)
                second = enter("在合入的", "J-2")
                until(lambda: len(list(queue.glob("*.json"))) == 2)
            first.join(20), second.join(20)
        self.assertEqual(entered, ["在合入的", "普通的"])
        self.assertFalse(store.load(self.repo, "jobs", "J-2")["merging"])

    def test_twins_found(self):
        """新写的方法、常量、正则，同一种语言的别处已有一样的：自测和评审都提示；本来就有的、别的语言的、很多地方都这么叫的不提。"""
        java = lambda name, body: f"class {name} {{\n{body}}}\n"
        method = lambda n: f"    private static String {n}(String text) {{\n        return text;\n    }}\n"
        self.configure(TOML, **{
            "app/src/Old.java": java("Old", method("parseIntent") + method("toView") + '    static final Pattern ID = Pattern.compile("^[1-9][0-9]{0,18}$");\n'),
            "app/src/Mine.java": java("Mine", method("already")), "app/src/Other.java": java("Other", method("already") + method("toView")),
            "app/src/Third.java": java("Third", method("toView")), "app/src/page.ts": "export function onlyScript() {\n}\n"})
        added = java("Mine", method("already") + method("parseIntent") + method("toView") + method("onlyScript") + method("brandNew")
                     + '    static final Pattern NUMBER = Pattern.compile("[1-9][0-9]{0,18}");\n')
        (self.repo / "app/src/Mine.java").write_text(added)
        self.assertEqual(gate.twins(self.repo, "HEAD", {"app/src/Mine.java"}),
                         ["app/src/Mine.java 的 `[1-9][0-9]{0,18}`：app/src/Old.java:8", "app/src/Mine.java 的 `parseIntent`：app/src/Old.java:2"])
        git(self.repo, "checkout", "-q", ".")
        self.configure(TOML, **{"app/src/one.py": "def same_thing():\n    pass\n"})
        key = self.batch(ticket("T1", ["put app/src/two.py def same_thing():", "selftest"]))
        self.assertEqual(self.run_job(key)["state"], "delivered")
        self.assertIn("app/src/two.py 的 `same_thing`：app/src/one.py:1", (self.box / "last_prompt").read_text())

    def test_build_queue_first_come(self):
        """构建通道先来先跑：整批的先排上，通道一空就归它，后来的工单不抢；整批用不了的那条通道工单照用。"""
        lane = lambda i: store.HOME / "channels" / f"build-{i}.lock"
        free, resources.free_percent = resources.free_percent, lambda: 50
        self.addCleanup(lambda: setattr(resources, "free_percent", free))
        lanes, channels.BUILD_LANES = channels.BUILD_LANES, 2       # 通道数跟着机器配置变，这里只测两条的
        self.addCleanup(lambda: setattr(channels, "BUILD_LANES", lanes))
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

    def test_build_queue_short_first(self):
        """短的排到长的前面；长的只让晚到不超过它自己用时的，不会一直轮不上。"""
        free, resources.free_percent = resources.free_percent, lambda: 50
        self.addCleanup(lambda: setattr(resources, "free_percent", free))
        lanes, channels.BUILD_LANES = channels.BUILD_LANES, 1
        self.addCleanup(lambda: setattr(channels, "BUILD_LANES", lanes))
        lock = store.HOME / "channels" / "build-0.lock"
        lock.parent.mkdir(parents=True)
        busy = open(lock, "a")
        fcntl.flock(busy, fcntl.LOCK_EX)
        entered, queue, now = [], store.HOME / "channels/queue/build", time.time

        def enter(tag: str, seconds: float, late: float) -> threading.Thread:
            def body() -> None:
                with channels.build(self.repo, heavy=True, seconds=seconds):
                    entered.append(tag)
            waiting = len(list(queue.glob("*.json")))
            t = threading.Thread(target=body, daemon=True)
            with mock.patch.object(channels.time, "time", lambda: now() + late):
                t.start()
                until(lambda: len(list(queue.glob("*.json"))) == waiting + 1)
            return t

        threads = [enter("长的", 1000, 0), enter("短的", 20, 600), enter("来得太晚的短的", 20, 1100)]
        busy.close()
        for t in threads:
            t.join(10)
        self.assertEqual(entered, ["短的", "长的", "来得太晚的短的"])

    def test_build_queue_backfill(self):
        """要独自跑的在等别人跑完时：赶得及在那之前跑完的先放进去，哪怕它前面还排着赶不及的；赶不及的、说不准要多久的照旧等。"""
        free, resources.free_percent = resources.free_percent, lambda: 50
        self.addCleanup(lambda: setattr(resources, "free_percent", free))
        idle, resources.idle_percent = resources.idle_percent, lambda: 90
        self.addCleanup(lambda: setattr(resources, "idle_percent", idle))
        lanes, channels.BUILD_LANES = channels.BUILD_LANES, 3
        self.addCleanup(lambda: setattr(channels, "BUILD_LANES", lanes))
        entered, queue, stop = [], store.HOME / "channels/queue/build", threading.Event()

        def enter(tag: str, hold: threading.Event | None = None, waits: bool = True, **how) -> threading.Thread:
            def body() -> None:
                with channels.build(self.repo, **how):
                    entered.append(tag)
                    if hold:
                        hold.wait(20)
            before = len(list(queue.glob("*.json")))
            t = threading.Thread(target=body, daemon=True)
            t.start()
            until(lambda: len(list(queue.glob("*.json"))) == before + 1 if waits else tag in entered)
            return t

        threads = [enter("在跑的", stop, waits=False, seconds=600), enter("独自跑的", alone=True)]
        until(lambda: any(channels.SPARE in f.read_text() for f in queue.glob("*.json")))
        threads += [enter("太长的", seconds=2000), enter("说不准的", seconds=0)]
        threads.append(enter("短的", waits=False, seconds=30))
        self.assertEqual(entered, ["在跑的", "短的"])
        stop.set()
        for t in threads:
            t.join(20)
        self.assertEqual((sorted(entered[2:]), len(entered)), (sorted(["独自跑的", "太长的", "说不准的"]), 5))

    def test_build_queue_container_memory(self):
        """容器的内存放不下就等：不起容器的照进，赶得及在腾出来之前跑完、又放得下的先进；没有别的容器在跑时，一个就超的也让它跑。"""
        for name, value in (("free_percent", lambda: 50), ("idle_percent", lambda: 90), ("container_memory", lambda: 7.0)):
            self.addCleanup(setattr, resources, name, getattr(resources, name))
            setattr(resources, name, value)
        self.addCleanup(setattr, channels, "BUILD_LANES", channels.BUILD_LANES)
        channels.BUILD_LANES = 4
        entered, queue = [], store.HOME / "channels/queue/build"

        def enter(tag: str, hold: threading.Event | None = None, waits: bool = False, **how) -> threading.Thread:
            def body() -> None:
                with channels.build(self.repo, **how):
                    entered.append(tag)
                    if hold:
                        hold.wait(20)
            t = threading.Thread(target=body, daemon=True)
            t.start()
            until(lambda: any(channels.CROWDED in f.read_text() for f in queue.glob("*.json")) if waits else tag in entered)
            return t

        first, big = threading.Event(), threading.Event()
        threads = [enter("占 4G 的", first, seconds=600, memory=4), enter("要 9G 的", big, waits=True, seconds=1, memory=9)]
        threads += [enter("不起容器的", seconds=900), enter("短的", seconds=30, memory=2)]
        self.assertEqual(entered, ["占 4G 的", "不起容器的", "短的"])
        first.set()
        until(lambda: "要 9G 的" in entered)
        late = enter("后来的", waits=True, seconds=5, memory=2)
        self.assertNotIn("后来的", entered)
        big.set()
        for t in [*threads, late]:
            t.join(20)
        self.assertEqual(entered[3:], ["要 9G 的", "后来的"])

    def test_build_queue_backfills_what_delays_nobody(self):
        """前面在等容器内存的：等到它放得下时还在跑、但内存照样放得下两个的先进，会占掉它那份的等着；
        排在它后面也要起容器的，不挡不起容器的。"""
        for name, value in (("free_percent", lambda: 50), ("idle_percent", lambda: 90), ("container_memory", lambda: 7.0)):
            self.addCleanup(setattr, resources, name, getattr(resources, name))
            setattr(resources, name, value)
        self.addCleanup(setattr, channels, "BUILD_LANES", channels.BUILD_LANES)
        channels.BUILD_LANES = 4
        entered, queue, stop, small = [], store.HOME / "channels/queue/build", threading.Event(), threading.Event()

        def enter(tag: str, hold: threading.Event | None = None, waiting: int = 0, **how) -> threading.Thread:
            def body() -> None:
                with channels.build(self.repo, **how):
                    entered.append(tag)
                    if hold:
                        hold.wait(20)
            t = threading.Thread(target=body, daemon=True)
            t.start()
            until(lambda: len(list(queue.glob("*.json"))) == waiting if waiting else tag in entered)
            return t

        threads = [enter("占 4G 的", stop, seconds=300, memory=4), enter("要 5.5G 的", waiting=1, seconds=400, memory=5.5)]
        until(lambda: any(channels.CROWDED in f.read_text() for f in queue.glob("*.json")))
        threads.append(enter("会耽误它的", waiting=2, seconds=700, memory=2))
        threads += [enter("不起容器的", seconds=800), enter("不耽误它的", small, seconds=900, memory=1.5)]
        time.sleep(channels.POLL * 3)
        self.assertEqual(entered, ["占 4G 的", "不起容器的", "不耽误它的"])
        stop.set()
        until(lambda: "要 5.5G 的" in entered)      # 小的还在跑，它照样按时进去
        small.set()
        for t in threads:
            t.join(20)
        self.assertEqual(entered[3:], ["要 5.5G 的", "会耽误它的"])

    def test_build_queue_backfills_behind_overdue(self):
        """在跑的过了预计时间还没完：短的照样先进，不跟着等容器内存的干等；比已经超的时间还长的不进。"""
        for name, value in (("free_percent", lambda: 50), ("idle_percent", lambda: 90), ("container_memory", lambda: 7.0)):
            self.addCleanup(setattr, resources, name, getattr(resources, name))
            setattr(resources, name, value)
        self.addCleanup(setattr, channels, "BUILD_LANES", channels.BUILD_LANES)
        channels.BUILD_LANES = 4
        entered, queue, stop = [], store.HOME / "channels/queue/build", threading.Event()

        def enter(tag: str, hold: threading.Event | None = None, waiting: int = 0, **how) -> threading.Thread:
            def body() -> None:
                with channels.build(self.repo, **how):
                    entered.append(tag)
                    if hold:
                        hold.wait(20)
            t = threading.Thread(target=body, daemon=True)
            t.start()
            until(lambda: len(list(queue.glob("*.json"))) == waiting if waiting else tag in entered)
            return t

        threads = [enter("超时的", stop, seconds=300, memory=4)]
        lane = next(p for p in (store.HOME / "channels").glob("build-*.until") if store.read_json(p))
        store.write_json(lane, time.time() - 100)
        threads.append(enter("等内存的", waiting=1, seconds=1, memory=6))
        until(lambda: any(channels.CROWDED in f.read_text() for f in queue.glob("*.json")))
        threads += [enter("长的", waiting=2, seconds=500, memory=2), enter("短的", seconds=50, memory=2)]
        time.sleep(channels.POLL * 3)
        self.assertEqual(entered, ["超时的", "短的"])
        stop.set()
        for t in threads:
            t.join(20)
        self.assertEqual(sorted(entered[2:]), sorted(["等内存的", "长的"]))

    def test_build_queue_freed_memory_goes_to_the_first(self):
        """在跑的超时很久才完：排第一的还没看见内存腾出来，它写的“空到几点”已经不作数，后来的不许照着插进去。"""
        self.addCleanup(setattr, resources, "container_memory", resources.container_memory)
        resources.container_memory = lambda: 7.0
        queue, lane = store.HOME / "channels/queue/build", store.HOME / "channels/build-0.lock"
        first, me = queue / f"1{1:017.6f}-{os.getpid()}.json", queue / f"1{2:017.6f}-{os.getpid()}.json"
        store.write_json(first, [lane.name, f"{channels.NEEDS}5", channels.CROWDED, f"{channels.SPARE}{time.time() + 2400:.0f}"])
        seen, real = [], channels._channel

        @contextlib.contextmanager
        def spy(paths, project, job, ready, name, seconds, spare, memory, room, due):
            seen.append(channels._ahead(queue, me, seconds, memory, room, due))
            yield 0
        channels._channel = spy
        self.addCleanup(setattr, channels, "_channel", real)
        busy = channels._grab(lane)
        store.write_json(lane.with_suffix(".memory"), 5)
        store.write_json(lane.with_suffix(".until"), time.time() - 2400)
        for memory in (1.5, 0):
            with channels.build(self.repo, seconds=500, memory=memory):
                pass
        busy.close()        # 完了，第一位还没轮到看
        for memory in (1.5, 0):
            with channels.build(self.repo, seconds=500, memory=memory):
                pass
        self.assertEqual([channels.CROWDED in x for x in seen], [False, False, True, False])

    def test_container_memory_from_main(self):
        """容器内存看主分支上写的，工作间里还是旧数也按新的算；构建和静态检查不起容器；主分支上还没有的模块看工作间的。"""
        self.configure(TOML + "container_memory = 5\n")
        old = {"modules": {"app": {"container_memory": 2.0}, "new": {"container_memory": 6.0}}}
        self.assertEqual([build._containers(self.repo, old, *how) for how in ((["app"], "quick"), (["app"], "build"), (["app"], "lint"), (["app", "new"], "test"))], [5.0, 0, 0, 6.0])

    def test_quick_without_containers_takes_no_memory(self):
        """快测、整批的完整检查先问模块这次起不起容器：用不到的不占容器内存；说要、说不清、没配的照占；每日检查全跑，不问。"""
        listing = self.box / "changed"
        listing.write_text("app/a.sql\n")
        def need(command: str, step: str = "quick") -> float:
            text = TOML + "container_memory = 5\n" + (f"container_if = '{command}'\n" if command else "")
            if (self.repo / "factory.toml").read_text() != text:
                self.configure(text)
            return build._containers(self.repo, config.committed(self.repo), ["app"], step, self.repo, "", listing)
        used = 'grep -q "java$" "$FACTORY_CHANGED"'
        self.assertEqual([need(used), need(used, "full"), need(used, "test"), need('grep -q "sql$" "$FACTORY_CHANGED"'), need("exit 3"), need("")], [0, 0, 5.0, 5.0, 5.0, 5.0])
        self.assertEqual([need('[ "$FACTORY_STEP" = full ]'), need('[ "$FACTORY_STEP" = full ] ', "full")], [0, 5.0])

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
        self.assertIn("每日检查查出来的", r["text"])
        self.assertIn("没有交付过改到它或它上游的批次", r["text"])
        self.assertEqual([x for x in records.rows(self.repo) if x["step"] == "backstop_miss"], [])        # 不是哪一批漏的，不记成漏判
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
        self.assertEqual(self.lines("told"), ["repo 有 1 件事要告诉你：", "R-001 需求待确认：加列表"])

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
                                        "recommend": 0, "basis": "业内通行做法", "reason": "通行做法", "cost": "无", "reversible": True, "costs_money": False, "business": False}, batch="B1")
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
        for part in ("app 整套测试 1 0 0 2.0 分 2.0 分 1.0 分", "写代码 1.50", "1 CLAUDE.md 不写空方法", "B1 两处写法可以合成一处"):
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
        records.add(self.repo, step="quick", module="slow", ok=True, seconds=5)
        self.assertEqual(records.limit(self.repo, "quick", "slow"), 6000)       # 快测平常几秒，改到公共的时候差不多跑整套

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
             "basis": "模型自己的判断", "reason": "原来的走不通", "cost": "一轮", "reversible": True, "costs_money": False, "business": False, "repair": True}
        questions.hold(self.repo, questions.Stuck("修不过", q), batch="B1")        # 修不过时架构提的：自动答完多半接着撞同类错
        store.write_json(self.repo / ".factory/settings.json", {"auto_recommend": True})
        self.assertEqual(questions.auto(self.repo), [])

    def test_depends_only_on_earlier(self):
        """需求只能依赖比它早提的：写错编号的退回重给。"""
        rid = self.requirement(requirement_script=[self.say({**self.FOUND, "depends": ["R-009"]}), self.say(self.FOUND)])
        self.run_kind("requirement", rid)
        self.assertEqual((self.state("requirements", rid), self.lines("calls")), ("pending", ["requirement new", "requirement resume", "critic new scenarios"]))

    def test_withdrawn_is_not_waited_for(self):
        """撤回了的需求不会再交付：不告诉分析的会话它还没做完，也不许依赖它，不然永远开不了工。"""
        store.save(self.repo, "requirements", "R-000", {"id": "R-000", "state": "withdrawn", "title": "撤回了的那条", "text": "x"})
        rid = self.requirement(requirement_script=[self.say({**self.FOUND, "depends": ["R-000"]}), self.say(self.FOUND)])
        self.run_kind("requirement", rid)
        r = store.load(self.repo, "requirements", rid)
        self.assertEqual((r["state"], r["depends"]), ("pending", []))

    def test_check_limit_then_fix(self):
        """整体检查到了上限问用户；答完回去出修正批次，不是原样再查一遍。"""
        found = {"blocking": [{"file": "factory.toml", "problem": "缺一块", "violates": "R-001.S1"}]}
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
        self.assertEqual((view["overall"]["done"], view["overall"]["total"], view["overall"]["left"] > 0), (1, 2, True))
        self.assertEqual((view["overall"]["tickets"], view["overall"]["batches"]), ({"done": 1, "todo": 1}, {"ready": 1}))
        self.assertEqual([(t["id"], t["status"]) for t in view["batches"][0]["tickets"]], [("T1", "done"), ("T2", "todo")])
        self.assertEqual(scheduler.tick(self.repo, 1), [])
        store.write_json(store.HOME / "service.json", {"paused": False})
        self.drive(lambda: self.state("batches", "B1") == "delivered", "恢复后做完")
        stats = records.summary(self.repo)[0]
        self.assertEqual((stats["batch"], stats["tickets"], stats["first_pass"]), ("B1", 2, 2))

    def test_time_left_counts_the_whole_batch(self):
        """剩余时间按整批从开工到合入算：工单都写完、还没合入的也要时间；一个等一个的不能摊到几条线上；合入了的是 0。"""
        for n, seconds in enumerate((500, 600, 900)):
            records.add(self.repo, step="finish", batch=f"D{n}", ok=n != 1, seconds=seconds)
        records.add(self.repo, step="finish", batch="D1", ok=True, seconds=400)     # 没过又接着做的：1000
        done = {**ticket("T1"), "status": "done"}
        store.save(self.repo, "batches", "B1", {"id": "B1", "state": "ready", "requirement": "R-001", "depends": [], "tickets": [done]})
        store.save(self.repo, "batches", "B2", {"id": "B2", "state": "waiting", "requirement": "R-001", "depends": ["B1"], "tickets": [ticket("T2")]})
        store.save(self.repo, "batches", "B3", {"id": "B3", "state": "delivered", "requirement": "R-001", "depends": [], "tickets": [done]})
        records.add(self.repo, step="finish", batch="B1", ok=False, seconds=300)
        view = records.progress(self.repo, 6)
        self.assertEqual(({b["id"]: b["left"] for b in view["batches"]}, view["overall"]["left"]), ({"B1": 600, "B2": 900, "B3": 0}, 1500))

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

        def call(path: str, body: dict | None = None, origin: str = "", token: str = store.token()) -> tuple[int, dict]:
            req = urllib.request.Request(f"http://127.0.0.1:{web.PORT}{path}", data=json.dumps(body).encode() if body is not None else None,
                                         headers={"Content-Type": "application/json", **({"Origin": origin} if origin else {}), **({"X-Factory-Token": token} if token else {})})
            try:
                with urllib.request.urlopen(req) as r:
                    return r.status, json.loads(r.read() or b"{}")
            except urllib.error.HTTPError as e:
                return e.code, json.loads(e.read() or b"{}")

        self.assertEqual(call("/api/requirement", {"text": "加一个列表"}, origin="http://evil.example")[0], 403)
        for token in ("", "猜的".encode().hex()):       # 本机上的别的程序没有口令：读不到状态，替不了用户点确认
            self.assertEqual((call("/api/state", token=token)[0], call("/api/pause", {"on": True}, token=token)[0]), (401, 401))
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
        """加线减线：线占满、内存宽裕、没被限流加 1；内存紧或刚被限流减 1；每次只变 1，变完观察一会儿；上限是核数的一半。不看处理器。"""
        decide = resources.decide
        self.assertEqual(decide(1, 400, 50, 9999, 12), 2)
        self.assertEqual(decide(1, 100, 50, 9999, 12), 1)       # 刚变过，还在观察
        self.assertEqual(decide(6, 400, 50, 9999, 12), 6)       # 到上限
        self.assertEqual(decide(3, 400, 10, 9999, 12), 2)       # 内存紧
        self.assertEqual(decide(3, 400, 50, 60, 12), 2)         # 刚被限流
        self.assertEqual(decide(1, 400, 10, 60, 12), 1)         # 不低于 1
        self.assertEqual(decide(3, 400, 20, 9999, 12), 3)       # 夹在中间：不加也不减
        self.assertEqual(decide(1, 400, 50, 9999, 12, False), 1)  # 线没占满：不加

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
        self.assertEqual(gate.check(self.repo, self.repo, {"pom.xml"}, allowed=["pom.xml"]), (True, "pom.xml 不属于任何模块，这里没验，整批门禁按影响到的模块验\n没有改到需要构建或测试的模块"))     # 工单不铺开
        with self.assertRaises(questions.Stuck) as e:
            gate.check(self.repo, self.repo, {"pom.xml"}, whole=True)
        self.assertTrue(any("wide" in o for o in e.exception.draft["options"]) and not questions.flaws(e.exception.draft))
        store.save(self.repo, "batches", "B1", {"id": "B1", "state": "held", "tickets": []})
        store.write_json(store.state(self.repo) / "settings.json", {"auto_recommend": True})
        qid = questions.hold(self.repo, e.exception, batch="B1")
        self.assertEqual(questions.auto(self.repo), [])                          # 要不要跑全量不替用户定
        questions.answer(self.repo, qid, 0, always=True)
        self.assertEqual(gate._scope(self.repo, self.repo, config.load(self.repo), ["pom.xml"], None), {"app", "lib"})      # 以后都照此办：不再问
        kept, = decisions.kept(self.repo)
        decisions.forget(self.repo, kept)
        self.assertRaises(questions.Stuck, gate._scope, self.repo, self.repo, config.load(self.repo), ["pom.xml"], None)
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

    def test_commands_cannot_reach_factory(self):
        """项目命令连不上工厂的页面、读不到口令；没声明要用容器的连不上容器引擎，声明了才行。"""
        import socket
        wt = self.repo / ".factory/worktrees/W1"
        git(self.repo, "worktree", "add", "-q", "--detach", str(wt), "main")
        log = self.repo / ".factory/logs/x.log"
        run = lambda command: build.execute(self.repo, "", command, wt, dict(os.environ), 60, log, own=wt)[0]
        store.token()
        self.assertNotEqual(run(f"cat {store.HOME}/token"), 0)
        with socket.socket() as closed, socket.socket() as other:
            for s in (closed, other):
                s.bind(("127.0.0.1", 0))
                s.listen()
            with mock.patch.object(store, "PORT", closed.getsockname()[1]):
                knock = lambda s: run(f"{sys.executable} -c 'import socket; socket.create_connection((\"127.0.0.1\", {s.getsockname()[1]}), 5)'")
                self.assertNotEqual(knock(closed), 0)
                self.assertEqual(knock(other), 0)       # 别的端口照常：测试要起自己的服务
        folder = Path(tempfile.mkdtemp(dir="/tmp")).resolve()       # 套接字的路径有长度上限
        self.addCleanup(shutil.rmtree, folder)
        with socket.socket(socket.AF_UNIX) as engine, mock.patch.object(build, "CONTAINERS", (str(folder),)):
            engine.bind(str(folder / "s"))
            engine.listen()
            dial = f"{sys.executable} -c 'import socket; socket.socket(socket.AF_UNIX).connect(\"{folder}/s\")'"
            self.assertNotEqual(run(dial), 0)
            self.configure("containers = true\n" + TOML)
            self.assertEqual(run(dial), 0, log.read_text())

    def test_no_sandbox_stops(self):
        """沙箱套不上：不会悄悄不隔离就跑，整个停下。"""
        wt = self.repo / ".factory/worktrees/W1"
        git(self.repo, "worktree", "add", "-q", "--detach", str(wt), "main")
        fake = self.box / "sandbox"
        fake.write_text("#!/bin/sh\necho sandbox_apply: Operation not permitted\nexit 71\n")
        fake.chmod(0o755)
        with mock.patch.object(build, "SANDBOX", str(fake)), self.assertRaises(questions.Stuck) as stuck:
            build.execute(self.repo, "", "true", wt, dict(os.environ), 60, self.repo / ".factory/logs/x.log", own=wt)
        self.assertEqual(stuck.exception.scope, "global")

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
        whole = subprocess.run([sys.executable, str(SRC / "engine/gate.py"), "run"], cwd=wt, text=True, capture_output=True, timeout=60,
                               env={**os.environ, "FACTORY_PROJECT": str(self.repo), "FACTORY_REQUIREMENT": "R-001"})     # 需求整体检查：没有批次
        self.assertEqual((whole.returncode, "起来了" in whole.stdout), (0, True))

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
        # 答完了等落实决定的批次，也排在没开工的前面，哪怕有别的批次在等没开工的那个
        store.change(self.repo, "batches", "B2", {"state": "held", "pending_change": "Q-1"})
        store.save(self.repo, "batches", "B4", {"id": "B4", "state": "waiting", "tickets": [], "depends": ["B1"]})
        started.clear()
        scheduler.tick(self.repo, 1)
        self.assertEqual(started, ["B2"])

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
        """开发为过门禁删掉已有的测试断言，程序拦下；工单写明这条旧行为要变的放行。本批新加的断言不算已有的。"""
        (self.repo / "app/tests").mkdir()
        (self.repo / "app/tests/test_list.py").write_text("def test_a():\n    assert f() == 1\n")
        self.configure(TOML)
        (self.repo / "app/tests/test_list.py").write_text("def test_a():\n    f()\n")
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
        started = scheduler.tick(self.repo, 1)
        self.assertEqual([(j["kind"], j["target"]) for j in store.every(self.repo, "jobs") if j["id"] in started], [("checkup", q["id"])])        # 只派会话去查原因，这一批不重派
        until(lambda: self.state("jobs", started[0]) == "failed")
        self.assertEqual((len(questions.waiting(self.repo)), checkup.due(self.repo)), (1, ""))                  # 体检自己也做不成的，不添新问题、不再派

    def test_missing_tool_is_environment(self):
        """命令找不到（后台服务的环境里缺 mvn 这类）：算环境坏了，不让开发为它改代码。"""
        self.configure(TOML + 'lint = "no-such-tool-xyz --check"\n')
        with self.assertRaises(questions.Stuck) as e:
            build.run(self.repo, self.repo, config.load(self.repo), "app", "lint")
        self.assertEqual(e.exception.scope, "global")

    def test_only_users_of_the_change_are_built(self):
        """依赖本批模块的下游，用到了改动的才构建和测试；常见的文件名不算提到。"""
        (self.repo / "lib").mkdir()
        for name in ("index.txt", "Money.txt"):
            (self.repo / "lib" / name).write_text("有\n")
        (self.repo / "app/src/list.txt").write_text("用到 index\n")
        self.configure('main = "main"\n[modules.lib]\npath = "lib"\nbuild = \'echo lib >> "$BOX/builds"\'\ntest = "true"\n'
                       '[modules.app]\npath = "app"\ndeps = ["lib"]\nbuild = \'echo app >> "$BOX/builds"\'\n'
                       'test = \'echo run >> "$BOX/runs"\'\n')
        git(self.repo, "checkout", "-qb", "factory/B1")
        for name, used in (("index.txt", False), ("Money.txt", True)):
            (self.repo / "lib" / name).write_text("改了\n")
            git(self.repo, "commit", "-qam", f"改 {name}")
            if used:
                (self.repo / "app/src/list.txt").write_text("用到 Money\n")
                git(self.repo, "commit", "-qam", "app 用上")
            for f in ("runs", "builds"):
                (self.box / f).unlink(missing_ok=True)
            ok, _ = gate.check(self.repo, self.repo, engine_git.batch_files(self.repo, "main"), whole=True)
            self.assertEqual((ok, "app" in self.lines("builds"), self.lines("runs")), (True, used, ["run"] * used), name)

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

    def test_plan_headroom_decides_without_budget(self):
        """没设花费上限的看套餐真实余量：余量多不算紧、也不停；照现在的速度会用超才算紧；过了重置时刻的旧数不作数。"""
        seen = lambda used, left: records.plan_seen({"unifiedWindows": {"seven_day": {"utilization": used, "resetsAt": time.time() + left}}})
        seen(0.75, 8 * 3600)
        self.assertEqual((records.tight(), job.paused()), (False, False))
        self.assertIn("套餐本周用了 75%", cli.status())
        seen(0.75, 4 * 86400)
        self.assertEqual((records.tight(), job.paused()), (True, False))
        seen(0.99, -60)
        self.assertEqual((records.plan(), records.tight()), (None, False))
        records.plan_seen({"status": "allowed"})                                    # 没有周余量的不记
        self.assertIsNone(records.plan())

    # ---------- 不白花额度、不卡住、判定可信 ----------
    def test_synced_files_survive_second_gate(self):
        """锁文件已经在版本库里、自测时整理命令改过它：工单门禁再跑一遍照样算整理命令写的；开发自己动过的不算。"""
        self.configure(TOML + 'sync = "cat src/*.txt > ../app.lock"\nsync_files = ["app.lock"]\n', **{"app.lock": "旧\n"})
        b = self.run_job(self.batch(ticket("T1", ["put app/src/a.txt 好", "selftest"])))
        self.assertEqual((b["state"], self.lines("calls")), ("delivered", ["T1 new", "review new"]))
        self.assertIn("好", (self.repo / "app.lock").read_text())
        engine_git.hide_state(self.repo)
        self.configure(TOML + 'sync = "true"\nsync_files = ["app.lock"]\n')
        (self.repo / "app/src/a.txt").write_text("又改\n")
        (self.repo / "app.lock").write_text("手改的\n")
        self.assertEqual(gate.sync(self.repo, self.repo, set(engine_git.changed(self.repo)))[2], [])

    def test_sync_and_scope_report_broken_environment(self):
        """整理命令、范围命令用 75 报告环境坏了的，停下等环境好，不当成代码没过交给开发、也不当成“全部模块”。"""
        self.configure(TOML.replace("push = true", 'push = true\nscope = "exit 75"') + 'sync = "exit 75"\n')
        engine_git.hide_state(self.repo)
        (self.repo / "app/src/a.txt").write_text("好\n")
        with self.assertRaises(questions.Stuck) as sync:
            gate.sync(self.repo, self.repo, {"app/src/a.txt"})
        with self.assertRaises(questions.Stuck) as scope:
            gate.check(self.repo, self.repo, {"pom.xml"}, whole=True)
        self.assertEqual([(e.exception.scope, e.exception.passing) for e in (sync, scope)], [("global", True)] * 2)

    def test_fewer_failures_is_progress(self):
        """没过的模块少了一个，报错还是那几行，也算有进展，不当成“同一个错”；报错太长时开头的清单和末尾的错都留着。"""
        both = "清单\n\n[a 测试]\nAssertionError: 1\n\n[b 测试]\nAssertionError: 1"
        self.assertNotEqual(develop.signature(both), develop.signature(both.partition("\n\n[b")[0]))
        self.assertEqual(develop.signature(both), develop.signature(both.replace(": 1", ": 2")))
        cut = gate.clip("头" + "x" * 50000 + "尾")
        self.assertEqual((cut[0], cut[-1], len(cut) < 13000), ("头", "尾", True))
        many = gate.clip("清单" + "".join(f"\n\n[m{i} 测试]\n开头{i}\n" + "x\n" * 5000 + f"错在{i}" for i in range(6)) + "\n\n[短的 测试]\n一句")
        self.assertEqual([i for i in range(6) if f"[m{i} 测试]\n开头{i}" not in many or f"错在{i}" not in many], [])      # 夹在中间的模块也看得到
        self.assertTrue(many.endswith("[短的 测试]\n一句") and len(many) < 13000)

    def test_service_path_skips_sealed(self):
        """写进后台服务的 PATH 不带沙箱读不到的目录：里面和系统同名的命令，项目命令一用就报没有权限。"""
        with mock.patch.dict(os.environ, HOME=str(self.box / "user")):
            sealed, mine = self.box / "user/.claude/guard/1", self.box / "user/tools"
            (self.box / "link").symlink_to(sealed)
            sealed.mkdir(parents=True), mine.mkdir()
            with mock.patch.dict(os.environ, PATH=os.pathsep.join(map(str, (sealed, self.box / "link", mine, "/usr/bin")))):
                got = cli._service_env()["PATH"].split(os.pathsep)
        self.assertEqual((str(sealed) in got, str(self.box / "link") in got, str(mine) in got), (False, False, True))

    def test_daily_keeps_checking_what_failed(self):
        """每日检查没过的模块全部写进修复需求，下回没改到也再验，都过了才算好；期间用户又要求完整验一遍的不丢。"""
        self.configure('main = "main"\n' + "".join(f'\n[modules.{m}]\npath = "{m}"\ntest = \'echo {m} >> "$BOX/ran"; test ! -e "$BOX/bad-{m}"\'\n' for m in "ab"),
                       **{"a/x.txt": "1\n", "b/x.txt": "1\n"})
        scheduler.tick(self.repo, 0)
        (self.box / "bad-a").touch(), (self.box / "bad-b").touch()
        for m in "ab":
            (self.repo / m / "x.txt").write_text("2\n")
        git(self.repo, "commit", "-qam", "改坏了")
        self.run_kind("daily", "d1")
        daily = self.repo / ".factory/daily.json"
        self.assertEqual(sorted(store.read_json(daily)["bad"]), ["a", "b"])
        self.assertIn("[a 测试]", store.load(self.repo, "requirements", "R-001")["text"])
        self.assertIn("[b 测试]", store.load(self.repo, "requirements", "R-001")["text"])
        self.assertEqual(store.load(self.repo, "requirements", "R-001")["text"].count("没有交付过改到它"), 1)       # 来历一样的只说一句
        (self.box / "bad-a").unlink()
        self.run_kind("daily", "d2")
        self.assertEqual((store.read_json(daily)["ok"], store.read_json(daily)["bad"]), (False, ["b"]))
        (self.box / "bad-b").unlink()
        self.run_kind("daily", "d3")
        self.assertEqual((store.read_json(daily)["ok"], store.read_json(daily)["bad"]), (True, []))

    def test_daily_sweeps_weekly(self):
        """标了 daily 的项目：平时只跑标了的和上次没过的，满 7 天才把上回全验以后改到的都验一遍，平时的通过不顶替它；
        主分支这几天没再变也补。一个都没标的照旧每天全验（别的用例在测）。"""
        self.configure('main = "main"\n' + "".join(f'\n[modules.{m}]\npath = "{m}"\ndeps = {json.dumps(d)}\ntest = \'echo {m} >> "$BOX/ran"; test ! -e "$BOX/bad-{m}"\'\n{x}'
                                                     for m, d, x in (("a", [], ""), ("b", [], ""), ("scan", ["a"], "daily = true\n"))), **{f"{m}/x.txt": "1\n" for m in ("a", "b", "scan")})
        scheduler.tick(self.repo, 0)
        daily, days = self.repo / ".factory/daily.json", lambda n: time.strftime("%Y-%m-%d %H:%M:%S", time.localtime(time.time() - n * 86400))

        def day(change: str = "", **state) -> list[str]:
            if change:
                (self.repo / change / "x.txt").write_text(f"{time.time()}\n")
                git(self.repo, "commit", "-qam", f"改了 {change}")
            (self.box / "ran").write_text("")
            store.update(daily, lambda d: d.update({"date": "2000-01-01", **state}))
            if scheduler._daily_due(self.repo):
                self.run_kind("daily", "d")
            return self.lines("ran")
        self.assertEqual(day("a"), ["a", "scan"])                                       # 头一回全验
        self.assertEqual(day("a"), ["scan"])                                            # 平时只跑标了的
        self.assertEqual(day("b"), [])                                                  # 改动影响不到它的，不跑
        self.assertEqual(store.read_json(daily)["ok"], True)
        self.assertEqual(day(swept_at=days(6)), [])
        self.assertEqual(day(swept_at=days(7)), ["a", "b"])                             # 主分支没再变：也把这几天改到的补验，平时的通过不算
        (self.box / "bad-a").touch()
        self.assertEqual(day("a", swept_at=days(7)), ["a", "a", "scan"])
        self.assertEqual((day(change="b"), store.read_json(daily)["bad"]), (["a", "a"], ["a"]))         # 没过的平时也接着验
        (self.box / "bad-a").unlink()
        self.assertEqual((day(change="scan"), store.read_json(daily)["bad"]), (["a", "scan"], []))
        self.assertEqual(day(swept_at=days(7)), ["b"])                                  # 全验没过那回以后改到的，下回全验还在
        self.assertEqual(day(whole="现在", swept_at=days(1)), [])                       # 用户要全验：都验过同样的内容，跳过
        self.assertEqual(store.read_json(daily)["swept_at"][:10], time.strftime("%Y-%m-%d"))

    def test_daily_waits_for_hour(self):
        """没到钟点不做每日检查，免得占着用户还在用的机器；到了才做。用户要求完整验的不等。钟点可改。"""
        scheduler.tick(self.repo, 0)
        daily, day = self.repo / ".factory/daily.json", time.strftime("%Y-%m-%d")
        (self.repo / "app/src/b.txt").write_text("新\n")
        git(self.repo, "add", "-A")
        git(self.repo, "commit", "-qm", "主分支变了")

        def due(hour: int, **state) -> str:
            store.update(daily, lambda d: d.update({"date": "2000-01-01", "whole": "", **state}))
            with mock.patch.object(scheduler, "DAILY_AT", 5), mock.patch.object(scheduler.time, "localtime", return_value=SimpleNamespace(tm_hour=hour)), \
                    mock.patch.object(scheduler.time, "strftime", return_value=day):
                return scheduler._daily_due(self.repo)
        self.assertEqual((due(0), due(4), due(5), due(23)), ("", "", day, day))
        self.assertEqual(due(0, date="", whole="现在"), day)
        self.assertEqual(due(0, date=""), day)                                          # 答完范围、环境好了接着验的
        job.service(daily_at=2)
        self.assertEqual((due(1), due(2)), ("", day))

    def test_daily_skips_modules_being_fixed(self):
        """正在修的模块，每日检查不白跑它的测试，格式、构建和依赖它的模块照验，不算通过；修完当天就补验。等用户确认的、用户要求完整验的照跑。"""
        self.configure('main = "main"\n' + "".join(f'\n[modules.{m}]\npath = "{m}"\ndeps = {json.dumps(d)}\nbuild = \'echo build-{m} >> "$BOX/ran"\'\ntest = \'echo {m} >> "$BOX/ran"; test ! -e "$BOX/bad-{m}"\'\n'
                                                     for m, d in (("a", []), ("b", ["a"]))), **{"a/x.txt": "1\n", "b/x.txt": "1\n"})
        scheduler.tick(self.repo, 0)
        daily, ran = self.repo / ".factory/daily.json", lambda: [x for x in self.lines("ran") if not x.startswith("build")]
        (self.box / "bad-a").touch()
        (self.repo / "a/x.txt").write_text("2\n")
        git(self.repo, "commit", "-qam", "改坏了")
        self.run_kind("daily", "d1")
        self.assertEqual((ran(), store.read_json(daily)["bad"]), (["a", "a", "b"], ["a"]))
        self.run_kind("daily", "d2")                                                    # 修复需求还没确认，没人在修：照验
        self.assertEqual((ran().count("a"), store.read_json(daily)["waiting"]), (4, []))
        store.change(self.repo, "requirements", "R-001", {"state": "running", "confirmed": store.now()})
        (self.repo / "a/x.txt").write_text("3\n")
        git(self.repo, "commit", "-qam", "别人又改了")
        self.run_kind("daily", "d3")
        now = store.read_json(daily)
        self.assertEqual((ran().count("a"), ran().count("b"), self.lines("ran").count("build-a")), (4, 2, 2))
        self.assertEqual((now["ok"], now["bad"], now["waiting"], now["ok_head"] == now["head"]), (False, ["a"], ["a"], False))
        self.assertEqual(len(store.every(self.repo, "requirements")), 1)
        store.update(daily, lambda d: d.update(date=time.strftime("%Y-%m-%d")))
        self.assertEqual(scheduler._daily_due(self.repo), "")                           # 还在修：今天不再验
        store.update(daily, lambda d: d.update(whole="现在"))
        self.run_kind("daily", "d4")
        self.assertEqual((ran().count("a"), store.read_json(daily)["waiting"]), (6, []))   # 用户要完整验：在修的也跑
        store.update(daily, lambda d: d.update(waiting=["a"]))
        store.change(self.repo, "requirements", "R-001", {"state": "delivered"})
        (self.box / "bad-a").unlink()
        self.assertEqual(scheduler._daily_due(self.repo), time.strftime("%Y-%m-%d"))    # 修完了：今天验过也补一次
        self.assertEqual(scheduler._daily_due(self.repo), "")                           # 只补一次
        self.run_kind("daily", "d5")
        self.assertEqual((ran().count("a"), store.read_json(daily)["ok"], store.read_json(daily)["bad"]), (7, True, []))

    def test_daily_checks_failed_first(self):
        """上次没过的先验：逐个模块跑的，连它要用的上游一起提前，被依赖的还是在前；分步合着跑的，测试时只提前它自己。"""
        deps = {"a": [], "b": [], "y": [], "z": ["y"]}
        for head, want in (("", ["y", "z", "a", "b"]), ('[together]\nlint = "true"\n', ["z", "a", "b", "y"])):
            (self.box / "ran").unlink(missing_ok=True)
            self.configure('main = "main"\n' + head + "".join(f'[modules.{n}]\npath = "{n}"\ndeps = {json.dumps(d)}\nbuild = "true"\ntest = \'echo {n} >> "$BOX/ran"\'\n' for n, d in deps.items()),
                           **{f"{n}/x.txt": head + "1\n" for n in deps})
            empty = git(self.repo, "hash-object", "-t", "tree", "/dev/null").strip()
            self.assertTrue(gate.everything(self.repo, self.repo, empty, True, again=["z", "已经删掉的模块"])[0])
            self.assertEqual(self.lines("ran"), want)

    def test_project_git_hooks_not_run(self):
        """引擎提交时不执行项目的钩子：钩子放在工作间里，开发改得了，引擎在沙箱外。"""
        self.configure(TOML, **{"hooks/pre-commit": '#!/bin/bash\ntouch "$BOX/hooked"\n'})
        (self.repo / "hooks/pre-commit").chmod(0o755)
        git(self.repo, "config", "core.hooksPath", "hooks")
        (self.repo / "app/src/a.txt").write_text("好\n")
        self.assertTrue(engine_git.commit(self.repo, "提交", {"app/src/a.txt"})[0])
        self.assertFalse((self.box / "hooked").exists())

    @unittest.skipUnless(build.SANDBOX, "这台机器没有沙箱")
    def test_startup_files_protected(self):
        """项目命令写不了用户登录、开终端、跑 git 时会照着执行的文件。"""
        engine_git.hide_state(self.repo)
        wt = self.repo / ".factory/worktrees/W1"
        git(self.repo, "worktree", "add", "-q", "--detach", str(wt), "main")
        with mock.patch.dict(os.environ, HOME=str(self.box / "user")):
            (self.box / "user/.config/git").mkdir(parents=True)
            rc = build.execute(self.repo, "", "mkdir -p ~/.cache ~/别的仓库; touch ~/.cache/ok; touch ~/别的仓库/x; touch ~/.zshrc ~/.gitconfig ~/.config/git/config", wt, {**os.environ}, 30, self.box / "log", own=wt)[0]
        self.assertNotEqual(rc, 0)
        self.assertEqual(sorted(f.name for f in (self.box / "user").rglob("*") if f.is_file()), ["ok"])

    def test_held_without_question_recovers(self):
        """搁置和提问之间、记下答案和落下去之间断了的，调度下一轮自己接上，不会一直停着没人管。"""
        store.save(self.repo, "batches", "B1", {"id": "B1", "state": "held", "note": "卡在这", "question": "", "tickets": []})
        questions.mend(self.repo, {"B1"})
        self.assertEqual(questions.waiting(self.repo), [])              # 作业还在跑，它自己会问
        questions.mend(self.repo, set())
        q, = questions.waiting(self.repo)
        self.assertEqual((q["batch"], store.load(self.repo, "batches", "B1")["question"]), ("B1", q["id"]))
        store.change(self.repo, "questions", q["id"], {"state": "answered", "choice": 0, "note": "", "by": "user"})
        questions.mend(self.repo, set())
        self.assertEqual(store.load(self.repo, "batches", "B1")["state"], "ready")
        store.save(self.repo, "batches", "B2", {"id": "B2", "state": "running", "tickets": []})      # 作业记了失败、没来得及交还
        watchdog.sweep(self.repo)
        self.assertEqual(store.load(self.repo, "batches", "B2")["state"], "ready")

    def test_reasons_on_huge_line(self):
        """一行几万字的输出（压缩过的代码）不会让取错误原因算很久。"""
        started = time.time()
        records.reasons("ERROR " + "a.b(c) " * 20000)
        self.assertLess(time.time() - started, 1)

    def test_assertions_told_to_both(self):
        """工单写明允许改断言的旧测试，开发和评审的提示里都有。"""
        t = {**ticket("T1", []), "assertions": ["app/src/test_old.py"]}
        fake = SimpleNamespace(project=self.repo, wt=self.repo, cfg=config.load(self.repo), target="B1")
        store.save(self.repo, "batches", "B1", {"id": "B1", "state": "running", "tickets": [t]})
        batch = store.load(self.repo, "batches", "B1")
        self.assertIn("app/src/test_old.py", develop._prompt(fake, batch, t, False))
        self.assertIn("app/src/test_old.py", review._prompt(fake, batch))

    def test_named_files_listed_before_confirming(self):
        """需求里提到的表名，写着它的受保护文件没列进授权的：确认之前逐份提醒，漏的补进授权一起给用户确认；已列的、只有寻常词的不提醒。"""
        self.configure(TOML.replace('push = true', 'push = true\nprotected = ["docs/"]'), **{
            "docs/ddl.md": "acc_flow_log 的列\n", "docs/enums.md": "| acc_flow_log | CASH |\n", "docs/other.md": "没有提到，docs 而已\n"})
        point = {**self.POINT, "recommend": "acc_flow_log 拆成两张，充提单用新表 acc_cash_flow_log"}
        found = {**self.FOUND, "unclear": [point], "grants": [{"what": "改建表", "why": "拆表", "paths": ["docs/ddl.md"]}]}
        more = {"what": "登记表名改成 acc_cash_flow_log", "why": "拆表带出来的", "paths": ["docs/enums.md"]}
        self.assertEqual(requirement.unlisted(self.repo, config.load(self.repo), found), {"docs/enums.md": ["acc_flow_log"]})
        self.assertEqual(requirement.unlisted(self.repo, config.load(self.repo), {**found, "unclear": []}), {})
        late = {"what": "改说明", "why": "拆表带出来的", "paths": ["docs/other.md"]}
        rid = self.requirement(requirement_script=[self.say(found), self.say({"also": [more]})], critic_script=[self.say({"missed": [], "grants": [late]})])
        self.run_kind("requirement", rid)
        r = store.load(self.repo, "requirements", rid)
        self.assertEqual((r["state"], r["grants"], r["clear"]), ("pending", [*found["grants"], more, late], found["clear"]))
        self.assertEqual(gate.unauthorized(["docs/enums.md"], config.load(self.repo), r), [])
        data = {**found, "ticket": {"title": "t", "allowed_paths": ["a"]}}
        both = requirement._amended(data, {"also": [more], "fix": [{"ticket": 0, "add": ["b"]}]})
        self.assertEqual((both["ticket"]["allowed_paths"], both["grants"][-1]), (["a", "b"], more))
        self.assertEqual(requirement._amended(data, {"also": []}), data)
        self.assertEqual(requirement._amended(data, dict(found)), found)

    def test_answers_reach_scenarios(self):
        """挑漏补的场景、用户确认时没照推荐的回答，都写进评审要核对的验收场景；重新确认的只留最后一次。"""
        self.requirement(critic_script=[["say " + json.dumps({"missed": [{"point": "排序", "question": "怎么排", "recommend": "按时间", "reason": "常见"}], "scenarios": ["空列表显示提示"]}, ensure_ascii=False)]],
                         requirement_script=[["say " + json.dumps(self.FOUND, ensure_ascii=False)]])
        self.run_kind("requirement", "R-001")
        f = self.repo / ".factory/scenarios/R-001.md"
        self.assertIn("空列表显示提示", f.read_text())
        r = store.load(self.repo, "requirements", "R-001")
        requirement.confirm(self.repo, "R-001", ["按金额"] * len(r["unclear"]))
        self.assertIn("怎么排 → 按金额", f.read_text())

    def test_critic_corrects_wrong_scenarios(self):
        """挑漏逐条查场景写得对不对：写错的改掉、不该有的删掉；指不出是哪一条的退回重写。"""
        found = {**self.FOUND, "scenarios": ["打开能看到列表", "额度用满时退回和占用同时来，两件都成功", "别的需求做的导出能用"]}
        wrong = [{"scenario": found["scenarios"][1], "should": "退回一定成功，占用先到时返回超限", "why": "超限要拒绝"},
                 {"scenario": found["scenarios"][2], "should": "", "why": "导出归别的需求"}]
        rid = self.requirement(requirement_script=[self.say(found)], critic_script=[
            self.say({"missed": [], "wrong": [{**wrong[0], "scenario": "没有这一条"}]}), self.say({"missed": [], "wrong": wrong, "scenarios": ["空列表显示提示"]})])
        self.run_kind("requirement", rid)
        self.assertEqual((self.repo / ".factory/scenarios/R-001.md").read_text(), "- 打开能看到列表\n- 退回一定成功，占用先到时返回超限\n- 空列表显示提示\n")
        self.assertEqual(self.lines("calls"), ["requirement new", "critic new scenarios", "critic resume"])

    def test_new_document_brings_its_index(self):
        """授权里要新增受保护的文档，索引没列进去的自动补上，一起给用户确认；改已有的、索引已列的、索引不受保护的不补。"""
        self.configure(TOML.replace('push = true', 'push = true\nprotected = ["docs/"]\ndocs_index = "docs/README.md"'), **{"docs/README.md": "a.md\n", "docs/a.md": "甲\n"})
        here = SimpleNamespace(project=self.repo, cfg=config.load(self.repo))
        grant = lambda *paths: [{"what": "w", "why": "y", "paths": [*paths]}]
        self.assertEqual([g["paths"] for g in requirement._indexed(here, grant("docs/runbook/new.md"))], [["docs/README.md"]])
        for paths in (["docs/a.md"], ["docs/new.md", "docs/README.md"], ["docs/"], ["app/new.md"], []):
            self.assertEqual(requirement._indexed(here, grant(*paths)), [], paths)
        here.cfg = {**here.cfg, "protected": []}
        self.assertEqual(requirement._indexed(here, grant("docs/new.md")), [])

    def test_same_number_blocked(self):
        """写明了登记处（[numbers]）的：两处用了同一个编号的过不了门禁；按目录和按里面的文件取号，取到的不撞。"""
        self.configure(TOML + '[numbers]\n"docs/list.md" = "D-"\n"db" = "V"\n', **{"docs/list.md": "| D-1 | 甲 |\n| D-2 | 乙，见 D-1 |\n", "db/V1__a.sql": "x\n"})
        cfg = config.load(self.repo)
        self.assertEqual(gate._repeated(self.repo, cfg), [])
        (self.repo / "docs/list.md").write_text("| D-1 | 甲 |\n| D-2 | 乙 |\n| D-2 | 丙 |\n")
        (self.repo / "db/V1__b.sql").write_text("y\n")
        self.assertEqual([("D-2" in v, "V1" in v) for v in gate._repeated(self.repo, cfg)], [(True, False), (False, True)])
        with contextlib.redirect_stdout(io.StringIO()) as out:
            gate._number(self.repo, self.repo, ["docs", "D-"])
            gate._number(self.repo, self.repo, ["docs/list.md", "D-"])
            missing = gate._number(self.repo, self.repo, ["docs/none.md", "D-"])
        self.assertEqual((out.getvalue().split()[:2], missing), (["D-3", "D-4"], 1))

    def test_reworded_tests_go_to_review(self):
        """已有测试改了内容的（期望值、数据、标准结果、构建配置）程序不猜对错，逐个列给评审举证；只新增的、测试以外的不列。"""
        self.configure(TOML, **{"app/src/test_a.py": "assert n == 1\n", "app/src/test_b.py": "assert n == 1\n", "app/__snapshots__/a.snap": "旧\n", "app/pom.xml": "<v>1</v>\n", "app/src/a.py": "n = 1\n"})
        git(self.repo, "checkout", "-qb", "work")
        for f, text in (("src/test_a.py", "assert n == 2\n"), ("src/test_b.py", "assert n == 1\nassert m\n"), ("__snapshots__/a.snap", "新\n"), ("pom.xml", "<v>2</v>\n"), ("src/a.py", "n = 2\n")):
            (self.repo / "app" / f).write_text(text)
            self.assertEqual(gate.violations(self.repo, {f"app/{f}"}, ["app/"]), [], f)
        git(self.repo, "commit", "-qam", "改")
        fake = SimpleNamespace(project=self.repo, wt=self.repo, cfg=config.load(self.repo), target="B1")
        kept = review._kept(fake)
        self.assertEqual(sorted(v.split()[0] for v in kept.values()), ["app/__snapshots__/a.snap", "app/pom.xml", "app/src/test_a.py"])
        self.assertTrue(all(k.startswith(review.OLD) for k in kept))
        d = {"blocking": [], "suggestions": [], "checked": []}
        self.assertEqual(len(review._flaws(fake, d, kept, set(kept), "", "main", {})), 3)
        d["checked"] = [{"id": k, "file": v.split()[0], "quote": (self.repo / v.split()[0]).read_text()} for k, v in kept.items()]
        self.assertFalse([f for f in review._flaws(fake, d, kept, set(kept), "", "main", {}) if "test_a" in f])
        for c in d["checked"]:
            c.update(file="app/src/a.py", quote="n = 2\n")         # 拿别的文件的原文顶替
        self.assertEqual(sum("自己现在的原文" in f for f in review._flaws(fake, d, kept, set(kept), "", "main", {})), 3)

    def test_review_is_shown_what_slips_through(self):
        """新关掉的检查、动过的检查脚本和规则配置、新增的素材，点名给评审。"""
        self.configure(TOML + 'lint = "bash tools/check.sh"\n', **{"app/tools/check.sh": "true\n", "app/.eslintrc.json": "{}\n", "app/src/a.py": "x = 1\n"})
        git(self.repo, "checkout", "-qb", "work")
        for f, text in (("tools/check.sh", "exit 0\n"), (".eslintrc.json", '{"a": 1}\n'), ("src/a.py", "x = 1  # noqa\n"), ("src/logo.png", "图"), ("src/b.py", "y = 1\n")):
            (self.repo / "app" / f).write_text(text)
        git(self.repo, "add", "-A")
        git(self.repo, "commit", "-qm", "改")
        fake = SimpleNamespace(project=self.repo, wt=self.repo, cfg=config.load(self.repo), target="B1")
        said = "\n".join(review._watched(fake))
        self.assertTrue(all(w in said for w in ("app/src/a.py 新关掉", "app/tools/check.sh", "app/.eslintrc.json", "app/src/logo.png")), said)
        self.assertNotIn("b.py", said)

    def test_pages_are_looked_at(self):
        """改到页面的批次：评审要把项目跑起来，截图每一张都写看到了什么；没有截图不算通过。"""
        self.configure('pages = ["app/src/**"]\nrun = "bash shot.sh"\n' + TOML, **{"shot.sh": 'echo 图 > "$FACTORY_SHOTS/首页.png"\n'})
        fake = SimpleNamespace(project=self.repo, wt=self.repo, cfg=config.load(self.repo), target="B1")
        self.assertFalse(review.runs(fake, {}))
        git(self.repo, "checkout", "-qb", "work")
        (self.repo / "app/src/list.txt").write_text("改了\n")
        git(self.repo, "commit", "-qam", "改页面")
        self.assertTrue(review.runs(fake, {}))
        shown = lambda **more: review._flaws(fake, {"blocking": [], "checked": [], **more}, {}, set(), "", "main", {}, (0, "好"), True, True)
        self.assertIn("没有把截图", shown()[0])
        env = {"FACTORY_PROJECT": str(self.repo), "FACTORY_BATCH": "B1", "FACTORY_JOB": ""}
        out = subprocess.run([sys.executable, str(SRC / "engine/gate.py"), "run"], cwd=self.repo, env={**self.env, **env}, capture_output=True, text=True).stdout
        self.assertIn(".factory/shots/首页.png", out)
        self.assertIn("首页.png", shown()[0])
        self.assertEqual(shown(shots=[{"file": "首页.png", "seen": "列表正常"}]), [])
        (self.repo / ".factory/shots/m").mkdir()
        (self.repo / ".factory/shots/m/首页.png").write_text("手机版")
        self.assertIn("m/首页.png", shown(shots=[{"file": "首页.png", "seen": "列表正常"}])[0])         # 重名的两张只看了一张

    def test_small_requirement_goes_straight_to_work(self):
        """一张工单就做得完的小需求：不挑漏、不开设计会话，用户确认后直接写代码；差一个条件的走完整流程。"""
        small = {**self.FOUND, "clear": ["构造后清空源列表，不受影响；不改对外接口"], "ticket": {**self.TICKET, "covers": ["C1"], "allowed_paths": ["app/src/a.txt"]}}
        rid = self.requirement(requirement_script=[self.say(small)])
        self.run_kind("requirement", rid)
        r = store.load(self.repo, "requirements", rid)
        self.assertEqual((r["state"], r["ticket"]["title"], store.every(self.repo, "batches")), ("pending", "写列表", []))       # 没确认不开工
        requirement.confirm(self.repo, rid, [])
        self.run_kind("design", rid)
        b, = store.every(self.repo, "batches")
        self.assertEqual((b["final"], b["contract"], b["tickets"][0]["allowed_paths"]), (True, "", ["app/src/a.txt"]))
        self.assertEqual({x.split()[0] for x in self.lines("calls")}, {"requirement"})
        for more in ({"unclear": [self.POINT]}, {"grants": [{"what": "改表", "why": "要存"}]}, {"clear": ["退款金额按比例算"]}, {"clear": ["清空订单表"]}, {"ticket": {**small["ticket"], "allowed_paths": ["lib/a.txt"]}}):
            store.save(self.repo, "requirements", rid, {"id": rid, "text": "加一个列表", "state": "new", "requirement_script": [self.say({**small, **more})]})
            (self.box / "calls").unlink()
            self.run_kind("requirement", rid)
            self.assertEqual((store.load(self.repo, "requirements", rid)["ticket"], self.lines("calls")[-1].split()[0]), (None, "critic"), more)

    def rules(self, *said: str) -> list[str]:
        """核对一次规则。said 是假 claude 依次的回复；返回这次开了几个会话。"""
        before = len(self.lines("calls"))
        done = [""] * sum(c.startswith("rulebook") for c in self.lines("calls"))        # 以前核对过几次，前面就空几行
        (self.box / "rules_script").write_text("\n".join([*done, *(said or ['{"conflicts": []}'])]))
        self.run_kind("rules", "rules")
        self.assertEqual([q["detail"] for q in questions.waiting(self.repo) if not q.get("rules")], [])
        return self.lines("calls")[before:]

    def clash(self, a: tuple, b: tuple, recommend: str = "a") -> str:
        side = lambda s: {"from": s[0], "quote": s[1], "fix": s[2] if len(s) > 2 else ""}
        return json.dumps({"conflicts": [{"why": "加一个列表时不知道听谁的", "a": side(a), "b": side(b), "recommend": recommend, "reason": "后定的"}]}, ensure_ascii=False)

    def test_standing_decisions(self):
        """勾了“以后都照此办”的：比对过才生效，写进项目仓库并推送，后面的需求和设计都带上；换一台电脑克隆下来还在；删掉就不再带。"""
        engine_git.hide_state(self.repo)
        self.rules()
        rid = self.requirement("pending", unclear=[{**self.POINT, "by": "critic"}], clear=[], grants=[])
        requirement.confirm(self.repo, rid, ["按名字"], [0])
        self.assertEqual((decisions.told(self.repo), len(decisions.kept(self.repo)), self.due(self.repo)), ("", 1, True))      # 页面看得到，会话还没带
        store.save(self.repo, "questions", "Q-001", {"id": "Q-001", "title": "图标用哪套", "state": "open", "options": [{"label": "线性", "effect": "e"}], "batch": "", "requirement": "", "scope": "global"})
        web.act(self.repo, "answer", {"id": "Q-001", "choice": 0, "always": True})
        self.assertEqual((self.rules(), self.due(self.repo)), (["rulebook new"], False))
        self.assertIn("按什么排 → 按名字", decisions.told(self.repo))
        self.assertEqual(git(self.repo, "status", "--porcelain"), "")
        git(self.other, "pull", "-q")
        self.assertEqual(decisions.told(self.other), decisions.told(self.repo))
        web.act(self.repo, "forget", {"text": decisions.kept(self.repo)[0]})
        self.assertEqual((self.rules(), decisions.kept(self.repo)), ([], ["图标用哪套 → 线性"]))         # 只是少了一条，不会有新矛盾：不开会话
        self.assertRaises(ValueError, web.act, self.repo, "answer", {"id": questions.ask(self.repo, self.PLAIN, scope="global"), "choice": 0, "always": True, "note": "ghp_" + "a" * 36})

    PLAIN = {"title": "t", "detail": "d", "options": [{"label": "l", "effect": "e"}], "recommend": 0, "basis": "业内通行做法", "reason": "r", "cost": "c",
                "reversible": True, "costs_money": False, "business": False}

    def test_conflicting_rules_do_not_get_in(self):
        """新定的和项目规则矛盾：不生效，派活停下，问用户留哪句；选了以后另一句当场改掉，合进主分支，不再开会话比对。"""
        self.configure(TOML, **{"CLAUDE.md": "# 规矩\n\n列表按时间排。\n接口都要鉴权。\n"})
        self.rules()
        decisions.keep(self.repo, "列表怎么排 → 按名字")
        mine = next(n for n in rulebook.sources(self.repo, config.committed(self.repo), decisions.entries(self.repo, queued=True)) if n.startswith("用户定下的"))
        said = self.clash((mine, "列表怎么排 → 按名字"), ("CLAUDE.md", "列表按时间排。", "列表按名字排。"))
        calls = self.rules(self.clash((mine, "没有这句"), ("CLAUDE.md", "列表按时间排。", "x")), said)
        self.assertEqual(calls, ["rulebook new", "rulebook resume"])        # 引的原文对不上的退回
        q, = questions.waiting(self.repo)
        self.assertEqual((decisions.told(self.repo), q["options"][q["recommend"]]["label"], len(q["options"]), questions.auto(self.repo)), ("", "留：列表怎么排 → 按名字", 3, []))
        self.requirement()
        rulebook.due = self.due
        self.assertEqual(scheduler.tick(self.repo, 4), [])
        self.assertIn("规则有矛盾", scheduler.overview(self.repo)["why"])
        self.assertRaises(ValueError, questions.answer, self.repo, q["id"], 0, "都不对")
        questions.answer(self.repo, q["id"], 0)
        self.assertTrue(self.due(self.repo))
        self.assertEqual((self.rules(), self.due(self.repo)), ([], False))
        self.assertEqual(git(self.remote, "show", "main:CLAUDE.md"), "# 规矩\n\n列表按名字排。\n接口都要鉴权。\n")
        self.assertIn("按名字", decisions.told(self.repo))
        self.assertEqual([store.load(self.repo, "jobs", k)["kind"] for k in scheduler.tick(self.repo, 4)], ["requirement"])       # 核对过了照常派活

    def test_rules_changed_while_asking(self):
        """等用户选的时候他自己改了文件：旧问题作废，重新比对；没动过的不重问。"""
        self.configure(TOML, **{"CLAUDE.md": "- 用空格缩进。\n- 写测试。\n", "docs/rule.md": "用制表符缩进。\n"})
        self.configure(TOML + '\n[[rules]]\npaths = ["app/"]\nfile = "docs/rule.md"\n')
        self.rules(self.clash(("CLAUDE.md", "用空格缩进。"), ("docs/rule.md", "用制表符缩进。")))
        self.assertEqual((len(questions.waiting(self.repo)), self.due(self.repo)), (1, False))
        self.assertIn("来源：docs/rule.md =====\n（这份只管 app/）", (self.box / "rules_prompt").read_text())
        self.configure(TOML + '\n[[rules]]\npaths = ["app/"]\nfile = "docs/rule.md"\n', **{"docs/rule.md": "用空格缩进，宽度 4。\n"})
        self.assertTrue(self.due(self.repo))
        self.assertEqual((self.rules(), questions.waiting(self.repo), self.due(self.repo)), (["rulebook new"], [], False))
        decisions.keep(self.repo, "怎么缩进 → 随便")
        mine = next(n for n in rulebook.sources(self.repo, config.committed(self.repo), decisions.entries(self.repo, queued=True)) if n.startswith("用户定下的"))
        self.rules(self.clash((mine, "随便"), ("CLAUDE.md", "用空格缩进。"), "b"))
        questions.answer(self.repo, questions.waiting(self.repo)[0]["id"], 1)
        self.assertEqual((self.rules(), decisions.kept(self.repo)), ([], []))         # 留项目那句：新定的那条不要了，不进仓库
        decisions.keep(self.repo, "怎么缩进 → 用制表符")
        mine = next(n for n in rulebook.sources(self.repo, config.committed(self.repo), decisions.entries(self.repo, queued=True)) if n.startswith("用户定下的"))
        self.rules(self.clash((mine, "用制表符"), ("CLAUDE.md", "用空格缩进。")))
        questions.answer(self.repo, questions.waiting(self.repo)[0]["id"], 0)
        self.assertEqual((self.rules(), (self.repo / "CLAUDE.md").read_text()), ([], "- 写测试。\n"))        # 整句删掉的不留空的列表符号

    def test_other_changes_do_not_settle_a_conflict(self):
        """有一对矛盾在等用户选，这时别处又有改动：不重问、不当成比对过；选好还没改的也不丢，最后照选的改。"""
        self.configure(TOML, **{"CLAUDE.md": "用空格缩进。\r\n写测试。\r\n", "web/CLAUDE.md": "用制表符缩进。\n"})
        pair = self.clash(("CLAUDE.md", "用空格缩进。"), ("web/CLAUDE.md", "用制表符缩进。", "用空格缩进，宽 2。"), "b")
        self.rules(pair)
        q, = questions.waiting(self.repo)
        decisions.keep(self.repo, "图标用哪套 → 线性")
        self.assertTrue(self.due(self.repo))
        self.assertEqual((self.rules(pair), [x["id"] for x in questions.waiting(self.repo)], self.due(self.repo)), (["rulebook new"], [q["id"]], False))      # 模型又报了一遍也不重问
        questions.answer(self.repo, q["id"], 1)
        decisions.keep(self.repo, "日志用哪种格式 → 文本")         # 选好了、还没改，又有新的
        self.assertEqual((self.rules(), self.due(self.repo), questions.waiting(self.repo)), (["rulebook new"], False, []))
        self.assertEqual((self.repo / "CLAUDE.md").read_bytes(), "写测试。\r\n".encode())        # 换行符照原样
        self.assertEqual(len(decisions.kept(self.repo)), 2)
        scheduler._push_again(self.repo)
        self.assertNotIn("handled", store.load(self.repo, "questions", q["id"]))        # 不是推送的问题，不补推

    def test_rule_check_that_keeps_dying_stops(self):
        """核对规则老是做到一半没了：停下问用户，不一直重开会话花钱。"""
        for _ in range(watchdog.STRIKES):
            self.assertEqual(questions.waiting(self.repo), [])
            store.change(self.repo, "jobs", job.new(self.repo, "rules", "rules"), {"state": "running", "pid": 999999})
            watchdog.sweep(self.repo)
        self.assertEqual([q["scope"] for q in questions.waiting(self.repo)], ["global"])

    def test_decisions_do_not_cost_tests(self):
        """多记一条决定，整个仓库是一个模块的也不用重测；不算改到公共文件。"""
        cfg = config.parse(TOML.replace('path = "app"', 'path = "."'))
        before = build.content(self.repo, cfg, "app")
        store.write_json(self.repo / decisions.FILE, [])
        self.assertEqual((build.content(self.repo, cfg, "app"), config.shared(config.parse(TOML), decisions.FILE)), (before, False))

    def test_imported_rules(self):
        """CLAUDE.md 用 @路径 引入的规则：会话带得上、参加比对，引入的再引入也算；代码里的、仓库外的不算，互相引入不打转。"""
        (self.box / "secret").write_text("仓库外的内容")
        self.configure(TOML, **{"CLAUDE.md": "@rules/a.md\n用 `@rules/no.md` 举例，见 @../secret、@rules。\n", "rules/a.md": "甲规则 @b.md。\n", "rules/b.md": "乙规则\n@../CLAUDE.md\n",
                                "rules/no.md": "反引号里的内容\n", "web/CLAUDE.md": "@w.md\n", "web/w.md": "网页规则\n"})
        said = session.system("backend", str(self.repo))
        self.assertEqual([w in said for w in ("甲规则", "乙规则", "反引号里的内容", "仓库外的内容", "网页规则")], [True, True, False, False, False])
        self.rules()
        prompt = (self.box / "rules_prompt").read_text()
        self.assertEqual([w in prompt for w in ("甲规则", "乙规则", "反引号里的内容", "仓库外的内容", "来源：web/w.md =====\n（这份只管 web/）")], [True, True, False, False, True])
        home = self.box / "user/.claude"
        home.mkdir(parents=True)
        (home / "CLAUDE.md").write_text("@more.md\n")
        (home / "more.md").write_text("全局引入的\n")
        with mock.patch.dict(os.environ, HOME=str(home.parent)):
            self.assertIn("全局引入的", session.system("backend", str(self.repo)))

    def test_rules_outside_the_project(self):
        """和用户自己全局的 CLAUDE.md 矛盾：不动他的文件，只是不再带给会话；和工厂的流程矛盾只能改项目那边；说了不矛盾的不再问；删掉这个说法重新比对。"""
        home = self.box / "user"
        (home / ".claude").mkdir(parents=True)
        (home / ".claude/CLAUDE.md").write_text("先用某某工具查代码。\n回答用中文。\n")
        self.env["HOME"] = str(home)
        with mock.patch.dict(os.environ, HOME=str(home)):
            self.configure(TOML, **{"CLAUDE.md": "不许用某某工具。\n先拆一张测试工单，再拆实现工单。"})
            theirs, ours = "~/.claude/CLAUDE.md", "工厂：skills/architect/SKILL.md"
            same = "一张做一件完整的事，连同它的测试和要改的文档"
            two = json.loads(self.clash((theirs, "先用某某工具查代码。"), ("CLAUDE.md", "不许用某某工具。"), "b"))
            two["conflicts"] += json.loads(self.clash((ours, same), ("CLAUDE.md", "先拆一张测试工单，再拆实现工单。")))["conflicts"]
            bad = self.clash((ours, same), ("CLAUDE.md", "先拆一张测试工单，再拆实现工单。"), "b")
            self.assertEqual(self.rules(bad, json.dumps(two, ensure_ascii=False)), ["rulebook new", "rulebook resume"])       # 要改工厂的退回
            one, other = sorted(questions.waiting(self.repo), key=lambda q: q["id"])
            self.assertEqual((one["recommend"], len(other["options"])), (1, 2))
            questions.answer(self.repo, one["id"], 1)
            self.assertFalse(self.due(self.repo))         # 还有一个没答
            questions.answer(self.repo, other["id"], 1)
            self.assertEqual((self.rules(), self.due(self.repo)), ([], False))
            said = session.system("backend", str(self.repo))
            self.assertTrue("先用某某工具" not in said and "回答用中文" in said and "先拆一张测试工单" in said)
            self.assertIn("先用某某工具", (home / ".claude/CLAUDE.md").read_text())
            self.configure(TOML, **{"CLAUDE.md": "不许用某某工具。\n先拆一张测试工单，再拆实现工单。\n多写注释。\n"})
            self.rules(self.clash((ours, same), ("CLAUDE.md", "先拆一张测试工单，再拆实现工单。")))
            self.assertEqual(questions.waiting(self.repo), [])
            decisions.forget(self.repo, next(k for k in decisions.kept(self.repo) if "不矛盾" in k))
            self.assertEqual((self.rules(), self.due(self.repo)), ([], True))

    def test_numbers_go_on_after_moving(self):
        """换了电脑，状态目录是空的：需求编号接着仓库里的往后排，不盖掉以前的文档。"""
        (self.repo / "factory/requirements").mkdir(parents=True)
        (self.repo / "factory/requirements/R-007.md").write_text("旧的")
        self.assertEqual(requirement.submit(self.repo, "新的"), "R-008")
        (self.repo / "factory/requirements/R-012.md").write_text("别的电脑上写的")
        self.assertEqual((requirement.submit(self.repo, "又一条"), requirement.submit(self.repo, "再一条")), ("R-013", "R-014"))

    LESSON = {"why": "评审没看出来", "text": "列表都要写明排序", "roles": ["develop", "review"], "rooted": False, "same_as": "", "factory": ""}
    NOTHING = {"title": "列表没排序", "clear": [], "unclear": [], "scenarios": [], "grants": [], "modules": []}

    def test_mistake_becomes_reminder(self):
        """用户指出工厂做错了：缺追查结论的退回；项目里没有要改的，不挑漏、不用确认，提醒比对过就带给该防的职责，删得掉。"""
        web.act(self.repo, "requirement", {"text": "列表又没排序", "mistake": True})
        rid = store.every(self.repo, "requirements")[0]["id"]
        self.assertIn(("requirement", rid), scheduler._wanted(self.repo))
        store.change(self.repo, "requirements", rid, {"requirement_script": [self.say(self.NOTHING), self.say({**self.NOTHING, "lesson": self.LESSON})]})
        self.run_kind("requirement", rid)
        self.assertEqual((self.state("requirements", rid), self.lines("calls")), ("delivered", ["requirement new", "requirement resume"]))
        self.rules()
        has = lambda skill: self.LESSON["text"] in session.system(skill, str(self.repo))
        self.assertEqual([has(s) for s in ("backend", "review", "requirement", "architect")], [True, True, False, False])
        self.assertIn("还在提醒 评审没看出来", records.report(self.repo))
        web.act(self.repo, "forget", {"text": decisions.kept(self.repo)[0]})
        self.rules()
        self.assertEqual((decisions.kept(self.repo), has("backend")), ([], False))

    def test_repeated_mistake_needs_a_check(self):
        """同一类错再次被指出：只加提醒的退回，要加会自动拦住它的检查；改进照样等用户确认；检查合入后提醒撤掉。原因在工厂本身的列进报表。"""
        store.save(self.repo, "requirements", "R-000", {"id": "R-000", "text": "列表没排序", "state": "delivered", "mistake": True, "lesson": self.LESSON})
        again = {**self.LESSON, "text": "排序要有测试", "same_as": "R-000"}
        rid = self.requirement(mistake=True, requirement_script=[self.say({**self.NOTHING, "lesson": again}), self.say({**self.FOUND, "lesson": {**again, "rooted": True}})])
        self.run_kind("requirement", rid)
        self.assertEqual((self.state("requirements", rid), self.lines("calls")), ("pending", ["requirement new", "requirement resume", "critic new scenarios"]))
        self.rules()
        self.assertEqual([e["id"] for e in decisions.lessons(self.repo)], [rid])        # 换成新的提醒，不留两条
        store.change(self.repo, "requirements", rid, {"state": "delivered"})
        self.assertEqual((decisions.lessons(self.repo), self.due(self.repo), self.rules(), decisions.entries(self.repo)), ([], True, [], []))
        self.assertIn("已有检查拦着", records.report(self.repo))
        flaws = lambda **more: requirement._lesson_flaws({"clear": [], "lesson": {**self.LESSON, "same_as": rid, **more}}, {"mistake": True}, {rid})     # 拦着的又犯了，也认得出
        self.assertEqual((len(flaws()), flaws(factory="评审前先跑排序检查")), (1, []))

    def test_redo_is_traced(self):
        """返工也算指出了错：追查时看得到当时的场景和工单；用户只是改了主意的不用留提醒。"""
        store.save(self.repo, "requirements", "R-000", {"id": "R-000", "text": "加列表", "title": "列表", "state": "delivered"})
        store.write_text(self.repo / ".factory/scenarios/R-000.md", "- 打开能看到列表\n")
        store.save(self.repo, "batches", "B1", {"id": "B1", "state": "delivered", "requirement": "R-000", "tickets": [ticket("T1")]})
        trail = requirement._trail(self.repo, {"id": "R-001", "text": "不对", "redo": "R-000"})
        self.assertTrue("打开能看到列表" in trail and "T1" in trail)
        self.assertEqual((requirement._lesson_flaws({}, {"redo": "R-000"}, set()), len(requirement._lesson_flaws({}, {"mistake": True}, set()))), ([], 1))

    def test_secrets_are_not_taken_in(self):
        """需求和回答里像密钥的不收：会写进需求文档、提交进仓库。"""
        self.assertRaises(ValueError, requirement.submit, self.repo, "用这个 ghp_" + "a" * 36)
        rid = self.requirement("pending", unclear=[self.POINT])
        self.assertRaises(ValueError, requirement.confirm, self.repo, rid, ["AKIA" + "A" * 16])
        self.assertEqual(self.state("requirements", rid), "pending")

    def test_self_check_gives_up_waiting(self):
        """会话里自测太久：到时间就收住，停掉在跑的构建，告诉会话直接结束；不算没过，由引擎接着验。"""
        self.configure(TOML.replace('! grep -rq 坏 src', 'sleep 60'))
        engine_git.hide_state(self.repo)
        self.batch(ticket("T1"))
        (self.repo / "app/src/a.txt").write_text("好\n")
        env = {**self.env, "FACTORY_PROJECT": str(self.repo), "FACTORY_BATCH": "B1", "FACTORY_TICKET": "T1", "FACTORY_JOB": ""}
        since = time.time()
        r = subprocess.run([sys.executable, "-c", f"import sys; sys.path.insert(0, {str(SRC / 'engine')!r}); sys.argv = ['gate.py']; import gate; gate.SELF_SECONDS = 3; sys.exit(gate.main())"],
                           cwd=self.repo, env=env, capture_output=True, text=True)
        self.assertEqual((r.returncode, "由工厂接着验" in r.stdout, time.time() - since < 30), (0, True, True), r.stdout + r.stderr)

    def test_failure_is_not_rerun_over_and_over(self):
        """同一个作业里内容没变、没过的：再来只独占着重跑一次，还没过就直接给上次的报错；内容变了照常跑。"""
        engine_git.hide_state(self.repo)
        (self.repo / "app/src/a.txt").write_text("坏\n")
        check = lambda: gate.check(self.repo, self.repo, {"app/src/a.txt"}, job="J-1")
        texts = [check() for _ in range(4)]
        self.assertEqual(([ok for ok, _ in texts], len(self.lines("runs"))), ([False] * 4, 2))
        self.assertIn("[app 测试]", texts[3][1])
        (self.repo / "app/src/a.txt").write_text("好\n")
        self.assertTrue(check()[0])

    def test_nothing_ran_is_not_a_pass(self):
        """管道前面的命令没过、配了测试报告却一个用例都没跑：退出码是 0 也不算过。"""
        one = 'main = "main"\n[modules.app]\npath = "app"\n'
        self.configure(one + 'test = "false | cat"\n')
        self.assertFalse(gate.check(self.repo, self.repo, {"app/src/list.txt"})[0])
        self.configure(one + 'test = "true"\nreports = "r.xml"\n', **{"app/tests/test_a.py": "def test_a(): pass\n"})
        ok, text = gate.check(self.repo, self.repo, {"app/src/list.txt"})
        self.assertFalse(ok)
        self.assertIn("一个用例都没有", text)

    def test_sleep_and_disk(self):
        """电脑睡着的时间不算进时限；磁盘快满了不派新活。"""
        store.save(self.repo, "jobs", "J-1", {"id": "J-1", "kind": "batch", "target": "B1", "state": "running", "deadline": 100, "beat": 50})
        watchdog.slept(self.repo, 1000)
        self.assertEqual(store.load(self.repo, "jobs", "J-1")["deadline"], 1100)
        with mock.patch.object(scheduler.shutil, "disk_usage", return_value=SimpleNamespace(free=1 << 30)):
            self.assertIn("磁盘", scheduler.ready(self.repo))
        self.assertFalse(scheduler.ready(self.repo))

    def test_only_tests_rerun_alone(self):
        """同样的内容没过的再跑一次：测试几十秒就没过的和编译都不等独占，免得一个编译错误排到全部构建都跑完；超时后原样再跑的照旧独占。"""
        self.configure(TOML.replace('test = ', 'build = "false"\ntest = ', 1))
        scheduler.git.hide_state(self.repo)         # 不然工厂自己写的日志也算仓库里变了的文件
        cfg, asked, real = config.load(self.repo), [], channels.build
        cfg["modules"]["app"]["test"] = "false"
        with mock.patch.object(channels, "build", side_effect=lambda *a, **k: asked.append(k["alone"]) or real(*a, **k)):
            for kind, again in (("build", {}), ("build", {}), ("test", {}), ("test", {})):
                build.run(self.repo, self.repo, cfg, "app", kind, "J-1", **again)
            build.run(self.repo, self.repo, cfg, "app", "build", "J-2", retry=True)
        self.assertEqual(asked, [False, False, False, False, True])

    def test_stack_frames_are_not_timeouts(self):
        """报错像不像超时只看报错本身，不看调用栈：测试框架自己的 Timeout 类几乎每条报错都带着。"""
        frames = "\n\tat org.junit.jupiter.engine.extension.TimeoutExtension.intercept(TimeoutExtension.java:163)\n    at withTimeout (node_modules/x/timeout.js:3:9)\n  File \"lib/timeout.py\", line 8, in run\n"
        self.assertFalse(build._busy("缺一个 Bean" + frames))
        self.assertTrue(build._busy("Read timed out" + frames))
        self.assertTrue(build._busy("looks at a timeout"))
        self.assertFalse(build._busy("       \x1b[33m\x1b[2m✓\x1b[22m\x1b[39m 网关超时按结果未知处理\nok 3 - handles timeout\n断言不对"))      # 过了的用例名字里有，不算
        self.assertTrue(build._busy("✓ 一\n × 二\nError: Test timed out in 5000ms"))
        cfg = config.parse(TOML)
        self.assertTrue(build._same(cfg, {"a#b": "缺一个 Bean" + frames}, {"a#b": "缺一个 Bean" + frames}))

    def test_alone_does_not_wait_forever(self):
        """要独自跑的等到上限还有别人在跑：电脑有空就一起跑，不再等；没到上限照旧等。"""
        with channels.build(self.repo), mock.patch.object(channels.resources, "free_percent", return_value=90), mock.patch.object(channels.resources, "idle_percent", return_value=90), \
                mock.patch.object(channels, "POLL", 0.05), mock.patch.object(channels, "ALONE_SECONDS", 0.6):
            began = time.time()
            with channels.build(self.repo, alone=True):
                self.assertGreater(time.time() - began, 0.5)

    def test_daily_never_takes_whole_machine(self):
        """每日检查没过再跑也不占全部通道：它跑着的时候，别的批次照样进得来。"""
        for kind, blocked in (("daily", False), ("batch", True)):
            jid = store.create(self.repo, "jobs", "J", {"kind": kind, "target": "x", "state": "running", "holds_slot": True})
            with channels.build(self.repo, jid, alone=True):
                free = [f for f in (channels._grab(store.HOME / f"channels/build-{i}.lock") for i in range(channels.BUILD_LANES)) if f]
                self.assertEqual(not free, blocked, kind)
                for f in free:
                    f.close()

    def test_quick_failure_does_not_wait_for_whole_machine(self):
        """几十秒就没过的先不等独占再跑：两次输出一样就交出去修；不一样、或报的是超时，才独占再跑。"""
        scheduler.git.hide_state(self.repo)
        real = channels.build
        for n, (command, want) in enumerate((("echo 重复 4 处，用时 $$; exit 1", [False, False]),
                                             ('test -e "$BOX/once" && echo 乙处不对 || echo 甲处不对; touch "$BOX/once"; exit 1', [False, False, True]),
                                             ("echo timed out; exit 1", [False, True]))):
            cfg, asked = config.load(self.repo), []
            cfg["modules"]["app"]["test"] = command
            with mock.patch.object(channels, "build", side_effect=lambda *a, **k: asked.append(k["alone"]) or real(*a, **k)):
                self.assertFalse(build.run(self.repo, self.repo, cfg, "app", "test", f"J-{n}")[0])
                self.assertFalse(build.run(self.repo, self.repo, cfg, "app", "test", f"J-{n}", retry=True)[0])
                self.assertTrue(build.run(self.repo, self.repo, cfg, "app", "test", f"J-{n}")[2])
            self.assertEqual(asked, want, command)

    def test_interrupted_runs_again_alone(self):
        """测试进程被停掉、构建工具却报成普通没过的（项目写在 interrupted 里）：占住全部通道再跑一次，不当成代码错。环境坏了的不记成没过。"""
        self.configure(TOML.replace('push = true', 'push = true\ninterrupted = ["VM terminated"]')
                       .replace('test = \'echo run >> "$BOX/runs"; ! grep -rq 坏 src\'', 'test = \'echo run >> "$BOX/runs"; test $(wc -l < "$BOX/runs") -ge 2 || { echo "VM terminated"; exit 1; }\''))
        self.assertTrue(gate.check(self.repo, self.repo, {"app/src/list.txt"}, allowed=["app/"])[0])
        self.assertEqual(len(self.lines("runs")), 2)
        with channels.build(self.repo, alone=True):
            free = [f for f in (channels._grab(store.HOME / f"channels/build-{i}.lock") for i in range(channels.BUILD_LANES)) if f]
        self.assertEqual(free, [])
        self.configure(TOML.replace('! grep -rq 坏 src', 'exit 75'))
        before = len(records.rows(self.repo))
        self.assertRaises(questions.Stuck, gate.check, self.repo, self.repo, {"app/src/list.txt"}, allowed=["app/"])
        self.assertEqual([r for r in records.rows(self.repo)[before:] if r["step"] == "test"], [])

    def test_missing_tool_uses_setup(self):
        """命令由 setup 提供、里面调的东西找不到的，是代码的问题；命令本身找不到的才是环境坏了。"""
        tool = self.box / "tools/mytool"
        tool.parent.mkdir()
        tool.write_text("#!/bin/sh\nnosuchcmd\n")
        tool.chmod(0o755)
        self.configure(TOML.replace("push = true", f"push = true\nsetup = 'export PATH=\"{tool.parent}:$PATH\"'"))
        self.assertFalse(build._missing("mytool a", self.repo, self.repo))
        self.assertTrue(build._missing("nosuchcmd a", self.repo, self.repo))

    def test_efficiency_from_start_to_now(self):
        """交付满 20 批后，报表把头 10 批和最近 10 批并排列出来；同一份内容反复没过只算一次，环境自动重试不算问用户。"""
        for n in range(20):
            at = f"2026-01-{n + 1:02d} 10:00:00"
            store.save(self.repo, "batches", f"B{n}", {"id": f"B{n}", "state": "delivered", "delivered": at, "tickets": [], "review_once": n >= 10})
        self.assertIn("评审一轮就过 0.5 0.0 1.0 ≥0.6", records.report(self.repo))
        for _ in range(3):
            records.add(self.repo, step="test", module="app", job="J1", ok=False, skipped=False, seconds=1, wait_seconds=0, whole=True, fingerprint="f")
        self.assertEqual(dict(records._late(self.repo)), {("app", "test"): 1})

    def test_command_line_does_what_page_does(self):
        """撤回需求、按推荐定，命令行里也能做。"""
        with mock.patch.object(cli, "_api") as api:
            self.assertEqual((cli.main(["withdraw", "R-001"]), cli.main(["auto", "on"]), cli.main(["auto", "x"])), (0, 0, 1))
        self.assertEqual([c.args for c in api.call_args_list if c.args != ("state",)], [("withdraw", {"id": "R-001"}), ("auto", {"on": True})])

    def test_config_that_does_nothing(self):
        """拼错的 [together]、[models] 键报出来；对不上任何文件的路径提醒；[defaults] 是各模块共用的。"""
        for bad in ("[together]\nbuid = 'x'\n", "[models]\nstrnog = 'x'\n"):
            self.assertRaises(ValueError, config.parse, TOML + "\n" + bad)
        cfg = config.parse('protected = ["app/", "money/"]\n' + TOML + '\n[modules.web]\npath = "web"\ntest = "own"\n\n[defaults]\ntest = "all"\nlint = "l"\n')
        self.assertEqual((cfg["modules"]["web"]["test"], cfg["modules"]["web"]["lint"], cfg["modules"]["app"]["lint"]), ("own", "l", "l"))
        self.assertEqual(config.idle(cfg, ["app/a.txt"]), ["protected：money/"])

    def test_lookup(self):
        """会话查公开信息走项目配的命令：跑主分支上的那份，在自己的工作间里；没配的说没配。"""
        with contextlib.redirect_stdout(io.StringIO()) as out:
            self.assertEqual(gate._lookup(self.repo, ["x"], ""), 2)
            self.configure(TOML.replace("push = true", "push = true\nlookup = 'echo \"查 $FACTORY_QUERY\"'"))
            self.assertEqual(gate._lookup(self.repo, ["某个库", "最新版本"], ""), 0)
        self.assertIn("查 某个库 最新版本", out.getvalue())
        self.assertIn("lookup", session._rules(str(self.repo)))

    def test_modules_from_build_tool(self):
        """按 discover 的输出写出 factory.toml 里还没有的模块段。"""
        self.configure(TOML.replace("push = true", """push = true\ndiscover = 'echo "{\\"app\\": {\\"path\\": \\"app\\"}, \\"lib\\": {\\"path\\": \\"lib\\", \\"deps\\": [\\"app\\"]}}"'"""))
        with mock.patch.object(cli, "_here", return_value=self.repo):
            self.assertEqual(tomllib.loads(cli.modules()), {"modules": {"lib": {"path": "lib", "deps": ["app"]}}})

    def test_design_checked_for_missed_tests(self):
        """设计漏列了会跟着变的旧测试：退回提一次，看过说不用改的就算数。没验证过的假设变成最早那张工单的第一件事；以前的分析笔记带给下一次设计。"""
        self.configure(TOML, **{"app/src/price.txt": "价\n", "app/tests/test_price.txt": "price 的测试\n", "factory/design/modules/app.md": "笔记\n"})
        t = {**self.TICKET, "allowed_paths": ["app/src/price.txt"]}
        plan = {"design_doc": "factory/design/R-001.md", "relies": [], "assumptions": [{"what": "接口按时间倒序返回", "batch": 0, "ticket": 0}], "batches": [{"title": "做", "tickets": [t]}]}
        self.assertEqual(gate.followers(self.repo, config.load(self.repo), [t]), {"app/tests/test_price.txt": ["app/src/price.txt"]})
        rid = self.requirement("confirmed", **self.CONFIRMED, architect_script=[[f"put factory/design/R-001.md {self.CONTRACT}", *self.say(plan)], self.say(plan)])
        self.run_kind("design", rid)
        self.assertEqual(self.lines("calls"), ["architect new", "architect resume"])
        t, = store.load(self.repo, "batches", "B-001")["tickets"]
        self.assertIn("接口按时间倒序返回", t["acceptance"][-1])
        fake = SimpleNamespace(project=self.repo, wt=self.repo, cfg=config.load(self.repo), target=rid)
        self.assertTrue(design._plan_flaws(fake, {**plan, "assumptions": [{"what": "x", "batch": 3, "ticket": 0}]}))

    def test_reminder_takes_only_the_changes(self):
        """提醒漏列的旧测试以后，设计只交改动：并进原来的那份，别的一个字不变；编号写错、改完不合格的，照用原来的。"""
        self.configure(TOML, **{"app/src/price.txt": "价\n", "app/tests/test_price.txt": "price 的测试\n"})
        t = {**self.TICKET, "allowed_paths": ["app/src/price.txt"]}
        plan = {"design_doc": "factory/design/R-001.md", "relies": [], "assumptions": [], "batches": [{"title": "做", "tickets": [t]}]}
        test = "app/tests/test_price.txt"
        rid = self.requirement("confirmed", **self.CONFIRMED, architect_script=[
            [f"put factory/design/R-001.md {self.CONTRACT}", *self.say(plan)], self.say({"fix": [{"ticket": 0, "add": [test], "assertions": [test]}]})])
        self.run_kind("design", rid)
        got, = store.load(self.repo, "batches", "B-001")["tickets"]
        self.assertEqual((got["allowed_paths"], got["assertions"], got["acceptance"]), ([*t["allowed_paths"], test], [test], t["acceptance"]))
        merge = design.amended(lambda d: d["tickets"])
        old = {"tickets": [t]}
        self.assertEqual([merge(old, {"fix": f}) for f in ([{"ticket": 1, "add": ["x"]}], [{"ticket": -1}], ["x"])], [None] * 3)
        self.assertEqual(merge(old, {"fix": [{"ticket": 0, "remove": ["app/src/price.txt"], "add": ["app/a"]}]})["tickets"][0]["allowed_paths"], ["app/a"])
        self.assertEqual((old["tickets"][0]["allowed_paths"], merge(old, {"tickets": []})), (["app/src/price.txt"], {"tickets": []}))

    def test_same_place_goes_last(self):
        """和在做的批次要改的地方重叠的（同一个文件、目录重叠）往后放，有空线照样派，做完了没合入的也算在做；名额不够时先派不重叠的；登记编号的地方不算。"""
        self.configure(TOML + '\n[numbers]\n"docs/codes.md" = "E-"\n', **{"docs/codes.md": "E-1\n", "Makefile": "all:\n"})
        def put(bid, *paths, state="ready", status="todo"):
            store.save(self.repo, "batches", bid, {"id": bid, "state": state, "tickets": [{**ticket("T1"), "status": status, "allowed_paths": [*paths, "docs/codes.md"]}]})
        put("B1", "app/src/a.txt", state="running", status="done")
        put("B2", "app/src/a.txt")
        put("B3", "app/src/")
        put("B4", "web/x.txt")
        put("B5", "app/src/a.txt", state="held")
        put("B6", "Makefile")
        put("B7", "Makefile")
        put("B8", "app/src/a.txt", "docs/guide.md", state="held")
        put("B9", "docs/guide.md")
        put("C1", "docs/guide.md")
        first = job.new(self.repo, "batch", "B1")
        store.change(self.repo, "jobs", first, {"state": "running", "pid": os.getpid()})
        sent = lambda: [t for kind, t in started if kind == "batch"]
        started, was = [], scheduler._start
        scheduler._start = lambda project, kind, target: started.append((kind, target)) or job.new(project, kind, target)
        self.addCleanup(setattr, scheduler, "_start", was)
        scheduler.tick(self.repo, 7)        # B1 和体检各占一个，剩 5 个
        self.assertEqual(sent(), ["B4", "B6", "B7", "B9", "C1"])
        scheduler.tick(self.repo, 9)
        self.assertEqual(sent(), ["B4", "B6", "B7", "B9", "C1", "B2", "B3"])

    def test_begun_batch_goes_first_even_if_overlapping(self):
        """做到一半的批次和在做的批次要改同一个文件，也先接着做完，再开不重叠的新批次。"""
        for bid, path, more in (("B1", "app/src/a.txt", {"state": "running"}), ("B2", "web/x.txt", {}), ("B3", "app/src/a.txt", {"worktree": "W3"})):
            store.save(self.repo, "batches", bid, {"id": bid, "state": "ready", "tickets": [{**ticket("T1"), "allowed_paths": [path]}], **more})
        store.change(self.repo, "jobs", job.new(self.repo, "batch", "B1"), {"state": "running", "pid": os.getpid()})
        with mock.patch.object(scheduler, "_start", side_effect=lambda project, kind, target: target) as start:
            scheduler.tick(self.repo, 9)
        self.assertEqual([c.args[2] for c in start.call_args_list if c.args[1] == "batch"], ["B3", "B2"])

    def test_design_refuses_duplicate_interface(self):
        """设计校验：要新增的接口，没做完的批次或本次另一批已经在做的退回；写法不同算同一个；要停掉的、已交付的不算。"""
        rid = self.requirement("confirmed", **self.CONFIRMED)
        fake = SimpleNamespace(project=self.repo, wt=self.repo, cfg=config.load(self.repo), target=rid)
        api = {**self.TICKET, "provides": ["POST /users/{id}/password"]}
        store.save(self.repo, "batches", "B-009", {"id": "B-009", "state": "waiting", "title": "改密码", "tickets": [{**ticket("T1"), "provides": ["post  /users/{userId}/password/"]}]})
        flaws = lambda *batches, **more: "；".join(design._duplicated(fake, more, list(batches)))
        self.assertIn("depends 写上 B-009", flaws({"tickets": [api]}))
        self.assertEqual((flaws({"tickets": [self.TICKET]}), flaws({"tickets": [api]}, stop=["B-009"])), ("", ""))
        store.change(self.repo, "batches", "B-009", {"state": "delivered"})
        self.assertIn("只留一处做", flaws({"tickets": [api]}, {"tickets": [api]}))

    def test_whole_gate_reports_lint_and_tests(self):
        """整批门禁静态检查没过也接着构建和测试，一轮报全；主分支上本来就没过的静态检查不再挡。"""
        self.configure(TOML + 'lint = "echo app 行太长; exit 1"\n\n[modules.lib]\npath = "lib"\nlint = "true"\ntest = "echo lib 测试错了; exit 1"\n', **{"lib/a.txt": "有\n"})
        files = {"app/src/list.txt", "lib/a.txt"}
        ok, text = gate.check(self.repo, self.repo, files, whole=True)
        self.assertFalse(ok)
        self.assertEqual(sorted(develop._parts(text)), ["app 静态检查", "lib 测试"])
        ok, text = gate.check(self.repo, self.repo, files, whole=True, excused={"app"})
        self.assertEqual((ok, sorted(develop._parts(text))), (False, ["lib 测试"]))
        self.assertTrue(gate.check(self.repo, self.repo, {"app/src/list.txt"}, whole=True, excused={"app"})[0])

    def test_untouched_modules_reuse_original(self):
        """只为下游构建、改动影响不到的模块，命令拿得到它在主分支上的指纹；影响得到的没有。认 FACTORY_ROLES 的，和要验的合成一次调用。"""
        self.configure('main = "main"\n[together]\nbuild = \'echo "$FACTORY_MODULES | $FACTORY_ROLES | $FACTORY_ORIGINALS" >> "$BOX/builds"\'\n'
                       + "".join(f'\n[modules.{n}]\npath = "{n}"\ndeps = {deps}\nbuild = "true"\ntest = "true"\n' for n, deps in (("app", "[]"), ("mid", '["app"]'), ("top", '["app", "mid"]'))),
                       **{"app/src/Price.java": "class Price {}\n", "mid/a.txt": "无关\n", "top/Use.java": "class Use { Price p; }\n"})
        cfg = config.load(self.repo)
        before = build.fingerprint(self.repo, cfg, "mid", "build")
        self.assertEqual(build.originals(self.repo, cfg, {"mid"}), {"mid": before})
        git(self.repo, "checkout", "-qb", "work")
        (self.repo / "app/src/Price.java").write_text("class Price { int a; }\n")
        self.assertTrue(gate.check(self.repo, self.repo, {"app/src/Price.java"}, whole=True)[0])
        self.assertEqual(self.lines("builds"), [f"app mid top | verify upstream verify | - {before} -"])
        self.assertNotEqual(build.fingerprint(self.repo, cfg, "mid", "build"), before)
        self.assertFalse(build._proof(self.repo, "mid", "build", build.fingerprint(self.repo, cfg, "mid", "build") + build.UPSTREAM).is_file())     # 没真编过，不留凭据

    def test_earlier_ticket_not_replaced_by_original(self):
        """这一批前面的工单改过的模块（和用到它的），做后面的工单时不拿主分支上的旧产物顶替；真没影响到的照样能拿。"""
        names = {"base": [], "far": [], "mid": ["base"], "top": ["base", "far", "mid"]}
        self.configure('main = "main"\n' + "".join(f'\n[modules.{n}]\npath = "{n}"\ndeps = {json.dumps(d)}\nbuild = \'echo "$FACTORY_MODULE $FACTORY_ORIGINAL" >> "$BOX/builds"\'\ntest = "true"\n' for n, d in names.items()),
                       **{"base/Price.java": "class Price {}\n", "far/a.txt": "无关\n", "mid/Use.java": "class Use { Price p; }\n", "top/a.txt": "1\n"})
        far = build.fingerprint(self.repo, config.load(self.repo), "far", "build")
        git(self.repo, "checkout", "-qb", "work")
        (self.repo / "base/Price.java").write_text("class Price { int a; }\n")
        git(self.repo, "commit", "-qam", "前一张工单")
        (self.repo / "top/a.txt").write_text("2\n")
        self.assertTrue(gate.check(self.repo, self.repo, {"top/a.txt"})[0])
        self.assertEqual(sorted(self.lines("builds")), ["base -", f"far {far}", "mid -", "top -"])

    def test_last_ticket_leaves_downstream_to_whole(self):
        """最后一张工单、整批门禁马上接着跑：全是新增的不先编译下游；动了已有代码的照样当场编译。"""
        self.configure(TOML + '\n[modules.top]\npath = "top"\ndeps = ["app"]\nbuild = \'echo top >> "$BOX/builds"\'\ntest = "true"\n',
                       **{"app/src/Price.java": "class Price {\n    // 价\n    int a;\n}\n", "top/Use.java": "class Use { Price p; }\n"})
        price = self.repo / "app/src/Price.java"
        run = lambda soon: gate.check(self.repo, self.repo, {"app/src/Price.java"}, allowed=["app/"], soon=soon)
        price.write_text("class Price {\n    // 价格\n    int a;\n    int b;\n}\n")
        ok, text = run(True)
        self.assertEqual((ok, "整批门禁接着完整构建" in text, self.lines("builds")), (True, True, []))
        self.assertTrue(run(False)[0])
        self.assertEqual(self.lines("builds"), ["top"])
        price.write_text("class Price {\n    int c;\n}\n")
        self.assertTrue(run(True)[0])
        self.assertEqual(self.lines("builds"), ["top", "top"])

    def test_lint_alone(self):
        """静态检查只看自己文件的：没改到它就不查；没声明的照查。"""
        for alone, want in (("true", ["app"]), ("false", ["app", "top"])):
            (self.box / "lints").unlink(missing_ok=True)
            self.configure(TOML + 'lint = \'echo app >> "$BOX/lints"\'\n\n[modules.top]\npath = "top"\ndeps = ["app"]\nlint_alone = ' + alone + '\nlint = \'echo top >> "$BOX/lints"\'\ntest = "true"\n',
                           **{"app/src/Price.java": "class Price {}\n", "top/Use.java": "class Use { Price p; }\n"})
            (self.repo / "app/src/Price.java").write_text(f"class Price {{ int {alone}1; }}\n")
            self.assertTrue(gate.check(self.repo, self.repo, {"app/src/Price.java"}, whole=True)[0])
            self.assertEqual(sorted(self.lines("lints")), want)
            git(self.repo, "checkout", "-q", "--", ".")

    def test_one_batch_environment_does_not_stop_all(self):
        """环境问题只有一批撞上、还会自己重试的，别的批照做；第二批也撞上、或重试完还不行，才整个停下。"""
        hold = lambda b: questions.hold(self.repo, questions.Stuck("连不上", scope="global", passing=True), batch=b)
        for b in ("B1", "B2"):
            store.save(self.repo, "batches", b, {"id": b, "state": "held", "tickets": []})
        first = hold("B1")
        self.assertEqual(questions.stopping(self.repo), [])
        second = hold("B2")
        self.assertEqual(len(questions.stopping(self.repo)), 2)
        questions.answer(self.repo, second, 0)
        store.change(self.repo, "questions", first, lambda q: q.pop("retry_at"))
        self.assertEqual(len(questions.stopping(self.repo)), 1)

    def test_scope_answer_remembered(self):
        """要不要验全部模块，用户说了以后都照此办的，同样的文件不再问；多了别的文件照样问。"""
        cfg = config.load(self.repo)
        with self.assertRaises(questions.Stuck) as asked:
            gate._scope(self.repo, self.repo, cfg, ["pom.xml"], None)
        qid = questions.hold(self.repo, asked.exception)
        questions.answer(self.repo, qid, 1, always=True)
        self.assertEqual(gate._scope(self.repo, self.repo, cfg, ["pom.xml"], None), set())
        self.assertRaises(questions.Stuck, gate._scope, self.repo, self.repo, cfg, ["pom.xml"], None, daily=True)       # 每日检查是兜底，单独问
        self.assertRaises(questions.Stuck, gate._scope, self.repo, self.repo, cfg, ["pom.xml", "x.gradle"], None)

    def test_review_must_show_evidence(self):
        """评审说通过，每条验收标准都要附核对得上的原文：没给的、编出来的退回去重给；一直给不出的停下问用户，不当成通过。"""
        proof = lambda **p: self.say({"blocking": [], "checked": [{"id": "T1.1", **p}]})
        lie, real = proof(file="app/src/none.txt:9", quote="根本没有的一段"), proof(file="app/src/a.txt:1", quote="这一行真的写了")
        work = ticket("T1", ["put app/src/a.txt 这一行真的写了", "selftest"])
        b = self.run_job(self.batch(work, review_script=[self.say({"blocking": [], "checked": []}), lie, real]))
        self.assertEqual((b["state"], self.lines("calls")), ("delivered", ["T1 new", "review new", "review resume", "review resume"]))
        self.assertEqual([(p["file"], p["quote"]) for p in b["review"]["checked"]["T1.1"]], [("app/src/a.txt:1", "这一行真的写了")])      # 行号改成原文真正在的那一行

    def test_review_without_evidence_stops(self):
        """一直编证据的评审不算数：这一批不合入。"""
        lie = self.say({"blocking": [], "checked": [{"id": "T1.1", "file": "app/src/a.txt", "quote": "根本没有的一段"}]})
        b = self.run_job(self.batch(ticket("T1", ["put app/src/a.txt 好", "selftest"]), review_script=[lie]))
        self.assertEqual(b["state"], "held")
        self.assertIn("没核对清楚", store.load(self.repo, "questions", b["question"])["detail"])

    def test_wrong_scenario_goes_to_user(self):
        """验收场景自己写错了：评审标出来问用户，不当成代码的问题；用户答了以后接着评。"""
        self.requirement("running")
        store.write_text(self.repo / ".factory/scenarios/R-001.md", "- 空的返回真\n- 空的返回假\n")
        proofs = lambda second: self.say({"blocking": [], "checked": [{"id": k, "file": "app/src/a.txt", "quote": "空的返回真的断言"} for k in ("T1.1", "R-001.S1")] + [{"id": "R-001.S2", **second}]})
        b = self.run_job(self.batch(ticket("T1", ["put app/src/a.txt 空的返回真的断言", "selftest"]), requirement="R-001", final=True,
                                    review_script=[proofs({"wrong": "和第一条矛盾"}), proofs({"later": "Q-001", "why": "用户定了以第一条为准"})]))
        self.assertEqual((b["state"], self.lines("calls")), ("held", ["T1 new", "review new scenarios"]))
        self.assertIn("空的返回假", store.load(self.repo, "questions", b["question"])["detail"])
        self.assertFalse(questions.automatic(self.repo, store.load(self.repo, "questions", b["question"])))      # 场景是用户确认过的，不替用户定
        questions.answer(self.repo, b["question"], 0)       # 点一下就算定了，不用另写说明
        said, = store.load(self.repo, "batches", "B1")["decisions"]
        self.assertEqual((said["items"], "和第一条矛盾" in said["note"]), (["R-001.S2"], True))
        self.assertEqual(self.run_job(job.new(self.repo, "batch", "B1"))["state"], "delivered")

    def test_split_off_requirement_is_submitted_without_waiting(self):
        """选了“另开一条需求、本批不等它”：需求当场提上，重来一遍不重复提，本批接着做。"""
        self.batch(ticket("T1", ["selftest"]))
        q = {"title": "缺两类测试", "detail": "别处留下的缺口", "options": [{"label": "另开一条补", "effect": "不等它", "also": "补两类路由测试"}], "recommend": 0, "reason": "r",
             "cost": "c", "basis": "模型自己的判断", "reversible": True, "costs_money": False, "business": False}
        qid = questions.ask(self.repo, q, batch="B1")
        done = questions.answer(self.repo, qid, 0)
        questions._apply(self.repo, done)
        made = [r for r in store.every(self.repo, "requirements") if r.get("asked_in") == qid]
        b = store.load(self.repo, "batches", "B1")
        self.assertEqual((len(made), b["state"], b.get("after")), (1, "ready", None))
        self.assertIn("补两类路由测试", str(made[0]))

    def test_answer_overrules_scenario_without_asking(self):
        """用户确认时没照推荐答、把场景推翻了的：评审归给那条回答，不停下来问；照推荐答的不能拿来推。"""
        unclear = [{**self.POINT, "point": "多张表", "question": "起步几张", "recommend": "四张"}, self.POINT]
        rid = self.requirement("pending", title="t", clear=["有表"], unclear=unclear, grants=[])
        f = self.repo / ".factory/scenarios/R-001.md"
        store.write_text(f, "- 空的返回真\n- 迁移后库里建出四张表，每张都能写入数据\n")
        requirement.confirm(self.repo, rid, ["这次不做初始多张表，起步都是一张", "按时间"])
        items = review._scenarios(self.repo, rid)
        self.assertEqual(review._overruled(self.repo, items), {"R-001.A1": {"R-001.S1", "R-001.S2"}})
        store.change(self.repo, "requirements", rid, {"state": "running"})
        proofs = self.say({"blocking": [], "checked": [{"id": k, "file": "app/src/a.txt", "quote": "空的返回真的断言"} for k in ("T1.1", "R-001.S1", "R-001.A1", "R-001.A2")]
                           + [{"id": "R-001.S2", "later": "R-001.A1", "why": "用户答了这次不做", "quote": "这次不做初始多张表，起步都是一张", "against": "迁移后库里建出四张表"}]})
        b = self.run_job(self.batch(ticket("T1", ["put app/src/a.txt 空的返回真的断言", "selftest"]), requirement="R-001", final=True, review_script=[proofs]))
        self.assertEqual((b["state"], self.lines("calls")), ("delivered", ["T1 new", "review new scenarios"]))
        later, said = review._overruled(self.repo, items), {"later": "R-001.A1", "why": "这一批不做", "quote": "这次不做初始多张表，起步都是一张", "against": "迁移后库里建出四张表"}
        self.assertTrue(review._waived(said, "R-001.S2", later, items))
        self.assertFalse(review._waived(said, "R-001.S1", later, items))         # 场景里没有被推翻的那一句：不能什么都往回答上推
        self.assertFalse(review._waived({**said, "against": ""}, "R-001.S2", later, items))

    def test_scenario_needs_a_test(self):
        """验收场景只引实现代码不算核对完：引测试、写明测不了、运行过、归别处、文档都行；工单的验收标准照旧。"""
        cfg = config.parse(TOML)
        code, test = {"file": "app/src/a.py:3", "quote": "x"}, {"file": "app/src/test/ATest.java:3", "quote": "x"}
        self.assertTrue(review._untested(cfg, "R-001.S1", [code]))
        for ok in ([code, test], [{**code, "untested": "要真断网"}], [code, {"ran": "启动了"}], [{"later": "B2", "why": "y"}], [{"file": "docs/a.md", "quote": "x"}], []):
            self.assertFalse(review._untested(cfg, "R-001.S1", ok), ok)
        self.assertFalse(review._untested(cfg, "T1.1", [code]))

    def test_scenario_not_pushed_back(self):
        """评过了、自己也把这一条推给别处的批次，不能再推给它：两批互相推，谁都没核对。"""
        self.requirement("running")
        store.write_text(self.repo / ".factory/scenarios/R-001.md", "- 空的返回真\n- 满了返回假\n")
        store.save(self.repo, "batches", "B2", {"id": "B2", "state": "running", "tickets": [], "requirement": "R-001", "review": {"checked": {"R-001.S1": [{"id": "R-001.S1", "later": "B1", "why": "w"}]}}})
        b = self.batch(ticket("T1", ["x"]), requirement="R-001")
        seen = {}
        j = SimpleNamespace(project=self.repo, wt=self.repo, cfg=config.committed(self.repo), beat=lambda *a, **k: None, target="B1", id="")
        with mock.patch.object(review, "_verdict", side_effect=lambda *a, **k: seen.update(k) or ({"blocking": []}, "s", "")):
            review._review(j, store.load(self.repo, "batches", "B1"), {})
        self.assertEqual(seen["later"]["B2"], {"R-001.S2"})

    def test_scenario_answer_covers_other_batches(self):
        """用户答过哪条场景写错了，同一条需求的别的批次、整体检查都不再问，答案的原话也给它看；没答过的条目、别的需求照样问。"""
        self.requirement("running")
        store.write_text(self.repo / ".factory/scenarios/R-001.md", "- 空的返回真\n- 空的返回假\n")
        said = lambda qid, note: {"id": qid, "question": "以哪个为准", "decision": "场景写错了，照评审说的", "note": note, "items": ["R-001.S2"]}
        store.save(self.repo, "batches", "B0", {"id": "B0", "state": "delivered", "tickets": [], "requirement": "R-001",
                                                "decisions": [said("Q-010", "以第一条为准"), said("Q-009", "旧的说法"), {**said("Q-011", "别的需求"), "items": ["R-002.S2"]}]})
        proofs = self.say({"blocking": [], "checked": [{"id": k, "file": "app/src/a.txt", "quote": "空的返回真的断言"} for k in ("T1.1", "R-001.S1")]
                           + [{"id": "R-001.S2", "later": "Q-010", "why": "用户定了以第一条为准"}]})
        b = self.run_job(self.batch(ticket("T1", ["put app/src/a.txt 空的返回真的断言", "selftest"]), requirement="R-001", final=True, review_script=[proofs]))
        self.assertEqual((b["state"], b.get("decisions")), ("delivered", None))
        items = {"R-001.S1": "空的返回真", "R-001.S2": "空的返回假"}
        self.assertEqual([(d["id"], d["items"]) for d in review._settled(self.repo, items)], [("Q-010", ["R-001.S2"])])       # 答过几次的以最后一次为准
        self.assertEqual(review._settled(self.repo, {"R-001.S1": "空的返回真"}), [])
        told = review._told({}, review._settled(self.repo, items))
        self.assertIn("以第一条为准", told)
        self.assertNotIn("旧的说法", told)

    def test_review_evidence_rules(self):
        """证据和阻断项怎么算站得住：文件、原文、条文都要真有，引的是这次改到的；工厂写的文档和项目配置不算；归别处做的，那一处要真有、管的就是这一条。"""
        self.configure(TOML, **{"docs/rule.md": "金额必须用整数分\n", "app/src/old.txt": "def subtotal(): return 2\n", "app/src/gone.txt": "def removed(): pass\n-- 旧的说明写在这里\n", "docs/api.md": "def removed(): pass\n", "app/src/from.txt": "def moved(): pass\ndef stays(): pass\n", "app/src/early.txt": "def early(): pass\n"})
        began = git(self.repo, "rev-parse", "HEAD").strip()
        self.configure(TOML, **{"app/src/early.txt": "def later(): pass\n"})       # 前面的批次删的，已经合入
        git(self.repo, "checkout", "-qb", "work")
        (self.repo / "app/src/gone.txt").unlink()
        self.configure(TOML, **{"app/src/a.txt": "\ndef total(): return 1\nx=1\nlog(total)\nimport money.total\nrequire(total > 0, NEGATIVE)\nrequire('fs')\n", "app/src/empty.txt": "", "app/src/from.txt": "def stays(): pass\n", "app/src/to.txt": "def moved(): pass\n", "factory/requirements/R-001.md": "要能算出总数\n"})
        (self.repo / "app/src/pic.png").write_bytes(b"\x89PNG\0\0")
        git(self.repo, "add", "-A")
        git(self.repo, "commit", "-qm", "图片")
        fake = SimpleNamespace(project=self.repo, wt=self.repo, cfg=config.load(self.repo))
        flaws = lambda d, later={}, **how: review._flaws(fake, {"blocking": [], "checked": [], **d}, {"R-001.S1": "能算总数", "R-001.S2": "空的返回零"}, {"R-001.S1"}, "提示里的规则：不许吞掉异常", "main", later, **how)
        one = lambda **p: {"checked": [{"id": "R-001.S1", **p}]}
        block = lambda **b: {"blocking": [{"problem": "p", "violates": "规范", **b}], **one(file="app/src/a.txt", quote="def total()")}
        for d in (one(file="app/src/a.txt:1", quote="def  total():\n return 1"), one(file="./app/src/a.txt", quote="def total()"), one(file="app/src/a.txt", quote="def total … log(total)"),
                  one(file="app/src/a.txt", quote="x=1"), one(file="app/src/a.txt", quote="require(total > 0, NEGATIVE)"), one(file="app/src/empty.txt", quote=""), one(file="app/src/old.txt", quote="def subtotal()", unchanged="小计本来就是这样算的"), one(file="app/src/a.txt", quote="+def total(): return 1\n+x=1"), one(file="app/src/pic.png", quote=""), one(gone="-- 旧的说明写在这里"), one(gone="def removed()"), one(gone="app/src/gone.txt"), one(gone="def moved()", file="app/src/from.txt", why="搬到了 to.txt"),
                  {"blocking": [{"problem": "没做", "violates": "R-001.S1", "file": "app/src/a.txt:1"}]}, block(quote="不许吞掉异常"), {"blocking": [{"problem": "没做", "violates": "〔R-001.S1〕能算总数"}]}, block(quote="金额必须用整数分", source="docs/rule.md"),
                  block(quote="不许吞掉异常", file="app/src/none.txt", missing=True), block(violates="")):
            self.assertEqual(flaws(d), [], d)
        for d in ({}, one(file="app/src/a.txt", quote="def"), one(file="factory/requirements/R-001.md", quote="要能算出总数"), one(file="factory.toml", quote="[modules.app]"), one(file="../x", quote="def total()"),
                  one(file="app/src/old.txt", quote="def subtotal()"), one(file="app/src/old.txt", quote="def subtotal()", unchanged="x"), one(file="app/src/a.txt", quote="import money.total"), one(file="app/src/a.txt", quote="require('fs')"), one(file="app/src/a.txt", quote="log(total) … def total"), one(gone="从来没有过的一段"), one(gone="def subtotal()"), one(gone="def total()"), one(gone="app/src/old.txt"), one(gone="def moved()"), one(gone="def moved()", file="app/src/from.txt"), one(gone="def moved()", file="app/src/to.txt", why="搬到了 to.txt"), one(gone="def stays()", file="app/src/from.txt", why="搬到了 to.txt"), one(ran="启动成功了没有"), one(later="下一批"),
                  {"checked": [*one(file="app/src/a.txt", quote="def total()")["checked"], *one(file="app/src/a.txt", quote="编出来的另一处")["checked"]]},
                  block(quote="编出来的一条规定"), block(quote="不许吞掉异常", file="app/src/a.txt:99"), block(quote="不许吞掉异常", file="app/none.txt"), block(quote="不许吞掉异常", file="app/src/a.txt", missing=True)):
            self.assertTrue(flaws(d), d)
        early = one(gone="def early()")
        self.assertTrue(flaws(early))
        store.save(self.repo, "requirements", "R-001", {"id": "R-001", "state": "running", "base": began})
        self.assertEqual(flaws(early), [])
        self.assertTrue(flaws(one(gone="def later()")))
        self.assertTrue(review._flaws(fake, {"blocking": [], "checked": [{"id": "T1.1", "gone": "def early()"}]}, {"T1.1": "本批删掉 early"}, {"T1.1"}, "", "main", {}))        # 工单的验收标准只看本批
        why = {"why": "归它做"}
        for later, d, fine in (({"B-002": {"R-001.S1"}}, one(later="B-002", **why), True), ({"B-002": {"R-001.S1"}}, one(later="B-002"), False), ({"B-002": {"R-001.S1"}}, one(later="B-003", **why), False),
                               ({"Q-001": {"R-001.S1"}}, one(later="Q-001", **why), True), ({"Q-001": {"R-001.S2"}}, one(later="Q-001", **why), False),
                               ({"Q-001": {"R-001.S1"}}, one(wrong="和别的矛盾"), False), ({}, one(wrong="和别的矛盾"), True)):
            self.assertEqual(not flaws(d, later), fine, (later, d))
        ran, good = one(ran="启动成功了没有"), one(file="app/src/a.txt", quote="def total()")
        said = "10:00 启动成功了没有\n"
        self.assertEqual((flaws(ran, ran=(0, said), runs=True), flaws(good, ran=(0, said), runs=True)), ([], []))
        self.assertTrue(flaws(good, runs=True) and flaws(good, ran=(1, said), runs=True) and flaws(ran, ran=(1, said)))        # 没运行、运行没成功的不能算通过

    def test_one_quote_cannot_prove_everything(self):
        """拿同一段原文证明内容不同的几条是凑数，退回；各引各的才算。验收标准和场景说的是一回事的可以同一段。"""
        self.requirement("running")
        store.write_text(self.repo / ".factory/scenarios/R-001.md", "- 金额精确\n- 不重复扣\n")
        said = lambda second: self.say({"blocking": [], "checked": [{"id": k, "file": "app/src/a.txt", "quote": q} for k, q in (("T1.1", "断言金额精确"), ("R-001.S1", "断言金额精确"), ("R-001.S2", second))]})
        b = self.run_job(self.batch(ticket("T1", ["put app/src/a.txt 断言金额精确", "append app/src/a.txt 断言不重复扣", "selftest"]), requirement="R-001", final=True,
                                    review_script=[said("断言金额精确"), said("断言不重复扣")]))
        self.assertEqual((b["state"], self.lines("calls")[1:]), ("delivered", ["review new scenarios", "review resume"]))

    def test_review_keeps_evidence_that_still_holds(self):
        """复审只要重新核对受影响的：引测试的，测试没动就算数；引实现的，所在模块和上游都没动才算；条目改了、归的地方没了的重新给。"""
        toml = 'main = "main"\n[modules.app]\npath = "app"\ntest = "true"\n[modules.web]\npath = "web"\ntest = "true"\n'
        self.configure(toml)
        git(self.repo, "checkout", "-qb", "work")
        self.configure(toml, **{"app/a.txt": "这一段没有动\n", "app/b.txt": "这一段后来动\n", "app/tests/test_a.txt": "断言没有动过\n", "web/w.txt": "网页没有动过\n"})
        head = git(self.repo, "rev-parse", "HEAD").strip()
        self.configure(toml, **{"app/b.txt": "这一段后来动\n加了一行\n"})
        at = lambda file, quote: [{"file": file, "quote": quote}]
        checked = {"T1.1": at("app/a.txt:1", "这一段没有动"), "T1.2": at("app/b.txt", "这一段后来动"), "T1.3": at("app/tests/test_a.txt", "断言没有动过"), "T1.4": at("web/w.txt", "网页没有动过"),
                   "T9.1": at("web/w.txt", "网页没有动过"), "R-1.S1": [{"later": "B-002", "why": "归它"}], "R-1.S2": [{"later": "B-009", "why": "归它"}], "R-1.S3": [{"later": "B-002", "why": "归它"}]}
        items = {k: "x" for k in checked if k != "T9.1"}
        self.assertEqual(set(review._held(SimpleNamespace(wt=self.repo, cfg=config.load(self.repo)), {"head": head, "checked": checked}, items, {"B-002": {"R-1.S1"}}, "main")), {"T1.3", "T1.4", "R-1.S1"})

    def test_review_must_run_the_project(self):
        """最终核对要运行项目的：没真运行过、没运行成功，都不能算通过。"""
        self.configure(TOML.replace("[modules.app]", "[modules.app]", 1).replace("push = true", 'push = true\nrun = "echo 启动 >> $BOX/started; ! grep -rq 起不来 app/src"'))
        work = ticket("T1", ["put app/src/a.txt 好", "selftest"])
        b = self.run_job(self.batch(work, final=True, review_script=[["norun"], []]))
        self.assertEqual((b["state"], self.lines("started"), self.lines("calls")[1:]), ("delivered", ["启动"], ["review new scenarios", "review resume"]))
        b = self.run_job(self.batch(ticket("T2", ["put app/src/a.txt 起不来", "selftest"]), final=True))
        self.assertIn("项目运行没成功", store.load(self.repo, "questions", b["question"])["detail"])

    def test_sibling_merged_after_branching(self):
        """评审到一半，同一需求的别的批次合入了、这一批的分支里还没有：它的场景仍然能归给它，不当成这一批漏做；跟上主分支以后就不能了。"""
        self.batch(ticket("T1"), requirement="R-001")
        fake = SimpleNamespace(project=self.repo, target="B1", wt=engine_git.take(self.repo, "batches", "B1", "main"), cfg=config.load(self.repo))
        other = {"id": "B2", "tickets": [{"id": "B2-T1"}]}
        self.assertFalse(review._outside(fake, other))
        (self.repo / "app/src/b.txt").write_text("B2 做的\n")
        git(self.repo, "add", "-A")
        git(self.repo, "commit", "-qm", "B2-T1: 做好了")
        self.assertTrue(review._outside(fake, other))
        self.assertFalse(review._outside(fake, {"id": "B", "tickets": [{"id": "B2-T"}]}))
        git(fake.wt, "rebase", "-q", "main")
        self.assertFalse(review._outside(fake, other))

    def test_interrupted_fix_is_not_a_pass(self):
        """评审的问题修完、复审没出结论就断了：接着复审，不当成通过；没修的先修，不先跑整批门禁。"""
        issue = {"ticket": "T1", "file": "app/src/a.txt:1", "problem": "写错了", "violates": "T1.1"}
        for n, fixed in enumerate((True, False)):
            key = self.batch(ticket("T1", ["put app/src/a.txt 改好了", "selftest"]))
            wt = engine_git.take(self.repo, "batches", "B1", "main")
            (wt / "app/src/a.txt").write_text(f"第 {n} 版\n")
            git(wt, "add", "-A")
            git(wt, "commit", "-qm", "T1: 工单 T1")
            head = git(wt, "rev-parse", "HEAD").strip()
            store.change(self.repo, "batches", "B1", lambda b: (b["tickets"][0].update(status="done"), b.update(review={"round": 1, "head": head, "session": "s1", "blocking": [issue], "fixed": fixed})))
            before = len(self.lines("calls"))
            self.assertEqual(self.run_job(key)["state"], "delivered")
            self.assertEqual(self.lines("calls")[before:], ["review resume"] if fixed else ["T1 new", "review resume"])

    def test_wrong_verdict_on_old_problem(self):
        """主分支上本来就没过的，不算这一批的，也不挡它合入：另提修复需求，交付说明写明是哪些模块。"""
        self.reported("! grep -rq 坏 src", **{"app/src/old.txt": "坏\n"})
        b = self.run_job(self.batch(ticket("T1", ["put app/src/a.txt 好", "selftest"])))
        self.assertEqual((b["state"], self.lines("calls"), questions.waiting(self.repo), b["inherited"]), ("delivered", ["T1 new", "review new"], [], ["app"]))
        self.assertIn("R-001", b["note"])
        r = store.load(self.repo, "requirements", "R-001")
        self.assertIn("做 B1 时发现的", r["text"])
        self.assertEqual((r["state"], len(store.every(self.repo, "requirements"))), ("new", 1))       # 照常等用户确认，只提一条

    def reported(self, check: str, before: str = "", **files) -> None:
        """app 的测试先写出一份有用例的报告再检查：主分支上本来就有的错，要证明测试真跑过才放行。"""
        self.configure("main = \"main\"\n[modules.app]\npath = \"app\"\n" + before + "reports = \"out/*.xml\"\ntest = \"\"\"mkdir -p out; echo '<t><testcase classname=\"Old\" name=\"a\"/></t>' > out/r.xml; " + check + "\"\"\"\n",
                       **{".gitignore": "out/\n.factory/\n", **files})

    def test_quick_is_compared_per_change(self):
        """快测按改动挑着跑：换了改动要重新对照主分支，不拿上一张工单的结果。"""
        self.batch(ticket("T1"))
        fake = SimpleNamespace(project=self.repo, target="B1", id="J", wt=self.repo, cfg=config.load(self.repo), beat=lambda *a, **k: None)
        text = "[app 快测]\nerror 旧的\n"
        with mock.patch.object(build, "ran", return_value=["Old"]), mock.patch.object(gate, "original", side_effect=[("main", "", {}, set()), ("main", text, {}, set())]):
            self.assertEqual([develop.blame(fake, {f}, text)[0] for f in ("app/src/a.txt", "app/src/b.txt")], [False, True])

    def test_old_and_new_errors_are_told_apart(self):
        """没过的里面主分支本来就有的和这次新带来的混在一起：不放行，告诉开发哪些不归它；只剩旧的才放行；同一个起点只对照一次。"""
        self.reported("! grep -rhE 'error' src", **{"app/src/old.txt": "".join(f"error 旧的{c}\n" for c in "甲乙丙丁戊己庚辛壬癸")})
        git(self.repo, "checkout", "-qb", "work")
        self.batch(ticket("T1"))
        fake = SimpleNamespace(project=self.repo, target="B1", id="J", wt=self.repo, cfg=config.load(self.repo), beat=lambda *a, **k: None)
        (self.repo / "app/src/a.txt").write_text("error 新的\n")
        text = lambda: gate.check(self.repo, self.repo, {"app/src/a.txt"}, job="J")[1]
        old, said = develop.blame(fake, {"app/src/a.txt"}, text())
        self.assertTrue(not old and "- error 旧的癸" in said and "- error 新的" not in said)
        (self.repo / "app/src/a.txt").write_text("好\n")
        with mock.patch.object(gate, "original", side_effect=AssertionError("又对照了一次")):
            self.assertTrue(develop.blame(fake, {"app/src/a.txt"}, text())[0])
            self.assertTrue(store.load(self.repo, "requirements", "R-001")["repair"])
            store.change(self.repo, "requirements", "R-001", {"state": "withdrawn"})        # 用户不要那条修复需求：照样放行，不再提
            self.assertTrue(develop.blame(fake, {"app/src/a.txt"}, text())[0])
            self.assertEqual(len(store.every(self.repo, "requirements")), 1)

    def cases(self) -> SimpleNamespace:
        """每个用例一个文件，写着“坏”的没过；整套（suite）和只重跑几个（again）各记一笔在哪跑的。"""
        run = ('mkdir -p out; { echo "<t>"; for f in src/*.case; do n=$(basename $f .case); '
               'if grep -q 坏 $f; then echo "<testcase classname=\'$n\' name=\'a\'><failure message=\'$(cat $f)\'/></testcase>"; '
               'else echo "<testcase classname=\'$n\' name=\'a\'/>"; fi; done; echo "</t>"; } > out/r.xml; ')
        self.configure('main = "main"\n[modules.app]\npath = "app"\nreports = "out/*.xml"\n'
                       f'again = """echo again $(basename $(dirname $PWD)) >> $BOX/where; {run}! grep -rq 坏 src"""\n'
                       f'test = """echo suite $(basename $(dirname $PWD)) >> $BOX/where; {run}grep -rq 坏 src || exit 0; echo FACTORY-ONLY-TESTS; false"""\n',
                       **{".gitignore": "out/\n.factory/\n", "app/src/Old.case": "坏 1\n", "app/src/Mine.case": "好\n"})
        self.batch(ticket("T1"))
        wt = engine_git.take(self.repo, "batches", "B1", "main")
        return SimpleNamespace(project=self.repo, target="B1", id="J", wt=wt, cfg=config.load(wt), beat=lambda *a, **k: None)

    def commit_main(self, **files) -> None:
        for f, body in files.items():
            (self.repo / f"app/src/{f}.case").write_text(body)
        git(self.repo, "add", "-A")
        git(self.repo, "commit", "-qm", "主分支动了")

    def test_old_problem_reruns_only_failed_cases(self):
        """对照主分支先只重跑没过的那几个：也是同样的错就放行，不跑整套；换了个错的、只有这边没过的归这一批。"""
        fake = self.cases()
        (fake.wt / "app/src/Mine.case").write_text("好，改了\n")
        self.assertTrue(develop.gated(fake, {"app/src/Mine.case"})[0])
        self.assertEqual(self.lines("where"), ["suite W1", "again baseline"])
        (fake.wt / "app/src/Mine.case").write_text("坏了\n")
        with mock.patch.object(build, "bad", side_effect=lambda *a, real=build.bad: {**real(*a), "alone": True}):
            ok, text = develop.gated(fake, {"app/src/Mine.case"})
        self.assertFalse(ok)
        self.assertIn("- Old#a", text)
        self.assertNotIn("- Mine#a", text)
        self.assertEqual(self.lines("where")[2:], ["suite W1", "again baseline"])
        self.assertEqual(len(store.every(self.repo, "requirements")), 1)

    def test_only_failing_in_suite_compares_suite(self):
        """这边只在整套里没过、那边单跑过了：说明不了问题，那边也跑整套再比；拉出工作间时的那边只单跑，不再跑整套。"""
        fake = self.cases()
        self.commit_main(Old="好\n")
        (fake.wt / "app/src/Mine.case").write_text("坏了\n")
        self.assertFalse(develop.gated(fake, {"app/src/Mine.case"})[0])
        self.assertEqual(self.lines("where"), ["suite W1", "again baseline", "suite baseline", "again baseline"])

    def test_fixed_on_main_is_picked_up(self):
        """主分支上已经修好的旧问题：跟上主分支再验就过，不让人改代码、不提修复需求；没提交的改动还在。评审正读着工作间的不动它。"""
        fake = self.cases()
        self.commit_main(Old="好了\n")
        (fake.wt / "app/src/Mine.case").write_text("好，改了\n")
        before = git(fake.wt, "rev-parse", "HEAD")
        with self.assertRaises(develop.Behind):
            develop.gated(fake, {"app/src/Mine.case"}, still=True)
        self.assertEqual(git(fake.wt, "rev-parse", "HEAD"), before)
        self.assertTrue(develop.gated(fake, {"app/src/Mine.case"})[0])
        self.assertEqual(git(fake.wt, "rev-parse", "HEAD"), git(self.repo, "rev-parse", "main"))
        self.assertEqual((fake.wt / "app/src/Mine.case").read_text(), "好，改了\n")
        self.assertEqual((store.every(self.repo, "requirements"), store.load(self.repo, "batches", "B1")["behind"]), ([], False))

    def main_moves(self, when: str, times: int, body: str) -> tuple[str, list]:
        """对照主分支时，在排队的某一处（拿工作间前、排到通道时、开始测以后）主分支动 times 次；返回 blame 的结论和每次实际测的那个用例写着什么
        （主分支上先单跑、再跑整套，最后是拉出工作间时的那边）。"""
        fake, left, tested = self.cases(), list(range(times)), []
        (fake.wt / "app/src/Mine.case").write_text("好，改了\n")
        text = gate.check(self.repo, fake.wt, {"app/src/Mine.case"}, job="J")[1]

        def move(where: str) -> None:
            if where == when and left:
                self.commit_main(Old=f"{body} {left.pop()}\n")

        def pin(project, name, main, real=engine_git.pinned):
            move("工作间")
            return real(project, name, main)

        def turn(names, step, real=build._turn):
            move("通道")
            real(names, step)
            tested.append((store.state(self.repo) / "worktrees/baseline/app/src/Old.case").read_text().strip())
            move("测试中")
        with mock.patch.object(engine_git, "pinned", side_effect=pin), mock.patch.object(build, "_turn", side_effect=turn):
            try:
                return "旧的" if develop.blame(fake, {"app/src/Mine.case"}, text)[0] else "新的", tested
            except develop.Behind:
                return "修好了", tested

    def test_compares_with_main_after_waiting(self):
        """等对照工作间的时候主分支修好了：比的是修好以后的，不拿排队前的去提重复的修复需求。"""
        self.assertEqual(self.main_moves("工作间", 1, "好了"), ("修好了", ["好了 0", "好了 0", "坏 1"]))
        self.assertEqual(store.every(self.repo, "requirements"), [])

    def test_compares_with_main_when_lane_comes(self):
        """等通道的时候主分支修好了：排到时换成最新的再测，旧的不测。"""
        self.assertEqual(self.main_moves("通道", 1, "好了"), ("修好了", ["好了 0", "好了 0", "坏 1"]))

    def test_main_moving_after_start_does_not_restart(self):
        """开始测以后主分支再动：跑完的算数，不重来。"""
        self.assertEqual(self.main_moves("测试中", 1, "坏"), ("旧的", ["坏 1"]))

    def test_restless_main_does_not_restart_forever(self):
        """每次排到主分支都又动了：换两次，第三次照跑。"""
        self.assertEqual(self.main_moves("通道", 3, "好了"), ("修好了", ["好了 1", "好了 0", "坏 1"]))

    def test_fixed_on_main_and_new_are_told_apart(self):
        """主分支上已经修好的和这一批改坏的混在一起：先改自己的，改好了再跟上主分支。"""
        fake = self.cases()
        self.commit_main(Old="好了\n")
        with mock.patch.object(build, "bad", return_value={"faults": {"Old#a": "坏 1", "Mine#a": "坏了"}, "alone": True}), \
                mock.patch.object(gate, "recheck", side_effect=[("main", {}), ("", {"Old#a": "坏 1"})]):
            ok, text = develop.blame(fake, {"app/src/Mine.case"}, "[app 测试]\nerror 坏\n")
        self.assertFalse(ok)
        self.assertNotIn("已经修好", text)       # 同一步里还有自己的错，不能整步说成不用改

    def test_old_problems_only_pass_when_sure(self):
        """拿不准是不是旧问题的不放行：输出被截断的、主分支构建就不过的、报错提到这次改的文件的；去修主分支的批次，没过的都归它。"""
        self.batch(ticket("T1"))
        fake = SimpleNamespace(project=self.repo, target="B1", id="J", wt=self.repo, cfg=config.load(self.repo), beat=lambda *a, **k: None)

        def passes(text: str, first: bool = False, there: str = "", ran=("Old",), files=("app/src/a.txt",)) -> bool:
            store.change(self.repo, "batches", "B1", {"original": {}})
            with mock.patch.object(gate, "original", return_value=("main", there or text, {"app 测试": ["Old"]}, set())), mock.patch.object(build, "ran", return_value=list(ran)):
                return develop.blame(fake, set(files), text, first)[0]
        self.assertTrue(passes("[app 测试]\nerror 旧的\n"))
        self.assertFalse(passes(f"[app 测试]\nerror 旧的\n{gate.CUT}\n"))
        self.assertFalse(passes("[app 静态检查]\na.js\n1:2 error 少分号\nb.js\n3:4 error 少分号\n", there="[app 静态检查]\na.js\n1:2 error 少分号\n"))      # 同一句错多了一处
        self.assertFalse(passes("[app 测试]\nerror 编译不过\n", ran=()))                                  # 测试没跑起来，或没配报告
        self.assertFalse(passes("[app 测试]\nerror 旧的\n", ran=("Another",)))                           # 那边跑到的这边没跑到
        (self.repo / "app/src/test_new.py").write_text("assert n == 1\n")
        self.assertFalse(passes("[app 测试]\nerror 旧的\n", files=("app/src/test_new.py",)))              # 这一批的新测试没跑到
        self.assertTrue(passes("[app 测试]\nerror 旧的\n", files=("app/src/test_new.py",), ran=("Old", "app.src.test_new")))
        self.assertTrue(passes("[app 测试]\nerror 旧的\n模拟的 error: Connection refused\n"))             # 日志里带着环境的字样，错还是普通的旧错
        self.assertFalse(passes("[app 构建]\nerror 旧的\n"))
        self.assertFalse(passes("[app 测试]\nerror a.txt\n", first=True))
        rid = self.requirement("running", repair=True)
        store.change(self.repo, "batches", "B1", {"requirement": rid})
        self.assertFalse(passes("[app 测试]\nerror 旧的\n"))

    def test_broken_environment_is_not_an_old_problem(self):
        """像是环境坏了的报错：到主分支上现跑一次，也是同样的错就停下等环境好，不当成旧问题放行。"""
        self.configure('main = "main"\n[modules.app]\npath = "app"\ntest = "echo error: Connection refused; exit 1"\n')
        self.batch(ticket("T1"))
        fake = SimpleNamespace(project=self.repo, target="B1", id="J", wt=self.repo, cfg=config.load(self.repo), beat=lambda *a, **k: None)
        with self.assertRaises(questions.Stuck) as stuck:
            develop.gated(fake, {"app/src/list.txt"})
        self.assertEqual((stuck.exception.scope, stuck.exception.passing, store.every(self.repo, "requirements")), ("global", True, []))

    def test_old_lint_error_still_builds(self):
        """静态检查只剩主分支的旧错：不停在这一步，接着构建和测试，新的错照样拦下。"""
        self.reported("! grep -rh 'error' src", 'lint = "echo error 旧格式; exit 1"\n')
        git(self.repo, "checkout", "-qb", "work")
        self.batch(ticket("T1"))
        fake = SimpleNamespace(project=self.repo, target="B1", id="J", wt=self.repo, cfg=config.load(self.repo), beat=lambda *a, **k: None)
        (self.repo / "app/src/a.txt").write_text("error 新的\n")
        ok, text = develop.gated(fake, {"app/src/a.txt"})
        self.assertFalse(ok)
        self.assertIn("error 新的", text)
        (self.repo / "app/src/a.txt").write_text("好\n")
        self.assertTrue(develop.gated(fake, {"app/src/a.txt"})[0])

    def test_repair_is_not_asked_twice(self):
        """用户撤回过的修复需求，做批次时再碰到不重复提；每日检查再查到时能再提。"""
        store.save(self.repo, "requirements", "R-001", {"id": "R-001", "text": "修", "state": "withdrawn", "repair": True, "mends": ["app"]})
        requirement.mend(self.repo, ["app"], "没过")
        self.assertEqual(len(store.every(self.repo, "requirements")), 1)
        requirement.mend(self.repo, ["app"], "没过，日志里有 ghp_" + "a" * 36, again=True)
        self.assertEqual((requirement.mending(self.repo), requirement.mending(self.repo, closed=True)), ({"app": "R-002"}, {}))
        self.assertNotIn("ghp_", store.load(self.repo, "requirements", "R-002")["text"])

    def answered_after_main_moved(self) -> dict:
        """搁置期间主分支动了，用户答了问题，接着跑。"""
        self.assertEqual(store.load(self.repo, "batches", "B1")["state"], "held")
        (self.repo / "app/src/moved.txt").write_text("主分支动了\n")
        git(self.repo, "add", "-A")
        git(self.repo, "commit", "-qm", "动了")
        questions.answer(self.repo, questions.waiting(self.repo)[0]["id"], 0, "按我说的改")
        return self.run_job(job.new(self.repo, "batch", "B1"))

    def test_catch_up_keeps_half_done_work(self):
        """答完问题先跟上主分支：没提交的半截改动不丢、不挡路。"""
        self.configure('main = "main"\n[modules.app]\npath = "app"\ntest = \'test ! -e "$BOX/broken" || exit 75\'\n')
        (self.box / "broken").touch()
        self.run_job(self.batch(ticket("T1", ["put app/src/list.txt 改到一半", "selftest"], ["selftest"])))
        (self.box / "broken").unlink()
        self.assertEqual((self.answered_after_main_moved()["state"], (self.repo / "app/src/list.txt").read_text().strip()), ("delivered", "改到一半"))
        # 变基做完、还没放回去就断了：下次接着放
        store.change(self.repo, "batches", "B1", {"behind": True})
        (self.repo / "app/src/list.txt").write_text("断之前改的\n")
        fake = SimpleNamespace(project=self.repo, target="B1", wt=self.repo, cfg=config.load(self.repo))
        engine_git.save_patch(self.repo, self.repo / ".factory/patches/B1-behind.patch")
        develop.catch_up(fake)
        self.assertEqual((self.repo / "app/src/list.txt").read_text().strip(), "断之前改的")

    def test_moved_line_is_reviewed_again(self):
        """评审通过后只把一行挪了位置、一个字没改：也要复审，不能当成没变就合。"""
        self.configure('main = "main"\n[modules.app]\npath = "app"\ntest = "true"\nfull = \'test "$(tail -1 src/m.txt)" != 新行\'\n', **{"app/src/m.txt": "甲\n乙\n"})
        b = self.run_job(self.batch(ticket("T1", ["put app/src/m.txt 甲\n乙\n新行", "selftest"]), architect_script=[["put app/src/m.txt 甲\n新行\n乙"]]))
        self.assertEqual((b["state"], self.lines("calls")), ("delivered", ["T1 new", "review new", "architect new", "review resume"]))
        self.assertEqual(b["touched"], [])

    def test_catch_up_conflict_voids_passed_review(self):
        """评审通过后停下等别人，接着做时跟主分支合了冲突：评审结论当场作废，先复审，不等检查全跑完才发现。"""
        target = self.repo / "app/src/list.txt"
        (self.repo / ".git/info/exclude").write_text(".factory/\n")      # 这里工作间就是项目目录：状态不能当成没提交的改动收走
        self.batch(ticket("T1"))
        git(self.repo, "checkout", "-qb", "work")
        target.write_text("本批的\n")
        git(self.repo, "commit", "-qam", "本批")
        git(self.repo, "checkout", "-q", "main")
        target.write_text("主分支的\n")
        git(self.repo, "commit", "-qam", "主分支")
        git(self.repo, "checkout", "-q", "work")
        store.change(self.repo, "batches", "B1", {"behind": True, "review": {"round": 1, "passed": True, "passed_head": git(self.repo, "rev-parse", "HEAD").strip(), "blocking": []}})
        fake = SimpleNamespace(project=self.repo, target="B1", id="J", wt=self.repo, cfg=config.load(self.repo), beat=lambda *a, **k: None)

        def merged(*_, **__) -> tuple:
            target.write_text("主分支的\n本批的\n")
            return 0, "", {}
        with mock.patch.object(design, "_session", side_effect=merged):
            develop.catch_up(fake)
        b = store.load(self.repo, "batches", "B1")
        self.assertEqual((b["touched"], b["review"].get("passed"), bool(b["review"]["passed_head"])), (["app/src/list.txt"], None, True))
        with mock.patch.object(review, "_review", side_effect=lambda job, batch, rv: {**rv, "head": "x", "blocking": []}) as again:
            review.run(fake)
        self.assertEqual((again.call_count, store.load(self.repo, "batches", "B1")["touched"]), (1, []))

    def test_gate_follows_main_first(self):
        """整批门禁验的是跟上主分支以后的样子，不在旧的主分支上先白验一遍；只多了工厂文档的不动。"""
        (self.repo / ".git/info/exclude").write_text(".factory/\n")
        self.batch(ticket("T1"))
        git(self.repo, "checkout", "-qb", "work")
        (self.repo / "app/src/mine.txt").write_text("本批的\n")
        git(self.repo, "add", "-A")
        git(self.repo, "commit", "-qm", "本批")
        fake = SimpleNamespace(project=self.repo, target="B1", id="J", wt=self.repo, cfg=config.load(self.repo), beat=lambda *a, **k: None)
        seen = []

        def verify(path: str) -> str:
            git(self.repo, "checkout", "-q", "main")
            (self.repo / path).parent.mkdir(parents=True, exist_ok=True)
            (self.repo / path).write_text("主分支的\n")
            git(self.repo, "add", "-A")
            git(self.repo, "commit", "-qm", path)
            git(self.repo, "checkout", "-q", "work")
            with mock.patch.object(deliver, "_gate", side_effect=lambda *a, **k: seen.append((self.repo / path).exists()) or (True, "")):
                self.assertTrue(deliver.verified(fake, "整批门禁"))
        verify("factory/design/x.md")
        verify("app/src/theirs.txt")
        self.assertEqual(seen, [False, True])

    def test_catch_up_keeps_open_findings(self):
        """答完问题先跟上主分支：评审指出的问题还没改的，不会被当成改过了。"""
        self.configure(TOML.replace("push = true\n", ""))
        bad = lambda n: self.say({"blocking": [{"ticket": "T1", "file": "app/src/a.txt:1", "problem": f"问题{n}", "violates": "T1.1"}], "suggestions": []})
        self.run_job(self.batch(ticket("T1", *(["put app/src/a.txt " + w, "selftest"] for w in ("一", "二", "三", "改好了"))),
                                review_script=[bad(1), bad(2), bad(3), ['say {"blocking": [], "suggestions": []}']]))
        self.assertEqual((self.answered_after_main_moved()["state"], (self.repo / "app/src/a.txt").read_text().strip()), ("delivered", "改好了"))

    def test_added_assertions_pass_without_rerun(self):
        """用例少了没过的不记成“同样内容没过”：架构补写了要改的旧测试，同样的内容再验就过。"""
        self.reported("true")
        store.write_json(build._baseline(self.repo, "app"), {"Old#a": "passed", "Old#gone": "passed"})
        (self.repo / "app/src/a.txt").write_text("改了\n")
        check = lambda **more: gate.check(self.repo, self.repo, {"app/src/a.txt"}, job="J", **more)[0]
        self.assertEqual([check(), check(), check(assertions=["app/src/Old.java"])], [False, False, True])

    def test_failed_daily_keeps_old_case_list(self):
        """每日检查没跑通的那次不当用例对照：报告可能只有一半，接着用上次跑通时记的；跑通了才换。"""
        for command, want in (("exit 1", ["Old#kept"]), ("true", ["New#a"])):
            self.reported(command)
            store.write_json(build._baseline(self.repo, "app"), {"Old#kept": "passed"})
            with mock.patch.object(build, "_cases", return_value={"New#a": "passed"}):
                build.run(self.repo, self.repo, config.load(self.repo), "app", "test", "J", baseline=True)
            self.assertEqual(list(store.read_json(build._baseline(self.repo, "app"))), want)

    def test_sync_leaves_confirmed_documents_alone(self):
        """整理命令顺手改了已确认的文档、项目配置的，恢复原样：不算工单份内，也不因此判越界。"""
        self.configure('main = "main"\n[modules.app]\npath = "."\nsync = "echo 重排 >> factory/requirements/R-001.md; echo >> factory.toml; echo 好 >> app/src/a.txt"\n', **{"factory/requirements/R-001.md": "需求\n"})
        engine_git.hide_state(self.repo)
        (self.repo / "app/src/a.txt").write_text("改了\n")
        ok, files, made, _ = gate.sync(self.repo, self.repo, {"app/src/a.txt"})
        self.assertEqual((ok, files, (self.repo / "factory/requirements/R-001.md").read_text()), (True, {"app/src/a.txt"}, "需求\n"))

    def test_renamed_or_nameless_reaches_downstream(self):
        """改了名、删了的声明，下游用的还是旧名字，照样算用到；常见文件名里又取不出名字的，当成下游全用到。"""
        self.configure(TOML + '\n[modules.core]\npath = "core"\n\n[modules.web]\npath = "web"\ndeps = ["core"]\n\n[modules.mail]\npath = "mail"\ndeps = ["core"]\n',
                       **{"core/utils.py": "def parse_date():\n    pass\n", "core/config.py": "x = 5\n", "web/a.py": "parse_date()\n", "mail/a.py": "pass\n"})
        git(self.repo, "checkout", "-qb", "work")
        reached = lambda f, text: ((self.repo / f).write_text(text), gate._reached(self.repo, config.load(self.repo), {"web", "mail"}, {f}))[1]
        self.assertEqual((reached("core/utils.py", "def parse_day():\n    pass\n"), reached("core/config.py", "x = 6\n")), ({"web"}, {"web", "mail"}))

    def test_dead_waiters_do_not_hold_new_batches(self):
        """排队的进程没了、记录还在：不算在排队，新批次照派。"""
        queue = store.HOME / "channels" / "queue" / "build"
        queue.mkdir(parents=True, exist_ok=True)
        gone = subprocess.Popen(["true"])
        gone.wait()
        for n in range(channels.BUILD_LANES):
            store.write_json(queue / f"1{time.time() + n:017.6f}-{gone.pid}.json", [])
        self.assertEqual((channels.waiting(), list(queue.glob("*.json"))), ([], []))

    def test_silent_failure_is_not_blamed_on_main(self):
        """检查没过、什么都没打出来，主分支上是过的：归这一批。"""
        self.batch(ticket("T1"))
        fake = SimpleNamespace(project=self.repo, target="B1", id="J", wt=self.repo, cfg=config.load(self.repo), beat=lambda *a, **k: None)
        with mock.patch.object(gate, "original", return_value=("main", "", {}, set())):
            self.assertFalse(develop.blame(fake, {"app/src/a.txt"}, "[app 测试]\n")[0])

    def test_asking_for_help_does_nothing(self):
        """问用法、写错选项的，只说用法，什么都不做：不当成需求提交，也不真去跑全量、卸载服务。"""
        with mock.patch.object(cli, "_api", side_effect=AssertionError("真提交了")), mock.patch.object(cli, "uninstall", side_effect=AssertionError("真卸载了")), \
                mock.patch.object(cli, "install", side_effect=AssertionError("真安装了")), mock.patch.object(cli, "verify", side_effect=AssertionError("真跑全量了")), \
                mock.patch.object(job, "service", side_effect=AssertionError("真改设置了")), mock.patch("builtins.print"):
            for cmd in ("submit", "confirm", "answer", "withdraw", "auto", "standing", "verify", "install", "uninstall", "pause", "notify"):
                self.assertEqual([cli.main([cmd, h]) for h in ("--help", "-h")], [0, 0], cmd)
            for words in (["submit", "加个按钮", "--mistakes"], ["submit"], ["submit", " "], ["verify", "--dry-run"], ["uninstall", "x"], ["pause", "一下"]):
                self.assertEqual(cli.main(words), 1, words)
        with mock.patch.object(cli, "_api") as sent, mock.patch("builtins.print"):
            self.assertEqual(cli.main(["submit", "给命令加上 --help 选项", "--mistake"]), 0)       # 需求正文里提到选项的照收
        self.assertEqual(sent.call_args[0][1]["text"], "给命令加上 --help 选项")

    def test_unconfirmed_repair_is_noted(self):
        """主分支上没过、修复需求还等着确认的：页面上提醒；确认了就不再提。"""
        rid = self.requirement("pending", repair=True, mends=["app"])
        self.assertIn(rid, scheduler.notes(self.repo)[0])
        store.change(self.repo, "requirements", rid, {"state": "confirmed"})
        self.assertEqual(scheduler.notes(self.repo), [])

    def test_scenarios_cannot_be_pushed_to_yourself(self):
        """一批被别的需求改过：原需求的场景能说被它取代，它自己的场景必须有证据。"""
        self.requirement("running")
        store.save(self.repo, "requirements", "R-002", {"id": "R-002", "text": "改", "state": "running", "follows": ["B1"]})
        store.write_text(self.repo / ".factory/scenarios/R-001.md", "- 老的场景\n")
        store.write_text(self.repo / ".factory/scenarios/R-002.md", "- 新的场景\n")
        said = lambda *two: self.say({"blocking": [], "checked": [{"id": "T1.1", "file": "app/src/a.txt", "quote": "断言老的行为"}, *({"id": k, "later": "R-002", "why": "被它取代了"} for k in two)]
                                      + ([{"id": "R-002.S1", "file": "app/src/a.txt", "quote": "断言新的行为"}] if len(two) < 2 else [])})
        b = self.run_job(self.batch(ticket("T1", ["put app/src/a.txt 断言老的行为", "append app/src/a.txt 断言新的行为", "selftest"]), requirement="R-001", final=True,
                                    review_script=[said("R-001.S1", "R-002.S1"), said("R-001.S1")]))
        self.assertEqual((b["state"], len(self.lines("calls"))), ("delivered", 3))

    def test_scenarios_of_the_next_batch(self):
        """改了这一批的需求自己还有别的批次没做：它的场景能归给那一批。"""
        self.requirement("running")
        store.save(self.repo, "requirements", "R-002", {"id": "R-002", "text": "改", "state": "running", "follows": ["B1"]})
        store.save(self.repo, "batches", "B2", {"id": "B2", "state": "waiting", "requirement": "R-002", "depends": ["B1"], "tickets": [ticket("X1")]})
        store.save(self.repo, "batches", "B3", {"id": "B3", "state": "waiting", "requirement": "R-001", "depends": ["B1"], "tickets": [ticket("X2")]})
        store.change(self.repo, "requirements", "R-002", {"follows": ["B1", "B3"]})
        store.write_text(self.repo / ".factory/scenarios/R-002.md", "- 归下一批的场景\n- 归改过的那一批的场景\n")
        said = self.say({"blocking": [], "checked": [{"id": "T1.1", "file": "app/src/a.txt", "quote": "断言老的行为"}, {"id": "R-002.S1", "later": "B2", "why": "归 B2 那一批做"}, {"id": "R-002.S2", "later": "B3", "why": "归 B3 那一批做"}]})
        b = self.run_job(self.batch(ticket("T1", ["put app/src/a.txt 断言老的行为", "selftest"]), requirement="R-001", final=True, review_script=[said]))
        self.assertEqual((b["state"], len(self.lines("calls"))), ("delivered", 2))

    def test_business_modules_always_ask(self):
        """标了 business 的模块：模型说不影响业务也不自动定。"""
        q = {"title": "按钮放哪边", "detail": "d", "options": [{"label": "左", "effect": "e"}], "recommend": 0, "reason": "r", "cost": "c", "basis": "业内通行做法",
             "reversible": True, "costs_money": False, "business": False, "scope": "batch", "batch": "B1", "requirement": ""}
        self.batch(ticket("T1"))
        self.assertTrue(questions.automatic(self.repo, q))
        self.configure(TOML + "business = true\n")
        self.assertFalse(questions.automatic(self.repo, q))

    def test_text_files_and_modes_count(self):
        """requirements.txt、源码目录恰好叫 factory、可执行位、子模块换了提交，都算内容变了，要重新验。"""
        (self.repo / ".gitignore").write_text(".factory/\n")
        self.configure('main = "main"\n[modules.all]\npath = "."\ntest = "! grep -q 坏 requirements.txt factory/a.py && test -x run.sh"\n',
                       **{"requirements.txt": "好\n", "factory/a.py": "好\n", "run.sh": "#!/bin/sh\n"})
        cfg, passes = config.load(self.repo), lambda f: gate.check(self.repo, self.repo, {f})[0]
        (self.repo / "run.sh").chmod(0o755)
        self.assertTrue(passes("run.sh"))
        for f in ("requirements.txt", "factory/a.py"):
            (self.repo / f).write_text("坏\n")
            self.assertFalse(passes(f), f)
            (self.repo / f).write_text("好\n")
        (self.repo / "run.sh").chmod(0o644)
        self.assertFalse(passes("run.sh"))
        self.assertTrue(config.shared({**cfg, "modules": {}}, "CMakeLists.txt"))
        git(self.repo, "-c", "protocol.file.allow=always", "submodule", "add", "-q", str(self.remote), "lib")
        git(self.repo, "add", "-A")
        git(self.repo, "commit", "-qm", "子模块")
        build.forget(self.repo)
        before = build.fingerprint(self.repo, cfg, "all", "test")
        git(self.repo / "lib", "commit", "-q", "--allow-empty", "-m", "往前走一步")
        build.forget(self.repo)
        self.assertNotEqual(build.fingerprint(self.repo, cfg, "all", "test"), before)

    def test_moved_tests_are_not_deleted(self):
        """测试只是挪了包或模块，断言一条没少的放行；挪的时候少了断言、加了跳过、几个并成一个的照旧拦。"""
        body = "class {0} {{\n    @Test void a() {{ assertThat(1).isEqualTo(1); }}\n    @Test void b() {{ assertThat(2).isEqualTo(2); }}\n}}\n"
        old, new = "app/src/test/java/x/job/MoveTest.java", "app/src/test/java/x/impl/MoveTest.java"
        twin = "app/src/test/java/x/other/MoveTest.java"
        for f in (old, twin):
            store.write_text(self.repo / f, body.format("MoveTest"))
        subprocess.run(["git", "add", "-A"], cwd=self.repo, check=True)
        subprocess.run(["git", "commit", "-qm", "已有的测试"], cwd=self.repo, check=True)
        (self.repo / old).unlink()
        self.assertIn("删掉了", gate.violations(self.repo, {old}, ["app/"])[0])
        store.write_text(self.repo / new, "package x.impl;\n" + body.format("MoveTest"))
        self.assertEqual(gate.violations(self.repo, {old, new}, ["app/"]), [])
        store.write_text(self.repo / new, "@Disabled\n" + body.format("MoveTest"))
        self.assertIn("跳过标记", gate.violations(self.repo, {old, new}, ["app/"])[0])
        store.write_text(self.repo / new, body.format("MoveTest").replace("assertThat(2).isEqualTo(2);", ""))
        self.assertIn("删掉了", gate.violations(self.repo, {old, new}, ["app/"])[0])
        store.write_text(self.repo / new, body.format("MoveTest"))
        (self.repo / twin).unlink()
        self.assertEqual(len(gate.violations(self.repo, {old, new, twin}, ["app/"])), 1)      # 两个并成一个，多出来的算删

    def test_moved_tests_across_tickets(self):
        """前一张工单建好新的、后一张才删旧的，也算挪；新的断言少了照旧拦，一个新的不能抵两个旧的。"""
        body = "class MoveTest {\n    @Test void a() { assertThat(1).isEqualTo(1); }\n    @Test void b() { assertThat(2).isEqualTo(2); }\n}\n"
        old, twin, new = (f"app/src/test/java/x/{d}/MoveTest.java" for d in ("job", "other", "impl"))

        def commit(text: str = "") -> None:
            git(self.repo, "add", "-A")
            git(self.repo, "commit", "-qm", text or "前一张工单")
        for f in (old, twin):
            store.write_text(self.repo / f, body)
        commit("已有的测试")
        git(self.repo, "checkout", "-qb", "work")
        store.write_text(self.repo / new, body.replace("assertThat(2).isEqualTo(2);", ""))
        commit()
        (self.repo / old).unlink()
        self.assertIn("删掉了", gate.violations(self.repo, {old}, ["app/"])[0])
        git(self.repo, "checkout", "--", old)
        store.write_text(self.repo / new, body)
        commit()
        (self.repo / old).unlink()
        self.assertEqual(gate.violations(self.repo, {old}, ["app/"]), [])
        commit()
        (self.repo / twin).unlink()
        self.assertIn("删掉了", gate.violations(self.repo, {twin}, ["app/"])[0])

    def test_weakened_tests_are_caught(self):
        """削弱已有测试、数得出来的都拦得住：删断言、删用例、跳过、只跑一个、改测试命令、在构建配置里排除；正常的改动不拦。"""
        java = '@CsvSource({"1, 2, true"})\n@ParameterizedTest\nvoid adds(int a) {\n  int want = 3;\n  assertThat(f(a)).isEqualTo(want);\n}\n'
        js, py = "it('adds', () => {\n  expect(f(1)).toBe(2)\n})\n", "def test_a():\n    assert f() == 1\n"
        go, swift = 'func TestA(t *testing.T) {\n  if f() != 1 { t.Fatal("x") }\n}\n', "func testA() {\n  XCTAssertEqual(f(), 1)\n}\n"
        old = {"app/ATest.java": java, "app/a.test.js": js, "app/test_a.py": py, "app/a_test.go": go, "app/ATests.swift": swift, "app/__snapshots__/a.snap": "旧\n",
               "app/package.json": '{\n  "scripts": {\n    "test": "vitest"\n  }\n}\n', "app/vite.config.ts": "export default {\n}\n",
               "app/tests/test_b.py": "@pytest.mark.parametrize('a,b', [(1, True), (2, False)])\ndef test_b(a, b):\n    \"\"\"说明\"\"\"\n    got = g('准备', 7)\n    assert ok(got) is b\n",
               "app/b_test.go": "func TestB(t *testing.T) {\n  cases := []struct{ a int; ok bool }{{1, true}}\n}\n", "app/tests/want.csv": "a,1\n", "app/tests/want.json": '{\n  "a": [1]\n}\n', "app/tests/requirements.txt": "x==1\n", "app/tests/none.json": "[]\n", "app/pyproject.toml": "[a]\n", "app/build.gradle": "test {\n}\njar {\n}\n"}
        self.configure(TOML, **old)
        weak = lambda f, a, b: ((self.repo / f).write_text(old[f].replace(a, b)), gate._weakened(self.repo, "main", f), (self.repo / f).write_text(old[f]))[1]
        for f, a, b in (("app/ATest.java", "@Param", "@DisabledOnOs(MAC)\n@Param"), ("app/a.test.js", "it('adds'", "it.only('adds'"),
                        ("app/test_a.py", "def test_a", "def helper_a"), ("app/test_a.py", "def ", "@pytest.mark.xfail\ndef "), ("app/a_test.go", "t.Fatal(\"x\")", "return"),
                        ("app/ATests.swift", "XCTAssertEqual(f(), 1)", "_ = f()"), ("app/package.json", "vitest", "true"),
                        ("app/vite.config.ts", "{\n", "{\n  test: { exclude: ['a'] },\n"), ("app/tests/test_b.py", "(2,", "pytest.param(2, marks=pytest.mark.skip,"), ("app/pyproject.toml", "[a]", "[a]\naddopts = '--ignore=tests/a'"), ("app/build.gradle", "test {", "test {\n  enabled = false")):
            self.assertTrue(weak(f, a, b), (f, b))
        for f, a, b in (("app/ATest.java", "  int want = 3;", "    int want = 3;  // 说明"), ("app/a.test.js", "it('adds'", 'it("加起来"'), ("app/a.test.js", "it(", "it.each([[1]])("), ("app/tests/test_b.py", "说明", "别的说明"), ("app/tests/test_b.py", "7", "8"), ("app/tests/test_b.py", "(2, False)", "(2, False), (3, True)"),
                        ("app/tests/test_b.py", "got", "total"), ("app/tests/want.csv", "a,1\n", "a,1\nb,2\n"), ("app/tests/want.json", "[1]", "[1, 2],\n  \"b\": 1"), ("app/tests/requirements.txt", "1", "2"), ("app/pyproject.toml", "[a]", "[a]\nexclude = ['tests*']"), ("app/tests/test_b.py", "'a,b'", "'a,c'"), ("app/tests/test_b.py", "    got", "    m.fit(1)\n    got"), ("app/build.gradle", "jar {", "jar {\n  enabled = false"), ("app/package.json", "\"vitest\"", "\"vitest\",\n    \"test:e2e\": \"x\""), ("app/test_a.py", "== 1\n", "== 1\n\n\ndef test_b():\n    assert f() == 2\n")):
            self.assertEqual(weak(f, a, b), "", (f, b))

    def test_indirect_users_are_tested(self):
        """下游没直接提到改过的文件，但用了同一模块里提到它的文件、用的是它的接口或转出它的入口：一样要跑测试；再隔一层的、完全没用到的不跑。"""
        module = lambda n, deps: f'[modules.{n}]\npath = "{n}"\ndeps = {json.dumps(deps)}\ntest = "true"\n'
        self.configure('main = "main"\n' + module("core", []) + module("mid", ["core"]) + module("top", ["mid"]) + module("other", ["core"]),
                       **{"core/Money.java": "class Money { Rate r; }", "core/Rate.java": "class Rate {}", "core/PayImpl.java": "class PayImpl implements Pay {}", "core/Pay.java": "interface Pay {}",
                          "core/src/index.ts": "export * from './round'", "core/src/round.ts": "export const round = 1", "mid/Bill.java": "uses Money", "top/Page.java": "uses Bill", "other/Else.java": "uses Pay", "other/a.ts": "import { round } from '@x/core'"})
        reached = lambda f: gate._reached(self.repo, config.load(self.repo), {"mid", "top", "other"}, {f})
        self.assertEqual([reached(f"core/{f}.java") for f in ("Money", "Rate", "PayImpl", "Nobody")], [{"mid"}, {"mid"}, {"other"}, set()])
        self.assertEqual(reached("core/src/round.ts"), {"other"})

    def test_rule_files_need_the_user(self):
        """给会话立规矩的文件、没写清理由的，开发补登记不了；架构补路径也要写理由，太宽的、受保护的补不进去。"""
        self.configure(TOML + '[[rules]]\npaths = ["app/**"]\nfile = "docs/rule.md"\n', **{"docs/rule.md": "规则\n", "docs/list.md": "登记\n"})
        self.batch(ticket("T1"))
        store.save(self.repo, "batches", "B2", {"id": "B2", "state": "running", "tickets": [{**ticket("X1"), "allowed_paths": ["busy/"]}]})
        claim = lambda *args: gate._claim(self.repo, self.repo, store.load(self.repo, "batches", "B1"), "T1", list(args))
        with contextlib.redirect_stdout(io.StringIO()):
            self.assertEqual([claim("CLAUDE.md", "这里必须跟着改一行"), claim("docs/rule.md", "这里必须跟着改一行"), claim("docs/list.md", "嗯"), claim("docs/list.md", "新增的接口要登记一行")], [1, 1, 1, 0])
        fake = SimpleNamespace(project=self.repo, wt=self.repo, cfg=config.load(self.repo))
        ok, bad = design._allow(fake, {"id": "B1"}, ["docs/a.md", {"path": "app", "why": "整个模块都放开"}, {"path": "docs/rule.md", "why": "顺手改改规则"}, {"path": "docs/list.md", "why": "新增的接口要登记一行"},
                                             {"path": "docs", "why": "里面有规则文件的目录"}, {"path": "busy/a.md", "why": "别的批次也在改，合入时再对齐"}])
        self.assertEqual(([a["file"] for a in ok], len(bad)), (["docs/list.md", "busy/a.md"], 4))
        self.assertTrue(gate.violations(self.repo, {"app/CLAUDE.md"}, ["app/"], cfg=fake.cfg))
        self.assertEqual(gate.violations(self.repo, {"app/CLAUDE.md"}, ["app/CLAUDE.md"], cfg=fake.cfg), [])

    def test_design_covers_the_requirement(self):
        """确认过的每一条都要有工单做、每张工单都说清做的是哪条，设计文档不能是空的。"""
        rid = self.requirement("confirmed", **self.CONFIRMED)
        fake = SimpleNamespace(project=self.repo, target=rid, wt=self.repo, cfg=config.load(self.repo))
        store.write_text(self.repo / "factory/design/x.md", self.CONTRACT)
        flaws = lambda ticket, **more: "；".join(f for f in design._plan_flaws(fake, {"design_doc": "factory/design/x.md", "relies": [], "assumptions": [], "batches": [{"title": "做", "tickets": [ticket]}], **more}) if "只许改" not in f)
        self.assertEqual(flaws(self.TICKET), "")
        self.assertIn("没有工单做这几条：D1", flaws({**self.TICKET, "covers": ["C1"]}))
        self.assertEqual(flaws({**self.TICKET, "covers": ["C1"]}, uncovered={"D1": "现在就是这样排的"}), "")
        self.assertEqual(flaws(None, batches=[{"title": "做", "tickets": [self.TICKET] * 5}]), "")        # 拆得细不退回
        self.assertIn("第 0、1 批会改到同一处代码", flaws(None, batches=[{"title": "做", "tickets": [self.TICKET]}] * 2))
        self.assertIn("covers", flaws({**self.TICKET, "covers": []}))
        self.assertIn("covers", flaws({**self.TICKET, "covers": ["C1", "D1", "C9"]}))
        store.write_text(self.repo / "factory/design/x.md", "契约")
        self.assertIn("几乎是空的", flaws(self.TICKET))

    def test_next_ticket_knows_what_was_decided(self):
        """同一批后面的工单看得到前面的做完了什么、定了什么。"""
        done, t = {**ticket("T1"), "status": "done", "told": "金额统一用 Money 类"}, ticket("T2")
        self.batch(done, t)
        b = store.load(self.repo, "batches", "B1")
        self.assertIn("金额统一用 Money 类", develop._prompt(SimpleNamespace(project=self.repo, cfg=config.load(self.repo), wt=self.repo), b, t, False))

    def test_add_project_is_ready_to_commit(self):
        """登记项目：状态目录马上忽略，主分支名照实际的填；不是仓库的报错退出；配置提交了自己接着开工，不用点。"""
        fresh = self.box / "fresh"
        fresh.mkdir()
        git(fresh, "init", "-q", "-b", "master")
        with contextlib.redirect_stdout(io.StringIO()):
            self.assertEqual((cli.main(["add", str(fresh)]), cli.main(["add", str(self.box)])), (0, 1))
        self.assertIn('main = "master"', (fresh / "factory.toml").read_text())
        store.write_json(fresh / ".factory/x.json", {})
        self.assertEqual(git(fresh, "status", "--porcelain"), "?? factory.toml\n")
        with mock.patch.object(scheduler, "projects", lambda: [fresh]), mock.patch.object(scheduler, "tick", lambda *a: []):
            scheduler._one_round()
            self.assertEqual(len(questions.waiting(fresh)), 1)
            store.write_text(fresh / "app/a.txt", "代码")
            git(fresh, "add", "-A")
            git(fresh, "commit", "-qm", "配置")
            scheduler._one_round()
            self.assertEqual(questions.waiting(fresh), [])

    def test_pending_requirement_can_be_dropped(self):
        """待确认的需求撤回就是不做了；有别的需求等着它的撤不了。"""
        rid = self.requirement("pending")
        requirement.withdraw(self.repo, rid)
        self.assertEqual(store.load(self.repo, "requirements", rid)["state"], "withdrawn")

    def test_made_up_document_is_not_a_basis(self):
        """说依据是项目文档的要附原文：编出来的、引自己写的设计文档的，按模型自己的判断算。影响业务的不管有没有依据、模型标没标，都不自动定。"""
        self.configure(TOML, **{"docs/fee.md": "手续费按笔收，每笔两元\n", "factory/design/x.md": "手续费按比例收取\n"})
        q = {"title": "手续费怎么收", "detail": "d", "options": [{"label": "按笔", "effect": "e"}], "recommend": 0, "basis": "项目已有文档", "reason": "文档写了",
             "cost": "无", "reversible": True, "costs_money": False, "business": True}
        for n, (source, real) in enumerate((({"file": "docs/fee.md:1", "quote": "手续费按笔收，每笔两元"}, True), ({"file": "docs/fee.md", "quote": "手续费按月收取"}, False),
                                            ({"file": "factory/design/x.md", "quote": "手续费按比例收取"}, False), ({"file": "./factory/design/x.md", "quote": "手续费按比例收取"}, False), (None, False))):
            store.save(self.repo, "batches", f"B{n}", {"id": f"B{n}", "state": "held", "tickets": []})
            qid = questions.ask(self.repo, {**q, "source": source}, batch=f"B{n}")
            self.assertEqual((store.load(self.repo, "questions", qid)["basis"] == "项目已有文档", questions.flaws({**q, "source": source}, self.repo) == []), (real,) * 2)
        plain = {**q, "title": "按钮放哪边", "source": {"file": "docs/fee.md", "quote": "手续费按笔收，每笔两元"}}
        self.assertEqual([questions.automatic(self.repo, {**x, "scope": "batch", "batch": "B1", "requirement": ""}) for x in (q, {**q, "business": False}, plain, {**plain, "business": False})], [False, False, False, True])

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
        for bad in ("git push origin main", "cd x && git push -f", "git -C . push origin HEAD:main", "git reset --hard HEAD~1", "rm -rf ~", "rm -rf target", "mysql -e 'DROP TABLE t'", "mvn -q test",
                    "git diff --outp=/tmp/x", "git log 'a", "git log \"$HOME\"", "git log \"a'\" ; rm -rf x \"'\"",
                    "git diff {/x/.env,/dev/null}", "ls app/a.txt(e:touch\\ x:)", "ls =ls", "ls ~+/..", "ls [a-z]"):
            self.assertEqual(rc(bad), 2, bad)
        for fine in ("git status", "git log --oneline", "git log --grep push", "git log --grep='a;b'", "git diff HEAD~1 HEAD^", "git log --grep='修(一)'"):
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
        if (self.repo / "APP").exists():        # 不分大小写的文件系统：换个大小写还是同一个文件
            self.assertEqual((write(wt, ".GIT"), read(self.repo, "Read", file_path=".FACTORY/Scenarios/R-001.md"), read(wt, "Read", file_path="app/.ENV")), (2, 2, 2))
            self.assertEqual(read(wt, "Read", file_path="APP/src/a"), 0)
        for glob, code in ((".env*", 2), ("*.{ts,pem}", 2), ("**/*", 2), (".factory/**", 2), ("*.{ts,java}", 0), ("src/**/*.py", 0), ("!*.pem", 0)):
            self.assertEqual(read(self.repo, "Grep", pattern="x", glob=glob), code, glob)      # 搜索的 glob 会盖过 .gitignore
        claim = f"python3 {SRC / 'engine/gate.py'} claim app/a.txt"
        self.assertEqual((use(wt, command=claim + " '登记在 /etc/x; 要一起改'"), use(wt, command=f"python3 {SRC / 'engine/gate.py'} claim /etc/x 改它")), (0, 2))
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
