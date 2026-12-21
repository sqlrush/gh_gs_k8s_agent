"""应急止血快报里「停在提交上等同步备」的那一拨(common/emergency.py commit_report,v1.7.2)与共用判据 session_mix.commit_wave。

机制:快报原先只围绕锁链写阻塞源头与止血,另一拨停在 COMMIT 上(等待状态 wait wal sync)、不在阻塞链上的会话只在
「会话采样」里有个计数,最后一句又让直接答复,回答就只写了锁链一个原因。钉住:
  1. 判据与首诊共用 commit_wave:等锁的、后台线程、非活跃的不算;同步提交的常态(几个、一两成)不单列,也不多调用;
  2. 明显的一拨(占活跃前台三成以上)才单列,并且只在这时补取一次 health.replication,时限受快报剩余时间约束;
  3. 复制实测(提交方式等备机确认、复制视图里有同步备、落后超过告警线)都成立才写成原因并给止血,否则写待核实;
  4. 首诊的 commit_evidence 输出逐字不变;备库上不判;阻塞源头之后列出下游受阻会话的应用分布;
  5. diagnose.py emergency 把这一拨接在阻塞源头之后,最后一句随之改写;平时的快报与原来一样。
会话号、应用名、语句都是编的。
"""
import importlib.util
import pathlib
import sys
from dataclasses import dataclass
from types import SimpleNamespace

_ROOT = pathlib.Path(__file__).resolve().parents[1]
sys.path.insert(0, str(_ROOT))

from common import emergency, io_util  # noqa: E402
from common.env_profile import schema  # noqa: E402
from common.triage import session_mix as tmix  # noqa: E402

ROOT = 50
MB = 1 << 20


@dataclass
class _Res:
    rows: tuple = ()
    ok: bool = True


class _Runner:
    def __init__(self, repl=None, fail=False):
        self.repl = repl if repl is not None else []
        self.fail = fail
        self.calls = []

    def run(self, name, params=None, **_kw):
        self.calls.append(name)
        if self.fail:
            raise RuntimeError("连接被拒绝")
        return list(self.repl)


def _row(sid, block=0, status="", app="trade-svc", query="UPDATE acct SET bal = bal - $1 WHERE id = $2",
         sql="7001", state="active", client="1"):
    return {"pid": str(sid + 1), "sessionid": str(sid), "client_connection": client, "state": state,
            "wait_status": status, "block_sessionid": str(block), "app_name": app, "usename": "app",
            "unique_sql_id": sql, "query_sample": query}


def _commits(n, start=3000, apps=("trade-svc", "pay-svc")):
    return [_row(start + i, status="wait wal sync", app=apps[i % len(apps)], query="COMMIT", sql="9009")
            for i in range(n)]


def _cpu(n, start=6000):
    return [_row(start + i, status="none", app="web") for i in range(n)]


def _lock_waiters(n, start=1000):
    return [_row(start + i, block=ROOT, status="acquire lock", app="trade-svc" if i % 6 else "pay-svc")
            for i in range(n)]


ROOT_ROW = _row(ROOT, state="idle in transaction", app="report-job", status="none")
CHAIN = _Res(tuple({"sessionid": str(1000 + i), "block_sessionid": str(ROOT)} for i in range(118)))
NO_CHAIN = _Res(())
LAGGING_SYNC = [{"application_name": "standby1", "client_addr": "10.0.0.12", "state": "Streaming", "sync_state": "Sync",
                 "lag_bytes": str(263 * MB), "send_lag_bytes": "0", "write_lag_bytes": "0", "flush_lag_bytes": "0",
                 "replay_lag_bytes": str(263 * MB)},
                {"application_name": "standby2", "state": "Streaming", "sync_state": "Async", "lag_bytes": "4096"}]


def _profile(sync="on", role="primary"):
    return SimpleNamespace(param_layer={"synchronous_commit": sync} if sync is not None else {},
                           version_layer=SimpleNamespace(role=role))


def _big_wave():
    """等锁 118 个 + 停在提交上 95 个 + 在 CPU 上 33 个:停在提交上的占活跃前台 38.6%。"""
    return _Res(tuple([ROOT_ROW] + _lock_waiters(118) + _commits(95) + _cpu(33)))


# ---------------------------------------------------------------- 1. 共用判据

