"""拐点定位(设计 §3.4、§3.7 第 3、5 条):这段时间里异常从什么时候开始、是突增还是渐变。

库内与平台各定一个拐点,判定规则共用 common/triage/time_model.bucket_onset(首诊补分钟级拐点也用它),不另写一套:
  · 两边都有、相差在容差内:起点确认,取库内时刻(证据时间统一按数据库时钟);
  · 两边都有、对不上:两个时刻都给,basis 写明各自依据;
  · 只有一边有:用这一边,basis 写明另一边为什么没有(平台未开通、没有发作……);
  · 都没有:found=False,basis「这段时间没有明显发作，按此刻状态 + 累计增量巡检」。
「明显发作」= 形状是突增 / 渐变 / 周期,峰值至少是基线的 MIN_RATIO 倍,且峰值越过这条序列的下限(onset_series 的 FLOOR_*)。
多条序列都有发作时取最早的那个 —— 拐点定位要的是「最先偏离」,不是「偏离最大」。
"""
from __future__ import annotations

import dataclasses
import datetime as _dt
import re
import time
from typing import Any, Optional, Sequence, Tuple

from ..grmp.safe_call import format_unavailable, safe_run
from ..triage import time_model, window_sql, winsnap
from . import facts as F
from . import metric_units, onset_platform, onset_series
from .onset_series import Series

MIN_RATIO = 1.5
AGREE_MIN_S = 120.0          # 两侧拐点相差不超过这么多秒算一致(分钟桶 + 平台采集周期的错位)
AGREE_INTERVALS = 2          # 平台采集周期较长时,按两个周期放宽
SHAPES_FOUND = ("sudden", "gradual", "periodic")
SHAPE_TEXT = {"sudden": "突增", "gradual": "渐变", "periodic": "周期性", "steady": "平稳", "unknown": "样本不足"}
NO_ONSET = "这段时间没有明显发作，按此刻状态 + 累计增量巡检"
_TS = "%Y-%m-%d %H:%M:%S"
_clock = time.monotonic       # 核对换计划那几次取数共用的时钟(单测替换)
# 执行用户写进依据与潜在根因标题:不带空白与句中标点(否则断句),不超过库里标识符的长度
_USER_NAME = re.compile(r"[^\s，；：。（）()]{1,63}")
NO_USER = "语句统计视图里没有它的执行用户"
NO_TIME = "时限已用完"


@dataclasses.dataclass(frozen=True)
class Onset:
    found: bool
    db_at: str
    platform_at: str
    agree: Optional[bool]
    shape: str
    basis: str
    facts: Tuple[F.Fact, ...]


@dataclasses.dataclass(frozen=True)
class Hit:
    series: Series
    shape: str
    at: str
    ratio: float
    base: float
    peak: float


def detect_onset(runner: Any, mgmt: Any, window_start: str, window_end: str, focus: Sequence[str] = ()) -> Onset:
    """window_start / window_end 是数据库时钟 'YYYY-MM-DD HH:MM:SS';mgmt 为 None 时只看库内。"""
    _parse_window(window_start, window_end)
    metrics = onset_platform.metrics_for(focus)       # focus 写错先报错,不白跑取数
    db = onset_series.collect(runner, window_start, window_end)
    plat_res = onset_platform.fetch(mgmt, window_start, window_end, metrics)
    db_hit = earliest(hits(db.series))
    units = metric_units.platform_units(mgmt) if plat_res is not None and plat_res.ok else None
    plat_hit = earliest(hits(onset_platform.series_of(plat_res, units)))
    plat_note = onset_platform.unavailable_note(plat_res)
    if db_hit is None and plat_hit is None:
        return _none(db, plat_note)
    agree = _agree(db_hit, plat_hit, onset_platform.interval_of(plat_res))
    shape = (db_hit or plat_hit).shape
    found_facts = tuple(f for f in (_hit_fact(db_hit, "库内"), _hit_fact(plat_hit, "平台监控")) if f is not None)
    leaders = _leader_facts(db, db_hit)
    shifted, tail = _shift_facts(runner, db, db_hit, leaders, window_end)
    return Onset(True, db_hit.at if db_hit else "", plat_hit.at if plat_hit else "", agree, shape,
                 _basis(db_hit, plat_hit, agree, plat_note, db.notes) + tail, found_facts + leaders + shifted)


