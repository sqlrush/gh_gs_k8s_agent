"""首诊里此刻仍在执行的长语句:实例动态内存冲高时按所在会话占的内存认(v1.7.0)。

**为什么要有。** running_sql 按「几次采样里有几次在等磁盘读写」认长语句(过半才算以读盘为主)。等待构成是 CPU
与读盘各一半上下的会话(大哈希连接一边扫表一边建哈希表就是这样),三五次采样落在哪边全凭运气:同一个现场
连跑几次,这条候选时有时无,还会捎带上同样一半一半的批量语句。内存冲高的现场里,真正要找的是哪条语句占着内存,
等待构成本来就不是判据。

**怎么认(不加白名单脚本)。** 首轮会话采样里有长语句(门槛同 running_sql)、且这次问的是此刻时:
  1. 读一次实例内存(memanalyze.instance,与首诊动态内存峰值同一条):动态内存已用 / 上限到 HIGH_PCT(gaussdb-memanalyze
     的告警档)才算冲高;不到、取不到都交回 running_sql 照旧按读盘认;
  2. 冲高时取会话内存(memanalyze.session,dbe_perf.session_memory,与 gaussdb-memanalyze 同一条),按 sessid 的尾号
     对上长语句的会话(sessionid,取不到再按 pid);此刻已用达到单会话大户门槛 HOG_MB(gaussdb-memanalyze 的
     MEM_SESSION_HOG 同档)的长语句记一条证据、给一个候选,带 pid、语句编号、已执行时长、此刻占用与占动态内存的比例;
  3. 冲高时不再按读盘认长语句(不跟采),另记一条动态内存使用率作上下文;会话内存取不到时不出长语句候选,降级写明。
每一步都是一次读数,不靠采样比例,同一现场多次结果一致。

**处置。** 确认可中断后由应用侧取消,写法与优先级都同 running_sql 的长语句止血(P0、需人工执行、待审批):
这里只改「怎么认出这条长语句」,不改处置的优先级(诊断回答的止血结构、巡检定级都由它得出)。
"""
from __future__ import annotations

import re
import time
from typing import Any, Callable, Dict, List, Mapping, Optional, Sequence, Tuple

from ..grmp.safe_call import format_unavailable, safe_run
from .. import jobstop
from . import running_sql
from .dispatch import _extract_sql_objects
from .winprobe import MEM_SCRIPT as INSTANCE_SCRIPT

SESSION_SCRIPT = "memanalyze.session"
SESSION_LIMIT = 50
SOURCE = "triage.running_mem"
METRIC = "running_sql_mem"                 # 长语句所在会话占着大量动态内存
PRESSURE_METRIC = "dynamic_memory_pct"
# 与 gaussdb-memanalyze thresholds 同档(单测核对):动态内存使用率告警档、单会话大户门槛
HIGH_PCT = 80.0
HOG_MB = 1024.0
MAX_ITEMS = running_sql.MAX_ITEMS
MIN_LEFT_S = 1.0
CANDIDATE_TITLE = "长时间执行的语句占着大量动态内存"
BASIS = "实例动态内存使用率已过告警档，该语句仍在执行，所在会话此刻占用的内存达到单会话大户门槛。"
CANCEL_VERIFY = "该会话的语句已结束，会话占用的内存随之释放，动态内存使用率回落到告警档以下。"
# 止血只写取消;取消后 1 分钟内不退出再断开会话,走人工后备(knowledge.manual_fallback,只作说明、紧跟止血交代),
# 不写进处置正文 —— 证据门要求「断开会话」单列结束会话且已取得审批
FALLBACK_CONDITION = "取消该查询后 1 分钟内会话仍不退出"
FALLBACK_OPERATION = "人工断开该会话"
FALLBACK_CONSEQUENCE = "这次执行的结果作废，会话占着的内存随之释放"
# 根治(改语句,应用侧):即席查询的内存上限、改写查询、换到备库或走上线审核;参数名不点名(清单外参数不作建议)
ROOTFIX_TEXT = ("给这类即席查询设内存上限（资源池），改写语句 %s（如补上缺失的关联条件，避免大哈希连接），"
                "或放到备库执行、走上线审核。")