def test_no_commit_waiters_is_none():
    wave = tmix.commit_wave(_cpu(20))
    assert (wave.level, wave.count, wave.active, wave.share) == (tmix.NONE, 0, 20, 0.0)


def test_steady_state_sync_commits_are_background():
    assert tmix.commit_wave(_commits(7) + _cpu(29)).level == tmix.BACKGROUND        # 7/36:不够 10 个
    assert tmix.commit_wave(_commits(10) + _cpu(85)).level == tmix.BACKGROUND       # 10/95:不到 15%


def test_wave_level_and_strong_share():
    medium = tmix.commit_wave(_commits(12) + _cpu(48))                                 # 12/60 = 20%
    assert medium.level == tmix.WAVE and medium.share == 20.0 and not medium.strong
    strong = tmix.commit_wave(_big_wave().rows)
    assert strong.level == tmix.WAVE and strong.strong
    assert (strong.count, strong.active, strong.share) == (95, 246, 38.6)


def test_lock_waiters_background_threads_and_idle_sessions_are_not_counted():
    rows = (_commits(12) + [dict(r, block_sessionid="77") for r in _commits(30, start=4000)]
            + [dict(r, client_connection="0") for r in _commits(30, start=5000)]
            + [dict(r, state="idle") for r in _commits(30, start=7000)])
    wave = tmix.commit_wave(rows)
    assert wave.count == 12 and wave.active == 42


def test_wave_helpers_describe_the_waiters():
    wave = tmix.commit_wave(_commits(12) + _cpu(10))
    assert wave.statuses() == "wait wal sync"
    assert wave.apps(3) == ("trade-svc", "pay-svc")
    assert wave.apps_text(3) == "trade-svc 6 个、pay-svc 6 个"
    assert wave.top_statement() == ("9009", 12, "COMMIT")


def test_commit_evidence_text_is_unchanged():
    rows = _commits(12) + _cpu(28)
    (item,) = tmix.commit_evidence(rows, "on")
    assert item["summary"] == ("同次会话采样中 12/40 个活跃前台会话（占 30.0%）在等待日志同步到备机确认（等待状态 "
                               "wait wal sync），不在任何阻塞链上：trade-svc 6 个、pay-svc 6 个；其中 12 个的当前语句是 "
                               "9009（COMMIT）；主库提交方式 synchronous_commit = on")
    assert item["objects"] == (tmix.COMMIT_OBJECT, "trade-svc", "pay-svc", "9009")
    assert (item["value"], item["contribution_pct"]) == (12, 30.0)
    assert tmix.commit_evidence(_commits(10) + _cpu(85)) == ()


# ---------------------------------------------------------------- 2. 什么时候单列、什么时候补取

def test_steady_state_adds_nothing_and_makes_no_extra_call():
    for rows in (_cpu(30), _commits(7) + _cpu(29), _commits(12) + _cpu(48)):    # 没有 / 常态 / 不到三成
        runner = _Runner(LAGGING_SYNC)
        rep = emergency.commit_report(runner, _Res(tuple([ROOT_ROW] + _lock_waiters(20) + rows)), CHAIN, _profile(), 9.0)
        assert rep == emergency.CommitReport() and rep.closing == emergency.DEFAULT_CLOSING
        assert runner.calls == []


def test_failed_snapshot_adds_nothing():
    runner = _Runner(LAGGING_SYNC)
    assert emergency.commit_report(runner, _Res(tuple(_commits(95)), ok=False), CHAIN, _profile(), 9.0) == emergency.CommitReport()
    assert runner.calls == []


def test_standby_is_not_judged():
    runner = _Runner(LAGGING_SYNC)
    assert emergency.commit_report(runner, _big_wave(), CHAIN, _profile(role="standby"), 9.0) == emergency.CommitReport()
    assert runner.calls == []


def test_replication_fetched_once_within_the_time_left(monkeypatch):
    budgets = []
    real = io_util.run_daemon_tasks

    def spy(tasks, **kw):
        budgets.append(kw["timeout_s"])
        return real(tasks, **kw)

    monkeypatch.setattr(io_util, "run_daemon_tasks", spy)
    runner = _Runner(LAGGING_SYNC)
    emergency.commit_report(runner, _big_wave(), CHAIN, _profile(), 9.0)
    emergency.commit_report(runner, _big_wave(), CHAIN, _profile(), 2.5)
    assert runner.calls == [emergency.REPLICATION_SCRIPT, emergency.REPLICATION_SCRIPT]
    assert budgets == [emergency.REPLICATION_TIMEOUT_S, 2.5]