def hits(series: Sequence[Series]) -> Tuple[Hit, ...]:
    """每条序列的拐点判定,只留明显发作的。"""
    out = []
    for s in series:
        shape, at, ratio = time_model.bucket_onset(s.points)
        vals = [v for _, v in s.points]
        if shape not in SHAPES_FOUND or ratio < MIN_RATIO or not at or not vals or max(vals) < s.floor:
            continue
        before = [v for t, v in s.points if t < at]
        base = round(sum(before) / len(before), 2) if before else 0.0
        out.append(Hit(s, shape, at, ratio, base, round(max(vals), 2)))
    return tuple(out)


def earliest(found: Sequence[Hit]) -> Optional[Hit]:
    """最早偏离的那个;同一时刻取倍数大的。"""
    return min(found, key=lambda h: (h.at, -h.ratio)) if found else None


def _parse_window(start: str, end: str) -> Tuple[_dt.datetime, _dt.datetime]:
    try:
        begin, finish = (_dt.datetime.strptime(str(v or ""), _TS) for v in (start, end))
    except ValueError as exc:
        raise ValueError("拐点定位的时间窗须为数据库时钟 YYYY-MM-DD HH:MM:SS,收到 %r → %r" % (start, end)) from exc
    if begin >= finish:
        raise ValueError("拐点定位的时间窗起点须早于终点,收到 %s → %s" % (start, end))
    return begin, finish


def _agree(db_hit: Optional[Hit], plat_hit: Optional[Hit], interval_s: float) -> Optional[bool]:
    if db_hit is None or plat_hit is None:
        return None
    tolerance = max(AGREE_MIN_S, AGREE_INTERVALS * interval_s)
    return abs(_seconds_between(db_hit.at, plat_hit.at)) <= tolerance


def _seconds_between(a: str, b: str) -> float:
    return (_dt.datetime.strptime(a[:19], _TS) - _dt.datetime.strptime(b[:19], _TS)).total_seconds()


def _describe(h: Hit) -> str:
    """「由约 X 升到 Y(形状,倍数)」,接序列最后一个点(时段末)的读数:冲高回没回落、此刻是多少,写作时照抄。"""
    where = "节点 %s 的" % h.series.node if h.series.node else ""
    unit = h.series.unit
    head = "%s%s由约 %s%s 升到 %s%s(%s,峰值为基线 %s 倍)" % (
        where, h.series.label, h.base, unit, h.peak, unit, SHAPE_TEXT.get(h.shape, h.shape), h.ratio)
    last = h.series.points[-1] if h.series.points else None
    return head + ("，时段末（%s）%s%s" % (str(last[0])[11:16], round(float(last[1]), 2), unit) if last else "")


def _basis(db_hit: Optional[Hit], plat_hit: Optional[Hit], agree: Optional[bool], plat_note: str,
           db_notes: Tuple[str, ...]) -> str:
    if agree:
        gap = abs(_seconds_between(db_hit.at, plat_hit.at))
        text = "库内与平台两侧拐点一致(相差 %d 秒),起点按库内时刻 %s:库内%s;平台%s" % (
            gap, db_hit.at, _describe(db_hit), _describe(plat_hit))
    elif agree is False:
        # 只写两个起点的事实;「两个时刻都写上、先变的一侧更可能是起因」是写作要求(evidence/inspect_writing.SPLIT_ONSET_LINE)
        text = "库内和平台的起点对不上:库内 %s(%s),平台 %s(%s)" % (
            db_hit.at, _describe(db_hit), plat_hit.at, _describe(plat_hit))
    elif db_hit is not None:
        why = plat_note or "平台监控曲线在这段时间没有明显发作"
        text = "库内拐点 %s:%s。%s" % (db_hit.at, _describe(db_hit), why)
    else:
        text = "平台拐点 %s:%s。库内序列没有明显发作%s" % (
            plat_hit.at, _describe(plat_hit), _notes_tail(db_notes))
    return text


