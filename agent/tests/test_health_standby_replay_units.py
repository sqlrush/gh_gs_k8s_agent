"""备库回放落后时按本机此刻的会话说有没有查询挡住回放;同步备积压在回放段时不排除备机磁盘(v1.6.1 r2)。

**要钉死的事:**
  · 连到备库、回放落后:本机一条长查询都没有时,不再写「先看本机上运行时间长的查询（报表类）」——
    那会把人引去找不存在的报表查询;改说回放慢不是被查询挡住,方向是本机回放与磁盘 IO;
  · 本机真有长事务时点名(pid、账号、已持续多久),早于最后回放事务开始的写明;
  · 主库上同步备积压在回放段:不能只说「只有 remote_apply 才等回放」—— 字节分段量不出每次落盘确认的耗时,
    备机磁盘慢时提交照样慢;
  · 完整巡检里复制维度复用慢 SQL 维度那一次 health.long_xact,不多调一次。
假 runner,不连库。
"""
from __future__ import annotations

import pathlib
import sys

import pytest

_ROOT = pathlib.Path(__file__).resolve().parents[1]
_SCRIPTS = _ROOT / "skills" / "gaussdb-health" / "scripts"

for _m in ("model", "thresholds", "util", "collectors", "report", "aggregate", "render", "wal", "walslots",
           "replseg", "running_sql", "replblock", "snaprunner", "concurrency", "health", "counters"):
    sys.modules.pop(_m, None)
sys.path.insert(0, str(_SCRIPTS))
sys.path.insert(0, str(_ROOT))

import collectors  # noqa: E402
import health  # noqa: E402
import replblock  # noqa: E402
import replseg  # noqa: E402
import snaprunner  # noqa: E402
from common import access  # noqa: E402
from thresholds import default_thresholds  # noqa: E402

TH = default_thresholds()
M = 1 << 20
G = 1 << 30


@pytest.fixture(autouse=True)
def _quiet_env(monkeypatch, tmp_path):
    monkeypatch.setenv("GSDB_HOME", str(tmp_path / "home"))
    monkeypatch.setenv("GSDB_KB_DIR", str(tmp_path / "no-kb"))
    monkeypatch.delenv("GSDB_USER_ID", raising=False)
    monkeypatch.delenv("GSDB_REPORTS_DIR", raising=False)


class _Tables:
    def __init__(self, tables):
        self._t = dict(tables)
        self.calls = []

    def run(self, name, params=None):
        self.calls.append((name, dict(params or {})))
        got = self._t.get(name)
        if isinstance(got, Exception):
            raise got
        if got is None:
            raise access.QueryError("脚本 %s 未登记" % name)
        return got


def _kv(**kw):
    return [{"item": k, "value": str(v)} for k, v in kw.items()]


def _sb(gap=2 * G, streaming="-1", delay="2000", apply="0"):
    return [{"is_standby": "1", "receive_lsn": "5/10000000", "replay_lsn": "4/00000000",
             "replay_gap_bytes": str(gap), "last_replay_at": "2026-12-07 10:00:00", "replay_delay_s": delay,
             "receiver_count": "1", "receiver_pid": "4242", "receiver_state": "Normal", "peer_role": "Primary",
             "peer_state": "Normal", "primary_flush_lsn": "5/10000000", "received_lsn": "5/10000000",
             "write_lsn": "5/10000000", "flush_lsn": "5/10000000", "sync_percent": "100%", "channel": "",
             "max_standby_streaming_delay": streaming, "recovery_min_apply_delay": apply, "enable_dcf": "off"}]


def _sess(pid, age, state="active", user="app_ro", query="SELECT 1"):
    return {"pid": str(pid), "usename": user, "state": state, "waiting": "f", "xact_age_s": str(age),
            "state_age_s": str(age), "query": query}


def _standby(sessions, **sb):
    tables = {"health.replication": [], "health.standby_replay": _sb(**sb),
              "health.sync_commit": _kv(peers_configured=1, in_recovery="true", sync_commit="on", standby_names="*")}
    if sessions is not None:
        tables["health.long_xact"] = sessions
    return _Tables(tables)


def _replay_finding(runner):
    d = collectors.collect_repl(runner, TH, 10)
    return next(f for f in d.findings if f.code == "STANDBY_REPLAY_LAG")


# ================================================================ 备库:有没有查询挡住回放

def test_no_long_query_on_the_standby_points_away_from_report_queries():
    f = _replay_finding(_standby([_sess(1, 0.4), _sess(2, 3)]))
    assert "报表类" not in f.evidence
    assert "本机此刻没有事务持续超过 30s 的会话" in f.evidence and "不是被本机查询挡住" in f.evidence
    assert "磁盘 IO" in f.evidence


