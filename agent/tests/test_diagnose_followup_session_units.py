"""追问类子命令按 SKILL.md 的原样写法(只带 --session)执行。

起因:现场追问「看排查过程」时 `diagnose.py trace --session <句柄>` 必崩——代码调用了会话模块里不存在的函数,
而原有单测一律用 --instance-key,走不到按会话找实例的那条路。这里不许改成 --instance-key。
"""
from __future__ import annotations

import importlib.util
import pathlib
import sys
from dataclasses import replace

import pytest

_ROOT = pathlib.Path(__file__).resolve().parents[1]
sys.path.insert(0, str(_ROOT))

from common import session  # noqa: E402
from common.config import Connection  # noqa: E402
from common.env_profile.store import instance_key_for  # noqa: E402
from common.evidence import EvidenceItem, EvidenceLedger, build_pack, save_pack  # noqa: E402


def _diagnose_cli():
    path = _ROOT / "skills" / "gaussdb-diagnose" / "scripts" / "diagnose.py"
    spec = importlib.util.spec_from_file_location("followup_session_cli", path)
    cli = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(cli)
    return cli


def _conn(database: str) -> Connection:
    return Connection(name="demo", type="gaussdb", host="localhost", port=5432, database=database, user="demo")


def _store_conclusion(conn: Connection, summary: str) -> str:
    """存一份属于 conn 的结论包,返回结论包编号。"""
    ledger = EvidenceLedger(
        ledger_id="L-" + conn.database, instance_key=instance_key_for(conn), env_summary=summary,
        query_text="为什么更新很慢",
        items=(EvidenceItem(id="E1", source="triage.lock_chain", kind="measured", category="lockwait",
                            metric="waiters", value=24, summary=summary, confirmed=True),))
    pack = replace(build_pack(ledger, summary), pack_id="C-" + conn.database + conn.route_db)
    save_pack(pack)
    return pack.pack_id


@pytest.fixture
def state(tmp_path, monkeypatch):
    monkeypatch.setenv("GSDB_HOME", str(tmp_path))
    monkeypatch.delenv(session.ENV_HANDLE, raising=False)
    monkeypatch.setattr(session, "_selected", None)
    return tmp_path


def test_trace_with_session_replays_the_conclusion_of_that_sessions_instance(state, capsys):
    orders, billing = _conn("orders"), _conn("billing")
    pack_id = _store_conclusion(orders, "订单库 24 个会话在等锁")
    _store_conclusion(billing, "账务库没有等待")
    handle = session.save(orders)

    assert _diagnose_cli().main(["trace", "--session", handle]) == 0

    out = capsys.readouterr().out
    assert "排查过程回放" in out and pack_id in out
    assert "订单库 24 个会话在等锁" in out and "账务库" not in out


def test_trace_accepts_the_session_before_the_subcommand(state, capsys):
    conn = _conn("orders")
    pack_id = _store_conclusion(conn, "订单库 24 个会话在等锁")

    assert _diagnose_cli().main(["--session", session.save(conn), "trace"]) == 0
    assert pack_id in capsys.readouterr().out


def test_trace_uses_the_routed_database_like_the_first_diagnosis_does(state, capsys):
    conn = replace(_conn("postgres"), route_db="orders")
    pack_id = _store_conclusion(conn, "业务库 orders 有锁等待")

    assert _diagnose_cli().main(["trace", "--session", session.save(conn)]) == 0
    assert pack_id in capsys.readouterr().out


def test_trace_with_session_but_no_conclusion_says_so(state, capsys):
    assert _diagnose_cli().main(["trace", "--session", session.save(_conn("orders"))]) == 1
    assert "暂无该实例" in capsys.readouterr().out


def test_trace_with_an_expired_session_asks_to_log_in_again(state, capsys):
    handle = session.save(_conn("orders"))
    session.clear(handle)

    assert _diagnose_cli().main(["trace", "--session", handle]) == 2

    captured = capsys.readouterr()
    assert "已过期" in captured.err and "gaussdb-login" in captured.err
    assert "Traceback" not in captured.err and not captured.out


