"""根因规则「索引列序与条件不配」:计划走了复合索引,前面的列走范围、后面的列走等值(1.6.2)。

判定在 common/indexorder.py(gaussdb-explain 也用);这里补证据包能核实的两件事:
  ① 索引定义 —— 有就按定义里的列序判,没有才按 Index Cond 里条件出现的顺序;
  ② 索引目录 —— 这张表上有没有以那个等值列打头的索引。没有就给「等值列在前」的建议列序(线上 CREATE INDEX
     CONCURRENTLY,需人工执行);有却没被选上,根因多半不是缺索引,先核对统计信息与那条索引是否有效。
两列的 n_distinct 取得到就一并写上(等值列区分度高、范围列区分度低时,列序的影响最大)。
"""
from __future__ import annotations

if __name__ == "__main__":  # 内部模块,不单独运行:说明该用哪个入口后退出(见 notentry.py)
    import notentry
    raise SystemExit(notentry.refuse(__file__))

from typing import Optional

from common import indexorder
from evidence import Finding

KIND = indexorder.KIND


def _definition(indexes, name: str) -> str:
    return next((getattr(ix, "definition", "") or "" for ix in indexes or ()
                 if (getattr(ix, "name", "") or "").lower() == name.lower()), "")


def _n_distinct(columns, table: str, column: str) -> Optional[float]:
    for c in columns or ():
        if c.table.lower() == table and c.column.lower() == column:
            return getattr(c, "n_distinct", None)
    return None


def _distinct_note(ctx, table: str, found: indexorder.Misorder) -> str:
    eq = _n_distinct(ctx.columns, table, found.eq_columns[0])
    rng = _n_distinct(ctx.columns, table, found.range_column)
    if eq is None or rng is None:
        return ""
    return "(列统计 n_distinct:%s = %s,%s = %s;负数表示占行数的比例)" % (
        found.eq_columns[0], _nd(eq), found.range_column, _nd(rng))


def _nd(x: float) -> str:
    return "%.0f" % x if abs(x) >= 1 else "%g" % x


def _advice(ctx, node, found: indexorder.Misorder) -> str:
    existing = ctx.index_on(node.table.lower(), found.eq_columns[0], node)
    if existing:
        return ("表上已有以 %s 打头的索引 %s,计划却选了 %s:根因多半不在缺索引,先核对统计信息是否陈旧"
                "(ANALYZE 由 DBA 在低峰执行)与 %s 是否有效。" % (found.eq_columns[0], existing, node.index, existing))
    return ("索引目录里没有以 %s 打头的索引。让等值列在前、范围列在后,两个条件才能一起定扫描边界:"
            "`%s`(线上用 CONCURRENTLY 不锁写,需 DBA 评估空间与写入开销后人工执行)。"
            "建之前先确认这张表近期有没有删过这样的索引(同表其他语句的历史计划里用过的索引名)。"
            % (found.eq_columns[0], indexorder.suggestion(node.table, found, _schema(ctx, node.table))))


def _schema(ctx, table: str) -> str:
    """建议 DDL 用的 schema:同表别的索引定义里写的优先,再退回本次 SQL 所在的 schema。"""
    import planrules  # noqa: PLC0415 —— planrules 导入本模块,这里用时再取,避免循环导入
    return planrules._schema_of(table.lower(), ctx.indexes, ctx.schema)


def findings(ctx) -> list:
    """ctx 是 planrules._Ctx(nodes / indexes / columns / schema / index_on)。"""
    out, seen = [], set()
    for node in ctx.nodes:
        cond = node.cond("Index Cond")
        if "Index" not in node.op or not node.index or not cond or (node.table, node.index) in seen:
            continue
        columns = indexorder.index_columns(_definition(ctx.indexes, node.index))
        found = indexorder.misorder(indexorder.parse_quals(cond), columns)
        if found is None:
            continue
        seen.add((node.table, node.index))
        detail = "%s%s。Index Cond: %s" % (indexorder.summary(node.index, found),
                                          _distinct_note(ctx, node.table.lower(), found), cond)
        out.append(Finding(KIND, "warn", detail, _advice(ctx, node, found)))
    return out