ROOTFIX_VERIFY = "同类查询再执行时，所在会话的内存不再达到单会话大户门槛，动态内存使用率不再过告警档。"
ROOTFIX_RISK = "设了内存上限后，超限的查询会报错退出，需要应用侧处理报错；放到备库执行会读到备库的复制延迟。"


def cancel_text(item: Any) -> str:
    """止血:确认可以中断后,由应用侧先取消这条查询(断开会话是人工后备,不写进这里)。"""
    sid = item.objects[1] if len(item.objects) > 1 and str(item.objects[1]).isdigit() else ""
    if jobstop.is_job_session(running_sql.app_name(item)):   # 定时作业:先停作业、再取消,两步都要做(v1.7.3)
        return jobstop.steps_text("pid=%s%s" % (item.objects[0], "，语句 " + sid if sid else ""),
                                  _query(item), canceller="应用侧") + "。"
    return "请%s确认这次执行可以中断后，由应用侧先取消会话 pid=%s 正在执行的%s。" % (
        running_sql.owner(item), item.objects[0], "语句 " + sid if sid else "这条查询")


def _query(item: Any) -> str:
    """证据摘要里会话正在执行的语句(取被调用的过程名用);没有就空串。"""
    summary = str(getattr(item, "summary", "") or "")
    found = re.search(r"(?:call|exec(?:ute)?)\s+[a-z_][\w$]*(?:\.[a-z_][\w$]*){1,2}\s*\(", summary, re.I)
    return found.group(0) if found else ""


def rootfix_text(item: Any) -> str:
    sid = item.objects[1] if len(item.objects) > 1 and str(item.objects[1]).isdigit() else "这条查询"
    return ROOTFIX_TEXT % sid


def _mb(value: Any) -> Optional[float]:
    try:
        return float(str(value).strip())
    except (TypeError, ValueError):
        return None


def _gb(mb: float) -> str:
    return "%.1f GB" % (mb / 1024.0) if mb >= 1024.0 else "%.0f MB" % mb


def instance_usage(rows: Sequence[Mapping[str, Any]]) -> Optional[Tuple[float, float]]:
    """(动态内存已用 MB, 上限 MB);读不出时 None。"""
    mem = {str(r.get("memorytype") or "").strip().lower(): _mb(r.get("memorymbytes")) for r in rows}
    used, limit = mem.get("dynamic_used_memory"), mem.get("max_dynamic_memory")
    return (used, limit) if used is not None and limit else None


def _session_used(rows: Sequence[Mapping[str, Any]]) -> Dict[str, Tuple[float, float]]:
    """sessid 的尾号(会话号或线程号)→ (此刻已用 MB, 峰值 MB)。已用为负的行计数失真,不要。"""
    out: Dict[str, Tuple[float, float]] = {}
    for r in rows:
        used, peak = _mb(r.get("used_mem")), _mb(r.get("peak_mem"))
        key = str(r.get("sessid") or "").strip().rsplit(".", 1)[-1]
        if key and used is not None and used >= 0:
            out = {**out, key: (used, peak if peak is not None else used)}
    return out


def _sql_id(row: Mapping[str, Any]) -> str:
    sid = str(row.get("unique_sql_id") or "").strip()
    return "" if sid in ("", "0") else sid


def _secs(row: Mapping[str, Any]) -> int:
    value = _mb(row.get("query_sec"))
    return int(value) if value is not None else 0


