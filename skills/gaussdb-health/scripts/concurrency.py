"""事务与并发维度(v1.6.2,从 collectors.collect_concurrency 拆出)。

**为什么改。** 原来只取 health.db_concurrency(`WHERE datname=current_database()`),而中间件默认连 postgres 库
—— 取到的是 postgres 库自己那一行,业务库的回滚、死锁一个都不在里面,报告却写「当前实例的本库」,读报告的人据此说
「没有死锁、没有回滚」。时段体检(window.py)的提交 / 回滚 / 死锁是全实例合计,两处也对不上。

现在按两档取(都在已交付的白名单里,不新增脚本),口径写在「统计口径」那一行:
  1. health.live_counters(时段体检在用):pg_stat_database 各库相加的**全实例合计**,与时段体检同口径;
     「距上次新增」按口径存基线(见 counters.py)。分不出是哪个库 —— 照实写,并提醒合计回滚率会被别的库摊低、看回滚次数;
  2. 它取不到才退回 health.db_concurrency,口径写明「只是当前连接的那一个库」,不再说成全实例。
"""
from __future__ import annotations

if __name__ == "__main__":  # 内部模块,不单独运行:说明该用哪个入口后退出(见 notentry.py)
    import notentry
    raise SystemExit(notentry.refuse(__file__))

import dataclasses
from dataclasses import dataclass
from typing import List, Optional, Tuple

import counters
from model import DIM_CONCURRENCY, DimResult, Finding, Severity, degraded
from thresholds import Thresholds
from util import HINT_MARK, i64, summarize_err, trunc

from common import access  # noqa: E402
from common.grmp.values import as_int, is_null  # noqa: E402

TOTALS_SCRIPT = "health.live_counters"
_TOTAL_KEYS = ("xact_commit", "xact_rollback", "deadlocks")
TOTALS_NOTE = "全实例合计，分不出是哪个库；某个库回滚多时，合计回滚率会被别的库的提交摊低，要看回滚次数"
FALLBACK_SCRIPT = "health.db_concurrency"

# 死锁次数之外数据库不留明细;环上是谁只写在数据库日志里,本工具读不到(pg_read_file 要 initial account)
DEADLOCK_EV = ("pg_stat_database.deadlocks（只有次数）。环上是哪几条语句、谁被牺牲，只在数据库日志里："
               "把含 `deadlock detected` 的那几段（连同后面的 DETAIL 几行）贴给我，"
               "`gaussdb-lockwait --deadlock-log -` 能逐个解析出环、语句与牺牲者")
ROLLBACK_EV = ("pg_stat_database xact_rollback ÷ (xact_commit + xact_rollback)，自统计重置以来累计。"
               "回滚既包括应用主动回滚，也包括语句报错、超时被取消、被选为死锁牺牲者的事务；"
               "是哪一类要结合应用日志与锁等待（gaussdb-lockwait）看")


@dataclass(frozen=True)
class XactStat:
    """pg_stat_database 的累计计数(全实例合计,或当前连接的那一个库)。"""
    commit: int
    rollback: int
    deadlocks: int
    at: str = ""        # 取数时数据库的钟点(health.live_counters 的 now;报告头「检查时间」用它,见 health.collect_local)

    @property
    def total(self) -> int:
        return self.commit + self.rollback

    @property
    def rb_pct(self) -> float:
        return 100.0 * self.rollback / self.total if self.total > 0 else 0.0


def _reason(why: str) -> str:
    return trunc(str(why or "").partition(HINT_MARK)[0].strip(), 100) or "原因不明"


def load_totals(rows) -> Tuple[Optional[XactStat], str]:
    """health.live_counters 的行(item / value 两列)→ 全实例合计;缺任一项时返回 (None, 原因)。纯函数。"""
    kv = {str(r.get("item")): r.get("value") for r in rows or [] if isinstance(r, dict)}
    if any(is_null(kv.get(k)) for k in _TOTAL_KEYS):
        return None, "%s 缺提交 / 回滚 / 死锁" % TOTALS_SCRIPT
    at = "" if is_null(kv.get("now")) else str(kv["now"]).strip()[:19]
    return XactStat(commit=as_int(kv["xact_commit"]), rollback=as_int(kv["xact_rollback"]),
                    deadlocks=as_int(kv["deadlocks"]), at=at), ""


def _fetch_totals(runner) -> Tuple[Optional[XactStat], str]:
    try:
        return load_totals(runner.run(TOTALS_SCRIPT, {}))
    except access.QueryError as exc:
        return None, summarize_err(exc)


