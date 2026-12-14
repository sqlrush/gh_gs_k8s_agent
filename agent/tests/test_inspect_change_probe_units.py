"""按触发补的库外取证(设计 §3.3 第 1 轮库外列、第 4 轮第二类来源;补项计划见 probe_plan.py):

- 变更类触发(报文写明变更 / 改参 / 升级等)第 1 轮就探平台参数修改历史、任务、操作日志,用本次时间窗;
- 普通巡检不探,但首诊在时间窗内看到 GUC 参数变化时补探一次;
- 主机级告警第 1 轮、告警口径不一致在第 1 轮之后,探备份列表、任务、操作日志(往回 72 小时);
- 日检(L0 / 调度)探备份列表与可恢复时间段;可恢复时间段按「此刻快照」取时刻,摘要写恢复缺口;
- 变化槽的库外事实可以早于时间窗(说的是之前做过什么),其余仍按时间窗;
- 变化槽三项的摘要写清改了什么、几点改的;回执里排在平台发现最前;
- 没调成的(时间不够、适配层异常)按登记名记进「查不了的部分」,不静默丢掉。
"""
import time
from types import SimpleNamespace

import pytest

from common.inspect import analysis, flow, platform_probe as pp, probe_plan as plan, rounds, sufficiency as suf
from common.inspect.trigger import parse
from common.mgmt import apis
from common.mgmt.result import MgmtResult

BEGIN, END = "2026-12-12 12:00:00", "2026-12-12 16:00:00"
CHANGE_RAW = ('{"instance": "10.0.0.9", "text": "参数变更后例行巡检", "window": {"from": "%s", "to": "%s"},'
              ' "source": "变更管理平台", "ref": "CHG-031"}' % (BEGIN, END))
HOST_RAW = ('{"instance": "10.0.0.9", "alert": {"name": "主机 CPU 使用率过高", "metric": "host_cpu_usage", '
            '"value": "96%%", "threshold": "90%%", "starts_at": "%s"}}' % BEGIN)
DB_CPU_RAW = ('{"instance": "10.0.0.9", "alert": {"name": "CPU使用率过高", "metric": "cpu_usage", "value": "93%%", '
              '"starts_at": "%s"}}' % BEGIN)
DAILY_RAW = '{"instance": "10.0.0.9", "source": "调度平台", "ref": "DAILY-20261212"}'
LOAD_NAMES = ["backups", "backup_policy", "tasks", "operations"]
POLICY_ROW = {"instance_id": "i1", "backup_window": "09:30-10:30", "period": "1,2,3,4,5,6,7", "keep_days": 7,
              "differential_period": None, "rate_limit": 0, "status": "ACTIVE", "enable_standby_backup": False,
              "backup_parallel_degree": 8}
BACKUP_ROW = {"backup_id": "b1", "type": "auto", "status": "BUILDING", "begin_time": "2026-12-12 09:30:12",
              "end_time": None, "duration_s": None, "size_mb": None, "backup_method": "physical",
              "detail_message": None}
SPAN_ROW = {"start_time": "2026-12-05 00:00:00", "end_time": "2026-12-11 13:00:00", "span_hours": 157.0,
            "query_date": "2026-12-11"}
PLAIN_RAW = '{"instance": "10.0.0.9", "text": "例行巡检", "window": {"from": "%s", "to": "%s"}}' % (BEGIN, END)
CHANGE_NAMES = ["param_history", "tasks", "operations"]
PARAM_ROW = {"parameter_name": "work_mem", "old_value": "64MB", "new_value": "4MB", "update_result": "SUCCESS",
             "updated_at": "2026-12-12 13:00:00", "config_id": "c1"}
TASK_ROW = {"job_id": "j1", "name": "修改参数模板", "instance_id": "i1", "status": "Completed", "progress_pct": 100,
            "created_at": "2026-12-12 13:00:00", "ended_at": "2026-12-12 13:01:24", "fail_reason": None}
OP_ROW = {"occur_time": "2026-12-12 13:00:00", "user_name": "ops_admin", "trace_name": "修改参数模板",
          "trace_rating": "normal", "resource_type": "instance", "resource_id": "i1", "resource_name": "gauss-1",
          "message": None}


