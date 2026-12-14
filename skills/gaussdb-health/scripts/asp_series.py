"""时段体检:按分钟、按应用的活跃会话走势(v1.6.1,只读落表的活跃会话采样 gs_asp,diag.asp_app_series)。

**为什么放在时段体检。** 用户问「昨天 10 点到 11 点连接 / 会话是怎么走的」「那次连接风暴是哪个应用起来的」时,
走的就是 gaussdb-health 的 --from/--to/--window;原先这里的「连接」一维只能写「回看不了」。lockwait 的时段回看
只管谁挡了谁,gaussdb-diagnose 是此刻的分诊,都不是回答「某段时间会话怎么走」的地方。这一维在终点是过去、
终点是此刻两种情形下都出(gs_asp 本来就是历史)。

**只有活跃会话。** ASP 不采 state = idle 的连接(openGauss ash.cpp IsValidEntry),所以这里回答「活跃会话怎么走」,
回答不了「连接总数怎么走」;标题里每次都写明,不让「活跃会话不多」被读成「连接不多」。

**平均活跃会话 = 样本行数 ÷ 采样时刻数**,按分钟(分钟多时按桶)算;桶的平均是桶内行数之和 ÷ 时刻数之和,
不是各分钟平均值再平均。脚本也给了 avg_active,这里不用它 —— 自己按行数与时刻数重算,合桶时口径才一致。

**缺口如实说。** 某分钟整分钟没有出现 = 那一分钟没有落表样本(还在内存里没落表 / 过了保留期 / ASP 没开),
不是「没人干活」;有样本但没有客户端会话活跃的分钟,脚本单独给一行 sample_rows = 0。
旧白名单没有 diag.asp_app_series 时这一维标「不可用」并写明原因,其余维度照常。
"""
from __future__ import annotations

if __name__ == "__main__":  # 内部模块,不单独运行:说明该用哪个入口后退出(见 notentry.py)
    import notentry
    raise SystemExit(notentry.refuse(__file__))

import datetime as dt
import itertools
import math
import re
import statistics
from dataclasses import dataclass
from typing import Callable, Dict, Iterable, List, Optional, Sequence, Tuple

from common import DBError, access
from common.grmp.values import as_int

from model import DIM_WIN_ASP, DimResult

ASP_APP_SERIES = "diag.asp_app_series"
ROW_LIMIT = 3000            # 取数上限;取满说明被截断(脚本按分钟升序输出,截掉的是后面那段)
MAX_TABLE_ROWS = 60         # 表里最多这么多行:分钟多时按连续 N 个有样本的分钟合成一桶
TOP_APPS_PER_ROW = 3
TOP_APPS_HEADLINE = 3
GAP_MIN_MINUTES = 2         # 开头 / 结尾缺这么多分钟以上才点名(采样粒度约 10 秒,1 分钟内的错位不算缺口)
TS_FMT = "%Y-%m-%d %H:%M:%S"
NO_APP = "（未设置应用名）"
_DB_NAME = re.compile(r"^[A-Za-z_][A-Za-z0-9_$]*$")

SCOPE_NOTE = ("只含活跃会话（运行中、事务中空闲等），空闲连接内核不采样、不留历史 —— "
              "这里看的是活跃会话怎么走，连接总数的走势回看不了")
NO_SAMPLE_NOTE = ("时段 %s – %s 在落表的活跃会话采样（gs_asp）里没有样本：ASP 没开、样本还在内存里没落表"
                  "（内存写满才落表）或已过保留期（asp_retention_days）。空闲连接本来就不采。"
                  "按应用的活跃会话走势这次回看不了")
FAIL_NOTE = ("按应用的活跃会话走势取不到：%s。这一维需要白名单里有 %s（v1.6.1 新增，只读落表的 gs_asp）；"
             "没有时只能看「时段负载」里的平均活跃会话合计")


@dataclass(frozen=True)
class Cell:
    """某分钟某应用:被采到的会话行数。"""
    minute: str
    app: str
    rows: int


@dataclass(frozen=True)
class Series:
    """按分钟的采样时刻数 + 各应用行数。minutes 升序。"""
    points: Dict[str, int]
    cells: Tuple[Cell, ...]
    truncated: bool = False

    @property
    def minutes(self) -> List[str]:
        return sorted(self.points)


