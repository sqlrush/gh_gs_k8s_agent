"""统计失真候选 · 读这张表的长语句靠同会话的运行态计划补认(common/triage/candidates._table_readers、runtime_plan.scanned_tables)。

钉住:会话采样里的语句只截了前一段、FROM 落在截断之后时,running_sql 的对象里没有表名;同一会话的运行态计划里
扫描节点「Seq Scan / Index Scan … on 表」读的是这张表,就算它在读(计划节点常不带模式,按裸表名对);
别的表、别的会话不算。样例是通用假名字。
"""
import pathlib
import sys

_ROOT = pathlib.Path(__file__).resolve().parents[1]
sys.path.insert(0, str(_ROOT))

from common.evidence.ledger import EvidenceItem  # noqa: E402
from common.triage import candidates, running_sql, runtime_plan  # noqa: E402

PLAN = """Hash Join  (cost=10.00..900.00 rows=1 width=64)
  ->  Seq Scan on t_demo s  (cost=0.00..500.00 rows=1 width=32)
  ->  Index Scan using idx_other on public.t_other o  (cost=0.29..8.30 rows=1 width=32)"""


def _ev(eid, source, objects):
    return EvidenceItem.from_dict({"id": eid, "source": source, "kind": "measured", "category": "sql",
                                   "summary": "示例", "objects": list(objects)})


def test_scanned_tables_from_plan_nodes():
    assert runtime_plan.scanned_tables(PLAN) == ("t_demo", "public.t_other")
    assert runtime_plan.scanned_tables("Result  (cost=0.00..0.01 rows=1 width=0)") == ()


def test_truncated_statement_is_a_reader_through_its_runtime_plan():
    direct = _ev("E1", running_sql.SOURCE, ["4321", "123456", "public.t_demo"])
    truncated = _ev("E2", running_sql.SOURCE, ["4322", "123457"])            # FROM 在截断之后
    plan = _ev("E3", runtime_plan.PLAN_SOURCE, ["4322", "123457", "t_demo", "public.t_other"])
    other = _ev("E4", running_sql.SOURCE, ["4323", "123458", "public.t_other"])
    readers = candidates._table_readers("public.t_demo", [direct, truncated, plan, other])
    assert [r.id for r in readers] == ["E1", "E2"]


def test_other_schema_with_the_same_bare_name_is_not_a_reader():
    item = _ev("E1", running_sql.SOURCE, ["4321", "123456", "other.t_demo"])
    assert candidates._table_readers("public.t_demo", [item]) == []
