"""首诊里的复制延迟一路。

**为什么要有这一项。** 用户问备库延迟、落后多少时,模型往往在备库上首诊:首诊原先只看锁链、Top SQL、会话采样,
备库上常常一个活跃会话都没有,于是回 STOP_DB_NORMAL,模型照着交「数据库侧正常」。其实备库体检
(health.standby_replay)看得到已接收落盘、还没回放的量,主库体检的 WAL 维度看得到日志生成速度
和当前事务日志用量遥遥领先的写入会话 —— 落后的根源在主库的写入上。

**两头各查什么(不加白名单脚本,用的都是体检已有的那几条)。**
  · 备库:health.standby_replay —— 本机已接收、已回放的位置与差值。未回放超过阈值就记一条证据、给一个潜在根因
    (回放跟不上主库的日志生成),并引导到主库首诊:落后的日志从主库来,写入大户只能在主库上看到。
  · 主库(问的是复制延迟时):health.replication —— 各备库落后多少、落在发送 / 写入 / 落盘 / 回放哪一段;
    有备库超过阈值时,隔几秒取两次 health.xlog_position 算日志生成速度,同时取 health.xlog_by_session
    (按会话的当前事务 xlog 用量)与 health.write_sessions(此刻在写的会话),当前事务日志用量遥遥领先的那个会话
    就是候选根因,处置是让作业暂停 / 限速 / 改到低峰(需人工执行,由作业负责人操作)。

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

STANDBY_SOURCE = "triage.standby_replay"
LAG_SOURCE = "triage.replication"
RATE_SOURCE = "triage.wal_rate"
WRITER_SOURCE = "triage.wal_writer"
SOURCES = (STANDBY_SOURCE, LAG_SOURCE, RATE_SOURCE, WRITER_SOURCE)
STANDBY_METRIC = "standby_replay_gap_bytes"
LAG_METRIC = "replication_lag_bytes"
RATE_METRIC = "xlog_mb_per_s"
WRITER_METRIC = "xlog_top_session"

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
NEXT_STEP = ("下一步：这台是备库，落后的日志来自主库。用 gaussdb-login 登录主库（login.py --list 可查主库别名），"
             "在主库上用同一句原话再首诊一次（会查日志生成速度和写入大户），按主库首诊的候选提交。")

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


def tasks(runner: Any, question: str, env_profile: Any) -> Dict[str, Callable[[], SafeResult]]:
    """首轮并发里要加的查询:备库上总查本机回放位置;问复制延迟时,主库(或角色不明)查各备库落后分段。"""
    kind = role(env_profile)
    asked = relevant(question)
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


def _int(value: Any) -> Optional[int]:
    try:
        return None if value in (None, "") else as_int(value)
    except (TypeError, ValueError):
        return None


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


def standby_evidence(rows: Sequence[Mapping[str, Any]]) -> Tuple[Dict[str, Any], ...]:
    """本节点是备库、且已接收未回放超过阈值时,给一条证据。"""
    row = rows[0] if rows else {}
    gap = _int(row.get("replay_gap_bytes"))
    if _int(row.get("is_standby")) != 1 or gap is None or gap < LAG_BYTES:
        return ()
    delay = _int(row.get("replay_delay_s"))
    parts = ["本节点为备库：已接收落盘到 %s、已回放到 %s，未回放 %s（日志已到本机、还没回放，阈值 %s）" % (
        row.get("receive_lsn"), row.get("replay_lsn"), human_bytes(gap), human_bytes(LAG_BYTES))]
    if delay is not None:
        parts.append("最后回放的事务距今 %d 秒" % delay)
    receiver = _receiver_text(row)
    if receiver:
        parts.append(receiver)
    if str(row.get("recovery_min_apply_delay") or "").strip() not in ("", "0"):
        parts.append("本机设了有意延迟回放 recovery_min_apply_delay=%s" % row.get("recovery_min_apply_delay"))
    return ({"source": STANDBY_SOURCE, "category": "replication", "metric": STANDBY_METRIC, "value": gap,
             "objects": (STANDBY_OBJECT,), "summary": "；".join(parts)},)


# ---------------------------------------------------------------- 主库:各备库落后分段

_SEGMENTS = (("send_lag_bytes", "发送"), ("write_lag_bytes", "写入"), ("flush_lag_bytes", "落盘"),
             ("replay_lag_bytes", "回放"))
_WHERE = {"发送": "主库发送", "写入": "网络与备机写入", "落盘": "备机落盘", "回放": "备机回放"}


def _standby_line(row: Mapping[str, Any], lag: int) -> str:
    name = str(row.get("application_name") or row.get("client_addr") or "备库")
    state = "/".join(str(row.get(k)) for k in ("state", "sync_state") if row.get(k))
    head = "备库 %s（%s）共落后 %s" % (name, state, human_bytes(lag)) if state else "备库 %s 共落后 %s" % (name, human_bytes(lag))
    segs = [(label, _int(row.get(key))) for key, label in _SEGMENTS]
    known = [(label, v) for label, v in segs if v is not None]
    if lag < LAG_BYTES or not known:
        return head + ("，在阈值 %s 内" % human_bytes(LAG_BYTES) if lag < LAG_BYTES else "")
    where = max(known, key=lambda kv: kv[1])[0]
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


def _brief(query: Any) -> str:
    text = " ".join(str(query or "").split())
    return text[:QUERY_BRIEF_CHARS] + "…" if len(text) > QUERY_BRIEF_CHARS else text


def _writer_summary(top: Mapping[str, Any], qty: int, second: int, share: float, writing: Mapping[str, Any]) -> str:
    who = "，".join(str(top.get(k)) for k in ("application_name", "usename") if str(top.get(k) or "").strip())
    sid = str(top.get("unique_sql_id") or "").strip()
    text = "当前事务 xlog 用量最大的会话 pid=%s%s：%s，第二名只有 %s；该会话的写入造成本次取到的会话当前事务日志用量的 %.1f%%" % (
        top.get("pid"), "（%s）" % who if who else "", human_bytes(qty), human_bytes(second), share)
    age = as_float(writing.get("query_age_s"), -1.0) if writing else -1.0
    query = _brief((writing or {}).get("query") or top.get("query"))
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
                        clock: Callable[[], float]) -> Tuple[Dict[str, Any], ...]:
    if clock() + WAL_SAMPLE_S + 1.0 >= deadline:
        skipped.append("%s:首诊剩余时间不够隔 %.0f 秒取两次 xlog 位置，日志生成速度没测" % (POSITION_SCRIPT, WAL_SAMPLE_S))
        return ()
    first = _position(runner)
    xlog = safe_run(runner, XLOG_SESSION_SCRIPT, {"limit": WRITER_LIMIT})
    writers = safe_run(runner, WRITE_SESSION_SCRIPT, {"limit": WRITER_LIMIT})
    skipped.extend(format_unavailable([r for r in (xlog, writers) if not r.ok]))
    _sleep(WAL_SAMPLE_S)
    second = _position(runner)
    return (*rate_evidence(first, second),
            *writer_evidence(xlog.rows if xlog.ok else (), writers.rows if writers.ok else ()))


def observe(runner: Any, raw: Mapping[str, Any], *, deadline: float, skipped: List[str],
            clock: Callable[[], float] = time.monotonic) -> Tuple[Dict[str, Any], ...]:
    """返回复制一路的证据(TriageEvidence 的字段):备库回放落后;主库各备库落后分段,有备库超阈值时再加日志来源。"""
    found = [*standby_evidence(_rows(raw, STANDBY_SCRIPT))]
    lag = lag_evidence(_rows(raw, PRIMARY_SCRIPT))
    found.extend(lag)
    if lag and lag[0]["value"] >= LAG_BYTES:
        found.extend(_sources_on_primary(runner, deadline, skipped, clock))
    return tuple(found)


def candidate_kind(item: Any, question: str) -> str:
    """这条证据能当哪种候选:standby / writer / ""。"""
    if item.source == STANDBY_SOURCE and item.metric == STANDBY_METRIC and standby_candidate_wanted(question):
        return "standby" if isinstance(item.value, int) and item.value >= LAG_BYTES else ""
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