def _notes_tail(notes: Tuple[str, ...]) -> str:
    return "(%s)" % ";".join(notes) if notes else ""


def _none(db: onset_series.DbSeries, plat_note: str) -> Onset:
    """两边都没有明显发作。有可看的序列时记一条「看过、没有发作」的事实(排除项也是证据);一条都没取到时形状记 unknown。"""
    extra = [n for n in (plat_note,) + db.notes if n]
    basis = NO_ONSET + ("。说明:%s" % ";".join(extra) if extra else "")
    checked = tuple(s for s in db.series if len(s.points) >= winsnap.MIN_ONSET_POINTS)
    if not checked:
        return Onset(False, "", "", None, "unknown", basis, ())
    names = "、".join(dict.fromkeys(s.label for s in checked))
    fact = F.Fact(checked[0].source, "这段时间库内序列(%s)都没有明显发作" % names, F.SLOT_TIME,
                  values={"series": [s.key for s in checked]})
    return Onset(False, "", "", None, "steady", basis, (fact,))



def _hit_fact(h: Optional[Hit], side: str) -> Optional[F.Fact]:
    if h is None:
        return None
    return F.Fact(h.series.source, "%s拐点 %s:%s" % (side, h.at, _describe(h)), F.SLOT_TIME, at=h.at[:19],
                  values={"series": h.series.key, "node": h.series.node, "shape": h.shape, "ratio": h.ratio,
                          "base": h.base, "peak": h.peak})


def _leader_facts(db: onset_series.DbSeries, db_hit: Optional[Hit]) -> Tuple[F.Fact, ...]:
    """拐点前后先冒出来的等待事件与语句(只在库内有拐点、且是分钟级序列时做)。"""
    if db_hit is None or db_hit.series.script not in (onset_series.ASP_WAIT, onset_series.STMT_HIST):
        return ()
    minutes = sorted({m for pts in db.waits.values() for m in pts} | {m for pts in db.sqls.values() for m in pts})
    out = []
    wait = onset_series.leader(db.waits, db_hit.at, minutes)
    if wait is not None:
        name = "在 CPU 上(没有等待事件)" if wait[0] == onset_series.CPU_EVENT else "等待事件 %s" % wait[0]
        out.append(F.Fact("sql:" + onset_series.ASP_WAIT, "拐点后涨得最多的是%s:平均活跃会话 %s → %s 个" % (
            name, wait[1], wait[2]), F.SLOT_PHENOMENON, at=db_hit.at[:19],
            values={"wait_event": wait[0], "before": wait[1], "after": wait[2]}))
    sql = onset_series.leader(db.sqls, db_hit.at, minutes)
    if sql is not None:
        text = db.sql_text.get(sql[0], "")
        out.append(F.Fact("sql:" + onset_series.ASP_SQL, "拐点后涨得最多的语句 %s%s:平均活跃会话 %s → %s 个" % (
            sql[0], "(%s)" % text if text else "", sql[1], sql[2]), F.SLOT_SCOPE, at=db_hit.at[:19],
            values={"sql_id": sql[0], "before": sql[1], "after": sql[2]}))
    return tuple(out)


# ---------------------------------------------------------------- 已结束的冲高:主导语句换计划的核对(v1.7.0)

def _ended(h: Optional[Hit], db: Optional[onset_series.DbSeries] = None) -> bool:
    """冲高之后已经回落:最后一个点不到基线的 MIN_RATIO 倍(与「明显发作」同一倍数)。分钟级活跃会话那条有发作时按它看
    (它直接反映冲高还在不在);拐点有时按「每分钟记下的语句总耗时」定,那条序列在长语句跑完时才记账,末尾不一定回落。"""
    asp = next((x for x in hits(db.series) if x.series.script == onset_series.ASP_WAIT), None) if db is not None else None
    h = asp or h
    return h is not None and bool(h.series.points) and h.series.points[-1][1] < h.base * MIN_RATIO


