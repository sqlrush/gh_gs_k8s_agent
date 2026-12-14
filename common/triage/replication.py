"""首诊里的复制延迟一路。

**为什么要有这一项。** 用户问备库延迟、落后多少时,模型往往在备库上首诊:首诊原先只看锁链、Top SQL、会话采样,
备库上常常一个活跃会话都没有,于是回 STOP_DB_NORMAL,模型照着交「数据库侧正常」。其实备库体检
(health.standby_replay)看得到已接收落盘、还没回放的量,主库体检的 WAL 维度看得到日志生成速度
和当前事务日志用量遥遥领先的写入会话。

**根源可能在两头,不是只有「主库写得猛」。** 回放跟不上有两种:主库日志生成超过备库回放速度(写入大户在主库),
或备库上的查询与回放冲突、回放停在那里等它(max_standby_streaming_delay 控制最多等多久,-1 为一直等)——
后一种只有登录到那台备库才查得到。所以两头都要能把人引到对的那一头。

**两头各查什么(不加白名单脚本,用的都是体检已有的那几条)。**
  · 备库:health.standby_replay —— 本机已接收、已回放的位置与差值。未回放超过阈值时先在本机分清(replay_conflict.py):
    回放停住、且有开始早于停住、还在运行的查询而冲突等待不设上限 → 候选「备库上的长查询与回放冲突」,处置在备库上;
    回放停住却没有这样的查询 → 「回放停住」的潜在根因,不引回主库;回放在持续推进只是追不上 → 原来那条:
    潜在根因「回放跟不上主库的日志生成」,引导到主库首诊,写入大户只能在主库上看到。
  · 主库(问的是复制延迟时):health.replication —— 各备库落后多少、落在发送 / 写入 / 落盘 / 回放哪一段;
    有备库超过阈值时,隔几秒取两次 health.xlog_position 算日志生成速度,同时取 health.xlog_by_session
    (按会话的当前事务 xlog 用量)与 health.write_sessions(此刻在写的会话),当前事务日志用量遥遥领先的那个会话
    就是候选根因,处置是让作业暂停 / 限速 / 改到低峰(需人工执行,由作业负责人操作)。
    落后最多的那台主要卡在回放段、写入大户又不成立时,记一条「卡在备机回放」的证据(带那台备库的登记别名,
    common/env_profile/standby_probe),首诊不收口(CONTINUE),下一步是登录那台备库用同一句原话再首诊。

GaussDB 没有按语句记的 xlog 字节数:按会话只能说「当前事务 xlog 用量」,证据里如实这么写。
阈值与 gaussdb-health 复制维度的告警阈值(thresholds.repl_lag_warn,64 MB)同一档。
"""
from __future__ import annotations

import re
import time
from typing import Any, Callable, Dict, List, Mapping, Optional, Sequence, Tuple

from ..grmp.safe_call import SafeResult, format_unavailable, safe_run
from ..grmp.values import as_float, as_int
from .dispatch import _extract_sql_objects

STANDBY_SCRIPT = "health.standby_replay"
PRIMARY_SCRIPT = "health.replication"
POSITION_SCRIPT = "health.xlog_position"
XLOG_SESSION_SCRIPT = "health.xlog_by_session"
WRITE_SESSION_SCRIPT = "health.write_sessions"
LONG_XACT_SCRIPT = "health.long_xact"    # 首轮已取;没有会话采样时用它找与回放冲突的查询

STANDBY_SOURCE = "triage.standby_replay"
LAG_SOURCE = "triage.replication"
RATE_SOURCE = "triage.wal_rate"
WRITER_SOURCE = "triage.wal_writer"
CONFLICT_SOURCE = "triage.replay_conflict"   # 备库:与回放冲突、回放在等的查询(replay_conflict.py)
STUCK_SOURCE = "triage.replay_stuck"         # 主库:落后卡在某台备库的回放段、写入大户不成立
SOURCES = (STANDBY_SOURCE, LAG_SOURCE, RATE_SOURCE, WRITER_SOURCE, CONFLICT_SOURCE, STUCK_SOURCE)
STANDBY_METRIC = "standby_replay_gap_bytes"
STALL_METRIC = "standby_replay_stalled_gap_bytes"   # 同一条备库证据,回放停住时用这个指标名
LAG_METRIC = "replication_lag_bytes"
RATE_METRIC = "xlog_mb_per_s"
WRITER_METRIC = "xlog_top_session"
CONFLICT_METRIC = "replay_conflict_gap_bytes"
STUCK_METRIC = "replay_segment_lag_bytes"

