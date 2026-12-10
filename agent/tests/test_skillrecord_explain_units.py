"""技能实测转台账条目 · explain(common/skillrecord/explain.py,对应 gaussdb-explain --format json)。

钉住:计划性质原样记、根节点估算代价 / 行数取计划原文(有 actual 再记实际);风险提示按 warn / info 记 2 / 1,
对象先取节点上的表、再带 sql_id;--pid 时口径 ts 取技能给的数据库此刻、记 query_start 与已运行秒数;
SQL 历史里的计划口径是那次执行的时刻,耗时 / 返回行数取来源原文;归一化文本记「未取到计划」;
带地址的附注不记;计划节点是逐行明细。样例是通用假名字。
"""
import pathlib
import sys

import pytest

_ROOT = pathlib.Path(__file__).resolve().parents[1]
sys.path.insert(0, str(_ROOT))

from common import plankind  # noqa: E402
from common.skillrecord import explain  # noqa: E402
from common.skillrecord.base import DETAIL_KEY, INSTANCE, RecordError  # noqa: E402

PLAN = ("Hash Join  (cost=10.50..250.75 rows=300 width=16)\n"
        "  Hash Cond: (a.id = b.a_id)\n"
        "  ->  Seq Scan on t_demo a  (cost=0.00..180.00 rows=9000 width=8)\n"
        "        Filter: (status = 1)\n"
        "  ->  Hash  (cost=6.00..6.00 rows=360 width=8)\n"
        "        ->  Index Scan using idx_demo on t_other b  (cost=0.29..6.00 rows=360 width=8)")
ACTUAL_PLAN = ("Sort  (cost=20.00..20.50 rows=200 width=8) (actual time=0.500..12.250 rows=180 loops=1)\n"
               "  ->  Seq Scan on public.t_demo  (cost=0.00..15.00 rows=200 width=8) "
               "(actual time=0.010..3.100 rows=180 loops=1)")
FINDINGS = [{"kind": "seq_scan", "severity": "warn", "detail": "->  Seq Scan on t_demo a  (cost=0.00..180.00 rows=9000 width=8)",
             "advice": "Full table scan"},
            {"kind": "hash_join", "severity": "info", "detail": "Hash Join present", "advice": "Usually fine"}]
HISTORY_SOURCE = ("sql_id=123456;SQL 历史里记下的真实执行计划(statement_history.query_plan),"
                  "2026-03-01 10:15:30.123+08 那次执行,耗时 12.5 ms,返回 180 行,语句级顺序扫描 200 行")


def _payload(**kw):
    base = dict(sql="select * from t_demo a join t_other b on a.id = b.a_id", plan=PLAN,
                source="EXPLAIN 模板(explain.plan_text);sql_id=123456(statement_history)", analyzed=False,
                notes=[], findings=FINDINGS, **plankind.fields(plankind.ESTIMATE_NOW))
    return dict(base, **kw)


def _by(items, category, metric=None):
    return [i for i in items if i["category"] == category and (metric is None or i["metric"] == metric)]


def test_estimate_plan_records_kind_root_and_risks():
    items = explain.convert(_payload())
    kind = _by(items, "执行计划", "计划性质")[0]
    assert kind["value"] == plankind.TEXT[plankind.ESTIMATE_NOW]
    assert kind["objects"] == ["123456"] and kind["scope"].startswith("此刻（现做的 EXPLAIN 估算")
    assert kind["ts"] == ""
    assert _by(items, "执行计划", "根节点估算总代价")[0]["value"] == "250.75"
    assert _by(items, "执行计划", "根节点估算行数")[0]["value"] == "300"
    assert not _by(items, "执行计划", "根节点实际耗时(ms)")
    seq, hj = _by(items, "计划风险", "seq_scan")[0], _by(items, "计划风险", "hash_join")[0]
    assert seq["severity"] == 2 and seq["objects"] == ["t_demo", "123456"]
    assert hj["severity"] == 1 and hj["objects"] == ["123456"]
    assert all(i["severity"] == 0 for i in items if i["category"] != "计划风险")


def test_plan_nodes_are_detail_rows_with_operator_qualifier():
    items = explain.convert(_payload())
    nodes = [i for i in items if i.get(DETAIL_KEY)]
    assert nodes and {i["category"] for i in nodes} == {"计划节点"}
    seq = [i for i in nodes if i["objects"] == ["t_demo"]]
    assert seq[0]["metric"] == "估算行数（Seq Scan）" and seq[0]["value"] == "9000"
    assert any(i["objects"] == ["t_other"] and i["metric"] == "估算行数（Index Scan）" for i in nodes)
    assert not any(i.get(DETAIL_KEY) for i in items if i["category"] != "计划节点")


