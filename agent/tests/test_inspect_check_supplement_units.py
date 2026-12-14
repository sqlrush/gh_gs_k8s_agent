"""check 的库外补采(设计 §3.3 第 4 轮):不光补缺的槽,根因只有库内一类来源时也补调能给第二类独立来源的
库外数据 —— 变化槽的任务、操作日志、参数修改历史一律要,候选与语句有关时再加范围槽的平台 TopSql、慢 SQL;
受轮数与预算约束,start 或前一轮已调过的不重复调;没查成的按登记名记进「查不了的部分」。"""
import pathlib
import time

import pytest

from common.evidence.ledger import EvidenceItem, EvidenceLedger, append_items, load_ledger, save_ledger
from common.inspect import (analysis, checkflow, connect, flow, platform_probe as pp, rounds, slots,
                            sufficiency as suf, workdir)
from common.inspect.slots import MEASURED, SlotBoard
from common.mgmt.result import MgmtResult

SID = "ses_checksupp0001"
WINDOW = {"begin": "2026-12-12 12:00:00", "end": "2026-12-12 16:00:00"}
SQL_CAND = {"candidate_id": "E1", "title": "语句单次变慢", "primary_object": "SQL 3058812746", "evidence_ids": ["E1"]}
LOCK_CAND = {"candidate_id": "E2", "title": "根会话持锁阻塞后续请求", "primary_object": "pid=7", "evidence_ids": ["E2"]}


def _sql(eid, category="sql", source="triage.sql_delta"):
    return EvidenceItem(id=eid, source=source, summary="实测 %s" % eid, category=category, ts="2026-12-12 15:00:00")


def _api(eid):
    return EvidenceItem(id=eid, source="api:api.gaussdb.task.list", summary="任务", category="inspect",
                        metric="change", ts="2026-12-12 13:00:00")


def _ledger(*items):
    return EvidenceLedger(ledger_id="L1", instance_key="k", env_summary="e", items=tuple(items),
                          inspect={"session_id": "ses_x", "window": WINDOW})


def _full():
    board = SlotBoard()
    for name in slots.SLOTS:
        board = board.mark(name, MEASURED, "实测")
    return board


def test_sql_only_root_cause_asks_change_and_scope_from_the_platform():
    report = suf.assess(_ledger(_sql("E1")), _full(), candidates=[SQL_CAND], remaining_s=100)
    assert report.single_source and report.second_slots == ("change", "scope")


def test_non_sql_root_cause_asks_only_the_change_slot():
    report = suf.assess(_ledger(_sql("E2", category="lock", source="triage.lock_chain")), _full(),
                        candidates=[LOCK_CAND], remaining_s=100)
    assert report.second_slots == ("change",)


def test_no_platform_supplement_when_the_missing_kind_is_in_database():
    api_only = suf.assess(_ledger(_api("E1")), _full(), candidates=[SQL_CAND], remaining_s=100)
    assert api_only.single_source and api_only.second_slots == ()
    both = suf.assess(_ledger(_sql("E1"), _api("E2")), _full(),
                      candidates=[{**SQL_CAND, "evidence_ids": ["E1", "E2"]}], remaining_s=100)
    assert both.sufficient and both.second_slots == ()


def test_supplement_plan_merges_slots_and_skips_what_was_called():
    probes = checkflow.supplement_probes(("change",), ("change", "scope"), done=("tasks", "top_sql"))
    assert [p.name for p in probes] == ["param_history", "operations", "slow_sql_list"]
    assert checkflow.supplement_probes(("object", "time"), (), done=()) == ()


def test_metric_mismatch_also_asks_platform_load_in_check():
    probes = checkflow.supplement_probes((), (), done=("tasks",), verdict="metric_mismatch")
    assert [p.name for p in probes] == ["backups", "backup_policy", "operations"]
    assert checkflow.supplement_probes((), (), done=(), verdict="confirmed") == ()


# ---------------------------------------------------------------- check 端到端(登录、取证、平台用桩)

class _Session:
    """管控会话桩:适配函数都换成了桩,覆盖账本是空的(没查成的靠探查结果本身记)。"""

    def coverage(self):
        return []

    def now(self):
        return "2026-12-12 16:00:00"


