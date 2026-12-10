"""窗口模式首诊按「相对基线的增量」判主瓶颈、IO 事件两段的次数与单次耗时、摘要里的时段对比命令、备库不读观测覆盖度。

机制:窗口内份额最大的一类(例如 CPU)可能平时就那么大,原先首诊按份额判主瓶颈、停止规则也带着它;IO 等待
相对基线涨了几倍却排不上。首诊和 compare 也只有等待类级别的增量,看不出「读写次数持平、单次 IO 耗时暴涨」
这种存储侧 / 库外争用的通用特征。数据均为虚构的中性值。
"""
from dataclasses import replace
from types import SimpleNamespace

import pytest

from common.evidence import from_triage_pack
from common.evidence.ledger import EvidenceItem
from common.evidence.submission import prepare_submission
from common.grmp.errors import QueryError
from common.grmp.safe_call import SafeResult
from common.triage import assessment, candidates, compare, pack, summary, time_model, wait_event_delta as twed
from common.triage import window_hint
from common.triage.sql_delta import SqlDeltaItem

CUR, BASE = (503, 504), (502, 503)
QUERY = "昨天下午那 10 分钟所有查询都慢，IO 等待很高，是什么原因？"


def _time(db_s, cpu_s, io_s):
    return [{"stat_name": "DB_TIME", "delta_us": str(db_s * 1_000_000)},
            {"stat_name": "CPU_TIME", "delta_us": str(cpu_s * 1_000_000)},
            {"stat_name": "DATA_IO_TIME", "delta_us": str(io_s * 1_000_000)},
            {"stat_name": "NET_SEND_TIME", "delta_us": "0"}]


def _ev(event, waits, wait_ms, wait_class="IO_EVENT"):
    return {"wait_class": wait_class, "event": event, "waits": str(waits), "wait_us": str(int(wait_ms * 1000))}


# 故障段:CPU 份额最大(50%),IO 相对基线涨得最多;ev_read_a 次数持平、单次 1 ms → 4 ms
CUR_TIME, BASE_TIME = _time(100, 50, 40), _time(50, 40, 10)
CUR_EVENTS = [_ev("ev_read_a", 10000, 40000), _ev("ev_write_b", 2000, 2000), _ev("lw_c", 50, 300, "LWLOCK_EVENT")]
BASE_EVENTS = [_ev("ev_read_a", 10000, 10000), _ev("ev_write_b", 2000, 2000), _ev("lw_c", 40, 200, "LWLOCK_EVENT")]


class Runner:
    def __init__(self, *, cur_events=CUR_EVENTS, base_events=BASE_EVENTS, in_recovery="f", coverage_error=False):
        self.cur_events, self.base_events = cur_events, base_events
        self.in_recovery, self.coverage_error = in_recovery, coverage_error
        self.calls = []

    def run(self, name, values=None):
        values = dict(values or {})
        self.calls.append((name, values))
        current = values.get("b") == CUR[0]
        if name == "waitevent.instance_time":
            return CUR_TIME if current else BASE_TIME
        if name == "waitevent.events":
            return (self.cur_events if current else self.base_events)[: int(values.get("top", 1000))]
        if name == "env.fingerprint":
            return [{"version": "x", "in_recovery": self.in_recovery}]
        if name == "env.obs_coverage" and self.coverage_error:
            raise QueryError("cannot be accessed on the standby")
        return []

    def params(self, name):
        return [values for n, values in self.calls if n == name]


def _triage(tmp_path, runner, *, base=True, query=QUERY, **kw):
    snaps = dict(begin_snap=CUR[0], end_snap=CUR[1])
    if base:
        snaps.update(base_begin_snap=BASE[0], base_end_snap=BASE[1])
    return pack.collect_triage(runner, query_text=query, kb_dir=tmp_path / "missing", detail_dir=tmp_path / "d",
                               **snaps, **kw)


# ---------------------------------------------------------------- 时间模型:按相对基线的增量判主瓶颈

