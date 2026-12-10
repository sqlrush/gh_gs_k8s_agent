"""按 SQL 文本调优时自动找 sql_id(sqlidfind)。

起因:按文本调优(--sql-stdin)时报告只说「没有 sql_id,现状与趋势暂不可得」,模型就此停下,没去查 sql_id,
现状、趋势和计划变化都没看。现在按文本调优时先用已注册的语句清单(health.slow_sql,正文截到 180 字)
按归一化文本(常量、绑定参数、大小写、空白、注释、末尾分号都不计)找 unique_sql_id:
唯一匹配就带上现状、趋势和计划变化;找不到、有多条或取数失败时,报告里给出可以直接执行的取 id 命令。
"""
import ast
import pathlib
import re
import sys

_ROOT = pathlib.Path(__file__).resolve().parents[1]
sys.path.insert(0, str(_ROOT / "skills" / "gaussdb-sqltune" / "scripts"))
sys.path.insert(0, str(_ROOT))

import evidence  # noqa: E402
import placeholder  # noqa: E402
import sqlidfind  # noqa: E402
from common import access  # noqa: E402

LIST = "health.slow_sql"
ID_A, ID_B, ID_C = "1000000001", "-2000000002", "3000000003"

# 用户贴的文本(常量原样)与语句统计里的文本(绑定参数 $n、常量归一成 ?,空白压成一个空格)
PASTED = """SELECT o.order_no, o.amount, o.created
  FROM shop.t_order o   -- 订单列表
 WHERE o.cust_no = 'C0001'
   AND o.status IN ('PAID', 'SENT', 'DONE')
   AND o.created >= '2026-12-01'::date
 ORDER BY o.created DESC
 LIMIT 20;"""
LISTED = ("SELECT o.order_no, o.amount, o.created FROM shop.t_order o WHERE o.cust_no = $1 "
          "AND o.status IN ($2, $3) AND o.created >= $4::date ORDER BY o.created DESC LIMIT ?")
OTHER = "SELECT count(*) FROM shop.t_item WHERE sku = $1"

# 超过 180 字的语句:清单里只有前 180 字,要取全文核对
LONG_TAIL = " AND o.region IN (?, ?) ORDER BY o.created DESC LIMIT ?"
LONG = ("SELECT o.order_no, o.amount, o.created, o.updated, o.channel, o.region, o.cust_no, o.status "
        "FROM shop.t_order o JOIN shop.t_cust c ON c.cust_no = o.cust_no "
        "WHERE o.created >= $1 AND o.created < $2 AND c.level = $3" + LONG_TAIL)
LONG_PASTED = LONG.replace("$1", "'2026-12-01'").replace("$2", "'2026-12-08'").replace("$3", "'VIP'") \
    .replace("(?, ?)", "('E', 'W')").replace("LIMIT ?", "LIMIT 50")


def _row(sql_id, query, user="app", calls=100, avg_ms=12.5):
    return {"unique_sql_id": sql_id, "query": " ".join(query.split())[:180], "calls": calls,
            "avg_ms": avg_ms, "total_sec": 1.0, "cpu_sec": 0.5, "rows": 10, "user_name": user}


class FakeRunner:
    """health.slow_sql 给清单;sqlfetch 的两条脚本按 id 给全文(full 里没有的 id 两条都查不到)。"""

    def __init__(self, rows, full=None, fail=None, fetch_fail=False):
        self.rows, self.full, self.fail, self.fetch_fail = rows, full or {}, fail, fetch_fail
        self.calls = []

    def run(self, script, params):
        self.calls.append((script, dict(params)))
        if script == LIST:
            if self.fail:
                raise access.QueryError(self.fail)
            return self.rows[:params["limit"]]
        if script in ("sqltune.from_history", "sqltune.from_statement"):
            if self.fetch_fail:
                raise access.QueryError("permission denied for schema dbe_perf")
            text = self.full.get(str(params["sid"]))
            if script == "sqltune.from_history" or text is None:
                return []
            return [{"query": text, "user_name": "app"}]
        return []


# --- 归一化比对键 ----------------------------------------------------------------------

def test_match_key_ignores_constants_binds_case_whitespace_and_comments():
    assert sqlidfind.match_key(PASTED) == sqlidfind.match_key(LISTED)
    assert sqlidfind.match_key("select a from t where b = -1 and c = 'x''y'") == \
        sqlidfind.match_key("SELECT a /* 注释 */ FROM t WHERE b=? AND c = :1;")
    assert sqlidfind.match_key("SELECT a FROM t WHERE b = 1.5e3") == sqlidfind.match_key("select a from t where b = $1")


def test_match_key_keeps_what_changes_the_statement():
    key = sqlidfind.match_key
    assert key("SELECT a FROM t1 WHERE b = 1") != key("SELECT a FROM t2 WHERE b = 1")    # 标识符里的数字不算常量
    assert key("SELECT a FROM t WHERE b = 1") != key("SELECT a FROM t WHERE b > 1")
    assert key('SELECT "c1" FROM t') != key('SELECT "c2" FROM t')
    assert key("SELECT a FROM t WHERE b = 'x'") != key("SELECT a FROM t WHERE c = 'x'")


