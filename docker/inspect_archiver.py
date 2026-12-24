#!/usr/bin/env python3
"""巡检落盘守护进程 inspect-archiver(v1.7.0,设计 §2.4)。巡检 Pod 里由 entrypoint 经 `podctl serve-inspect-archiver` 拉起。

写文件不交给模型:订阅本机 opencode 的事件流,巡检会话结束时取最后一条回复,连同触发输入、证据台账写进
/nas/inspect/<日期>/<巡检_…>/(report.md 分界线后两行与接口返回逐字相同)。具体取舍见 inspectlib/assemble.py 与 publish.py。

  · 结束判定:收到 session.idle 后等几秒(收尾插件可能让智能体再写一轮),确认仍空闲、最后一条助手消息带 time.completed;
  · 看门狗:会话创建后超过 deadline_s + 30 秒(deadline_s 取触发输入,默认 300、最长 600)还没结束,就中止它、落兜底;
  · 补账:启动时与每 30 秒扫一遍「已结束但还没落盘」的巡检会话,逐个补写(事件流断过也不漏);
  · 删前落盘:过滤层在调用方 DELETE 会话前调本机接口 POST /archive,这里NAS 发布完成才回 ok;
  · 每次触发有且只有一个文件夹:被拒、繁忙、失败也落;已落过的会话(本地记号或 NAS 上已有)不再写;
  · 写 NAS 失败重试 3 次,还不行先进本地待补发区,每 30 秒补发;GET /health 报积压数;
  · 停机(SIGTERM):还在跑的巡检先中止并落兜底,再退出。

本机接口只听 127.0.0.1(默认 4093),不经过滤层、不对外。
"""
from __future__ import annotations

import dataclasses
import datetime
import json
import os
import pathlib
import re
import signal
import sys
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Any, Callable, Dict, Mapping, Optional, Tuple

IMAGE_SKILLS = "/opt/agent/config/opencode/skills"
# common/ 在镜像里装在技能目录下(优先用镜像里归 root 的那份);开发机上在仓库 agent/ 下
for _p in (IMAGE_SKILLS, os.environ.get("GSDB_SKILLS_DIR", ""), str(pathlib.Path(__file__).resolve().parents[1] / "agent")):
    if _p and (pathlib.Path(_p) / "common" / "inspect" / "naming.py").is_file():
        sys.path.insert(0, _p)
        break

from inspectlib import assemble, brief, nudge, ocapi, publish  # noqa: E402

GRACE_S = 30                 # 看门狗:deadline_s 之后再宽限 30 秒
SETTLE_S = 5.0               # session.idle 之后等几秒再判结束
TICK_S = 5.0
SWEEP_S = 30.0
ABORT_WAIT_S = 15.0
DRAIN_S = 40.0               # 停机时给在跑的巡检落兜底的总时长(K8s terminationGracePeriodSeconds 要比它长)
EVENT_BACKOFF_MAX_S = 30.0
DEFAULT_LISTEN = "127.0.0.1:4093"
SESSION_ID = re.compile(r"^ses[A-Za-z0-9_-]{1,80}$")
REASONS = {"idle": "会话结束", "sweep": "补账", "watchdog": "超过时限仍未结束,已中止",
           "delete": "调用方删除会话时巡检尚未结束,已中止", "janitor": "定期清理到期会话时巡检尚未结束,已中止",
           "shutdown": "巡检 Pod 停机时巡检尚未结束,已中止",
           "unfinished": "智能体停在半路(没有提交判断、没有收尾),续跑后仍未收尾"}


@dataclasses.dataclass(frozen=True)
class Settings:
    opencode_url: str
    password: str
    nas: pathlib.Path
    work: pathlib.Path
    pending: pathlib.Path
    state: pathlib.Path
    skills_dir: str
    image: str
    model: str = ""
    listen: str = DEFAULT_LISTEN
    settle_s: float = SETTLE_S
    gsdb_home: pathlib.Path = pathlib.Path("/var/lib/gsdb/gdaa")    # 兜底命令读登录句柄与中间件配置