def _fact(row: Mapping[str, Any], used: float, peak: float, dyn: Tuple[float, float]) -> Dict[str, Any]:
    who = "，".join(str(row.get(k)) for k in ("app_name", "usename") if str(row.get(k) or "").strip())
    sid = _sql_id(row)
    query = " ".join(str(row.get("query_sample") or "").split())[:running_sql.QUERY_BRIEF_CHARS]
    share = used * 100.0 / dyn[0] if dyn[0] > 0 else 0.0
    points = used * 100.0 / dyn[1]
    # 「造成」那半句是读数相减:动态内存使用率里有多少个百分点是这个会话占的,不算它还剩多少
    summary = ("会话 pid=%s%s的语句%s已执行 %d 秒仍未结束（长语句门槛 %d 秒），所在会话此刻占用内存 %s（峰值 %s，"
               "单会话大户门槛 %s），占动态内存已用 %s 的 %.1f%%：动态内存使用率 %.1f%% 中有 %.1f 个百分点由该会话造成"
               "（不算它只有 %.1f%%）") % (
        row.get("pid"), "（%s）" % who if who else " ", " %s " % sid if sid else "", _secs(row),
        running_sql.RUNNING_SQL_NOTICE_S, _gb(used), _gb(peak), _gb(HOG_MB), _gb(dyn[0]), share,
        dyn[0] * 100.0 / dyn[1], points, max(0.0, dyn[0] - used) * 100.0 / dyn[1])
    objects = tuple(x for x in (str(row.get("pid") or ""), sid) if x)
    return {"source": SOURCE, "category": "sql", "metric": METRIC, "value": round(used, 1),
            "contribution_pct": round(share, 1), "summary": summary + ("，语句 " + query if query else ""),
            "objects": objects + tuple(o for o in _extract_sql_objects(query) if o not in objects)}


def _pressure_fact(dyn: Tuple[float, float]) -> Dict[str, Any]:
    pct = dyn[0] * 100.0 / dyn[1]
    summary = ("动态内存使用率 %.1f%%（dynamic_used_memory %.0f MB / max_dynamic_memory %.0f MB），已过告警档 %.0f%%："
               "此刻仍在执行的长语句按所在会话占用的内存认，不按等待事件认") % (pct, dyn[0], dyn[1], HIGH_PCT)
    return {"source": SOURCE, "category": "memory", "metric": PRESSURE_METRIC, "value": round(pct, 1),
            "summary": summary}


def _hogs(picked: Sequence[Mapping[str, Any]], used: Mapping[str, Tuple[float, float]], dyn) -> List[Dict[str, Any]]:
    found = []
    for row in picked:
        hit = used.get(str(row.get("sessionid") or "").strip()) or used.get(str(row.get("pid") or "").strip())
        if hit and hit[0] >= HOG_MB:
            found.append((hit, row))
    found.sort(key=lambda pair: -pair[0][0])
    return [_fact(row, hit[0], hit[1], dyn) for hit, row in found[:MAX_ITEMS]]


def observe(runner: Any, first_rows: Sequence[Mapping[str, Any]], *, deadline: float,
            clock: Callable[[], float] = time.monotonic) -> Tuple[Optional[Tuple[Dict[str, Any], ...]], List[str]]:
    """(证据字段, 单项降级说明)。证据字段为 None 表示没有冲高(或判不了),调用方照旧按读盘认长语句。"""
    picked = running_sql.long_running(first_rows)
    if not picked or deadline - clock() < MIN_LEFT_S:
        return None, []
    inst = safe_run(runner, INSTANCE_SCRIPT, {})
    dyn = instance_usage(inst.rows) if inst.ok else None
    if dyn is None or dyn[0] * 100.0 < HIGH_PCT * dyn[1]:
        return None, list(format_unavailable([inst]))
    sess = safe_run(runner, SESSION_SCRIPT, {"limit": SESSION_LIMIT})
    if not sess.ok:
        return (_pressure_fact(dyn),), list(format_unavailable([sess]))
    # 长语句那几条排前(候选在前、上下文在后,回执与按来源取编号都先碰到语句那条)
    return (*_hogs(picked, _session_used(sess.rows), dyn), _pressure_fact(dyn)), []