def avg_active(rows: int, points: int) -> Optional[float]:
    """平均活跃会话 = 行数 ÷ 采样时刻数;没有采样时刻返回 None(不是 0)。"""
    return rows / float(points) if points > 0 else None


def _fold_by(pairs: Iterable[Tuple[str, int]], agg: Callable[[Iterable[int]], int] = sum) -> Dict[str, int]:
    """[(键, 数)] → {键: agg(同键的数)};不改入参。"""
    ordered = sorted(pairs, key=lambda kv: kv[0])
    return {k: agg(v for _, v in grp) for k, grp in itertools.groupby(ordered, key=lambda kv: kv[0])}


def parse(raw_rows: Sequence[dict], limit: int = ROW_LIMIT) -> Series:
    """脚本的行 → Series。sample_rows = 0 的占位行只贡献分钟与采样时刻数;分钟或时刻数不对的行跳过。"""
    rows = [(str(r.get("minute_ts") or "").strip()[:19], str(r.get("app_name") or ""),
             as_int(r.get("sample_rows")), as_int(r.get("sample_points"))) for r in raw_rows or ()]
    valid = [x for x in rows if x[0] and x[3] > 0]
    return Series(points=_fold_by(((m, p) for m, _a, _r, p in valid), max),
                  cells=tuple(Cell(m, a, n) for m, a, n, _p in valid if n > 0),
                  truncated=len(rows) >= limit)


def fetch(runner, begin: dt.datetime, end: dt.datetime, datname: str = "", limit: int = ROW_LIMIT) -> Series:
    """取一段时间的走势。库名只认未加引号的标识符(文本替换进单引号里,不能带引号);空串 = 不限库。"""
    if datname and not _DB_NAME.match(datname):
        raise ValueError("库名 %r 不是合法标识符" % datname)
    rows = runner.run(ASP_APP_SERIES, {"begin_time": begin.strftime(TS_FMT), "end_time": end.strftime(TS_FMT),
                                       "datname": datname, "limit": int(limit)})
    return parse(rows or [], limit)


# ---------------------------------------------------------------- 汇总

def _app_rows(cells: Sequence[Cell], minutes: Sequence[str]) -> Dict[str, int]:
    """这些分钟里各应用的行数之和。"""
    want = set(minutes)
    return _fold_by((c.app, c.rows) for c in cells if c.minute in want)


def _top_text(app_rows: Dict[str, int], points: int, n: int) -> str:
    top = sorted(app_rows.items(), key=lambda kv: (-kv[1], kv[0]))[:n]
    return "、".join("%s %.2f" % (a or NO_APP, avg_active(r, points) or 0.0) for a, r in top) or "—"


def buckets(series: Series, max_rows: int = MAX_TABLE_ROWS) -> List[Tuple[str, str]]:
    """(起始分钟, 结束分钟) 列表:有样本的分钟不多于 max_rows 时一分钟一行,否则连续 N 个合一桶。"""
    mins = series.minutes
    size = max(1, int(math.ceil(len(mins) / float(max_rows))))
    return [(mins[i], mins[min(i + size, len(mins)) - 1]) for i in range(0, len(mins), size)]


def _span_minutes(series: Series, first: str, last: str) -> List[str]:
    return [m for m in series.minutes if first <= m <= last]


def table_rows(series: Series, max_rows: int = MAX_TABLE_ROWS) -> List[List[str]]:
    """每桶一行:时间、采样时刻数、客户端活跃会话平均、主要应用(各自的平均活跃会话)。"""
    out: List[List[str]] = []
    for first, last in buckets(series, max_rows):
        mins = _span_minutes(series, first, last)
        pts = sum(series.points[m] for m in mins)
        apps = _app_rows(series.cells, mins)
        label = first[5:16] if first == last else "%s – %s" % (first[5:16], last[11:16])
        out.append([label, "%d" % pts, "%.2f" % (avg_active(sum(apps.values()), pts) or 0.0),
                    _top_text(apps, pts, TOP_APPS_PER_ROW)])
    return out


def per_minute_totals(series: Series) -> List[Tuple[str, float]]:
    """每分钟客户端活跃会话平均(全部应用合计)。"""
    totals = _app_rows_by_minute(series)
    return [(m, avg_active(totals.get(m, 0), series.points[m]) or 0.0) for m in series.minutes]


