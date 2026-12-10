"""统计行数少估的判定与说法(1.6.2):pg_class.reltuples 记成 0,或远少于实时行数(n_live_tup)。

**为什么单列。** 这种表的要害是优化器按统计行数估行(记成 0 行时按约 1 行估),嵌套循环这类计划就是这么来的。
只按页数偏离说「表在上次 ANALYZE 之后长大了」是错的:多半是 ANALYZE 那一刻数据还不可见(装载未提交,
或表被清空后重装),不是之后长大。gaussdb-sqltune 的新鲜度判定、限制说明、台账条目都按这里同一个判定、
同一套说法写,和 gaussdb-health 对象维度 STALE_STATS 的标题(statsnote.rows_undercount)口径一致,阈值取它的默认值。

n_live_tup 是统计收集器的计数器,会被 pg_stat_reset() 清零;清零只会让它变小,不会凭空造出「少估」,
所以拿它来认少估不会把统计完好的表误判成陈旧。
"""
from __future__ import annotations

if __name__ == "__main__":  # 内部模块,不单独运行:说明该用哪个入口后退出(见 notentry.py)
    import notentry
    raise SystemExit(notentry.refuse(__file__))

ROWS_MIN = 10000        # 实时行数过了这么多才认(小表估错代价不大),同 gaussdb-health 的 stale_min_rows 默认值
ROWS_RATIO = 0.10       # 统计行数不到实时行数的这个比例算少估,同 stale_rows_ratio 默认值
KIND_ZERO = "zero"      # 统计记成 0 行
KIND_UNDER = "under"    # 统计行数远少于实际


def _int(value) -> int:
    try:
        return int(float(value or 0))
    except (TypeError, ValueError):
        return 0


def kind(reltuples, live) -> str:
    """KIND_ZERO / KIND_UNDER;不是少估(或实时行数太少、取不到)时空串。"""
    frozen, now = _int(reltuples), _int(live)
    if now < ROWS_MIN or frozen >= now * ROWS_RATIO:
        return ""
    return KIND_ZERO if frozen <= 0 else KIND_UNDER


def text(reltuples, live) -> str:
    """少估时的一句说明(统计行数、实际行数、优化器怎么估、怎么来的);不是少估时空串。"""
    frozen, now = _int(reltuples), _int(live)
    k = kind(frozen, now)
    if k == KIND_ZERO:
        return (f"统计行数 0、实际约 {now} 行(优化器会按约 1 行估)—— ANALYZE 时数据尚未可见"
                f"(装载未提交,或表被清空后重装),不是「之后长大了」。")
    if k == KIND_UNDER:
        return (f"统计行数 {frozen}、实际约 {now} 行(优化器按 {frozen} 行估,少估约 {now // frozen} 倍)"
                f"—— ANALYZE 之后大量装入,或 ANALYZE 时装载尚未提交。")
    return ""


__all__ = ["KIND_UNDER", "KIND_ZERO", "ROWS_MIN", "ROWS_RATIO", "kind", "text"]
