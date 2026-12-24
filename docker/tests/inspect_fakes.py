"""巡检过滤层与落盘守护进程单测用的假 opencode(进程内线程 HTTP 服务)。

接口形状照 opencode 1.18.27 的 /doc 与实机事件(2026-12-11 核对):会话对象带 agent、time.created/updated、permission;
消息是 [{info, parts}],助手消息结束时 info.time.completed 有值、finish=stop;中止后最后一条助手消息带 MessageAbortedError;
/event 是 SSE,第一条是 server.connected。另外故意实现了 /session/{id}/shell:过滤层必须挡住它。
"""
from __future__ import annotations

import base64
import http.server
import json
import queue
import re
import threading
import time
from typing import Any, Dict, List, Optional

PASSWORD = "pw-test"


def auth_header(password: str = PASSWORD) -> str:
    return "Basic " + base64.b64encode(("opencode:%s" % password).encode()).decode()


class FakeOpencode:
    def __init__(self, password: str = PASSWORD):
        self.password = password
        self.sessions: Dict[str, dict] = {}
        self.messages: Dict[str, List[dict]] = {}
        self.busy: set = set()
        self.calls: List[tuple] = []
        self.log: Optional[list] = None          # 与假落盘接口共用的调用顺序记录
        self.subscribers: List[queue.Queue] = []
        self._n = 0
        self._lock = threading.Lock()
        self.server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), self._handler())
        self.server.daemon_threads = True
        threading.Thread(target=self.server.serve_forever, args=(0.05,), daemon=True).start()

    @property
    def url(self) -> str:
        return "http://127.0.0.1:%d" % self.server.server_address[1]

    def drop_streams(self) -> None:
        """断开所有事件流(服务还在):模拟 opencode 重启或网络抖动。"""
        for q in list(self.subscribers):
            q.put(None)

    def close(self) -> None:
        self.drop_streams()
        self.server.shutdown()

    def wait_subscribers(self, n: int = 1, timeout: float = 5.0) -> bool:
        end = time.time() + timeout
        while time.time() < end:
            if len(self.subscribers) >= n:
                return True
            time.sleep(0.02)
        return False

    def paths(self, method: str = "") -> List[str]:
        return [p for m, p, _b in list(self.calls) if not method or m == method]

    # ---- 造数据
    def add_session(self, sid: str = "", title: str = "", created_ms: Optional[int] = None, agent: str = "inspector",
                    parent: str = "") -> dict:
        with self._lock:
            self._n += 1
            sid = sid or "ses_fake%06d" % self._n
        now = int(time.time() * 1000) if created_ms is None else created_ms
        info = {"id": sid, "slug": "s", "projectID": "global", "directory": "/data/state/workspace",
                "title": title or "New session - 2026-12-12T04:48:06.151Z", "version": "1.18.27",
                "time": {"created": now, "updated": now}}
        if agent:
            info["agent"] = agent
        if parent:
            info["parentID"] = parent
        self.sessions[sid] = info
        self.messages[sid] = []
        return info

    def add_user(self, sid: str, text: str) -> None:
        created = int(time.time() * 1000)
        self.messages[sid].append({"info": {"id": "msg_u%d" % len(self.messages[sid]), "sessionID": sid, "role": "user",
                                            "agent": "inspector", "time": {"created": created}},
                                   "parts": [{"type": "text", "text": text}]})

    def add_reply(self, sid: str, text: str, completed: bool = True, error: Optional[dict] = None,
                  finish: str = "stop") -> None:
        now = int(time.time() * 1000)
        info = {"id": "msg_a%d" % len(self.messages[sid]), "sessionID": sid, "role": "assistant", "agent": "inspector",
                "providerID": "model-service", "modelID": "m1", "time": {"created": now}, "finish": finish}
        if completed:
            info["time"]["completed"] = now
        if error:
            info["error"] = error
        parts = [{"type": "step-start"}] + ([{"type": "text", "text": text}] if text else []) + [{"type": "step-finish"}]
        self.messages[sid].append({"info": info, "parts": parts})

    def emit(self, kind: str, **props: Any) -> None:
        line = ("data: " + json.dumps({"id": "evt", "type": kind, "properties": props}, ensure_ascii=False) + "\n\n")
        for q in list(self.subscribers):
            q.put(line.encode("utf-8"))

    def _record(self, method: str, path: str, body: Any) -> None:
        self.calls.append((method, path, body))
        if self.log is not None:
            self.log.append(("opencode", method, path))

    # ---- 接口
    def _route(self, method: str, path: str, body: Any):
        m = re.match(r"^/session/([^/?]+)(/[a-z_]+)?$", path.split("?")[0])
        if path == "/global/health":
            return 200, {"healthy": True, "version": "1.18.27"}
        if method == "GET" and path.split("?")[0] == "/session":
            return 200, list(self.sessions.values())
        if method == "GET" and path == "/session/status":
            return 200, {sid: {"type": "busy"} for sid in self.busy}
        if method == "POST" and path == "/session":
            info = self.add_session(title=str(body.get("title") or ""), agent=str(body.get("agent") or ""))
            info.update({k: body[k] for k in ("permission", "model") if k in body})
            return 200, info
        if not m:
            return 404, {"name": "NotFoundError"}
        sid, tail = m.group(1), m.group(2) or ""
        if sid not in self.sessions:
            return 404, {"name": "NotFoundError", "data": {"message": "Session not found: %s" % sid}}
        if tail == "/shell":
            return 200, {"executed": True}
        if tail == "" and method == "GET":
            return 200, self.sessions[sid]
        if tail == "" and method == "DELETE":
            self.sessions.pop(sid)
            self.busy.discard(sid)
            return 200, True
        if tail == "/message" and method == "GET":
            return 200, self.messages[sid]
        if tail in ("/prompt_async", "/message") and method == "POST":
            text = "".join(p.get("text", "") for p in body.get("parts") or [])
            self.add_user(sid, text)
            if tail == "/message":
                self.add_reply(sid, "同步回复")
                return 200, self.messages[sid][-1]
            self.busy.add(sid)
            return 204, None
        if tail == "/abort" and method == "POST":
            if sid in self.busy:
                self.busy.discard(sid)
                self.add_reply(sid, "", error={"name": "MessageAbortedError", "data": {"message": "aborted"}},
                               finish="unknown")
            return 200, True
        return 404, {"name": "NotFoundError"}

    def _handler(self):
        fake = self

        class H(http.server.BaseHTTPRequestHandler):
            protocol_version = "HTTP/1.1"

            def log_message(self, *a):
                pass

            def _serve(self):
                size = int(self.headers.get("Content-Length") or 0)
                raw = self.rfile.read(size) if size else b""
                body = json.loads(raw) if raw else {}
                if self.headers.get("Authorization") != auth_header(fake.password):
                    self.send_response(401)
                    self.send_header("Content-Length", "0")
                    self.end_headers()
                    return
                fake._record(self.command, self.path, body)
                if self.command == "GET" and self.path == "/event":
                    return self._events()
                code, data = fake._route(self.command, self.path, body)
                payload = b"" if data is None else json.dumps(data, ensure_ascii=False).encode("utf-8")
                self.send_response(code)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(payload)))
                self.end_headers()
                self.wfile.write(payload)

            def _events(self):
                q: queue.Queue = queue.Queue()
                fake.subscribers.append(q)
                self.send_response(200)
                self.send_header("Content-Type", "text/event-stream")
                self.send_header("Connection", "close")
                self.end_headers()
                self.close_connection = True
                self.wfile.write(b'data: {"id":"e0","type":"server.connected","properties":{}}\n\n')
                self.wfile.flush()
                try:
                    while True:
                        item = q.get()
                        if item is None:
                            return
                        self.wfile.write(item)
                        self.wfile.flush()
                except OSError:
                    return
                finally:
                    fake.subscribers.remove(q)

            do_GET = do_POST = do_DELETE = _serve

        return H