def _rollback_findings(x: XactStat, th: Thresholds, scope_label: str) -> List[Finding]:
    if x.total > th.rollback_floor and x.rb_pct > th.rollback_pct:
        return [Finding(DIM_CONCURRENCY, "ROLLBACK_HIGH", Severity.NOTICE, scope_label + "事务回滚率",
                        "%.1f%%（回滚 %d / 共 %d）" % (x.rb_pct, x.rollback, x.total),
                        ">%.0f%%" % th.rollback_pct, ROLLBACK_EV)]
    return []


def _dim(x: XactStat, th: Thresholds, scope: str, scope_cell: str, cr_note: str, dl_note: str,
         rb_label: str) -> DimResult:
    rows = [[counters.SCOPE_ROW, scope_cell],
            ["deadlocks", i64(x.deadlocks)],
            ["commit/rollback", "%d/%d（%s，回滚率 %.1f%%）" % (x.commit, x.rollback, cr_note, x.rb_pct)]]
    findings = []
    if x.deadlocks > 0:
        findings.append(Finding(DIM_CONCURRENCY, "DEADLOCKS", Severity.NOTICE, "死锁累计数", i64(x.deadlocks), ">0",
                                "%s。%s" % (dl_note, DEADLOCK_EV)))
    findings.extend(_rollback_findings(x, th, rb_label))
    raw = {"deadlocks": x.deadlocks, "xact_commit": x.commit, "xact_rollback": x.rollback, "scope": scope}
    if x.at:
        raw["db_now"] = x.at
    return DimResult(dimension=DIM_CONCURRENCY, available=True, headers=["指标", "值"],
                     rows=rows, findings=findings, raw=raw)


def by_totals(x: XactStat, th: Thresholds) -> DimResult:
    """全实例合计(health.live_counters)。"""
    label = counters.SCOPE_TEXT[counters.SCOPE_INSTANCE]
    cell = "%s（pg_stat_database 各库相加），自统计重置以来累计；%s" % (label, TOTALS_NOTE)
    return _dim(x, th, counters.SCOPE_INSTANCE, cell, "全实例合计，不分库", "全实例合计，分不出是哪个库",
                "全实例合计的")


def by_current_db(x: XactStat, th: Thresholds, why: str) -> DimResult:
    """当前连接的那一个库(health.db_concurrency;中间件默认连 postgres 库),照实写口径。"""
    label = counters.SCOPE_TEXT[counters.SCOPE_DATABASE]
    cell = "%s（不是全实例；全实例合计 %s 取不到：%s）" % (label, TOTALS_SCRIPT, _reason(why))
    return _dim(x, th, counters.SCOPE_DATABASE, cell, "只是" + label, "只是%s，其他库的死锁不在里面" % label,
                "%s的" % label)


def _headline(raw: dict, prepared: int) -> str:
    x = XactStat(commit=raw["xact_commit"], rollback=raw["xact_rollback"], deadlocks=raw["deadlocks"])
    rb = "回滚率 %.1f%%" % x.rb_pct + ("（回滚 %d 次）" % x.rollback if x.rollback else "")
    if raw["scope"] == counters.SCOPE_INSTANCE:
        lead = "%s（分不出是哪个库）" % counters.SCOPE_TEXT[counters.SCOPE_INSTANCE]
    else:
        lead = "只是%s" % counters.SCOPE_TEXT[counters.SCOPE_DATABASE]
    return "%s：死锁 %d、%s、2PC %d" % (lead, x.deadlocks, rb, prepared)


def _current_db(runner, th: Thresholds, why: str) -> DimResult:
    try:
        rows = runner.run(FALLBACK_SCRIPT)
    except access.QueryError as exc:
        return degraded(DIM_CONCURRENCY, summarize_err(exc))
    r = rows[0] if rows else {}
    x = XactStat(commit=as_int(r.get("xact_commit")), rollback=as_int(r.get("xact_rollback")),
                 deadlocks=as_int(r.get("deadlocks")))
    return by_current_db(x, th, why)


def _prepared(runner) -> Tuple[List[list], List[Finding], int]:
    """悬挂的两阶段事务(实例级视图)。脚本取不到时这一项不出。"""
    try:
        px = runner.run("health.prepared_xacts")
    except access.QueryError:
        return [], [], 0
    n = as_int(px[0]["cnt"]) if px else 0
    findings = [Finding(DIM_CONCURRENCY, "PREPARED_XACT", Severity.WARN, "悬挂的两阶段事务", i64(n), ">0",
                        "pg_prepared_xacts")] if n > 0 else []
    return [["prepared 2PC", i64(n)]], findings, n


def collect_concurrency(runner, th: Thresholds, _top: int) -> DimResult:
    x, why = _fetch_totals(runner)
    d = by_totals(x, th) if x is not None else _current_db(runner, th, why)
    if not d.available:
        return d
    rows, findings, prepared = _prepared(runner)
    return dataclasses.replace(d, rows=d.rows + rows, findings=d.findings + findings,
                               headline=_headline(d.raw, prepared))
