"""排行排除系统 SQL 的三处补充(common/syssql.py + common/syscommit.py,Top SQL 调用)。

机制:
  ① 事务提交(COMMIT / END)默认当会话与事务控制排除;同步提交变慢时它才是元凶。调用方传 CommitCheck 时,
     平均耗时过慢提交门槛的照常入榜(promoted),其余排除但在表尾那行点名条数 / 合计 / 平均。
  ② 「另有 N 条系统 SQL」原来只数到榜满为止,条数随 --limit 变;count_all 时数完取到的全部行,并写明「取到的前 M 条里」。
  ③ 审计那一句原来只按占比判;时段榜给了窗口长度时,平均半个会话以上一直在查审计日志也要说。
不传新参数的调用方(健康检查、WDR、慢 SQL)行为不变。语句、编号、数值都是虚构的。
"""
from __future__ import annotations

import pathlib
import sys
from typing import NamedTuple

_ROOT = pathlib.Path(__file__).resolve().parents[1]
sys.path.insert(0, str(_ROOT))

from common import syscommit, syssql  # noqa: E402


class Row(NamedTuple):
    sql_id: str
    query: str
    total_sec: float
    avg_ms: float = 1.0
    calls: int = 100


def run(rows, want=10, **kw):
    return syssql.screen(rows, want=want, sql_id=lambda r: r.sql_id, text=lambda r: r.query,
                         seconds=lambda r: r.total_sec, **kw)


CHECK = syscommit.CommitCheck(avg_ms=lambda r: r.avg_ms, calls=lambda r: r.calls)
BIZ = [Row("11", "select * from app.orders where id = ?", 50.0), Row("12", "update app.stock set n = n - ?", 40.0),
       Row("13", "insert into app.audit_trail values (?)", 30.0)]


def test_commit_statements_are_recognised_but_anonymous_blocks_are_not():
    for text in ("COMMIT", "commit;", " END ", "end transaction;", "/* pool */ commit work"):
        assert syscommit.is_commit(text), text
    for text in ("BEGIN update app.t set a = 1; END;", "commit_log", "select commit from app.t", "ROLLBACK"):
        assert not syscommit.is_commit(text), text


def test_a_slow_commit_stays_on_the_board_and_is_not_counted_as_system_sql():
    rows = [Row("21", "COMMIT", 900.0, avg_ms=45.0, calls=20000)] + BIZ
    sc = run(rows, commit=CHECK)
    assert [r.sql_id for r in sc.kept] == ["21", "11", "12", "13"]
    assert sc.promoted_ids == ("21",)
    assert not sc.excluded_ids
    assert "慢提交门槛" in syscommit.promoted_note("#1")
    assert sc.as_dict()["commit"]["note"].startswith("事务提交(COMMIT / END)默认按会话与事务控制排除;sql_id 21 的平均耗时")


def test_a_normal_commit_is_excluded_but_named_in_the_footer():
    rows = [Row("21", "COMMIT", 60.0, avg_ms=2.0, calls=30000)] + BIZ
    sc = run(rows, commit=CHECK)
    assert sc.excluded_ids == ["21"]
    assert "其中事务提交 1 条、合计 60 秒、平均 2.0 ms" in sc.footer()
    assert sc.as_dict()["commit"]["count"] == 1


def test_a_few_slow_commits_of_big_transactions_do_not_count_as_a_slow_commit_mechanism():
    assert not syscommit.is_slow(500.0, syscommit.COMMIT_MIN_CALLS - 1)
    assert not syscommit.is_slow(None, 10000)
    assert syscommit.is_slow(syscommit.COMMIT_SLOW_AVG_MS, syscommit.COMMIT_MIN_CALLS)


def test_without_a_commit_check_the_footer_is_unchanged():
    rows = [Row("21", "COMMIT", 60.0, avg_ms=45.0, calls=30000)] + BIZ
    sc = run(rows)
    assert sc.footer() == "另有 1 条系统 SQL 未列入(合计 60 秒)"
    assert not sc.promoted_ids


def interleaved():
    out = []
    for i in range(6):
        out.append(Row("3%d" % i, "select * from app.t%d where id = ?" % i, 100.0 - i))
        out.append(Row("4%d" % i, "select * from pg_stat_activity", 5.0))
    return out


