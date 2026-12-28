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


# ---------------------------------------------------------------- 追问昨天同期:compare 只凭会话定窗口(v1.7.8)
# 首问「最近一个完整小时」的 timing 没取到读数(库钟比整点快照钟慢几分钟,上一个完整小时缺起点快照)时,
# 追问「和昨天同期比呢」原来只能靠模型自己拼快照编号;compare --last-hour 按 SKILL.md 原样写法只带 --session。

def _hour_world(clock_at, snaps, load=None, waits=None):
    """snaps:[(快照号, 'YYYY-MM-DD HH')];load / waits:{快照号: 累计值}。记下 compare 实际取的快照对。"""
    import datetime as dt
    rows = [{"snapshot_id": key, "start_ts": at + ":00:00"} for key, at in snaps]
    asked = []

    class Runner:
        def run(self, name, params=None, **kw):
            if name == "wdr.snapshots":
                return rows
            if name == "health.live_counters":
                return []
            ends = (params["begin_snap"], params["end_snap"]) if params and "begin_snap" in params else ()
            if ends:
                asked.append((name, *ends))
            if name == "env.wdr_load_series":
                return [{"snapshot_id": k, "db_time": v} for k, v in (load or {}).items() if k in ends]
            if name == "diag.wdr_wait_series":
                return [{"wait_type": "Lock", "total_wait_us": v, "snapshot_id": k} for k, v in (waits or {}).items()
                        if k in ends]
            return []

    return Runner(), asked, dt.datetime.strptime(clock_at, "%Y-%m-%d %H:%M")


_SKEWED = [(511, "2026-12-26 10"), (510, "2026-12-26 09"), (487, "2026-12-25 10"), (486, "2026-12-25 09")]
_LOAD = {486: 1_000_000, 487: 61_000_000, 510: 2_000_000, 511: 182_000_000}
_WAITS = {486: 1_000, 487: 5_001_000, 510: 2_000, 511: 45_002_000}


def test_compare_last_hour_with_session_uses_the_same_pair_as_timing(state, monkeypatch, capsys):
    """库钟在整点之后:compare --last-hour 取的两段与 timing 末行给的 compare 参数一致。"""
    cli = _diagnose_cli()
    handle = session.save(_conn("sales"))
    snaps = [(31, "2025-06-04 00"), (23, "2025-06-03 23"), (15, "2025-06-03 00"), (10, "2025-06-02 23")]
    runner, asked, clock = _hour_world("2025-06-04 00:13", snaps,
                                       load={10: 0, 15: 50_000, 23: 5000, 31: 109_000})
    monkeypatch.setattr(cli.access, "for_conn", lambda *_a, **_kw: runner)
    monkeypatch.setattr(cli, "_db_clock_now", lambda _: clock)
    assert cli.main(["timing", "--session", handle]) == 0
    assert "--cur-begin 23 --cur-end 31 --base-begin 10 --base-end 15" in capsys.readouterr().out
    asked.clear()
    assert cli.main(["compare", "--session", handle, "--last-hour"]) == 0
    out = capsys.readouterr().out
    assert "故障快照 23~31 vs 基线快照 10~15" in out
    assert "本时段：数据库时间 2025-06-03 23:00 至 2025-06-04 00:00（快照 23 至 31）" in out
    assert "昨天同期：2025-06-02 23:00 至 2025-06-03 00:00（快照 10 至 15）" in out
    assert "库钟与快照钟有偏差" not in out
    assert ("env.wdr_load_series", 23, 31) in asked and ("env.wdr_load_series", 10, 15) in asked