def test_no_fetch_when_the_report_is_out_of_time():
    runner = _Runner(LAGGING_SYNC)
    rep = emergency.commit_report(runner, _big_wave(), CHAIN, _profile(), 0.4)
    assert runner.calls == []
    assert "复制状态这次没取到（快报时限将到，没有补取）" in "\n".join(rep.lines)


# ---------------------------------------------------------------- 3. 写成原因还是待核实

def test_lagging_sync_standby_is_written_as_a_second_cause():
    runner = _Runner(LAGGING_SYNC)
    rep = emergency.commit_report(runner, _big_wave(), CHAIN, _profile("on"), 9.0)
    text = "\n".join(rep.lines)
    assert rep.lines[0].startswith("- **另一拨（不等锁）**：95 个活跃业务会话（占活跃前台 38.6%；trade-svc 48 个、pay-svc 47 个）")
    assert "等待状态 wait wal sync，其中 95 个的当前语句是 COMMIT" in text and "只处理上面的根会话放行不了它们" in text
    assert "主库提交方式 synchronous_commit = on" in text and "回放段 263.0M" in text
    assert "**第二个原因**：写事务提交在等同步备 standby1 确认，这台同步备落后 263.0M，超过告警线 64.0M" in text
    assert tmix.COMMIT_RELIEF in text and tmix.COMMIT_RELIEF_RISK in text and tmix.COMMIT_RELIEF_VERIFY in text
    assert "待核实" not in text
    assert rep.closing == emergency.CLOSING_TWO_WAVES and "直接答复" in rep.closing
    assert "不要建议结束停在提交上的会话" in rep.closing


def test_without_a_lock_chain_it_is_the_only_cause():
    rep = emergency.commit_report(_Runner(LAGGING_SYNC), _Res(tuple(_commits(95) + _cpu(33))), NO_CHAIN, _profile(), 9.0)
    text = "\n".join(rep.lines)
    assert "**原因**：写事务提交在等同步备 standby1" in text and "第二个" not in text
    assert "根会话" not in text
    assert rep.closing == emergency.CLOSING_COMMIT_ONLY


def test_local_commit_setting_stays_unconfirmed():
    rep = emergency.commit_report(_Runner(LAGGING_SYNC), _big_wave(), CHAIN, _profile("local"), 9.0)
    text = "\n".join(rep.lines)
    assert "**待核实**：登录建档记下的主库提交方式 synchronous_commit = local" in text
    assert tmix.COMMIT_CHECK in text and tmix.COMMIT_DONT in text
    assert tmix.COMMIT_RELIEF not in text and "原因**" not in text
    assert rep.closing == emergency.CLOSING_TWO_WAVES_PENDING


def test_no_sync_standby_in_the_view_stays_unconfirmed():
    async_only = [dict(LAGGING_SYNC[0], sync_state="Async"), LAGGING_SYNC[1]]
    rep = emergency.commit_report(_Runner(async_only), _big_wave(), CHAIN, _profile("on"), 9.0)
    text = "\n".join(rep.lines)
    assert "**待核实**：复制视图里没有同步备（同步备可能已断开" in text
    assert "- 复制实测：主库提交方式 synchronous_commit = on；备库 standby1" in text
    assert tmix.COMMIT_RELIEF not in text


def test_sync_standby_within_the_warning_line_stays_unconfirmed():
    close = [dict(LAGGING_SYNC[0], lag_bytes=str(MB), replay_lag_bytes=str(MB))]
    rep = emergency.commit_report(_Runner(close), _big_wave(), CHAIN, _profile("on"), 9.0)
    assert "同步备 standby1 落后 1.0M，在体检告警线 64.0M 内" in "\n".join(rep.lines)
    assert rep.closing == emergency.CLOSING_TWO_WAVES_PENDING


def test_failed_replication_call_stays_unconfirmed():
    rep = emergency.commit_report(_Runner(fail=True), _big_wave(), CHAIN, _profile("on"), 9.0)
    text = "\n".join(rep.lines)
    assert "**待核实**：复制状态这次没取到" in text and tmix.COMMIT_RELIEF not in text


