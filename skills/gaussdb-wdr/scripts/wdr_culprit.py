"""「各维度元凶」里的 DB time 一项:和上一窗口比,看 DB time 的上升来自谁(2026-12-09,试跑发现)。

原来直接把窗口里耗时第一的语句写成 DB time 元凶。可耗时第一不等于 DB time 的上升是它造成的:试跑里
榜首那条的调用次数、物理读与上一窗口都一样,DB time 上升是全体一起变慢,点名它就把人引去给它加索引。
现在每秒 DB time 较上一窗口(wdr_timemodel)明显上升时,逐条比语句的耗时增量(折算到本窗口长度):

  · 某一条的增量占 DB time 增量的大头(≥ dbtime_culprit_delta_share)→ 点名它(不一定是耗时第一);
  · 上一窗口没跑过的语句(含窗口内新出现的)合计占大头 → 照实说,不点名单条;
  · 没有单条占大头,耗时第一那条调用次数、物理读与上一窗口持平,两个窗口都在的语句多数单次变慢
    → 「全体一起变慢，不是单条语句造成」,不点名;
  · 看得到的业务语句合计都占不到大头 → 「上升不在这些语句上」,不点名;
  · 其余没有单条占大头的情形 → 「增量分散」,不点名;增量来源判断不了 → 说判断不了,不点名。

DB time 没明显上升、或上一窗口取不到时,这一项照旧写耗时第一(占多少、CPU 占比),不加判断。
上一窗口的语句增量取 wdr.top_sql(与本窗口同一条脚本、同一宽度)。本窗口的语句不在上一窗口的榜上时:
上一窗口的榜没截断 → 上一窗口为 0;截断了 → 只知道不超过榜尾那条,增量取下界判断能否点名、取上界判断能否排除。
"""
from __future__ import annotations

if __name__ == "__main__":  # 内部模块,不单独运行:说明该用哪个入口后退出(见 notentry.py)
    import notentry
    raise SystemExit(notentry.refuse(__file__))

from dataclasses import dataclass
from types import MappingProxyType
from typing import List, Mapping, Optional, Tuple

import wdr_timemodel
from model import DIM_TOPSQL, Finding, Severity
from wdr_topsql import cpu_share_text, statement_rows

from common import access  # 由入口脚本把仓库根放上 sys.path

TOP_SCRIPT = "wdr.top_sql"
CODE = "WDR_DBTIME_RISE_SOURCE"
# 「全体一起变慢」单独一个码(2026-12-09,试跑发现):「给智能体的下一步」按它把第一步换成两窗口的等待事件对比
# (followup.py),问题多半在实例外的存储侧,不该先把人引去调物理读冠军那一条 SQL。其余判定仍用 CODE。
BROAD_CODE = "WDR_DBTIME_BROAD_SLOWDOWN"


@dataclass(frozen=True)
class Prev:
    """上一窗口的语句:items 有完整差额的(sid → item),upper 缺起点的(sid → 上一窗口量的上界,None = 不知道)。"""
    items: Mapping[str, tuple]
    upper: Mapping[str, Optional[int]]
    complete: bool
    floor_us: int


@dataclass(frozen=True)
class Verdict:
    kind: str                 # culprit | new | broad | spread | elsewhere | unknown
    growth: float             # 每秒 DB time 较上一窗口的倍数
    delta_us: float           # DB time 增量(上一窗口按本窗口长度折算后相减)
    prev_window: Tuple[int, int]
    sql_id: str = ""          # kind == culprit
    share: float = 0.0        # culprit:它占增量的比例;new:新语句合计(两者封顶 1,别的语句耗时降了时可超过);
                              # broad/spread:单条最多;elsewhere:看得到的合计
    count: int = 0            # kind == new:上一窗口没跑过的语句条数
    born: int = 0             # kind == new:其中起点快照里就没有(窗口内才出现)的条数
    detail: str = ""          # broad:耗时第一那条与上一窗口的对照;unknown:判断不了的原因


def _prev_statements(runner, pair: Tuple[int, int], width: int) -> Optional[Prev]:
    try:
        rows = runner.run(TOP_SCRIPT, {"b": pair[0], "e": pair[1], "top": width})
    except access.QueryError:
        return None
    items, gaps = statement_rows(rows)
    measured = {it[0]: it for it in items if it[3] is not None}
    if not measured:
        return None
    upper = {sid: g.get("end_elapsed_us") for sid, g in gaps.items()}
    complete = len(measured) < width and len(gaps) < width
    return Prev(MappingProxyType(measured), MappingProxyType(upper), complete, min(it[3] for it in measured.values()))


