"""首诊窗口模式:自取那段时间的实测进台账(P2)、累计榜不算已证实(P6)、有带对象的实测异常时给 potential 骨架(P7)。

机制:所问时段过去之后,首诊原来台账里只有自统计重置以来的累计榜(还算已证实的实测),判缺证就给 inconclusive,
写作要求「严禁猜列」,有实测依据的方向也写不出来。这里用虚构的应用与快照走一遍 collect_triage → 判断模板 → 证据门。
"""
import datetime as dt

from common.evidence import from_triage_pack
from common.evidence.ledger import EvidenceItem
from common.evidence.renderer import _render_inconclusive_brief
from common.evidence.schema import InconclusiveInfo, StructuredJudgment
from common.evidence.submission import prepare_submission
from common.triage import assessment, pack, potential, summary, winprobe

BEGIN, END = "2026-03-01 09:00:00", "2026-03-01 09:20:00"
QUERY = "大约 1 小时前报了一批 memory is temporarily unavailable，一分钟左右后自己好了，当时是什么原因？"


def _minutes(start: dt.datetime, n: int, spike=None):
    rows = []
    for k in range(n):
        minute = start + dt.timedelta(minutes=k)
        apps = {"app-a": 10.0, "app-b": 8.0}
        if spike and minute.strftime("%H:%M") == spike:
            apps = {"app-a": 400.0, "app-b": 9.0}
        rows.extend({"minute_ts": minute.strftime("%Y-%m-%d %H:%M:00"), "app_name": app, "avg_active": v}
                    for app, v in apps.items())
    return rows


class _Runner:
    def __init__(self, spike="09:05"):
        snaps = [(101 + k, "2026-03-01 %02d:03:00" % (6 + k)) for k in range(5)]
        self.data = {
            "topsql.top_sql": [dict(unique_sql_id="42", calls=900, avg_ms=2, total_sec=1.8, query="select 1 from app.t")],
            "health.live_counters": [{"item": "now", "value": "2026-03-01 10:30:00"},
                                     {"item": "postmaster_start", "value": "2026-02-20 00:00:00"}],
            "wdr.snapshots": [{"snapshot_id": sid, "start_ts": ts} for sid, ts in snaps],
            winprobe.LOAD_SCRIPT: [{"snapshot_id": sid, "xact_rollback": rb, "xact_commit": 1000 * i}
                                   for i, (sid, rb) in enumerate(zip(range(101, 106), (0, 100, 200, 1500, 2700)))],
            winprobe.MEM_SCRIPT: [{"memorytype": "max_dynamic_memory", "memorymbytes": "32000"},
                                  {"memorytype": "dynamic_peak_memory", "memorymbytes": "31990"}],
        }
        self.spike, self.calls = spike, []

    def run(self, name, values=None):
        self.calls.append(name)
        if name == winprobe.ASP_SCRIPT:
            begin = dt.datetime.strptime(values["begin_time"], "%Y-%m-%d %H:%M:%S")
            return _minutes(begin, 20, self.spike if values["begin_time"] == BEGIN else None)
        return self.data.get(name, [])


def _triage(tmp_path, runner, **kw):
    return pack.collect_triage(runner, query_text=QUERY, kb_dir=tmp_path / "missing", detail_dir=tmp_path / "d", **kw)


def test_window_mode_records_what_the_window_left_behind(tmp_path):
    result = _triage(tmp_path, _Runner(), begin_time=BEGIN, end_time=END)
    by_source = {ev.source: ev for ev in result.evidence}
    active = by_source[winprobe.TASK_ACTIVE]
    assert active.metric == winprobe.METRIC_ACTIVE_SURGE and active.objects == ("app-a",) and active.confirmed
    assert "09:05" in active.summary and "app-a" in active.summary
    assert by_source[winprobe.TASK_WDR].metric == winprobe.METRIC_ROLLBACK_SURGE
    assert by_source[winprobe.TASK_MEMORY].metric == winprobe.METRIC_PEAK_NEAR       # 题述是内存类
    top = by_source["triage.top_sql"]
    assert not top.confirmed and "不对应所问时段" in top.summary                       # P6
    # 有带对象的实测异常:停止原因写明只能给潜在根因(与模板一致),不再是笼统的 WINDOW_FACTS_GAP(r2)
    assert result.stop_decision.reason == potential.gap_reason(result.evidence)
    assert "只能指向潜在根因" in result.stop_decision.reason and "app-a" in result.stop_decision.reason
    assert [ev.id for ev in result.evidence] == ["E%d" % i for i in range(1, len(result.evidence) + 1)]


def test_window_anomaly_with_an_object_gives_a_potential_template_that_passes_the_gate(tmp_path):
    result = _triage(tmp_path, _Runner(), begin_time=BEGIN, end_time=END)
    tpl = summary.build_judgment_template(result)
    assert tpl["status"] == "potential"
    root, = tpl["root_causes"]
    ids = {ev.source: ev.id for ev in result.evidence}
    assert root["primary_object"] == "app-a" and root["missing"]
    assert root["evidence_ids"] == [ids[winprobe.TASK_ACTIVE], ids[winprobe.TASK_WDR], ids[winprobe.TASK_MEMORY]]
    sub = prepare_submission(from_triage_pack(result, query_text=QUERY), tpl)
    assert sub.result.ok, sub.result.violations


