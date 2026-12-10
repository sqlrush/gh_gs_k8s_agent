"""阻塞链根会话是自动清理时的首诊 r2 增补(VAC-4 评测试跑)。

机制:
  · 止血写明由 DBA 取消还没拿到锁的 DDL(还没改动任何数据,取消没有副作用)、或由发起方撤回,清理结束前暂缓批量和报表;
  · 复查要点按锁链记录的等待会话数写:只有被挡操作自己在等时,不写「排在它后面的业务请求不再被挡」;
  · 活跃会话等待分布里有 wait io 时挂进该候选的证据组(不落进正文禁提),没有 IO 等待时不挂;证据门照样通过。
表名、会话号、应用名都是虚构的,不连库。
"""
import json
from types import SimpleNamespace

from common.evidence import action_policy
from common.evidence.ledger import from_triage_pack
from common.evidence.schema import ActionItem
from common.evidence.submission import prepare_submission
from common.triage import pack, session_mix, summary, vacuum_root
from test_triage_autovac_root_units import QUESTION, Runner, _choices, _lock, _rows


def _io_rows():
    rows = _rows()
    busy = [dict(sessionid=str(20 + i), pid=str(20 + i), state="active", block_sessionid="0", client_connection="1",
                 app_name="app-io", query_sample="SELECT * FROM s.u", query_sec="3.0", wait_status="wait io")
            for i in range(6)]
    return dict(rows, **{"emergency.snapshot_capture": [*rows["emergency.snapshot_capture"], *busy]})


def _triage(tmp_path, rows):
    return pack.collect_triage(Runner(rows), query_text=QUESTION, kb_dir=tmp_path / "none", detail_dir=tmp_path)


def _wait_mix(result):
    return next((e for e in result.evidence if e.source == session_mix.WAIT_SOURCE), None)


def test_io_wait_mix_joins_the_cleanup_cause_and_passes_the_gate(tmp_path):
    result = _triage(tmp_path, _io_rows())
    mix = _wait_mix(result)
    assert mix is not None and "wait io 6 个" in mix.summary
    cause, = result.candidate_causes
    assert mix.id in cause["evidence_ids"]
    ledger = from_triage_pack(result, query_text=QUESTION)
    out = summary.render_triage_stdout(result, "/tmp/ledger.json")
    sample = json.loads(out.rstrip("\n").split("\n")[-2])
    checked = prepare_submission(ledger, sample)
    assert checked.result.ok, checked.result.violations


def test_no_io_wait_means_the_wait_mix_is_not_attached(tmp_path):
    result = _triage(tmp_path, _rows())
    mix = _wait_mix(result)
    cause, = result.candidate_causes
    assert mix is None or mix.id not in cause["evidence_ids"]


def test_hold_names_dba_cancelling_the_waiting_ddl_and_deferring_batch_jobs(tmp_path):
    result = _triage(tmp_path, _rows())
    _, choices = _choices(result)
    hold = ActionItem.from_dict(choices[0]["action"])
    assert "由 DBA 取消" in hold.text and "还没改动任何数据，取消没有副作用" in hold.text
    assert "发起方撤回" in hold.text and "暂缓批量和报表" in hold.text and hold.manual
    assert list(action_policy.field_errors(hold)) == []
    assert hold.verify == vacuum_root.HOLD_VERIFY_ALONE                 # 锁链里只有被挡的 DDL 自己在等
    assert "业务请求不再被挡" not in hold.verify and "顺延" in hold.risk_reason


def test_verify_follows_whether_anyone_queues_behind_the_blocked_operation():
    item = lambda v: SimpleNamespace(value=v)
    assert vacuum_root.hold_verify(item(1)) == vacuum_root.HOLD_VERIFY_ALONE
    assert vacuum_root.hold_verify(item(4)) == vacuum_root.HOLD_VERIFY
    assert "业务请求不再被挡" in vacuum_root.HOLD_VERIFY
    assert vacuum_root.hold_verify(item(None)) == vacuum_root.HOLD_VERIFY   # 取不到数:按有人排队写


def test_lock_record_value_is_the_waiter_count(tmp_path):
    result = _triage(tmp_path, _rows())
    assert float(_lock(result).value) == 1.0


def test_hold_names_the_app_of_the_directly_blocked_operation_and_passes_the_gate(tmp_path):
    result = _triage(tmp_path, _rows())
    _, choices = _choices(result)
    hold = ActionItem.from_dict(choices[0]["action"])
    assert "还没拿到锁的 DDL 或手工维护（会话 8，发起方应用 app-a），由 DBA 取消" in hold.text
    assert list(action_policy.field_errors(hold)) == []
    plain = hold.text.replace("，发起方应用 app-a", "")
    assert action_policy.text_operations(hold.text) == action_policy.text_operations(plain)   # 点名不改变操作类别
    out = summary.render_triage_stdout(result, "/tmp/ledger.json")
    checked = prepare_submission(from_triage_pack(result, query_text=QUESTION),
                                 json.loads(out.rstrip("\n").split("\n")[-2]))
    assert checked.result.ok, checked.result.violations


def test_only_direct_waiters_are_named():
    samples = ({"sessionid": "8", "holder_sessionid": "7", "app": "app-a"},     # 直接等根会话
               {"sessionid": "9", "holder_sessionid": "8", "app": "app-b"},     # 排在被挡操作后面
               {"sessionid": "10", "holder_sessionid": "7", "app": "app-a"})
    assert vacuum_root.direct_waiter_apps(SimpleNamespace(waiter_statements=samples)) == ["app-a"]
    assert vacuum_root.direct_waiter_apps(SimpleNamespace()) == []
    assert "发起方应用" not in vacuum_root.hold_text("pid=7", "")
