"""沙箱里知识库同步的状态文件(Fuyao 运行模式,1.5.7):root 侧的后台同步写,agent 侧读。

现场(2026-12-02):导入沙箱的发布在第一个案例之后就断了,一个多小时里谁也看不出来 —— 同步记录在 /var/lib/gsdb
(root 0700),模型读不到,kb.py health 不显示,大盘只有「目录生成于」。这里把同步的结果放到 agent 读得到的地方:

路径:/run/gsdb-status/kb-sync.json。目录 root 0755、文件 0644 —— agent 读得到、改不了;/run 是内存盘,
沙箱暂停恢复后还在,重启后由同步进程重写。agent 侧经环境变量 GSDB_KB_SYNC_STATUS 找到它(启动器写进 agent 的环境),
读的一侧在 agent/common/kb/syncstatus.py(kb.py health 与大盘的报告端口共用)。

**只放**时间、结果、版本、待发布的文件数、冲突与一句给人看的原因;不放令牌、地址、端口、内部路径 ——
原因由 brief() 归成固定的几类,StateError 里带地址的完整原因只进 root 的日志。

格式(v1):
  {"v": 1, "kind": "kb-import" | "runtime", "updated_at": 秒,
   "kb": {"op": "publish" | "pull", "at", "ok", "result", "version", "published_at", "last_ok_at", "pending",
          "error", "fails", "since", "skipped_names", "file_errors", "reindex_since",
          "conflicts": {"count", "dir", "at"}},
   "lease": "held" | "lost", "writeback": {"at", "ok", "error"},
   "history": [{"at", "op", "result", "version", "error", "server_version"}, ...最近 HISTORY 条]}
kb 里另有:server(已发布那份的摘要:version、published_at、counts 各目录文件数、recent 最近几次发布的工号与版本)、
pending_files(没发布出去的文件,最多 50 个)、requested_at / served_at(kb.py sync-now 的请求与受理时刻)、
merged_from(这一轮合并进来的是谁发布的:base、to、users、complete、origin;v1.5.9)。
result:published / merged(合并后发布)/ unchanged / refreshed(没有要发的,取到了别人发布的)/
       locked(正在导入,暂缓)/ busy(收尾正在发)/ stale(合并了几轮仍晚一步)/ pulled / failed。
reindex_since:合并进来别人内容的时刻;本地检索索引(index/state.json)比它旧就提示重建。
initial / initial_since(诊断环境,v1.6.1):启动器不再等知识库拉完,写下 initial=true 就起 opencode,后台同步首轮拉完
       (kb_done("pull"))改成 false;为真时知识库技能说「知识库同步中」、按已到的部分作答(agent/common/kb/syncstatus.py)。
origin:self(合并进来的那几版全是本人发布的 = 本环境上次发布其实成功了、只是没收到回执;2026-12-03 现场
       发布超时之后被说成「别的管理员先发布了」)/ others / ""(发布记录不全,说不清)。
"""
from __future__ import annotations

import errno
import json
import os
import threading
import time
from typing import Callable, Mapping, Optional

import fdtree

DIR = "/run/gsdb-status"
NAME = "kb-sync.json"
ENV = "GSDB_KB_SYNC_STATUS"
SCHEMA = 1
HISTORY = 12
REQUEST = ".kb-sync-now"          # kb.py sync-now 的请求文件,放在 agent 能写的数据目录下(见 fuyao._Loop._requested)
REQUEST_ENV = "GSDB_KB_SYNC_REQUEST"


def path() -> str:
    return os.path.join(DIR, NAME)


def brief(exc: BaseException) -> str:
    """异常 → 一句给人看的原因(不带地址、端口、路径)。"""
    import remotesync as rs
    if isinstance(exc, rs.LeaseLost):
        return "本人目录已由另一台沙箱接管"
    if isinstance(exc, rs.StateError):
        return exc.brief or "同步出错"
    if isinstance(exc, OSError):
        if exc.errno == errno.ENOSPC:
            return "沙箱磁盘满了"
        return "本地读写出错(%s)" % (errno.errorcode.get(exc.errno or 0) or type(exc).__name__)
    return "同步程序出错(%s)" % type(exc).__name__


def origin(merged_from: Optional[Mapping[str, object]], me: str) -> str:
    """合并进来的那几版是谁发布的:self / others / ""(说不清)。判断只看状态服务的发布记录里的工号。"""
    if not merged_from or not merged_from.get("complete") or not me:
        return ""                                 # 记录不全、或不知道本人是谁:不下结论
    return "self" if list(merged_from.get("users") or []) == [me] else "others"