LAG_BYTES = 64 << 20          # 与 gaussdb-health thresholds.repl_lag_warn 同一档
WAL_SAMPLE_S = 3.0            # 两次取 xlog 位置的间隔(体检是 5 秒;首诊总时限 10 秒,取 3 秒)
WRITER_LIMIT = 5
WRITER_MIN_BYTES = 16 << 20   # 当前事务日志用量到这个量级、且是第二名十倍以上,才算「遥遥领先」
WRITER_LEAD = 10
QUERY_BRIEF_CHARS = 120

STANDBY_OBJECT = "备库回放"
STANDBY_TITLE = "备库回放跟不上主库的日志生成"
STANDBY_MISSING = "主库此刻的日志生成速度和写入大户（在主库上首诊可查）"
WRITER_TITLE = "大批量写入推高主库日志生成，超过备库回放速度"
WRITER_BASIS = "该会话当前事务的日志用量远超其他会话，主库日志生成速度已超过落后备库的回放速度。"
NEXT_STEP = ("下一步：这台是备库，回放在推进、只是追不上，落后的日志来自主库。用 gaussdb-login 登录主库"
             "（login.py --list 可查主库别名），在主库上用同一句原话再首诊一次（会查日志生成速度和写入大户），"
             "按主库首诊的候选提交。")
# 主库上卡在备机回放、写入大户不成立时的下一步(停止评估为 CONTINUE 时作原因;登录别名写在 [证据编号] 里)
STUCK_STEP = ("下一步：卡在备机回放：登录那台备库，用同一句原话再首诊一次（查本机回放是否停住、与回放冲突的查询、"
              "max_standby_streaming_delay）；备节点与登录别名见 [%s]")
LOGIN_PURPOSE = "，在那台备库上用同一句原话再首诊一次"
PROBE_MIN_LEFT_S = 0.5        # 首诊剩余不到这么多秒就不现查备节点别名
WRITER_MIN_LEFT_S = 1.0       # 首诊剩余不到这么多秒就连写入大户也不查
RATE_UNMEASURED = "主库日志生成速度这次没测（首诊剩余时间不够隔几秒取两次 xlog 位置）"
WRITER_ABSENT = "没有当前事务日志用量遥遥领先的会话，写入大户候选不成立"
WRITER_UNCHECKED = "写入大户这次没查到（按会话的日志用量没取到），不据此排除"

_QUESTION = re.compile(r"备库|备机|主备|从库|复制|回放|同步备|异步备|落后|standby|replica|replication|(?<![a-z])lag(?![a-z])",
                       re.I)
# 问的是复制落后本身(「备库上的 CPU 高」里也有「备库」,不算)
_LAG_WORDS = re.compile(r"复制|回放|落后|延迟|跟不上|追不上|同步|standby|replica|replication|(?<![a-z])lag(?![a-z])", re.I)
# 问的明显是别的资源(且没提复制)时,备库的回放落后只记证据、不作候选
_OTHER_SYMPTOM = re.compile(r"(?<![a-z])cpu(?![a-z])|内存|memory|锁|阻塞|连接数|连接池|磁盘|(?<![a-z])i/?o(?![a-z])|"
                            r"自动清理|vacuum|膨胀|报表|查询慢|执行计划", re.I)

_sleep = time.sleep            # 单测里换掉,不真等


def relevant(question: str) -> bool:
    """所问现象是复制 / 备库落后。"""
    return bool(_QUESTION.search(question or ""))


def standby_candidate_wanted(question: str) -> bool:
    """备库上回放落后作候选:问的是复制落后,或没点名别的资源。"""
    return bool(_LAG_WORDS.search(question or "")) or not _OTHER_SYMPTOM.search(question or "")


def role(env_profile: Any) -> str:
    return str(getattr(getattr(env_profile, "version_layer", None), "role", "") or "")


