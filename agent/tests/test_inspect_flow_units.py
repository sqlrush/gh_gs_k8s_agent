"""巡检编排端到端(登录、取证用桩):start 的回执与 state、被拒 / 繁忙 / 登录失败 / 编排出错、同会话重放;
finish 的判级与状态注释;fallback 在有无结论、已收口三种情况下的输出。状态注释始终与 status.json 一致。"""
import json
import pathlib
import time

import pytest

from common.evidence.ledger import load_ledger
from common.evidence.pack import build_pack, save_pack
from common.evidence.schema import StructuredJudgment
from common.inspect import (analysis, closing, connect, ending, fallback, flow, lock, platform_probe, rounds,
                            status as st, workdir)

SID = "ses_flowunit0001"


@pytest.fixture
def env(tmp_path, monkeypatch):
    monkeypatch.setenv("GSDB_HOME", str(tmp_path / "home"))
    monkeypatch.setattr(flow.gconfig, "mode", lambda: "api")
    monkeypatch.setattr(flow, "_aliases", lambda: ())
    monkeypatch.setattr(connect, "known_names", lambda: ())
    monkeypatch.setattr(connect, "login", lambda script, target, env=None: connect.Login("hdl01", "主库", "ok"))
    monkeypatch.setattr(connect, "open_session", lambda handle: connect.Opened(object(), "10.0.0.1-5432", None, "",
                                                                                "postgres"))
    monkeypatch.setattr(rounds, "round_one", lambda inputs, budget: rounds.RoundOne(
        pack=None, probe=platform_probe.probe(None, time.monotonic() + 5), alert=None,
        failures=("首诊：超时（30 秒内没做完）",)))
    monkeypatch.setattr(rounds, "round_two", lambda inputs, budget: analysis.Bridged(analysis.ONSET,
                                                                                     error="分析模块未就绪"))
    return {workdir.ENV_WORK: str(tmp_path / "work"), workdir.ENV_SESSION_ID: SID,
            workdir.ENV_SESSION_TITLE: "ALM-1", workdir.ENV_SESSION_CREATED_MS: str(int(time.time() * 1000))}


def _rt(env, sid=SID):
    return flow.Runtime({**env, workdir.ENV_SESSION_ID: sid}, "/x/login.py", "/x/inspect.py")


def _work(env, sid=SID):
    return pathlib.Path(env[workdir.ENV_WORK]) / sid


def _consistent(work, text):
    saved = st.read(work)
    assert st.last_line(text) == saved.comment()
    assert json.loads((work / workdir.STATUS_FILE).read_text(encoding="utf-8")) == saved.to_dict()
    return saved


def test_start_produces_receipt_state_and_ledger(env):
    code, text = flow.start('{"instance": "10.0.0.1"}', _rt(env))
    work = _work(env)
    assert code == 0 and "巡检首诊回执" in text and "/x/inspect.py" in text and "diagnose.py" not in text
    assert "按 postgres 登录" in text
    state = workdir.load_state(work)
    assert state["phase"] == flow.PHASE_STARTED and state["role"] == "主库" and state["db"] == "postgres"
    assert set(state["unchecked"]) == {"mgmt", "triage", "onset"}            # 没有管控会话:平台侧合成一条
    assert "平台侧 %d 项" % len(platform_probe.PROBES) in text
    ledger = load_ledger(state["ledger"])
    assert ledger.is_inspect and ledger.inspect["session_id"] == SID and ledger.inspect["deadline_s"] == 300
    assert not (work / workdir.STATUS_FILE).exists()
    assert json.loads((work / workdir.TRIGGER_FILE).read_text(encoding="utf-8")) == {"instance": "10.0.0.1"}
    assert flow.start('{"instance": "10.0.0.1"}', _rt(env)) == (0, text)          # 同会话重跑:重放,不重复取证


