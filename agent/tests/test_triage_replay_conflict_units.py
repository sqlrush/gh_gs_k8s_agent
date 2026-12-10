"""首诊复制一路的双向模型:主库上卡在备机回放、备库上回放被查询挡住(replication + replay_conflict)。

钉住:
  1. 主库:落后主要在某台备库的回放段、写入大户不成立 → 停止评估 CONTINUE,原因是「登录那台备库用同一句原话再首诊」
     的下一步;证据里带那台备库的登记别名(standby_probe 注入 conn / aliases / make_runner / load,不连真库);
     对不上时如实列出登记的备库别名,现查失败记进降级说明;
  2. 主库:有写入大户、卡在别的段、剩余时间不够时都不现查别名;
  3. 备库:回放停住 + 有开始早于停住、还在运行的查询 + max_standby_streaming_delay=-1 → 冲突候选(对象是 pid / 应用),
     处置是应用侧取消(P0)与 DBA 评估冲突等待(P2),都过 field_errors、不写调参命令,模板过提交校验,不再引回主库;
  4. 备库:回放停住却没有挡路的查询(或冲突等待上限短于已停时长)→「回放停住」潜在根因,不引回主库;
  5. 取不到第二次回放位置时,按最后回放的事务距今多久判;没有会话采样时用首轮的 health.long_xact;
  6. 备库证据摘要写明 max_standby_streaming_delay 的取值。
"""
import functools
import json

import pytest

from common import guc_policy
from common.config import Connection, InstanceAlias
from common.env_profile import standby_probe
from common.env_profile.schema import EnvProfile, VersionLayer
from common.evidence import action_policy
from common.evidence.ledger import from_triage_pack
from common.evidence.schema import ActionItem
from common.evidence.submission import prepare_submission
from common.grmp.errors import QueryError
from common.grmp.safe_call import SafeResult
from common.triage import pack, replay_conflict, replication, summary
from common.triage.candidates import action_candidates

MB = 1 << 20
BASE = (0x2A << 32) + 0x10000000
QUESTION = "备库延迟越来越大，回放一直追不上，帮我看看原因和处理办法"
BLOCKER = "31415"


def _lsn(pos):
    return "%X/%08X" % (pos >> 32, pos & 0xFFFFFFFF)


def _standby(replay=BASE, gap=900 * MB, delay="1200", streaming="-1", **over):
    return {"is_standby": "1", "receive_lsn": _lsn(replay + gap), "replay_lsn": _lsn(replay),
            "replay_gap_bytes": str(gap), "last_replay_at": "2026-01-01 00:00:00", "replay_delay_s": delay,
            "receiver_count": "1", "primary_flush_lsn": _lsn(replay + gap), "received_lsn": _lsn(replay + gap),
            "max_standby_streaming_delay": streaming, "recovery_min_apply_delay": "0", "enable_dcf": "off", **over}


def _session(pid, xact, *, app="report-app", state="active", sql="SELECT region, sum(amount) FROM rpt.sales GROUP BY 1"):
    return {"pid": pid, "sessionid": pid, "client_connection": "1", "datname": "appdb", "usename": "rpt_user",
            "app_name": app, "client_ip": "local", "state": state, "wait_status": "none", "wait_event": "none",
            "lockmode": "", "block_sessionid": "0", "xact_sec": str(xact), "query_sec": str(xact),
            "unique_sql_id": "0", "query_sample": sql}


SHORT = _session("27182", 2, app="web-app", sql="SELECT 1")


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
    monkeypatch.setattr(standby_probe, "_current_conn", lambda: None)   # 没注入时不读会话目录、不连库


def _triage(tmp_path, rows, *, role, query=QUESTION):
    runner = Runner(rows)
    result = pack.collect_triage(runner, query_text=query, env_profile=EnvProfile(version_layer=VersionLayer(role=role)),
                                 kb_dir=tmp_path / "missing", detail_dir=tmp_path)
    return runner, result


def _render(result):
    out = summary.render_triage_stdout(result, "/tmp/ledger.json", session_handle="h")
    return out, json.loads(out.rstrip("\n").split("\n")[-2])


def _one(result, source):
    return next(ev for ev in result.evidence if ev.source == source)


# ---------------------------------------------------------------- 备库:回放被查询挡住

