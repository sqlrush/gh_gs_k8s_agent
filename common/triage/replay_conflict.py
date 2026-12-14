"""首诊复制一路的备库侧:本机未回放量超阈值时,先在本机分清「回放被查询挡住」还是「在推进、只是追不上」。

**为什么要分。** 两种情况的处置完全不同,只看未回放字节分不出来:
  · 回放在持续推进、只是追不上主库的日志生成 —— 日志从主库来,写入大户只能在主库上看到,回主库首诊
    (replication.STANDBY_TITLE / NEXT_STEP,原来的那条路);
  · 回放停住或几乎不动,本机又有开始早于停住时刻、还在运行的查询,而冲突等待不设上限
    (max_standby_streaming_delay=-1,或上限长于已经停住的时长)—— 与回放冲突的查询会让回放一直等,回放在等它。
    这种只有登录到备库本机才查得到,处置也在备库上:通知查询方后取消这条查询;评估冲突等待上限与
    hot_standby_feedback(会让主库清理被推迟)。
  · 回放停住、本机却没有这样的查询:原因不在主库写入,给「回放停住」的潜在根因,不再引导回主库。

**怎么判停住。** 隔 REPLAY_SAMPLE_S 秒再取一次 health.standby_replay,回放位置没动或推进不到 STILL_BYTES 即停住。
剩余时间不够取第二次时退回看「最后回放的事务距今多久」(≥ STALL_S)—— 回放在推进只是落后时这个秒数也会很大,
所以单凭它只配合挡路的查询判「被挡住」,不单独说「停住」。

**挡路的查询从哪来。** 首诊会话采样(emergency.snapshot_capture:pid、应用、账号、状态、事务 / 语句已持续秒数);
没有采样时用首轮的 health.long_xact(没有应用名)。只认客户端会话、状态为执行中或事务内空闲(都持着快照或锁)、
事务持续不短于 BLOCKER_MIN_S、且开始早于回放停住(事务已持续秒数 ≥ 最后回放的事务距今秒数)。

口径与 gaussdb-health 的 replseg.py / replblock.py 一致:与回放冲突的查询会让回放等待,最长
max_standby_streaming_delay,-1 为一直等。库里没有视图直接给出「回放在等哪个会话」,候选是按开始时刻与等待上限
推出来的,证据里如实写依据。处置不写改参数的命令,结束会话不作为可直接执行的处置(须另行审批)。
"""
from __future__ import annotations

import re
from dataclasses import dataclass
from typing import Any, Callable, Dict, List, Mapping, Optional, Sequence, Tuple

from ..grmp.safe_call import format_unavailable, safe_run
from . import replication as repl

REPLAY_SAMPLE_S = 2.0       # 两次取回放位置的间隔(首诊总时限 10 秒,主库侧取日志位置是 3 秒)
STILL_BYTES = 1 << 20       # 两次取位之间回放推进不到这么多,算「几乎不动」
STALL_S = 60                # 取不到第二次时:最后回放的事务距今至少这么久,才拿来配合挡路的查询判「被挡住」
BLOCKER_MIN_S = 30          # 与 gaussdb-health thresholds.standby_query_notice 同一档:更短的查询挡不了多久
LONG_WAIT_MS = 300_000      # 不知道停了多久时,冲突等待上限至少这么长才算「很大」
MAX_NAMED = 3
_STATES = ("active", "idle in transaction")
_APP = re.compile(r"会话 pid=\d+（应用 ([^，）]+)")
_PLAIN_APP = re.compile(r"[a-z][a-z0-9_.-]*", re.I | re.ASCII)

TITLE = "备库上的长查询与回放冲突，回放在等它"
BASIS = "回放已停住，该查询开始早于回放停住、仍在运行，本机与回放冲突的查询又没有等待上限（或上限长于已停的时长）。"
STALL_TITLE = "备库回放停住，本机未见挡住回放的查询"
STALL_OBJECT = "备库回放（停住）"
STALL_MISSING = ("回放停住的原因：本机此刻没有开始早于停住、仍在运行且在冲突等待上限内的查询，"
                 "原因不在主库写入；本机回放进程与磁盘 IO 需运维核对")
CANCEL_VERIFY = "备库回放位置重新推进，未回放量逐步回落，最后回放的事务时间追上来。"
CANCEL_RISK = ("取消后这次查询的结果作废，需要时改到低峰重跑；查询方无法自行取消时，"
               "结束该会话须另行取得针对此会话的审批，再交 DBA 人工执行。")
REVIEW_TEXT = ("请 DBA 评估这台备库与回放冲突时的等待上限：max_standby_streaming_delay 为 -1 时冲突查询会让回放一直等，"
               "取有限值后超过上限的查询会被取消；hot_standby_feedback 能减少此类冲突，但会让主库清理被推迟，"
               "两项要与查询方、主库的清理情况一起评估。")
