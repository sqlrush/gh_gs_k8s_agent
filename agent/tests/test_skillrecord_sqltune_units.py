"""技能实测转台账条目 · sqltune(common/skillrecord/sqltune.py,对应 gaussdb-sqltune --format json)。

钉住:计划性质与根节点估算取计划原文;风险提示的对象把裸表名补成已知表的全名;hypopg 索引验证的代价、代价比原值;
统计前提点名要先 ANALYZE 的表;累计值口径写明「自统计清零以来」;突然变慢 / 计划变化按脚本判定的那个小时;
表统计、现有索引、列统计、相关参数、按小时趋势、执行历史、计划节点是逐行明细;连接名不进台账;
没有计划的几种输出(转交、系统 SQL、执行中、写语句)记「未取到计划」。样例是通用假名字。
"""
import pathlib
import sys

import pytest

_ROOT = pathlib.Path(__file__).resolve().parents[1]
sys.path.insert(0, str(_ROOT))

from common.skillrecord import sqltune  # noqa: E402
from common.skillrecord.base import DETAIL_KEY, RecordError  # noqa: E402

PLAN = ("Sort  (cost=1200.00..1210.00 rows=4000 width=16)\n"
        "  ->  Seq Scan on t_demo  (cost=0.00..1000.50 rows=4000 width=16)\n"
        "        Filter: (date(created_at) = '2026-03-01'::date)")
TREND = {
    "stats": {"calls": 800, "avg_ms": 35.5, "max_ms": 900.0, "min_ms": 1.0, "total_ms": 28400.0,
              "cpu_ms": 20000.0, "io_ms": 5000.0},
    "stats_note": "",
    "points": [{"hour": "2026-03-01 09:00", "calls": 100, "total_ms": 500.0, "since": "", "until": ""},
               {"hour": "2026-03-01 10:00", "calls": 120, "total_ms": 9000.0, "since": "", "until": ""}],
    "resets": [], "jump": {"hour": "2026-03-01 10:00", "avg_ms": 75.0, "baseline_ms": 5.0, "ratio": 15.0},
    "trend_note": "", "history": [{"hour": "2026-03-01 10:00", "runs": 3, "avg_ms": 80.0, "max_ms": 120.0,
                                   "plan_sig": "sig-b", "plan": ""}],
    "changes": [{"hour": "2026-03-01 10:00", "before_hour": "2026-03-01 08:00", "before_plan": "", "after_plan": ""}],
    "plan_note": "", "shift": None,
}


def _payload(**kw):
    evidence = {
        "version": "openGauss 5.0", "analyzed": False, "plan": PLAN,
        "findings": [{"kind": "seq_scan", "severity": "warn", "detail": "->  Seq Scan on t_demo  (cost=0.00..1000.50 rows=4000 width=16)",
                      "advice": "Full table scan"},
                     {"kind": "func_on_indexed_column", "severity": "warn",
                      "detail": "t_demo.created_at 上包了函数,索引用不上", "advice": "改写条件"}],
        "tables": [{"schema": "public", "name": "t_demo", "pages": 100, "tuples": 5000, "cur_pages": 120,
                    "kind": "r", "size_mb": 0.9}],
        "indexes": [{"table": "t_demo", "name": "idx_demo_created", "is_unique": False, "is_primary": False,
                     "pages": 20, "tuples": 5000, "definition": "CREATE INDEX idx_demo_created ON t_demo (created_at)"}],
        "columns": [{"table": "t_demo", "column": "created_at", "n_distinct": -0.5, "null_frac": 0.0, "avg_width": 8,
                     "correlation": 0.9}],
        "gucs": [{"name": "work_mem", "setting": "4096", "unit": "kB"}],
    }
    base = {"sql_id": "123456", "source": "statement_history", "schema": "public",
            "original_sql": "select * from t_demo where date(created_at) = $1", "evidence": evidence,
            "verified_indexes": [{"schema": "public", "table": "t_demo", "columns": "created_at",
                                  "ddl": "CREATE INDEX ON public.t_demo (created_at)", "orig_cost": 1210.0,
                                  "hypo_cost": 12.5, "speedup": 96.8, "used": True}],
            "index_verify_note": "", "derivation_report": "", "stats_prerequisite":
                "第一步由 DBA 在低峰对 public.t_demo 执行 ANALYZE（须作为主优化方案的第一条建议）。",
            "limits": "\n## 限制说明\n\n以下是这次做不到的部分与真实原因:\n\n- 索引实测不可用\n",
            "runtime_plan": "", "runtime_plan_pid": 0, "runtime_note": "", "kb_refs": [], "trend": TREND,
            "id_lookup": None, "conn": "demo-conn"}
    return dict(base, **kw)


def _by(items, category, metric=None):
    return [i for i in items if i["category"] == category and (metric is None or i["metric"] == metric)]


def _top(items):
    return [i for i in items if not i.get(DETAIL_KEY)]


def test_plan_and_risks_name_full_table():
    items = sqltune.convert(_payload())
    assert _by(items, "执行计划", "根节点估算总代价")[0]["value"] == "1210.00"
    assert _by(items, "执行计划", "计划性质")[0]["scope"].startswith("此刻（现做的 EXPLAIN 估算")
    seq = _by(items, "计划风险", "seq_scan")[0]
    func = _by(items, "计划风险", "func_on_indexed_column")[0]
    assert seq["objects"] == ["public.t_demo", "123456"] and seq["severity"] == 2
    assert func["objects"][0] == "public.t_demo"


