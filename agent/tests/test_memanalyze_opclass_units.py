"""内存分析:不依赖改参数也能回答「哪类算子、哪条 SQL」(2026-12-01 v1.5.5,现场 P0 与第 5 项)。

现场反馈:回答把「resource_track_level 从 query 改为 operator,风险低[需人工执行]」当首要建议;生产参数固定,
且开了算子级采集冲高时仍是盲区。本文件守:
  1. 上下文名 → 算子类型的映射以 og5 实测为准(OG5_CONTEXTS 逐条记了实测来源),没见过的名字不猜;
  2. 此刻:按会话拆内存上下文,定位到「哪个会话、在跑哪条 SQL、内存在哪类算子」;
  3. 事后:SQL 执行历史 + 排序 / 哈希连接统计 + 执行计划,推断一律标「推断」并写依据;
  4. 改参数不作首要建议:能力探测原因是事实陈述,参数只在报告末尾附注里交 DBA 按配置基线评估;
  5. 采不到的层只在一处说一次;
  6. 新白名单脚本由生成器按实例视图生成,仓库 YAML 与生成器逐字一致。
全部不连库。
"""
import importlib.util
import pathlib
import re
import sys

import pytest

_ROOT = pathlib.Path(__file__).resolve().parents[1]
_SCRIPTS = _ROOT / "skills" / "gaussdb-memanalyze" / "scripts"
_REGISTRY = _ROOT / "scripts" / "registry" / "memanalyze"

_MODS = ("model", "thresholds", "util", "probe", "capability", "opclass", "collectors", "wlm",
         "opsnap", "opinfer", "oplayer", "render", "report")
for _m in _MODS + ("trend",):
    sys.modules.pop(_m, None)
sys.path.insert(0, str(_SCRIPTS))
sys.path.insert(0, str(_ROOT))


def _load(mod: str):
    spec = importlib.util.spec_from_file_location(mod, _SCRIPTS / f"{mod}.py")
    m = importlib.util.module_from_spec(spec)
    sys.modules[mod] = m
    spec.loader.exec_module(m)
    return m


(model, thresholds, util, probe, capability, opclass, collectors, wlm,
 opsnap, opinfer, oplayer, render, report) = [_load(m) for m in _MODS]

from common import access, guc_policy  # noqa: E402

TH = thresholds.default_thresholds()


class _Runner:
    """按脚本名给预置行(协议形态:全字符串,NULL 是空串);fail 里的脚本名抛 access.QueryError。"""

    def __init__(self, canned=None, fail=()):
        self.canned, self.fail, self.calls = canned or {}, fail, []

    def run(self, script, values=None):
        self.calls.append((script, values))
        if script in self.fail:
            raise access.QueryError("permission denied for %s" % script)
        rows = self.canned.get(script, [])
        return [{k: "" if v is None else str(v) for k, v in r.items()} for r in rows]


def _catalog(**slots):
    return model.Catalog(views={s: model.ViewInfo(name=n, columns=("x",), available=True) for s, n in slots.items()})


_FIELD_GUCS = {"enable_resource_track": "on", "resource_track_level": "query", "resource_track_cost": "100000",
               "enable_resource_record": "on", "work_mem": "286720", "max_connections": "5000"}