REVIEW_VERIFY = "评估结论写明冲突等待上限与主库清理推迟的取舍，由查询方确认可以接受。"
REVIEW_RISK = "冲突等待有了上限后，备库上超过上限的长查询会被取消；主库清理被推迟时，主库的表膨胀会加重。"


@dataclass(frozen=True)
class Motion:
    """两次取回放位置的结果;moved 为 None 表示没取到第二次。"""
    interval_s: float = 0.0
    moved: Optional[int] = None

    @property
    def still(self) -> bool:
        return self.moved is not None and self.moved <= STILL_BYTES

    def text(self) -> str:
        if self.moved is None:
            return ""
        head = "隔 %.0f 秒再取一次回放位置：" % self.interval_s
        if self.moved == 0:
            return head + "没动"
        if self.still:
            return head + "只推进了 %s（几乎不动）" % repl.human_bytes(self.moved)
        return head + "推进了 %s（在持续回放）" % repl.human_bytes(self.moved)


@dataclass(frozen=True)
class Blocker:
    """开始早于回放停住、还在运行的会话。"""
    pid: str
    app: str
    user: str
    state: str
    xact_s: float
    query_s: Optional[float]
    query: str


def _secs(row: Mapping[str, Any], key: str) -> Optional[float]:
    try:
        value = row.get(key)
        return None if value in (None, "") else float(value)
    except (TypeError, ValueError):
        return None


def _blocker(row: Mapping[str, Any]) -> Optional[Blocker]:
    """一行会话采样(snapshot_capture)或 long_xact → 会话;后台线程、空闲、取不到时长的不算。"""
    pid, state = str(row.get("pid") or "").strip(), str(row.get("state") or "").strip()
    if str(row.get("client_connection", "1")).strip() == "0" or state not in _STATES or not pid.isdigit():
        return None
    xact = _secs(row, "xact_sec") if "xact_sec" in row else _secs(row, "xact_age_s")
    query_s = _secs(row, "query_sec")
    age = xact if xact else query_s
    if not age:
        return None
    text = str(row.get("query_sample") or row.get("query") or "")
    return Blocker(pid=pid, app=str(row.get("app_name") or row.get("application_name") or "").strip(),
                   user=str(row.get("usename") or "").strip(), state=state, xact_s=age, query_s=query_s,
                   query=repl.brief(text))


def blockers(rows: Sequence[Mapping[str, Any]], stalled_for: Optional[int]) -> List[Blocker]:
    """开始早于回放停住(事务已持续 ≥ 最后回放的事务距今秒数)、持续不短于 BLOCKER_MIN_S 的会话,最久的在前。"""
    floor = max(BLOCKER_MIN_S, stalled_for or 0)
    found = [b for b in (_blocker(r) for r in rows or () if isinstance(r, Mapping)) if b and b.xact_s >= floor]
    return sorted(found, key=lambda b: -b.xact_s)


def waits_long(setting: str, stalled_for: Optional[int]) -> bool:
    """冲突等待不设上限(-1),或上限不短于已停的时长(不知道停了多久时不短于 LONG_WAIT_MS)。"""
    value = str(setting or "").strip()
    if value == "-1":
        return True
    try:
        limit_ms = float(value)
    except ValueError:
        return False
    return limit_ms >= (stalled_for * 1000 if stalled_for is not None else LONG_WAIT_MS)


def sample_motion(runner: Any, row: Mapping[str, Any], *, deadline: float, skipped: List[str],
                  clock: Callable[[], float]) -> Motion:
    """隔 REPLAY_SAMPLE_S 秒再取一次本机回放位置;剩余时间不够或取不到时如实记进降级说明。"""
    first = repl.lsn_bytes(row.get("replay_lsn"))
    if first is None:
        return Motion()
    if clock() + REPLAY_SAMPLE_S + 1.0 >= deadline:
        skipped.append("%s:首诊剩余时间不够隔 %.0f 秒再取一次回放位置，回放是否停住只按最后回放的事务距今多久看"
                       % (repl.STANDBY_SCRIPT, REPLAY_SAMPLE_S))
        return Motion()
    repl._sleep(REPLAY_SAMPLE_S)
    again = safe_run(runner, repl.STANDBY_SCRIPT)
    if not again.ok:
        skipped.extend(format_unavailable([again]))
        return Motion()
    second = repl.lsn_bytes(again.rows[0].get("replay_lsn")) if again.rows else None
    if second is None:
        skipped.append("%s:第二次没取到回放位置，回放是否停住只按最后回放的事务距今多久看" % repl.STANDBY_SCRIPT)
        return Motion()
    return Motion(interval_s=REPLAY_SAMPLE_S, moved=max(0, second - first))