# --- 唯一匹配 --------------------------------------------------------------------------

def test_unique_match_in_the_statement_list_brings_back_the_id():
    runner = FakeRunner([_row(ID_B, OTHER), _row(ID_A, LISTED)])
    got = sqlidfind.locate(runner, PASTED)
    assert got.sql_id == ID_A and "唯一" in got.how
    script, params = runner.calls[0]
    assert script == LIST and params == {"threshold_ms": sqlidfind.ALL_STATEMENTS_MS, "limit": sqlidfind.LIST_LIMIT}
    assert sqlidfind.ALL_STATEMENTS_MS < 0          # 平均耗时 > 负数:清单不按耗时筛掉任何语句


def test_one_id_listed_under_several_accounts_counts_once():
    runner = FakeRunner([_row(ID_A, LISTED, user="app"), _row(ID_A, LISTED, user="batch")])
    assert sqlidfind.locate(runner, PASTED).sql_id == ID_A


def test_truncated_list_text_is_checked_against_the_full_text():
    other_tail = LONG.replace(LONG_TAIL, " AND o.region = ? LIMIT ?")
    runner = FakeRunner([_row(ID_B, other_tail), _row(ID_A, LONG)], full={ID_A: LONG, ID_B: other_tail})
    assert len(_row(ID_A, LONG)["query"]) == 180 and _row(ID_A, LONG)["query"] == _row(ID_B, other_tail)["query"]
    got = sqlidfind.locate(runner, LONG_PASTED)
    assert got.sql_id == ID_A and not got.commands


def test_truncated_text_that_cannot_be_checked_is_used_but_flagged():
    runner = FakeRunner([_row(ID_A, LONG)], fetch_fail=True)
    got = sqlidfind.locate(runner, LONG_PASTED)
    assert got.sql_id == ID_A and "未核对" in got.how
    assert any("sqlfetch.py" in c.cmd and ID_A in c.cmd for c in got.commands)


def test_full_text_is_fetched_for_at_most_three_candidates_the_rest_are_marked_unchecked():
    """补取全文有上限(分析类首诊有截止时间):最多取 3 条,超出的不逐条取,标「未核对」并给核对命令。"""
    assert sqlidfind.MAX_VERIFY == 3
    ids = ["10%d" % i for i in range(5)]
    texts = [LONG.replace(LONG_TAIL, " AND o.region = ? LIMIT %d" % i) for i in range(5)]
    runner = FakeRunner([_row(sid, t) for sid, t in zip(ids, texts)], full=dict(zip(ids, texts)))
    got = sqlidfind.locate(runner, LONG_PASTED)
    fetched = {str(p["sid"]) for s, p in runner.calls if s.startswith("sqltune.from_")}
    assert len(fetched) == 3
    assert got.sql_id == "" and {c.sql_id for c in got.candidates} == set(ids) - fetched
    assert all(not c.checked for c in got.candidates) and "未核对" in got.how
    md = sqlidfind.markdown(got)
    assert all("sqlfetch.py %s" % c.sql_id in md for c in got.candidates) and "未核对" in md


def test_a_line_comment_hides_the_rest_of_the_list_text_so_it_is_checked_too():
    commented = "SELECT o.order_no, o.amount, o.created -- 列表\n" + LISTED.split("o.created ", 1)[1]
    runner = FakeRunner([_row(ID_A, commented)], full={ID_A: commented})
    assert sqlidfind.locate(runner, PASTED).sql_id == ID_A


# --- 找不到 / 多条 / 取数失败:给可以直接执行的取 id 命令 ---------------------------------

def test_several_ids_with_the_same_text_are_listed_not_picked():
    runner = FakeRunner([_row(ID_A, LISTED, user="app"), _row(ID_C, LISTED, user="report")])
    got = sqlidfind.locate(runner, PASTED, sqlidfind.cmd_suffix("", "h1"))
    assert got.sql_id == "" and {c.sql_id for c in got.candidates} == {ID_A, ID_C}
    md = sqlidfind.markdown(got)
    for sid in (ID_A, ID_C):
        assert "python3 $GSDB_SKILLS_DIR/gaussdb-sqlfetch/scripts/sqlfetch.py --session h1 %s" % sid in md
    assert "gaussdb-sqltune/scripts/sqltune.py --session h1 <sql_id>" in md


def _cli_flags(skill):
    """入口脚本 argparse 认得的长选项(读源码,不导入:各技能目录下有同名模块)。"""
    text = (_ROOT / "skills" / ("gaussdb-" + skill) / "scripts" / (skill + ".py")).read_text(encoding="utf-8")
    return set(re.findall(r'add_argument\(\s*(?:"-\w",\s*)?"(--[\w-]+)"', text)), text


