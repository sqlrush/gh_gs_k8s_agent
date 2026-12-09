"""Top SQL 的「某个时间段」与「最近 N 分钟」。

用户 2026-10-18 定的原则:**不追求精确,只要把用户说的时间段覆盖住;并告诉用户实际
评估的是哪一段、为什么。** 端点怎么选、说明怎么写,全在 common/timewin.py;
这里只负责「每类端点怎么取数」和「取回来怎么相减」。

三类端点各自的取数:
  snapshot  topsql.snap_statement(那一刻的语句累计值,按 sql_id 聚合)
  sample    我们自己存的采样历史(delta.load_history)
  live      topsql.top_sql(此刻的累计值)
三者口径一致(openGauss 5.0.3 上逐类核对过:实时值 >= 快照值,单位都是微秒),所以可以任意两两相减,
相减复用 delta.diff，仅使用起止两端均有读数的 SQL。仅在终点可见或计数倒退的 SQL 单列末端累计值。

终点取前 SAMPLE_WIDTH 条，起点按 START_WIDTH 取更宽的累计榜，以增加同一 SQL 在两端均可见的机会。
起点返回的行数不到取数宽度 = 没截断(Sample.complete):起点里查不到的语句那一刻调用为零,按「窗口内新出现」整条计入。

**窗口退回要醒目提示(1.6.1)。** WDR 快照一小时一个时,`--window 10m` 的起点是「不晚于起点的最近
一个快照」,可能退回到一个多小时前 —— 这是 timewin.cover 的设计(包住用户要的时间段),但表是这一个多小时的
总增量,冲高被摊薄;口径行写在表格最后,读榜的人容易漏看。所以宽出好几倍、或有语句增量未知时,
`window_warning` 在表格上方给一条提示,并按最近一个晚于用户起点的快照 / 采样建议换窗口。

取不到快照(WDR 没开 / 白名单没导这条脚本)或取不到数据库时钟时,`plan()` 返回 None,
调用方退回原来的「自存基线 / 现场采一小段」做法 —— 那条路自己会说明它覆盖不到用户要的时间段。
"""
from __future__ import annotations

if __name__ == "__main__":  # 内部模块,不单独运行:说明该用哪个入口后退出(见 notentry.py)
    import notentry
    raise SystemExit(notentry.refuse(__file__))

import datetime as _dt
from typing import List, NamedTuple, Optional

from common import timewin, windata

import delta as delta_mod

SNAP_STMT_SCRIPT = "topsql.snap_statement"
START_WIDTH = 5000              # 起点取宽,见模块说明


class Plan(NamedTuple):
    coverage: timewin.Coverage
    clock: windata.Clock
    points: tuple = ()          # 可用的全部端点(快照 + 自存采样),换窗口建议从这里找更近的起点


def clock(runner) -> Optional[windata.Clock]:
    """语句累计值是内存态的,只随实例重启清零 —— 不把 pg_stat_reset 算作清零。"""
    return windata.clock(runner, with_stats_reset=False)


def snapshot_points(runner) -> List[timewin.Point]:
    return windata.snapshot_points(runner)


def sample_points(history: List[delta_mod.Sample], offset: _dt.timedelta) -> List[timewin.Point]:
    """自存采样 → 端点(时间戳从容器 UTC 换到数据库本地时间)。"""
    out = []
    for s in history or []:
        at = timewin.to_local(s.at, offset)
        if at is not None:
            out.append(timewin.Point("sample", at, s))
    return out


def plan(runner, want_from, want_to, history, ck: windata.Clock) -> Optional[Plan]:
    """选窗口。快照与自存采样一个都没有时返回 None(调用方决定退回老做法还是报错)。"""
    pts = snapshot_points(runner) + sample_points(history, ck.offset)
    if not pts:
        return None
    cov = timewin.cover(want_from, want_to, pts, ck.db_now, ck.reset_at)
    return Plan(coverage=cov, clock=ck, points=tuple(pts))