@pytest.fixture
def env(tmp_path, monkeypatch):
    monkeypatch.setenv("GSDB_HOME", str(tmp_path / "home"))
    monkeypatch.setattr(flow.gconfig, "mode", lambda: "api")
    monkeypatch.setattr(flow, "_aliases", lambda: ())
    monkeypatch.setattr(connect, "known_names", lambda: ())
    monkeypatch.setattr(connect, "login", lambda script, target, env=None: connect.Login("hdl01", "主库", "ok"))
    monkeypatch.setattr(connect, "open_session", lambda handle: connect.Opened(object(), "10.0.0.1-5432", None, "",
                                                                                "postgres"))
    monkeypatch.setattr(connect, "mgmt_session", lambda opened: _Session())
    monkeypatch.setattr(rounds, "round_two", lambda inputs, budget: analysis.Bridged(analysis.ONSET, error="跳过"))
    return {workdir.ENV_WORK: str(tmp_path / "work"), workdir.ENV_SESSION_ID: SID,
            workdir.ENV_SESSION_TITLE: "CHG-1", workdir.ENV_SESSION_CREATED_MS: str(int(time.time() * 1000))}


def _platform(monkeypatch, calls, failing=()):
    from common import mgmt

    def fake(name):
        def call(s, start=None, end=None, **kw):
            calls.append((name, start, end))
            if name in failing:
                return MgmtResult(api="api.tpops.audit.operations", status="not_enabled", note="本环境未开通",
                                  source="TPOPS 查询操作日志")
            return MgmtResult(api="api.gaussdb.%s" % name, status="ok", rows=({"name": name},),
                              source="GaussDB 管理面 %s" % name, fetched_at="2026-12-12 16:00:00")
        return call
    for p in (*pp.PROBES, *pp.CHANGE_PROBES, *pp.SCOPE_PROBES, pp.Probe("backups", "change"),
              pp.Probe("backup_policy", "change")):
        monkeypatch.setattr(mgmt, p.name, fake(p.name))


def _start(env, monkeypatch, raw, calls):
    _platform(monkeypatch, calls, failing=("operations",))
    monkeypatch.setattr(rounds, "_triage", lambda inputs: None)
    rt = flow.Runtime(env, "/x/login.py", "/x/inspect.py")
    code, _text = flow.start(raw, rt)
    assert code == 0
    return pathlib.Path(env[workdir.ENV_WORK]) / SID


def _with_sql_item(work):
    state = workdir.load_state(work)
    ledger = load_ledger(state["ledger"])
    updated = append_items(ledger, [EvidenceItem(id="", source="triage.sql_delta", category="sql", kind="measured",
                                                 confirmed=True, summary="语句 3058812746 单次 38 → 160 ms",
                                                 ts="2026-12-12 15:00:00")])
    save_ledger(updated)
    return updated.items[-1].id


def test_start_records_which_platform_probes_were_called(env, monkeypatch):
    calls = []
    work = _start(env, monkeypatch, '{"instance": "10.0.0.1", "text": "参数变更后巡检"}', calls)
    state = workdir.load_state(work)
    assert set(state["probed"]) == {p.name for p in (*pp.PROBES, *pp.CHANGE_PROBES)}
    assert "api.tpops.audit.operations" in state["unchecked"]


def test_check_supplements_a_second_source_once_and_skips_what_start_called(env, monkeypatch):
    calls = []
    work = _start(env, monkeypatch, '{"instance": "10.0.0.1", "window": {"from": "%s", "to": "%s"}}'
                  % (WINDOW["begin"], WINDOW["end"]), calls)
    eid = _with_sql_item(work)
    monkeypatch.setattr(checkflow, "_candidates", lambda ledger: [{**SQL_CAND, "candidate_id": eid,
                                                                   "evidence_ids": [eid]}])
    del calls[:]
    code, text = checkflow.run(work, "/x/inspect.py")
    names = [c[0] for c in calls]
    assert code == 0 and names == ["param_history", "tasks", "operations", "top_sql", "slow_sql_list"]
    assert all((s, e) == (WINDOW["begin"], WINDOW["end"]) for _n, s, e in calls)
    assert "程序已补采（库外）" in text
    state = workdir.load_state(work)
    assert "api.tpops.audit.operations" in state["unchecked"]
    assert set(names) <= set(state["probed"])
    ledger = load_ledger(state["ledger"])
    assert any(it.source == "api:api.gaussdb.param_history" for it in ledger.items)
    del calls[:]
    checkflow.run(work, "/x/inspect.py")
    assert calls == []                                                 # 第二轮:都调过了,不重复调


def test_check_does_not_repeat_what_a_change_trigger_already_probed(env, monkeypatch):
    calls = []
    work = _start(env, monkeypatch, '{"instance": "10.0.0.1", "text": "参数变更后巡检"}', calls)
    eid = _with_sql_item(work)
    monkeypatch.setattr(checkflow, "_candidates", lambda ledger: [{**SQL_CAND, "candidate_id": eid,
                                                                   "evidence_ids": [eid]}])
    del calls[:]
    checkflow.run(work, "/x/inspect.py")
    assert [c[0] for c in calls] == ["top_sql", "slow_sql_list"]
