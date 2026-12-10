"""对象维度 STALE_STATS 的两段说明文字(v1.6.2,从 collectors.py 拆出,纯函数)。

  · rows_undercount:统计行数被记成 0(或远少于实际)时,标题先说「统计行数 0、实际约 N 行」;
  · analyze_text:「上次 ANALYZE」同时给手工与自动两个时刻;
  · severity:统计记成 0 行的大表(计划按空表估)升到 WARN —— 固定 NOTICE 时,record 的回显按严重度只列前几条,
    这条最要紧的证据会被挤到「其余」里看不到。
"""
from __future__ import annotations

if __name__ == "__main__":  # 内部模块,不单独运行:说明该用哪个入口后退出(见 notentry.py)
    import notentry
    raise SystemExit(notentry.refuse(__file__))

from model import Severity
from thresholds import Thresholds


def rows_undercount(frozen: int, live: int, th: Thresholds) -> str:
    """统计行数被记成 0(或远少于实际)时标题的开头(v1.6.2);不是这种情况返回空串。
    这时的要害是优化器按统计行数估(0 行按约 1 行),嵌套循环这类计划就是这么来的 ——
    不能只说「页数偏离、表长大了」。机制写通用的:ANALYZE 时数据还不可见。"""
    if live < th.stale_min_rows or frozen >= live * th.stale_rows_ratio:
        return ""
    if frozen <= 0:
        return (f"统计行数 0、实际约 {live} 行（优化器会按约 1 行估）—— ANALYZE 时数据尚未可见"
                f"（装载未提交，或表被清空后重装），不是「之后长大了」。")
    return (f"统计行数 {frozen}、实际约 {live} 行（优化器按 {frozen} 行估，少估约 {live // frozen} 倍）"
            f"—— ANALYZE 之后大量装入，或 ANALYZE 时装载尚未提交。")


def analyze_text(row) -> str:
    """「上次 ANALYZE」同时给手工(last_analyze)与自动(last_autoanalyze)两个时刻(v1.6.2)。
    原来只取手工那个:靠自动收集统计的大表全显示 never,读起来像「从没收集过统计」,把人引向手工 ANALYZE。
    旧白名单没有 last_autoanalyze 列时只给手工的,并说明自动的取不到。"""
    manual = str(row.get("last_analyze") or "never")
    if "last_autoanalyze" not in row:
        return "手工 %s（自动收集的时刻本次取不到）" % manual
    return "手工 %s、自动 %s" % (manual, str(row.get("last_autoanalyze") or "never"))


def severity(stat_columns: int, frozen: int, live: int, th: Thresholds) -> Severity:
    """STALE_STATS 的严重度:有统计列、却记成 0 行、实际行数又过了 stale_min_rows(计划按空表估)→ WARN;其余 NOTICE。"""
    if stat_columns > 0 and frozen <= 0 and live >= th.stale_min_rows:
        return Severity.WARN
    return Severity.NOTICE