def tasks(runner: Any, question: str, env_profile: Any,
          asked: Optional[bool] = None) -> Dict[str, Callable[[], SafeResult]]:
    """首轮并发里要加的查询:备库上总查本机回放位置;问复制延迟时,主库(或角色不明)查各备库落后分段。
    asked 由调用方按现象画像给(v1.7.0,switches.py);None 时照旧读原话。"""
    kind = role(env_profile)
    asked = relevant(question) if asked is None else asked
    out: Dict[str, Callable[[], SafeResult]] = {}
    if kind == "standby" or (asked and kind != "primary"):
        out[STANDBY_SCRIPT] = lambda: safe_run(runner, STANDBY_SCRIPT)
    if asked and kind != "standby":
        out[PRIMARY_SCRIPT] = lambda: safe_run(runner, PRIMARY_SCRIPT)
    return out


def human_bytes(value: Optional[int]) -> str:
    """与 gaussdb-health util.human_bytes 同一写法(3.7G / 268.4K),两处报的数对得上。"""
    if value is None:
        return "未知"
    b = int(value)
    for shift, unit in ((30, "G"), (20, "M"), (10, "K")):
        if b >= 1 << shift:
            return "%.1f%s" % (b / (1 << shift), unit)
    return "%dB" % b


def to_int(value: Any) -> Optional[int]:
    try:
        return None if value in (None, "") else as_int(value)
    except (TypeError, ValueError):
        return None


_int = to_int


def _rows(raw: Mapping[str, Any], key: str) -> Tuple[Mapping[str, Any], ...]:
    result = raw.get(key)
    return result.rows if isinstance(result, SafeResult) and result.ok else ()


# ---------------------------------------------------------------- 备库:本机回放位置

def _receiver_text(row: Mapping[str, Any]) -> str:
    count = _int(row.get("receiver_count"))
    if count == 0:
        if str(row.get("enable_dcf") or "").lower() in ("on", "true", "1"):
            return "DCF 模式，日志不走接收线程"
        return "没有接收线程（与主库断开）"
    if count is None:
        return ""
    primary, received = row.get("primary_flush_lsn"), row.get("received_lsn")
    gap = _lsn_gap(primary, received)
    return "接收线程运行中" + ("，主库已落盘 − 本机已接收 %s" % human_bytes(gap) if gap is not None else "")


def lsn_bytes(lsn: Any) -> Optional[int]:
    """'4E7/9F827750' → 字节位置(高 32 位 / 低 32 位,与 pg_xlog_location_diff 同一算法)。"""
    try:
        hi, lo = str(lsn).strip().split("/")
        return (int(hi, 16) << 32) + int(lo, 16)
    except (ValueError, AttributeError):
        return None


def _lsn_gap(newer: Any, older: Any) -> Optional[int]:
    a, b = lsn_bytes(newer), lsn_bytes(older)
    return max(0, a - b) if a is not None and b is not None else None


def standby_lagging(row: Mapping[str, Any]) -> bool:
    """本节点是备库、且已接收未回放超过阈值。"""
    gap = _int(row.get("replay_gap_bytes"))
    return _int(row.get("is_standby")) == 1 and gap is not None and gap >= LAG_BYTES


def _streaming_delay_text(row: Mapping[str, Any]) -> str:
    """max_standby_streaming_delay 的取值(与回放冲突的查询最多让回放等多久,-1 为一直等)。"""
    value = str(row.get("max_standby_streaming_delay") or "").strip()
    if not value:
        return ""
    if value == "-1":
        return "max_standby_streaming_delay=-1（与回放冲突的查询会让回放一直等）"
    unit = " 毫秒" if value.lstrip("-").isdigit() else ""
    return "max_standby_streaming_delay=%s%s（与回放冲突的查询最多让回放等这么久）" % (value, unit)