def _model(time_rows=CUR_TIME, events=CUR_EVENTS):
    return time_model.analyze_time_model(time_rows, events)


def test_share_leader_is_cpu_but_the_baseline_delta_leader_is_io():
    model = _model()
    assert model.dominant_wait_class == "CPU" and model.dominant_pct == 50.0
    shifted = time_model.rebase_on_baseline(model, CUR_TIME, CUR_EVENTS, BASE_TIME, BASE_EVENTS,
                                            window=CUR, baseline=BASE)
    shift = shifted.baseline_shift
    assert shifted.dominant_wait_class == "IO_EVENT" and shift.wait_class == "IO_EVENT"
    assert (shift.cur_ms, shift.base_ms, shift.delta_ms) == (42000.0, 12000.0, 30000.0)
    assert shift.ratio == 3.5 and shift.delta_share_pct == 60.0
    assert (shift.share_class, shift.share_pct) == ("CPU", 50.0)
    assert shifted.dominant_pct == 42.0                           # 新主瓶颈在故障段的份额
    assert shifted.window_snaps == CUR and shifted.baseline_snaps == BASE
    assert model.baseline_shift is None and model.dominant_wait_class == "CPU", "返回新对象,不改原对象"
    assert shifted.to_dict()["baseline_shift"]["wait_class"] == "IO_EVENT"


def test_without_a_usable_baseline_the_share_leader_stays():
    model = _model()
    kept = time_model.rebase_on_baseline(model, CUR_TIME, CUR_EVENTS, (), (), window=CUR, baseline=BASE)
    assert kept.dominant_wait_class == "CPU" and kept.baseline_shift is None
    assert kept.window_snaps == CUR, "快照对照样记下,供摘要拼对比命令"
    # 负载整体回落(个别等待类多了一点也是噪声)、或总耗时只涨了一点:这段时间不比平时忙,照旧按份额
    fell = time_model.rebase_on_baseline(model, CUR_TIME, CUR_EVENTS, _time(200, 90, 80), BASE_EVENTS)
    assert fell.dominant_wait_class == "CPU" and fell.baseline_shift is None
    slight = time_model.rebase_on_baseline(model, CUR_TIME, CUR_EVENTS, _time(90, 50, 30), BASE_EVENTS)
    assert slight.dominant_wait_class == "CPU" and slight.baseline_shift is None
    # 基线段计数倒退:不比
    broken = [{"stat_name": "DB_TIME", "delta_us": "-5"}]
    assert time_model.rebase_on_baseline(model, CUR_TIME, CUR_EVENTS, broken, BASE_EVENTS).baseline_shift is None


def test_a_class_only_from_instance_time_missing_in_the_baseline_is_not_compared():
    base = [row for row in BASE_TIME if row["stat_name"] != "CPU_TIME"]
    cur = _time(100, 90, 12)
    shifted = time_model.rebase_on_baseline(_model(cur), cur, CUR_EVENTS, base, BASE_EVENTS)
    assert shifted.baseline_shift.wait_class == "IO_EVENT", "基线缺 CPU_TIME 时 CPU 不按 0 相减"


def test_the_time_model_evidence_states_the_delta_and_the_share_leader():
    shifted = time_model.rebase_on_baseline(_model(), CUR_TIME, CUR_EVENTS, BASE_TIME, BASE_EVENTS,
                                            window=CUR, baseline=BASE)
    items = []
    time_model.add_evidence(lambda *a, **kw: items.append((a, kw)), shifted)
    (source, _, text), kw = items[0]
    assert source == "triage.time_model" and kw["metric"] == time_model.SHIFT_METRIC
    assert (kw["value"], kw["baseline"], kw["contribution_pct"]) == (42000.0, 12000.0, 60.0)
    assert "相对基线的增量" in text and "IO_EVENT" in text and "份额最大的是 CPU" in text
    assert "故障段快照 503→504 vs 基线段快照 502→503" in text


