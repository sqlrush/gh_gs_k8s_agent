#!/usr/bin/env python3
"""巡检过滤层 inspectgw(v1.7.0,设计 §2.2)。现场直接调 opencode 的会话接口,这一层挡在前面、对现场透明。

为什么必须有:opencode 除了会话接口还有 /session/{id}/shell、读文件、改配置等接口;建会话时还能在请求体里带
permission 覆盖权限(1.18.27 实测:带 {"permission":"bash","pattern":"*","action":"allow"} 建出的会话照单全收)。
所以巡检 Pod 里 opencode 只听 127.0.0.1:4096,对外只有这一层(默认 0.0.0.0:4097):

  只放行   POST /session、POST /session/{id}/prompt_async、POST /session/{id}/message、GET /session/{id}/message、
           GET /session/{id}、POST /session/{id}/abort、DELETE /session/{id}、GET /event;其余一律 404
  请求体   按白名单取字段:建会话只留 title,发消息只留 messageID 与纯文本 parts;permission、system、tools、model
           以及别的字段一律剥掉(文件、子任务、指定智能体这几种 part 直接拒:文件 part 能让 opencode 读本机文件);
           agent 一律强制为 inspector
  查询参数 只留取消息的 limit、before(directory 这类参数能把会话建到别的目录,不放)
  会话     只认 inspector 的会话;事件流只发送连接、心跳、忙碌和已归档的空闲通知
  鉴权     HTTP Basic,opencode:<OPENCODE_SERVER_PASSWORD>(口令从文件或环境变量读,不进日志)
  删除     DELETE 之前先让落盘守护进程把这个会话落盘(还在跑的先中止、落兜底),落好或已落过才放行
  清理     每小时清一次 N 天前(INSPECT_SESSION_RETAIN_DAYS,默认 7)的会话,同样先落盘再删
"""
from __future__ import annotations

import dataclasses
import hmac
import http.client
import json
import os
import re
import sys
import threading
import time
import urllib.parse
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Any, Callable, Dict, Mapping, Optional, Tuple

from inspectlib import brief, ocapi

DEFAULT_LISTEN = "0.0.0.0:4097"
BODY_MAX = 1 << 20                      # 触发输入是一小段 JSON;1 MB 足够,更大的直接拒
MAX_INFLIGHT = 64                       # 同时在处理的请求(事件流也算)上限,超出回 503
UPSTREAM_TIMEOUT_S = 60.0
SYNC_PROMPT_TIMEOUT_S = 900.0           # 同步 /message 要等到出结果:时限最长 600 秒,再留看门狗与兜底的余量
ARCHIVE_TIMEOUT_S = 150.0               # 删前落盘:还在跑的要先中止、等它停下、再跑兜底
JANITOR_S = 3600.0
RETAIN_DAYS_DEFAULT = 7
STRIPPED = ("permission", "system", "tools", "model")
SID = r"(ses[A-Za-z0-9_-]{1,80})"
ROUTES = (
    ("POST", re.compile(r"^/session$"), "create"),
    ("POST", re.compile(r"^/session/%s/prompt_async$" % SID), "prompt"),
    ("POST", re.compile(r"^/session/%s/message$" % SID), "prompt-sync"),
    ("GET", re.compile(r"^/session/%s/message$" % SID), "messages"),
    ("GET", re.compile(r"^/session/%s$" % SID), "session"),
    ("POST", re.compile(r"^/session/%s/abort$" % SID), "abort"),
    ("DELETE", re.compile(r"^/session/%s$" % SID), "delete"),
    ("GET", re.compile(r"^/event$"), "event"),
)
QUERY_KEEP = {"messages": {"limit": re.compile(r"^\d{1,4}$"), "before": re.compile(r"^msg[A-Za-z0-9_-]{1,80}$")}}
_MESSAGE_ID = re.compile(r"^msg[A-Za-z0-9_-]{1,80}$")
ALWAYS_EVENTS = ("server.connected", "server.heartbeat")
UPSTREAM = {"create": "/session", "prompt": "/session/{sid}/prompt_async", "prompt-sync": "/session/{sid}/message",
            "messages": "/session/{sid}/message", "session": "/session/{sid}", "abort": "/session/{sid}/abort",
            "delete": "/session/{sid}"}


class Refused(ValueError):
    """请求体不合规:回 400,原因给调用方看。"""