def _bounds(it: tuple, prev: Prev, scale: float, born: frozenset) -> Tuple[float, float, bool]:
    """(增量下界, 增量上界, 上一窗口确定为 0)。born:起点快照里没有的语句(窗口内才出现),上一窗口必定没跑过。"""
    if it[0] in born:
        return it[3], it[3], True
    p = prev.items.get(it[0])
    if p is not None:
        v = it[3] - p[3] * scale
        return v, v, False
    if it[0] in prev.upper:
        cap = prev.upper[it[0]]
        return (it[3] - cap * scale if cap is not None else float("-inf")), it[3], False
    if prev.complete:
        return it[3], it[3], True
    return it[3] - prev.floor_us * scale, it[3], False


def _flat(cur, before, scale: float, tol: float) -> bool:
    if cur is None or before is None:
        return False
    base = before * scale
    return cur == 0 if base <= 0 else abs(cur / base - 1) * 100 <= tol


def _per_call(it: tuple) -> Optional[float]:
    return it[3] / it[2] if it[2] else None


def _slowed(it: tuple, p: tuple, tol: float) -> Optional[bool]:
    now, then = _per_call(it), _per_call(p)
    return None if now is None or not then else (now / then - 1) * 100 > tol


def _broad_detail(wide: list, prev: Prev, scale: float, th) -> str:
    """耗时第一那条调用次数、物理读都持平,且两个窗口都在的语句多数单次变慢 → 对照说明;否则空串。"""
    top, tol = wide[0], th.culprit_flat_tolerance_pct
    p = prev.items.get(top[0])
    if p is None or not (_flat(top[2], p[2], scale, tol) and _flat(top[6], p[6], scale, tol)):
        return ""
    votes = [_slowed(it, prev.items[it[0]], tol) for it in wide if it[0] in prev.items]
    votes = [v for v in votes if v is not None]
    if not votes or sum(votes) < th.broad_slow_fraction * len(votes) or not _slowed(top, p, tol):
        return ""
    return ("耗时第一的 %s 调用次数、物理读与上一窗口持平，单次耗时 ×%.1f；两个窗口都在的 %d 条语句里 %d 条单次变慢"
            % (top[0], _per_call(top) / _per_call(p), len(votes), sum(votes)))


def _attribute(wide: list, prev: Prev, scale: float, delta: float, capped: bool, born: frozenset,
               th) -> Tuple[str, dict]:
    need = th.dbtime_culprit_delta_share * delta
    bounds = [(it, *_bounds(it, prev, scale, born)) for it in wide]
    best = max(bounds, key=lambda b: b[1])
    if best[1] >= need:
        return "culprit", {"sql_id": best[0][0], "share": min(best[1] / delta, 1.0)}
    fresh = [b for b in bounds if b[3]]
    if fresh and sum(b[1] for b in fresh) >= need:
        return "new", {"share": min(sum(b[1] for b in fresh) / delta, 1.0), "count": len(fresh),
                       "born": sum(1 for b in fresh if b[0][0] in born)}
    if any(b[2] >= need for b in bounds) or (capped and wide[-1][3] >= need):
        return "unknown", {"detail": "有语句在上一窗口的榜外或缺起点，单条增量只知道范围"}
    seen = sum(max(b[2], 0) for b in bounds)
    if seen < need and capped:
        return "unknown", {"detail": "看得到的语句合计只占增量的 %.0f%%，其余可能在没取到的语句上" % (100 * seen / delta)}
    if seen < need:
        return "elsewhere", {"share": seen / delta}
    detail = _broad_detail(wide, prev, scale, th)
    return ("broad" if detail else "spread"), {"share": max(b[1] for b in bounds) / delta, "detail": detail}


def judge(runner, opt, wide: list, width: int, capped: bool, unmeasured_us: Optional[int],
          born: frozenset = frozenset()) -> Optional[Verdict]:
    """wide:本窗口已排除系统 SQL、按耗时降序的语句;capped:本窗口取数截断;
    unmeasured_us:仍缺完整窗口耗时的语句末端累计之和(None = 不知道);born:按起点为零计入的语句(wdr_newsql)。
    DB time 没明显上升或没法比时 None。"""
    rates = wdr_timemodel.db_time_rates(getattr(opt, "time_model", None))
    if rates is None or not wide:
        return None
    cur_db, cur_s, prev_db, prev_s = rates
    growth = (cur_db / cur_s) / (prev_db / prev_s)
    if (growth - 1) * 100 < opt.thresholds.dbtime_rise_pct:
        return None
    scale, tm = cur_s / prev_s, opt.time_model
    delta, pair = cur_db - prev_db * scale, (tm.prev.begin, tm.prev.end)
    prev = _prev_statements(runner, pair, width)
    if prev is None:
        return Verdict("unknown", growth, delta, pair, detail="上一窗口的语句耗时取不到")
    kind, extra = _attribute(wide, prev, scale, delta, capped, born, opt.thresholds)
    need = opt.thresholds.dbtime_culprit_delta_share * delta
    if kind != "culprit" and (unmeasured_us is None or unmeasured_us >= need):
        return Verdict("unknown", growth, delta, pair, detail="还有缺少完整窗口耗时的语句，可能占增量的大头")
    return Verdict(kind, growth, delta, pair, **extra)


