"""相对此刻的时刻写法支持组合单位(common/timewin.parse_time;1.6.1 r2)。

1.6.1 r2:用户常按「N 小时 M 分钟前」写 --begin-time "<N>h<M>m-ago",原先 -ago 只认单一单位,被拒;
报错又只提示 YYYY-MM-DD HH:MM,模型为此去翻 diagnose.py 的源码。现在:
  - -ago 前面可以是单一单位(30m、2h、1d、45s,和原来完全一样),也可以是 d/h/m/s 从大到小的组合(1h30m、2d3h);
  - 写错时报错列出可用写法(绝对时刻、单一或组合的 -ago、now);调用方没给此刻(不支持相对写法)时只列绝对时刻;
  - 首诊的 --begin-time/--end-time 写错时再提示:两个参数都可以不填,由首诊从问题原文换算(reltime.OMIT_HINT)。
时间轴是虚构的。
"""
from __future__ import annotations

import datetime as dt
import importlib.util
import pathlib
import sys
import types

import pytest

AGENT = pathlib.Path(__file__).resolve().parents[1]
sys.path.insert(0, str(AGENT))
SCRIPT = AGENT / "skills/gaussdb-diagnose/scripts/diagnose.py"

from common import timewin as T  # noqa: E402
from common.triage import reltime  # noqa: E402

NOW = dt.datetime(2030, 4, 2, 12, 0, 0)
DB_TZ = "Asia/Shanghai"
PROFILE = types.SimpleNamespace(version_layer=types.SimpleNamespace(db_timezone=DB_TZ))


def t(s):
    return dt.datetime.strptime(s, "%Y-%m-%d %H:%M:%S")


@pytest.mark.parametrize("text, want", [
    ("30m-ago", "2030-04-02 11:30:00"),
    ("2h-ago", "2030-04-02 10:00:00"),
    ("1d-ago", "2030-04-01 12:00:00"),
    ("45s-ago", "2030-04-02 11:59:15"),
    ("0m-ago", "2030-04-02 12:00:00"),
    ("now", "2030-04-02 12:00:00"),
    (" 30 m-ago ", "2030-04-02 11:30:00"),
])
def test_single_unit_and_now_work_exactly_as_before(text, want):
    assert T.parse_time(text, "开始时间", NOW) == t(want)


@pytest.mark.parametrize("text, want", [
    ("1h30m-ago", "2030-04-02 10:30:00"),
    ("2d3h-ago", "2030-03-31 09:00:00"),
    ("45m30s-ago", "2030-04-02 11:14:30"),
    ("1d2h3m4s-ago", "2030-04-01 09:56:56"),
    ("2h5m-ago", "2030-04-02 09:55:00"),
    ("1H5M-ago", "2030-04-02 10:55:00"),
    ("1h 5m-ago", "2030-04-02 10:55:00"),
    ("1h90m-ago", "2030-04-02 09:30:00"),
])
def test_combined_units_from_large_to_small_are_accepted(text, want):
    assert T.parse_time(text, "开始时间", NOW) == t(want)


@pytest.mark.parametrize("text", ["30m1h-ago", "1h1h-ago", "-ago", "h-ago", "1.5h-ago", "2w-ago", "1h30x-ago",
                                  "1h-30m-ago", "yesterday"])
def test_wrong_writings_are_refused_and_the_error_lists_every_usable_form(text):
    with pytest.raises(ValueError) as e:
        T.parse_time(text, "--begin-time", NOW)
    msg = str(e.value)
    assert msg.startswith("--begin-time「%s」看不懂" % text.strip())
    assert "YYYY-MM-DD HH:MM" in msg and "30m-ago" in msg and "1h30m-ago" in msg and "now" in msg


def test_without_a_clock_the_error_lists_only_absolute_times():
    with pytest.raises(ValueError) as e:
        T.parse_time("1h30m-ago", "时间")
    msg = str(e.value)
    assert "YYYY-MM-DD HH:MM" in msg and "-ago" not in msg.split("可用写法")[1]


def test_absolute_times_still_parse_with_or_without_a_clock():
    assert T.parse_time("2030-04-02 09:15", "时间") == t("2030-04-02 09:15:00")
    assert T.parse_time("2030-04-02T09:15:30", "时间", NOW) == t("2030-04-02 09:15:30")