# --------------------------------------------------------------------------
# 1. 上下文名 → 算子类型(og5 openGauss-lite 5.0.3 实测,2026-12-01)
# --------------------------------------------------------------------------
# (contextname, parent, 归类):全部取自 og5 上一个会话跑只读大查询、另一个会话采 gs_session_memory_detail 的结果
OG5_CONTEXTS = [
    # 200 万行自连接(Hash Join):HashBatchContext 13.6 MB
    ("HashJoin_281452979017376", "ExecutorState", opclass.HASH_JOIN),
    ("Hash_281452979017376", "ExecutorState", opclass.HASH_JOIN),
    ("HashTableContext", "Hash_281456082998944", opclass.HASH_JOIN),
    ("HashBatchContext", "HashTableContext", opclass.HASH_JOIN),
    # group by id(HashAggregate):AggContext 16 MB、TupleHashTable 16 MB
    ("Agg_281452911646368", "ExecutorState", opclass.HASH_AGG),
    ("AggContext", "Agg_281452911646368", opclass.HASH_AGG),
    ("TupleHashTable", "AggContext", opclass.HASH_AGG),
    # order by payload(Sort)
    ("Sort_281442837583520", "ExecutorState", opclass.SORT),
    ("TupleSort main", "Sort_281442837583520", opclass.SORT),
    # sum() over (partition by …)(WindowAgg)
    ("WindowAgg_281456082998944", "ExecutorState", opclass.WINDOW),
    ("WindowAgg_Partition", "WindowAgg_281456082998944", opclass.WINDOW),
    ("WindowAgg_Aggregates", "WindowAgg_281456082998944", opclass.WINDOW),
    # Nested Loop + Materialize
    ("Material_281453212260000", "ExecutorState", opclass.MATERIAL),
    # EXCEPT(HashSetOp):SetOp hash table 16 MB
    ("SetOp_281446130177696", "ExecutorState", opclass.SETOP),
    ("SetOp hash table", "SetOp_281446130177696", opclass.SETOP),
    ("TupleHashTable", "SetOp hash table", opclass.SETOP),
    ("SetOp", "SetOp_281446130177696", opclass.SETOP),
    # WITH … 被引用两次(CTE Scan):CteScan_ 16.5 MB
    ("CteScan_281452911646368", "ExecutorState", opclass.CTE),
    # 同一批查询里本身只占 KB 级的执行器上下文
    ("SeqScan_281446130177696", "ExecutorState", opclass.EXEC_OTHER),
    ("SubqueryScan_281446130177696", "ExecutorState", opclass.EXEC_OTHER),
    ("NestLoop_281453212260000", "ExecutorState", opclass.EXEC_OTHER),
    ("Limit_281453212260000", "ExecutorState", opclass.EXEC_OTHER),
    ("Append_281446130177696", "ExecutorState", opclass.EXEC_OTHER),
    ("ExecutorState", "PortalHeapMemory", opclass.EXEC_OTHER),
    ("ExprContext", "SeqScan_281446130177696", opclass.EXEC_OTHER),
    # 非算子(og5 全量采样,836 个线程各一份)
    ("StorageTopMemoryContext", "ThreadTopMemoryContext", opclass.STORAGE),
    ("ResourceOwnerCxt", "StorageTopMemoryContext", opclass.STORAGE),
    ("LocalSysCacheTopMemoryContext", "DefaultTopMemoryContext", opclass.CACHE),
    ("LocalSysCacheShareMemoryContext", "LocalSysCacheTopMemoryContext", opclass.CACHE),
    ("pg_class_oid_index", "LocalSysCacheMyDBMemoryContext", opclass.CACHE),
    ("PLpgSQL function cache", "SessionCacheMemoryContext", opclass.CACHE),
    ("PathGenerateContext_2", "PathGenerateContext_1", opclass.PLANNER),
    ("QueryRewriteContext_3", "PathGenerateContext_1", opclass.PLANNER),
    ("OptimizerTopMemoryContext", "ThreadTopMemoryContext", opclass.PLANNER),
    ("ThreadTopMemoryContext", "", opclass.BASE),
    ("CBBTopMemoryContext", "ThreadTopMemoryContext", opclass.BASE),
    ("gs_signal", "ThreadTopMemoryContext", opclass.UNKNOWN),
]


@pytest.mark.parametrize("name,parent,kind", OG5_CONTEXTS)
def test_og5_context_names_map_to_operator_classes(name, parent, kind):
    assert opclass.classify(name, parent) == kind