def _who(b: Blocker) -> str:
    parts = ["应用 " + b.app if b.app else "", "账号 " + b.user if b.user else "", b.state]
    return "，".join(p for p in parts if p)


def _conflict_summary(row: Mapping[str, Any], motion: Motion, named: Sequence[Blocker], setting: str,
                      stalled_for: Optional[int]) -> str:
    top = named[0]
    how = motion.text() or "最后回放的事务距今 %d 秒" % (stalled_for or 0)
    since = "，最后回放的事务距今 %d 秒" % stalled_for if motion.text() and stalled_for is not None else ""
    running = "，当前语句已执行 %.0f 秒" % top.query_s if top.query_s else ""
    query = "：" + top.query if top.query else ""
    wait = ("与回放冲突的查询会让回放一直等待" if setting == "-1" else "冲突等待上限长于回放已停的时长，回放会一直等待到上限")
    text = ("备库回放停在 %s（%s%s），未回放 %s；会话 pid=%s（%s）的事务已持续 %.0f 秒%s，开始早于回放停住、仍在运行%s；"
            "max_standby_streaming_delay=%s，%s") % (
        row.get("replay_lsn"), how, since, repl.human_bytes(repl.to_int(row.get("replay_gap_bytes"))), top.pid,
        _who(top), top.xact_s, running, query, setting, wait)
    if len(named) > 1:
        others = "、".join("pid=%s（%.0f 秒）" % (b.pid, b.xact_s) for b in named[1:MAX_NAMED])
        more = "等 %d 个" % (len(named) - 1) if len(named) > MAX_NAMED else ""
        text += "；另有会话 %s%s也早于回放停住开始" % (others, more)
    return text


def conflict_evidence(row: Mapping[str, Any], motion: Motion, named: Sequence[Blocker], setting: str,
                      stalled_for: Optional[int]) -> Dict[str, Any]:
    """候选「备库上的长查询与回放冲突」的那条证据:对象是会话 pid / 应用 / 账号,量级是未回放字节。"""
    top = named[0]
    objects = tuple(dict.fromkeys(x for x in (top.pid, top.app, top.user) if x))
    return {"source": repl.CONFLICT_SOURCE, "category": "replication", "metric": repl.CONFLICT_METRIC,
            "value": repl.to_int(row.get("replay_gap_bytes")), "objects": objects,
            "summary": _conflict_summary(row, motion, named, setting, stalled_for)}


def observe_standby(runner: Any, rows: Sequence[Mapping[str, Any]], sessions: Sequence[Mapping[str, Any]], *,
                    deadline: float, skipped: List[str], clock: Callable[[], float]) -> Tuple[Dict[str, Any], ...]:
    """备库未回放超阈值时:取第二次回放位置,判「被查询挡住」/「停住」/「在推进」,给出证据。"""
    row = rows[0] if rows else {}
    if not repl.standby_lagging(row):
        return ()
    intended = str(row.get("recovery_min_apply_delay") or "").strip() not in ("", "0")
    motion = Motion() if intended else sample_motion(runner, row, deadline=deadline, skipped=skipped, clock=clock)
    stalled_for = repl.to_int(row.get("replay_delay_s"))
    setting = str(row.get("max_standby_streaming_delay") or "").strip()
    named = [] if intended else blockers(sessions, stalled_for)
    aged = motion.moved is None and stalled_for is not None and stalled_for >= STALL_S
    conflict = bool(named) and waits_long(setting, stalled_for) and (motion.still or aged)
    standby = repl.standby_evidence(rows, motion=motion.text(), stalled=motion.still or conflict)
    if not conflict:
        return standby
    return (*standby, conflict_evidence(row, motion, named, setting, stalled_for))


def _owner(item: Any) -> str:
    match = _APP.search(item.summary)
    app = match[1].strip() if match else ""
    return "应用 %s 的负责人（查询方）" % app if app and _PLAIN_APP.fullmatch(app) else "查询方的负责人"


def cancel_text(item: Any) -> str:
    return ("请通知%s：备库会话 pid=%s 的查询挡住了回放，确认可以中断后由应用侧取消它正在执行的查询，回放随即继续。"
            % (_owner(item), item.objects[0]))


__all__ = ["BASIS", "Blocker", "CANCEL_RISK", "CANCEL_VERIFY", "Motion", "REVIEW_RISK", "REVIEW_TEXT",
           "REVIEW_VERIFY", "STALL_MISSING", "STALL_OBJECT", "STALL_TITLE", "TITLE", "blockers", "cancel_text",
           "conflict_evidence", "observe_standby", "sample_motion", "waits_long"]