def standby_evidence(rows: Sequence[Mapping[str, Any]], *, motion: str = "",
                     stalled: bool = False) -> Tuple[Dict[str, Any], ...]:
    """本节点是备库、且已接收未回放超过阈值时,给一条证据。motion 是两次取回放位置的结果(replay_conflict);
    stalled 时指标名换成 STALL_METRIC —— 回放停住,不再作「回放跟不上主库日志生成」的候选。"""
    row = rows[0] if rows else {}
    if not standby_lagging(row):
        return ()
    gap = _int(row.get("replay_gap_bytes"))
    delay = _int(row.get("replay_delay_s"))
    parts = ["本节点为备库：已接收落盘到 %s、已回放到 %s，未回放 %s（日志已到本机、还没回放，阈值 %s）" % (
        row.get("receive_lsn"), row.get("replay_lsn"), human_bytes(gap), human_bytes(LAG_BYTES))]
    if motion:
        parts.append(motion)
    if delay is not None:
        parts.append("最后回放的事务距今 %d 秒" % delay)
    receiver = _receiver_text(row)
    if receiver:
        parts.append(receiver)
    streaming = _streaming_delay_text(row)
    if streaming:
        parts.append(streaming)
    if str(row.get("recovery_min_apply_delay") or "").strip() not in ("", "0"):
        parts.append("本机设了有意延迟回放 recovery_min_apply_delay=%s" % row.get("recovery_min_apply_delay"))
    return ({"source": STANDBY_SOURCE, "category": "replication", "metric": STALL_METRIC if stalled else STANDBY_METRIC,
             "value": gap, "objects": (STANDBY_OBJECT,), "summary": "；".join(parts)},)


# ---------------------------------------------------------------- 主库:各备库落后分段

_SEGMENTS = (("send_lag_bytes", "发送"), ("write_lag_bytes", "写入"), ("flush_lag_bytes", "落盘"),
             ("replay_lag_bytes", "回放"))
_WHERE = {"发送": "主库发送", "写入": "网络与备机写入", "落盘": "备机落盘", "回放": "备机回放"}


def _known_segments(row: Mapping[str, Any]) -> List[Tuple[str, int]]:
    segs = [(label, _int(row.get(key))) for key, label in _SEGMENTS]
    return [(label, v) for label, v in segs if v is not None]


def _dominant(row: Mapping[str, Any]) -> Tuple[str, int]:
    """占比最大的那一段(段名, 字节);取不到分段时为 ("", 0)。"""
    known = _known_segments(row)
    return max(known, key=lambda kv: kv[1]) if known else ("", 0)


def _standby_line(row: Mapping[str, Any], lag: int) -> str:
    name = str(row.get("application_name") or row.get("client_addr") or "备库")
    state = "/".join(str(row.get(k)) for k in ("state", "sync_state") if row.get(k))
    head = "备库 %s（%s）共落后 %s" % (name, state, human_bytes(lag)) if state else "备库 %s 共落后 %s" % (name, human_bytes(lag))
    known = _known_segments(row)
    if lag < LAG_BYTES or not known:
        return head + ("，在阈值 %s 内" % human_bytes(LAG_BYTES) if lag < LAG_BYTES else "")
    where = _dominant(row)[0]
    detail = "、".join("%s段 %s" % (label, human_bytes(v)) for label, v in known)
    tail = "（日志已到备库、还没回放）" if where == "回放" else ""
    return "%s：%s，落后主要在%s段%s" % (head, detail, _WHERE[where], tail)


def lag_evidence(rows: Sequence[Mapping[str, Any]]) -> Tuple[Dict[str, Any], ...]:
    """各备库的落后量与分段。没有下游备库时不出证据(主库上问备库落后,却没有备库,由体检说明)。"""
    lags = [(row, _int(row.get("lag_bytes"))) for row in rows]
    lags = [(row, lag) for row, lag in lags if lag is not None]
    if not lags:
        return ()
    lags.sort(key=lambda pair: -pair[1])
    worst = lags[0][1]
    summary = "；".join(_standby_line(row, lag) for row, lag in lags)
    return ({"source": LAG_SOURCE, "category": "replication", "metric": LAG_METRIC, "value": worst,
             "objects": (), "summary": summary},)


# ---------------------------------------------------------------- 主库:日志生成速度与写入大户

def _position(runner: Any) -> Optional[Tuple[int, float]]:
    result = safe_run(runner, POSITION_SCRIPT)
    row = result.rows[0] if result.ok and result.rows else {}
    at = _seconds(row.get("at"))
    pos = lsn_bytes(row.get("lsn"))
    return (pos, at) if pos is not None and at is not None else None


def _seconds(at: Any) -> Optional[float]:
    import datetime as _dt
    for fmt in ("%Y-%m-%d %H:%M:%S.%f", "%Y-%m-%d %H:%M:%S"):
        try:
            return _dt.datetime.strptime(str(at).strip(), fmt).timestamp()
        except ValueError:
            continue
    return None


