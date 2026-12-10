"""Top SQL 榜上的事务提交(COMMIT / END):照常入榜时说清楚为什么在榜上、该往哪里查(纯函数 + 假行,不连库)。

机制:同步提交变慢时,COMMIT 的总耗时几乎全是等待(写日志落盘、等同步备回确认),等待占比接近 100%。
原来「等待占比 ≥ 80%」的行一律指去 gaussdb-lockwait —— 那里找不到它们。现在:
  · 事务提交行单独一句,指去 gaussdb-health 的复制维度与 gaussdb-waitevent 的日志写入类等待;
  · 别的等待重的行照旧指去 gaussdb-lockwait;
  · 慢提交被筛子留在榜上时,榜尾另有一句要转述的说明,按榜上位置(#n)点名。
语句、编号、数值都是虚构的。
"""
from __future__ import annotations

import pathlib
import sys

_ROOT = pathlib.Path(__file__).resolve().parents[1]
_SCRIPTS = _ROOT / "skills" / "gaussdb-topsql" / "scripts"
for _m in ("delta", "render", "topsql", "span", "waits"):
    sys.modules.pop(_m, None)
sys.path.insert(0, str(_SCRIPTS))
sys.path.insert(0, str(_ROOT))

import delta as D  # noqa: E402
import topsql  # noqa: E402
import waits  # noqa: E402


def row(sid, query, calls, total, self_s):
    return D.DeltaRow(sid, query, calls, total, total * 1000.0 / calls, None, False, self_s, self_s)


COMMIT = row("901", "COMMIT", 40000, 1600.0, 4.0)                              # 平均 40 ms,几乎全在等
LOCKED = row("902", "update app.ledger set amt = amt + ? where id = ?", 300, 900.0, 3.0)
BUSY = row("903", "select * from app.items where cat = ?", 5000, 500.0, 450.0)
PING = row("904", "select * from pg_stat_activity", 9000, 80.0, 70.0)


def test_a_commit_row_that_is_all_waiting_is_not_sent_to_lockwait():
    note = waits.board_note([COMMIT, BUSY], "time")
    assert "#1 是事务提交" in note
    assert "gaussdb-health 的复制维度" in note and "gaussdb-waitevent" in note
    assert "要看是谁挡的用 gaussdb-lockwait" not in note


def test_other_rows_that_wait_are_still_sent_to_lockwait():
    note = waits.board_note([COMMIT, LOCKED, BUSY], "time")
    assert "#1 是事务提交" in note
    assert "#2 的耗时有 80% 以上不是 CPU" in note and "gaussdb-lockwait" in note
    assert "#1、#2" not in note


def test_no_commit_sentence_when_the_board_has_no_commit():
    assert "事务提交" not in waits.board_note([LOCKED, BUSY], "time")


def test_the_promoted_commit_is_named_by_its_position_on_the_board():
    system_sql = {"note": "", "commit": {"promoted": ["901"]}}
    lines = topsql._tail_lines(system_sql, [BUSY, COMMIT])
    assert len(lines) == 1 and lines[0].startswith("事务提交(COMMIT / END)默认按会话与事务控制排除;#2 的平均耗时")


def test_old_payload_without_commit_block_gives_the_old_lines():
    assert topsql._tail_lines({"note": "另有 1 条系统 SQL 未列入(合计 5 秒)"}) == ["另有 1 条系统 SQL 未列入(合计 5 秒)"]
    assert topsql._tail_lines(None) == []


def test_topsql_screener_keeps_a_slow_commit_and_counts_every_fetched_row(tmp_path, monkeypatch):
    monkeypatch.setenv("GSDB_HOME", str(tmp_path))
    screen = topsql._screener(runner=None, include_system=False, span_s=3600.0)
    rows = [COMMIT, PING, LOCKED, BUSY]
    short, long_ = screen(rows, 1), screen(rows, 3)
    assert [r.sql_id for r in short.kept] == ["901"] and short.promoted_ids == ("901",)
    assert [r.sql_id for r in long_.kept] == ["901", "902", "903"]
    assert short.footer() == long_.footer()
    assert short.footer().startswith("取到的前 4 条里另有 1 条系统 SQL 未列入")


def test_include_system_still_turns_screening_off():
    assert topsql._screener(runner=None, include_system=True) is None