def test_index_verification_values_verbatim():
    items = sqltune.convert(_payload())
    ver = {i["metric"]: i for i in _by(items, "索引验证")}
    assert ver["原计划代价（索引列 created_at）"]["value"] == 1210.0
    assert ver["加虚拟索引后代价（索引列 created_at）"]["value"] == 12.5
    assert ver["代价比(原/加索引后)（索引列 created_at）"]["value"] == 96.8
    assert ver["计划用上虚拟索引（索引列 created_at）"]["value"] is True
    assert all(i["objects"] == ["public.t_demo", "123456"] and "hypopg" in i["scope"] for i in ver.values())
    assert not any(i.get(DETAIL_KEY) for i in ver.values())


def test_stats_prerequisite_and_limits():
    items = sqltune.convert(_payload())
    pre = _by(items, "统计前提", "需先 ANALYZE")[0]
    assert pre["objects"] == ["public.t_demo"] and pre["severity"] == 0
    assert [i["value"] for i in _by(items, "限制说明")] == ["索引实测不可用"]


def test_trend_scopes():
    items = sqltune.convert(_payload())
    cum = _by(items, "语句累计统计")
    assert {i["metric"] for i in cum} >= {"执行次数", "平均耗时(ms)", "CPU 时间(ms)"}
    assert all("自统计清零以来" in i["scope"] and i["ts"] == "" for i in cum)
    jump = {i["metric"]: i for i in _by(items, "突然变慢")}
    assert jump["倍数"]["value"] == 15.0 and jump["倍数"]["ts"] == "2026-03-01 10:00:00"
    change = {i["metric"]: i["value"] for i in _by(items, "计划变化")}
    assert change == {"计划变化所在小时": "2026-03-01 10:00", "变化前那份计划所在小时": "2026-03-01 08:00"}


def test_shift_window_scope():
    shift = {"hour": "2026-03-01 08:00", "last_hour": "2026-03-01 11:00", "hours": 4, "avg_ms": 40.0,
             "baseline_ms": 4.0, "ongoing": True, "ratio": 10.0}
    items = sqltune.convert(_payload(trend=dict(TREND, shift=shift)))
    got = {i["metric"]: i for i in _by(items, "持续变慢")}
    assert got["持续小时数"]["value"] == 4 and got["仍在持续"]["value"] is True
    assert got["倍数"]["ts"] == "2026-03-01 11:00:00"


def test_detail_categories_and_no_connection_name():
    items = sqltune.convert(_payload())
    detail = {i["category"] for i in items if i.get(DETAIL_KEY)}
    assert detail == {"表统计", "现有索引", "列统计", "相关参数", "按小时趋势", "执行历史（按小时）", "计划节点"}
    guc = _by(items, "相关参数")[0]
    assert guc["metric"] == "work_mem(kB)" and guc["value"] == "4096"
    hourly = _by(items, "按小时趋势")
    assert hourly[0]["objects"] == ["123456"] and hourly[0]["ts"] == "2026-03-01 09:00:00"
    assert not any("demo-conn" in str(v) for i in items for v in i.values())


def test_analyzed_plan_scope_and_actual_root():
    plan = "Seq Scan on t_demo  (cost=0.00..10.00 rows=10 width=4) (actual time=0.010..0.900 rows=12 loops=1)"
    p = _payload()
    items = sqltune.convert(dict(p, evidence=dict(p["evidence"], analyzed=True, plan=plan)))
    kind = _by(items, "执行计划", "计划性质")[0]
    assert "EXPLAIN ANALYZE" in kind["scope"]
    assert _by(items, "执行计划", "根节点实际行数")[0]["value"] == "12"


def test_runtime_plan_names_session():
    plan = "Seq Scan on t_demo  (cost=0.00..10.00 rows=10 width=4)"
    items = sqltune.convert(_payload(runtime_plan=plan, runtime_plan_pid=4321, runtime_note="取自正在执行的会话"))
    run = _by(items, "运行态计划")
    assert run and all(i["objects"][0] == "会话 4321" for i in run)
    assert any(i["metric"] == "附注" for i in run)


@pytest.mark.parametrize("payload, objects", [
    ({"routed_to": "gaussdb-proctune", "procedure": "app.p_demo", "sql_id": ""}, ["app.p_demo"]),
    ({"skipped": True, "reason": "system-sql", "system_objects": ["pg_class"]}, ["pg_class"]),
    ({"sql_id": "123456", "status": "running", "pid": 4321, "note": "语句仍在执行"}, ["123456", "会话 4321"]),
])
def test_no_plan_outputs(payload, objects):
    items = sqltune.convert(payload)
    assert len(items) == 1 and items[0]["metric"] == "未取到计划" and items[0]["objects"] == objects


def test_write_statement_keeps_trend():
    items = sqltune.convert({"sql_id": "123456", "statement": "UPDATE", "plan_skipped": "write_statement",
                             "reason": "写语句不取计划", "next_step": "看执行历史", "original_sql": "update t_demo set a=1",
                             "trend": TREND})
    assert items[0]["metric"] == "未取到计划" and items[0]["value"] == "写语句不取计划"
    assert _by(items, "语句累计统计") and _by(items, "突然变慢")


@pytest.mark.parametrize("bad", [[], "x", {}, {"sql_id": "1"}])
def test_wrong_shape_raises(bad):
    with pytest.raises(RecordError):
        sqltune.convert(bad)