def rate_evidence(first: Optional[Tuple[int, float]], second: Optional[Tuple[int, float]]
                  ) -> Tuple[Dict[str, Any], ...]:
    if not first or not second or second[1] <= first[1]:
        return ()
    span = second[1] - first[1]
    mb_s = max(0, second[0] - first[0]) / float(1 << 20) / span
    return ({"source": RATE_SOURCE, "category": "replication", "metric": RATE_METRIC, "value": round(mb_s, 2),
             "objects": (), "summary": "主库隔 %.1f 秒取两次 xlog 写入位置：日志每秒生成 %.2f MB" % (span, mb_s)},)


def brief(query: Any) -> str:
    text = " ".join(str(query or "").split())
    return text[:QUERY_BRIEF_CHARS] + "…" if len(text) > QUERY_BRIEF_CHARS else text


def _writer_summary(top: Mapping[str, Any], qty: int, second: int, share: float, writing: Mapping[str, Any]) -> str:
    who = "，".join(str(top.get(k)) for k in ("application_name", "usename") if str(top.get(k) or "").strip())
    sid = str(top.get("unique_sql_id") or "").strip()
    text = "当前事务 xlog 用量最大的会话 pid=%s%s：%s，第二名只有 %s；该会话的写入造成本次取到的会话当前事务日志用量的 %.1f%%" % (
        top.get("pid"), "（%s）" % who if who else "", human_bytes(qty), human_bytes(second), share)
    age = as_float(writing.get("query_age_s"), -1.0) if writing else -1.0
    query = brief((writing or {}).get("query") or top.get("query"))
    if query:
        text += "，正在执行%s%s：%s" % ("语句 %s" % sid if sid and sid != "0" else "",
                                     "（已执行 %.0f 秒）" % age if age >= 0 else "", query)
    return text


def writer_evidence(xlog_rows: Sequence[Mapping[str, Any]], writers: Sequence[Mapping[str, Any]]
                    ) -> Tuple[Dict[str, Any], ...]:
    """当前事务日志用量遥遥领先的那个会话(按会话只能说当前事务用量,GaussDB 没有按语句的 xlog 字节数)。"""
    ranked = sorted(((row, _int(row.get("xlog_quantity")) or 0) for row in xlog_rows), key=lambda pair: -pair[1])
    if not ranked or not str(ranked[0][0].get("pid") or "").isdigit():
        return ()
    top, qty = ranked[0]
    second = ranked[1][1] if len(ranked) > 1 else 0
    if qty < WRITER_MIN_BYTES or qty < WRITER_LEAD * second:
        return ()
    share = 100.0 * qty / sum(q for _, q in ranked)
    pid = str(top["pid"])
    writing = next((w for w in writers if str(w.get("pid") or "") == pid), {})
    sid = str(top.get("unique_sql_id") or "").strip()
    names = [str(top.get(k) or "").strip() for k in ("application_name", "usename")]
    objects = tuple(dict.fromkeys(x for x in (pid, sid if sid != "0" else "", *names) if x))
    tables = _extract_sql_objects(str((writing or {}).get("query") or top.get("query") or ""))
    return ({"source": WRITER_SOURCE, "category": "sql", "metric": WRITER_METRIC, "value": qty,
             "contribution_pct": round(share, 1), "objects": objects + tuple(t for t in tables if t not in objects),
             "summary": _writer_summary(top, qty, second, share, writing)},)


def _sources_on_primary(runner: Any, deadline: float, skipped: List[str],
                        clock: Callable[[], float]) -> Tuple[Tuple[Dict[str, Any], ...], bool]:
    """日志生成速度与写入大户;第二项是写入大户查过没有(按会话的当前事务日志用量取到了)。
    剩余时间不够隔几秒取两次位置时只查写入大户(一次查询),速度不测;连这一次也不够时都不查。"""
    left = deadline - clock()
    timed = left > WAL_SAMPLE_S + 1.0
    if not timed:
        skipped.append("%s:首诊剩余时间不够隔 %.0f 秒取两次 xlog 位置，日志生成速度没测" % (POSITION_SCRIPT, WAL_SAMPLE_S))
    if left <= WRITER_MIN_LEFT_S:
        return (), False
    first = _position(runner) if timed else None
    xlog = safe_run(runner, XLOG_SESSION_SCRIPT, {"limit": WRITER_LIMIT})
    writers = safe_run(runner, WRITE_SESSION_SCRIPT, {"limit": WRITER_LIMIT})
    skipped.extend(format_unavailable([r for r in (xlog, writers) if not r.ok]))
    if timed:
        _sleep(WAL_SAMPLE_S)
    second = _position(runner) if timed else None
    return (*rate_evidence(first, second),
            *writer_evidence(xlog.rows if xlog.ok else (), writers.rows if writers.ok else ())), xlog.ok