def test_quorum_standby_counts_and_unknown_setting_does_not_block():
    quorum = [dict(LAGGING_SYNC[0], sync_state="Quorum")]
    rep = emergency.commit_report(_Runner(quorum), _big_wave(), CHAIN, None, 9.0)
    text = "\n".join(rep.lines)
    assert "第二个原因" in text and "synchronous_commit =" not in text


def test_sync_setting_of_tolerates_missing_profile():
    assert emergency.sync_setting_of(None) == ""
    assert emergency.sync_setting_of(SimpleNamespace(param_layer=None)) == ""
    assert emergency.sync_setting_of(_profile(" remote_apply ")) == "remote_apply"


# ---------------------------------------------------------------- 4. 阻塞源头之后的应用分布

def test_waiters_are_listed_by_application():
    text = "\n".join(emergency.blocker_lines(CHAIN, _big_wave()))
    assert "（下游受阻 118 个），sessionid=50" in text
    assert "- 下游受阻的会话按应用：trade-svc 98 个、pay-svc 20 个。" in text


def test_waiters_outside_the_snapshot_are_counted_apart():
    snap = _Res(tuple([ROOT_ROW] + _lock_waiters(100)))
    text = "\n".join(emergency.blocker_lines(CHAIN, snap))
    assert "- 下游受阻的会话按应用：trade-svc 83 个、pay-svc 17 个（另有 18 个不在会话采样里）。" in text


def test_no_application_line_without_matching_sessions():
    text = "\n".join(emergency.blocker_lines(CHAIN, _Res((ROOT_ROW,))))
    assert "下游受阻的会话按应用" not in text


# ---------------------------------------------------------------- 5. diagnose.py emergency

class _CliRunner:
    def __init__(self, responses):
        self.responses = responses
        self.conn = None
        self.calls = []

    def run(self, name, params=None, **_kw):
        self.calls.append(name)
        return list(self.responses.get(name, []))


def _emergency_cli(tmp_path, monkeypatch, snapshot_rows):
    monkeypatch.setenv("GSDB_HOME", str(tmp_path))
    monkeypatch.setenv("GSDB_KB_DIR", str(tmp_path / "no-kb"))
    path = _ROOT / "skills" / "gaussdb-diagnose" / "scripts" / "diagnose.py"
    spec = importlib.util.spec_from_file_location("diagnose_emergency_commit_wave", str(path))
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    runner = _CliRunner({"emergency.snapshot_capture": snapshot_rows, "lockwait.chain": list(CHAIN.rows),
                         "health.replication": LAGGING_SYNC})
    profile = schema.EnvProfile(instance_key="inst1__coredb", version_layer=schema.VersionLayer(role="primary"),
                                param_layer=schema.ParamLayer(groups={"wal": {"synchronous_commit": "on"}}))
    monkeypatch.setattr(mod, "_resolve_runner_and_key", lambda *_a, **_kw: (runner, "inst1__coredb", profile))
    return mod, runner


def test_cli_lists_the_second_wave_after_the_blocker(tmp_path, monkeypatch, capsys):
    cli, runner = _emergency_cli(tmp_path, monkeypatch, list(_big_wave().rows))
    assert cli.main(["emergency"]) == 0
    out = capsys.readouterr().out
    lines = out.strip().splitlines()
    assert lines[0].startswith("## 应急止血快报（耗时 ") and "留证文件" in out
    assert out.index("**阻塞源头**") < out.index("下游受阻的会话按应用") < out.index("**另一拨（不等锁）**")
    assert out.index("**另一拨（不等锁）**") < out.index("**第二个原因**") < out.index("**会话采样**")
    assert "主库提交方式 synchronous_commit = on" in out and "回放段 263.0M" in out
    assert lines[-1] == emergency.CLOSING_TWO_WAVES
    assert runner.calls.count("health.replication") == 1


def test_cli_steady_state_report_is_unchanged(tmp_path, monkeypatch, capsys):
    rows = [ROOT_ROW] + _lock_waiters(118) + _commits(7) + _cpu(30)
    cli, runner = _emergency_cli(tmp_path, monkeypatch, rows)
    assert cli.main(["emergency"]) == 0
    out = capsys.readouterr().out
    assert "另一拨" not in out and "同步备核对" not in out
    assert out.strip().splitlines()[-1] == "应急快查结束，按以上留证和止血条件直接答复。"
    assert "health.replication" not in runner.calls