def _app_rows_by_minute(series: Series) -> Dict[str, int]:
    return _fold_by((c.minute, c.rows) for c in series.cells)


# ---------------------------------------------------------------- 缺口

def _parse_minute(text: str) -> Optional[dt.datetime]:
    try:
        return dt.datetime.strptime(text, TS_FMT)
    except ValueError:
        return None


def gap_text(series: Series, want_from: dt.datetime, want_to: dt.datetime) -> str:
    """开头 / 结尾 / 中间没有落表样本的分钟,一句话说清;没有缺口返回空串。"""
    first, last = _parse_minute(series.minutes[0]), _parse_minute(series.minutes[-1])
    if first is None or last is None:
        return ""
    parts: List[str] = []
    lead = (first - want_from).total_seconds() / 60.0
    if lead >= GAP_MIN_MINUTES:
        parts.append("开头 %s – %s 没有落表样本（早于保留期或当时没开采样）"
                     % (want_from.strftime("%m-%d %H:%M"), first.strftime("%H:%M")))
    tail_from = last + dt.timedelta(minutes=1)
    if (want_to - tail_from).total_seconds() / 60.0 >= GAP_MIN_MINUTES:
        parts.append("最后 %s – %s 没有落表样本（多半还在内存里没落表，生产环境不开放查询内存样本）"
                     % (tail_from.strftime("%m-%d %H:%M"), want_to.strftime("%H:%M")))
    holes = int(round((last - first).total_seconds() / 60.0)) + 1 - len(series.minutes)
    if holes > 0:
        parts.append("中间有 %d 分钟没有样本（采样间隔 × 落表间隔超过 1 分钟时属正常）" % holes)
    return "；".join(parts)


# ---------------------------------------------------------------- 维度

def headline(series: Series, want_from: dt.datetime, want_to: dt.datetime) -> str:
    mins = series.minutes
    totals = per_minute_totals(series)
    peak_m, peak_v = max(totals, key=lambda kv: kv[1])          # 并列时取最早那一分钟
    median = statistics.median(v for _, v in totals)
    peak_apps = _app_rows(series.cells, [peak_m])
    all_pts = sum(series.points.values())
    text = ("落表样本覆盖 %s – %s（%d 分钟）；客户端活跃会话每分钟平均的中位数 %.2f、峰值 %.2f（%s，主要是 %s）；"
            "时段平均最多的应用：%s"
            % (mins[0][5:16], mins[-1][11:16], len(mins), median, peak_v, peak_m[11:16],
               _top_text(peak_apps, series.points[peak_m], TOP_APPS_PER_ROW),
               _top_text(_app_rows(series.cells, mins), all_pts, TOP_APPS_HEADLINE)))
    gaps = gap_text(series, want_from, want_to)
    if gaps:
        text += "。" + gaps
    if series.truncated:
        text += "。结果达到 %d 行上限被截断，只覆盖到 %s；缩短时段再看后面那段" % (ROW_LIMIT, mins[-1][5:16])
    return text + "。" + SCOPE_NOTE


def build_dim(series: Series, want_from: dt.datetime, want_to: dt.datetime) -> DimResult:
    if not series.points:
        return DimResult(dimension=DIM_WIN_ASP, available=False, headline="回看不了",
                         note=NO_SAMPLE_NOTE % (want_from.strftime("%m-%d %H:%M"), want_to.strftime("%m-%d %H:%M")))
    return DimResult(dimension=DIM_WIN_ASP, available=True,
                     headers=["时间（分钟）", "采样时刻数", "客户端活跃会话（平均）", "主要应用（平均活跃会话）"],
                     rows=table_rows(series), headline=headline(series, want_from, want_to),
                     note=SCOPE_NOTE)


def series_dim(runner, want_from: dt.datetime, want_to: dt.datetime, datname: str = "") -> DimResult:
    """时段体检里的这一维。取数失败(旧白名单没有这条脚本、权限不足)只降级这一维。"""
    try:
        series = fetch(runner, want_from, want_to, datname)
    except (access.QueryError, DBError, ValueError) as exc:
        return DimResult(dimension=DIM_WIN_ASP, available=False, headline="不可用",
                         note=FAIL_NOTE % (str(exc).splitlines()[0][:200] if str(exc) else type(exc).__name__,
                                           ASP_APP_SERIES))
    return build_dim(series, want_from, want_to)
