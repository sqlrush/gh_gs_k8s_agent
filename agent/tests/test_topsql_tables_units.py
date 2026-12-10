"""Top SQL 的 QUERY 截断时补「涉及的表」(skills/gaussdb-topsql/scripts/sqltables.py)。

机制:QUERY 只截到 80 字,长 SELECT 常正好断在 FROM 之后,看不到表名,读榜的人点不出被全表扫的表。
排除系统 SQL 时按 sql_id 补过的全文直接用,没补过的(判定缓存命中)为榜上的截断行再补一次;从全文里取
FROM / JOIN / UPDATE / INSERT INTO / DELETE FROM / MERGE INTO 的表名(带 schema 的保留 schema;子查询、CTE 名、
函数调用不算),截断的行在 QUERY 后附「〔表：…〕」,JSON 每行加 tables。取不到全文的不补。
语句、编号都是虚构的。
"""
from __future__ import annotations

import json
import pathlib
import sys
from typing import NamedTuple

_ROOT = pathlib.Path(__file__).resolve().parents[1]
_SCRIPTS = _ROOT / "skills" / "gaussdb-topsql" / "scripts"
for _m in ("delta", "span", "render", "topsql", "sqltables"):
    sys.modules.pop(_m, None)
sys.path.insert(0, str(_SCRIPTS))
sys.path.insert(0, str(_ROOT))

import sqltables as ST  # noqa: E402
import topsql  # noqa: E402

COLS = ", ".join("c.col_%02d" % i for i in range(12))
LONG = "SELECT %s FROM shop.big_orders c JOIN shop.regions r ON r.id = c.region_id WHERE c.k = $1" % COLS
CUT = LONG[:80]


class Row(NamedTuple):
    sql_id: str
    query: str


class Lookup:
    """仿 syssql.full_text_lookup:texts 记着补过的全文,调用一次记一次。"""

    def __init__(self, texts=None, known=None):
        self.texts, self.known, self.asked = dict(texts or {}), dict(known or {}), []

    def __call__(self, sid):
        self.asked.append(sid)
        self.texts[sid] = self.known.get(sid)
        return self.texts[sid]


def test_table_names_keep_schema_and_skip_subqueries_ctes_and_functions():
    assert ST.tables_in(LONG) == ("shop.big_orders", "shop.regions")
    sql = ("WITH recent AS (SELECT * FROM shop.audit_q) SELECT * FROM recent, plain_tab p, "
           "pg_catalog.generate_series(1, 3) g, (SELECT id FROM shop.inner_t) s WHERE extract(hour FROM p.ts) > 1")
    assert ST.tables_in(sql) == ("shop.audit_q", "plain_tab", "shop.inner_t")
    assert ST.tables_in('UPDATE "Fin"."Ledger" SET amt = 0') == ("Fin.Ledger",)
    assert ST.tables_in("INSERT INTO hr.emp (id) SELECT id FROM stage_emp") == ("hr.emp", "stage_emp")
    assert ST.tables_in("DELETE FROM shop.tmp_x USING shop.keys k WHERE k.id = tmp_x.id") == ("shop.tmp_x", "shop.keys")
    assert ST.tables_in("MERGE INTO shop.dst d USING shop.src s ON d.id = s.id WHEN MATCHED THEN UPDATE SET v = s.v") \
        == ("shop.dst", "shop.src")
    assert ST.tables_in("") == () and ST.tables_in("select 1") == ()


def test_a_full_text_already_fetched_for_screening_is_reused():
    lookup = Lookup(texts={"7": LONG})
    assert ST.for_rows([Row("7", CUT)], lookup, 80) == {"7": ("shop.big_orders", "shop.regions")}
    assert lookup.asked == []


def test_a_truncated_row_without_a_full_text_yet_is_fetched_once():
    lookup = Lookup(known={"7": LONG})
    assert ST.for_rows([Row("7", CUT), Row("8", "select * from shop.small where id = $1")], lookup, 80) == {
        "7": ("shop.big_orders", "shop.regions"), "8": ("shop.small",)}
    assert lookup.asked == ["7"]


def test_no_full_text_means_no_tables_rather_than_a_guess_from_the_cut_text():
    assert ST.for_rows([Row("7", CUT)], Lookup(), 80) == {"7": ()}
    assert ST.for_rows([Row("7", CUT)], None, 80) == {"7": ()}


def test_lookups_for_tables_are_capped():
    rows = [Row(str(i), CUT) for i in range(ST.TABLE_LOOKUPS_MAX + 3)]
    lookup = Lookup(known={r.sql_id: LONG for r in rows})
    ST.for_rows(rows, lookup, 80)
    assert len(lookup.asked) == ST.TABLE_LOOKUPS_MAX


def test_suffix_lists_a_few_and_counts_the_rest():
    assert ST.suffix(()) == ""
    assert ST.suffix(("a.t1", "a.t2")) == "〔表：a.t1、a.t2〕"
    many = tuple("a.t%d" % i for i in range(ST.TABLES_SHOWN + 2))
    assert ST.suffix(many).endswith("等 %d 张〕" % len(many))


def test_only_truncated_rows_get_the_suffix_and_json_carries_tables():
    tables = {"7": ("shop.big_orders", "shop.regions"), "8": ("shop.small",)}
    assert topsql._query_cell(Row("7", CUT), tables) == CUT + "〔表：shop.big_orders、shop.regions〕"
    assert topsql._query_cell(Row("8", "select * from shop.small"), tables) == "select * from shop.small"
    assert topsql.row_json({"sql_id": "7", "query": CUT}, tables)["tables"] == ["shop.big_orders", "shop.regions"]
    assert "tables" not in topsql.row_json({"sql_id": "7", "query": CUT})          # 不给 tables = 原样


def test_cumulative_board_shows_the_tables_of_a_truncated_query(monkeypatch, capsys, tmp_path):
    monkeypatch.setenv("GSDB_REPORTS_DIR", str(tmp_path / "reports"))
    monkeypatch.setenv("GSDB_HOME", str(tmp_path / "home"))

    class R:
        def run(self, script, values=None):
            if script == "topsql.top_sql":
                return [{"unique_sql_id": "7", "query": CUT, "calls": "9", "total_sec": "90", "avg_ms": "10", "rows": "9"},
                        {"unique_sql_id": "8", "query": "select * from shop.small where id = $1", "calls": "5",
                         "total_sec": "5", "avg_ms": "1", "rows": "5"}][: values["limit"]]
            if script == "sqlfetch.from_statement" and values.get("sid") == 7:
                return [{"query": LONG}]
            return []

    monkeypatch.setattr(topsql.access, "for_conn", lambda conn, timeout=None: R())
    monkeypatch.setattr(topsql.cli, "apply_session_arg", lambda args: None)
    monkeypatch.setattr(topsql.common.config, "resolved_name", lambda c: "x")
    assert topsql.main(["-c", "x", "--limit", "2"]) == 0
    out = capsys.readouterr().out
    assert "〔表：shop.big_orders、shop.regions〕" in out and "按 sql_id 取全文解析出的涉及表" in out
    assert topsql.main(["-c", "x", "--limit", "2", "--format", "json"]) == 0
    rows = json.loads(capsys.readouterr().out)
    assert [r["tables"] for r in rows] == [["shop.big_orders", "shop.regions"], ["shop.small"]]
