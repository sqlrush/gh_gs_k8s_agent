"""应急止血快报(diagnose.py emergency)的阻塞源头与会话采样小结(v1.6.2 从 diagnose.py 拆出)。

两处改动:
  · **会话采样取全**。emergency.snapshot_capture 按「等锁的排前面」取数,原先只取 50 行:等锁会话一多就被它们
    占满,持锁的根会话(事务内空闲,不在等锁)和停在别处(如 COMMIT)的第二拨会话一个都抓不到 —— 快报里根会话
    只剩「未采到对应 PID」,留证文件里也看不到第二拨。现在取 SNAPSHOT_LIMIT 行(中间件结果集上限 10000 行),
    快报里再按「等锁 / 其余业务会话停在哪」给一行小结。
  · **根会话写全**:应用、账号、状态、事务时长、最后语句从会话采样里取;根是自动清理时按 common/lockholder.py
    给处置要点(防回卷清理不该取消),不照搬「DBA 可人工断开」。
  · **重复执行的提示**:根会话的语句比它当前事务还老(语句里分批提交),直接等它的会话又在跑同一条语句时,
    多半是同一任务被并发跑了两份、轮流持锁 —— 先用 lockwait 确认,处置与 lockwait / procinfo 同一口径
    (common/reentry_guard.stop_text:先暂停自动重试 → 按依据判断保留哪份 → 数据安全 → 防复发),不往「断开根会话」引。
"""
from __future__ import annotations

from collections import Counter
from typing import List

from common import lockholder
from common.grmp.values import as_int, is_null
from common.reentry_guard import stop_text
from common.triage.lock_chain import analyze_lock_chain

SNAPSHOT_LIMIT = 2000      # emergency.snapshot_capture 的取数行数
GROUPS_SHOWN = 3           # 「其余业务会话停在哪」列几组
QUERY_HEAD = 40            # 分组时语句取前多少个字


def _blocked(row: dict) -> bool:
    return not is_null(row.get("block_sessionid")) and as_int(row.get("block_sessionid")) != 0


def _client(row: dict) -> bool:
    """业务连接(client_connection=1);后台线程(0)不算进「业务会话」。"""
    raw = row.get("client_connection")
    return is_null(raw) or as_int(raw) != 0


def _head(text) -> str:
    q = " ".join(str(text or "").split())
    return q[:QUERY_HEAD] + ("…" if len(q) > QUERY_HEAD else "")


def _present(value) -> str:
    text = str(value or "").strip()
    return "" if text.lower() in ("", "none", "null") else text


def _group(row: dict) -> str:
    """按「语句开头 + 在等什么」分组:有等待事件写等待事件,没有时写等待状态(如 wait wal sync 只在等待状态里)。"""
    head = _head(row.get("query_sample")) or "（无语句）"
    event, status = _present(row.get("wait_event")), _present(row.get("wait_status"))
    if event:
        return "%s（等待事件 %s）" % (head, event)
    return "%s（等待状态 %s）" % (head, status) if status else head


def snapshot_lines(snapshot, limit: int = SNAPSHOT_LIMIT) -> List[str]:
    """会话采样一行小结:共几个、等锁几个、其余业务会话主要停在哪几条语句 / 等待事件上(第二拨在这里)。"""
    rows = list(getattr(snapshot, "rows", ()) or ())
    if not getattr(snapshot, "ok", False) or not rows:
        return []
    waiting = [r for r in rows if _blocked(r)]
    others = [r for r in rows if not _blocked(r) and _client(r) and str(r.get("state") or "") == "active"]
    text = "- **会话采样**：活跃或等锁的会话共 %d 个，其中等锁 %d 个" % (len(rows), len(waiting))
    if others:
        groups = Counter(_group(r) for r in others).most_common(GROUPS_SHOWN)
        text += "；不在等锁的活跃业务会话 %d 个，主要停在：%s" % (
            len(others), "；".join("%s %d 个" % (g, n) for g, n in groups))
    if len(rows) >= limit:
        text += "（取满了 %d 行上限，可能还有更多）" % limit
    return [text + "。"]


def _root_row(snapshot, sid: str) -> dict:
    return next((r for r in getattr(snapshot, "rows", ()) or () if str(r.get("sessionid")) == sid), {})


def _who(row: dict, sid: str) -> str:
    pid = row.get("pid")
    if not pid:
        return "sessionid=%s（会话采样里没有它，应用、账号、状态未取到）" % sid
    parts = ["pid=%s" % pid]
    for key, label in (("app_name", "应用"), ("usename", "账号"), ("state", "状态")):
        if row.get(key):
            parts.append("%s %s" % (label, row[key]))
    if not is_null(row.get("xact_sec")) and str(row.get("xact_sec")).strip() != "":
        parts.append("事务已持续 %s 秒" % row["xact_sec"])
    return "，".join(parts)


