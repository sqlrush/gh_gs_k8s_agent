"""首诊的复制延迟一路。

备库上首诊原来只看锁链、Top SQL 和会话采样,备库一个活跃会话都没有就回 STOP_DB_NORMAL;现在备库上查本机回放位置,
落后超过阈值、隔几秒再取一次回放仍在推进时给潜在根因并引导到主库首诊(回放停住的两种情况、主库卡在备机回放
见 test_triage_replay_conflict_units)。主库上问复制延迟时查各备库的落后分段,有备库超阈值再测日志生成速度、
找当前事务日志用量遥遥领先的会话,给出候选与「暂停 / 限速 / 改到低峰(需人工执行)」的处置。
"""
import json

import pytest

from common.env_profile import standby_probe
from common.env_profile.schema import EnvProfile, VersionLayer
from common.evidence import action_policy
from common.evidence.ledger import from_triage_pack
from common.evidence.schema import ActionItem
from common.evidence.submission import prepare_submission
from common.triage import pack, replication, summary
from common.triage.candidates import action_candidates

QUESTION = "从库同步一直跟不上，延迟还在涨，帮我看看原因和处理办法"
PID, SID = "140207465372871", "2481306725"
INSERT = "INSERT INTO hist.t_ledger_old SELECT * FROM acct.t_ledger_entry WHERE txn_date = $1"
MB = 1 << 20


def _lsn(pos):
    return "%X/%08X" % (pos >> 32, pos & 0xFFFFFFFF)


BASE = (0x4E7 << 32) + 0x134E6F68
STANDBY_ROW = {
    "is_standby": "1", "receive_lsn": _lsn(BASE + 2200 * MB), "replay_lsn": _lsn(BASE), "replay_gap_bytes": str(2200 * MB),
    "last_replay_at": "2026-12-09 00:32:59", "replay_delay_s": "84", "receiver_count": "1", "receiver_pid": "4321",
    "receiver_state": "normal", "peer_role": "Primary", "peer_state": "Normal",
    "primary_flush_lsn": _lsn(BASE + 2200 * MB + 545 * 1024), "received_lsn": _lsn(BASE + 2200 * MB),
    "write_lsn": _lsn(BASE + 2200 * MB), "flush_lsn": _lsn(BASE + 2200 * MB), "sync_percent": "100%",
    "channel": "10.8.0.27:8001<--10.8.0.11:8001", "max_standby_streaming_delay": "3000",
    "recovery_min_apply_delay": "0", "enable_dcf": "off",
}
REPLICATION_ROWS = [
    {"application_name": "dn_7102", "client_addr": "10.8.0.12/32", "state": "Streaming", "sync_state": "Sync",
     "lag_bytes": str(493 * 1024), "send_lag_bytes": "0", "write_lag_bytes": str(126 * 1024), "flush_lag_bytes": "0",
     "replay_lag_bytes": str(366 * 1024)},
    {"application_name": "dn_7103", "client_addr": "10.8.0.27/32", "state": "Streaming", "sync_state": "Async",
     "lag_bytes": str(2039 * MB), "send_lag_bytes": str(310 * 1024), "write_lag_bytes": str(496 * 1024),
     "flush_lag_bytes": "0", "replay_lag_bytes": str(2038 * MB)},
]
POSITIONS = [
    [{"lsn": _lsn(BASE), "at": "2026-12-09 00:35:20.000000"}],
    [{"lsn": _lsn(BASE + int(31.62 * MB * 3)), "at": "2026-12-09 00:35:23.000000"}],
]
XLOG_ROWS = [
    {"sessionid": PID, "pid": PID, "usename": "etl_user", "application_name": "etl-app", "state": "active",
     "xlog_quantity": str(221 * MB), "unique_sql_id": SID, "query": INSERT},
    {"sessionid": "139708497368832", "pid": "139708497368832", "usename": "shop_user", "application_name": "shop-app",
     "state": "active", "xlog_quantity": "823", "unique_sql_id": "1", "query": "DELETE FROM acct.t_credit_limit WHERE acct_no = $1"},
]
WRITERS = [{"sessionid": PID, "pid": PID, "usename": "etl_user", "application_name": "etl-app", "query_age_s": "9.2",
            "unique_sql_id": SID, "query": INSERT}]
BUSY = [{"pid": str(9000 + i), "sessionid": str(9000 + i), "client_connection": "1", "datname": "coredb",
         "usename": "shop_user", "app_name": "shop-app", "client_ip": "10.8.1.7", "state": "active",
         "wait_status": "none", "wait_event": "none", "lockmode": "", "block_sessionid": "0", "xact_sec": "0",
         "query_sec": "0", "unique_sql_id": "77", "query_sample": "UPDATE trade.t_cart SET status = $1 WHERE order_id = $2"}
        for i in range(5)]


class Runner:
    """按脚本名返回结果;给的是若干次结果的列表(list of list)时按调用次序依次返回,用完重复最后一次。"""

    def __init__(self, rows):
        self.rows, self.calls = dict(rows), []

    def run(self, name, _values=None):
        self.calls.append(name)
        value = self.rows.get(name, [])
        if value and isinstance(value[0], list):
            return value[min(self.calls.count(name) - 1, len(value) - 1)]
        return value


