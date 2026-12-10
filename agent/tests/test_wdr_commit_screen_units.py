"""WDR Top SQL 过 syssql.screen 时与 Top SQL 技能同一口径(评测试跑发现)。

  · 系统 SQL 按取到的全部行数数,表尾写「取到的前 M 条里另有 N 条」,条数不随取多少行变;
  · 事务提交(COMMIT / END)平均耗时过慢提交门槛且次数够多时照常入榜,表尾说明为什么在榜上、往哪里查(不是锁);
  · 没过门槛的提交照旧排除,在表尾那行里单独点名。
本文件的数值都是虚构的。
"""
from __future__ import annotations

import pathlib
import sys
from types import SimpleNamespace

_ROOT = pathlib.Path(__file__).resolve().parents[1]
_SCRIPTS = _ROOT / "skills" / "gaussdb-wdr" / "scripts"

for _m in ("model", "thresholds", "util", "wdr_topsql"):
    sys.modules.pop(_m, None)
sys.path.insert(0, str(_SCRIPTS))
sys.path.insert(0, str(_ROOT))

import wdr_topsql as T                                   # noqa: E402
from common import syscommit, syssql                     # noqa: E402

BUSINESS = "select k, v from t_demo where k = ?"


def row(sid, query, calls, elapsed_s):
    """(sql_id, query, calls, elapsed_us, cpu_us, spill_kb, phys_blocks),与 statement_rows 的形状一致。"""
    return (sid, query, calls, int(elapsed_s * 1e6), 0, 0, 0)


def screen(rows, window_s=3600):
    opt = SimpleNamespace(window_s=window_s)
    return syssql.screen(rows, sql_id=lambda it: it[0], text=lambda it: it[1],
                         seconds=lambda it: it[3] / 1e6, **T.screen_options(opt))


def test_options_match_the_topsql_skill():
    opts = T.screen_options(SimpleNamespace(window_s=1800))
    assert opts["count_all"] is True and opts["span_seconds"] == 1800.0
    assert isinstance(opts["commit"], syscommit.CommitCheck)


def test_missing_window_length_does_not_break_the_options():
    assert T.screen_options(SimpleNamespace())["span_seconds"] == 0.0


def test_commit_average_comes_from_elapsed_over_calls():
    assert T._commit_avg_ms(row("c1", "COMMIT", 200, 10.0)) == 50.0
    assert T._commit_avg_ms(row("c1", "COMMIT", 0, 10.0)) is None
    assert T._commit_avg_ms(("c1", "COMMIT", 5, None, 0, 0, 0)) is None


def test_slow_commit_stays_on_the_board_and_points_away_from_lockwait():
    rows = [row("c1", "COMMIT", 1000, 80.0), row("b1", BUSINESS, 100, 30.0)]
    s = screen(rows)
    assert [it[0] for it in s.kept] == ["c1", "b1"]
    footer = T._topsql_footer(s, [], 0.5, db_time_us=0)
    assert "c1" in footer and "慢提交门槛" in footer
    assert "gaussdb-health 的复制维度" in footer and "gaussdb-waitevent" in footer
    assert "不是被锁挡住" in footer


def test_fast_commit_is_excluded_and_named_in_the_footer():
    rows = [row("b1", BUSINESS, 100, 30.0), row("c1", "COMMIT", 1000, 1.0)]
    s = screen(rows)
    assert [it[0] for it in s.kept] == ["b1"]
    footer = T._topsql_footer(s, [], 0.5, db_time_us=0)
    assert "取到的前 2 条里另有 1 条系统 SQL 未列入" in footer
    assert "其中事务提交 1 条" in footer
    assert "慢提交门槛" not in footer


def test_system_sql_count_does_not_depend_on_how_many_rows_are_shown():
    rows = [row("b%d" % i, BUSINESS + " -- %d" % i, 10, 50.0 - i) for i in range(5)]
    rows += [row("s%d" % i, "SET search_path TO public", 10, 1.0) for i in range(3)]
    s = screen(rows)
    assert len(s.excluded_ids) == 3 and len(s.kept) == 5
    assert "取到的前 8 条里另有 3 条" in s.footer()


def test_no_commit_lines_without_a_promoted_commit():
    s = screen([row("b1", BUSINESS, 10, 5.0)])
    assert T._commit_lines(s) == ()
    assert T._topsql_footer(s, [], 0.5) == ""