def test_stalled_replay_with_an_older_query_and_no_wait_limit_is_a_conflict_candidate(tmp_path):
    rows = {replication.STANDBY_SCRIPT: [[_standby()], [_standby()]],
            "emergency.snapshot_capture": [SHORT, _session(BLOCKER, 1500)]}
    runner, result = _triage(tmp_path, rows, role="standby")
    assert runner.calls.count(replication.STANDBY_SCRIPT) == 2
    standby, conflict = _one(result, replication.STANDBY_SOURCE), _one(result, replication.CONFLICT_SOURCE)
    assert standby.metric == replication.STALL_METRIC and "回放位置：没动" in standby.summary
    assert "max_standby_streaming_delay=-1（与回放冲突的查询会让回放一直等）" in standby.summary
    assert conflict.objects == (BLOCKER, "report-app", "rpt_user") and conflict.value == 900 * MB
    for part in ("会话 pid=%s（应用 report-app" % BLOCKER, "事务已持续 1500 秒", "开始早于回放停住",
                 "最后回放的事务距今 1200 秒", "未回放 900.0M", "rpt.sales"):
        assert part in conflict.summary, part
    (cause,) = result.candidate_causes
    assert (cause["candidate_id"], cause["title"], cause["primary_object"]) == (
        conflict.id, replay_conflict.TITLE, "pid=" + BLOCKER)
    assert cause["evidence_ids"] == [conflict.id] and "missing" not in cause


def test_conflict_actions_pass_the_field_rules_and_name_no_command(tmp_path):
    rows = {replication.STANDBY_SCRIPT: [[_standby()], [_standby()]], "emergency.snapshot_capture": [_session(BLOCKER, 1500)]}
    _, result = _triage(tmp_path, rows, role="standby")
    conflict = _one(result, replication.CONFLICT_SOURCE)
    choices = {c["candidate_id"]: ActionItem.from_dict(c["action"]) for c in action_candidates(result)}
    assert set(choices) == {"A-%s-APP" % conflict.id, "A-%s-CHECK" % conflict.id}
    cancel, review = choices["A-%s-APP" % conflict.id], choices["A-%s-CHECK" % conflict.id]
    assert (cancel.priority, cancel.kind, cancel.executor, cancel.approval, cancel.target) == (
        "P0", "应用侧处理", "应用侧", "需要且待审批", "pid=" + BLOCKER)
    assert "应用 report-app 的负责人（查询方）" in cancel.text and "取消" in cancel.text and cancel.manual
    assert (review.priority, review.kind, review.executor) == ("P2", "复查观察", "DBA")
    assert "max_standby_streaming_delay" in review.text and "hot_standby_feedback" in review.text
    assert "主库清理被推迟" in review.text
    for act in (cancel, review):
        assert list(action_policy.field_errors(act)) == []
        prose = " ".join((act.text, act.verify, act.risk_reason, act.why))
        assert "ALTER SYSTEM" not in prose.upper() and "gs_guc" not in prose and not guc_policy.recommendations(prose)


def test_conflict_summary_does_not_send_back_to_the_primary_and_template_passes(tmp_path):
    rows = {replication.STANDBY_SCRIPT: [[_standby()], [_standby()]], "emergency.snapshot_capture": [_session(BLOCKER, 1500)]}
    _, result = _triage(tmp_path, rows, role="standby")
    out, sample = _render(result)
    assert replication.NEXT_STEP not in out and replay_conflict.TITLE in out and "pid=" + BLOCKER in out
    assert sample["status"] == "confirmed" and sample["actions"]
    checked = prepare_submission(from_triage_pack(result, query_text=QUESTION), sample)
    assert checked.result.ok, checked.result.violations


def test_progressing_replay_still_points_to_the_primary(tmp_path):
    later = _standby(replay=BASE + 200 * MB, gap=700 * MB)
    rows = {replication.STANDBY_SCRIPT: [[_standby()], [later]], "emergency.snapshot_capture": [_session(BLOCKER, 1500)]}
    _, result = _triage(tmp_path, rows, role="standby")
    standby = _one(result, replication.STANDBY_SOURCE)
    assert standby.metric == replication.STANDBY_METRIC and "推进了 200.0M（在持续回放）" in standby.summary
    assert not any(ev.source == replication.CONFLICT_SOURCE for ev in result.evidence)
    (cause,) = result.candidate_causes
    assert cause["title"] == replication.STANDBY_TITLE
    assert replication.NEXT_STEP in _render(result)[0]


@pytest.mark.parametrize("sessions, streaming", [
    ([SHORT], "-1"),                               # 没有开始早于停住的查询
    ([_session(BLOCKER, 1500)], "3000"),           # 冲突等待只有 3 秒,挡不了 1200 秒
    ([_session(BLOCKER, 600)], "-1"),              # 查询开始晚于回放停住
])
def test_stalled_replay_without_a_blocker_is_not_sent_back_to_the_primary(tmp_path, sessions, streaming):
    row = _standby(streaming=streaming)
    _, result = _triage(tmp_path, {replication.STANDBY_SCRIPT: [[row], [row]], "emergency.snapshot_capture": sessions},
                        role="standby")
    assert not any(ev.source == replication.CONFLICT_SOURCE for ev in result.evidence)
    (cause,) = result.candidate_causes
    assert (cause["title"], cause["primary_object"], cause["missing"]) == (
        replay_conflict.STALL_TITLE, replay_conflict.STALL_OBJECT, replay_conflict.STALL_MISSING)
    out, sample = _render(result)
    assert replication.NEXT_STEP not in out and sample["status"] == "potential"
    checked = prepare_submission(from_triage_pack(result, query_text=QUESTION), sample)
    assert checked.result.ok, checked.result.violations


