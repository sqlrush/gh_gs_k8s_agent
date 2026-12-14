"""高层函数的扁平化(二):语句与变化 —— TopSQL、慢 SQL、SQL PATCH、计划绑定、任务、操作日志、参数历史与差异、
备份、可恢复时间段、平台巡检。响应样例照 catalog 的 response_fields 造,参数名每次都按真实登记校验。"""
from __future__ import annotations

import json

import pytest

from mgmt_fake import INSTANCE_ID, PLATFORM, REG, ms, session

from common.grmp.errors import ApiTimeout
from common.mgmt.backups import MAX_RESTORE_DAYS
from common.mgmt import (apis, backup_policy, backups, operations, param_diff, param_history, plan_bindings,
                         platform_inspection_items, platform_inspections, restorable_window, slow_sql_detail,
                         slow_sql_list, sql_patches, tasks, top_sql)

W = ("2026-12-11 09:00:00", "2026-12-11 10:00:00")
DAY = ("2026-12-10 10:00:00", "2026-12-11 10:00:00")


def test_top_sql():
    s = session({})
    res = top_sql(s, *W, limit=500)
    sent = s._runner.called(apis.T_TOPSQL)[0]
    assert sent["start_time"] == "2026-12-11T01:00:00Z" and sent["end_time"] == "2026-12-11T02:00:00Z"
    assert sent["limit"] == "100" and sent["offset"] == "1"
    row = res.rows[0]
    assert row["calls"] == 3608 and row["db_time"] == 360.06 and row["cpu_percent"] == 0.03
    assert row["time"] == "2026-12-11 09:55:23" and row["unique_sql_id"] == 1252930335


def test_slow_sql_list_units_normalised_to_ms():
    s = session({})
    res = slow_sql_list(s, *W, threshold=0)
    sent = s._runner.called(apis.G_SLOW_LIST)[0]
    assert sent["instance_id"] == sent["body_instance_id"] == INSTANCE_ID
    assert sent["threshold"] == "1" and json.loads(sent["node_ids"]) == ["n1", "n2"]
    assert [r["sql_id"] for r in res.rows] == ["s2", "s1"], "按平均耗时倒序"
    s2, s1 = res.rows
    assert s1["avg_exec_ms"] == 2500 and s1["avg_cpu_ms"] == 1000 and s1["avg_io_ms"] == 500, "GaussDB 是微秒"
    assert s2["node_role"] == "standby" and s1["buffer_hit_ratio"] == 99.5
    t = session({}, enabled=set(PLATFORM) - {apis.G_SLOW_LIST})
    trow = slow_sql_list(t, *W, node="primary", sql_id="s1").rows[0]
    assert trow["avg_exec_ms"] == 2500, "TPOPS 本来就是毫秒"
    tsent = t._runner.called(apis.T_SLOW_LIST)[0]
    assert json.loads(tsent["node_ids"]) == ["n1"] and "sql_id" not in tsent, "TPOPS 的慢 SQL 列表不收 sql_id"


def test_slow_sql_detail_both_time_forms():
    s = session({})
    res = slow_sql_detail(s, *W, sql_id="s1")
    assert [r["start_time"] for r in res.rows] == ["2026-12-11 08:59:00", "2026-12-11 09:00:02"]
    assert res.rows[1]["finish_time"] == "2026-12-11 09:00:04" and res.rows[1]["elapsed_ms"] == 2000
    sub = {"slow_sql_details": [{"sql_id": "s1", "node_id": "n1", "start_time": ms(W[0]) + 900,
                                 "finish_time": ms(W[0]) + 2060}]}
    assert slow_sql_detail(session({apis.G_SLOW_DETAIL: sub}), *W, sql_id="s1").rows[0]["elapsed_ms"] == 1160, \
        "耗时按原始毫秒算,不按只到秒的库钟文本"
    assert res.rows[0]["elapsed_ms"] is None
    t = session({}, enabled=set(PLATFORM) - {apis.G_SLOW_DETAIL})
    trow = slow_sql_detail(t, *W, sql_id="s1").rows[0]
    assert (trow["start_time"], trow["elapsed_ms"]) == ("2026-12-11 09:00:02", 2000)
    assert slow_sql_detail(s, *W).status == "bad_params"