def _ok(api, rows, note=""):
    return MgmtResult(api=api, status="ok", rows=tuple(rows), note=note, source="GaussDB 管理面 测试接口",
                      fetched_at="2026-12-12 16:00:00")


@pytest.mark.parametrize("raw, expected", [
    (CHANGE_RAW, True),
    ('{"instance": "10.0.0.9", "source": "变更管理平台"}', True),
    ('{"instance": "10.0.0.9", "text": "内核升级后巡检"}', True),
    ('{"instance": "10.0.0.9", "text": "主备切换后看一下"}', True),
    ('{"instance": "10.0.0.9", "text": "CPU 高，是不是有人改了参数"}', True),
    ('{"instance": "10.0.0.9", "alert": {"name": "参数修改告警"}}', True),
    ('{"instance": "10.0.0.9", "text": "例行巡检"}', False),
    ('{"instance": "10.0.0.9"}', False),
    ('{"instance": "10.0.0.9", "text": "业务上线后变慢"}', False),
    ('{"instance": "10.0.0.9", "alert": {"name": "连接数超过参数上限的 80%"}}', False),
    ('{"instance": "10.0.0.9", "ref": "CHG-031"}', False),
])
def test_change_trigger_is_read_from_text_source_and_alert(raw, expected):
    assert plan.change_asked(parse(raw)) is expected


def _pack(diffs=()):
    return SimpleNamespace(changes=SimpleNamespace(config_diffs=tuple(diffs), restarted_within_window=False),
                           skipped_items=())


def test_guc_change_inside_the_window_counts_as_seen_in_db():
    assert plan.guc_seen(_pack([{"name": "work_mem", "old_value": "65536", "new_value": "4096"}]))
    assert not plan.guc_seen(_pack())
    assert not plan.guc_seen(None) and not plan.guc_seen(SimpleNamespace(changes=None))


def _patch(monkeypatch, results, calls):
    from common import mgmt

    def fake(name, result):
        def call(s, start=None, end=None, **kw):
            calls.append((name, start, end))
            return result
        return call
    for name, result in results.items():
        monkeypatch.setattr(mgmt, name, fake(name, result))


def _all_ok():
    out = {p.name: _ok("api.x.%s" % p.name, []) for p in pp.PROBES}
    out.update(param_history=_ok(apis.G_PARAM_HISTORY, [PARAM_ROW], note="参数模板 id 取自模板列表"),
               tasks=_ok(apis.G_TASKS, [TASK_ROW]), operations=_ok(apis.T_OPERATIONS, [OP_ROW]),
               backups=_ok(apis.G_BACKUPS, [BACKUP_ROW]), restorable_window=_ok(apis.G_RESTORE, [SPAN_ROW]),
               backup_policy=_ok(apis.G_BACKUP_POLICY, [POLICY_ROW], note="备份窗口是平台显示钟点(东八区)"))
    return out


def test_change_summaries_say_what_changed_and_when(monkeypatch):
    _patch(monkeypatch, _all_ok(), [])
    facts = {f.values["api"]: f for f in pp.probe(object(), time.monotonic() + 60, pp.CHANGE_PROBES,
                                                   start=BEGIN, end=END).facts}
    param = facts[apis.G_PARAM_HISTORY]
    assert "work_mem 64MB → 4MB" in param.summary and "2026-12-12 13:00:00" in param.summary
    assert "SUCCESS" in param.summary and "参数模板 id 取自模板列表" in param.summary
    assert param.slot == "change" and param.at == "2026-12-12 13:00:00"
    task = facts[apis.G_TASKS]
    assert "修改参数模板" in task.summary and "Completed" in task.summary and "2026-12-12 13:00:00" in task.summary
    op = facts[apis.T_OPERATIONS]
    assert "ops_admin" in op.summary and "修改参数模板" in op.summary and "2026-12-12 13:00:00" in op.summary