def settings_from(env: Mapping[str, str]) -> Settings:
    home = pathlib.Path(env.get("INSPECT_HOME") or "/var/lib/gsdb")
    skills = IMAGE_SKILLS if pathlib.Path(IMAGE_SKILLS).is_dir() else (env.get("GSDB_SKILLS_DIR") or IMAGE_SKILLS)
    return Settings(
        opencode_url=env.get("INSPECT_OPENCODE_URL") or "http://127.0.0.1:%s" % (env.get("OPENCODE_PORT") or "4096"),
        password=ocapi.read_password(dict(env)),
        nas=pathlib.Path(env.get("INSPECT_NAS") or "/nas/inspect"),
        work=pathlib.Path(env.get("INSPECT_WORK") or home / "inspect"),
        pending=pathlib.Path(env.get("INSPECT_PENDING") or home / "archiver" / "pending"),
        state=pathlib.Path(env.get("INSPECT_ARCHIVER_STATE") or home / "archiver" / "done"),
        skills_dir=skills, image=env.get("INSPECT_IMAGE") or "gaussdb-agent-inspect",
        model=env.get("MODEL_ID") or "", listen=env.get("INSPECT_ARCHIVER_LISTEN") or DEFAULT_LISTEN,
        settle_s=float(env.get("INSPECT_ARCHIVE_SETTLE_S") or SETTLE_S),
        gsdb_home=pathlib.Path(env.get("GSDB_HOME") or home / "gdaa"))