def test_names_never_seen_on_a_real_instance_are_not_guessed():
    """没在实例上见过的节点类型(含 GaussDB 向量化算子)挂在执行器下只归「其他执行器内存」,不猜成哈希连接 / 排序。"""
    assert opclass.classify("VecHashJoin_1234", "ExecutorState") == opclass.EXEC_OTHER
    assert opclass.classify("VecSort_1234", "ExecutorState") == opclass.EXEC_OTHER
    assert opclass.classify("SomethingNew", "") == opclass.UNKNOWN
    assert opclass.classify("TupleHashTable", "") == opclass.EXEC_OTHER


def test_gaussdb_small_context_group_is_its_own_class():
    """GaussDB 25.1.32 文档:小于 8 KB 的上下文汇总成 TempSmallContextGroup,usedsize 是个数 —— 不能当某个算子。"""
    assert opclass.classify("TempSmallContextGroup", "ThreadTopMemoryContext") == opclass.SMALL


@pytest.mark.parametrize("node,kind", [
    ("Hash Join", opclass.HASH_JOIN), ("Hash", opclass.HASH_JOIN), ("HashAggregate", opclass.HASH_AGG),
    ("Sort", opclass.SORT), ("WindowAgg", opclass.WINDOW), ("Materialize", opclass.MATERIAL),
    ("HashSetOp Except", opclass.SETOP), ("CTE Scan", opclass.CTE),
    ("Seq Scan", None), ("Subquery Scan", None), ("Aggregate", None), ("Nested Loop", None),
])
def test_plan_node_names_from_og5_plans(node, kind):
    assert opclass.plan_kind(node) == kind


# --------------------------------------------------------------------------
# 2. 此刻:按会话拆内存上下文(og5 实测形态:哈希聚合会话 + 哈希连接会话 + 后台线程)
# --------------------------------------------------------------------------
_MiB = 1024 * 1024


def _ctx(sessid, stype, name, parent, mb, total_mb):
    return {"sessid": sessid, "sesstype": stype, "contextname": name, "parent": parent,
            "totalsize": int(mb * _MiB), "usedsize": int(mb * _MiB), "sess_total": int(total_mb * _MiB)}


_SNAP_ROWS = [
    _ctx("1796124742.4122", "postgres", "TupleHashTable", "AggContext", 16.0, 42.4),
    _ctx("1796124742.4122", "postgres", "AggContext", "Agg_281452911646368", 16.0, 42.4),
    _ctx("1796124742.4122", "postgres", "LocalSysCacheShareMemoryContext", "LocalSysCacheTopMemoryContext", 4.5, 42.4),
    _ctx("1796124742.4122", "postgres", "Agg_281452911646368", "ExecutorState", 1.1, 42.4),
    _ctx("1796124742.4123", "postgres", "HashBatchContext", "HashTableContext", 13.6, 22.1),
    _ctx("1796124742.4123", "postgres", "LocalSysCacheShareMemoryContext", "LocalSysCacheTopMemoryContext", 4.5, 22.1),
    _ctx("1795866881.281439297656480", "WDRSnapshot", "LocalSysCacheShareMemoryContext",
         "LocalSysCacheTopMemoryContext", 4.5, 21.8),
]
_ACTIVITY = {
    "4122": {"usename": "app", "application_name": "batch", "state": "active", "unique_sql_id": "3490713352",
             "query": "select id from (select id, count(*) c, sum(amount) s from demo_mem.big_orders group by id) s"},
    "4123": {"usename": "app", "application_name": "web", "state": "active", "unique_sql_id": "3045863753",
             "query": "select count(*) from demo_mem.big_orders a join demo_mem.big_orders b on a.id = b.id"},
    "281439297656480": {"usename": "omm", "application_name": "WDRSnapshot", "state": "idle", "query": ""},
}


def _snapshot_l5(rows=_SNAP_ROWS, gucs=_FIELD_GUCS):
    cap = capability.assess(dict(gucs), _catalog(wlm_operator="gs_wlm_operator_statistics"))
    cat = _catalog(session_ctx="gs_session_memory_detail", wlm_operator="gs_wlm_operator_statistics")
    runner = _Runner({opsnap.SCRIPT: rows})
    return oplayer.live(runner, cat, cap, TH, 20, _ACTIVITY), runner