def test_empty_change_results_say_nothing_changed(monkeypatch):
    _patch(monkeypatch, {"param_history": _ok(apis.G_PARAM_HISTORY, []), "tasks": _ok(apis.G_TASKS, []),
                         "operations": _ok(apis.T_OPERATIONS, [])}, [])
    texts = [f.summary for f in pp.probe(object(), time.monotonic() + 60, pp.CHANGE_PROBES).facts]
    assert texts[0].startswith("时间窗内参数模板没有修改记录")
    assert texts[1].startswith("时间窗内本实例没有平台任务")
    assert texts[2].startswith("时间窗内平台上没有对本实例的操作记录")


def test_change_findings_with_records_lead_the_receipt_lines(monkeypatch):
    results = _all_ok()
    results["tasks"] = _ok(apis.G_TASKS, [])
    _patch(monkeypatch, results, [])
    base = pp.probe(object(), time.monotonic() + 60)
    change = pp.probe(object(), time.monotonic() + 60, pp.CHANGE_PROBES)
    lines = base.merged(change).lines()
    assert "work_mem 64MB → 4MB" in lines[0] and "ops_admin" in lines[1]
    # 其次是关键读数(告警记录、存储空间……),再是变化槽的空结果
    keys = [i for i, ln in enumerate(lines) if "存储已用" in ln or "告警记录" in ln or "本实例告警" in ln]
    empty = next(i for i, ln in enumerate(lines) if "没有平台任务" in ln)
    assert keys and max(keys) < empty and len(lines) == len(pp.PROBES) + 3


def test_skipped_probes_carry_registered_names_and_are_not_counted_as_called():
    skipped = pp.probe(object(), time.monotonic() + 1, pp.CHANGE_PROBES)
    assert [o.api for o in skipped.failed] == [apis.G_PARAM_HISTORY, apis.G_TASKS, apis.T_OPERATIONS]
    assert skipped.called == () and all(o.note == pp.SKIPPED_NOTE for o in skipped.failed)
    assert pp.probe(None, time.monotonic() + 60, pp.CHANGE_PROBES).called == ()


def test_adapter_exception_is_named_by_registered_name(monkeypatch):
    from common import mgmt

    def boom(*_a, **_k):
        raise RuntimeError("bug")
    monkeypatch.setattr(mgmt, "param_history", boom)
    result = pp.probe(object(), time.monotonic() + 60, pp.CHANGE_PROBES[:1])
    (failed,) = result.failed
    assert failed.api == apis.G_PARAM_HISTORY and pp.ADAPTER_ERROR in failed.note
    assert result.called == ("param_history",)


def _inputs(raw, mgmt=None, level="L1", begin=BEGIN, end=END):
    return rounds.Inputs(trigger=parse(raw), level=level, runner=None, instance_key="k", env_profile=None,
                         handle="h", mgmt=_Mgmt() if mgmt is None else mgmt, begin=begin, end=end)


class _Mgmt:
    def now(self):
        return END

    def coverage(self):
        return []


def _round_one(monkeypatch, raw, pack=None, mgmt=None, level="L1", verdict="", begin=BEGIN, end=END):
    calls = []
    _patch(monkeypatch, _all_ok(), calls)
    monkeypatch.setattr(rounds, "_triage", lambda inputs: pack)
    value = SimpleNamespace(verdict=verdict, basis="平台 96.2%，库内 33.1%")
    monkeypatch.setattr(rounds, "_alert", lambda inputs: analysis.Bridged(analysis.ALERTCHECK, value=value))
    one = rounds.round_one(_inputs(raw, mgmt, level, begin, end), 30)
    return one, calls


def test_change_trigger_probes_change_slot_first_within_the_window(monkeypatch):
    one, calls = _round_one(monkeypatch, CHANGE_RAW)
    assert [c[0] for c in calls[:3]] == CHANGE_NAMES
    assert all((s, e) == (BEGIN, END) for name, s, e in calls if name in CHANGE_NAMES)
    base = {name: (s, e) for name, s, e in calls if name not in CHANGE_NAMES}
    assert base["platform_inspections"] == base["platform_inspection_items"] == (BEGIN, END)   # 只取时间窗内的
    assert base["alarms"] == (None, END)                     # 截到时间窗终点,往回用告警自己的缺省(看得到前一天同名告警)
    assert base["instance_info"] == base["hosts"] == (None, None)
    assert {f.values["api"] for f in one.probe.facts} >= {apis.G_PARAM_HISTORY, apis.G_TASKS, apis.T_OPERATIONS}
    assert set(one.probe.called) == set(CHANGE_NAMES) | {p.name for p in pp.PROBES}