class Archiver:
    def __init__(self, settings: Settings, client: ocapi.Client, log: Callable[[str], None] = print,
                 clock: Callable[[], float] = time.time, sleep: Callable[[float], None] = time.sleep,
                 env: Optional[Mapping[str, str]] = None):
        self.s, self.client, self.log, self.clock, self.sleep = settings, client, log, clock, sleep
        own = {k: v for k, v in (env if env is not None else os.environ).items()
               if k not in ("OPENCODE_SERVER_PASSWORD", "OPENCODE_SERVER_PASSWORD_FILE")}
        # 兜底命令(inspect.py fallback)要读台账与登录句柄:工作目录与 GSDB_HOME 一定给到,环境里没有就按设置补上
        need = {"INSPECT_WORK": str(settings.work), "GSDB_HOME": str(settings.gsdb_home)}
        self.env = dict(own, **{k: v for k, v in need.items() if not own.get(k)})
        self._guard = threading.Lock()
        self._locks: Dict[str, threading.Lock] = {}
        self._tracked: Dict[str, int] = {}          # 会话 ID → 创建时刻(毫秒);落盘后移除
        self._deadline: Dict[str, int] = {}
        self._settling: set = set()
        self.events_connected = False
        self.sweep_now = True                       # 启动先补账
        self.archived = 0
        self.last_error = ""

    # ---- 已落盘记号:本地一个会话一个文件,内容是文件夹;NAS 上已有同名文件夹同样算已落盘
    def _marker(self, sid: str) -> pathlib.Path:
        return self.s.state / sid

    def done(self, sid: str) -> Optional[str]:
        try:
            return self._marker(sid).read_text(encoding="utf-8").strip() or "?"
        except OSError:
            return None

    def result(self, sid: str) -> Tuple[int, dict]:
        """只读。轮询不强制收尾，pending 记号绝不代表 NAS 已发布。"""
        if not SESSION_ID.fullmatch(sid):
            return 404, {}
        folder = self.done(sid)
        if not folder:
            return 202, {}
        try:
            if not re.fullmatch(r"\d{4}-\d\d-\d\d/巡检_[^/]+", folder):
                raise ValueError("目录异常")
            root = self.s.nas / folder
            report = json.loads((root / "report.json").read_bytes())
            created, completed = [int(round(datetime.datetime.fromisoformat(
                report[k]).timestamp() * 1000)) for k in ("started_at", "finished_at")]
            if (report["session_id"] != sid or report["folder"] != folder
                    or not assemble.own_folder(folder, created, sid)):
                raise ValueError("归属不匹配")
            raw = (root / "report.md").read_bytes()
            if report["files"]["report.md"] != assemble.naming.file_digest(raw):
                raise ValueError("报告摘要不匹配")
            detail, text = raw.decode("utf-8").split("\n" + brief.RULE + "\n")
            status = brief.checked(text, folder)
            if not detail.strip() or any(status[k] != report[k] for k in
                                         ("status", "top_severity", "alert_verdict", "fallback", "unchecked")):
                raise ValueError("状态不匹配")
            return 200, {"text": text, "created": created, "completed": completed}
        except (OSError, ValueError, KeyError, TypeError, OverflowError):
            return 503, {"error": "归档尚不可用"}

    def _mark(self, sid: str, folder: str) -> None:
        self.s.state.mkdir(parents=True, exist_ok=True)
        tmp = self._marker(sid).with_suffix(".tmp")
        tmp.write_text(folder + "\n", encoding="utf-8")
        os.replace(tmp, self._marker(sid))
        with self._guard:
            self._tracked.pop(sid, None)
            self._deadline.pop(sid, None)

    def _lock(self, sid: str) -> threading.Lock:
        with self._guard:
            return self._locks.setdefault(sid, threading.Lock())

    def track(self, session: Mapping[str, Any]) -> None:
        sid = str(session.get("id") or "")
        if ocapi.is_inspection(dict(session)) and SESSION_ID.match(sid) and self.done(sid) is None:
            with self._guard:
                self._tracked.setdefault(sid, int((session.get("time") or {}).get("created") or 0))

    # ---- 落盘
    def archive(self, sid: str, reason: str, force: bool = False) -> Dict[str, Any]:
        """落一个会话 → {"ok", "state", "folder"?}。force:还在跑就先中止再落兜底(删会话、看门狗、停机)。"""
        if not SESSION_ID.match(sid or ""):
            return {"ok": False, "error": "会话 ID 不合法"}
        with self._lock(sid):
            try:
                return self._archive_locked(sid, reason, force)
            except (ocapi.OpencodeError, OSError, ValueError) as exc:
                self.last_error = "%s:%s" % (sid, exc)
                self.log("落盘失败:%s(%s):%s" % (sid, REASONS.get(reason, reason), exc))
                return {"ok": False, "error": str(exc)}

    def _archive_locked(self, sid: str, reason: str, force: bool) -> Dict[str, Any]:
        folder = self.done(sid)
        if folder:
            return {"ok": True, "state": "already", "folder": folder}
        session = self.client.session(sid)
        if session is None:
            return {"ok": True, "state": "absent"}
        if not ocapi.is_inspection(session):
            return {"ok": True, "state": "skipped"}
        messages = self.client.messages(sid) or []
        reply = assemble.reply_of(messages, sid in self.client.busy())
        if reply.state == assemble.EMPTY or (reply.state == assemble.RUNNING and not force):
            return {"ok": True, "state": reply.state}
        why = REASONS.get(reason, reason)
        if reply.state == assemble.RUNNING:
            messages, reply = self._abort_and_wait(sid)
        elif reply.state == assemble.ERROR:
            why = "会话出错结束,没有可用的正文"
        elif not self._finished(sid, reply):
            # 停在半路(空闲、却没有收尾):先续跑,续跑用完或来不及再走一轮就立刻落兜底,不等看门狗
            if not force and self._nudge(session, messages, sid):
                return {"ok": True, "state": "continued"}
            return self._write(session, messages, reply, REASONS["unfinished"], fallback=True)
        return self._write(session, messages, reply, why)

    def _finished(self, sid: str, reply: assemble.Reply) -> bool:
        """收过尾:工作目录里有 status.json(finish、被拒 / 繁忙 / 失败收口都会写),或正文末行带状态注释。"""
        if (assemble.workdir_of(str(self.s.work), sid) / assemble.STATUS_FILE).is_file():
            return True
        return assemble.naming.split_status_comment(reply.text or "")[1] is not None

    def _nudge(self, session: Mapping[str, Any], messages: list, sid: str) -> bool:
        """续跑一轮(nudge.py):次数没用完、剩余时间够再走一轮时,发一条附提交块的续跑消息。发出去返回 True。"""
        if nudge.count(messages) >= nudge.MAX_NUDGES:
            return False
        created = int((session.get("time") or {}).get("created") or 0)
        limit = self._deadline_of(sid) or assemble.DEADLINE_DEFAULT_S
        left_s = (created + limit * 1000 - int(self.clock() * 1000)) / 1000.0
        if left_s < nudge.MIN_LEFT_S:
            return False
        block = nudge.submit_block(self.s.skills_dir, assemble.workdir_of(str(self.s.work), sid), self.env)
        try:
            sent = self.client.prompt(sid, nudge.body(block, nudge.model_of(messages)))
        except ocapi.OpencodeError as exc:
            self.log("续跑没发出去:%s:%s" % (sid, exc))
            return False
        if sent:
            self.log("续跑:%s 停在半路(第 %d 次,剩 %.0f 秒),已发续跑消息%s"
                     % (sid, nudge.count(messages) + 1, left_s, "并附提交块" if block else ""))
        return sent

    def _abort_and_wait(self, sid: str) -> Tuple[list, assemble.Reply]:
        self.client.abort(sid)
        end = self.clock() + ABORT_WAIT_S
        while True:
            messages = self.client.messages(sid) or []
            reply = assemble.reply_of(messages, sid in self.client.busy())
            if reply.state == assemble.DONE:
                return messages, reply               # 中止前一刻正好答完:照常落正文
            if reply.state != assemble.RUNNING or self.clock() >= end:
                return messages, assemble.Reply(assemble.ERROR, reply.text, reply.finished_ms, reply.model)
            self.sleep(1.0)

    def _write(self, session: dict, messages: list, reply: assemble.Reply, why: str,
               fallback: bool = False) -> Dict[str, Any]:
        sid, now_ms = str(session["id"]), int(self.clock() * 1000)
        workdir = assemble.workdir_of(str(self.s.work), sid)
        body, how = reply.text, "正文"
        if reply.state != assemble.DONE or fallback:
            body, how = assemble.fallback_body(session=session, messages=messages, workdir=workdir, reason=why,
                                               skills_dir=self.s.skills_dir, now_ms=now_ms, env=self.env)
            fallback = True
        archive = assemble.compose(session=session, messages=messages, body=body, workdir=workdir,
                                   finished_ms=reply.finished_ms if not fallback else now_ms, image=self.s.image,
                                   model=reply.model or self.s.model, fallback=fallback)
        where = self._store(archive)
        self._mark(sid, archive.folder)
        self.archived += 1
        self.log("已落盘:%s → %s(%s;%s;%s)" % (sid, archive.folder, where, how, archive.report["status"]))
        return {"ok": True, "state": where, "folder": archive.folder, "fallback": archive.report["fallback"]}

    def _store(self, archive: assemble.Archive) -> str:
        if publish.exists(self.s.nas, archive.folder):
            return publish.EXISTS
        writer = publish.archive_writer(archive)
        try:
            return publish.publish_with_retry(self.s.nas, archive.folder, writer, sleep=self.sleep)
        except OSError as exc:
            state = publish.publish(self.s.pending, archive.folder, writer)
            self.last_error = "写 NAS 失败:%s" % exc
            self.log("写 NAS 失败 %d 次(%s):%s 先放进本地待补发区,积压 %d 份"
                     % (publish.RETRIES, exc, archive.folder, publish.count_pending(self.s.pending)))
            return "pending" if state == publish.PUBLISHED else "pending-exists"

    # ---- 事件、补账、看门狗、补发
    def on_event(self, event: Mapping[str, Any]) -> None:
        kind, sid = event.get("type"), ocapi.event_session(dict(event))
        props = event.get("properties") if isinstance(event.get("properties"), dict) else {}
        if kind == "server.connected":
            self.sweep_now = True                   # 断线重连:期间的事件可能漏了,补一遍账
        elif kind == "session.created":
            self.track(props.get("info") or {})
        elif kind == "session.deleted":
            with self._guard:
                self._tracked.pop(sid, None)
        elif kind == "session.idle" or (kind == "session.status" and (props.get("status") or {}).get("type") == "idle"):
            self._schedule_settle(sid)

    def _schedule_settle(self, sid: str) -> None:
        with self._guard:
            if sid not in self._tracked or sid in self._settling:
                return
            self._settling.add(sid)
        timer = threading.Timer(self.s.settle_s, self._settled, args=(sid,))
        timer.daemon = True
        timer.start()

    def _settled(self, sid: str) -> None:
        with self._guard:
            self._settling.discard(sid)
        self.archive(sid, "idle")

    def sweep(self) -> None:
        """补账:已结束还没落盘的逐个补写;顺带把没跟踪到的巡检会话纳入看门狗。"""
        self.sweep_now = False
        sessions = self.client.sessions()
        busy = self.client.busy()
        alive = {str(s.get("id")) for s in sessions}
        with self._guard:
            for sid in [k for k in self._tracked if k not in alive]:
                self._tracked.pop(sid, None)
        for session in sessions:
            self.track(session)
            sid = str(session.get("id") or "")
            if sid in self._tracked and sid not in busy:
                self.archive(sid, "sweep")

    def _deadline_of(self, sid: str) -> Optional[int]:
        if sid not in self._deadline:
            messages = self.client.messages(sid) or []
            text = assemble.first_user_text(messages)
            if not text:
                return None                          # 还没收到触发输入:不计时
            _raw, trigger = assemble.trigger_of(text, assemble.workdir_of(str(self.s.work), sid))
            self._deadline[sid] = assemble.deadline_s(trigger)
        return self._deadline[sid]

    def watchdog(self) -> None:
        now_ms = int(self.clock() * 1000)
        with self._guard:
            tracked = dict(self._tracked)
        for sid, created in tracked.items():
            if now_ms < created + GRACE_S * 1000:
                continue                             # 时限再短也还没到:省一次取消息
            limit = self._deadline_of(sid)
            if limit is not None and now_ms > created + (limit + GRACE_S) * 1000:
                self.log("看门狗:%s 超过 deadline_s=%d + %d 秒仍未结束,中止并落兜底" % (sid, limit, GRACE_S))
                self.archive(sid, "watchdog", force=True)

    def flush(self) -> None:
        publish.flush_pending(self.s.pending, self.s.nas, self.log)

    def drain(self, budget_s: float = DRAIN_S) -> None:
        end = self.clock() + budget_s
        with self._guard:
            tracked = list(self._tracked)
        for sid in tracked:
            if self.clock() >= end:
                self.log("停机:时间用完,还有会话没落盘:%s" % sid)
                continue
            self.archive(sid, "shutdown", force=True)

    def health(self) -> Tuple[int, Dict[str, Any]]:
        oc = self.client.health()
        body = {"ok": oc, "opencode": oc, "events": self.events_connected,
                "pending": publish.count_pending(self.s.pending), "tracked": len(self._tracked),
                "archived": self.archived, "last_error": self.last_error}
        return (200 if oc else 503), body