def test_live_snapshot_names_the_session_the_sql_and_the_operator_class():
    d, runner = _snapshot_l5()
    assert d.available and d.dimension == model.DIM_OPERATOR
    assert "gs_session_memory_detail" in d.source
    # 哪个会话、哪条 SQL、哪类算子、依据哪个上下文
    assert "1796124742.4122" in d.headline and "unique_sql_id 3490713352" in d.headline
    assert opclass.HASH_AGG in d.headline and "TupleHashTable" in d.headline
    sql, op = d.headers.index("正在执行的 SQL"), d.headers.index("算子内存（依据的上下文）")
    hj = next(r for r in d.rows if r[0] == "1796124742.4123")
    assert "unique_sql_id 3045863753" in hj[sql] and hj[op].startswith(opclass.HASH_JOIN) and "HashBatchContext" in hj[op]
    wdr = next(r for r in d.rows if r[0].endswith("281439297656480"))
    assert "没有在跑" in wdr[op] and "没有正在执行的语句" in wdr[sql]
    # 库内只取 Top 会话 × Top 上下文;参数没开就不去撞 WLM 算子视图
    assert (opsnap.SCRIPT, {"per_session": opsnap.PER_SESSION, "limit": opsnap.SESSIONS * opsnap.PER_SESSION}) \
        in runner.calls
    assert all("wlm_operator" not in c[0] for c in runner.calls)


def test_big_operator_memory_becomes_a_finding_with_session_and_sql():
    rows = [_ctx("9.4200", "postgres", "HashBatchContext", "HashTableContext", 2048, 2100)]
    d, _r = _snapshot_l5(rows=rows)
    f = next(x for x in d.findings if x.code == "MEM_SESSION_OPERATOR")
    assert opclass.HASH_JOIN in f.evidence and "HashBatchContext" in f.evidence and "9.4200" in f.evidence


def test_sessions_without_operators_say_it_is_not_an_operator():
    rows = [_ctx("1.1", "postgres", "StorageTopMemoryContext", "ThreadTopMemoryContext", 1.2, 113),
            _ctx("1.1", "postgres", "LocalSysCacheTopMemoryContext", "DefaultTopMemoryContext", 60, 113)]
    d, _r = _snapshot_l5(rows=rows)
    assert "没有在跑的排序 / 哈希这类算子" in d.headline and "不是某条 SQL 的算子" in d.headline


def test_group_sessions_keeps_script_order_and_limit():
    rows = [_ctx("s%d" % i, "postgres", "ExecutorState", "PortalHeapMemory", 1, 100 - i) for i in range(8)]
    sessions = opsnap.group_sessions(rows, limit=3)
    assert [s.sessid for s in sessions] == ["s0", "s1", "s2"]


def test_live_falls_back_to_sort_hash_stats_when_session_contexts_fail():
    cap = capability.assess(dict(_FIELD_GUCS), _catalog())
    cat = _catalog(session_ctx="gs_session_memory_detail", stmt_summary="dbe_perf.statement")
    runner = _Runner({opinfer.SORT_HASH_SCRIPT: [_STATS[0]]}, fail=(opsnap.SCRIPT,))
    d = oplayer.live(runner, cat, cap, TH, 20, {})
    assert d.available and "按会话拆内存上下文没取到" in d.note and "不是此刻的快照" in d.note


