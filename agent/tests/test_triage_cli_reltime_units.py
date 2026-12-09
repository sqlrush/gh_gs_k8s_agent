"""diagnose.py triage 的 --begin-time/--end-time 接受 85m-ago / now。

和 health --from 同一套写法(common.timewin.parse_time),按数据库所在时区换成绝对时间再交给首诊;
写错时直接报错退出,不带着看不懂的时间去采集。
"""
import datetime as dt
import importlib.util
import pathlib
import sys
import types

import pytest

AGENT = pathlib.Path(__file__).resolve().parents[1]
sys.path.insert(0, str(AGENT))
SCRIPT = AGENT / "skills/gaussdb-diagnose/scripts/diagnose.py"

from common.triage import reltime  # noqa: E402

DB_TZ = "Asia/Shanghai"
NOW = dt.datetime(2026, 3, 1, 10, 30, 0)      # 数据库所在时区的此刻
PROFILE = types.SimpleNamespace(version_layer=types.SimpleNamespace(db_timezone=DB_TZ))


class _Collected(Exception):
    pass


def _cli(tmp_path, monkeypatch):
    monkeypatch.setenv("GSDB_HOME", str(tmp_path / "state"))
    monkeypatch.setenv("GSDB_KB_DIR", str(tmp_path / "no-kb"))
    spec = importlib.util.spec_from_file_location("diagnose_cli_reltime", SCRIPT)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    monkeypatch.setattr(mod, "_resolve_runner_and_key", lambda *_a, **_kw: (object(), "inst", PROFILE))
    monkeypatch.setattr(reltime, "local_now", lambda tz, now=None: {DB_TZ: NOW}[tz])
    return mod


def _collected_times(cli, monkeypatch, argv):
    seen = {}

    def collect(_runner, **kw):
        seen.update(kw)
        raise _Collected()

    monkeypatch.setattr(cli.tpack, "collect_triage", collect)
    with pytest.raises(_Collected):
        cli.main(["triage", *argv])
    return seen["begin_time"], seen["end_time"]


def test_relative_times_become_absolute_in_the_database_timezone(tmp_path, monkeypatch):
    cli = _cli(tmp_path, monkeypatch)
    got = _collected_times(cli, monkeypatch, ["--query", "当时为什么报错", "--begin-time", "85m-ago",
                                              "--end-time", "70m-ago"])
    assert got == ("2026-03-01 09:05:00", "2026-03-01 09:20:00")


def test_now_and_absolute_times_mix(tmp_path, monkeypatch):
    cli = _cli(tmp_path, monkeypatch)
    got = _collected_times(cli, monkeypatch, ["--begin-time", "2026-03-01 09:00", "--end-time", "now"])
    assert got == ("2026-03-01 09:00", "2026-03-01 10:30:00")


def test_a_bad_relative_time_stops_before_collecting(tmp_path, monkeypatch, capsys):
    cli = _cli(tmp_path, monkeypatch)
    monkeypatch.setattr(cli.tpack, "collect_triage", lambda *_a, **_kw: pytest.fail("写错的时间不该去采集"))
    assert cli.main(["triage", "--begin-time", "85x-ago"]) == 2
    err = capsys.readouterr().err
    assert "--begin-time" in err and "85x-ago" in err


def test_the_question_alone_still_gives_the_window(tmp_path, monkeypatch):
    cli = _cli(tmp_path, monkeypatch)
    got = _collected_times(cli, monkeypatch, ["--query", "大约 1 小时 17 分钟前报了一批内存不足，一分钟左右后自己好了"])
    assert got == ("2026-03-01 09:03:00", "2026-03-01 09:23:00")