def _pct(top: tuple, total_elapsed: int) -> float:
    return 100.0 * top[3] / total_elapsed if total_elapsed > 0 else 0.0


def _top_text(top: tuple, total_elapsed: int) -> str:
    cpu = cpu_share_text(top[4], top[3]) if top[4] is not None else "CPU 未采到"
    return "%s(%.0f%%,%s" % (top[0], _pct(top, total_elapsed), cpu)


def _born_text(v: Verdict) -> str:
    return "（其中 %d 条窗口内才出现）" % v.born if v.born else ""


def _max_text(v: Verdict) -> str:
    return "单条最多占 %.0f%%" % (100 * v.share) if v.share >= 0.01 else "单条增量都不到 1%"


def label(v: Optional[Verdict], top: tuple, total_elapsed: int, basis: str) -> str:
    """「各维度元凶 — 」后面 DB time 那一项。没有判断时与原来一字不差。"""
    if v is None:
        return "%s:%s)" % (basis, _top_text(top, total_elapsed))
    rise = "每秒较上一窗口 ×%.1f" % v.growth
    if v.kind == "culprit" and v.sql_id == top[0]:
        return "%s:%s；DB time %s，增量的 %.0f%% 来自它)" % (basis, _top_text(top, total_elapsed), rise, 100 * v.share)
    first = "耗时第一的 %s 占 %.0f%%" % (top[0], _pct(top, total_elapsed))
    text = {"culprit": "%s(DB time %s，增量的 %.0f%% 来自它；%s)" % (v.sql_id, rise, 100 * v.share, first),
            "new": "不点名(%s，增量的 %.0f%% 来自上一窗口没跑过的 %d 条语句%s，没有单条占大头；%s)"
                   % (rise, 100 * v.share, v.count, _born_text(v), first),
            "broad": "全体一起变慢，不是单条语句造成(%s；%s)" % (rise, v.detail),
            "spread": "不点名(%s，增量分散，%s；%s)" % (rise, _max_text(v), first),
            "elsewhere": "不点名(%s，看得到的业务语句合计只占增量的 %.0f%%，上升不在这些语句上；%s)"
                         % (rise, 100 * v.share, first),
            "unknown": "不点名(%s，增量来自哪条语句判断不了：%s；%s)" % (rise, v.detail, first)}
    return "%s:%s" % (basis, text[v.kind])


def findings(v: Optional[Verdict], th) -> List[Finding]:
    """DB time 明显上升时给一条提示:点名的带 sql_id(SQL 附录会取它的计划),不点名的写清为什么。"""
    if v is None:
        return []
    value = "每秒 ×%.1f" % v.growth
    threshold = "上升 ≥%g%%；单条占增量 ≥%.0f%% 才点名" % (th.dbtime_rise_pct, 100 * th.dbtime_culprit_delta_share)
    base = ("snap_global_instance_time 与 snap_summary_statement：DB time 每秒耗时较上一窗口 snap %d→%d ×%.1f，"
            "增量约 %.0f 秒（上一窗口按本窗口长度折算）。" % (v.prev_window[0], v.prev_window[1], v.growth, v.delta_us / 1e6))
    why = {"culprit": "其中 %.0f%% 来自 %s，按它说。" % (100 * v.share, v.sql_id),
           "new": "其中 %.0f%% 来自上一窗口没跑过的 %d 条语句%s，没有单条占大头，不点名单条。"
                  % (100 * v.share, v.count, _born_text(v)),
           "broad": "全体一起变慢，不是单条语句造成：%s。不要把耗时第一的语句说成元凶，先查实例级原因"
                    "（两窗口等待事件的次数与单次耗时、存储响应）。" % v.detail,
           "spread": "增量分散在多条语句上，%s，不点名元凶。" % _max_text(v),
           "elsewhere": "看得到的业务语句合计只占增量的 %.0f%%（系统 SQL、缺完整窗口耗时的语句不在其中），"
                        "上升不在这些语句上，不点名元凶；先看时间模型与等待事件。" % (100 * v.share),
           "unknown": "增量来自哪条语句判断不了（%s），不点名元凶。" % v.detail}[v.kind]
    code = BROAD_CODE if v.kind == "broad" else CODE
    return [Finding(DIM_TOPSQL, code, Severity.NOTICE, "DB time 上升的来源", value, threshold, base + why,
                    sql_id=v.sql_id if v.kind == "culprit" else "")]