# ---------------------------------------------------------------- 事件级:次数与单次耗时

def test_flat_counts_with_a_latency_surge_match_the_storage_signature():
    deltas = twed.event_deltas(CUR_EVENTS, BASE_EVENTS)
    assert [d.event for d in deltas] == ["ev_read_a", "ev_write_b"], "只比 IO 类,按故障段累计等待排"
    read = deltas[0]
    assert (read.base_waits, read.cur_waits, read.base_avg_ms, read.cur_avg_ms) == (10000, 10000, 1.0, 4.0)
    assert read.latency_surge and not deltas[1].latency_surge
    assert "ev_read_a 次数 10000→10000、单次 1.00→4.00 ms（4.0 倍）" == read.text()


@pytest.mark.parametrize("cur, base, why", [
    (_ev("e", 20000, 80000), _ev("e", 10000, 10000), "次数翻倍不算持平"),
    (_ev("e", 50, 4000), _ev("e", 50, 50), "基线次数太少"),
    (_ev("e", 1000, 800), _ev("e", 1000, 100), "故障段累计等待太小"),
    (_ev("e", 10000, 20000), _ev("e", 10000, 10000), "单次只涨到 2 倍"),
])
def test_the_signature_needs_every_condition(cur, base, why):
    (delta,) = twed.event_deltas([cur], [base])
    assert not delta.latency_surge, why


def test_an_event_missing_in_the_baseline_counts_as_zero_and_never_matches():
    (delta,) = twed.event_deltas([_ev("e", 100, 5000)], [])
    assert (delta.base_waits, delta.base_ms, delta.count_ratio) == (0, 0.0, None) and not delta.latency_surge


def _baseline(cur_events=CUR_EVENTS, base_events=BASE_EVENTS):
    return twed.WindowBaseline(CUR, BASE, tuple(cur_events), tuple(base_events), tuple(BASE_TIME))


def test_triage_evidence_is_a_candidate_only_on_the_signature():
    shifted = twed.rebase(_model(), _baseline(), CUR_TIME, CUR_EVENTS)
    (fields,) = twed.evidence(_baseline(), shifted)
    assert fields["metric"] == twed.METRIC_SURGE and fields["objects"] == ("ev_read_a",)
    assert (fields["value"], fields["baseline"]) == (4.0, 1.0) and fields["source"] == twed.SOURCE
    assert "快照 503→504" in fields["summary"] and twed.FEATURE in fields["summary"]
    # 没命中特征:IO 是涨得最多的一类时照样记两段的次数与单次耗时,不作候选
    flat = [_ev("ev_read_a", 20000, 40000), *CUR_EVENTS[1:]]
    (rows,) = twed.evidence(_baseline(flat), twed.rebase(_model(), _baseline(flat), CUR_TIME, flat))
    assert rows["metric"] == twed.METRIC_ROWS and "次数 10000→20000" in rows["summary"]
    # 既没命中、IO 也不是涨得最多的一类:不记
    assert twed.evidence(_baseline(flat), _model()) == ()
    assert twed.evidence(None, shifted) == ()
    assert twed.evidence(_baseline(), replace(shifted, crosses_restart=True)) == (), "跨过重启两段不可比"


def test_observe_keeps_the_windows_and_reports_failed_fetches():
    ok = SafeResult(script="waitevent.events", ok=True, rows=tuple(CUR_EVENTS))
    failed = SafeResult(script="waitevent.instance_time", ok=False, error="超时")
    raw = {twed.CUR_EVENTS: twed.Fetched(CUR, BASE, ok), twed.BASE_TIME: twed.Fetched(CUR, BASE, failed)}
    got = twed.observe(raw)
    assert (got.cur_window, got.base_window) == (CUR, BASE)
    assert got.cur_events == tuple(CUR_EVENTS) and got.base_events is None and got.base_time is None
    assert got.unavailable == ("waitevent.instance_time:单项降级(超时)",)
    assert got.io_events == (), "基线等待事件没取到就不比"
    assert twed.observe({}) is None


