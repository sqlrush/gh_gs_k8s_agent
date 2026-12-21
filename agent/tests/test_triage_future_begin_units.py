"""首诊按库钟核对所给时段(1.7.2 rc7,common/triage/reltime.future_begin / window_drift + diagnose.py triage)。

模型拿容器的 date(容器时区常与库差几个小时)换算 --begin-time,取的是错的时段,写作素材的「评估时段」也一路错下去:
  · 起点晚于数据库此刻(容许 FUTURE_SLACK 的误差)时首诊直接拒绝,报错里给出数据库此刻和改法;
  · 问题原文能换算出时段、而所给时段没盖住它且差出 DRIFT_WARN 以上时只提醒(过去的错时段「晚于此刻」拦不住);
  · 库此刻取不到(档案里没有测得的偏移)时两条都不做。时段传对的调用不受影响。
"""
import datetime as dt
import json
import types

from common.env_profile.schema import DbClock
from common.triage import reltime
from test_triage_detail_units import Runner, diagnose_cli

DB_NOW = dt.datetime(2026, 12, 17, 10, 53, 0)


def test_a_begin_time_after_the_db_clock_is_refused():
    text = reltime.future_begin("2026-12-17 19:10:00", DB_NOW)
    assert "2026-12-17 19:10:00" in text and "所给时段晚于数据库此刻 2026-12-17 10:53，可能用了本机时钟" in text
    assert "70m-ago" in text and "不填" in text and "不要用容器的 date" in text
    assert reltime.future_begin("2026-12-17 19:10", DB_NOW), "只到分钟的写法同样认"


def test_past_times_small_drift_unknown_clock_and_odd_input_are_let_through():
    assert reltime.future_begin("2026-12-17 09:20:00", DB_NOW) == ""
    assert reltime.future_begin((DB_NOW + reltime.FUTURE_SLACK).strftime(reltime.FMT), DB_NOW) == "", "容许误差内不拦"
    assert reltime.future_begin("2026-12-17 19:10:00", None) == "", "库时刻取不到时不拦"
    assert reltime.future_begin("", DB_NOW) == "" and reltime.future_begin("昨天", DB_NOW) == ""


def test_the_db_clock_comes_from_the_profile_offset_only():
    cli = diagnose_cli()
    measured = DbClock(offset_min=480, measured_utc="2026-12-17T02:00:00Z")
    assert cli._db_clock_now(types.SimpleNamespace(db_clock=measured)) is not None
    assert cli._db_clock_now(types.SimpleNamespace(db_clock=DbClock())) is None, "没测到偏移:不拿本机时间冒充"
    assert cli._db_clock_now(None) is None


def test_the_db_clock_is_recomputed_on_every_run_not_taken_from_login(monkeypatch):
    """登录表格那一行只是登录时的值;首诊每次运行按此刻的本机 UTC + 建档偏移重算库钟,会话复用两小时后同样是新的此刻。"""
    from common import dbclock
    cli = diagnose_cli()
    profile = types.SimpleNamespace(db_clock=DbClock(offset_min=480, measured_utc="2026-12-17T02:00:00Z"))
    monkeypatch.setattr(dbclock, "utc_now", lambda: dt.datetime(2026, 12, 17, 2, 53, 0))
    at_login = cli._db_clock_now(profile)
    monkeypatch.setattr(dbclock, "utc_now", lambda: dt.datetime(2026, 12, 17, 4, 53, 0))
    assert at_login == DB_NOW and cli._db_clock_now(profile) == DB_NOW + dt.timedelta(hours=2)


def test_a_past_window_far_from_the_question_gets_a_warning():
    derived = ("2026-12-17 08:43:00", "2026-12-17 09:03:00")          # 「大约两小时前」按库钟换算
    text = reltime.window_drift("2026-12-16 22:43:00", "2026-12-16 23:03:00", derived, DB_NOW)
    assert "差了约 600 分钟" in text and "可能用了本机时钟" in text and "70m-ago" in text
    assert "2026-12-16 22:43:00 ~ 2026-12-16 23:03:00" in text and "2026-12-17 08:43:00 ~ 2026-12-17 09:03:00" in text


