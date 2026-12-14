"""实例动态内存冲高时,此刻仍在执行的长语句按所在会话占的内存认,不按「几次采样在等读盘」认(v1.7.0)。

内存冲高的现场:报表会话的一条即席对账查询(大哈希连接)占着十几 GB,等待构成 CPU 约五成、读盘约三成、写临时文件约一成半;
同时有一条批量语句跑了八分多钟,等待构成也是一半一半,只占几十 MB。按「三次采样里两次在等读盘」认,同一现场连跑几次:
多数有报表那条的候选,有时多出批量那条,有时一条都没有。钉住:
  1. 阈值不新造:冲高 = 动态内存使用率到 gaussdb-memanalyze 的告警档;大户 = 会话此刻已用到 MEM_SESSION_HOG 门槛;
  2. 冲高时只按会话内存认:占内存的报表语句给候选「长时间执行的语句占着大量动态内存」,批量语句不给;
     不再跟采等待;另记一条动态内存使用率作上下文;
  3. 判定只看读数,和各次采样的等待构成无关:换任何等待序列结果都一样;
  4. 处置:确认可中断后由应用侧取消,优先级同 running_sql 的长语句止血(P0,只改认法不改处置);过证据门;
  5. 内存不高或读不到实例内存:照旧按读盘认(running_sql 行为不变);问内存的 runtime 问题本来就不跟采,也不多调。
"""
import importlib.util
import itertools
import json
import pathlib
import sys
import types

import pytest

from common.evidence.ledger import from_triage_pack
from common.evidence.submission import prepare_submission
from common.triage import pack, running_mem, running_sql, summary
from common.triage.candidates import action_candidates

AGENT = pathlib.Path(__file__).resolve().parents[1]
MEM_THRESHOLDS = AGENT / "skills/gaussdb-memanalyze/scripts/thresholds.py"
R_PID, R_SID, R_SQL = "140231864313600", "140231864313600", "2846113907"
B_PID, B_SQL = "140229417969408", "3390127745"
R_QUERY = ("SELECT f.transfer_id, f.to_acct, f.amount, t.txn_amt FROM acct.t_acct_txn t JOIN trade.t_transfer f "
           "ON t.acct_no = f.to_acct WHERE t.txn_date >= $1")
B_QUERY = "INSERT INTO rpt.t_branch_daily SELECT branch_no, count(*), sum(amt) FROM trade.t_transfer GROUP BY 1"
IO_Q = "数据库此刻很慢，应用响应都变慢了，谁在读写？"


def _sess(pid, sql, query, secs, app, user, wait):
    status, event = {"cpu": ("none", "none"), "read": ("wait io", "DataFileRead"),
                     "temp": ("wait io", "BufFileWrite")}[wait]
    return {"pid": pid, "sessionid": pid, "client_connection": "1", "datname": "coredb", "usename": user,
            "app_name": app, "client_ip": "10.18.6.41", "state": "active", "wait_status": status, "wait_event": event,
            "lockmode": "", "block_sessionid": "0", "xact_sec": str(secs), "query_sec": str(secs),
            "unique_sql_id": sql, "query_sample": query[:160]}


def _snapshot(r_wait, b_wait, step=0):
    return [_sess(R_PID, R_SQL, R_QUERY, 1198 + step, "report-svc", "rpt_user", r_wait),
            _sess(B_PID, B_SQL, B_QUERY, 511 + step, "batch-svc", "batch_user", b_wait)]


def _instance(used, limit=31970.0):
    return [{"memorytype": "max_dynamic_memory", "memorymbytes": str(limit)},
            {"memorytype": "dynamic_used_memory", "memorymbytes": str(used)},
            {"memorytype": "dynamic_peak_memory", "memorymbytes": str(used)}]