# --------------------------------------------------------------------------
# 3. 事后:SQL 执行历史 + 排序 / 哈希连接统计 + 执行计划推断(标「推断」并写依据)
# --------------------------------------------------------------------------
# og5 statement_history 里的真实计划(group by id 的 HashAggregate;常量被脱敏成 '***')
_PLAN_HASHAGG = """Datanode Name: og5
Subquery Scan on s  (cost=100955.13..176895.27 rows=1990933 width=4) (actual time=574.633..46387.437 rows=2000000 loops=1)
  Filter: (CASE WHEN (s.id = '***') THEN (pg_sleep('***'::double precision))::text ELSE '***'::text END IS NOT NULL)
  ->  HashAggregate  (cost=100955.13..136876.51 rows=2000938 width=48) (actual time=574.618..1227.408 rows=2000000 loops=1)
        Group By Key: big_orders.id
        ->  Seq Scan on big_orders  (cost=0.00..65510.38 rows=2000938 width=8) (actual time=0.005..109.790 rows=2001000 loops=1)
"""
# og5 EXPLAIN(不带 actual)的哈希连接
_PLAN_HASHJOIN = """Aggregate  (cost=233701.40..233701.42 rows=1 width=8)
  ->  Hash Join  (cost=86809.74..228724.07 rows=1990933 width=0)
        Hash Cond: (a.id = b.id)
        ->  Seq Scan on big_orders a  (cost=0.00..65510.38 rows=2000938 width=4)
        ->  Hash  (cost=65510.38..65510.38 rows=2000938 width=4)
              ->  Seq Scan on big_orders b  (cost=0.00..65510.38 rows=2000938 width=4)
"""
# og5 dbe_perf.statement 实测(KB):CTE 查询的落盘排序 + 哈希连接;单独的哈希连接
_STATS = [
    {"unique_sql_id": "2770654012", "user_name": "app", "n_calls": "1", "sort_count": "1", "sort_mem_used": "0",
     "sort_spill_size": "279992", "hash_count": "1", "hash_mem_used": "12888", "hash_spill_size": "41038",
     "query": "with c as (select id, payload from demo_mem.big_orders order by payload) select count(*) from c c1, c c2"},
    {"unique_sql_id": "3045863753", "user_name": "app", "n_calls": "3", "sort_count": "0", "sort_mem_used": "0",
     "sort_spill_size": "0", "hash_count": "3", "hash_mem_used": "38664", "hash_spill_size": "123114",
     "query": "select count(*) from demo_mem.big_orders a join demo_mem.big_orders b on a.id = b.id"},
]


def test_plan_inference_picks_the_biggest_work_mem_operator():
    op = opinfer.infer(_PLAN_HASHAGG)
    assert (op.kind, op.name, op.rows, op.width, op.actual) == (opclass.HASH_AGG, "HashAggregate", 2000000, 48, True)
    hj = opinfer.infer(_PLAN_HASHJOIN)
    assert (hj.kind, hj.name, hj.actual) == (opclass.HASH_JOIN, "Hash", False)       # 建哈希表的一侧
    assert opinfer.infer_text(op).startswith("推断：") and "实际 2000000 行 × 48 字节" in opinfer.infer_text(op)
    assert opinfer.infer("Datanode Name: og5\nResult  (cost=0.00..0.01 rows=1 width=0)") is None


def test_unparsable_plan_is_not_reported_as_no_operator():
    """表格式等认不出的计划:说认不出、交给 gaussdb-explain,不能说成「计划里没有吃 work_mem 的算子」。"""
    pretty = " id |  operation  | E-rows | E-width\n  1 | ->  Sort    |   2000 |     132"
    assert "认不出" in opinfer._cell_of(pretty) and "gaussdb-explain" in opinfer._cell_of(pretty)
    assert opinfer._cell_of(_PLAN_HASHAGG).startswith("推断：HashAggregate")


def _history_l5(runner, l4_rows):
    cap = capability.assess(dict(_FIELD_GUCS), _catalog())
    cat = _catalog(stmt_summary="dbe_perf.statement")
    l4 = model.DimResult(dimension=model.DIM_SQL, available=True, source=wlm.HIST_SOURCE,
                         headers=["query_id", "开始时间", "耗时(ms)", "内存(执行历史)", "SQL"], rows=l4_rows)
    return oplayer.history(runner, cat, cap, TH, 20, l4)