def test_alert_trigger_claims_and_verdict_in_receipt(env):
    raw = '{"instance": "10.0.0.1", "alert": {"name": "CPU 使用率高", "value": 92, "threshold": 80}}'
    _code, text = flow.start(raw, _rt(env))
    assert "- CPU 使用率高" in text and "触发方的说法" not in text
    assert "告警核实：没有结论（n/a），告警核实没做成" in text
    state = workdir.load_state(_work(env))
    assert state["claims"][0] == {"slot": "phenomenon", "summary": "CPU 使用率高", "source": "trigger"}


def test_rejected_trigger(env):
    code, text = flow.start('{"db": "x"}', _rt(env))
    saved = _consistent(_work(env), text)
    assert code == 0 and saved.status == "rejected" and "无实例" in saved.folder


def test_unknown_instance_name_is_rejected(env):
    code, text = flow.start('{"instance": "core-db"}', _rt(env))
    assert _consistent(_work(env), text).status == "rejected" and "别名" in text


def test_busy_when_instance_already_inspected(env):
    flow.start('{"instance": "10.0.0.1"}', _rt(env))
    code, text = flow.start('{"instance": "10.0.0.1"}', _rt(env, "ses_flowunit0002"))
    saved = _consistent(_work(env, "ses_flowunit0002"), text)
    assert code == 0 and saved.status == "busy" and saved.top_severity == "none"


def test_login_failure_releases_lease(env, monkeypatch):
    def refuse(*_a, **_k):
        raise connect.LoginError("登录失败：连接被拒绝")
    monkeypatch.setattr(connect, "login", refuse)
    code, text = flow.start('{"instance": "10.0.0.1"}', _rt(env))
    saved = _consistent(_work(env), text)
    assert saved.status == "failed" and saved.unchecked == ("login",) and "连接被拒绝" in text
    assert lock.acquire(pathlib.Path(env[workdir.ENV_WORK]), "10.0.0.1", "ses_other", 300, limit=4).ok


def test_unexpected_error_is_failed_not_crash(env, monkeypatch, capsys):
    def boom(*_a, **_k):
        raise RuntimeError("bug")
    monkeypatch.setattr(rounds, "round_one", boom)
    code, text = flow.start('{"instance": "10.0.0.1"}', _rt(env))
    assert code == 0 and _consistent(_work(env), text).status == "failed"
    assert "RuntimeError" in capsys.readouterr().err


def _conclude(env, judgment):
    state = workdir.load_state(_work(env))
    ledger = load_ledger(state["ledger"])
    save_pack(build_pack(ledger, "正文", judgment=StructuredJudgment.from_dict(judgment)))


def test_finish_healthy(env):
    flow.start('{"instance": "10.0.0.1"}', _rt(env))
    assert closing.finish(_work(env))[0] == 2                                 # 还没有结论
    _conclude(env, {"status": "healthy"})
    code, text = closing.finish(_work(env))
    saved = _consistent(_work(env), text)
    assert code == 0 and (saved.status, saved.top_severity) == ("healthy", "none")
    state = workdir.load_state(_work(env))
    assert state["phase"] == closing.PHASE_FINISHED and state["needs_human"] and state["findings"] == []
    assert saved.needs_human == len(state["needs_human"])                    # 「本次没查成」一条
    assert lock.acquire(pathlib.Path(env[workdir.ENV_WORK]), "10.0.0.1", "ses_other", 300, limit=4).ok


def test_finish_issue_without_baseline_deviation_is_p2(env):
    flow.start('{"instance": "10.0.0.1"}', _rt(env))
    _conclude(env, {"status": "issues_found", "health_issues": [
        {"severity": "P0", "title": "连接数逼近上限", "impact": "i", "action": "a", "evidence_ids": []}]})
    code, text = closing.finish(_work(env))
    saved = st.read(_work(env))
    assert code == 0 and (saved.status, saved.top_severity) == ("issues", "P2")
    assert workdir.load_state(_work(env))["findings"][0]["severity"] == "P2"
    assert "「连接数逼近上限」报的是 P0，但这次没有告警属实、没有此刻正在发生的影响" in text   # 巡检状态写明封顶原因
    assert workdir.load_state(_work(env))["graded"][0]["capped"] is True