def test_a_long_query_on_the_standby_is_named_with_its_age():
    rows = [_sess(1, 2), _sess(77, 3100.4, user="rpt_ro", query="SELECT big report"), _sess(78, 45, "idle in transaction")]
    f = _replay_finding(_standby(rows))
    assert "本机有事务持续超过 30s 的会话" in f.evidence
    assert f.evidence.index("pid 77（rpt_ro，active）事务已持续 3100 秒，早于最后回放的事务开始") \
        < f.evidence.index("pid 78（app_ro，idle in transaction）事务已持续 45 秒"), "最久的在前"
    assert "，早于最后回放的事务开始：SELECT 1" not in f.evidence, "比最后回放晚开始的不这么说"
    assert "pid 1（" not in f.evidence, "短查询不点名"
    assert "max_standby_streaming_delay=-1 时与回放冲突的查询会让回放一直等" in f.evidence
    assert "由 DBA 评估后执行" in f.evidence


def test_many_long_queries_are_capped():
    rows = [_sess(i, 100 + i) for i in range(replblock.MAX_NAMED + 2)]
    text = replblock.describe(rows, 30, None, "3000")
    assert "等 %d 个" % (replblock.MAX_NAMED + 2) in text and text.count("pid ") == replblock.MAX_NAMED
    assert "一直等" not in text, "-1 以外不说一直等"


def test_sessions_unavailable_are_said_to_be_unverified():
    f = _replay_finding(_standby(access.QueryError("权限不足")))
    assert "未核实" in f.evidence and "权限不足" in f.evidence and "报表类" not in f.evidence


def test_delayed_standby_does_not_look_for_queries():
    r = _standby([_sess(77, 3100)], apply="3600000")
    f = _replay_finding(r)
    assert "有意延迟回放" in f.evidence and "pid 77" not in f.evidence
    assert all(name != "health.long_xact" for name, _ in r.calls), "配置使然,不多取一次"


def test_caught_up_standby_does_not_query_sessions():
    r = _standby([_sess(77, 3100)], gap=0)
    d = collectors.collect_repl(r, TH, 10)
    assert d.findings == [] and all(name != "health.long_xact" for name, _ in r.calls)


# ================================================================ 主库:同步备积压在回放段

def _primary(row_sync="Sync", replay=40 * M):
    row = {"application_name": "dn_x", "client_addr": "10.0.0.2", "state": "Streaming", "sync_state": row_sync,
           "lag_bytes": str(replay), "primary_lsn": "5/20000000", "sent_lsn": "5/10000000", "write_lsn": "5/10000000",
           "flush_lsn": "5/10000000", "replay_lsn": "4/00000000", "send_lag_bytes": "0", "write_lag_bytes": "0",
           "flush_lag_bytes": "0", "replay_lag_bytes": str(replay), "received_lsn": "5/10000000", "net_lag_bytes": "0"}
    return _Tables({"health.replication": [row],
                    "health.sync_commit": _kv(peers_configured=1, in_recovery="false", sync_commit="on",
                                              standby_names="*")})


def test_a_sync_standby_stuck_in_replay_does_not_rule_out_its_disk():
    d = collectors.collect_repl(_primary(), TH, 10)
    lag = next(f for f in d.findings if f.code == "REPL_LAG")
    assert "卡在备机回放" in lag.evidence
    assert "只有 synchronous_commit=remote_apply 时主库提交才等回放" not in lag.evidence
    assert "量不出每次落盘确认要多久" in lag.evidence and "不能因积压在回放段就排除它" in lag.evidence


def test_an_async_standby_stuck_in_replay_has_no_commit_note():
    d = collectors.collect_repl(_primary(row_sync="Async"), TH, 10)
    lag = next(f for f in d.findings if f.code == "REPL_LAG")
    assert "同步备" not in lag.evidence


def test_sync_note_for_other_segments_is_unchanged():
    assert replseg._sync_note("disk", "Sync") == replseg._SYNC_WAIT
    assert replseg._sync_note("send", "Sync") == "" and replseg._sync_note("replay", "Async") == ""


# ================================================================ 同一次巡检复用会话快照

def test_the_full_run_reuses_the_session_snapshot_for_the_standby_check():
    inner = _standby([_sess(77, 3100)])
    runner = snaprunner.SnapshotRunner(inner)
    ev = health.run_health(runner, ["slowsql", "repl"], [], 10, TH)
    long_xact = [c for c in inner.calls if c[0] == "health.long_xact"]
    assert len(long_xact) == 1, long_xact
    f = next(f for f in ev.findings if f.code == "STANDBY_REPLAY_LAG")
    assert "pid 77" in f.evidence