SESSION_MEM = [{"sessid": "1797037958.%s" % R_SID, "init_mem": "5", "used_mem": "14981", "peak_mem": "14981"},
               {"sessid": "1797037958.%s" % B_PID, "init_mem": "5", "used_mem": "70", "peak_mem": "70"},
               {"sessid": "1797037958.99", "init_mem": "1", "used_mem": "-80", "peak_mem": "3"}]


class Runner:
    def __init__(self, waits, used=29860.0, session_rows=SESSION_MEM, fail=()):
        self.waits, self.used, self.session_rows, self.fail = iter(waits), used, session_rows, set(fail)
        self.calls, self.step = [], 0

    def run(self, name, values=None):
        self.calls.append(name)
        if name in self.fail:
            from common import access
            raise access.QueryError("脚本 %s 不可用" % name)
        if name == "emergency.snapshot_capture":
            r_wait, b_wait = next(self.waits, ("cpu", "cpu"))
            self.step += 1
            return _snapshot(r_wait, b_wait, self.step)
        if name == running_mem.INSTANCE_SCRIPT:
            return _instance(self.used)
        if name == running_mem.SESSION_SCRIPT:
            return list(self.session_rows)
        return []


@pytest.fixture(autouse=True)
def _no_wait(monkeypatch):
    monkeypatch.setattr(running_sql, "SAMPLE_INTERVAL_S", 0.0)


def _load(path, name):
    spec = importlib.util.spec_from_file_location(name, path)
    mod = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = mod                     # dataclass 要按模块名找到自己
    spec.loader.exec_module(mod)
    return mod


def test_thresholds_are_the_memanalyze_warn_level_and_session_hog():
    th = _load(MEM_THRESHOLDS, "memanalyze_thresholds_for_triage").Thresholds()
    assert running_mem.HIGH_PCT == th.dyn_warn_pct and running_mem.HOG_MB == th.session_hog_mb


def test_instance_usage_reads_used_and_limit():
    assert running_mem.instance_usage(_instance(29860.0)) == (29860.0, 31970.0)
    assert running_mem.instance_usage([{"memorytype": "dynamic_used_memory", "memorymbytes": "1"}]) is None


def test_no_long_statement_no_memory_lookup():
    runner = Runner([])
    rows = [{**_sess(R_PID, R_SQL, R_QUERY, 30, "report-svc", "rpt_user", "cpu")}]
    assert running_mem.observe(runner, rows, deadline=float("inf")) == (None, [])
    assert runner.calls == []


def test_memory_below_the_warn_level_hands_back_to_the_io_judgement():
    runner = Runner([], used=16000.0)
    assert running_mem.observe(runner, _snapshot("read", "read"), deadline=float("inf")) == (None, [])
    assert runner.calls == [running_mem.INSTANCE_SCRIPT]


def test_unreadable_instance_memory_hands_back_and_says_why():
    facts, notes = running_mem.observe(Runner([], fail={running_mem.INSTANCE_SCRIPT}), _snapshot("read", "read"),
                                       deadline=float("inf"))
    assert facts is None and notes and running_mem.INSTANCE_SCRIPT in notes[0]


def test_high_memory_names_the_memory_hog_and_not_the_batch():
    facts, notes = running_mem.observe(Runner([]), _snapshot("cpu", "read"), deadline=float("inf"))
    assert notes == []
    hog, pressure = facts                                                 # 语句那条在前,上下文在后
    assert pressure["metric"] == running_mem.PRESSURE_METRIC and pressure["value"] == 93.4
    assert "动态内存使用率 93.4%（dynamic_used_memory 29860 MB / max_dynamic_memory 31970 MB），已过告警档 80%" in pressure["summary"]
    assert hog["metric"] == running_mem.METRIC and hog["objects"][:2] == (R_PID, R_SQL)
    assert "acct.t_acct_txn" in hog["objects"] and "trade.t_transfer" in hog["objects"]
    assert hog["summary"].startswith("会话 pid=%s（report-svc，rpt_user）的语句 %s 已执行 1198 秒仍未结束" % (R_PID, R_SQL))
    assert "所在会话此刻占用内存 14.6 GB（峰值 14.6 GB，单会话大户门槛 1.0 GB），占动态内存已用 29.2 GB 的 50.2%" in hog["summary"]
    assert "动态内存使用率 93.4% 中有 46.9 个百分点由该会话造成（不算它只有 46.5%）" in hog["summary"]
    assert B_PID not in json.dumps(facts)