def _others(mf: Mapping[str, object], me: str) -> str:
    return "、".join(u for u in mf.get("users") or [] if u != me)


def merged_note(merged_from: Optional[Mapping[str, object]], me: str) -> str:
    """一句话说清合并进来的是什么(日志用;agent 侧 agent/common/kb/syncstatus.py 有同样说法的一份)。"""
    mf = merged_from or {}
    who = origin(mf, me)
    if who == "self":
        return "本环境上次发布其实已经成功(v%s),只是没收到回执" % mf.get("to")
    if who == "others":
        return "先合并了 %s 发布的新内容(到 v%s)" % (_others(mf, me), mf.get("to"))
    return "先合并了服务端的新内容" + ("(到 v%s)" % mf["to"] if mf.get("to") else "")


def source_text(merged_from: Optional[Mapping[str, object]], me: str) -> str:
    """取回的新内容是谁发布的(日志用)。"""
    mf = merged_from or {}
    who = origin(mf, me)
    return {"self": "本人在别处发布的", "others": "%s 发布的" % _others(mf, me)}.get(who, "别处发布的")


def stale_error(merged_from: Optional[Mapping[str, object]], me: str) -> str:
    """合并了几轮仍晚一步(stale)时状态文件里的原因。"""
    mf = merged_from or {}
    who = origin(mf, me)
    if who == "self":
        return "服务端的新版本(v%s)是本环境自己发布的、只是没收到回执,已对齐,下一轮再发" % mf.get("to")
    if who == "others":
        return "别的管理员 %s 正在连续发布(服务端已到 v%s),已合并,下一轮再发" % (_others(mf, me), mf.get("to"))
    return "服务端版本一直在变,已合并,下一轮再发"


def _result(op: str, out: Mapping[str, object]) -> str:
    if op == "pull":
        return "pulled"
    if op == "refresh":
        return "refreshed"
    if out.get("version") is not None and not out.get("stale"):
        return "merged" if out.get("merged") else "published"
    if out.get("stale"):
        return "stale"
    return str(out.get("skipped") or "unchanged")