def test_not_found_gives_runnable_commands_to_get_the_id():
    got = sqlidfind.locate(FakeRunner([_row(ID_B, OTHER)]), PASTED, sqlidfind.cmd_suffix("prod", ""))
    assert got.sql_id == "" and not got.candidates and "没有" in got.how
    cmds = [c.cmd for c in got.commands]
    assert "python3 $GSDB_SKILLS_DIR/gaussdb-topsql/scripts/topsql.py -c prod --by time --limit 50" in cmds
    assert "python3 $GSDB_SKILLS_DIR/gaussdb-topsql/scripts/topsql.py -c prod --by calls --limit 50" in cmds
    topsql_flags, topsql_text = _cli_flags("topsql")
    sort_keys = ast.literal_eval(re.search(r"^SORT_KEYS = (\[.*\])$", topsql_text, re.M).group(1))
    assert {"--by", "--limit"} <= topsql_flags and {"time", "calls"} <= set(sort_keys)
    assert {"--threshold", "--limit"} <= _cli_flags("slowsql")[0]
    assert any(c.startswith("python3 $GSDB_SKILLS_DIR/gaussdb-slowsql/scripts/slowsql.py -c prod") for c in cmds)
    assert any("gaussdb-sqltune/scripts/sqltune.py -c prod <sql_id>" in c for c in cmds)
    assert "--session <句柄>" in sqlidfind.markdown(got)          # 没带会话时提醒 api 模式要带


def test_capped_list_says_only_part_was_compared(monkeypatch):
    monkeypatch.setattr(sqlidfind, "LIST_LIMIT", 2)
    got = sqlidfind.locate(FakeRunner([_row(ID_B, OTHER), _row(ID_C, OTHER + " AND x = 1"), _row(ID_A, LISTED)]),
                           PASTED)
    assert got.sql_id == "" and "前 2 条" in got.how


def test_list_failure_is_reported_and_never_breaks_tuning():
    got = sqlidfind.locate(FakeRunner([], fail="permission denied for view statement"), PASTED)
    assert got.sql_id == "" and "permission denied" in got.how and got.commands


def test_cmd_suffix_quotes_values():
    assert sqlidfind.cmd_suffix("", "") == ""
    assert sqlidfind.cmd_suffix("prod", "h1") == " -c prod --session h1"
    assert sqlidfind.cmd_suffix("a b", "") == " -c 'a b'"


# --- 接进 tune_by_sql 与报告 -------------------------------------------------------------

def _stub_tune(monkeypatch, sqltune, trend_ids):
    def fake_tune(runner, db, **kw):
        sql = kw["original_sql"]
        ev = evidence.Evidence(sql=sql, version="og", plan="Seq Scan", analyzed=False)
        return sqltune.TuneResult(original_sql=sql, substitution=placeholder.substitute(sql, [], []), evidence=ev)
    monkeypatch.setattr(sqltune, "_tune", fake_tune)
    monkeypatch.setattr(sqltune, "resolve_schema", lambda runner, sql, schema, source: (schema, source))
    monkeypatch.setattr(sqltune, "_runtime_plan_for", lambda runner, sql_id: ("", 0, "该 SQL 当前没有正在执行的会话"))

    def fake_collect(runner, sql_id, **_kw):
        trend_ids.append(sql_id)
        return sqltune.sqltrend.TrendReport(stats_note="统计视图里有这条")
    monkeypatch.setattr(sqltune.sqltrend, "collect", fake_collect)


def test_tune_by_sql_with_a_unique_match_carries_stats_trend_and_plan_changes(monkeypatch):
    import sqltune
    seen = []
    _stub_tune(monkeypatch, sqltune, seen)
    tr = sqltune.tune_by_sql(FakeRunner([_row(ID_A, LISTED)]), None, PASTED, [], False)
    assert tr.sql_id == ID_A and seen == [ID_A]
    out = sqltune.sqltune_report(tr)
    assert "- SQL_ID: `%s`" % ID_A in out and "按归一化文本" in out
    assert "没有 sql_id" not in out.split("## Placeholder Substitution")[0]
    assert sqltune._to_jsonable(tr)["id_lookup"]["sql_id"] == ID_A


def test_tune_by_sql_without_a_match_prints_the_commands_to_get_the_id(monkeypatch):
    import sqltune
    seen = []
    _stub_tune(monkeypatch, sqltune, seen)
    tr = sqltune.tune_by_sql(FakeRunner([_row(ID_B, OTHER)]), None, PASTED, [], False, cmd_suffix=" --session h1")
    assert tr.sql_id == "" and seen == []
    out = sqltune.sqltune_report(tr)
    head = out.split("## Placeholder Substitution")[0]
    assert "## 取 SQL_ID" in head and "topsql.py --session h1 --by time --limit 50" in head
    assert "取 SQL_ID" in head.split("## 取 SQL_ID")[0]          # 「暂不可得」那句指向下面的命令
    payload = sqltune._to_jsonable(tr)["id_lookup"]
    assert payload["sql_id"] == "" and any("topsql.py" in c["cmd"] for c in payload["commands"])


def test_report_stand_ins_without_the_new_field_still_render():
    """别的测试用 SimpleNamespace 造 TuneResult 替身,没有 id_lookup 这一项:报告里一律 getattr 取,None 什么都不写。"""
    assert sqlidfind.markdown(None) == "" and sqlidfind.header_lines(None) == []
    assert sqlidfind.as_json(None) is None