def test_unreadable_session_memory_keeps_only_the_pressure_and_says_why():
    facts, notes = running_mem.observe(Runner([], fail={running_mem.SESSION_SCRIPT}), _snapshot("cpu", "read"),
                                       deadline=float("inf"))
    assert [f["metric"] for f in facts] == [running_mem.PRESSURE_METRIC]
    assert notes and running_mem.SESSION_SCRIPT in notes[0]


# ---------------------------------------------------------------- 首诊端到端

ALL_WAITS = list(itertools.product(("cpu", "read", "temp"), repeat=2))


def _triage(tmp_path, waits, used=29860.0, query=IO_Q):
    runner = Runner(waits, used=used)
    result = pack.collect_triage(runner, query_text=query, env_profile=types.SimpleNamespace(param_layer={}),
                                 kb_dir=tmp_path / "missing", detail_dir=tmp_path)
    return runner, result


def _titles(result):
    return [(c["title"], c["primary_object"]) for c in result.candidate_causes]


@pytest.mark.parametrize("seed", range(6))
def test_high_memory_gives_the_same_candidate_whatever_the_waits(tmp_path, seed):
    waits = [ALL_WAITS[(seed * 5 + i) % len(ALL_WAITS)] for i in range(6)]
    runner, result = _triage(tmp_path, waits)
    assert _titles(result) == [(running_mem.CANDIDATE_TITLE, "pid=" + R_PID)]
    assert runner.calls.count("emergency.snapshot_capture") == 1          # 不再为长语句跟采
    assert not any(ev.source == running_sql.SOURCE for ev in result.evidence)


def test_the_memory_candidate_cancels_like_the_io_one_and_passes_the_gate(tmp_path):
    _, result = _triage(tmp_path, [("read", "read")])
    (cause,) = result.candidate_causes
    item = next(ev for ev in result.evidence if ev.id == cause["candidate_id"])
    pressure = next(ev for ev in result.evidence if ev.metric == running_mem.PRESSURE_METRIC)
    assert pressure.id in cause["evidence_ids"]
    fix = next(c for c in action_candidates(result) if c["cause_candidate_id"] == item.id)["action"]
    assert (fix["priority"], fix["executor"], fix["approval"]) == ("P0", "应用侧", "需要且待审批")
    assert fix["text"] == running_mem.cancel_text(item) and fix["verify"] == running_mem.CANCEL_VERIFY
    out = summary.render_triage_stdout(result, "/tmp/ledger.json", session_handle="h")
    sample = json.loads(out.rstrip("\n").split("\n")[-2])
    checked = prepare_submission(from_triage_pack(result, query_text=IO_Q), sample)
    assert checked.result.ok, checked.result.violations


def test_the_cancel_priority_does_not_depend_on_how_full_memory_is(tmp_path):
    for used in (26000.0, 31000.0):                                   # 动态内存 81% 与 97% 都是 P0
        _, result = _triage(tmp_path, [("cpu", "cpu")], used=used)
        (cause,) = result.candidate_causes
        fix = next(c for c in action_candidates(result) if c["cause_candidate_id"] == cause["candidate_id"])["action"]
        assert fix["priority"] == "P0"


def test_normal_memory_keeps_the_io_judgement(tmp_path):
    runner, result = _triage(tmp_path, [("read", "read")] * 6, used=12000.0)
    assert [t for t, _ in _titles(result)] == [running_sql.CANDIDATE_TITLE, running_sql.CANDIDATE_TITLE]
    assert runner.calls.count(running_mem.SESSION_SCRIPT) == 0