def test_history_marks_inference_and_says_on_what_basis():
    runner = _Runner({opinfer.SORT_HASH_SCRIPT: _STATS, opinfer.PLAN_SCRIPT: [{"query_plan": _PLAN_HASHAGG}]})
    l4 = [["3490713352", "2026-12-01 19:00:25", "46387", "900 MB", "select id from (select id, count(*) c …"]]
    d = _history_l5(runner, l4)
    assert d.available and d.rows[0][0] == "3490713352" and d.rows[0][1] == "900 MB"   # 执行历史的 SQL 在前
    assert d.rows[0][4].startswith("推断：HashAggregate")
    # 2026-12-01 v1.5.6(Harbor E04):标题行直说「按执行计划粗估，不是实测」;说明里点明 explain 给的是现在的估算计划
    assert "推断（按执行计划粗估，不是实测）：HashAggregate" in d.headline
    assert "不是实测内存" in d.note and "依据执行计划" in d.headers[4]
    assert "要写明是推断" in d.note and "不是当时实际执行的计划" in d.note
    # 统计名单里的 SQL 接在后面,实测的排序 / 哈希连接带上
    cte = next(r for r in d.rows if r[0] == "2770654012")
    assert cte[2] == "0.0 MB / 273 MB" and cte[3] == "12.6 MB / 40.1 MB"
    assert "哈希聚合、集合运算、物化不计入" in d.note


def test_history_plan_lookup_failure_is_said_once_and_points_to_explain():
    runner = _Runner({opinfer.SORT_HASH_SCRIPT: _STATS}, fail=(opinfer.PLAN_SCRIPT,))
    d = _history_l5(runner, [])
    assert d.available and [r[0] for r in d.rows] == ["2770654012", "3045863753"]   # 照脚本的排序(平均每次内存 + 落盘)
    assert "gaussdb-explain" in d.note and "推断" not in d.headline
    assert "单条内存（执行历史）" not in d.headers, "没有执行历史这一来源时不出整列「—」"
    assert sum(1 for c in runner.calls if c[0] == opinfer.PLAN_SCRIPT) == 1, "取计划失败就不再逐条去试"


def test_history_without_any_source_is_one_sentence():
    runner = _Runner(fail=(opinfer.SORT_HASH_SCRIPT,))
    d = _history_l5(runner, [])
    assert not d.available and "这一项无法查询" in d.note
    assert "resource_track_level" not in d.note, "参数原因只在报告末尾的附注里说一次"


def test_huge_sort_or_hash_per_execution_is_a_finding():
    row = dict(_STATS[1], n_calls="1", hash_mem_used=str(2 * 1024 * 1024))
    d = _history_l5(_Runner({opinfer.SORT_HASH_SCRIPT: [row],
                             opinfer.PLAN_SCRIPT: [{"query_plan": _PLAN_HASHAGG}]}), [])
    assert [f.code for f in d.findings] == ["MEM_SQL_SORT_HASH"]
    assert "内存 + 落盘，实测统计" in d.findings[0].evidence
    assert "按执行计划推断：HashAggregate" in d.findings[0].evidence


# --------------------------------------------------------------------------
# 4. 改参数不作首要建议;L5 不可用的说法不是动作建议
# --------------------------------------------------------------------------
def _field_evidence(l5):
    cap = capability.assess(dict(_FIELD_GUCS), _catalog(wlm_operator="gs_wlm_operator_statistics"))
    dims = [model.DimResult(dimension=model.DIM_INSTANCE, available=True, source="gs_total_memory_detail",
                            headers=["k", "v"], rows=[["dynamic_used_memory", "36.5 GB"]], headline="动态内存 36.5 GB"),
            model.DimResult(dimension=model.DIM_CONTEXT, available=True, source="gs_session_memory_detail",
                            headers=["memory context", "归类"], rows=[["StorageTopMemoryContext", opclass.STORAGE]]),
            model.DimResult(dimension=model.DIM_SESSION, available=True, source="dbe_perf.session_memory",
                            headers=["会话", "峰值"], rows=[["1.1", "113 MB"]]),
            model.degraded(model.DIM_SQL, "中间件只回了「执行失败」"),
            l5,
            model.DimResult(dimension=model.DIM_CONFIG, available=True, source="pg_settings", headers=["GUC", "值"],
                            rows=[["resource_track_level", "query"]], headline="resource_track_level query")]
    return model.MemEvidence(conn="c", target="t", mode="snapshot", capability=cap,
                             catalog=_catalog(instance="gs_total_memory_detail"), dims=dims, findings=[])