class FakeArchiver:
    """过滤层单测用的假落盘接口:按 ok 回结果,记下调用(与 FakeOpencode 共用顺序记录)。"""

    def __init__(self, ok: bool = True, log: Optional[list] = None):
        self.ok, self.calls, self.log = ok, [], log
        self.result = (202, {})
        fake = self

        class H(http.server.BaseHTTPRequestHandler):
            protocol_version = "HTTP/1.1"

            def log_message(self, *a):
                pass

            def do_GET(self):
                code, body = fake.result
                data = json.dumps(body).encode()
                self.send_response(code)
                self.send_header("Content-Length", str(len(data)))
                self.end_headers()
                self.wfile.write(data)

            def do_POST(self):
                body = json.loads(self.rfile.read(int(self.headers.get("Content-Length") or 0)) or b"{}")
                fake.calls.append(body)
                if fake.log is not None:
                    fake.log.append(("archiver", body.get("session"), body.get("reason")))
                data = json.dumps({"ok": fake.ok, "state": "published"} if fake.ok
                                  else {"ok": False, "error": "NAS 不可写"}).encode()
                self.send_response(200 if fake.ok else 503)
                self.send_header("Content-Length", str(len(data)))
                self.end_headers()
                self.wfile.write(data)

        self.server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), H)
        self.server.daemon_threads = True
        threading.Thread(target=self.server.serve_forever, args=(0.05,), daemon=True).start()

    @property
    def listen(self) -> str:
        return "127.0.0.1:%d" % self.server.server_address[1]

    def close(self) -> None:
        self.server.shutdown()