def test_recheck_with_session_reads_the_same_conclusion_as_trace(state, monkeypatch, capsys):
    conn = _conn("orders")
    pack_id = _store_conclusion(conn, "订单库 24 个会话在等锁")
    cli = _diagnose_cli()

    class _Runner:
        def __init__(self):
            self.conn = conn

        def run(self, name, params=None, **_kw):
            return []

    monkeypatch.setattr(cli.access, "for_conn", lambda *_a, **_kw: _Runner())

    assert cli.main(["recheck", "--session", session.save(conn)]) == 0
    out = capsys.readouterr().out
    assert "处置复查" in out and pack_id in out


def test_lock_followup_reads_live_edges_without_unrelated_latest_pack(state, monkeypatch, capsys):
    conn = _conn("sales")
    cli = _diagnose_cli()
    edge = {"sessionid": "51", "block_sessionid": "23"}
    data = [edge, edge, {"sessionid": 56, "block_sessionid": 23}]

    class Runner:
        def run(self, script, params=None, **kw):
            assert script == "lockwait.chain"
            return list(data)

    handle = session.save(conn)
    monkeypatch.setattr(cli.access, "for_conn", lambda *_a, **_kw: Runner())
    assert cli.main(["lock-count", "--session", handle]) == 0
    before = capsys.readouterr().out
    assert "2 条阻塞关系" in before and "23" in before
    data.pop()
    assert cli.main(["recheck", "--lockwait", "--session", handle]) == 0
    fresh = capsys.readouterr().out
    assert "1 条阻塞关系" in fresh and "未完全恢复" in fresh
    data[:] = [{"wrong": 1}]
    assert cli.main(["recheck", "--lockwait", "--session", handle]) != 0
    assert "0 条" not in capsys.readouterr().out
    data.clear()
    assert cli.main(["recheck", "--lockwait", "--session", handle]) == 0
    empty = capsys.readouterr().out
    assert "0 条" in empty and "业务已恢复" not in empty


def test_hour_preserves_measured_snapshots_and_missing_prior(state, monkeypatch, capsys):
    import datetime as dt
    cli = _diagnose_cli()
    handle = session.save(_conn("sales"))
    clock = dt.datetime(2025, 6, 4, 0, 13)
    snaps = [{"snapshot_id": key, "start_ts": "2025-06-" + ts + ":00:00"}
             for key, ts in [(31, "04 00"), (23, "03 23"), (15, "03 00"), (10, "02 23")]]
    waits = [{"wait_type": "Lock", "total_wait_us": n, "snapshot_id": k} for k, n in [(23, 1000), (31, 48000)]]

    class Runner:
        def run(self, name, params=None, **kw):
            if name == "wdr.snapshots":
                return snaps
            if name == "health.live_counters":
                return []
            assert params == {"begin_snap": 23, "end_snap": 31}
            if name == "env.wdr_load_series":
                return [{"snapshot_id": 23, "db_time": 5000}, {"snapshot_id": 31, "db_time": 109000}]
            assert name == "diag.wdr_wait_series"
            return waits

    monkeypatch.setattr(cli.access, "for_conn", lambda *_a, **_kw: Runner())
    monkeypatch.setattr(cli, "_db_clock_now", lambda _: clock)
    assert cli.main(["timing", "--session", handle]) == 0
    out = capsys.readouterr().out
    assert "104 ms" in out and "47 ms" in out and "2025-06-03 23:00" in out
    assert "--cur-begin 23 --cur-end 31 --base-begin 10 --base-end 15" in out
    waits.pop()
    snaps.pop()
    assert cli.main(["timing", "--session", handle]) == 0
    out = capsys.readouterr().out
    assert "--base-begin" not in out and "锁等待未核实" in out and "104 ms" in out
    snaps.pop(0)
    assert cli.main(["timing", "--session", handle]) != 0
    assert "104 ms" not in capsys.readouterr().out
    clock = None
    assert cli.main(["timing", "--session", handle]) != 0