def _many_details(n):
    def build(typed):
        t0 = typed["start_time"]
        return {"slow_sql_details": [{"sql_id": "s1", "node_id": "n1", "start_time": t0 + i * 1000,
                                      "finish_time": t0 + i * 1000 + (i % 97) * 1000} for i in range(n)]}
    return build


def test_slow_sql_detail_capped_with_note():
    s = session({apis.T_SLOW_DETAIL: _many_details(11907)}, enabled=set(PLATFORM) - {apis.G_SLOW_DETAIL})
    res = slow_sql_detail(s, *W, sql_id="s1")
    assert res.ok and len(res.rows) == 50 and "共 11907 行,只取前 50 行" in res.note
    assert {r["elapsed_ms"] for r in res.rows} == {96000}, "留耗时最长的"
    assert [r["start_time"] for r in res.rows] == sorted(r["start_time"] for r in res.rows), "交出来按开始时间排"
    assert len(res.raw["slow_sql_details"]) == 50 and res.raw["total_rows"] == 11907, "raw 也只留这些行"
    assert len(slow_sql_detail(s, *W, sql_id="s1", limit=5000).rows) == 200, "上限封顶"
    small = slow_sql_detail(session({}), *W, sql_id="s1")
    assert len(small.rows) == 2 and "只取前" not in small.note


def test_sql_patches_and_plan_bindings():
    s = session({})
    res = sql_patches(s, sql_id="s1")
    assert res.rows == ({"node_id": "n1", "sql_id": "s1", "patch_name": "p1", "hint": "tablescan(t)",
                         "patch_status": "ENABLE"},)
    assert sql_patches(s, sql_id="s1", node="standby").rows[0]["node_id"] == "n2"
    assert sql_patches(s).status == "bad_params"
    t = session({}, enabled=set(PLATFORM) - {apis.G_SQL_PATCH})
    assert sql_patches(t, sql_id="s1").rows[0]["patch_name"] == "p2"
    plans = plan_bindings(s, sql_id="s1")
    assert plans.rows[0] == {"node_id": "n1", "sql_id": "s1", "plan_id": "pl1", "sql_hash": "abc", "status": "bound",
                             "cost": 123.5, "outline": "Index Scan"}
    sent = s._runner.called(apis.G_PLAN_BINDINGS)[0]
    assert sent["node_id"] == "n1" and sent["page_size"] == "20" and sent["offset"] == "0", "计划绑定的页码从 0 起"


def test_tasks_filtered_to_instance():
    s = session({})
    res = tasks(s, *DAY)
    sent = s._runner.called(apis.G_TASKS)[0]
    assert int(sent["start_time"]) == ms(DAY[0]) and int(sent["end_time"]) == ms(DAY[1])
    assert [r["job_id"] for r in res.rows] == ["j2", "j1"], "按创建时间倒序,别的实例的筛掉"
    assert res.rows[1] == {"job_id": "j1", "name": "修改参数模板", "instance_id": INSTANCE_ID, "status": "Completed",
                           "progress_pct": 100, "created_at": "2026-12-11 07:00:00", "ended_at": "2026-12-11 07:01:00",
                           "fail_reason": ""}
    assert "属于本实例的 2 条" in res.note


def test_operations_filtered_and_iso_params():
    s = session({})
    res = operations(s, *DAY)
    sent = s._runner.called(apis.T_OPERATIONS)[0]
    assert sent["start_time"] == "2026-12-10T02:00:00Z" and sent["end_time"] == "2026-12-11T02:00:00Z"
    assert [r["trace_name"] for r in res.rows] == ["修改自动备份策略"]
    assert res.rows[0]["occur_time"] == "2026-12-11 08:12:40" and "与本实例相关的 1 条" in res.note
    assert operations(session({}, enabled=set(PLATFORM) - {apis.T_OPERATIONS})).status == "not_enabled"


def test_param_history_and_diff():
    s = session({})
    res = param_history(s, end="2026-12-11 10:00:00")
    assert s._runner.called(apis.G_PARAM_HISTORY)[0]["config_id"] == "cfg-1", "模板 id 按「实例名-params」找到"
    assert [r["parameter_name"] for r in res.rows] == ["work_mem"] and res.rows[0]["updated_at"] == "2026-12-11 07:00:00"
    assert "时间窗内的 1 条" in res.note and "参数模板 id 取自参数模板列表里名为 core-db-params 的模板" in res.note
    mine = session({})
    assert param_history(mine, config_id="cfg-9").ok and not mine._runner.called(apis.G_CONFIG_TEMPLATES)
    assert mine._runner.called(apis.G_PARAM_HISTORY)[0]["config_id"] == "cfg-9"
    diff = param_diff(s)
    assert diff.rows == ({"name": "work_mem", "instance_value": "4MB", "platform_value": "64MB", "same": False},)


