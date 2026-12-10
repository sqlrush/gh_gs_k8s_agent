"""WDR Top SQL:窗口内新出现的语句成批时,表后说明补示例 sql_id,并按去掉常量后的写法点出「同一写法 N 条」。

新语句单条多半排不进 Top 表,只看 WDR 的人拿不到一个 sql_id 去取全文。条数够 NEW_EXAMPLES_MIN 时补
「示例(按窗口耗时取前 3 条)」;去掉常量后同一写法够多时写「同一写法 N 条」—— 拼常量造成的成批新语句一眼可见。
只用已经取到的行,不多发查询。本文件的 sql_id、表名、数值都是虚构的。
"""
from __future__ import annotations

import json
import pathlib
import sys

_ROOT = pathlib.Path(__file__).resolve().parents[1]
_SCRIPTS = _ROOT / "skills" / "gaussdb-wdr" / "scripts"

for _m in ("model", "thresholds", "util", "collectors", "report", "native", "snaps", "interp", "recheck",
           "finalreport", "kbrefs", "appendix", "mdreport", "render", "ansi", "wdr_newsql"):
    sys.modules.pop(_m, None)
sys.path.insert(0, str(_SCRIPTS))
sys.path.insert(0, str(_ROOT))

import collectors as C                                   # noqa: E402
import thresholds                                        # noqa: E402
import wdr_newsql as N                                   # noqa: E402
from model import Options                                # noqa: E402

BEGIN, END = 300, 301


def stmt(sid, elapsed_s):
    return {"window_status": "measured", "sid": sid, "query": "select * from t_demo where k = ?", "calls": "10",
            "elapsed_us": str(int(elapsed_s * 1e6)), "cpu_us": str(int(elapsed_s * 5e5)), "spill_kb": "0",
            "phys_blocks": "7"}


def gap(sid):
    """wdr.top_sql 返回的缺起点语句(end_only):有它才会去取起点、终点的累计值。"""
    return {"window_status": "end_only", "sid": sid, "query": "", "calls": "", "elapsed_us": "", "cpu_us": "",
            "spill_kb": "", "phys_blocks": "", "end_elapsed_us": "1000000"}


def snap(sid, total_s, query="q", users=()):
    row = {"unique_sql_id": sid, "query": query, "calls": "1", "total_sec": "%.2f" % total_s,
           "cpu_sec": "%.2f" % (total_s / 2)}
    if users:
        row["participant_counters"] = json.dumps([["dn_1", u, 1, 1000, 1, 500, 0] for u in users])
    return row


class Runner:
    def __init__(self, top_rows, snaps):
        self.top_rows, self.snaps, self.calls = top_rows, snaps, []

    def run(self, name, params=None):
        self.calls.append(name)
        if name == "wdr.top_sql":
            return self.top_rows
        if name == "topsql.snap_statement":
            return self.snaps.get(params["snap"])
        raise AssertionError("测试没给 %s 的返回值" % name)


def _opt():
    o = Options(begin=BEGIN, end=END, top=10, thresholds=thresholds.default_thresholds())
    o.db_time_us = 2000 * 1_000_000
    return o


def _literal_batch(n, start=1000, users=()):
    """n 条拼了常量的新语句:同一写法、取值各不相同;耗时依次递减(第一条最大)。"""
    return [snap(str(start + i), 5.0 - i * 0.01,
                 query="select name from t_demo_user where id = %d and tag = 'v%d'" % (7000 + i, i), users=users)
            for i in range(n)]


def _collect(new_rows, extra_end=()):
    r = Runner([stmt("1", 300), gap(new_rows[-1]["unique_sql_id"])],
               {BEGIN: [snap("1", 9000)], END: [snap("1", 9300), *new_rows, *extra_end]})
    return C.collect_topsql(r, _opt()), r


def test_many_new_statements_get_three_examples_by_window_time():
    d, r = _collect(_literal_batch(N.NEW_EXAMPLES_MIN))
    assert "其中 %d 条起点快照里没有、窗口内才出现" % N.NEW_EXAMPLES_MIN in d.footer
    assert "示例（按窗口耗时取前 3 条）：1000、1001、1002。" in d.footer
    assert r.calls.count("topsql.snap_statement") == 2          # 不多发查询


def test_the_same_shape_is_pointed_out_as_one_group():
    d, _ = _collect(_literal_batch(N.NEW_EXAMPLES_MIN))
    assert "同一写法 %d 条（如 sql_id 1000）" % N.NEW_EXAMPLES_MIN in d.footer
    assert "把常量直接拼进了语句" in d.footer
    assert d.notes["new_in_window"]["same_shape"] == [{"count": N.NEW_EXAMPLES_MIN, "sql_id": "1000", "accounts": []}]


def test_below_the_threshold_there_are_no_examples():
    d, _ = _collect(_literal_batch(N.NEW_EXAMPLES_MIN - 1))
    assert "示例（" not in d.footer and "同一写法" not in d.footer
    assert "same_shape" not in d.notes["new_in_window"]


