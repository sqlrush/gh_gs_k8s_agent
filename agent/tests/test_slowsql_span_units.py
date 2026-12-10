"""慢 SQL 的时段参数与其他技能同名同格式(1.6.1 r2)。

lockwait、topsql 的时段参数都叫 `--from` / `--to`,格式 'YYYY-MM-DD HH:MM'(或带秒);慢 SQL 原先只有
`--begin_time`,按别的技能的习惯传 `--from` 直接 unrecognized arguments、白费一轮。现在:
  · `--from` / `--to` 与它们同名同格式;`--begin_time` 保留为 `--from` 的别名(老命令照跑);
  · 格式不对、起点晚于终点:说清楚哪里不对,退出码 2,不连库;
  · 白名单脚本 slowsql.slow_sql 只有起点参数、取回的行也没有执行时间(累计视图),`--to` 筛不了行 ——
    照常出榜,并写明结束时间没用上、要看时段增量该走 Top SQL 的 --from/--to。
"""
from __future__ import annotations

import json
import pathlib
import sys
from datetime import datetime, timedelta

import pytest

_ROOT = pathlib.Path(__file__).resolve().parents[1]
sys.path.insert(0, str(_ROOT))
sys.path.insert(0, str(_ROOT / "skills" / "gaussdb-slowsql" / "scripts"))
for _m in ("slowsql", "render"):
    sys.modules.pop(_m, None)

import slowsql  # noqa: E402


@pytest.fixture(autouse=True)
def _state_dir(monkeypatch, tmp_path):
    monkeypatch.setenv("GSDB_HOME", str(tmp_path / "gdaa"))


class _Runner:
    def __init__(self):
        self.calls = []

    def run(self, script, values=None):
        self.calls.append((script, dict(values or {})))
        if script == slowsql.SLOW_SQL_SCRIPT:
            return [{"unique_sql_id": "11", "query": "SELECT * FROM app.t_order WHERE id = 1", "calls": "4",
                     "avg_ms": "2500", "total_sec": "10.0", "cpu_sec": "1.0", "rows": "4"}]
        return []


def _main(monkeypatch, argv):
    """跑 main;返回 (退出码, runner 或 None)。runner 为 None 表示没走到连库那一步。"""
    made = []

    def _for_conn(conn, timeout=None):
        made.append(_Runner())
        return made[-1]

    monkeypatch.setattr(slowsql.access, "for_conn", _for_conn)
    monkeypatch.setattr(slowsql.cli, "apply_session_arg", lambda args: None)
    code = slowsql.main(["-c", "x"] + argv)
    return code, (made[0] if made else None)


def _begin_param(runner):
    return [v for s, v in runner.calls if s == slowsql.SLOW_SQL_SCRIPT][0]["begin_time"]


# ---------------------------------------------------------------- 参数名与格式

@pytest.mark.parametrize("given,sent", [
    ("2026-01-02 03:04", "2026-01-02 03:04:00"),              # 与 lockwait / topsql 同一个写法
    ("2026-01-02 03:04:05", "2026-01-02 03:04:05"),           # 带秒
    ("2026-01-02T03:04", "2026-01-02 03:04:00"),
])
def test_from_is_accepted_and_sent_as_the_start_parameter(monkeypatch, given, sent):
    code, runner = _main(monkeypatch, ["--from", given])
    assert code == 0
    assert _begin_param(runner) == sent, "白名单参数只认 YYYY-MM-DD HH:MM:SS"


def test_begin_time_still_works_as_an_alias_of_from(monkeypatch):
    code, runner = _main(monkeypatch, ["--begin_time", "2026-01-02 03:04"])
    assert code == 0 and _begin_param(runner) == "2026-01-02 03:04:00"


def test_without_from_the_start_is_seven_days_ago(monkeypatch):
    before = datetime.now() - timedelta(days=7)
    code, runner = _main(monkeypatch, [])
    after = datetime.now() - timedelta(days=7)
    sent = datetime.strptime(_begin_param(runner), "%Y-%m-%d %H:%M:%S")
    assert code == 0 and before - timedelta(seconds=1) <= sent <= after


def test_help_lists_from_to_and_the_old_name(capsys):
    with pytest.raises(SystemExit):
        slowsql.build_parser().parse_args(["--help"])
    out = capsys.readouterr().out
    assert "--from" in out and "--to" in out and "--begin_time" in out
    assert "YYYY-MM-DD HH:MM" in out