def test_skewed_clock_timing_and_compare_last_hour_take_the_same_hour_in_one_session(state, monkeypatch, capsys):
    """复现(1.7.7 起;1.7.8 首问仍失败):库钟 09:57、整点快照在 09:00 / 10:00,timing 按库钟取 08:00–09:00
    缺起点快照而报错,首答没有本时段读数。现在 timing 与 compare --last-hour 同一口径:库钟离下一个整点不到
    CLOCK_SLACK_MIN 分钟、那个整点有快照时,按快照记录的最近完整小时 09:00–10:00 取数并写明库钟偏差;
    同一会话追问昨天同期,compare --last-hour 取同一对快照、对比昨天 09:00–10:00。"""
    cli = _diagnose_cli()
    handle = session.save(_conn("loan"))
    runner, asked, clock = _hour_world("2026-12-26 09:57", _SKEWED, load=_LOAD, waits=_WAITS)
    monkeypatch.setattr(cli.access, "for_conn", lambda *_a, **_kw: runner)
    monkeypatch.setattr(cli, "_db_clock_now", lambda _: clock)

    assert cli.main(["timing", "--session", handle]) == 0           # 首问:按快照记录的最近完整小时
    out = capsys.readouterr().out
    assert "数据库时间 2026-12-26 09:00 至 2026-12-26 10:00（快照 510 至 511）" in out
    assert "数据库总耗时 180,000 ms，锁等待 45,000 ms。" in out
    assert "数据库此刻 09:57，比本时段终点快照的整点早约 3 分钟" in out
    assert "--cur-begin 510 --cur-end 511 --base-begin 486 --base-end 487" in out
    asked.clear()

    assert cli.main(["compare", "--session", handle, "--last-hour"]) == 0   # 追问:同一会话、只带句柄
    out = capsys.readouterr().out
    assert "故障快照 510~511 vs 基线快照 486~487" in out
    assert "180000.0ms vs 60000.0ms" in out and "3.00x" in out
    assert "Lock +40000.0ms（5000.0ms→45000.0ms）" in out
    assert "数据库此刻 09:57，比本时段终点快照的整点早约 3 分钟" in out
    assert {("env.wdr_load_series", 510, 511), ("env.wdr_load_series", 486, 487)} <= set(asked)


def test_compare_last_hour_does_not_stretch_to_another_hour(state, monkeypatch, capsys):
    """库钟离下一个整点远(超过容差)、或昨天同一时段没有整点快照时报错,不拿别的时段代替。"""
    cli = _diagnose_cli()
    handle = session.save(_conn("loan"))
    runner, _asked, clock = _hour_world("2026-12-26 09:30", _SKEWED, load=_LOAD)
    monkeypatch.setattr(cli.access, "for_conn", lambda *_a, **_kw: runner)
    monkeypatch.setattr(cli, "_db_clock_now", lambda _: clock)
    assert cli.main(["compare", "--session", handle, "--last-hour"]) == 2
    captured = capsys.readouterr()
    assert "最近完整小时缺少可比的整点快照" in captured.err and "故障快照" not in captured.out
    assert cli.main(["timing", "--session", handle]) != 0           # timing 同一口径:超过容差不挪到下一小时
    captured = capsys.readouterr()
    assert "缺少可比的整点快照" in captured.err and "快照 510 至 511" not in captured.out

    runner, _asked, clock = _hour_world("2026-12-26 09:57", _SKEWED[:3], load=_LOAD)
    monkeypatch.setattr(cli.access, "for_conn", lambda *_a, **_kw: runner)
    monkeypatch.setattr(cli, "_db_clock_now", lambda _: clock)
    assert cli.main(["compare", "--session", handle, "--last-hour"]) == 2
    assert "昨天同一时段缺少可比的整点快照" in capsys.readouterr().err


@pytest.mark.parametrize("argv", [
    ["--last-hour", "--cur-begin", "510", "--cur-end", "511", "--base-begin", "486", "--base-end", "487"],
    [],
    ["--cur-begin", "510", "--cur-end", "511"],
])
def test_compare_takes_either_four_snapshots_or_last_hour(state, monkeypatch, capsys, argv):
    cli = _diagnose_cli()
    handle = session.save(_conn("loan"))
    monkeypatch.setattr(cli.access, "for_conn", lambda *_a, **_kw: pytest.fail("写法不对时不连库"))
    assert cli.main(["compare", "--session", handle, *argv]) == 2
    assert "四个快照编号，或只用 --last-hour" in capsys.readouterr().err


def test_skill_docs_give_the_same_last_hour_compare_command(state, monkeypatch, capsys):
    """diagnose / waitevent / wdr 三份 SKILL.md 写的是同一条命令,按原样(句柄换成真的)能执行。"""
    import re
    cmd = "python3 $GSDB_SKILLS_DIR/gaussdb-diagnose/scripts/diagnose.py compare --session <句柄> --last-hour"
    for name in ("gaussdb-diagnose", "gaussdb-waitevent", "gaussdb-wdr"):
        assert cmd in (_ROOT / "skills" / name / "SKILL.md").read_text(encoding="utf-8"), name
    cli = _diagnose_cli()
    handle = session.save(_conn("loan"))
    runner, _asked, clock = _hour_world("2026-12-26 09:57", _SKEWED, load=_LOAD, waits=_WAITS)
    monkeypatch.setattr(cli.access, "for_conn", lambda *_a, **_kw: runner)
    monkeypatch.setattr(cli, "_db_clock_now", lambda _: clock)
    argv = re.sub(r"^.*diagnose\.py ", "", cmd).replace("<句柄>", handle).split()
    assert cli.main(argv) == 0 and "故障快照 510~511 vs 基线快照 486~487" in capsys.readouterr().out