def test_plain_inspection_does_not_probe_changes(monkeypatch):
    one, calls = _round_one(monkeypatch, PLAIN_RAW, pack=_pack())
    assert not [c for c in calls if c[0] in CHANGE_NAMES] and len(calls) == len(pp.PROBES)


def test_guc_change_seen_by_triage_adds_a_follow_up_probe(monkeypatch):
    one, calls = _round_one(monkeypatch, PLAIN_RAW, pack=_pack([{"name": "work_mem"}]))
    assert [c[0] for c in calls[-3:]] == CHANGE_NAMES and calls[-1][1:] == (BEGIN, END)
    assert "work_mem 64MB → 4MB" in one.probe.lines()[0]


def test_follow_up_is_not_repeated_for_a_change_trigger(monkeypatch):
    _one, calls = _round_one(monkeypatch, CHANGE_RAW, pack=_pack([{"name": "work_mem"}]))
    assert [c[0] for c in calls].count("param_history") == 1


class _Coverage:
    def __init__(self, items=()):
        self.items = list(items)

    def coverage(self):
        return self.items


def test_probes_skipped_for_time_go_into_unchecked_by_registered_name():
    probe = pp.probe(object(), time.monotonic() + 1, pp.CHANGE_PROBES)
    g = flow.Gathered(rounds.RoundOne(pack=None, probe=probe), None, None, _Coverage())
    names, lines = flow._unchecked(g)
    assert names == [apis.G_PARAM_HISTORY, apis.G_TASKS, apis.T_OPERATIONS]
    assert all(pp.SKIPPED_NOTE in line for line in lines) and "参数模板的修改历史" in lines[0]


def test_adapter_failures_already_in_coverage_are_not_listed_twice():
    from common.mgmt.result import Coverage
    probe = pp.ProbeResult((pp.Outcome("param_history", apis.G_PARAM_HISTORY, "not_enabled", note="未开通"),))
    cov = Coverage(apis.G_PARAM_HISTORY, "not_enabled", "本环境未开通", "GaussDB 管理面 查询参数模板的修改历史", 1, 1)
    names, lines = flow._unchecked(flow.Gathered(rounds.RoundOne(probe=probe), None, None, _Coverage([cov])))
    assert names == [apis.G_PARAM_HISTORY] and len(lines) == 1


# ---------------------------------------------------------------- 主机级告警、口径不一致、日检

LOOKBACK_START = "2026-12-09 16:00:00"          # END 往回 72 小时


def test_host_level_alert_probes_platform_load_first_looking_back_three_days(monkeypatch):
    one, calls = _round_one(monkeypatch, HOST_RAW, verdict="metric_mismatch")
    assert [c[0] for c in calls[:4]] == LOAD_NAMES
    assert all((s, e) == (LOOKBACK_START, END) for name, s, e in calls if name in LOAD_NAMES)
    policy = next(f for f in one.probe.facts if f.values["api"] == apis.G_BACKUP_POLICY)
    assert "全量备份窗口 09:30-10:30" in policy.summary and "不限速" in policy.summary and "并行 8" in policy.summary
    assert policy.at == "" and policy.slot == "change"                   # 配置没有事件时刻,不参与窗口内外判断
    assert [c[0] for c in calls].count("backups") == 1                  # 口径不一致的补探不重复调
    backup = next(f for f in one.probe.facts if f.values["api"] == apis.G_BACKUPS)
    assert "仍在跑 1 次" in backup.summary and "2026-12-12 09:30:12" in backup.summary and backup.slot == "change"


def test_metric_mismatch_found_in_round_one_adds_platform_load(monkeypatch):
    _one, calls = _round_one(monkeypatch, DB_CPU_RAW, verdict="metric_mismatch")
    assert [c[0] for c in calls[-4:]] == LOAD_NAMES and calls[-1][1:] == (LOOKBACK_START, END)