def fetch(runner, point: timewin.Point, width: int, live_sample) -> delta_mod.Sample:
    """取一个端点的语句累计值。live_sample 是调用方的「此刻采样」函数(复用 topsql 的取数)。"""
    if point.kind == "sample":
        return point.ref
    if point.kind == "live":
        return live_sample()
    rows = runner.run(SNAP_STMT_SCRIPT, {"snap": int(point.ref), "limit": int(width)})
    return delta_mod.from_rows(point.at.strftime("%Y%m%dT%H%M%S"), rows, width)


def title(cov: timewin.Coverage, by_label: str) -> str:
    return "Top SQL（%s → %s，按%s）" % (cov.start.label(), cov.end.label(), by_label)


# ---------------------------------------------------------------- 窗口退回的醒目提示

def widened(cov: timewin.Coverage) -> bool:
    """实际窗口宽出用户要的好几倍(与口径行「冲高会被摊薄」同一门槛)。"""
    if cov.start is None or cov.end is None:
        return False
    want_s = max(1.0, (cov.want_to - cov.want_from).total_seconds())
    got_s = cov.span_s
    return got_s - want_s > timewin.WIDEN_QUIET_S and got_s > timewin.DILUTE_FACTOR * want_s


def window_warning(cov: timewin.Coverage, points, unknown: int, at_least: bool, window_mode: bool) -> str:
    """表格上方的醒目提示;窗口贴合、也没有增量未知的语句时返回空串。"""
    parts = []
    wide = widened(cov)
    if wide:
        parts.append(_widen_text(cov))
    if unknown:
        parts.append("有 %d 条%s语句增量未知（两端不可比，列在下方「窗口增量未知的 SQL」），没参与排名"
                     % (unknown, "以上" if at_least else ""))
    if wide:
        parts.append(_narrower(cov, points, window_mode))
    return "> **注意：%s。**\n" % "；".join(parts) if parts else ""


def _widen_text(cov: timewin.Coverage) -> str:
    human = delta_mod.human_span
    want_s = (cov.want_to - cov.want_from).total_seconds()
    tail = "表里是这 %s的总增量（你要的是 %s），你要的那段里的冲高会被摊薄" % (human(cov.span_s), human(want_s))
    if cov.end.kind == "live" and cov.start.at <= cov.want_from:
        return "窗口退回到了 %s前（%s）；%s" % (human(cov.span_s), cov.start.label(), tail)
    if cov.start.at < cov.want_from:
        return "窗口起点退回到了 %s，比你要的起点早 %s；%s" % (
            cov.start.label(), human((cov.want_from - cov.start.at).total_seconds()), tail)
    return "窗口终点推后到了 %s，比你要的终点晚 %s；%s" % (
        cov.end.label(), human((cov.end.at - cov.want_to).total_seconds()), tail)


def _narrower(cov: timewin.Coverage, points, window_mode: bool) -> str:
    """换窗口的建议:最近一个晚于用户起点、早于终点的快照 / 采样就是能贴得更近的起点。"""
    later = sorted((p for p in points or () if p.kind != "live" and p.at > cov.want_from
                    and p.at > cov.start.at and p.at < cov.end.at), key=lambda p: p.at)
    if not later:
        if cov.end.kind == "live":
            return ("这之后没有更近的快照或采样可作起点，换窗口也贴不近；本次已留下此刻的采样，"
                    "过几分钟用 `--since-last` 就能得到这几分钟的准确增量")
        return "那段时间附近没有更密的快照，只能评估到这个精度"
    near = later[0]
    if window_mode and cov.end.kind == "live":
        age = (cov.end.at - near.at).total_seconds()
        if age < delta_mod.MIN_WINDOW_S:
            return "最近的快照 / 采样（%s）离此刻不到 %d 秒，换窗口意义不大" % (near.label(), delta_mod.MIN_WINDOW_S)
        # 向下取整:起点 = 此刻 − 窗口,不早于这个快照,cover 才会选中它(下次运行时此刻更晚,仍然成立)
        arg = "--window %dm" % int(age // 60) if age >= 60 else "--window %ds" % int(age)
        return "建议换窗口：`%s`，起点会落在%s，只覆盖最近约 %s，不被更早的总量摊薄" % (
            arg, near.label(), delta_mod.human_span(age))
    return "建议把起点改到 `--from '%s'`（--to 不变），起点会落在%s" % (
        near.at.strftime("%Y-%m-%d %H:%M:%S"), near.label())