def test_fallback_without_conclusion(env):
    flow.start('{"instance": "10.0.0.1"}', _rt(env))
    code, text = fallback.run(_work(env))
    saved = _consistent(_work(env), text)
    assert code == 0 and saved.status == "failed" and saved.fallback is True and saved.needs_human == 1
    assert fallback.NO_CONCLUSION in text and fallback.TIMEOUT_HUMAN in text and "库内首诊" in text
    assert lock.acquire(pathlib.Path(env[workdir.ENV_WORK]), "10.0.0.1", "ses_other", 300, limit=4).ok


def test_fallback_replays_closed_endings(env):
    _code, first = flow.start('{"db": "x"}', _rt(env))
    code, text = fallback.run(_work(env))
    saved = _consistent(_work(env), text)
    assert saved.status == "rejected" and saved.fallback is True
    assert st.strip_comments(text).strip() == st.strip_comments(first).strip()


def test_fallback_on_empty_directory(tmp_path):
    work = tmp_path / "ses_emptywork01"
    work.mkdir()
    code, text = fallback.run(work)
    saved = _consistent(work, text)
    assert code == 0 and saved.status == "failed" and saved.fallback is True


def test_folder_follows_session(env):
    flow.start('{"db": "x"}', _rt(env))
    saved = st.read(_work(env))
    assert saved.folder == ending.folder_of("", workdir.session_info({**env}))


def test_check_two_rounds_then_wrap_up(env):
    from common.inspect import checkflow, sufficiency
    flow.start('{"instance": "10.0.0.1"}', _rt(env))
    texts = [checkflow.run(_work(env), "/x/inspect.py") for _ in range(3)]
    assert [code for code, _t in texts] == [0, 0, 0]
    first, second, third = (t for _c, t in texts)
    assert "第 1/2 轮" in first and "补完再跑一次 check" in first and "/x/inspect.py record --ledger" in first
    assert sufficiency.LAST_ROUND_LINE in second and "/x/inspect.py record --ledger" in second
    assert sufficiency.WRAP_UP_LINE in third and "record --ledger" not in third
    state = workdir.load_state(_work(env))
    assert state["check_rounds"] == 2 and state["unchecked"].count("mgmt") == 1


def test_check_before_start_and_after_finish(env, tmp_path):
    from common.inspect import checkflow
    empty = tmp_path / "ses_nostart0001"
    empty.mkdir()
    assert checkflow.run(empty, "/x/inspect.py")[0] == 2
    flow.start('{"instance": "10.0.0.1"}', _rt(env))
    _conclude(env, {"status": "healthy"})
    closing.finish(_work(env))
    assert checkflow.run(_work(env), "/x/inspect.py") == (0, "本次巡检已收口，不再补采。\n")


def test_ledger_mark_carries_profile_topics(env):
    flow.start('{"instance": "10.0.0.1", "alert": {"name": "CPU 使用率高", "metric": "cpu_usage"}}', _rt(env))
    ledger = load_ledger(workdir.load_state(_work(env))["ledger"])
    assert ledger.topics and "cpu" in ledger.topics


