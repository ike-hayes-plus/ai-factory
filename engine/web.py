"""页面（规格第 4 节）：提需求、待确认需求池、待决策问题池、进度和交付。只在本机开放。"""
import hmac
import json
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import unquote

import decisions
import job
import questions
import records
import resources
import scheduler
import store
import watchdog
from stages import requirement

PORT = store.PORT


def view(project: Path) -> dict:
    """页面要的全部内容。"""
    reqs, lines = store.every(project, "requirements"), resources.capacity()
    return {
        "project": str(project), "paused": bool(job.service().get("paused")), "lines": lines, "stopped": scheduler.overview(project), "notes": scheduler.notes(project),
        "auto": bool((store.read_json(store.state(project) / "settings.json") or {}).get("auto_recommend")),
        "pending": [{k: r.get(k) for k in ("id", "title", "text", "clear", "unclear", "grants")} | {"paths": (r.get("ticket") or {}).get("allowed_paths") or []} for r in reqs if r["state"] == "pending"],
        "scenarios": {r["id"]: (store.state(project) / "scenarios" / f"{r['id']}.md").read_text(encoding="utf-8") for r in reqs if r["state"] == "pending"},
        "questions": [{k: q.get(k) for k in ("id", "title", "detail", "options", "recommend", "basis", "source", "reason", "cost", "reversible", "costs_money", "business",
                                             "batch", "requirement", "scope")} for q in questions.waiting(project)],
        "standing": decisions.kept(project),
        "auto_answered": [{"id": q["id"], "owner": q["batch"] or q["requirement"], "title": q["title"], "choice": q["options"][q["choice"]]["label"], "reason": q["reason"]}
                          for q in store.every(project, "questions") if q.get("by") in ("auto", "checkup")][-20:],
        "progress": records.progress(project, lines), "stats": records.summary(project),
        "withdrawable": [r["id"] for r in reqs if requirement.can_withdraw(project, r)],
        "delivered": [{"id": r["id"], "title": r.get("title", "")} for r in reqs if r["state"] == "delivered"],
        "working": [{"id": j["id"], "kind": records.KINDS[j["kind"]], "target": j["target"], "doing": j.get("doing", ""), "quiet": round(time.time() - j.get("beat", time.time())),
                     "queueing": bool(j.get("waiting_since"))} for j in store.every(project, "jobs") if j["state"] == "running"],
    }


def act(project: Path, what: str, body: dict) -> None:
    if what == "requirement":
        if not str(body.get("text") or "").strip():
            raise ValueError("需求不能是空的")
        requirement.submit(project, body["text"], str(body.get("redo") or ""), bool(body.get("mistake")))
    elif what == "confirm":
        requirement.confirm(project, body["id"], body["answers"], [int(n) for n in body.get("always") or []])
    elif what == "withdraw":
        requirement.withdraw(project, body["id"])
    elif what == "restart":
        watchdog.restart(project, body["id"])
    elif what == "answer":
        q = store.load(project, "questions", body["id"])
        if not q or q["state"] != "open" or not 0 <= int(body["choice"]) < len(q["options"]):
            raise ValueError("这个问题已经答过，或选项不对")
        if body.get("always"):
            requirement.no_secret(str(body.get("note") or ""))       # 以后都照此办的会提交进仓库
        questions.answer(project, q["id"], int(body["choice"]), str(body.get("note") or ""), always=bool(body.get("always")))
    elif what == "forget":
        decisions.forget(project, str(body["text"]))
    elif what == "auto":
        store.update(store.state(project) / "settings.json", lambda s: s.update(auto_recommend=bool(body["on"])))
    elif what == "pause":
        job.service(paused=bool(body["on"]))
    else:
        raise ValueError(f"没有这个操作：{what}")


class Handler(BaseHTTPRequestHandler):
    def _send(self, code: int, body: bytes, kind: str = "application/json") -> None:
        self.send_response(code)
        self.send_header("Content-Type", f"{kind}; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def _project(self, name: str) -> Path:
        known = scheduler.projects()
        found = next((p for p in known if str(p) == name), known[0] if known and not name else None)
        if found is None:
            raise ValueError("先登记项目：factory add <项目目录>")
        return found

    def _local(self) -> bool:
        """只认本机地址访问：别的网站把自己的域名解析到 127.0.0.1（DNS 重绑定）也读不到状态。"""
        return self.headers.get("Host") in (f"127.0.0.1:{PORT}", f"localhost:{PORT}")

    def _known(self) -> bool:
        """带着口令才读得到状态、做得了操作：本机上的别的程序（开发写的测试、容器）不能替用户点确认。页面从 factory open 给的地址里拿到它。"""
        return hmac.compare_digest((self.headers.get("X-Factory-Token") or "").encode(), store.token().encode())

    def do_GET(self) -> None:
        if not self._local():
            return self._send(403, b"{}")
        try:
            if self.path == "/":
                return self._send(200, Path(__file__).with_name("page.html").read_bytes(), "text/html")
            if self.path.startswith("/api/state"):
                if not self._known():
                    return self._send(401, b"{}")
                name = self.path.partition("?project=")[2]
                data = {"projects": [str(p) for p in scheduler.projects()], **view(self._project(unquote(name)))}
                return self._send(200, json.dumps(data, ensure_ascii=False).encode())
            self._send(404, b"{}")
        except ValueError as e:
            self._send(400, json.dumps({"error": str(e)}, ensure_ascii=False).encode())

    def do_POST(self) -> None:
        # 只接受页面自己发来的请求：别的网站不能借浏览器替用户点确认
        if (not self._local() or self.headers.get("Origin") not in (None, f"http://127.0.0.1:{PORT}", f"http://localhost:{PORT}")
                or self.headers.get("Content-Type") != "application/json"):
            return self._send(403, b"{}")
        if not self._known():
            return self._send(401, b"{}")
        try:
            body = json.loads(self.rfile.read(int(self.headers.get("Content-Length") or 0)))
            with scheduler.LOCK:
                act(self._project(str(body.get("project") or "")), self.path.removeprefix("/api/"), body)
            self._send(200, b"{}")
        except (ValueError, KeyError, TypeError) as e:
            self._send(400, json.dumps({"error": str(e)}, ensure_ascii=False).encode())

    def log_message(self, *args) -> None:
        pass


def serve() -> ThreadingHTTPServer:
    server = ThreadingHTTPServer(("127.0.0.1", PORT), Handler)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    return server