def test_confirmed_db_alert_adds_nothing(monkeypatch):
    _one, calls = _round_one(monkeypatch, DB_CPU_RAW, verdict="confirmed")
    assert len(calls) == len(pp.PROBES)


def test_daily_check_probes_backups_and_recovery_with_adapter_defaults(monkeypatch):
    one, calls = _round_one(monkeypatch, DAILY_RAW, level="L0", begin="", end="")
    assert [c[0] for c in calls[:2]] == ["backups", "restorable_window"]
    assert calls[1][1:] == (None, None)
    span = next(f for f in one.probe.facts if f.values["api"] == apis.G_RESTORE)
    assert span.at == "" and span.slot == "phenomenon"                  # 区间端点不当事件时刻
    assert "最近可恢复到 2026-12-11 13:00:00" in span.summary and "约 27.0 小时" in span.summary


@pytest.mark.parametrize("raw, level, expected", [
    (HOST_RAW, "L2", ["主机级告警，看库外负荷"]),
    (DB_CPU_RAW, "L2", []),
    ('{"instance": "10.0.0.9", "alert": {"name": "主机内存使用率高", "metric": "sys010_mem_usage"}}', "L2",
     ["主机级告警，看库外负荷"]),
    ('{"instance": "10.0.0.9", "alert": {"name": "数据库内存使用率高", "metric": "rds111_process_used_memory_usage"}}',
     "L2", []),
    ('{"instance": "10.0.0.9", "alert": {"name": "磁盘 IO 高", "metric": "sys069_iops"}}', "L2", ["主机级告警，看库外负荷"]),
    (DAILY_RAW, "L0", ["日检，看备份与恢复能力"]),
    ('{"instance": "10.0.0.9", "text": "每日巡检"}', "L1", ["日检，看备份与恢复能力"]),
    (CHANGE_RAW, "L1", ["变更类触发"]),
    (PLAIN_RAW, "L1", []),
])
def test_groups_before_round_one(raw, level, expected):
    assert [g.reason for g in plan.before_round(parse(raw), level)] == expected


def test_lookback_window_keeps_an_earlier_window_start():
    assert plan.window_of(plan.HOST_LOAD, BEGIN, END, "x") == (LOOKBACK_START, END)
    assert plan.window_of(plan.HOST_LOAD, "2026-12-01 00:00:00", END, "x") == ("2026-12-01 00:00:00", END)
    assert plan.window_of(plan.HOST_LOAD, "", "", END) == (LOOKBACK_START, "")          # 没有终点按此刻
    assert plan.window_of(plan.CHANGE, BEGIN, END, END) == (BEGIN, END)
    assert plan.window_of(plan.HOST_LOAD, "", "", "认不出") == ("", "")


def test_pending_dedupes_across_groups_and_skips_done():
    got = plan.pending((plan.CHANGE, plan.HOST_LOAD, plan.DAILY), done=("param_history",))
    assert [(g.reason, [p.name for p in todo]) for g, todo in got] == [
        ("变更类触发", ["tasks", "operations"]), ("主机级告警，看库外负荷", ["backups", "backup_policy"]),
        ("日检，看备份与恢复能力", ["restorable_window"])]


def test_change_slot_facts_may_precede_the_window():
    from common.evidence.ledger import EvidenceItem

    def api(eid, slot, ts):
        return EvidenceItem(id=eid, source="api:api.tpops.audit.operations", summary="操作", category="inspect",
                            metric=slot, ts=ts)
    items = [api("E1", "change", "2026-12-10 16:12:40"), api("E2", "phenomenon", "2026-12-10 16:12:40"),
             api("E3", "change", "2026-12-12 17:00:00"), api("E4", "change", "2026-12-01 00:00:00")]
    assert suf.outside_window(items, BEGIN, END) == ("E2（2026-12-10 16:12:40）", "E3（2026-12-12 17:00:00）",
                                                     "E4（2026-12-01 00:00:00）")


def test_daily_check_without_window_keeps_adapter_defaults(monkeypatch):
    _one, calls = _round_one(monkeypatch, DAILY_RAW, level="L0", begin="", end="")
    assert all((s, e) == (None, None) for name, s, e in calls)