def test_finish_records_baseline_and_reads_it_back(env):
    from common.finding_triage import BASELINE_CODES_KEY, PERSISTENT_MIN_RUNS
    from common.inspect import health_grade
    from common.memory.store import load_memory
    issue = {"status": "issues_found", "health_issues": [
        {"severity": "P1", "title": "连接数逼近上限", "impact": "i", "action": "a", "evidence_ids": [],
         "exemption_code": "CONN_HIGH"}]}
    for n in range(PERSISTENT_MIN_RUNS):
        sid = "ses_baseline%04d" % n
        flow.start('{"instance": "10.0.0.1"}', _rt(env, sid))
        state = workdir.load_state(_work(env, sid))
        save_pack(build_pack(load_ledger(state["ledger"]), "正文", judgment=StructuredJudgment.from_dict(issue)))
        assert closing.finish(_work(env, sid))[0] == 0
        assert closing.finish(_work(env, sid))[0] == 0                        # 重跑 finish 不重复记快照
    key = load_ledger(state["ledger"]).instance_key
    snaps = load_memory(key).baseline_snapshots
    assert len(snaps) == PERSISTENT_MIN_RUNS and snaps[0].metrics[BASELINE_CODES_KEY] == ["CONN_HIGH"]
    assert health_grade.persistent_codes(key) == ("CONN_HIGH",)
    assert workdir.load_state(_work(env, sid))["graded"][0]["bucket"] == "actionable"   # 本次判级时历史还不够
    sid = "ses_baseline0099"
    flow.start('{"instance": "10.0.0.1"}', _rt(env, sid))
    state = workdir.load_state(_work(env, sid))
    save_pack(build_pack(load_ledger(state["ledger"]), "正文", judgment=StructuredJudgment.from_dict(issue)))
    closing.finish(_work(env, sid))
    assert st.read(_work(env, sid)).top_severity == "P2"                          # 连续 3 次都有:长期如此
    assert workdir.load_state(_work(env, sid))["graded"][0]["bucket"] == "observation"


def test_env_fact_only_conclusion_is_healthy_without_findings(env):
    flow.start('{"instance": "10.0.0.1"}', _rt(env))
    _conclude(env, {"status": "issues_found", "health_issues": [
        {"severity": "P1", "title": "复制槽不保留 WAL", "impact": "单机部署", "action": "a", "evidence_ids": [],
         "exemption_code": "WAL_SLOT_INACTIVE"}]})
    code, text = closing.finish(_work(env))
    saved = _consistent(_work(env), text)
    state = workdir.load_state(_work(env))
    assert code == 0 and (saved.status, saved.top_severity) == ("healthy", "none")
    assert state["findings"] == [] and state["graded"][0]["bucket"] == "env_fact"
    assert "环境事实或已豁免，正文不报成问题、不提豁免：复制槽不保留 WAL" in text


def test_alert_trigger_gives_triage_a_closed_window_but_keeps_the_inspection_window_open(env, monkeypatch):
    seen = {}

    def one(inputs, budget):
        seen.update(begin=inputs.begin, end=inputs.end)
        return rounds.RoundOne(pack=None, probe=platform_probe.probe(None, time.monotonic() + 5), alert=None)
    monkeypatch.setattr(rounds, "round_one", one)
    flow.start('{"instance": "10.0.0.1", "alert": {"name": "CPU 使用率高", "starts_at": "30m-ago"}}', _rt(env))
    assert seen["begin"] and seen["end"] and seen["begin"] < seen["end"]          # 首诊拿到起止
    ledger = load_ledger(workdir.load_state(_work(env))["ledger"])
    assert ledger.inspect["window"] == {"begin": seen["begin"], "end": ""}         # 巡检时间窗终点开放


# ---- 日检的整体体检(health_round):start 第 1 轮跑、check 缺了补跑 ------------------------------------------

_SLOT_F = {"dimension": "Checkpoint / WAL / Archiving", "code": "WAL_SLOT_INACTIVE", "severity": 2,
           "metric": "复制槽 s_sync", "value": "未活跃，落后 120.0G", "threshold": "应为活跃", "evidence": "依据",
           "sql_id": "", "skill": ""}
_HEALTH = {"conn": "api/x", "target": "", "checked_at": "2026-03-01 10:00:00", "overall": 2, "findings": [_SLOT_F],
           "dims": [{"dimension": "Overview", "available": True, "headline": "命中率 99.1%、连接 420/1000、最老事务 12s",
                     "headers": [], "rows": []},
                    {"dimension": "Checkpoint / WAL / Archiving", "available": True, "headline": "归档 on",
                     "headers": ["指标", "值"], "rows": [["archive_mode", "on"]], "findings": [_SLOT_F]}]}