def test_backups_gaussdb_then_tpops():
    s = session({})
    res = backups(s, "2026-12-09 00:00:00", "2026-12-11 10:00:00")
    sent = s._runner.called(apis.G_BACKUPS)[0]
    assert sent["begin_time"] == "2026-12-08T16:00:00Z" and sent["instance_id"] == INSTANCE_ID
    assert [r["backup_id"] for r in res.rows] == ["b2", "b1"]
    assert res.rows[1] == {"backup_id": "b1", "type": "auto", "status": "FAILED", "begin_time": "2026-12-10 01:30:00",
                           "end_time": "2026-12-10 01:58:00", "duration_s": 1680.0, "size_mb": 0,
                           "backup_method": "Physical", "detail_message": "归档日志不连续"}
    t = session({}, enabled=set(PLATFORM) - {apis.G_BACKUPS})
    trow = backups(t, *DAY).rows[0]
    assert trow["backup_id"] == "tb1" and trow["size_mb"] == 2048.5 and trow["duration_s"] is None


def test_backups_window_clamped_to_168h():
    s = session({})
    res = backups(s, "2026-11-01 00:00:00", "2026-12-11 10:00:00")
    assert "上限 168 小时" in res.note


def test_backup_policy_gaussdb_first_then_tpops():
    """自动备份策略:备份窗口(平台字段 start_time,行里叫 backup_window)原样给出并注明是平台显示钟点;数值转成数;TPOPS 文档的字段名拼作 differential_priod。"""
    s = session({})
    res = backup_policy(s)
    assert res.ok and res.api == apis.G_BACKUP_POLICY
    assert res.rows == ({"instance_id": INSTANCE_ID, "backup_window": "09:30-10:30", "period": "1,2,3,4,5,6,7",
                         "keep_days": 7, "differential_period": 30, "rate_limit": 75, "status": "ON",
                         "enable_standby_backup": False, "backup_parallel_degree": 8},)
    assert "显示钟点" in res.note
    assert s._runner.called(apis.G_BACKUP_POLICY)[0] == {"instance_id": INSTANCE_ID}
    t = session({}, enabled=set(PLATFORM) - {apis.G_BACKUP_POLICY})
    row = backup_policy(t).rows[0]
    assert backup_policy(t).api == apis.T_BACKUP_POLICY
    assert (row["backup_window"], row["differential_period"], row["rate_limit"], row["status"]) == ("01:30-02:30", 30, 0, None)


def test_restorable_window_per_utc_date_and_partial_failure():
    s = session({})
    res = restorable_window(s, "2026-12-10 06:00:00", "2026-12-11 10:00:00")
    dates = [c["date"] for c in s._runner.called(apis.G_RESTORE)]
    assert dates == ["2026-12-11", "2026-12-10", "2026-12-09"], "库钟窗口换成 UTC 日期,从近到远"
    assert res.rows == ({"start_time": "2026-12-10 08:00:00", "end_time": "2026-12-10 09:30:00", "span_hours": 1.5,
                         "query_date": "2026-12-11"},), "同一段去重"
    assert "最近可恢复到 2026-12-10 09:30:00" in res.note

    def flaky(typed):
        if typed["date"] == "2026-12-10":
            raise ApiTimeout(apis.G_RESTORE, "管控接口调用超时(10s)", 10)
        return PLATFORM[apis.G_RESTORE](typed)
    s2 = session({apis.G_RESTORE: flaky})
    res2 = restorable_window(s2, "2026-12-10 10:00:00", "2026-12-11 10:00:00")
    assert res2.ok and "没取到的日期:2026-12-10" in res2.note
    (cov,) = [c for c in s2.coverage() if c.api == apis.G_RESTORE]
    assert cov.status == "timeout" and cov.calls == 2

    s3 = session({apis.G_RESTORE: ApiTimeout(apis.G_RESTORE, "管控接口调用超时(10s)", 10)})
    res3 = restorable_window(s3)
    assert res3.status == "timeout" and res3.rows == ()