# ---------------------------------------------------------------- 线程与本机接口

def event_loop(arc: Archiver, stop: threading.Event) -> None:
    backoff = 1.0
    while not stop.is_set():
        try:
            for event in arc.client.events():
                if not arc.events_connected:
                    arc.log("事件流:已连上本机 opencode")
                arc.events_connected, backoff = True, 1.0
                arc.on_event(event)
                if stop.is_set():
                    return
        except ocapi.OpencodeError as exc:
            if arc.events_connected:
                arc.log("事件流断开(%s),%d 秒后重连" % (exc, backoff))
            arc.events_connected = False
        stop.wait(backoff)
        backoff = min(backoff * 2, EVENT_BACKOFF_MAX_S)


def ticker(arc: Archiver, stop: threading.Event) -> None:
    last_sweep = last_flush = 0.0
    while not stop.wait(TICK_S if last_sweep else 0.5):
        now = arc.clock()
        for due, job in ((True, arc.watchdog), (arc.sweep_now or now - last_sweep >= SWEEP_S, arc.sweep),
                         (now - last_flush >= SWEEP_S, arc.flush)):
            if not due:
                continue
            try:
                job()
            except (ocapi.OpencodeError, OSError) as exc:
                arc.last_error = str(exc)
                arc.log("定时任务 %s 出错(下一轮再试):%s" % (job.__name__, exc))
            if job == arc.sweep:
                last_sweep = now
            elif job == arc.flush:
                last_flush = now