def test_triage_tasks_fetch_both_windows_wide():
    runner = Runner()
    jobs = twed.tasks(runner, CUR, BASE)
    assert set(jobs) == set(twed.TASK_KEYS)
    for job in jobs.values():
        job()
    assert runner.params("waitevent.events") == [{"b": 503, "e": 504, "top": twed.EVENT_TOP},
                                                 {"b": 502, "e": 503, "top": twed.EVENT_TOP}]
    assert runner.params("waitevent.instance_time") == [{"b": 502, "e": 503}]


# ---------------------------------------------------------------- 首诊挂接

def test_window_triage_judges_the_bottleneck_by_baseline_delta_and_offers_the_storage_candidate(tmp_path):
    result = _triage(tmp_path, Runner())
    model = result.time_model
    assert model.dominant_wait_class == "IO_EVENT" and model.baseline_shift.share_class == "CPU"
    assert "only_dominant_wait_class:IO_EVENT" in result.stop_decision.triggered_rules
    assert result.stop_decision.code != "STOP_EVIDENCE_INSUFFICIENT"
    ev = next(e for e in result.evidence if e.metric == twed.METRIC_SURGE)
    (cause,) = result.candidate_causes
    assert cause["candidate_id"] == ev.id and cause["title"] == twed.TITLE and cause["missing"] == twed.MISSING
    shift_id = next(e.id for e in result.evidence if e.metric == time_model.SHIFT_METRIC)
    assert cause["evidence_ids"] == [ev.id, shift_id]
    acts = [c["action"] for c in candidates.action_candidates(result) if c["cause_candidate_id"] == ev.id]
    # 不给数据库侧处置,只给核对存储侧的复查(r2:候选原先没有任何处置,写作素材里只剩「先补证据」)
    assert [(a["kind"], a["priority"]) for a in acts] == [("复查观察", "P1")]
    assert acts[0]["text"] == twed.REVIEW_TEXT and acts[0]["evidence_ids"] == [ev.id]
    tpl = summary.build_judgment_template(result)
    assert tpl["status"] == "potential" and tpl["root_causes"][0]["missing"] == twed.MISSING
    sub = prepare_submission(from_triage_pack(result, query_text=QUERY), tpl)
    assert sub.result.ok, sub.result.violations
    assert [e.id for e in result.evidence] == ["E%d" % i for i in range(1, len(result.evidence) + 1)]


def test_window_triage_without_a_baseline_keeps_the_old_behaviour(tmp_path):
    runner = Runner()
    result = _triage(tmp_path, runner, base=False)
    assert result.time_model.dominant_wait_class == "CPU" and result.time_model.baseline_shift is None
    assert result.time_model.window_snaps == () and not result.candidate_causes
    assert "only_dominant_wait_class:CPU" in result.stop_decision.triggered_rules
    assert runner.params("waitevent.instance_time") == [{"b": 503, "e": 504}]
    assert "compare --" not in summary.render_triage_summary(result, ledger_path="/tmp/l.json", session_handle="h")


def test_window_summary_gives_a_filled_compare_command(tmp_path):
    result = _triage(tmp_path, Runner())
    out = summary.render_triage_stdout(result, "/tmp/l.json", session_handle="gs-1", script_path="/x/diagnose.py")
    cmd = ("python3 /x/diagnose.py compare --session gs-1 --cur-begin 503 --cur-end 504 "
           "--base-begin 502 --base-end 503 --ledger /tmp/l.json")
    assert window_hint.COMPARE_HINT + cmd in out.splitlines()


# ---------------------------------------------------------------- 时段对比