def _shift_facts(runner: Any, db: onset_series.DbSeries, db_hit: Optional[Hit], leaders: Sequence[F.Fact],
                 window_end: str) -> Tuple[Tuple[F.Fact, ...], str]:
    """冲高已结束、找得到拐点后涨得最多的语句时,用首诊的 window_sql.check_statement 只核对这一条:换了计划又单次变慢
    才记事实(变化槽,库内来源);依据末尾接一句短的(回执头与台账标记都用依据,不接整段摘要)。
    取数:执行历史一次,成立时所读表的统计新鲜度与目录行数各一次、这条语句的执行用户一次,共用 window_sql.FOLLOW_S 秒。"""
    sql = next((f for f in leaders if f.source == "sql:" + onset_series.ASP_SQL), None)
    if sql is None or not _ended(db_hit, db) or not str(sql.values.get("sql_id", "")).lstrip("-").isdigit():
        return (), ""
    sid = str(sql.values["sql_id"])
    lead = window_sql.Leader(sid, float(sql.values.get("before") or 0.0), float(sql.values.get("after") or 0.0),
                             db.sql_text.get(sid, ""))
    deadline = _clock() + window_sql.FOLLOW_S
    found, notes = window_sql.check_statement(runner, lead, db_hit.at[:19], window_end, deadline=deadline, clock=_clock)
    if not found:
        return (), ("（没核对成语句 %s 的执行历史：%s）" % (sid, "；".join(notes)) if notes else "")
    shift = found[0]
    # values 里的 objects 记成台账条目的对象(factlog.item_of):提交块按潜在根因预填时,证据门据此认出所指语句与表
    facts = (F.Fact("sql:" + window_sql.HISTORY_SCRIPT, shift.summary, F.SLOT_CHANGE, at=db_hit.at[:19],
                    values={"sql_id": sid, "during_ms": shift.value, "before_ms": shift.baseline,
                            "tables": list(shift.objects[1:]), "objects": list(shift.objects)}),
             *(F.Fact("sql:" + window_sql.FRESH_SCRIPT, f.summary, F.SLOT_CHANGE, at=db_hit.at[:19],
                      values={"sql_id": sid, "table": f.objects[0], "live_tuples": f.value, "reltuples": f.baseline,
                              "stale": f.metric == window_sql.STATS_STALE_METRIC, "objects": list(f.objects)})
               for f in found[1:]))
    ratio = shift.value / shift.baseline if shift.baseline else 0.0
    # 不给库名(按 postgres 登录)时业务表的统计取不到:只说台账里真有的
    seen = "执行历史与所读表的统计" if len(facts) > 1 else "执行历史"
    user, why = _statement_user(runner, sid, deadline)
    if user:
        facts += (F.Fact(window_sql.USER_SOURCE, "语句 %s 的执行用户 %s" % (sid, user), F.SLOT_SCOPE, at=db_hit.at[:19],
                         values={"sql_id": sid, "user_name": user, "objects": [sid, user]}),)
    who = "%s（执行用户 %s）" % (sid, user) if user else sid + " "
    return facts, "；拐点后涨得最多的语句 %s换了执行计划，单次平均为此前的 %.1f 倍（%s见台账%s）" % (
        who, ratio, seen, "；执行用户没取到：" + why if why else "")


def _statement_user(runner: Any, sid: str, deadline: float) -> Tuple[str, str]:
    """(执行用户, 没取到的原因):按语句号取一次语句统计视图(window_sql.USER_SCRIPT,已登记)。取不到、出错、
    时限用完都不抛,只给原因写进依据。"""
    if deadline - _clock() < window_sql.MIN_LEFT_S:
        return "", NO_TIME
    res = safe_run(runner, window_sql.USER_SCRIPT, {"sid": int(sid)})
    if not res.ok:
        return "", "；".join(format_unavailable([res]))
    name = str((res.rows[0] if res.rows else {}).get("user_name") or "").strip()
    return (name, "") if _USER_NAME.fullmatch(name) else ("", NO_USER)