def test_without_a_second_sample_the_last_replay_age_decides():
    row = _standby()
    raw = {replication.STANDBY_SCRIPT: SafeResult(script=replication.STANDBY_SCRIPT, ok=True, rows=(row,))}
    skipped = []
    found = replication.observe(Runner({}), raw, deadline=2.0, skipped=skipped, clock=lambda: 0.0,
                                sessions=[_session(BLOCKER, 1500)])
    assert [f["source"] for f in found] == [replication.STANDBY_SOURCE, replication.CONFLICT_SOURCE]
    assert "最后回放的事务距今多久" in skipped[0] and found[1]["summary"].startswith("备库回放停在")
    young = {**row, "replay_delay_s": "20"}
    raw = {replication.STANDBY_SCRIPT: SafeResult(script=replication.STANDBY_SCRIPT, ok=True, rows=(young,))}
    found = replication.observe(Runner({}), raw, deadline=2.0, skipped=[], clock=lambda: 0.0,
                                sessions=[_session(BLOCKER, 1500)])
    assert [f["metric"] for f in found] == [replication.STANDBY_METRIC]      # 判不出停住:照原来的路


def test_long_xact_is_used_when_there_is_no_session_sample():
    row = _standby()
    long_xact = ({"pid": BLOCKER, "usename": "rpt_user", "state": "idle in transaction", "waiting": "f",
                  "xact_age_s": "1500.4", "state_age_s": "1400", "query": "SELECT 1"},)
    raw = {replication.STANDBY_SCRIPT: SafeResult(script=replication.STANDBY_SCRIPT, ok=True, rows=(row,)),
           replication.LONG_XACT_SCRIPT: SafeResult(script=replication.LONG_XACT_SCRIPT, ok=True, rows=long_xact)}
    found = replication.observe(Runner({replication.STANDBY_SCRIPT: [row]}), raw, deadline=100.0, skipped=[],
                                clock=lambda: 0.0)
    conflict = next(f for f in found if f["source"] == replication.CONFLICT_SOURCE)
    assert conflict["objects"] == (BLOCKER, "rpt_user") and "idle in transaction" in conflict["summary"]


def test_standby_summary_names_the_streaming_delay():
    (fields,) = replication.standby_evidence([_standby(streaming="30000")])
    assert "max_standby_streaming_delay=30000 毫秒（与回放冲突的查询最多让回放等这么久）" in fields["summary"]


# ---------------------------------------------------------------- 主库:卡在备机回放、写入大户不成立

SELF_IP = "192.0.2.1"
ALIASES = (InstanceAlias("main-db", SELF_IP, "appdb", "主实例"),
           InstanceAlias("replica-a", "192.0.2.2", "appdb", "同城备"),
           InstanceAlias("replica-b", "192.0.2.3", "appdb", "异地备"))
REPLICAS = [
    {"application_name": "node_a", "client_addr": "198.51.100.8/32", "state": "Streaming", "sync_state": "Sync",
     "lag_bytes": str(300 * 1024), "send_lag_bytes": "0", "write_lag_bytes": str(100 * 1024), "flush_lag_bytes": "0",
     "replay_lag_bytes": str(200 * 1024)},
    {"application_name": "node_b", "client_addr": "198.51.100.9/32", "state": "Streaming", "sync_state": "Async",
     "lag_bytes": str(1500 * MB), "send_lag_bytes": str(64 * 1024), "write_lag_bytes": str(128 * 1024),
     "flush_lag_bytes": "0", "replay_lag_bytes": str(1499 * MB)},
]
POSITIONS = [[{"lsn": _lsn(BASE), "at": "2026-01-01 00:00:00.000000"}],
             [{"lsn": _lsn(BASE + 6 * MB), "at": "2026-01-01 00:00:03.000000"}]]
EVEN = [{"pid": str(5000 + i), "usename": "app_user", "application_name": "web-app", "state": "active",
         "xlog_quantity": str(2 * MB), "unique_sql_id": "9", "query": "UPDATE app.t_cart SET qty = $1"} for i in range(3)]
BUSY = [{**_session(str(6000 + i), 1, app="web-app", sql="UPDATE app.t_cart SET qty = $1")} for i in range(5)]


def _conn():
    return Connection(name="main", type="gaussdb", host="mw", port=8, database="appdb", user="grmp", driver="grmp",
                      data_ip=SELF_IP, route_db="appdb", app="api")


