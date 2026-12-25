"""「现状与趋势」三节的 markdown:`## Current Stats` / `## Trend` / `## Plan Changes`(SKILL.md 第 8 步要求照抄)。

数据与判定在 sqltrend.py;这里只排版。口径写在每节开头:哪些是实测、取自哪里、看得到多远。
"""
from __future__ import annotations

if __name__ == "__main__":  # 内部模块,不单独运行:说明该用哪个入口后退出(见 notentry.py)
    import notentry
    raise SystemExit(notentry.refuse(__file__))

import dataclasses
import datetime as _dt
from typing import List

import sqlinflight
import render
import trendhint
from sqltrend import (JUMP_MIN_MS, JUMP_RATIO, MIN_BASELINE_POINTS, PLAN_MAX, SHIFT_HOURS, TREND_DAYS,
                   HourPoint, TrendReport, HOUR_FMT, end_text, judged_any, no_record_before_jump, onset_hour, onset_span,
                   unjudged_hours)

_AROUND = 3          # 突然变慢那一小时前后各列几小时


def _ms(x: float) -> str:
    return "%.1f ms" % x if x < 1000 else "%.2f s" % (x / 1000.0)


def _t(hour: str) -> _dt.datetime:
    return _dt.datetime.strptime(hour, HOUR_FMT)


def stats_section(r: TrendReport) -> str:
    out = "## Current Stats\n\n"
    s = r.stats
    if s is None:
        return out + "> 现状数据%s\n\n" % (r.stats_note or "暂不可得。")
    out += render.table(["执行次数", "单次平均耗时", "单次最大耗时", "单次最小耗时", "所有调用累计耗时", "累计 CPU 时间", "累计数据 IO 时间"],
                        [[str(s.calls), _ms(s.avg_ms), _ms(s.max_ms), _ms(s.min_ms), _ms(s.total_ms),
                          _ms(s.cpu_ms), _ms(s.io_ms)]])
    out += "\n> 口径:dbe_perf.statement 自上次统计清零(实例重启或统计重置)以来的累计,实测值。\n"
    if s.total_ms > 0:
        share = (s.cpu_ms + s.io_ms) / s.total_ms * 100
        out += "> CPU + 数据 IO 占总耗时 %.0f%%%s\n" % (
            share, ";其余时间在等待(锁、轻量锁、排队等),不全是语句自己慢" if share < 50 else "")
    return out + "\n"


def _avg(points: List[HourPoint]) -> float:
    calls = sum(p.calls for p in points)
    return sum(p.total_ms for p in points) / calls if calls else 0.0


def _no_jump_line(r: TrendReport) -> str:
    """没找到突然变慢时怎么说:基线够数才说「没有」;执行太稀或刚开始执行(此前 24 小时点数不够)就说判不了。"""
    if not judged_any(r.points):
        return "- 执行太稀或刚开始执行(此前 24 小时不足 %d 个点),判不了突然变慢;前后对比请看本节的平均耗时与逐日表。\n" % (
            MIN_BASELINE_POINTS)
    out = "- 近 %d 天没有突然变慢的小时(判定:某小时平均 ≥ 此前 24 小时中位数的 %.0f 倍且 ≥ %.0f ms)。\n" % (
        TREND_DAYS, JUMP_RATIO, JUMP_MIN_MS)
    gaps = unjudged_hours(r.points)
    if gaps:
        out += "- 另有 %d 个小时此前 24 小时不足 %d 个点,判不了突然变慢(最近的是 %s)。\n" % (
            len(gaps), MIN_BASELINE_POINTS, gaps[-1])
    return out


def _shift_line(r: TrendReport) -> str:
    """起点只写快照区间(sqltrend.onset_span),不写「从 X 那一小时起」:小时标按结束快照取整,会把起点说晚。"""
    s = r.shift
    tail = ",到最近一小时仍未回落" if s.ongoing else ",%s 之后回落" % end_text(r, s.last_hour)
    return ("- **持续变慢**:变慢始于%s,从这一段起连续 %d 个有执行的小时平均 %s,是起点前 24 小时中位数 %s 的 %.1f 倍%s"
            "(判定:连续 ≥ %d 个小时都 ≥ 起点前中位数的 %.0f 倍,且不是每天同一时段都有的抬升;不设单小时 %.0f ms 的下限)。\n"
            % (onset_span(r, s.hour), s.hours, _ms(s.avg_ms), _ms(s.baseline_ms), s.ratio, tail,
               SHIFT_HOURS, JUMP_RATIO, JUMP_MIN_MS))