def test_compare_adds_event_rows_evidence_and_markdown():
    report = compare.compute_compare(
        cur_window=CUR, base_window=BASE, cur_load_rows=(), base_load_rows=(), cur_wait_rows=(), base_wait_rows=(),
        sql_compare_rows=(), config_diff_rows=(), cur_event_rows=CUR_EVENTS, base_event_rows=BASE_EVENTS)
    assert [d.event for d in report.io_events] == ["ev_read_a", "ev_write_b"]
    (ev,) = [e for e in report.evidence if e.source == twed.COMPARE_SOURCE]
    assert ev.metric == twed.METRIC_SURGE and ev.objects == ("ev_read_a",) and ev.kind == "measured"
    text = compare.render_compare_markdown(report)
    assert "ev_read_a 次数 10000→10000、单次 1.00→4.00 ms" in text and twed.MISSING in text
    assert report.to_dict()["io_event_deltas"][0]["latency_surge"] is True
    untaken = compare.compute_compare(
        cur_window=CUR, base_window=BASE, cur_load_rows=(), base_load_rows=(), cur_wait_rows=(), base_wait_rows=(),
        sql_compare_rows=(), config_diff_rows=(), cur_event_rows=CUR_EVENTS, base_event_rows=None)
    assert untaken.io_events == () and "IO 等待事件" not in compare.render_compare_markdown(untaken)


def test_collect_compare_fetches_both_event_windows():
    runner = Runner()
    report = compare.collect_compare(runner, cur_begin=503, cur_end=504, base_begin=502, base_end=503)
    assert {"b": 502, "e": 503, "top": twed.EVENT_TOP} in runner.params("waitevent.events")
    assert report.io_events and report.io_events[0].latency_surge


def test_compare_evidence_in_a_ledger_yields_one_storage_candidate():
    surge = twed.compare_evidence(twed.event_deltas(CUR_EVENTS, BASE_EVENTS), CUR, BASE)[0]
    items = [EvidenceItem(id="E1", **{k: getattr(surge, k) for k in ("source", "summary", "metric", "objects")}),
             EvidenceItem(id="E2", **{k: getattr(surge, k) for k in ("source", "summary", "metric", "objects")})]
    (cause,) = candidates.candidate_causes(items, query_text=QUERY, eval_window={"mode": "window"})
    assert cause["candidate_id"] == "E1" and cause["primary_object"] == "ev_read_a", "同一现象只给一个候选"


def test_the_model_path_with_only_compare_evidence_gives_coded_actions_that_pass_the_gate():
    """模型走 compare 取证、台账里只有时段对比的 IO 证据时,处置候选每条都要有编号(r2 中间版本曾在这里因处置类别
    查不到编号而 KeyError,render 整个退出 1)。"""
    from common.evidence.ledger import EvidenceLedger
    from common.evidence.schema import ACTION_KINDS, UNKNOWN_ACTION_FIELD

    surge = twed.compare_evidence(twed.event_deltas(CUR_EVENTS, BASE_EVENTS), CUR, BASE)[0]
    item = replace(surge, id="E1")
    ledger = EvidenceLedger(ledger_id="L", instance_key="k", env_summary="", items=(item,), query_text=QUERY,
                            eval_window={"mode": "window"})
    choices = candidates.action_candidates(ledger)
    assert choices and all(c["candidate_id"].startswith("A-E1-") for c in choices)
    assert all(c["action"]["kind"] in ACTION_KINDS and c["action"]["kind"] != UNKNOWN_ACTION_FIELD for c in choices)
    raw = {"status": "potential", "root_causes": [{"candidate_id": "E1"}],
           "actions": [{"candidate_id": c["candidate_id"]} for c in choices]}
    sub = prepare_submission(ledger, raw)
    assert sub.result.ok, sub.result.violations


# ---------------------------------------------------------------- 摘要补充句