def test_count_all_counts_every_fetched_row_whatever_the_board_length():
    rows = interleaved()
    short, long_ = run(rows, want=2, count_all=True), run(rows, want=5, count_all=True)
    assert len(short.kept) == 2 and len(long_.kept) == 5
    assert len(short.excluded_ids) == len(long_.excluded_ids) == 6
    assert short.footer().startswith("取到的前 12 条里另有 6 条系统 SQL 未列入")


def test_without_count_all_the_count_still_stops_at_the_board_tail():
    sc = run(interleaved(), want=2)
    assert len(sc.excluded_ids) == 1
    assert sc.footer().startswith("另有 1 条")


def test_rows_after_the_board_is_full_get_only_a_few_full_text_lookups():
    asked = []

    def full_text(sid):
        asked.append(sid)
        return None

    cut = "select a.x, b.y from pg_class a join"     # 截断、只看得到系统对象
    n = syssql.TAIL_MAX_LOOKUPS + 5
    rows = [Row("51", "select * from app.t where id = ?", 9.0)] + [Row("6%02d" % i, cut, 1.0) for i in range(n)]
    sc = syssql.screen(rows, want=1, sql_id=lambda r: r.sql_id, text=lambda r: r.query, shown_chars=len(cut),
                       full_text=full_text, seconds=lambda r: r.total_sec, count_all=True)
    assert len(asked) == syssql.TAIL_MAX_LOOKUPS
    assert len(sc.excluded_ids) == n


# 审计平台的查询:正文前 80 字只有列名,看不到审计函数,要补全文才认得出
AUDIT_FULL = "select " + ", ".join("col_%02d" % i for i in range(16)) + " from pg_query_audit($1, $2)"
AUDIT_CUT = AUDIT_FULL[:80]


def cut_rows():
    return [Row("91", "select * from app.a where k = ?", 900.0), Row("92", "select * from app.b where k = ?", 800.0),
            Row("93", AUDIT_CUT, 700.0), Row("94", "select * from app.c where k = ?", 600.0)]


def screen_cut(rows, want, cache):
    return syssql.screen(rows, want=want, sql_id=lambda r: r.sql_id, text=lambda r: r.query, shown_chars=80,
                         full_text={"93": AUDIT_FULL}.get, seconds=lambda r: r.total_sec, cache=cache,
                         count_all=True, span_seconds=3600.0)


def test_a_truncated_audit_query_past_the_board_is_still_counted_on_the_first_run():
    short = screen_cut(cut_rows(), 1, syssql.VerdictCache(None))
    long_ = screen_cut(cut_rows(), 3, syssql.VerdictCache(None))
    assert short.excluded_ids == long_.excluded_ids == ["93"]
    assert short.audit_count == long_.audit_count == 1
    assert short.audit_note() == long_.audit_note() != ""


def test_a_cache_hit_still_knows_the_row_is_an_audit_query(tmp_path):
    path = tmp_path / syssql.CACHE_NAME
    first = screen_cut(cut_rows(), 3, syssql.VerdictCache(path))
    again = syssql.screen(cut_rows(), want=3, sql_id=lambda r: r.sql_id, text=lambda r: r.query, shown_chars=80,
                          full_text=None, seconds=lambda r: r.total_sec, cache=syssql.VerdictCache(path),
                          count_all=True, span_seconds=3600.0)
    assert again.lookups == 0
    assert again.audit_funcs == first.audit_funcs == ("pg_query_audit",)
    assert again.audit_note() == first.audit_note()


def test_an_old_cache_file_without_kinds_still_loads(tmp_path):
    path = tmp_path / syssql.CACHE_NAME
    path.write_text('{"version": 2, "verdicts": {"93": "system"}}', encoding="utf-8")
    cache = syssql.VerdictCache(path)
    assert cache.get("93") == syssql.SYSTEM and cache.kind("93") == ()


def audit_rows():
    return [Row("71", "select * from pg_query_audit(?, ?)", 3000.0)] + [
        Row("8%d" % i, "select * from app.big%d where k = ?" % i, 30000.0) for i in range(10)]


def test_audit_note_is_also_given_when_half_a_session_keeps_querying_audit_logs_in_the_window():
    sc = run(audit_rows(), want=10, count_all=True, span_seconds=3600.0)
    assert sc.audit_share() < syssql.AUDIT_NOTE_SHARE
    note = sc.audit_note()
    assert "可请审计平台缩小查询时间范围" in note
    assert "相当于窗口内平均 0.8 个会话一直在查审计日志" in note


def test_without_a_window_length_a_small_audit_share_stays_silent():
    assert run(audit_rows(), want=10, count_all=True).audit_note() == ""