def _seconds(value):
    try:
        return float(str(value).strip())
    except (TypeError, ValueError):
        return None


def _statement(row: dict) -> str:
    return " ".join(str(row.get("query_sample") or "").split())


def duplicate_run(row: dict, snapshot, sid: str) -> str:
    """根会话正在跑的语句比它当前的事务还老(语句里在分批提交,多为存储过程),直接等它的会话跑的又是同一条语句:
    多半是同一任务被并发执行了两份、按批轮流持锁。返回那条语句;不是这种形态返回空串。"""
    if str(row.get("state") or "").lower() != "active":
        return ""
    xact, query = _seconds(row.get("xact_sec")), _seconds(row.get("query_sec"))
    stmt = _statement(row)
    if xact is None or query is None or xact >= query or not stmt:
        return ""
    waiters = (r for r in getattr(snapshot, "rows", ()) or () if str(r.get("block_sessionid")) == sid)
    return stmt if any(_statement(r) == stmt for r in waiters) else ""


DUPLICATE_LEAD = ("- **止血要点**：根会话正在执行的语句已经比它当前的事务跑得久（语句里在分批提交），等它的会话执行的又是"
                  "同一条语句：多半是同一个任务被并发执行了两份、按批轮流持锁、彼此短暂等待，不是一个长事务挡住所有人。"
                  "先用 gaussdb-lockwait 看两边是不是轮流互等，是的话按下面处置。")
DUPLICATE_TAIL = "- 不要直接断开根会话（保留哪一份按上面的依据由应用负责人确认），调大锁等待超时也解决不了。"
COPIES_SHOWN = 5   # 「这几份」最多列几个会话


def _copy(row: dict) -> str:
    return "pid %s / sessionid %s（这条语句已运行 %s 秒）" % (
        row.get("pid") or "未取到", row.get("sessionid") or "未取到", _present(row.get("query_sec")) or "未取到")


def duplicate_advice(row: dict, snapshot, sid: str, stmt: str) -> List[str]:
    """同一任务的几份:列出根会话与等它的同一条语句的会话(语句已运行多久是判断进度的依据),处置按共用的四步。"""
    waiters = [r for r in getattr(snapshot, "rows", ()) or ()
               if str(r.get("block_sessionid")) == sid and _statement(r) == stmt]
    who = "、".join(_copy(r) for r in ([row] + waiters)[:COPIES_SHOWN])
    return [DUPLICATE_LEAD, "- " + stop_text(who, indent="  "), DUPLICATE_TAIL]


def blocker_lines(chain, snapshot) -> List[str]:
    """阻塞源头 + 止血条件。根会话按下游受阻数取第一个;信息从会话采样里取。"""
    locks = analyze_lock_chain(chain.rows)
    if not locks.root_sessions:
        finding = "未取得阻塞链" if not chain.ok else ("查到环形等待" if locks.has_cycle else "当前未检测到阻塞链")
        return ["- **阻塞源头**：" + finding, "- 保留本次快照，请应用负责人核对受影响请求的日志。"]
    root = locks.root_sessions[0]
    sid = str(root["sessionid"])
    row = _root_row(snapshot, sid)
    label = "下游受阻最多的根会话" if len(locks.root_sessions) > 1 else "根会话"
    lines = ["- **阻塞源头**：%s %s（下游受阻 %d 个）%s" %
             (label, _who(row, sid), root["waiters"], "，sessionid=%s" % sid if row.get("pid") else "")]
    if row.get("query_sample"):
        lines.append("- 根会话最后语句：%s" % _head(row["query_sample"]))
    lines.append("- 本次快照证实会话之间的阻塞关系，具体冲突行未采到。")
    kind = lockholder.autovacuum_kind(row.get("app_name"), row.get("query_sample"))
    if kind:
        lines.append("- **止血要点**：" + lockholder.advice(kind))
        return lines
    stmt = duplicate_run(row, snapshot, sid)
    if stmt:
        return lines + duplicate_advice(row, snapshot, sid, stmt)
    if str(row.get("state", "")).lower() == "idle in transaction":
        lines.append("- **止血（需人工执行）**：持锁事务空闲。应用负责人先核对业务结果，由原连接安全提交或回滚。")
    else:
        lines.append("- **止血（需人工执行）**：应用负责人先核对该根会话的业务、事务状态和影响，决定能否由原连接结束事务。")
    lines.append("- 应用侧无法处理时，DBA 须复核同一 PID 和 sessionid 仍在阻塞、评估回滚代价并取得针对该会话的授权，"
                 "才可人工断开。处理后复查等待链是否消退和受影响请求是否恢复。")
    return lines