def test_restorable_window_joins_spans_cut_at_utc_midnight():
    """平台按 UTC 日截断:12-10 那天的段止于 UTC 零点(库钟 12-11 08:00),12-11 那天的从零点起 —— 并成一段。"""
    def by_day(typed):
        spans = {"2026-12-11": [("2026-12-11 08:00:00", "2026-12-11 09:30:00")],
                 "2026-12-10": [("2026-12-10 08:00:00", "2026-12-11 07:59:59")],
                 "2026-12-09": [("2026-12-10 02:00:00", "2026-12-10 03:00:00")]}
        return {"restore_time": [{"start_time": ms(a), "end_time": ms(z)} for a, z in spans.get(typed["date"], [])]}
    s = session({apis.G_RESTORE: by_day})
    res = restorable_window(s, "2026-12-10 09:00:00", "2026-12-11 10:00:00")
    assert res.rows == ({"start_time": "2026-12-10 08:00:00", "end_time": "2026-12-11 09:30:00", "span_hours": 25.5,
                         "query_date": "2026-12-11"},), "前一天止于 07:59:59、后一天起于 08:00:00,差 1 秒内算连续"
    assert "最近可恢复到 2026-12-11 09:30:00" in res.note
    far = restorable_window(session({apis.G_RESTORE: by_day}), "2026-12-09 20:00:00", "2026-12-11 10:00:00")
    assert [r["start_time"] for r in far.rows] == ["2026-12-10 08:00:00", "2026-12-10 02:00:00"], "真有断档的不并"


def _only_on(day_spans):
    def by_day(typed):
        spans = day_spans.get(typed["date"], [])
        return {"restore_time": [{"start_time": ms(a), "end_time": ms(z)} for a, z in spans]}
    return by_day


def test_restorable_window_looks_back_when_the_gap_is_over_a_day():
    """归档断了一天多:最近可恢复到的那一刻早于缺省 24 小时窗口 —— 往前逐日补查,查到有段的那天就停,
    「最近可恢复到哪一刻」不因 UTC 日期怎么切而时有时无。"""
    s = session({apis.G_RESTORE: _only_on({"2026-12-08": [("2026-12-08 20:00:00", "2026-12-09 07:00:00")]})})
    res = restorable_window(s, None, "2026-12-11 10:00:00")
    dates = [c["date"] for c in s._runner.called(apis.G_RESTORE)]
    assert dates == ["2026-12-11", "2026-12-10", "2026-12-09", "2026-12-08"], "缺省两天 + 补查到有段的那天为止"
    assert [r["end_time"] for r in res.rows] == ["2026-12-09 07:00:00"]
    assert "往前补查到 UTC 日期 2026-12-08" in res.note and "最近可恢复到 2026-12-09 07:00:00" in res.note


def test_restorable_window_look_back_stops_at_the_day_limit():
    s = session({apis.G_RESTORE: _only_on({})})
    res = restorable_window(s, None, "2026-12-11 10:00:00")
    dates = [c["date"] for c in s._runner.called(apis.G_RESTORE)]
    assert len(dates) == MAX_RESTORE_DAYS and dates[-1] == "2026-12-05", "连同缺省窗口最多查 MAX_RESTORE_DAYS 天"
    assert res.ok and res.rows == ()
    assert "往前补查到 UTC 日期 2026-12-05 也没有可恢复时间段" in res.note and "这几天没有可恢复时间段" in res.note


def test_restorable_window_given_start_is_not_widened():
    s = session({apis.G_RESTORE: _only_on({"2026-12-08": [("2026-12-08 20:00:00", "2026-12-09 07:00:00")]})})
    res = restorable_window(s, "2026-12-10 10:00:00", "2026-12-11 10:00:00")
    assert [c["date"] for c in s._runner.called(apis.G_RESTORE)] == ["2026-12-11", "2026-12-10"], "给了起点就只查所给的窗"
    assert res.rows == () and "补查" not in res.note