@dataclasses.dataclass(frozen=True)
class Settings:
    listen: str
    upstream: str
    password: str
    archiver: str
    retain_days: float
    janitor_s: float = JANITOR_S


def settings_from(env: Mapping[str, str]) -> Settings:
    return Settings(listen=env.get("INSPECTGW_LISTEN") or DEFAULT_LISTEN,
                    upstream=env.get("INSPECT_OPENCODE_URL") or "http://127.0.0.1:%s" % (env.get("OPENCODE_PORT") or "4096"),
                    password=ocapi.read_password(dict(env)),
                    archiver="http://" + (env.get("INSPECT_ARCHIVER_LISTEN") or "127.0.0.1:4093"),
                    retain_days=float(env.get("INSPECT_SESSION_RETAIN_DAYS") or RETAIN_DAYS_DEFAULT))


# ---------------------------------------------------------------- 请求体白名单(纯函数)

def filter_create(body: Mapping[str, Any]) -> Tuple[Dict[str, Any], list]:
    """建会话:只留 title,agent 强制 inspector。→ (转发的请求体, 剥掉的字段名)。"""
    out: Dict[str, Any] = {"agent": ocapi.INSPECTOR}
    if isinstance(body.get("title"), str) and body["title"].strip():
        out["title"] = body["title"][:200]
    return out, sorted(k for k in body if k not in ("title", "agent"))


def filter_prompt(body: Mapping[str, Any]) -> Tuple[Dict[str, Any], list]:
    """发消息:只留 messageID 与纯文本 parts,agent 强制 inspector。非文本 part 直接拒。"""
    parts = body.get("parts")
    if not isinstance(parts, list) or not parts:
        raise Refused("parts 要是非空列表")
    clean = []
    for part in parts:
        if not isinstance(part, dict) or part.get("type") != "text" or not isinstance(part.get("text"), str):
            raise Refused("只接受文本:parts 里每一项都要是 {\"type\": \"text\", \"text\": \"…\"}")
        clean.append({"type": "text", "text": part["text"]})
    out: Dict[str, Any] = {"agent": ocapi.INSPECTOR, "parts": clean}
    if isinstance(body.get("messageID"), str) and _MESSAGE_ID.match(body["messageID"]):
        out["messageID"] = body["messageID"]
    return out, sorted(k for k in body if k not in ("messageID", "parts", "agent"))


def filter_query(kind: str, query: str) -> str:
    keep = QUERY_KEEP.get(kind) or {}
    pairs = [(k, v) for k, v in urllib.parse.parse_qsl(query) if k in keep and keep[k].match(v)]
    return ("?" + urllib.parse.urlencode(pairs)) if pairs else ""


def route(method: str, path: str) -> Tuple[str, str]:
    """→ (种类, 会话 ID);不在白名单里返回 ("", "")。"""
    for want, pattern, kind in ROUTES:
        m = pattern.match(path)
        if m and want == method:
            return kind, (m.group(1) if m.groups() else "")
    return "", ""


def auth_ok(header: str, password: str) -> bool:
    want = ocapi.basic_auth(password).encode("utf-8")
    return bool(password) and hmac.compare_digest((header or "").encode("utf-8"), want)


# ---------------------------------------------------------------- 网关