def _onset_label(r: TrendReport) -> str:
    return "突然变慢" if r.jump and r.jump.hour == onset_hour(r) else "持续变慢"


def trend_section(r: TrendReport) -> str:
    out = "## Trend\n\n"
    if not r.points:
        return out + "> 趋势%s\n\n" % (r.trend_note or "暂不可得。") + sqlinflight.trend_line(r.inflight)
    out += ("> 近 %d 天、按小时:相邻两个 WDR 快照相减得到的执行次数与平均耗时(实测)。"
            "按结束快照所在的小时分组，小时标签不代表变慢起点。快照间隔由 wdr_snapshot_interval 决定,更早的超出了快照保留期。\n\n" % TREND_DAYS)
    last = _t(r.points[-1].hour)
    recent = [p for p in r.points if _t(p.hour) > last - _dt.timedelta(hours=24)]
    before = [p for p in r.points if _t(p.hour) <= last - _dt.timedelta(hours=24)]
    if recent and before and _avg(before):
        out += "- 最近 24 小时平均 %s(%d 次);之前平均 %s(%d 次),是之前的 %.1f 倍。\n" % (
            _ms(_avg(recent)), sum(p.calls for p in recent), _ms(_avg(before)), sum(p.calls for p in before),
            _avg(recent) / _avg(before))
    if r.jump:
        out += "- **突然变慢**:变慢始于%s,这一段平均 %s,是此前 24 小时中位数 %s 的 %.1f 倍。\n" % (
            onset_span(r, r.jump.hour), _ms(r.jump.avg_ms), _ms(r.jump.baseline_ms), r.jump.ratio)
    elif not r.shift:
        out += _no_jump_line(r)
    if r.shift:
        out += _shift_line(r)
    out += sqlinflight.trend_line(r.inflight)
    out += trendhint.next_step(r)
    if r.resets:
        out += "- 计数器在 %s 前后被清零(实例重启或统计重置),跨清零的那一段不计。\n" % "、".join(r.resets)
    days: dict = {}
    for p in r.points:
        days.setdefault(p.hour[:10], []).append(p)
    rows = [[d, str(sum(p.calls for p in ps)), _ms(_avg(ps)), "%s(%s)" % (max(ps, key=lambda p: p.avg_ms).hour[11:],
                                                                         _ms(max(p.avg_ms for p in ps)))]
            for d, ps in sorted(days.items())]
    out += "\n" + render.table(["日期", "执行次数", "平均耗时", "平均最慢的一小时"], rows)
    start = onset_hour(r)
    if start:
        j = _t(start)
        near = [p for p in r.points if abs((_t(p.hour) - j).total_seconds()) <= _AROUND * 3600]
        out += "\n%s前后:\n\n" % ("突然变慢" if _onset_label(r) == "突然变慢" else "持续变慢起点")
        out += render.table(["结束快照所在小时", "起始快照", "结束快照", "执行次数", "平均耗时"],
                            [[p.hour, p.since or "未记录", p.until or "未记录", str(p.calls), _ms(p.avg_ms)]
                             for p in near])
    return out + "\n"


def _plan_block(plan: str) -> str:
    body = plan.rstrip()
    if len(body) > PLAN_MAX:
        body = body[:PLAN_MAX] + "\n…(计划更长,到大盘或重跑 explain 看全)"
    return render.code_block("", body)