def make_server(arc: Archiver, host: str, port: int) -> ThreadingHTTPServer:
    class H(BaseHTTPRequestHandler):
        protocol_version = "HTTP/1.1"

        def log_message(self, *a):
            pass

        def _send(self, code: int, obj: Dict[str, Any]) -> None:
            data = json.dumps(obj, ensure_ascii=False).encode("utf-8")
            self.send_response(code)
            self.send_header("Content-Type", "application/json; charset=utf-8")
            self.send_header("Content-Length", str(len(data)))
            self.end_headers()
            self.wfile.write(data)

        def do_GET(self):
            path = self.path.split("?")[0]
            if path.startswith("/result/"):
                return self._send(*arc.result(path[len("/result/"):]))
            if path != "/health":
                return self._send(404, {"error": "not found"})
            self._send(*arc.health())

        def do_POST(self):
            if self.path.split("?")[0] != "/archive":
                return self._send(404, {"error": "not found"})
            try:
                req = json.loads(self.rfile.read(min(int(self.headers.get("Content-Length") or 0), 4096)) or b"{}")
            except ValueError:
                return self._send(400, {"ok": False, "error": "请求体要是 JSON"})
            reason = req.get("reason") if req.get("reason") in ("delete", "janitor") else "delete"
            sid = str(req.get("session") or "")
            res = arc.archive(sid, reason, force=True)
            if res.get("folder") and arc.result(sid)[0] != 200:
                return self._send(503, {"ok": False, "error": "NAS 归档尚不可用"})
            self._send(200 if res.get("ok") else 503, res)

    srv = ThreadingHTTPServer((host, port), H)
    srv.daemon_threads = True
    return srv