def _health_rows():
    from common import skillrecord
    return tuple(skillrecord.convert("gaussdb-health", _HEALTH))


def test_daily_start_appends_the_health_check_and_lists_key_numbers(env, monkeypatch):
    monkeypatch.setattr(rounds, "round_one", lambda inputs, budget: rounds.RoundOne(
        pack=None, probe=platform_probe.probe(None, time.monotonic() + 5), alert=None, health=_health_rows()))
    code, text = flow.start('{"instance": "10.0.0.1"}', _rt(env))
    state = workdir.load_state(_work(env))
    ledger = load_ledger(state["ledger"])
    ids = state["health_ids"]
    assert code == 0 and ids and [it.id for it in ledger.items if it.source.startswith("record:gaussdb-health")] == ids
    assert "已跑整体体检：%s–%s" % (ids[0], ids[-1]) in text and "不用再 record gaussdb-health" in text
    assert "命中率 99.1%" in text and "发现：WAL_SLOT_INACTIVE" in text


def test_daily_start_without_health_says_so(env):
    code, text = flow.start('{"instance": "10.0.0.1"}', _rt(env))
    assert code == 0 and "体检这次没跑成" in text and workdir.load_state(_work(env))["health_ids"] == []


def test_check_runs_the_missing_health_check_for_daily_inspections(env, monkeypatch):
    from common.inspect import checkflow, health_round
    flow.start('{"instance": "10.0.0.1"}', _rt(env))
    seen = []
    monkeypatch.setattr(checkflow.health_round, "collect",
                        lambda skills_dir, handle, budget_s, env=None: seen.append(handle) or _health_rows())
    code, text = checkflow.run(_work(env), "/x/inspect.py")
    state = workdir.load_state(_work(env))
    assert code == 0 and seen == ["hdl01"] and "程序已补跑整体体检（库内）" in text
    assert health_round.covered(load_ledger(state["ledger"]))
    assert state["supplements"][-1]["skill"] == "gaussdb-health" and state["supplements"][-1]["evidence_ids"]
    checkflow.run(_work(env), "/x/inspect.py")
    assert seen == ["hdl01"]                                                          # 有了就不再补


def test_check_reports_a_health_check_it_could_not_run(env, monkeypatch):
    from common.inspect import checkflow, health_round

    def boom(*a, **k):
        raise health_round.HealthRoundError("找不到健康检查脚本（x）")
    flow.start('{"instance": "10.0.0.1"}', _rt(env))
    monkeypatch.setattr(checkflow.health_round, "collect", boom)
    code, text = checkflow.run(_work(env), "/x/inspect.py")
    assert code == 0 and "日检还没有健康检查的实测" in text and "健康检查：找不到健康检查脚本" in text
    assert "health" in workdir.load_state(_work(env))["unchecked"]
    assert '{"status":"healthy"}' not in text and '"status":"inconclusive"' in text


def test_alert_check_does_not_run_the_health_check(env, monkeypatch):
    from common.inspect import checkflow
    flow.start('{"instance": "10.0.0.1", "alert": {"name": "CPU 使用率高", "starts_at": "30m-ago"}}', _rt(env))
    monkeypatch.setattr(checkflow.health_round, "collect", lambda *a, **k: pytest.fail("告警类不补体检"))
    assert checkflow.run(_work(env), "/x/inspect.py")[0] == 0


# ---- 动态内存挤占:start 建账时补跑内存分析 ----------------------------------------------------------------------

def _hog_pack_round(monkeypatch):
    from common.inspect import seed
    hog = {"source": "triage.running_mem", "category": "sql", "metric": "running_sql_mem", "value": 14796.0,
           "objects": ["7001"], "summary": "会话 pid=7001 的语句 99001 已执行 1195 秒仍未结束，所在会话此刻占用内存 14.4 GB"}
    real = seed.build

    def build(pack, **kw):
        from common.evidence.ledger import EvidenceItem, append_items
        ledger, ids = real(pack, **kw)
        return append_items(ledger, [EvidenceItem.from_dict(hog)]), ids
    monkeypatch.setattr(seed, "build", build)