def _probe(names, log=None, fail=()):
    """注入给 standby_alias_for 的参数:别名表、造 runner、档案读取(都不连库)。names 是 IP → 节点名。"""
    class _Runner:
        def __init__(self, ip):
            self.ip = ip

        def run(self, script, values=None):
            if log is not None:
                log.append((self.ip, script))
            if self.ip in fail:
                raise QueryError("ERROR: connection refused")
            return [{"pgxc_node_name": names.get(self.ip, "")}]
    return {"conn": _conn(), "aliases": ALIASES, "make_runner": lambda c: _Runner(c.data_ip), "load": lambda key: None}


def _primary_rows(**over):
    return {"emergency.snapshot_capture": BUSY, replication.PRIMARY_SCRIPT: REPLICAS,
            replication.POSITION_SCRIPT: POSITIONS, replication.XLOG_SESSION_SCRIPT: EVEN,
            replication.WRITE_SESSION_SCRIPT: [], **over}


def _observe(rows, probe, *, clock=lambda: 0.0, deadline=100.0):
    runner = Runner(rows)
    raw = {replication.PRIMARY_SCRIPT: SafeResult(script=replication.PRIMARY_SCRIPT, ok=True,
                                                  rows=tuple(rows[replication.PRIMARY_SCRIPT]))}
    skipped = []
    return replication.observe(runner, raw, deadline=deadline, skipped=skipped, clock=clock, probe=probe), skipped


def test_stuck_on_standby_replay_continues_with_a_login_step(tmp_path, monkeypatch):
    probe = _probe({"192.0.2.2": "node_a", "192.0.2.3": "node_b"})
    monkeypatch.setattr(pack.trepl, "observe", functools.partial(replication.observe, probe=probe))
    _, result = _triage(tmp_path, _primary_rows(), role="primary")
    stuck = _one(result, replication.STUCK_SOURCE)
    assert stuck.objects == ("node_b",) and stuck.value == 1499 * MB
    for part in ("备库 node_b 的落后主要在备机回放段", "日志每秒生成 2.00 MB", "写入大户候选不成立",
                 "`--alias replica-b`", "在那台备库上用同一句原话再首诊一次"):
        assert part in stuck.summary, part
    assert "192.0.2." not in stuck.summary and "198.51.100." not in stuck.summary
    stop = result.stop_decision
    assert (stop.should_stop, stop.code) == (False, "") and stop.reason == replication.stuck_next_step(stuck)
    assert stop.reason.startswith("下一步：卡在备机回放：登录那台备库，用同一句原话再首诊一次（查本机回放是否停住、"
                                  "与回放冲突的查询、max_standby_streaming_delay）")
    assert not result.candidate_causes
    out, _ = _render(result)
    assert "停止评估：CONTINUE — 下一步：卡在备机回放" in out and "--alias replica-b" in out
    assert summary.RECORD_HINT not in out


def test_unmatched_standby_lists_registered_aliases_and_reports_probe_failures():
    found, skipped = _observe(_primary_rows(), _probe({"192.0.2.2": "node_x"}, fail=("192.0.2.3",)))
    stuck = next(f for f in found if f["source"] == replication.STUCK_SOURCE)
    assert "复制视图里的备节点 node_b 未能对应，登记的备库别名有：replica-a（同城备）" in stuck["summary"]
    assert any(s.startswith("wdr.node_name:replica-b:") for s in skipped)


@pytest.mark.parametrize("over", [
    {replication.XLOG_SESSION_SCRIPT: [{**EVEN[0], "xlog_quantity": str(400 * MB)}, *EVEN[1:]],
     replication.WRITE_SESSION_SCRIPT: [{"pid": EVEN[0]["pid"], "query_age_s": "8", "query": EVEN[0]["query"]}]},
    {replication.PRIMARY_SCRIPT: [{**REPLICAS[1], "write_lag_bytes": str(1400 * MB), "replay_lag_bytes": str(99 * MB)}]},
])
def test_writer_found_or_other_segment_means_no_alias_lookup(monkeypatch, over):
    def refuse(*_a, **_k):
        raise AssertionError("不该现查别名")
    monkeypatch.setattr(standby_probe, "standby_alias_for", refuse)
    found, _ = _observe(_primary_rows(**over), {})
    assert not any(f["source"] == replication.STUCK_SOURCE for f in found)


def test_no_time_left_keeps_the_fact_but_skips_the_lookup(monkeypatch):
    monkeypatch.setattr(standby_probe, "standby_alias_for", lambda *a, **k: pytest.fail("不该现查别名"))
    ticks = iter([0.0, 9.8])
    found, _ = _observe(_primary_rows(), {}, clock=lambda: next(ticks, 9.8), deadline=10.0)
    stuck = next(f for f in found if f["source"] == replication.STUCK_SOURCE)
    assert "--alias" not in stuck["summary"] and stuck["objects"] == ("node_b",)
