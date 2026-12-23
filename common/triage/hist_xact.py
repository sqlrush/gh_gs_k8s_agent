"""首诊和时段体检共用的长事务采样口径。"""
from __future__ import annotations

import datetime as dt
import re
from dataclasses import dataclass
from typing import Optional

from .. import session
from ..wl import runcache, settings
from ..grmp.safe_call import safe_run
from ..grmp import stale
from . import reltime

SCRIPT = "health.hist_long_xact"
DEFAULT_SECONDS = 300
_MAX_DETAIL = 20
_DURATION = re.compile(r"(?:超过|大于|至少|不低于|持续|满|>=?|≥)?\s*(\d+(?:\.\d+)?)\s*(小时|分钟|秒钟?|分)(?:以上)?")
_SCALES = {"小时": 3600, "分钟": 60, "分": 60, "秒": 1, "秒钟": 1}


@dataclass(frozen=True)
class History:
    summary: str
    count: Optional[int] = None
    details: tuple = ()


def requested(text: str) -> bool:
    return bool(re.search(r"长事务|长时间事务|事务.{0,10}(?:持续|超过|多久|分钟|小时)|(?:分钟|小时|秒)(?:以上)?的?事务", text))


def normalize_day(query, begin, end, now):
    """仅修正把昨日全天手填成闭区间的情形。自定义边界保持原样。"""
    if requested(query) and "同期" not in query and end.endswith("23:59:59"):
        first, stop = reltime.yesterday_window(query, now)
        if first and begin == first and end == str(dt.datetime.fromisoformat(stop) - dt.timedelta(seconds=1)):
            return first, stop
    return begin, end


def seconds(text: str) -> int:
    for match in _DURATION.finditer(text):
        if text[match.end():].lstrip().startswith(("前", "内", "后")):
            continue
        if re.search(r"(?:最近|过去|近)\s*$", text[:match.start()]):
            continue
        duration = float(match[1]) * _SCALES[match[2]]
        if 0 < duration <= 2147483647:
            return max(1, int(duration))
    return DEFAULT_SECONDS