@pytest.fixture(autouse=True)
def _no_wait(monkeypatch):
    monkeypatch.setattr(replication, "_sleep", lambda _s: None)
    # 卡在备机回放时会现查备节点别名:单测里没有本次会话,不读会话目录、不连库
    monkeypatch.setattr(standby_probe, "_current_conn", lambda: None)


def _profile(role):
    return EnvProfile(version_layer=VersionLayer(role=role))


def _triage(tmp_path, rows, *, role="unknown", query=QUESTION):
    runner = Runner(rows)
    result = pack.collect_triage(runner, query_text=query, env_profile=_profile(role), kb_dir=tmp_path / "missing",
                                 detail_dir=tmp_path)
    return runner, result


def _template(out):
    return json.loads(out.rstrip("\n").split("\n")[-2])


def _primary_rows(**over):
    return {"emergency.snapshot_capture": BUSY, replication.PRIMARY_SCRIPT: REPLICATION_ROWS,
            replication.POSITION_SCRIPT: POSITIONS, replication.XLOG_SESSION_SCRIPT: XLOG_ROWS,
            replication.WRITE_SESSION_SCRIPT: WRITERS, **over}


# ---------------------------------------------------------------- 备库

def test_standby_with_replay_lag_is_not_db_normal_and_points_to_the_primary(tmp_path):
    # 隔几秒再取一次:回放推进了(在持续回放、只是追不上),才是「回主库首诊查写入大户」
    later = {**STANDBY_ROW, "replay_lsn": _lsn(BASE + 300 * MB), "replay_gap_bytes": str(1900 * MB)}
    runner, result = _triage(tmp_path, {replication.STANDBY_SCRIPT: [[STANDBY_ROW], [later]]}, role="standby")
    assert replication.STANDBY_SCRIPT in runner.calls and replication.PRIMARY_SCRIPT not in runner.calls
    assert runner.calls.count(replication.STANDBY_SCRIPT) == 2
    item = next(ev for ev in result.evidence if ev.source == replication.STANDBY_SOURCE)
    assert item.value == 2200 * MB and "未回放 2.1G" in item.summary and "最后回放的事务距今 84 秒" in item.summary
    assert "主库已落盘 − 本机已接收 545.0K" in item.summary
    assert result.stop_decision.code not in ("STOP_DB_NORMAL", "STOP_EVIDENCE_INSUFFICIENT")
    (cause,) = result.candidate_causes
    assert (cause["candidate_id"], cause["title"], cause["missing"]) == (
        item.id, replication.STANDBY_TITLE, replication.STANDBY_MISSING)
    assert action_candidates(result) == []                      # 写入大户在主库上,备库这边没有可选处置
    out = summary.render_triage_stdout(result, "/tmp/ledger.json", session_handle="h")
    assert len(out.encode("utf-8")) <= summary.MAX_SUMMARY_BYTES
    assert replication.NEXT_STEP in out and "未回放 2.1G" in out
    sample = _template(out)
    assert sample == {"status": "potential", "actions": [],
                      "root_causes": [{"candidate_id": item.id, "missing": replication.STANDBY_MISSING}]}
    ledger = from_triage_pack(result, query_text=QUESTION)
    assert prepare_submission(ledger, sample).result.ok


def test_standby_inside_the_threshold_stays_as_before(tmp_path):
    row = {**STANDBY_ROW, "replay_gap_bytes": str(200 * 1024)}
    runner, result = _triage(tmp_path, {replication.STANDBY_SCRIPT: [row]}, role="standby")
    assert replication.STANDBY_SCRIPT in runner.calls
    assert not any(ev.source in replication.SOURCES for ev in result.evidence)
    assert result.stop_decision.code == "STOP_DB_NORMAL" and not result.candidate_causes


def test_standby_lag_is_only_a_fact_when_another_resource_is_asked(tmp_path):
    _, result = _triage(tmp_path, {replication.STANDBY_SCRIPT: [STANDBY_ROW]}, role="standby",
                        query="备机上的 CPU 一直很高，帮我看看")
    assert any(ev.source == replication.STANDBY_SOURCE for ev in result.evidence)
    assert not result.candidate_causes


def test_primary_running_the_standby_script_gets_no_standby_evidence(tmp_path):
    row = {"is_standby": "0", "receive_lsn": None, "replay_lsn": None, "replay_gap_bytes": None}
    runner, result = _triage(tmp_path, _primary_rows(**{replication.STANDBY_SCRIPT: [row]}))
    assert replication.STANDBY_SCRIPT in runner.calls                      # 角色不明时两头都查
    assert not any(ev.source == replication.STANDBY_SOURCE for ev in result.evidence)


# ---------------------------------------------------------------- 主库