# ---------------------------------------------------------------- 主库:卡在备机回放、写入大户不成立

def _worst_row(rows: Sequence[Mapping[str, Any]]) -> Optional[Mapping[str, Any]]:
    lags = [(row, _int(row.get("lag_bytes"))) for row in rows]
    lags = [(row, lag) for row, lag in lags if lag is not None]
    return max(lags, key=lambda pair: pair[1])[0] if lags else None


def _login_guide(rows: Sequence[Mapping[str, Any]], node: str, *, deadline: float, skipped: List[str],
                 clock: Callable[[], float], probe: Mapping[str, Any]) -> str:
    """那台备库的登记别名与登录引导(standby_probe):对不上时如实列出登记的备库别名,不猜;现查失败记进降级说明。"""
    left = deadline - clock()
    if not node or left <= PROBE_MIN_LEFT_S:
        return ""
    from ..env_profile.standby_probe import PROBE_TIMEOUT_S, standby_alias_for
    try:
        found = standby_alias_for(rows, nodes=[node], timeout_s=min(PROBE_TIMEOUT_S, left), **probe)
    except Exception as exc:   # 对别名出错只少一句登录引导,首诊照常给出;原因如实记进降级说明
        skipped.append("wdr.node_name:%s" % (str(exc).splitlines()[0][:80] if str(exc) else type(exc).__name__))
        return ""
    skipped.extend("wdr.node_name:%s" % f for f in found.failures)
    return found.hint(node, purpose=LOGIN_PURPOSE)


def stuck_evidence(rows: Sequence[Mapping[str, Any]], found: Sequence[Mapping[str, Any]], *, writer_checked: bool,
                   deadline: float, skipped: List[str], clock: Callable[[], float],
                   probe: Mapping[str, Any]) -> Tuple[Dict[str, Any], ...]:
    """落后最多的那台主要卡在回放段、又没查到写入大户时记一条证据:回放停没停、被谁挡住只有那台备库上看得到。
    只在这种情况下现查备节点别名。日志生成速度没测、写入大户没来得及查时照样记,文字里写明哪一样这次没测
    (主导段是回放就说明日志已到备库,登录那台备库查回放不以测到速度为前提)。"""
    worst = _worst_row(rows)
    rate = next((f for f in found if f["source"] == RATE_SOURCE), None)
    if worst is None or _dominant(worst)[0] != "回放" or any(f["source"] == WRITER_SOURCE for f in found):
        return ()
    node = str(worst.get("application_name") or "").strip()
    seg = _dominant(worst)[1]
    guide = _login_guide(rows, node, deadline=deadline, skipped=skipped, clock=clock, probe=probe)
    speed = "主库日志每秒生成 %.2f MB" % rate["value"] if rate else RATE_UNMEASURED
    writer = WRITER_ABSENT if writer_checked else WRITER_UNCHECKED
    text = ("备库 %s 的落后主要在备机回放段（回放段 %s，日志已到备库、还没回放）；%s，%s；回放是否停住、"
            "与回放冲突的查询只有登录那台备库才查得到" % (node or "（未报节点名）", human_bytes(seg), speed, writer))
    # 登录引导放在最前:摘要超长时从行尾裁剪,别名不能被裁掉(落后量与速度另有各自的证据)
    return ({"source": STUCK_SOURCE, "category": "replication", "metric": STUCK_METRIC, "value": seg,
             "objects": (node,) if node else (), "summary": (guide + "。" + text) if guide else text},)