def test_a_memory_question_does_not_follow_long_statements_at_all(tmp_path):
    runner, result = _triage(tmp_path, [("read", "read")] * 6, query="主库内存一直在涨，现在 92%，是什么占的？")
    assert running_mem.INSTANCE_SCRIPT not in runner.calls and running_mem.SESSION_SCRIPT not in runner.calls
    assert not any(c["title"] == running_mem.CANDIDATE_TITLE for c in result.candidate_causes)


# ---------------------------------------------------------------- 画像全开:读盘长语句只作证据,不作候选

def _inspect(tmp_path, waits, profile, used=12000.0):
    runner = Runner(waits, used=used)
    return pack.collect_triage(runner, query_text="", env_profile=types.SimpleNamespace(param_layer={}),
                               profile=profile, kb_dir=tmp_path / "missing", detail_dir=tmp_path)


def test_an_all_on_profile_keeps_io_long_statements_as_evidence_only(tmp_path):
    """画像全开(L0/L1)时读写这一路是「宁可多采」顺带开的,没有可解释的现象:等待构成贴着一半的批量语句
    会随采样时有时无,只记证据、不作候选(与 switches.cpu_asked 同一道理)。"""
    from common.inspect import levels
    from common.inspect.profile import build_profile
    result = _inspect(tmp_path, [("read", "read")] * 6, build_profile(levels.L0, "", None, {}))
    assert any(ev.source == running_sql.SOURCE for ev in result.evidence)
    assert running_sql.CANDIDATE_TITLE not in [t for t, _ in _titles(result)]


def test_a_profile_that_names_io_still_gives_the_io_candidate(tmp_path):
    from common.inspect.profile import Profile
    prof = Profile("L2", False, frozenset({"io"}), (), "线索点名磁盘读写")
    result = _inspect(tmp_path, [("read", "read")] * 6, prof)
    assert [t for t, _ in _titles(result)] == [running_sql.CANDIDATE_TITLE, running_sql.CANDIDATE_TITLE]


def test_an_all_on_profile_still_names_the_memory_hog(tmp_path):
    from common.inspect import levels
    from common.inspect.profile import build_profile
    result = _inspect(tmp_path, [("cpu", "read")], build_profile(levels.L0, "", None, {}), used=29860.0)
    assert _titles(result) == [(running_mem.CANDIDATE_TITLE, "pid=" + R_PID)]


def test_the_memory_hog_gets_a_disconnect_fallback_and_a_root_fix(tmp_path):
    """止血:先取消该查询,1 分钟内不退出再由 DBA 断开(人工后备,只作说明,不单列结束会话);根治:内存上限、改写查询、
    放到备库或走审核(改语句,应用侧,待审批)。两条处置都不违反证据门的处置字段规则。"""
    from common.evidence import action_policy
    from common.evidence.schema import ActionItem
    from common.triage import knowledge
    _, result = _triage(tmp_path, [("read", "read")])
    (cause,) = result.candidate_causes
    item = next(ev for ev in result.evidence if ev.id == cause["candidate_id"])
    choices = [c for c in action_candidates(result) if c["cause_candidate_id"] == item.id]
    stop = next(c for c in choices if c["action"]["role"] == "止血")
    back = stop["manual_fallback"]
    assert (back["executor"], back["target"]) == ("DBA", "pid=" + item.objects[0])
    assert knowledge.manual_text(back).startswith("取消该查询后 1 分钟内会话仍不退出时，由 DBA 人工断开该会话")
    fix = next(c for c in choices if c["action"]["role"] == "根治")["action"]
    assert (fix["kind"], fix["executor"], fix["approval"], fix["priority"]) == ("改语句", "应用侧", "需要且待审批", "P1")
    assert all(w in fix["text"] for w in ("内存上限", "改写", "关联条件", "备库", "审核"))
    for act in (stop["action"], fix):
        assert list(action_policy.field_errors(ActionItem.from_dict(act))) == []