class Gateway:
    def __init__(self, s: Settings, log: Callable[[str], None] = print, clock: Callable[[], float] = time.time):
        self.s, self.log, self.clock = s, log, clock
        self.client = ocapi.Client(s.upstream, s.password, timeout=UPSTREAM_TIMEOUT_S)
        self.archiver = ocapi.Client(s.archiver, timeout=ARCHIVE_TIMEOUT_S)
        self._agents: Dict[str, bool] = {}
        self._guard = threading.Lock()
        self._submitted = set()
        self.inflight = threading.BoundedSemaphore(MAX_INFLIGHT)

    def remember(self, sid: str, inspector: bool) -> None:
        with self._guard:
            self._agents[sid] = inspector

    def is_inspector(self, sid: str) -> Optional[bool]:
        """会话是不是 inspector 的;不存在返回 None。agent 由本层强制,建好就不会变,结果缓存。"""
        with self._guard:
            if sid in self._agents:
                return self._agents[sid]
        session = self.client.session(sid)
        if session is None:
            return None
        verdict = ocapi.is_inspection(session)
        self.remember(sid, verdict)
        return verdict

    def forget(self, sid: str) -> None:
        with self._guard:
            self._agents.pop(sid, None)
            self._submitted.discard(sid)

    def submit_once(self, sid: str, payload: dict) -> int:
        # 每次巡检一个会话。并发重试只等结果，重启后还要核对上游已有的触发记录。
        with self._guard:
            if sid in self._submitted:
                return 204
            self._submitted.add(sid)
        try:
            if self.client.messages(sid):
                return 204
            code, _ = self.client.request("POST", UPSTREAM["prompt"].format(sid=sid), payload)
        except ocapi.OpencodeError:
            self.forget(sid)
            raise
        if code // 100 != 2:
            self.forget(sid)
            return code
        return 204

    def result(self, sid: str) -> Tuple[int, dict]:
        try:
            code, data = self.archiver.request("GET", "/result/" + sid, timeout=5)
            if code == 202:
                return 202, {}
            if code == 200:
                text = data["text"]
                if not isinstance(text, str):
                    return 503, {}
                brief.checked(text)
                stamp = {k: int(data[k]) for k in ("created", "completed")}
                mid = "msg_" + sid[3:].lstrip("_")
                return 200, {"info": {"id": mid, "sessionID": sid, "role": "assistant", "agent": ocapi.INSPECTOR,
                                      "time": stamp, "finish": "stop"},
                             "parts": [{"type": "text", "id": "prt_" + mid[4:], "messageID": mid,
                                        "sessionID": sid, "text": text}]}
        except (ocapi.OpencodeError, ValueError, TypeError, KeyError, OverflowError):
            pass
        return 503, {}

    def archive_first(self, sid: str, reason: str) -> Tuple[bool, str]:
        """删会话前让落盘守护进程落盘 → (可以删, 原因)。"""
        try:
            status, data = self.archiver.request("POST", "/archive", {"session": sid, "reason": reason})
        except ocapi.OpencodeError as exc:
            return False, "落盘守护进程不可达:%s" % exc
        if status == 200 and isinstance(data, dict) and data.get("ok"):
            return True, str(data.get("state") or "")
        return False, str((data or {}).get("error") if isinstance(data, dict) else data)[:200]

    def janitor_once(self) -> int:
        """清理 N 天前的会话:先落盘,落好才删。返回删掉的个数。"""
        cutoff = (self.clock() - self.s.retain_days * 86400) * 1000
        removed = 0
        for session in self.client.sessions():
            sid = str(session.get("id") or "")
            updated = (session.get("time") or {}).get("updated") or (session.get("time") or {}).get("created") or 0
            if not ocapi.is_inspection(session) or updated >= cutoff:
                continue
            ok, why = self.archive_first(sid, "janitor")
            if not ok:
                self.log("清理跳过 %s:%s" % (sid, why))
                continue
            if self.client.delete(sid):
                self.forget(sid)
                removed += 1
        if removed:
            self.log("清理:删掉 %d 个 %g 天前的会话(都已落盘)" % (removed, self.s.retain_days))
        return removed

    def janitor(self, stop: threading.Event) -> None:
        while not stop.wait(self.s.janitor_s):
            try:
                self.janitor_once()
            except ocapi.OpencodeError as exc:
                self.log("清理出错(下一轮再试):%s" % exc)

    def wants_event(self, event: Mapping[str, Any]) -> bool:
        kind = event.get("type")
        if kind in ALWAYS_EVENTS:
            return True
        if kind == "session.created":
            info = (event.get("properties") or {}).get("info") or {}
            self.remember(str(info.get("id") or ""), ocapi.is_inspection(info))
        sid = ocapi.event_session(dict(event))
        try:
            return bool(sid) and bool(self.is_inspector(sid))
        except ocapi.OpencodeError:
            return False