def test_pid_runtime_plan_uses_db_clock_and_session():
    session = {"pid": 4321, "query_start": "2026-03-01 09:00:00+08", "db_now": "2026-03-01 09:05:00",
               "running_seconds": 300, "running_text": "5分", "running_note": "按数据库此刻时间(now())− query_start 计算"}
    items = explain.convert(_payload(source="gs_get_explain 运行态计划(pid=4321)", session=session,
                                     **plankind.fields(plankind.RUNTIME_NOW)))
    kind = _by(items, "执行计划", "计划性质")[0]
    assert kind["objects"] == ["会话 4321"] and kind["ts"] == "2026-03-01 09:05:00"
    assert "运行态计划" in kind["scope"] and "2026-03-01 09:05:00" in kind["scope"]
    assert _by(items, "会话运行", "当前语句已运行秒数")[0]["value"] == 300
    assert _by(items, "会话运行", "当前语句开始时刻(query_start)")[0]["value"] == "2026-03-01 09:00:00+08"


def test_history_plan_scope_is_that_execution_and_source_metrics_verbatim():
    items = explain.convert(_payload(plan=ACTUAL_PLAN, source=HISTORY_SOURCE, findings=[],
                                     **plankind.fields(plankind.ACTUAL_HISTORY)))
    kind = _by(items, "执行计划", "计划性质")[0]
    assert kind["ts"] == "2026-03-01 10:15:30" and "2026-03-01 10:15:30 那次执行" in kind["scope"]
    assert _by(items, "执行计划", "耗时(ms)")[0]["value"] == "12.5"
    assert _by(items, "执行计划", "返回行数")[0]["value"] == "180"
    assert _by(items, "执行计划", "语句级顺序扫描行数")[0]["value"] == "200"
    assert _by(items, "执行计划", "根节点实际耗时(ms)")[0]["value"] == "12.250"
    assert _by(items, "执行计划", "根节点实际行数")[0]["value"] == "180"


def test_history_block_is_its_own_group():
    hist = dict(sql="select 1", plan=ACTUAL_PLAN, source=HISTORY_SOURCE, **plankind.fields(plankind.ACTUAL_HISTORY))
    items = explain.convert(_payload(history=hist))
    group = _by(items, "执行计划（SQL 历史）")
    assert group and all(i["ts"] == "2026-03-01 10:15:30" for i in group)
    assert _by(items, "执行计划", "计划性质")[0]["ts"] == ""
    assert any(i["category"] == "计划节点（SQL 历史）" and i.get(DETAIL_KEY) for i in items)


def test_normalized_text_records_no_plan_with_hint():
    hint = "sql_id 123456 在历史里存的是归一化文本(带占位符),取计划与调优请用 gaussdb-sqltune 按 sql_id 123456 调优。"
    items = explain.convert({"sql": "select * from t_demo where id = $1", "plan": "", "analyzed": False,
                             "source": "sql_id=123456(statement_history)", "notes": ["statement_history 不可用"],
                             "findings": [], "normalized": True, "next_skill": "gaussdb-sqltune", "hint": hint})
    assert items[0]["metric"] == "未取到计划" and items[0]["value"] == hint and items[0]["objects"] == ["123456"]
    assert [i["metric"] for i in items[1:]] == ["附注"]


def test_notes_with_address_are_dropped_and_capped():
    notes = ["目标库不同,按 192.0.2.10 的实例取数", "说明一", "说明二", "说明三", "说明四"]
    items = explain.convert(_payload(notes=notes))
    kept = [i["value"] for i in _by(items, "执行计划", "附注")]
    assert kept == ["说明一", "说明二", "说明三"]
    assert not any("192.0.2" in i["summary"] for i in items)


def test_relation_maps_bare_name_to_single_known_table():
    assert explain.relation("Seq Scan on t_demo", ["public.t_demo"]) == "public.t_demo"
    assert explain.relation("Seq Scan on t_demo", ["a.t_demo", "b.t_demo"]) == "t_demo"
    assert explain.relation("Sort  (cost=1..2 rows=1 width=1)") == ""


def test_plain_instance_when_nothing_named():
    items = explain.convert(_payload(source="EXPLAIN 模板(explain.plan_text)", findings=[]))
    assert _by(items, "执行计划", "计划性质")[0]["objects"] == [INSTANCE]


@pytest.mark.parametrize("bad", [[], "text", {"plan": "x"}, {"source": "x"}])
def test_wrong_shape_raises(bad):
    with pytest.raises(RecordError):
        explain.convert(bad)