def test_primary_names_the_writer_and_gives_a_manual_throttle_action(tmp_path):
    runner, result = _triage(tmp_path, _primary_rows(), role="primary")
    assert replication.STANDBY_SCRIPT not in runner.calls and runner.calls.count(replication.POSITION_SCRIPT) == 2
    by_source = {ev.source: ev for ev in result.evidence}
    lag, rate, writer = (by_source[s] for s in (replication.LAG_SOURCE, replication.RATE_SOURCE, replication.WRITER_SOURCE))
    assert lag.summary.startswith("备库 dn_7103（Streaming/Async）共落后 2.0G")
    assert "落后主要在备机回放段（日志已到备库、还没回放）" in lag.summary and "dn_7102（Streaming/Sync）共落后 493.0K，在阈值 64.0M 内" in lag.summary
    assert rate.value == 31.62 and "日志每秒生成 31.62 MB" in rate.summary
    assert writer.objects[:4] == (PID, SID, "etl-app", "etl_user") and "hist.t_ledger_old" in writer.objects
    assert "221.0M" in writer.summary and "已执行 9 秒" in writer.summary and INSERT in writer.summary
    (cause,) = result.candidate_causes
    assert (cause["candidate_id"], cause["title"], cause["primary_object"]) == (
        writer.id, replication.WRITER_TITLE, "pid=" + PID)
    assert set(cause["evidence_ids"]) == {writer.id, rate.id, lag.id} and "missing" not in cause
    (choice,) = action_candidates(result)
    action = ActionItem.from_dict(choice["action"])
    assert choice["candidate_id"] == "A-%s-APP" % writer.id
    assert (action.priority, action.kind, action.executor, action.approval, action.target) == (
        "P0", "应用侧处理", "应用侧", "需要且待审批", "pid=" + PID)
    assert "etl-app 的作业负责人" in action.text and "当前批提交后暂停" in action.text and action.manual
    assert list(action_policy.field_errors(action)) == []


def test_primary_template_is_confirmed_and_passes_the_gate(tmp_path):
    _, result = _triage(tmp_path, _primary_rows(), role="primary")
    out = summary.render_triage_stdout(result, "/tmp/ledger.json", session_handle="h")
    assert len(out.encode("utf-8")) <= summary.MAX_SUMMARY_BYTES
    for part in ("31.62 MB", "dn_7103", PID, "etl-app"):
        assert part in out, part
    sample = _template(out)
    assert sample["status"] == "confirmed" and sample["actions"]
    ledger = from_triage_pack(result, query_text=QUESTION)
    checked = prepare_submission(ledger, sample)
    assert checked.result.ok, checked.result.violations


def test_primary_without_lagging_standby_does_not_sample_the_log(tmp_path):
    rows = [{**REPLICATION_ROWS[1], "lag_bytes": str(3 * MB), "replay_lag_bytes": str(3 * MB)}]
    runner, result = _triage(tmp_path, _primary_rows(**{replication.PRIMARY_SCRIPT: rows}), role="primary")
    assert replication.POSITION_SCRIPT not in runner.calls
    lag = next(ev for ev in result.evidence if ev.source == replication.LAG_SOURCE)
    assert "在阈值 64.0M 内" in lag.summary and not result.candidate_causes


def test_no_writer_far_ahead_means_no_candidate(tmp_path):
    close = [XLOG_ROWS[0], {**XLOG_ROWS[1], "xlog_quantity": str(40 * MB)}]
    _, result = _triage(tmp_path, _primary_rows(**{replication.XLOG_SESSION_SCRIPT: close}), role="primary")
    assert any(ev.source == replication.RATE_SOURCE for ev in result.evidence)
    assert not any(ev.source == replication.WRITER_SOURCE for ev in result.evidence) and not result.candidate_causes


def test_not_enough_time_left_skips_the_log_sampling():
    runner = Runner(_primary_rows())
    skipped = []
    found = replication.observe(runner, {replication.PRIMARY_SCRIPT: pack.safe_run(runner, replication.PRIMARY_SCRIPT)},
                                deadline=0.4, skipped=skipped, clock=lambda: 0.0)
    # 速度没测、写入大户也没来得及查:落后主要在回放段时照样记「卡在备机回放」,写明两样都没查
    assert [f["source"] for f in found] == [replication.LAG_SOURCE, replication.STUCK_SOURCE]
    assert replication.WRITER_UNCHECKED in found[1]["summary"]
    assert replication.POSITION_SCRIPT not in runner.calls and "日志生成速度没测" in skipped[0]


@pytest.mark.parametrize("query", ["主库 CPU 很高，帮我看看", "昨天 08:15 到 08:45 备库延迟很大，能定位吗"])
def test_other_questions_and_past_windows_do_not_query_replication(tmp_path, query):
    runner, _ = _triage(tmp_path, _primary_rows(), role="primary", query=query)
    assert replication.PRIMARY_SCRIPT not in runner.calls and replication.STANDBY_SCRIPT not in runner.calls


def test_disconnected_standby_says_so():
    row = {**STANDBY_ROW, "receiver_count": "0"}
    (fields,) = replication.standby_evidence([row])
    assert "没有接收线程（与主库断开）" in fields["summary"]
    assert "DCF 模式" in replication.standby_evidence([{**row, "enable_dcf": "on"}])[0]["summary"]