def _sql(sid, driver, avg_ratio, calls_ratio=1.0):
    return SqlDeltaItem(sql_id=sid, query_sample="select 1", user_name="u", cur_calls=100, base_calls=100,
                        cur_db_ms=200.0, base_db_ms=100.0, delta_db_ms=100.0, cur_avg_ms=2.0, base_avg_ms=1.0,
                        calls_ratio=calls_ratio, avg_time_ratio=avg_ratio, driver=driver, delta_share_pct=30.0,
                        is_new_sql=False)


def test_all_top_statements_slowing_together_is_called_a_global_slowdown():
    text = window_hint.sync_slowdown([_sql("1", "stable", 1.6), _sql("2", "stable", 1.5), _sql("3", "per_call_slower", 2.2)])
    assert "全体同步变慢，不是单条语句造成" in text and "1.6、1.5、2.2" in text
    assert window_hint.sync_slowdown([_sql("1", "stable", 1.6), _sql("2", "calls_surge", 1.5, 3.0)]) == ""
    assert window_hint.sync_slowdown([_sql("1", "stable", 1.6), _sql("2", "stable", 1.1)]) == ""
    assert window_hint.sync_slowdown([_sql("1", "stable", 1.6)]) == "", "一条谈不上全体"


def test_hint_lines_only_in_window_mode():
    model = SimpleNamespace(window_snaps=CUR, baseline_snaps=BASE)
    window = SimpleNamespace(eval_window={"mode": "window"}, sql_deltas=(), time_model=model)
    assert window_hint.lines(window, "diagnose.py") == [
        window_hint.COMPARE_HINT + "diagnose.py compare --cur-begin 503 --cur-end 504 --base-begin 502 --base-end 503"]
    assert window_hint.lines(SimpleNamespace(eval_window={"mode": "now"}, sql_deltas=(), time_model=model), "d") == []
    assert window_hint.compare_command(SimpleNamespace(window_snaps=CUR, baseline_snaps=()), "d") == ""
    done = SimpleNamespace(eval_window={"mode": "window"}, sql_deltas=(), time_model=model,
                           stop_decision=SimpleNamespace(code="STOP_EXPLAINED"))
    assert window_hint.lines(done, "d") == [], "已确证、直接提交时不引去深挖"


# ---------------------------------------------------------------- 备库:不读观测覆盖度

def test_known_standby_skips_the_coverage_task():
    assert assessment.OBS_COVERAGE in assessment.history_tasks(Runner())
    assert assessment.OBS_COVERAGE not in assessment.history_tasks(Runner(), standby=True)
    assert assessment.known_standby(SimpleNamespace(version_layer=SimpleNamespace(role="standby")))
    assert not assessment.known_standby(None)


def _time_only_triage(tmp_path, runner, **kw):
    return pack.collect_triage(runner, query_text=QUERY, kb_dir=tmp_path / "missing", detail_dir=tmp_path / "d",
                               begin_time="2026-03-01 09:00:00", end_time="2026-03-01 09:10:00", **kw)


def test_triage_on_a_known_standby_never_reads_coverage(tmp_path):
    profile = SimpleNamespace(version_layer=SimpleNamespace(role="standby", db_timezone=""))
    runner = Runner(in_recovery="t", coverage_error=True)
    _time_only_triage(tmp_path, runner, env_profile=profile)
    assert not runner.params(assessment.OBS_COVERAGE)


def test_coverage_error_found_to_be_on_a_standby_is_not_a_degradation(tmp_path):
    standby = _time_only_triage(tmp_path, Runner(in_recovery="t", coverage_error=True))
    assert not any(item.startswith(assessment.OBS_COVERAGE) for item in standby.skipped_items)
    primary = _time_only_triage(tmp_path, Runner(in_recovery="f", coverage_error=True))
    assert any(item.startswith(assessment.OBS_COVERAGE) for item in primary.skipped_items)
    raw = {assessment.OBS_COVERAGE: SafeResult(script="c", ok=True), "env.fingerprint": SafeResult(
        script="f", ok=True, rows=({"in_recovery": "t"},))}
    assert assessment.drop_standby_coverage(raw) is raw, "取到了就照用"

