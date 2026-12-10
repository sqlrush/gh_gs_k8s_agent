"""索引列序与条件不配(1.6.1 r2):复合索引前面的列走范围、后面的列走等值。

起因:计划「走了索引」,Index Cond 里同时有范围和等值,但等值列排在第二位 —— 每次扫过范围内全部索引项、只留几行;
sqltune 的 Deterministic Findings 与 explain 的 Findings 都是 None,读报告的人想不到是列序的问题。
钉住:common/indexorder 认出「范围列之后还有等值列」(等值前缀 + 范围不算;前导列没条件不算;列上套转换的不认);
sqltune 按索引定义判、核对索引目录(没有以等值列打头的给 CREATE INDEX CONCURRENTLY 建议,有就指向统计信息);
explain 只有计划文本时按 Index Cond 的条件顺序判。
"""
import pathlib
import sys
from types import SimpleNamespace

_ROOT = pathlib.Path(__file__).resolve().parents[1]
for _m in ("evidence", "planrules", "orderrule", "render"):
    sys.modules.pop(_m, None)
sys.path.insert(0, str(_ROOT / "skills" / "gaussdb-sqltune" / "scripts"))
sys.path.insert(0, str(_ROOT))

import evidence  # noqa: E402
import planrules  # noqa: E402
from common import indexorder as IO  # noqa: E402

_COND = "((o.created_at >= '2026-01-01 00:00:00'::timestamp without time zone) AND (o.created_at < now()) AND (o.user_id = $1))"
_PLAN = ("Index Scan using idx_orders_created_user on shop.orders o  (cost=0.56..90210.11 rows=4 width=40)\n"
         "  Index Cond: %s\n"
         "  Filter: (o.status = 'paid'::text)\n" % _COND)


def test_range_then_equality_is_a_misorder_and_the_reverse_is_not():
    quals = IO.parse_quals(_COND)
    assert [(q.column, q.kind) for q in quals] == [("created_at", "range"), ("created_at", "range"), ("user_id", "eq")]
    found = IO.misorder(quals)
    assert found == IO.Misorder("created_at", ("user_id",))
    assert IO.misorder(quals, ("created_at", "user_id")) == found
    assert IO.misorder(quals, ("user_id", "created_at")) is None                 # 等值在前、范围在后:正常
    assert IO.misorder(quals, ("tenant_id", "created_at", "user_id")) is None    # 前导列没条件:另一回事,不报
    cast = IO.parse_quals("((created_at >= $2) AND ((user_id)::text = ($1)::text))")    # varchar 列常见的隐式转换
    assert IO.misorder(cast) == IO.Misorder("created_at", ("user_id",))
    wrapped = IO.parse_quals("((created_at >= now()) AND (lower(code) = 'x'::text))")
    assert IO.misorder(wrapped) is None                                          # 列上套函数:认不出,不报
    assert IO.misorder(IO.parse_quals("(user_id = ANY ('{1,2}'::integer[])) AND (created_at > now())")) is None


def test_and_inside_a_string_literal_is_not_split_and_index_definitions_are_read():
    assert len(IO.split_and("((note = 'a AND b') AND (user_id = 1))")) == 2
    assert IO.index_columns("CREATE INDEX i ON s.t USING btree (created_at DESC, user_id, (lower(code)))") == (
        "created_at", "user_id", "")


def test_text_plan_scan_and_suggestion():
    hits = IO.scan_text_plan(_PLAN)
    assert [(ix, table) for ix, table, _c, _f in hits] == [("idx_orders_created_user", "orders")]
    ddl = IO.suggestion("orders", hits[0][3], "shop")
    assert ddl == "CREATE INDEX CONCURRENTLY idx_orders_user_id_created_at ON shop.orders (user_id, created_at);"
    assert IO.scan_text_plan(_PLAN.replace("Index Cond", "Filter")) == []


def _ix(name, definition):
    return evidence.IndexInfo("orders", name, False, False, 10, 100, definition)


def _col(column, n_distinct):
    return evidence.ColumnStat("orders", column, n_distinct, 0.0, 8, None)


def _ev(indexes, columns=()):
    return SimpleNamespace(plan=_PLAN, sql="select * from shop.orders o where o.user_id = $1 and o.created_at >= $2",
                           indexes=tuple(indexes), columns=tuple(columns), schema="public")


_USED = "CREATE INDEX idx_orders_created_user ON shop.orders USING btree (created_at, user_id)"


def test_sqltune_reports_the_order_and_suggests_equality_first_when_the_catalog_has_none():
    causes = planrules.root_causes(_ev([_ix("idx_orders_created_user", _USED)],
                                       [_col("user_id", 50000.0), _col("created_at", -0.9)]))
    order = [f for f in causes if f.kind == "index_column_order"]
    assert len(order) == 1 and order[0].severity == "warn"
    assert "created_at 走范围,排在它后面的 user_id 走等值" in order[0].detail
    assert "n_distinct:user_id = 50000,created_at = -0.9" in order[0].detail
    assert "索引目录里没有以 user_id 打头的索引" in order[0].advice
    assert "CREATE INDEX CONCURRENTLY idx_orders_user_id_created_at ON shop.orders (user_id, created_at);" in order[0].advice
    assert "人工执行" in order[0].advice


def test_sqltune_points_at_statistics_when_an_equality_first_index_exists():
    other = _ix("idx_orders_user", "CREATE INDEX idx_orders_user ON shop.orders USING btree (user_id)")
    order = [f for f in planrules.root_causes(_ev([_ix("idx_orders_created_user", _USED), other]))
             if f.kind == "index_column_order"]
    assert "表上已有以 user_id 打头的索引 idx_orders_user" in order[0].advice and "CREATE INDEX" not in order[0].advice


def test_sqltune_uses_the_definition_order_over_the_condition_order():
    reverse = "CREATE INDEX idx_orders_created_user ON shop.orders USING btree (user_id, created_at)"
    causes = planrules.root_causes(_ev([_ix("idx_orders_created_user", reverse)]))
    assert not [f for f in causes if f.kind == "index_column_order"]


def test_explain_findings_carry_the_rule_first():
    sys.modules.pop("explain", None)
    sys.path.insert(0, str(_ROOT / "skills" / "gaussdb-explain" / "scripts"))
    try:
        import explain  # noqa: PLC0415
        found = explain.scan_plan(_PLAN)
    finally:
        sys.path.remove(str(_ROOT / "skills" / "gaussdb-explain" / "scripts"))
        sys.modules.pop("explain", None)
    assert found[0].kind == "index_column_order" and found[0].severity == "warn"
    assert "CREATE INDEX CONCURRENTLY" in found[0].advice and "gaussdb-sqltune" in found[0].advice