def main(env: Mapping[str, str] = os.environ) -> int:
    try:
        s = settings_from(env)
    except (ocapi.OpencodeError, ValueError) as exc:
        print("落盘守护进程不启动:%s" % exc, file=sys.stderr)
        return 2
    log = lambda m: print("inspect-archiver: " + m, flush=True)       # noqa: E731
    for d in (s.pending, s.state, s.work):
        d.mkdir(parents=True, exist_ok=True)
    arc = Archiver(s, ocapi.Client(s.opencode_url, s.password), log=log, env=env)
    host, _, port = s.listen.rpartition(":")
    srv = make_server(arc, host or "127.0.0.1", int(port))
    stop = threading.Event()
    signal.signal(signal.SIGTERM, lambda *_: stop.set())
    signal.signal(signal.SIGINT, lambda *_: stop.set())
    for target in (lambda: event_loop(arc, stop), lambda: ticker(arc, stop), srv.serve_forever):
        threading.Thread(target=target, daemon=True).start()
    log("NAS %s,工作目录 %s,本地待补发区 %s(积压 %d),本机接口 %s"
        % (s.nas, s.work, s.pending, publish.count_pending(s.pending), s.listen))
    while not stop.wait(1.0):
        pass
    log("收到停机信号:还在跑的巡检先中止并落兜底")
    arc.drain()
    srv.shutdown()
    return 0


if __name__ == "__main__":
    sys.exit(main())