def test_window_without_an_anomaly_stays_inconclusive(tmp_path):
    result = _triage(tmp_path, _Runner(spike=None), begin_time=BEGIN, end_time=END)
    active = next(ev for ev in result.evidence if ev.source == winprobe.TASK_ACTIVE)
    assert active.metric == winprobe.METRIC_ACTIVE_PEAK
    assert result.stop_decision.reason == assessment.WINDOW_FACTS_GAP                 # 没有落点:原写法
    assert summary.build_judgment_template(result)["status"] == "inconclusive"


def test_realtime_mode_is_unchanged(tmp_path):
    runner = _Runner()
    result = _triage(tmp_path, runner)
    assert not any(ev.source in winprobe.SOURCES for ev in result.evidence)
    assert winprobe.ASP_SCRIPT not in runner.calls
    top = next(ev for ev in result.evidence if ev.source == "triage.top_sql")
    # 实时模式下累计榜同样不对应此刻,只作背景(不再算已证实)
    assert not top.confirmed and "不对应此刻" in top.summary and "不对应所问时段" not in top.summary


def _item(eid, metric, objects=(), confirmed=True):
    return EvidenceItem(id=eid, source="x", summary="s", metric=metric, objects=objects, confirmed=confirmed)


def test_potential_template_cites_supporting_measurements_and_caps_at_three():
    items = [_item("E%d" % i, winprobe.METRIC_ACTIVE_SURGE, ("app-%d" % i,)) for i in range(1, 5)]
    items += [_item("E9", winprobe.METRIC_ROLLBACK_SURGE), _item("E10", winprobe.METRIC_PEAK_NEAR, confirmed=False)]
    tpl = potential.template(items, {"precedent_matched": False})
    assert [r["primary_object"] for r in tpl["root_causes"]] == ["app-1", "app-2", "app-3"]
    assert all(r["evidence_ids"][1:] == ["E9"] for r in tpl["root_causes"])          # 未证实的不引
    assert tpl["root_causes"][0]["missing"] == potential.MISSING and tpl["actions"] == []
    assert potential.template([_item("E1", winprobe.METRIC_ACTIVE_SURGE)], {}) is None  # 没有对象不当落点
    assert potential.template([_item("E1", winprobe.METRIC_ROLLBACK_SURGE)], {}) is None


def test_inconclusive_writing_asks_for_potential_when_the_ledger_has_an_anomaly(tmp_path):
    result = _triage(tmp_path, _Runner(), begin_time=BEGIN, end_time=END)
    ledger = from_triage_pack(result, query_text=QUERY)
    judgment = StructuredJudgment(status="inconclusive", inconclusive=InconclusiveInfo("a", "b", "c"))
    _, _, instructions = _render_inconclusive_brief(ledger, judgment)
    assert any("改交 potential" in line and "app-a" in line for line in instructions)
    quiet = from_triage_pack(_triage(tmp_path, _Runner(spike=None), begin_time=BEGIN, end_time=END), query_text=QUERY)
    _, _, instructions = _render_inconclusive_brief(quiet, judgment)
    assert not any("改交 potential" in line for line in instructions)


def test_compact_template_in_triage_output_is_submittable(tmp_path):
    import json
    result = _triage(tmp_path, _Runner(), begin_time=BEGIN, end_time=END)
    block = summary.render_judgment_template(result, "/tmp/l.json", compact=True)
    raw = json.loads(next(line for line in block.splitlines() if line.startswith("{")))
    root, = raw["root_causes"]
    assert raw["status"] == "potential" and root["primary_object"] == "app-a" and "candidate_id" not in root
    sub = prepare_submission(from_triage_pack(result, query_text=QUERY), raw)
    assert sub.result.ok, sub.result.violations
    stdout = summary.render_triage_stdout(result, "/tmp/l.json")
    ids = {ev.source: ev.id for ev in result.evidence}
    for source in winprobe.SOURCES:                                   # 模板引用的实测在首诊输出里看得到原文
        assert "[%s]" % ids[source] in stdout
    assert "只能指向潜在根因" in stdout and "不足以将报告的现象" not in stdout     # 停止原因与模板一致(r2)
    assert summary.stdout_budget(result) > summary.MAX_SUMMARY_BYTES     # 引用的支撑实测各加一段预算
    facts = [line for line in stdout.splitlines() if line.startswith("- [")]
    assert facts[0].startswith("- [%s]" % ids[winprobe.TASK_ACTIVE])     # 模板引用的实测排最前,裁剪时不先丢


def test_cited_facts_survive_trimming_with_real_length_paths(tmp_path):
    """真实部署的技能路径、台账路径都很长:模板引用的实测原文照样都在首诊输出里(r2)。"""
    result = _triage(tmp_path, _Runner(), begin_time=BEGIN, end_time=END)
    ledger = "/home/u/" + "x" * 60 + "/gsdb_home/evidence/10.0.0.1__db/20260301-090000-0123456789ab.json"
    script = "/data/config/opencode/skills/gaussdb-diagnose/scripts/diagnose.py"
    stdout = summary.render_triage_stdout(result, ledger, session_handle="s" * 12, script_path=script)
    assert len(stdout.encode("utf-8")) <= summary.stdout_budget(result)
    for eid in potential.cited(result.evidence):
        assert "- [%s]" % eid in stdout