def test_ago_seconds_reads_the_amount_before_ago():
    assert T.ago_seconds("1h30m") == 5400
    assert T.ago_seconds("90m") == 5400
    assert T.ago_seconds("2d") == 172800
    assert T.ago_seconds("30m1h") is None and T.ago_seconds("") is None and T.ago_seconds("m") is None


def test_parse_span_takes_combined_relative_ends_and_window_stays_single_unit():
    """Top SQL / health 的 --from/--to 走 parse_span:组合写法同样认;--window 仍只认单一单位(与改前一致)。"""
    assert T.parse_span("1h30m-ago", "1h-ago", "", NOW) == (t("2030-04-02 10:30:00"), t("2030-04-02 11:00:00"))
    assert T.parse_window("90m") == 5400
    with pytest.raises(ValueError):
        T.parse_window("1h30m")


def test_combined_writing_counts_as_relative_for_the_endpoint_slack():
    assert T.is_relative("1h30m-ago") and T.is_relative("2d3h-ago")
    a, b = t("2030-04-02 10:30:00"), t("2030-04-02 11:30:00")
    assert T.endpoint_slack(a, b, relative=T.is_relative("1h30m-ago")) == dt.timedelta(minutes=6)


def test_triage_command_line_times_take_combined_writings_in_the_database_timezone():
    utc_now = dt.datetime(2030, 4, 2, 4, 0, tzinfo=dt.timezone.utc)          # 数据库所在时区 12:00
    assert reltime.absolute_times("2h5m-ago", "1h55m-ago", DB_TZ, utc_now) == (
        "2030-04-02 09:55:00", "2030-04-02 10:05:00")
    assert reltime.absolute_times("30m-ago", "now", DB_TZ, utc_now) == ("2030-04-02 11:30:00", "2030-04-02 12:00:00")


def test_triage_error_also_says_both_times_may_be_left_out():
    utc_now = dt.datetime(2030, 4, 2, 4, 0, tzinfo=dt.timezone.utc)
    with pytest.raises(ValueError) as e:
        reltime.absolute_times("50m2h-ago", "", DB_TZ, utc_now)
    msg = str(e.value)
    assert "--begin-time" in msg and "1h30m-ago" in msg and msg.endswith(reltime.OMIT_HINT)
    assert "都不填" in reltime.OMIT_HINT and "原文" in reltime.OMIT_HINT


def _cli(tmp_path, monkeypatch):
    monkeypatch.setenv("GSDB_HOME", str(tmp_path / "state"))
    monkeypatch.setenv("GSDB_KB_DIR", str(tmp_path / "no-kb"))
    spec = importlib.util.spec_from_file_location("diagnose_cli_ago_combo", SCRIPT)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    monkeypatch.setattr(mod, "_resolve_runner_and_key", lambda *_a, **_kw: (object(), "inst", PROFILE))
    monkeypatch.setattr(reltime, "local_now", lambda tz, now=None: {DB_TZ: NOW}[tz])
    return mod


def test_diagnose_triage_accepts_combined_times(tmp_path, monkeypatch):
    cli, seen = _cli(tmp_path, monkeypatch), {}

    def collect(_runner, **kw):
        seen.update(kw)
        raise RuntimeError("采集到此为止")

    monkeypatch.setattr(cli.tpack, "collect_triage", collect)
    with pytest.raises(RuntimeError):
        cli.main(["triage", "--query", "那段时间为什么慢", "--begin-time", "2h5m-ago", "--end-time", "1h55m-ago"])
    assert (seen["begin_time"], seen["end_time"]) == ("2030-04-02 09:55:00", "2030-04-02 10:05:00")


def test_diagnose_triage_bad_time_exits_2_with_the_forms_and_the_leave_out_hint(tmp_path, monkeypatch, capsys):
    cli = _cli(tmp_path, monkeypatch)
    monkeypatch.setattr(cli.tpack, "collect_triage", lambda *_a, **_kw: pytest.fail("写错的时间不该去采集"))
    assert cli.main(["triage", "--begin-time", "50m2h-ago"]) == 2
    err = capsys.readouterr().err
    assert err.startswith("error: --begin-time「50m2h-ago」看不懂")
    assert "1h30m-ago" in err and "YYYY-MM-DD HH:MM" in err and reltime.OMIT_HINT in err