def test_parameters_are_an_appendix_not_an_action():
    l5, _r = _snapshot_l5()
    out = report.render_markdown(_field_evidence(l5))
    assert "需人工执行" not in out and "风险低" not in out and "需设为" not in out
    head = out.split("## 附：")[0]
    assert "resource_track_level = query" not in head, "参数事实只在末尾附注里出现"
    tail = out.split("## 附：")[1]
    assert out.index("## 附：") > out.index("## L5 算子") and out.index("## 附：") > out.index("## L6 配置面")
    assert "resource_track_level = query" in tail and "resource_track_cost（本实例 = 100000）" in tail
    assert "StorageTopMemoryContext" in tail and "按配置基线评估" in tail
    assert guc_policy.violations(out) == []


def test_capability_reasons_are_facts():
    cap = capability.assess({"enable_resource_track": "off", "enable_resource_record": "off"}, _catalog())
    for reason in cap.reasons.values():
        assert "需设为" not in reason and "需人工执行" not in reason
    assert capability.param_facts(cap, historical=True) == (cap.reasons["L5"], cap.reasons["history"])


def test_l5_blind_reason_no_longer_asks_for_operator_level():
    cap = capability.assess(dict(_FIELD_GUCS), _catalog(wlm_operator="gs_wlm_operator_statistics"))
    d = wlm.collect_operator(_Runner(), _catalog(wlm_operator="v"), cap, TH, 10)
    assert "要 resource_track_level=operator" not in d.note and "这一项无法查询" in d.note


# --------------------------------------------------------------------------
# 5. 采不到的层只在一处说一次
# --------------------------------------------------------------------------
def test_blind_layers_are_named_once_and_l5_with_an_alternative_is_not_blind():
    l5, _r = _snapshot_l5()
    out = report.render_markdown(_field_evidence(l5))
    probe_block = out.split("## 能力与视图探测")[1].split("## Deterministic")[0]
    assert "L5 算子级（gs_session_memory_detail，按会话拆内存上下文，此刻）" in probe_block
    blind = probe_block.split("- 采不到：")[1].split("\n")[0]
    assert blind.startswith("L4 SQL 级（") and "L5" not in blind
    assert out.count("中间件只回了「执行失败」") == 1
    assert "## L4 SQL" not in out and "⚠不可用" not in out and "不可用：" not in out


def test_history_says_realtime_layers_are_gone_once():
    ev = model.MemEvidence(conn="c", target="t", mode="history",
                           capability=capability.assess(dict(_FIELD_GUCS), _catalog()), catalog=_catalog(),
                           dims=[model.degraded(d, "实时视图，冲高过去后不保留当时的数据，history 模式回看不了")
                                 for d in (model.DIM_INSTANCE, model.DIM_CONTEXT, model.DIM_SESSION)])
    out = report.render_markdown(ev)
    assert out.count("回看不了") == 1 and "> 注：" not in out


def test_l4_with_a_fallback_source_is_not_listed_as_blind():
    """原来先看能力探测:enable_resource_track=off 时 L4 换到 SQL 执行历史取到了数据,开头还写「采不到」。"""
    cap = capability.assess({"enable_resource_track": "off"}, _catalog())
    l4 = model.DimResult(dimension=model.DIM_SQL, available=True, source=wlm.HIST_SOURCE, headers=["a"], rows=[["1"]])
    ev = model.MemEvidence(conn="c", target="t", mode="snapshot", capability=cap, catalog=_catalog(), dims=[l4])
    out = report.render_markdown(ev)
    assert "L4 SQL 级（statement_history" in out.split("- 有数据：")[1].split("\n")[0]