def _plan_verdict(r: TrendReport) -> str:
    """计划变没变的结论。有得比才下结论:变慢之前一次都没记下、或只记下一个小时,都不说「计划没变」。"""
    start = onset_hour(r)
    if no_record_before_jump(r):
        return ("- %s(%s)之前没有记下的执行(单次耗时没到记录门槛,或早于执行历史的保留期),"
                "记下的 %d 个小时都在变慢之后,**无法比对变慢前后的计划**:变慢前没有记录,比不出计划有没有变,"
                "不能据此说计划没变,也不能据此把原因归到计划之外。"
                "变慢前后的对比请看上面 Trend 里每小时快照的平均耗时;计划可对照现在的估算计划、"
                "近期的对象变更(索引增删、统计信息),以及同一张表上其他语句的历史计划"
                "(`explain.py --sql-id <那条的 id>`,看它们当时用过的索引现在还在不在)。\n"
                % (_onset_label(r), "始于" + onset_span(r, start), len(r.history)))
    out = ""
    if not r.changes and len(r.history) < 2:
        out += "- 近 %d 天只记下了 1 个小时的执行,没有另一份计划可比,看不出计划变没变。\n" % TREND_DAYS
    elif not r.changes:
        out += "- 近 %d 天记下的 %d 个小时里,执行计划没有变过(节点结构一致)。\n" % (TREND_DAYS, len(r.history))
    if start:
        hit = trendhint.plan_change_near(r, start)
        if hit:
            out += "- **%s的时间(始于%s)与执行计划变化(%s)吻合**,计划变化是首要怀疑对象。\n" % (
                _onset_label(r), onset_span(r, start), hit.hour)
        elif any(h.hour == start for h in r.history) and not r.changes:
            out += "- %s的那一段(%s)执行计划没有变,原因多半在计划之外(锁等待、数据量、资源争用)。\n" % (
                _onset_label(r), onset_span(r, start))
        elif trendhint.plan_same_across(r):
            out += "- %s起点(始于%s)前后都记下了执行,执行计划没有变,原因多半在计划之外(数据量、资源争用、锁等待)。\n" % (
                _onset_label(r), onset_span(r, start))
    return out


def lost_lines(r: TrendReport) -> str:
    """历史计划用过、现在索引目录里没有的索引(lostindex.py);没查或没找到时只给说明或空串。"""
    if r.lost_note:
        return "> %s\n" % r.lost_note
    if not r.lost:
        return ""
    found = ";".join("%s(表 %s;语句 %s 在 %s 的计划里用过)" % (x.name, x.table, x.sql_id, x.hour) for x in r.lost)
    return ("- **历史计划用过、现在索引目录里没有的索引**(实测:同表语句的历史计划对照现在的索引清单):%s。"
            "多半是被删或改了名;删除时间若与变慢起点吻合,它就是首要怀疑对象。补回用 CREATE INDEX CONCURRENTLY"
            "(列序照历史计划里的用法,需 DBA 审批后人工执行)。\n" % found)


def plan_section(r: TrendReport) -> str:
    out = "## Plan Changes\n\n"
    if not r.history:
        lost = lost_lines(r)
        return out + "> 执行计划历史%s\n\n" % (r.plan_note or "暂不可得。") + (lost + "\n" if lost else "")
    out += ("> 来源:statement_history 里记下的真实执行计划(只含被记下的执行:慢于阈值或开了全量跟踪;"
            "保留期由参数决定),每小时取最近一次。\n\n")
    slow = max(r.history, key=lambda h: h.max_ms)
    out += "- 记下的执行里最慢的一次在 %s 这一小时:%s。\n" % (slow.hour, _ms(slow.max_ms))
    out += _plan_verdict(r) + sqlinflight.plan_line(r.inflight) + lost_lines(r)
    for c in r.changes:
        out += "\n### %s 起执行计划变了(之前一份记于 %s)\n\n之前:\n\n%s\n之后:\n\n%s" % (
            c.hour, c.before_hour, _plan_block(c.before_plan), _plan_block(c.after_plan))
    return out + "\n"


def report(r: TrendReport) -> str:
    return stats_section(r) + trend_section(r) + plan_section(r)


def to_dict(r: TrendReport) -> dict:
    d = dataclasses.asdict(r)
    if r.jump:
        d["jump"]["ratio"] = round(r.jump.ratio, 2)
    if r.shift:
        d["shift"]["ratio"] = round(r.shift.ratio, 2)
    if r.inflight is not None and r.inflight.ratio is not None:
        d["inflight"]["ratio"] = round(r.inflight.ratio, 2)
    return d