def make_handler(gw: Gateway):
    class H(BaseHTTPRequestHandler):
        protocol_version = "HTTP/1.1"

        def log_message(self, *a):           # 访问日志由 _done 写一行,不带口令与正文
            pass

        def _reply(self, code: int, data: bytes, ctype: str = "application/json; charset=utf-8") -> None:
            self.send_response(code)
            self.send_header("Content-Type", ctype)
            self.send_header("Content-Length", str(len(data)))
            self.send_header("Cache-Control", "no-store")
            if code == 503:
                self.send_header("Retry-After", "5")
            if code == 401:
                self.send_header("WWW-Authenticate", 'Basic realm="inspect"')
            self.end_headers()
            self.wfile.write(data)

        def _error(self, code: int, message: str) -> None:
            self._reply(code, json.dumps({"error": message}, ensure_ascii=False).encode("utf-8"))

        def _done(self, kind: str, sid: str, code: int, start: float, note: str = "") -> None:
            gw.log("%s %s %s → %d %dms%s" % (self.command, kind or "-", sid or "", code,
                                              int((time.time() - start) * 1000), " " + note if note else ""))

        def _read_raw(self) -> bool:
            """先把请求体整个读掉(不论用不用得上),连接才能复用;超过上限就回 413 并断开。"""
            try:
                size = int(self.headers.get("Content-Length") or 0)
            except ValueError:
                size = -1
            if size < 0 or size > BODY_MAX:
                self.close_connection = True
                self._error(413, "请求体超过 %d 字节" % BODY_MAX)
                return False
            self._raw = self.rfile.read(size) if size else b""
            return True

        def _body(self) -> Dict[str, Any]:
            try:
                body = json.loads(self._raw or b"{}")
            except ValueError as exc:
                raise Refused("请求体要是 JSON") from exc
            if not isinstance(body, dict):
                raise Refused("请求体要是 JSON 对象")
            return body

        def handle_one(self) -> None:
            start = time.time()
            path, _, query = self.path.partition("?")
            if not self._read_raw():
                return self._done("too-large", "", 413, start)
            if not auth_ok(self.headers.get("Authorization") or "", gw.s.password):
                self._error(401, "需要 HTTP Basic 鉴权(opencode:<口令>)")
                return self._done("auth", "", 401, start)
            kind, sid = route(self.command, path)
            if not kind:
                self._error(404, "not found")
                return self._done("refused", "", 404, start, path[:80].encode("unicode_escape").decode("ascii"))
            if sid and not gw.is_inspector(sid):
                self._error(404, "会话不存在")
                return self._done(kind, sid, 404, start)
            code, note = self.dispatch(kind, sid, query)
            self._done(kind, sid, code, start, note)

        def dispatch(self, kind: str, sid: str, query: str) -> Tuple[int, str]:
            if kind == "event":
                return self.stream_events(), ""
            payload, note = None, ""
            if kind in ("create", "prompt", "prompt-sync"):
                payload, stripped = (filter_create if kind == "create" else filter_prompt)(self._body())
                note = "剥掉 %s" % "、".join(stripped) if stripped else ""
            if kind in ("prompt", "prompt-sync"):
                code = gw.submit_once(sid, payload)
                if code != 204:
                    self._error(code, "巡检请求未受理")
                    return code, note
                if kind == "prompt":
                    self._reply(204, b"")
                    return 204, note
            if kind in ("messages", "prompt-sync"):
                return self.reply_result(sid, kind == "prompt-sync", query), note
            if kind == "delete":
                ok, why = gw.archive_first(sid, "delete")
                if not ok:
                    self._error(503, "归档尚未完成，请稍后重试删除")
                    return 503, why
                note = "落盘:%s" % why
            upstream = UPSTREAM[kind].format(sid=sid) + filter_query(kind, query)
            code, data = gw.client.request(self.command, upstream, payload)
            if code // 100 != 2:
                self._error(code, "巡检请求未完成")
                return code, note
            if kind in ("create", "session"):
                if not isinstance(data, dict) or not re.fullmatch(SID, str(data.get("id", ""))):
                    self._error(502, "会话信息不可用")
                    return 502, note
                gw.remember(data["id"], True)
                stamp = data.get("time") or {}
                data = {"id": data["id"], "agent": ocapi.INSPECTOR,
                        "time": {k: stamp[k] for k in ("created", "updated") if type(stamp.get(k)) is int}}
            else:
                if kind == "delete":
                    gw.forget(sid)
                data = data is True
            self._reply(code, b"" if code == 204 else json.dumps(data).encode())
            return code, note

        def reply_result(self, sid: str, sync: bool, query: str) -> int:
            deadline = time.monotonic() + SYNC_PROMPT_TIMEOUT_S
            code, msg = gw.result(sid)
            while sync and code == 202 and time.monotonic() < deadline:
                time.sleep(1)
                code, msg = gw.result(sid)
            if code == 503 or (sync and code != 200):
                self._error(503, "归档尚不可用，请稍后使用原会话 GET 消息")
                return 503
            page = urllib.parse.parse_qs(filter_query("messages", query).lstrip("?"))
            visible = code == 200 and "before" not in page and int(page.get("limit", ["1"])[0]) > 0
            data = msg if sync else ([msg] if visible else [])
            self._reply(200, json.dumps(data, ensure_ascii=False).encode("utf-8"))
            return 200

        def stream_events(self) -> int:
            conn = http.client.HTTPConnection(gw.client.host, gw.client.port, timeout=ocapi.EVENT_READ_TIMEOUT_S)
            try:
                conn.request("GET", "/event", headers={"Authorization": ocapi.basic_auth(gw.s.password),
                                                       "Accept": "text/event-stream"})
                resp = conn.getresponse()
                if resp.status != 200:
                    self._error(502, "事件流不可用")
                    return 502
                self.send_response(200)
                for k, v in (("Content-Type", "text/event-stream"), ("Cache-Control", "no-cache"), ("Connection", "close")):
                    self.send_header(k, v)
                self.end_headers()
                self.close_connection = True
                relay_events(resp, self.wfile, gw)
            except (OSError, http.client.HTTPException):
                pass                          # 调用方断开或上游断开:各自重连即可,不算错误
            finally:
                conn.close()
            return 200

        def _guarded(self) -> None:
            if not gw.inflight.acquire(blocking=False):
                self._error(503, "请求过多,稍后再试")
                return
            try:
                self.handle_one()
            except Refused as exc:
                self._error(400, str(exc))
            except ocapi.OpencodeError as exc:
                self._error(502, "巡检服务暂不可用")
                gw.log("上游出错:%s" % exc)
            finally:
                gw.inflight.release()

        do_GET = do_POST = do_DELETE = do_PUT = do_PATCH = do_HEAD = do_OPTIONS = _guarded

    return H