class Status:
    """内存里的一份,每次变化写盘。每次更新都换一个新字典,不在原字典上改。
    me:本人工号(说清合并进来的是不是自己发布的)。发布等回包时另有心跳线程刷新(fuyao._Loop),更新与写盘都在锁里。"""

    def __init__(self, kind: str, clock: Callable[[], float] = time.time, log: Callable[[str], None] = print,
                 me: str = ""):
        self.clock, self.log, self.me = clock, log, me
        self.data = {"v": SCHEMA, "kind": kind, "updated_at": 0.0, "kb": {}, "lease": "held", "writeback": {}, "history": []}
        self._warned = False
        self._lock = threading.RLock()

    def resume(self, where: Optional[str] = None) -> None:
        """接着上一个同步进程写的那份(冲突记录、失败计数不因进程重启而丢);种类不同或读不懂就从头来。"""
        try:
            with open(where or path(), encoding="utf-8") as f:
                old = json.load(f)
        except (OSError, ValueError):
            return
        if isinstance(old, dict) and old.get("v") == SCHEMA and old.get("kind") == self.data["kind"]:
            self.data = dict(self.data, kb=dict(old.get("kb") or {}), writeback=dict(old.get("writeback") or {}),
                             history=list(old.get("history") or [])[-HISTORY:])

    def _with(self, **kw) -> None:
        with self._lock:
            self.data = dict(self.data, updated_at=self.clock(), **kw)

    def _event(self, kb: dict) -> list:
        ev = {k: kb.get(k) for k in ("at", "op", "result", "version", "error")}
        ev["server_version"] = (kb.get("server") or {}).get("version")
        if kb.get("merged_from"):
            ev["merged_from"] = kb["merged_from"]
        return (list(self.data.get("history") or []) + [ev])[-HISTORY:]

    def kb_done(self, op: str, out: Mapping[str, object]) -> None:
        with self._lock:
            self._kb_done(op, out)

    def _kb_done(self, op: str, out: Mapping[str, object]) -> None:
        now, prev = self.clock(), self.data["kb"]
        result = _result(op, out)
        ok = result != "stale"
        mf = out.get("merged_from")
        kb = dict(prev, op=op, at=now, result=result, ok=ok,
                  pending=int(out.get("pending") or 0) if op == "publish" else 0,
                  skipped_names=int(out.get("skipped_names") or 0),
                  file_errors=int(out.get("failed") or 0) if op == "pull" else 0,
                  merged_from=dict(mf, origin=origin(mf, self.me)) if mf else None)   # 每一轮重写,不沿用上一轮的
        if op == "pull":
            kb["initial"] = False                       # 首轮拉完了(个别文件没写成的照常报 file_errors,下一轮再取)
        if out.get("version") is not None:
            kb["version"] = out["version"]
        elif out.get("at_version") is not None:
            kb["version"] = out["at_version"]           # 没发新版本(没改动 / 合并后已一致):手上就是这一版
        if out.get("published_at"):
            kb["published_at"] = out["published_at"]
        elif result in ("published", "merged"):
            kb["published_at"] = now
        if ok:
            kb.update(last_ok_at=now, error="", fails=0, since=0)
        else:
            kb.update(error=stale_error(mf, self.me), fails=int(prev.get("fails") or 0) + 1,
                      since=prev.get("since") or now)
        if out.get("conflicts"):
            kb["conflicts"] = {"count": len(out["conflicts"]), "dir": str(out.get("conflict_dir") or ""), "at": now}
        if out.get("reindex_since"):
            kb["reindex_since"] = out["reindex_since"]
        if out.get("server"):
            kb["server"] = out["server"]
        if "pending_files" in out:
            kb["pending_files"] = list(out["pending_files"])
        self._with(kb=kb, history=self._event(kb))

    def kb_failed(self, op: str, exc: BaseException, pending: Optional[tuple] = None) -> None:
        with self._lock:
            now, prev = self.clock(), self.data["kb"]
            kb = dict(prev, op=op, at=now, result="failed", ok=False, error=brief(exc),
                      fails=int(prev.get("fails") or 0) + 1, since=prev.get("since") or now, merged_from=None)
            if pending is not None:
                kb.update(pending=pending[0], pending_files=list(pending[1]))
            self._with(kb=kb, history=self._event(kb))

    def kb_waiting(self) -> None:
        """诊断环境启动时:知识库交给后台同步首轮去拉,启动器不等(v1.6.1)。拉完之前知识库技能说「知识库同步中」。"""
        with self._lock:
            prev = self.data["kb"]
            since = prev.get("initial_since") if prev.get("initial") else None     # 启动器重跑:接着原来的起点算
            self._with(kb=dict(prev, op="pull", initial=True, initial_since=since or self.clock()))

    def server_seen(self, summary: Mapping[str, object]) -> None:
        """没有发布 / 合并、只看了一眼服务端清单(导入环境本地没改动时):记下已发布那份的样子,不进历史。"""
        with self._lock:
            self._with(kb=dict(self.data["kb"], server=dict(summary)))

    def request_served(self) -> None:
        """kb.py sync-now 的请求被受理了(这一拍马上同步);kb.py sync-now 等 kb.at 晚于它就是做完了。"""
        with self._lock:
            self._with(kb=dict(self.data["kb"], served_at=self.clock()))

    def lease_lost(self) -> None:
        self._with(lease="lost")

    def writeback_done(self) -> None:
        self._with(writeback={"at": self.clock(), "ok": True, "error": ""})

    def writeback_failed(self, exc: BaseException) -> None:
        self._with(writeback={"at": self.clock(), "ok": False, "error": brief(exc)})

    def touch(self) -> None:
        self._with()

    def write(self, where: Optional[str] = None) -> bool:
        """原子写(按目录描述符,目录与文件都不跟随链接)。写不成只记一次日志,不影响同步本身。"""
        with self._lock:
            return self._write(where)

    def _write(self, where: Optional[str]) -> bool:
        target = where or path()
        d, name = os.path.split(target)
        try:
            os.makedirs(d, mode=0o755, exist_ok=True)
            dfd = fdtree.open_root(d)
            try:
                if hasattr(os, "geteuid") and os.geteuid() == 0:
                    os.fchmod(dfd, 0o755)
                fdtree.write_small(dfd, name, json.dumps(self.data, ensure_ascii=False).encode("utf-8"), mode=0o644)
            finally:
                os.close(dfd)
            self._warned = False
            return True
        except OSError as exc:
            if not self._warned:
                self.log("同步状态文件写不进去(不影响同步本身):%s" % exc)
                self._warned = True
            return False