def collect(runner, begin: dt.datetime, end: dt.datetime, threshold: int, limit: int) -> History:
    client = getattr(runner, "client", None)
    db = getattr(client, "target_db", "") or ""
    if db and not re.fullmatch(r"[A-Za-z_][A-Za-z0-9_$]*", db):
        return History("目标库名无法安全传给采样脚本，无法判断历史长事务。")
    if end <= begin or threshold <= 0:
        return History("时间范围或阈值无效，无法判断历史长事务。")
    label = ("库「%s」" % db if db else "实例全部库") + " %s 至 %s（不含终点）" % (begin, end)
    params = {"begin_time": str(begin), "end_time": str(end), "datname": db,
              "threshold_s": threshold, "limit": max(1, min(limit, _MAX_DETAIL))}
    scope = runcache.reading_scope(session.selected() or "", getattr(client, "data_ip", "") or "")
    key = {k: str(v) for k, v in params.items()}
    if scope:
        cfg = settings.load()
        key.update(mode=cfg.effective_mode, max_rows=str(cfg.max_rows), budget=str(cfg.budget))
    cached = runcache.load(scope, SCRIPT, SCRIPT, key) if scope else None
    if cached and cached[0]:
        data = cached[0][0]
        try:
            count = None if data["count"] is None else int(data["count"])
            return History("复用本次提问的历史汇总。" + data["summary"], count,
                           tuple(tuple(row) for row in data["details"]))
        except (KeyError, TypeError, ValueError, OverflowError):
            pass
    source = runner if isinstance(runner, stale.Guard) else stale.Guard(runner)
    result = safe_run(source, SCRIPT, params)
    if not result.ok:
        if db and result.stale_finding and result.stale_finding.kind == stale.MISSING:
            return _legacy(runner, label, db, begin, end, threshold, params["limit"], scope, key)
        return History("%s，汇总未取到，无法判断长事务。%s" % (label, result.reason))
    if not result.rows:
        return History(label + "，没有有效的采样汇总，无法判断是否有长事务。")
    header = result.rows[0]
    try:
        if int(header["database_found"]) <= 0:
            return History(label + "，数据库目录中未找到对应库，无法判断历史长事务。")
        points = int(header["sample_points"])
        if points <= 0:
            return History(label + "，没有落表采样，无法判断是否有长事务。")
        covered, count = int(header["covered_minutes"]), int(header["matched"])
        details = tuple((str(row.get("node_id") or "—"), str(row["session_id"]), str(row["started"]),
                         str(row["last_seen"]), str(int(row["age_seconds"]))) for row in result.rows if row.get("session_id"))
        if count < len(details) or covered < 1 or not header["first_sample"] or not header["last_sample"]:
            raise ValueError
    except (KeyError, TypeError, ValueError, OverflowError):
        return History(label + "，采样汇总缺列或数值异常，无法判断是否有长事务。")
    minutes = int(((end - begin.replace(second=0, microsecond=0)).total_seconds() + 59) // 60)
    info = "%s，达到或超过 %d 秒，采样确认 %d 笔长事务" % (label, threshold, count)
    if details:
        _, sid, started, seen, age = details[0]
        info += "，最长一笔会话 %s 从 %s 到 %s 至少 %s 秒" % (sid, started, seen, age)
    if count > len(details):
        info += "，明细只列 %d 笔" % len(details)
    info += "。落表采样 %d 个时刻，覆盖 %d/%d 个分钟，首末样本 %s 至 %s。" % (
        points, covered, minutes, header["first_sample"], header["last_sample"])
    if covered < minutes:
        info += "部分分钟未覆盖，不能排除遗漏。"
    elif not count:
        info += "只代表已落表采样，不能排除采样间隙的事务。"
    info += "末次样本不代表事务结束，事务时长是下限，不能推算空闲时长。"
    return _save(scope, key, History(info, count, details))


def _save(scope, key, result):
    """仅复用本次已验证的汇总。不持久化原始采样中的语句和客户端信息。"""
    if scope:
        data = dict(summary=result.summary, count=result.count, details=result.details)
        runcache.save(scope, SCRIPT, SCRIPT, key, [data], dt.datetime.now().isoformat(timespec="seconds"))
    return result


def _timestamp(raw):
    try:
        return dt.datetime.fromisoformat(str(raw)[:19])
    except ValueError:
        return None


def _legacy(runner, label, db, begin, end, threshold, limit, scope, cache_key):
    """旧版只按已核实的库号看有限片段。仅汇总正向命中，未命中保持未知。"""
    from ..wl import supplement
    prefix = "%s，%s 未登记，建议补登记。" % (label, SCRIPT)
    lookup = supplement.database_ids(runner)
    if lookup.rows is None:
        return History(prefix + lookup.note + "。无法判断历史长事务。")
    ids = [str(r.get("datid")) for r in lookup.rows if r.get("datname") == db]
    if len(ids) != 1 or not ids[0].isdigit() or lookup.note:
        return History(prefix + "未唯一核实目标库编号，无法按库回看。")
    cursor, notes, latest = begin, [], {}
    # 每段调用前用同一份预算再检查。最多看一个自然日，不能无界循环。
    for _ in range(12):
        if cursor >= end:
            break
        stop = min(cursor + dt.timedelta(hours=2), end)
        batch = supplement.asp_window(runner, str(cursor), str(stop))
        if batch.rows is None:
            notes.append("%s 到 %s 未取得数据，%s" % (cursor, stop, batch.note))
            cursor_unrequested = stop if batch.attempted else cursor
            break
        seen = []
        for row in batch.rows:
            sample = _timestamp(row.get("sample_time"))
            if sample is None or not cursor <= sample < stop:
                continue
            seen.append(sample)
            if str(row.get("databaseid")) != ids[0] or str(row.get("client_port") or "").lower() in ("", "null"):
                continue
            started = _timestamp(row.get("xact_start_time"))
            session_start = str(row.get("start_time") or "")
            sid = str(row.get("sessionid") or "")
            if not started or not session_start or not sid or (sample - started).total_seconds() < threshold:
                continue
            key = (str(row.get("cn_id") or "—"), sid, session_start, started)
            latest[key] = max(latest.get(key, sample), sample)
        span = "样本 %s 至 %s" % (min(seen), max(seen)) if seen else "无可用样本"
        notes.append("%s 到 %s，%s%s" % (cursor, stop, span, batch.note))
        cursor = stop
    else:
        cursor_unrequested = cursor
    if cursor < end and cursor_unrequested < end:
        notes.append("%s 到 %s 未请求" % (cursor_unrequested, end))
    details = [(node, sid, str(started), str(sample), str(int((sample - started).total_seconds())))
               for (node, sid, _, started), sample in latest.items()]
    details.sort(key=lambda r: -int(r[-1]))
    if cursor == begin:
        return History(prefix + "没有取到可用的采样区段，无法判断长事务。" + "；".join(notes))
    summary = prefix + "按 adhoc.database 核实库号 %s，adhoc.asp_window 局部采样，阈值为达到或超过 %d 秒。" % (ids[0], threshold)
    if details:
        summary += "至少命中 %d 笔，最长一笔会话 %s 至少 %s 秒。" % (len(details), details[0][1], details[0][-1])
    else:
        summary += "局部未确认命中。"
    summary += "不能据此判断全天总数或排除遗漏。每段最多 2 小时、1,000 行。" + "；".join(notes)
    result = History(summary, len(details) or None, tuple(details[:limit]))
    return _save(scope, cache_key, result) if cursor > begin else result


def review_windows(data: History, threshold: int) -> str:
    """每笔独立复核。采样年龄按整秒向下取整，等于阈值时不能推断严格超过。"""
    if not data.details:
        return data.summary
    strict = sum(int(row[-1]) > threshold for row in data.details)
    bounds = "明细中能确认严格超过 %d 秒的有 %d 笔。" % (threshold, strict)
    if strict < len(data.details):
        bounds += "下限等于阈值的只能说达到。"
    windows = ["节点 %s 会话 %s 从 %s 至末次采到 %s，至少 %s 秒" % row for row in data.details]
    return data.summary + bounds + "逐笔复核时段：" + "；".join(windows) + "。"