def stuck_item(evidence: Sequence[Any]) -> Any:
    """台账里「卡在备机回放、写入大户不成立」的那条实测;没有时为 None。"""
    return next((ev for ev in evidence if ev.source == STUCK_SOURCE and ev.metric == STUCK_METRIC
                 and ev.kind == "measured" and ev.confirmed), None)


def stuck_next_step(item: Any) -> str:
    """停止评估为 CONTINUE 时的原因:可照抄的下一步(登录别名在那条证据里)。"""
    return STUCK_STEP % item.id


def observe(runner: Any, raw: Mapping[str, Any], *, deadline: float, skipped: List[str],
            clock: Callable[[], float] = time.monotonic, sessions: Optional[Sequence[Mapping[str, Any]]] = None,
            probe: Optional[Mapping[str, Any]] = None) -> Tuple[Dict[str, Any], ...]:
    """返回复制一路的证据(TriageEvidence 的字段):备库回放落后(及与回放冲突的查询);主库各备库落后分段,有备库超阈值时
    再加日志来源,卡在回放段而写入大户不成立时再加「卡在备机回放」。sessions 是首诊会话采样(没有时用首轮的
    health.long_xact);probe 原样传给 standby_alias_for(单测注入 conn / aliases / make_runner / load)。"""
    from . import replay_conflict    # 它用本模块的常量与工具函数,这里按需导入,免得互相导入
    session_rows = sessions if sessions is not None else _rows(raw, LONG_XACT_SCRIPT)
    found = [*replay_conflict.observe_standby(runner, _rows(raw, STANDBY_SCRIPT), session_rows,
                                               deadline=deadline, skipped=skipped, clock=clock)]
    rows = _rows(raw, PRIMARY_SCRIPT)
    lag = lag_evidence(rows)
    found.extend(lag)
    if lag and lag[0]["value"] >= LAG_BYTES:
        sources, writer_checked = _sources_on_primary(runner, deadline, skipped, clock)
        found.extend(sources)
        found.extend(stuck_evidence(rows, sources, writer_checked=writer_checked, deadline=deadline,
                                    skipped=skipped, clock=clock, probe=dict(probe or {})))
    return tuple(found)


def candidate_kind(item: Any, question: str) -> str:
    """这条证据能当哪种候选:standby(回放在推进、只是追不上)/ stalled(回放停住)/ conflict(与回放冲突的查询)/
    writer / ""。"""
    wanted = standby_candidate_wanted(question)
    if item.source == STANDBY_SOURCE and item.metric in (STANDBY_METRIC, STALL_METRIC) and wanted:
        if not (isinstance(item.value, int) and item.value >= LAG_BYTES):
            return ""
        return "standby" if item.metric == STANDBY_METRIC else "stalled"
    if (item.source == CONFLICT_SOURCE and item.metric == CONFLICT_METRIC and item.objects
            and str(item.objects[0]).isdigit() and wanted):
        return "conflict"
    if item.source == WRITER_SOURCE and item.metric == WRITER_METRIC and item.objects and item.objects[0].isdigit():
        return "writer"
    return ""


def writer_support(rows: Sequence[Any]) -> Tuple[List[Any], List[Any]]:
    """主库候选的量级与旁证:日志生成速度、超过阈值的备库落后。两样都在才成候选。"""
    rate = [it for it in rows if it.source == RATE_SOURCE and it.metric == RATE_METRIC]
    lag = [it for it in rows if it.source == LAG_SOURCE and isinstance(it.value, int) and it.value >= LAG_BYTES]
    return rate, lag


def throttle_text(item: Any) -> str:
    target = "pid=" + item.objects[0]
    app = next((obj for obj in item.objects[1:] if not obj.isdigit()), "")   # 会话号、语句号之后是应用名
    owner = "%s 的作业负责人" % app if re.fullmatch(r"[a-z][a-z0-9_-]*", app, re.I) else "作业负责人"
    return ("请%s让会话 %s 的批量写入在当前批提交后暂停，或在批与批之间加间隔限速、改到业务低峰执行，"
            "使主库日志生成回到落后备库回放跟得上的速度。" % (owner, target))


THROTTLE_VERIFY = "主库日志生成速度回落，落后备库的回放段不再增长并逐步追平，其他备库不受影响。"
THROTTLE_RISK = "暂停或限速会拉长作业总时长；中途结束该会话会让当前批未提交的写入全部回滚。"