def test_start_runs_the_memory_analysis_when_the_memory_is_squeezed(env, monkeypatch):
    from common import skillrecord
    from common.inspect import mem_round
    from test_inspect_mem_round_units import SNAP
    _hog_pack_round(monkeypatch)
    seen = []
    monkeypatch.setattr(mem_round, "collect", lambda *a, **k: seen.append(a) or tuple(skillrecord.convert(mem_round.SKILL, SNAP)))
    code, text = flow.start('{"instance": "10.0.0.1", "text": "交易有点卡"}', _rt(env))
    state = workdir.load_state(_work(env))
    ledger = load_ledger(state["ledger"])
    assert code == 0 and seen and any("HashBatchContext" in it.summary for it in ledger.items)
    assert "### 内存分析" in text and "HashBatchContext" in text


def test_start_records_a_memory_analysis_it_could_not_run(env, monkeypatch):
    from common.inspect import mem_round
    _hog_pack_round(monkeypatch)

    def boom(*a, **k):
        raise mem_round.MemRoundError("时间不够（剩 3 秒），没有跑")
    monkeypatch.setattr(mem_round, "collect", boom)
    code, text = flow.start('{"instance": "10.0.0.1", "text": "交易有点卡"}', _rt(env))
    assert code == 0 and "memanalyze" in workdir.load_state(_work(env))["unchecked"]
    assert "内存分析：时间不够" in text


def test_inconclusive_missing_measurement_is_preserved_on_finish(env):
    flow.start('{"instance":"10.0.0.1"}', _rt(env))
    note = "trade.t_order 索引合计占用"
    _conclude(env, {"status": "inconclusive", "inconclusive": {
        "confirmed_so_far": "表容量可用", "missing_evidence": note, "next_step": "等待授权"}})
    for _ in range(2):
        code, text = closing.finish(_work(env))
        assert code == 0
        status = _consistent(_work(env), text)
        assert (status.status, status.top_severity) == ("issues", "P2")
        assert status.unchecked.count(note) == 1
        assert workdir.load_state(_work(env))["unchecked"] == list(status.unchecked)


@pytest.mark.parametrize("path", ["finish", "timeout", "timeout_after_render"])
def test_inspection_records_pending_request_even_on_timeout(env, path):
    from common.evidence import wl_proposals

    flow.start('{"instance":"10.0.0.1"}', _rt(env))
    work = _work(env)
    state = workdir.load_state(work)
    pid = "P-20261223-a1b2c3"
    for tag in ("new", "duplicate"):
        wl_proposals.attach(state["ledger"], {"proposal_id": pid, "status": tag, "sql": "SELECT 42",
                                              "gap": "索引合计占用"})
    if path != "timeout":
        _conclude(env, {"status": "healthy"})
    code, text = (closing.finish if path == "finish" else fallback.run)(work)
    assert code == 0
    value = _consistent(work, text)
    assert value.status != "healthy"
    assert sum(pid in v for v in value.unchecked) == 1
    assert workdir.load_state(work)["unchecked"] == list(value.unchecked)
    assert pid in text and "SELECT 42" not in str(value.unchecked)
    copy = work / "ledger" / pathlib.Path(state["ledger"]).name
    assert pid in copy.read_text()


@pytest.mark.parametrize("fallback_mode", [False, True])
def test_potential_cause_preserves_its_unverified_evidence(env, fallback_mode):
    flow.start('{"instance":"10.0.0.1"}', _rt(env))
    note = "缺少同一时段的业务库读数"
    _conclude(env, {"status": "potential", "root_causes": [
        {"id": "RC1", "evidence_ids": ["E1"], "missing": note}]})
    code, text = (fallback.run if fallback_mode else closing.finish)(_work(env))
    assert code == 0
    status = _consistent(_work(env), text)
    assert status.unchecked.count(note) == 1
    assert list(status.unchecked) == workdir.load_state(_work(env))["unchecked"]
