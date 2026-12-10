"""lockwait「检查于」按库的钟点写(v1.6.1 r2,common/dbclock)。

容器与库常不在同一时区(容器 UTC、库在东八区),「检查于」原先取容器本机时间,模型拿它去对库里的会话、快照时刻
会对错时段。现在按登录建档时测得的库钟点偏移算,注明「数据库时间」;档案里没有偏移时退回本机时间,注明「本机时间」。
--from 不给 --to 时,终点优先用 hist_status 带回的库此刻,没带回才按 dbclock 兜底。
时刻、偏移都是编的。
"""
import datetime as dt
import json
import pathlib
import sys
from types import SimpleNamespace

_ROOT = pathlib.Path(__file__).resolve().parents[1]
sys.path.insert(0, str(_ROOT))
sys.path.insert(0, str(_ROOT / "skills" / "gaussdb-lockwait" / "scripts"))

import lockwait  # noqa: E402
from common import dbclock  # noqa: E402
from common.env_profile import schema  # noqa: E402

UTC = dt.datetime(2026, 1, 5, 2, 0, 30)


def _profile(offset_min):
    return schema.EnvProfile(instance_key="k", db_clock=schema.DbClock(offset_min=offset_min,
                                                                       measured_utc="2026-01-05T01:00:00Z"))


class _Runner:
    def __init__(self, status=None):
        self.status = status or []

    def run(self, script, values=None):
        return self.status if script == lockwait.histchain.STATUS_SCRIPT else []


def test_check_time_uses_the_database_clock_when_the_offset_was_measured(monkeypatch):
    monkeypatch.setattr(dbclock, "utc_now", lambda: UTC)
    rep = lockwait.collect(_Runner(), limit=20, instance=_profile(480))
    assert rep.checked_at == "2026-01-05 10:00:30" and rep.clock == "数据库时间"
    assert "（检查于 10:00:30，数据库时间）" in lockwait.render_markdown(rep)
    d = json.loads(lockwait.to_json(rep))
    assert d["checked_at"] == "2026-01-05 10:00:30" and d["checked_clock"] == "数据库时间"


def test_check_time_falls_back_to_local_time_and_says_so(monkeypatch):
    monkeypatch.setattr(dbclock, "utc_now", lambda: UTC)
    rep = lockwait.collect(_Runner(), limit=20, instance=_profile(None))
    assert rep.clock == "本机时间"
    assert "，本机时间）" in lockwait.summary(rep)


def test_labels_match_the_shared_clock():
    assert (lockwait.DB_CLOCK, lockwait.LOCAL_CLOCK) == (dbclock.LABEL_DB, dbclock.LABEL_LOCAL)


def test_unknown_check_time_carries_no_label():
    rep = lockwait.LockReport(checked_at="", clock="数据库时间")
    assert "检查于 时间未记录）" in lockwait.summary(rep)


def test_session_connection_is_left_to_dbclock():
    assert lockwait._instance("") is None


def test_span_end_prefers_the_clock_the_database_returned(monkeypatch):
    monkeypatch.setattr(lockwait, "_clock", lambda instance=None: ("2026-01-05 10:40:00", "数据库时间"))
    args = SimpleNamespace(from_="2026-01-05 10:00", to="", conn="")
    monkeypatch.setattr(lockwait.histchain, "parse_status", lambda rows: SimpleNamespace(db_now="2026-01-05 10:41:00"))
    assert lockwait._span_window(_Runner(), args) == ("2026-01-05 10:00:00", "2026-01-05 10:41:00")
    monkeypatch.setattr(lockwait.histchain, "parse_status", lambda rows: SimpleNamespace(db_now=""))
    assert lockwait._span_window(_Runner(), args) == ("2026-01-05 10:00:00", "2026-01-05 10:40:00")


def test_blocking_report_header_carries_the_check_time(monkeypatch):
    monkeypatch.setattr(dbclock, "utc_now", lambda: UTC)

    class _Blocking(_Runner):
        def run(self, script, values=None):
            if script == "lockwait.pairs":
                return [dict(waiter_pid="2", waiter_sessionid="20", waiter_mode="ShareLock", holder_pid="1",
                             holder_sessionid="10", holder_mode="ExclusiveLock", locktype="transactionid",
                             lock_object="", locktag="t", waiter_wait_s="5.0", holder_state="idle in transaction",
                             holder_xact_age_s="60.0", holder_query="UPDATE t SET v = 1")]
            return [{"sessionid": "20", "block_sessionid": "10"}] if script == "lockwait.chain" else []

    md = lockwait.render_markdown(lockwait.collect(_Blocking(), limit=20, instance=_profile(480)))
    head = md.splitlines()[2]
    assert head.startswith("共 1 条阻塞链") and head.endswith("（检查于 10:00:30，数据库时间）。")