@pytest.mark.parametrize("argv,word", [
    (["--from", "2026/01/02 03:04"], "--from"),
    (["--from", "昨天"], "--from"),
    (["--to", "2026-01-02 25:00"], "--to"),
    (["--begin_time", "abc"], "--from"),
])
def test_a_bad_time_is_refused_with_exit_2_before_connecting(monkeypatch, capsys, argv, word):
    code, runner = _main(monkeypatch, argv)
    err = capsys.readouterr().err
    assert code == 2 and runner is None, "格式不对不连库"
    assert err.startswith("error: ") and word in err and "YYYY-MM-DD HH:MM" in err


def test_from_later_than_to_is_refused_with_exit_2(monkeypatch, capsys):
    code, runner = _main(monkeypatch, ["--from", "2026-01-02 05:00", "--to", "2026-01-02 04:00"])
    err = capsys.readouterr().err
    assert code == 2 and runner is None
    assert "晚于" in err and "2026-01-02 05:00" in err and "2026-01-02 04:00" in err


def test_to_before_the_default_start_says_to_give_from(monkeypatch, capsys):
    """只给 --to、又早于默认起点(7 天前):说清默认起点是什么、要同时给 --from。"""
    old = (datetime.now() - timedelta(days=30)).strftime("%Y-%m-%d %H:%M")
    code, runner = _main(monkeypatch, ["--to", old])
    err = capsys.readouterr().err
    assert code == 2 and runner is None
    assert "--from" in err and "7 天" in err


# ---------------------------------------------------------------- --to 用不上时如实说

def test_to_keeps_the_list_and_says_the_end_could_not_be_applied(monkeypatch, capsys):
    code, runner = _main(monkeypatch, ["--from", "2026-01-02 03:00", "--to", "2026-01-02 04:00"])
    out = capsys.readouterr().out
    assert code == 0 and "| 11 |" in out, "照常出榜"
    tail = out[out.index("| 11 |"):]
    assert "> " in tail and "2026-01-02 04:00" in tail and "gaussdb-topsql" in tail
    assert "--from" in tail and "--to" in tail, "给出 Top SQL 时段增量的写法"
    assert set(_begin_param(runner) for _ in [0]) == {"2026-01-02 03:00:00"}
    assert all("end_time" not in v for _, v in runner.calls), "不给白名单塞它没有的参数"


def test_to_note_goes_to_stderr_in_json(monkeypatch, capsys):
    code, _ = _main(monkeypatch, ["--to", datetime.now().strftime("%Y-%m-%d %H:%M"), "--format", "json"])
    cap = capsys.readouterr()
    assert code == 0 and [r["sql_id"] for r in json.loads(cap.out)] == ["11"], "stdout 仍是行列表"
    assert "gaussdb-topsql" in cap.err


def test_without_to_there_is_no_end_time_note(monkeypatch, capsys):
    code, _ = _main(monkeypatch, ["--from", "2026-01-02 03:00"])
    out = capsys.readouterr().out
    assert code == 0 and "gaussdb-topsql" not in out


def test_resolve_span_is_pure():
    now = datetime(2026, 1, 9, 12, 0, 0)
    assert slowsql.resolve_span("", "", now) == ("2026-01-02 12:00:00", "")
    assert slowsql.resolve_span("2026-01-08 10:00", "2026-01-08 11:00:30", now) == (
        "2026-01-08 10:00:00", "2026-01-08 11:00:30")
    with pytest.raises(ValueError):
        slowsql.resolve_span("2026-01-08 11:00", "2026-01-08 10:00", now)


def test_default_start_counts_back_from_the_database_clock(monkeypatch):
    """不给 --from:默认起点按登录时记下的库钟点偏移往前推 7 天(容器与库常不在同一时区),不新增调用;
    档案里没有偏移时退回本机时间。"""
    utc = datetime(2026, 1, 9, 4, 0, 0)
    monkeypatch.setattr(slowsql.dbclock, "utc_now", lambda: utc)
    monkeypatch.setattr(slowsql.dbclock, "offset_for", lambda instance=None: timedelta(hours=8))
    assert slowsql.default_now() == datetime(2026, 1, 9, 12, 0, 0)
    code, runner = _main(monkeypatch, [])
    assert code == 0 and _begin_param(runner) == "2026-01-02 12:00:00"
    assert [s for s, _v in runner.calls].count(slowsql.SLOW_SQL_SCRIPT) == 1          # 没为钟点多取数
    monkeypatch.setattr(slowsql.dbclock, "offset_for", lambda instance=None: None)
    assert abs((slowsql.default_now() - datetime.now()).total_seconds()) < 5
    code, runner = _main(monkeypatch, ["--from", "2026-01-05 08:00"])                   # 给了 --from 就照用
    assert _begin_param(runner) == "2026-01-05 08:00:00"