def relay_events(upstream, out, gw: Gateway) -> None:
    """从白名单字段重新构造事件，原始 SSE 帧永远不对外。心跳时复查待归档会话。"""
    pending = set()

    def emit(kind, **props):
        wire = json.dumps({"type": kind, "properties": props}, separators=(",", ":"))
        out.write(("data: " + wire + "\n\n").encode())
        out.flush()

    for event in ocapi.iter_sse(upstream):
        kind = event["type"]
        sid = ocapi.event_session(event)
        if kind in ALWAYS_EVENTS:
            emit(kind)
        elif kind == "session.deleted":
            pending.discard(sid)
            continue
        elif kind in ("session.status", "session.idle") and re.fullmatch(SID, sid) and gw.wants_event(event):
            status = (event.get("properties") or {}).get("status")
            phase = status.get("type") if isinstance(status, dict) else None
            if kind == "session.idle" or phase == "idle":
                pending.add(sid)
            elif phase == "busy":
                pending.discard(sid)
                emit("session.status", sessionID=sid, status={"type": "busy"})
        else:
            continue
        for waiting in list(pending):
            if gw.result(waiting)[0] == 200:
                pending.remove(waiting)
                emit("session.idle", sessionID=waiting)


def main(env: Mapping[str, str] = os.environ) -> int:
    try:
        s = settings_from(env)
    except (ocapi.OpencodeError, ValueError) as exc:
        print("过滤层不启动:%s" % exc, file=sys.stderr)
        return 2
    if not s.password:
        print("过滤层不启动:没有 OPENCODE_SERVER_PASSWORD(或 OPENCODE_SERVER_PASSWORD_FILE),不能不鉴权地对外", file=sys.stderr)
        return 2
    gw = Gateway(s, log=lambda m: print("inspectgw: " + m, flush=True))
    host, _, port = s.listen.rpartition(":")
    srv = ThreadingHTTPServer((host or "0.0.0.0", int(port)), make_handler(gw))
    srv.daemon_threads = True
    threading.Thread(target=gw.janitor, args=(threading.Event(),), daemon=True).start()
    gw.log("监听 %s → %s;删前落盘 %s;会话保留 %g 天" % (s.listen, s.upstream, s.archiver, s.retain_days))
    srv.serve_forever()
    return 0


if __name__ == "__main__":
    sys.exit(main())