# --------------------------------------------------------------------------
# L2:占大头的上下文说清是什么(现场 StorageTopMemoryContext 28%)
# --------------------------------------------------------------------------
def test_storage_context_is_explained_as_non_operator():
    rows = [{"contextname": "StorageTopMemoryContext", "totalsize": 7e9, "freesize": 0, "usedsize": 7.0e9},
            {"contextname": "LocalSysCacheTopMemoryContext", "totalsize": 1e9, "freesize": 0, "usedsize": 1e9}]
    d = collectors.collect_context(_Runner({"memanalyze.context": rows}), _catalog(session_ctx="gs_session_memory_detail"),
                                   TH, 10)
    assert d.rows[0][-1] == opclass.STORAGE and opclass.STORAGE in d.headline
    ev = next(f.evidence for f in d.findings if "StorageTopMemoryContext" in f.metric)
    assert "不属于任何算子" in ev and "算子级资源跟踪也记不到" in ev


def test_json_contract_only_grows():
    l5, _r = _snapshot_l5()
    payload = l5.to_dict()
    assert {"dimension", "available", "headline", "rows", "headers", "note"} <= set(payload)
    assert payload["source"].startswith("gs_session_memory_detail")
    assert "source" not in model.DimResult(dimension="x").to_dict()


# --------------------------------------------------------------------------
# 6. 白名单脚本:生成器 ↔ 仓库 YAML 逐字一致;新脚本只读、有 LIMIT
# --------------------------------------------------------------------------
def _gen():
    sys.path.insert(0, str(_ROOT))
    from grmp_middleware import grmp_gen_memanalyze as g
    return g


def _header_view(text: str):
    view = re.search(r"^#\s+视图\s+(\S+)\s*$", text, re.M).group(1)
    cols = re.search(r"^#\s+列\s+(.+)$", text, re.M).group(1)
    return model.ViewInfo(name=view, columns=tuple(c.strip() for c in cols.split(",")), available=True)


@pytest.mark.parametrize("spec", _gen().SPECS, ids=lambda s: s[1])
def test_registry_yaml_matches_the_generator(spec):
    from common.grmp.script import load_script
    fname, name, _desc, _slot, build, params = spec
    path = _REGISTRY / fname
    rec = load_script(path)
    assert rec.script_name == name
    assert rec.script_content.strip() == build(_header_view(path.read_text(encoding="utf-8"))).strip()


@pytest.mark.parametrize("fname", ["session_ctx_top.yaml", "sql_sort_hash.yaml"])
def test_new_scripts_are_read_only_and_bounded(fname):
    sql = (_REGISTRY / fname).read_text(encoding="utf-8").split("sql: |", 1)[1]
    assert "LIMIT {{limit}}" in sql
    assert not re.search(r"\b(INSERT|UPDATE|DELETE|ALTER|ANALYZE|SET|CREATE|DROP)\b", sql.split("params:")[0], re.I)


def test_generator_fills_missing_numeric_columns_with_zero():
    g = _gen()
    vi = model.ViewInfo(name="dbe_perf.statement", columns=("unique_sql_id", "user_name", "query", "n_calls"),
                        available=True)
    sql = g.sql_sort_hash(vi)
    assert "0 AS hash_mem_used" in sql and "NULL AS hash_mem_used" not in sql


def test_activity_script_carries_unique_sql_id_for_the_session_sql():
    assert "unique_sql_id" in (_REGISTRY / "activity.yaml").read_text(encoding="utf-8").split("sql: |")[1]
    act = collectors.activity_map(_Runner({"memanalyze.activity": [
        {"sessionid": "4122", "pid": "281452911646368", "usename": "app", "application_name": "batch",
         "state": "active", "query": "select 1", "unique_sql_id": "3490713352"}]}),
        _catalog(activity="pg_stat_activity"))
    assert act["4122"]["unique_sql_id"] == "3490713352"
    assert collectors.activity_of("1796124742.4122", act)["query"] == "select 1"