def test_platform_inspections_and_items_from_latest():
    s = session({})
    recs = platform_inspections(s, end="2026-12-11 10:00:00")
    assert [r["record_id"] for r in recs.rows] == ["r1", "r0"] and recs.rows[0]["start_time"] == "2026-12-11 06:00:00"
    assert s._runner.called(apis.G_INSPECTIONS)[0]["instance_name"] == "core-db"
    items = platform_inspection_items(s, end="2026-12-11 10:00:00")
    assert items.api == apis.G_INSPECTION_ITEMS and s._runner.called(apis.G_INSPECTION_ITEMS)[0] == {"record_id": "r1"}
    bad, good = items.rows
    assert bad["item"] == "审计日志备份至OBS" and bad["normal"] is False and bad["result"] == "未配置"
    assert bad["indicators"] == "name=backup_enabled, value=false" and good["normal"] is True


def test_tpops_inspections_seconds_and_typo_field():
    t = session({}, enabled=set(PLATFORM) - {apis.G_INSPECTIONS, apis.G_INSPECTION_ITEMS})
    recs = platform_inspections(t, end="2026-12-11 10:00:00")
    assert recs.api == apis.T_INSPECTIONS and recs.rows[0]["start_time"] == "2026-12-11 06:00:00"
    assert t._runner.called(apis.T_INSPECTIONS)[0]["instance_name"] == '["core-db"]'
    items = platform_inspection_items(t, end="2026-12-11 10:00:00")
    assert items.api == apis.T_INSPECTION_ITEMS and items.rows[0]["result"] == "未配置"
    explicit = platform_inspection_items(session({}), record_id="r0")
    assert explicit.ok and explicit.rows[0]["record_id"] == "r0"


def test_inspection_items_when_no_record_in_window():
    s = session({})
    res = platform_inspection_items(s, "2026-12-01 00:00:00", "2026-12-02 00:00:00")
    assert res.ok and res.rows == () and "没有对本实例做过巡检" in res.note
    assert not s._runner.called(apis.G_INSPECTION_ITEMS)
    down = session({apis.G_INSPECTIONS: ApiTimeout(apis.G_INSPECTIONS, "管控接口调用超时(10s)", 10)})
    res2 = platform_inspection_items(down)
    assert res2.status == "timeout" and res2.api == apis.G_INSPECTION_ITEMS and "巡检记录没取到" in res2.note


# ---------------------------------------------------------------- 与登记逐一核对

def test_core_apis_match_registry():
    core = {e.name for e in REG.entries() if e.core}
    assert set(apis.CORE) == core and len(core) == 33
    for pair in apis.PREFER.values():
        assert [apis.product(a) for a in pair] == ["gaussdb", "tpops"], "两平台都有时先 GaussDB 后 TPOPS"


def test_every_family_call_used_registered_param_names():
    """各高层函数都跑一遍:假取数器按登记校验了每次调用的参数名与类型;这里再确认 33 个核心接口都被调到过。"""
    s = session({})
    from common import mgmt
    for name in mgmt.__all__:
        fn = getattr(mgmt, name)
        if callable(fn) and name not in ("MgmtSession", "MgmtResult", "Coverage", "InstanceInfo", "Node", "locate"):
            kw = {"sql_id": "s1"} if name in ("slow_sql_detail", "sql_patches", "plan_bindings") else {}
            kw = {"metrics": ["cpu_usage"]} if name == "metric_series" else kw
            assert fn(s, **kw).status in ("ok",), name
    g_only = {a for a, _ in s._runner.calls}
    t = session({}, enabled=set(PLATFORM) - {a for pair in apis.PREFER.values() for a in pair[:1]})
    for name in ("instance_info", "components", "dr_status", "slow_sql_list", "slow_sql_detail", "sql_patches",
                 "backups", "backup_policy", "restorable_window", "platform_inspections", "platform_inspection_items"):
        kw = {"sql_id": "s1"} if name in ("slow_sql_detail", "sql_patches") else {}
        assert getattr(mgmt, name)(t, **kw).ok, name
    called = g_only | {a for a, _ in t._runner.calls}
    extra = {apis.G_CONFIG_TEMPLATES, apis.G_BACKUP_POLICY, apis.T_BACKUP_POLICY}
    assert set(apis.CORE) <= called and called - set(apis.CORE) == extra, "核心之外只多了模板列表与备份策略"


@pytest.mark.parametrize("fn", [top_sql, tasks, operations, backups, slow_sql_list])
def test_bad_window_text_is_bad_params(fn):
    assert fn(session({}), "昨天", None).status == "bad_params"
