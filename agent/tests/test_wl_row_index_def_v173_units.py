"""白名单逐行读数:索引定义列里的「模式.表」「模式.索引」追加进对象(v1.7.3 rc9)。

曾经:行里只有索引名、索引类型、索引定义这类文字列(没有模式列)时,根因写「模式.表 的唯一索引 X」或「模式.X」,
证据门在所引读数里认不出,整份判断按跨对象退回。索引定义里本来就带着模式和表。
现在:
  · 只认列名含 def、取值是「CREATE [UNIQUE] INDEX 名 ON [ONLY] 模式.表 …」的格;带引号的标识符照认;
  · 追加「模式.表」「模式.索引」(先表后索引),objects[0] 与摘要文字不变;
  · 没有索引名、表没写模式、定义在表名处被截断、不是索引定义的行都维持原样。
名称、数字都是合成输入。
"""
import re
import types

import pytest

from common.evidence import degraded, grounding, skillrec
from common.evidence.ledger import EvidenceItem
from common.skillrecord import health
from common.skillrecord import whitelist as wlrec

COLS = ["index_name", "index_kind", "index_def", "state_col"]


def _payload(columns, rows, params=None):
    return {"entry": {"id": "9102", "name": "ext.probe_b", "origin": "site", "sources": ["pg_class", "pg_index"]},
            "params": params or {}, "exec_db": "postgres", "raw_rows": len(rows), "truncated": False, "local_sql": None,
            "columns": columns, "rows": rows, "row_count": len(rows), "saved_to": None,
            "fetched_at": "2030-01-02 10:00:00"}


def _readings(columns, rows, params=None):
    return [it for it in wlrec.convert(_payload(columns, rows, params)) if it["metric"] != wlrec.OVERVIEW]


def _row(definition, name="ux_a"):
    (row,) = _readings(COLS, [[name, "I", definition, "busy"]])
    return row


def _ledger_item(row, eid="E3"):
    return EvidenceItem(eid, "record:gaussdb-whitelist run", row["summary"], category=row["category"],
                        metric=row["metric"], value=row["value"], objects=tuple(row["objects"]), ts=row["ts"])


# ---------------------------------------------------------------- 正例
def test_definition_adds_schema_table_then_schema_index():
    row = _row("CREATE UNIQUE INDEX ux_a ON s1.t_a USING btree (col_a) TABLESPACE pg_default")
    assert row["objects"][0].startswith("index_name=ux_a，index_kind=I，index_def=CREATE UNIQUE INDEX")
    assert row["objects"][1:] == ["ux_a", "s1.t_a", "s1.ux_a"]


def test_summary_text_is_unchanged():
    definition = "CREATE UNIQUE INDEX ux_a ON s1.t_a USING btree (col_a)"
    row = _row(definition)
    assert row["summary"] == ("此刻（检查于 2030-01-02 10:00:00），条目 #9102：index_name=ux_a，index_kind=I，"
                              "index_def=%s，state_col=busy" % wlrec._cell("index_def", definition))


@pytest.mark.parametrize("definition, expected", [
    ('CREATE INDEX "Ix_A" ON "S1"."T_a" (col_a)', ["S1.T_a", "S1.Ix_A"]),          # 引号里是普通标识符:去引号
    ('CREATE INDEX "ix a" ON s1."t a" (col_a)', ['s1."t a"', 's1."ix a"']),          # 含空格:保留引号
    ('CREATE INDEX "q""x" ON s1.t_a (col_a)', ["s1.t_a", 's1."q""x"']),             # 引号转义
    ("create unique index ux_b on s1.t_b (col_a)", ["s1.t_b", "s1.ux_b"]),          # 小写关键字
])
def test_quoted_identifiers(definition, expected):
    (row,) = _readings(["index_kind", "index_def"], [["I", definition]])
    assert row["objects"][1:] == expected


def test_on_only_partitioned_parent():
    row = _row("CREATE INDEX ix_p ON ONLY s1.t_p USING btree (col_a)", name="ix_p")
    assert row["objects"][1:] == ["ix_p", "s1.t_p", "s1.ix_p"]


def test_definition_cut_after_the_table_still_parses():
    row = _row("CREATE UNIQUE INDEX ux_a ON s1.t_a USING btree (col_…")
    assert row["objects"][1:] == ["ux_a", "s1.t_a", "s1.ux_a"]