def test_distinct_statements_get_examples_but_no_group():
    rows = [snap(str(2000 + i), 3.0 - i * 0.01, query="select c%d from t_demo_%d" % (i, i))
            for i in range(N.NEW_EXAMPLES_MIN)]
    d, _ = _collect(rows)
    assert "示例（按窗口耗时取前 3 条）：2000、2001、2002。" in d.footer and "同一写法" not in d.footer


def test_shape_drops_constants_and_folds_in_lists():
    a = N.shape("SELECT * FROM t_demo WHERE id IN (1, 2, 3) AND s = 'x''y'")
    b = N.shape("select *  from t_demo where id in (42) and s = 'zz'")
    assert a == b == "select * from t_demo where id in (?) and s = ?"
    assert N.shape("select col1 from t2 where k = $1") == "select col1 from t2 where k = ?"


def test_small_groups_and_textless_rows_are_not_grouped():
    items = tuple((str(i), "select ? from t_demo where k = %d" % i, 1, 100 - i, None, None, None)
                  for i in range(N.SHAPE_GROUP_MIN - 1))
    items += tuple((str(50 + i), "", 1, 10, None, None, None) for i in range(N.SHAPE_GROUP_MIN))
    assert N.shape_groups(items) == ()


def test_at_most_two_groups_largest_first():
    def batch(table, n, base):
        return tuple((str(base + i), "select * from %s where k = %d" % (table, i), 1, 100 - i, None, None, None)
                     for i in range(n))
    items = batch("t_a", 5, 100) + batch("t_b", 9, 200) + batch("t_c", 6, 300)
    assert [(g.count, g.sql_id) for g in N.shape_groups(items)] == [(9, "200"), (6, "300")]


_LONG = ("SELECT a.c1, a.c2, b.c3, b.c4 FROM t_demo_a a JOIN t_demo_b b ON b.k = a.k JOIN t_demo_c c ON c.k = b.k "
         "WHERE a.id IN (%d, %d) AND c.flag = '%d'")


def test_texts_cut_at_different_lengths_still_form_one_group():
    """一个来源只留前 80 个字符、另一个留得长:去掉常量后短的是长的开头,算同一写法。"""
    full = tuple((str(100 + i), _LONG % (i, i + 1, i % 2), 1, 100 - i, None, None, None) for i in range(6))
    cut = tuple((str(200 + i), (_LONG % (i, i + 1, 0))[:80], 1, 50 - i, None, None, None) for i in range(9))
    groups = N.shape_groups(full + cut)
    assert [(g.count, g.sql_id) for g in groups] == [(15, "100")]


def test_a_short_complete_statement_is_not_merged_into_a_longer_one():
    short = tuple((str(100 + i), "select c1 from t_demo where k = %d" % i, 1, 100 - i, None, None, None)
                  for i in range(5))
    longer = tuple((str(200 + i), "select c1 from t_demo where k = %d and j = %d" % (i, i), 1, 50 - i,
                    None, None, None) for i in range(5))
    assert len(N.shape("select c1 from t_demo where k = 1")) < N.SHAPE_PREFIX_MIN
    assert [(g.count, g.sql_id) for g in N.shape_groups(short + longer)] == [(5, "100"), (5, "200")]


def test_the_executing_account_is_named_per_group():
    d, _ = _collect(_literal_batch(N.NEW_EXAMPLES_MIN, users=("app_demo",)))
    assert "同一写法 %d 条（如 sql_id 1000，账号 app_demo）" % N.NEW_EXAMPLES_MIN in d.footer
    assert d.notes["new_in_window"]["same_shape"][0]["accounts"] == ["app_demo"]


def test_many_accounts_are_capped_with_a_count():
    users = {"1": ("u1", "u2"), "2": ("u3",), "3": ("u2", "u4")}
    items = tuple((sid, "select * from t_demo where k = %s" % sid, 1, 10, None, None, None) for sid in "123")
    items += tuple((str(10 + i), "select * from t_demo where k = %d" % i, 1, 5, None, None, None) for i in range(3))
    group = N.shape_groups(items, users)[0]
    assert group.accounts == ("u1", "u2", "u3", "u4")
    assert N._group_text(group) == "同一写法 6 条（如 sql_id 1，账号 u1、u2、u3 等 4 个）"


def test_unreadable_participant_counters_give_no_account():
    assert N._users({"participant_counters": "not json"}) == ()
    assert N._users({"participant_counters": json.dumps([["dn_1", None, 1], ["dn_2", "", 2]])}) == ()
    assert N._users({}) == ()


def test_distinct_long_statements_of_different_lengths_are_not_grouped():
    """前缀合并只并「短的正好是长的开头」的;各不相同的长语句(长短不一)不会被误归成一组。"""
    items = tuple((str(300 + i), "select col_a, col_b, col_c, col_d from t_demo_table_%02d where k = %d%s"
                   % (i, i, " and j = 1" * (i % 3)), 1, 100 - i, None, None, None) for i in range(N.NEW_EXAMPLES_MIN))
    assert all(len(N.shape(it[1])) >= N.SHAPE_PREFIX_MIN for it in items)
    assert N.shape_groups(items) == ()
    assert "同一写法" not in N.examples_text(items)