def test_close_or_covering_windows_unknown_clock_and_no_derived_window_are_quiet():
    derived = ("2026-12-17 08:43:00", "2026-12-17 09:03:00")
    assert reltime.window_drift("2026-12-17 08:30:00", "2026-12-17 09:00:00", derived, DB_NOW) == "", "差在容许范围内"
    assert reltime.window_drift("2026-12-17 08:00:00", "", derived, DB_NOW) == "", "所给时段更宽、盖住了换算时段"
    assert reltime.window_drift("2026-12-17 07:00:00", "2026-12-17 08:00:00", derived, DB_NOW), "差 63 分钟"
    assert reltime.window_drift("2026-12-16 22:43:00", "", derived, None) == "", "库时刻取不到时不提醒"
    assert reltime.window_drift("2026-12-16 22:43:00", "", ("", ""), DB_NOW) == "", "原文换算不出时段时不提醒"
    assert reltime.window_drift("昨天", "", derived, DB_NOW) == ""


def _triage(tmp_path, monkeypatch, *extra, clock=DB_NOW, derived=("", "")):
    from common import session
    from common.config import Connection

    monkeypatch.setenv("GSDB_HOME", str(tmp_path))
    monkeypatch.setenv("GSDB_KB_DIR", str(tmp_path / "no-kb"))
    monkeypatch.delenv("GSDB_RENDER_CALL", raising=False)
    # 首诊 --session 会把句柄写进 os.environ(子进程继承);先 setenv 记下原状,测完连同它一起还原
    monkeypatch.setenv(session.ENV_HANDLE, "")
    monkeypatch.delenv(session.ENV_HANDLE)
    monkeypatch.setattr(session, "_selected", None)
    conn = Connection(name="demo", type="gaussdb", host="localhost", port=5432, database="demo", user="demo")
    handle = session.save(conn)
    cli = diagnose_cli()
    monkeypatch.setattr(cli, "_resolve_runner_and_key",
                        lambda *_args, **_kw: (Runner(), cli.ep_store.instance_key_for(conn), None))
    monkeypatch.setattr(cli, "_db_clock_now", lambda profile: clock)
    monkeypatch.setattr(cli, "relative_window", lambda query, tz: derived)
    return cli.main(["triage", "--session", handle, "--format", "json", *extra])


def test_triage_refuses_a_container_clock_window_before_collecting(tmp_path, monkeypatch, capsys):
    rc = _triage(tmp_path, monkeypatch, "--begin-time", "2026-12-17 19:10:00", "--end-time", "2026-12-17 19:55:00")
    got = capsys.readouterr()
    assert rc == 2 and not got.out and "可能用了本机时钟" in got.err and "数据库此刻 2026-12-17 10:53" in got.err
    assert not [p for p in tmp_path.rglob("*.json") if "evidence" in p.parts], "不建台账"


def test_triage_with_a_db_clock_window_goes_ahead(tmp_path, monkeypatch, capsys):
    rc = _triage(tmp_path, monkeypatch, "--begin-time", "2026-12-17 09:20:00", "--end-time", "2026-12-17 10:20:00")
    got = capsys.readouterr()
    assert rc == 0 and "可能用了本机时钟" not in got.err
    assert json.loads(got.out)["ledger_file"]


def test_triage_warns_but_goes_ahead_when_the_window_is_far_from_the_question(tmp_path, monkeypatch, capsys):
    rc = _triage(tmp_path, monkeypatch, "--query", "大约两个小时前开始报错，帮我看看",
                 "--begin-time", "2026-12-16 22:43:00", "--end-time", "2026-12-16 23:03:00",
                 derived=("2026-12-17 08:43:00", "2026-12-17 09:03:00"))
    got = capsys.readouterr()
    assert rc == 0 and "warn: 所给时段" in got.err and "差了约 600 分钟" in got.err
    assert json.loads(got.out)["ledger_file"], "只提醒、照常取数"


def test_triage_checks_nothing_when_the_db_clock_is_unknown(tmp_path, monkeypatch, capsys):
    rc = _triage(tmp_path, monkeypatch, "--begin-time", "2026-12-17 19:10:00", "--end-time", "2026-12-17 19:55:00",
                 clock=None, derived=("2026-12-17 08:43:00", "2026-12-17 09:03:00"))
    got = capsys.readouterr()
    assert rc == 0 and "可能用了本机时钟" not in got.err