def test_closing_text_names_the_index_with_its_schema():
    row = _row("CREATE UNIQUE INDEX ux_a ON s1.t_a (col_a)")
    text, _ = degraded.readings_text([_ledger_item(row)])
    assert "白名单条目 #9102 取到 s1.ux_a 的" in text


@pytest.mark.parametrize("primary", ["s1.t_a 的唯一索引 ux_a", "s1.ux_a", "索引 ux_a"])
def test_gate_finds_the_root_object_in_the_row(primary):
    row = _row("CREATE UNIQUE INDEX ux_a ON s1.t_a USING btree (col_a)")
    root = types.SimpleNamespace(primary_object=primary, title="")
    assert grounding._supports_object(root, [_ledger_item(row)])


# ---------------------------------------------------------------- 反例:维持原样
@pytest.mark.parametrize("definition", [
    "CREATE INDEX ux_a ON t_a (col_a)",                      # 表没写模式
    "CREATE INDEX ON s1.t_a (col_a)",                        # 没有索引名
    "CREATE UNIQUE INDEX ux_a ON s1.t_…",                    # 在表名处截断
    "CREATE UNIQUE INDEX ux_a ON s1.t_a",                    # 表名后面没有内容(无法确认没被截断)
    "CREATE UNIQUE INDEX ux_a ON s1.表_a (col_a)",           # 不是 ASCII 标识符
    "ALTER INDEX ux_a REBUILD",
])
def test_unparsable_definitions_add_nothing(definition):
    row = _row(definition)
    assert row["objects"][1:] == ["ux_a"]


def test_non_index_rows_are_unaffected():
    cols = ["obj_type", "object_name", "table_name", "definition"]
    (row,) = _readings(cols, [["fk", "fk_a", "t_c", "FOREIGN KEY (col_a) REFERENCES s1.t_p(col_a)"]])
    assert not [o for o in row["objects"] if "." in o and "=" not in o]


def test_index_text_in_a_column_without_def_is_ignored():
    (row,) = _readings(["query_text", "calls"], [["CREATE INDEX ix_a ON s1.t_a (col_a)", "3"]])
    assert not [o for o in row["objects"] if "=" not in o]


def test_rows_with_a_schema_column_do_not_duplicate_objects():
    cols = ["schema_name", "table_name", "index_name", "indexdef"]
    (row,) = _readings(cols, [["s1", "t_a", "ix_a", "CREATE INDEX ix_a ON s1.t_a USING btree (col_a)"]])
    assert row["objects"][1:] == ["s1.t_a", "s1.ix_a"]


def test_parameter_objects_still_come_last():
    (row,) = _readings(COLS, [["ux_a", "I", "CREATE INDEX ux_a ON s1.t_a (col_a)", "busy"]],
                       params={"schema_name": "s2", "table_name": "t_z"})
    assert row["objects"][1:] == ["ux_a", "s1.t_a", "s1.ux_a", "s2.t_z"]


def test_numeric_rows_keep_the_reading_form():
    (row,) = _readings(["index_name", "index_def", "idx_scan"],
                       [["ix_a", "CREATE INDEX ix_a ON s1.t_a USING btree (col_a)", "12"]])
    assert row["value"] == 12
    assert "条目 #9102：index_name=ix_a，index_def=CREATE INDEX ix_a ON s1.t_a" in row["summary"]
    assert " 的 idx_scan = 12（整行：" in row["summary"]
    assert row["objects"][1:] == ["ix_a", "s1.t_a", "s1.ix_a"]


# ---------------------------------------------------------------- 回执写法不受影响
RECEIPT_ROW = re.compile(r"Idle-in-Transaction by Statement：([^\n]*?) 的 会话数 = (\d+)(?![\d.])")


def test_skill_receipt_keeps_dimension_object_column_form():
    stmt = "UPDATE s1.t_a SET col_a = $1 WHERE col_b = $2"
    payload = {"checked_at": "2030-01-02 10:00:00", "mode": "now", "dims": [
        {"dimension": "Idle-in-Transaction by Statement", "headline": "事务中空闲会话共 9 个，按语句归并 1 类",
         "headers": ["语句", "会话数", "最长空闲(s)", "近10分钟新开"], "rows": [[stmt, "9", "300", "2"]]}]}
    counts = [it for it in health.convert(payload) if it.get("metric") == "会话数"]
    assert counts and RECEIPT_ROW.findall(skillrec._clip(counts[0]["summary"])) == [(stmt, "9")]
