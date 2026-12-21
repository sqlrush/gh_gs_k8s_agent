"""白名单逐行读数:行里没有模式列时,取一个名称列的值作对象(v1.7.3 rc9)。

曾经:白名单行只有索引名、索引类型、索引定义、可用标记这类文字列(没有模式列)时,对象只记成
「index_name=…，index_kind=I，index_def=…」一整串;收口文字说不出是哪个对象,只剩「取到 index_usable 为 f」。
现在:
  · 没有模式列的行,名称类的列(与调用参数同一口径)取一个,值放在「列=值」串后面;
  · 多个名称列时按固定先后取一个:索引 → 序列 → 函数 / 过程 → 视图 → 表 → 泛指对象 → 复制槽 → 作业,同一档按列的先后;
    其余名称列照旧只在读数文字里;
  · 一个名称列都没有、或取值不是标识符时维持原样;有模式列的行照旧补「模式.对象」;
  · 摘要文字不变:白名单读数「标识 的 列 = 值」、技能回执「维：对象 的 列 = N」都不受影响。
名称、数字都是合成输入。
"""
import re

import pytest

from common.evidence import degraded, skillrec
from common.evidence.ledger import EvidenceItem
from common.skillrecord import health
from common.skillrecord import whitelist as wlrec


def _payload(columns, rows, params=None):
    return {"entry": {"id": "9101", "name": "ext.probe_a", "origin": "ours", "sources": ["pg_class", "pg_index"]},
            "params": params or {}, "exec_db": "postgres", "raw_rows": len(rows), "truncated": False, "local_sql": None,
            "columns": columns, "rows": rows, "row_count": len(rows), "saved_to": None,
            "fetched_at": "2030-01-02 10:00:00"}


def _readings(columns, rows, params=None):
    return [it for it in wlrec.convert(_payload(columns, rows, params)) if it["metric"] != wlrec.OVERVIEW]


def _ledger_item(row, eid="E2"):
    return EvidenceItem(eid, "record:gaussdb-whitelist run", row["summary"], category=row["category"],
                        metric=row["metric"], value=row["value"], objects=tuple(row["objects"]), ts=row["ts"])


# ---------------------------------------------------------------- 正例:只有文字列、没有模式列的行
def test_text_only_row_without_schema_names_the_index():
    cols = ["index_name", "index_kind", "index_def", "index_usable"]
    (row,) = _readings(cols, [["ux_a", "I", "CREATE UNIQUE INDEX ux_a ON s1.t_a (col_a)", "f"]])
    assert row["objects"][0].startswith("index_name=ux_a，index_kind=I，index_def=")
    # 定义列里的「模式.表」「模式.索引」另行追加(test_wl_row_index_def_v173_units)
    assert row["objects"][1:] == ["ux_a", "s1.t_a", "s1.ux_a"], "属性列(index_kind=I)不当对象"


def test_closing_text_now_says_which_object_the_row_is_about():
    (row,) = _readings(["index_name", "index_kind", "index_usable"], [["ux_a", "I", "f"]])
    text, _ = degraded.readings_text([_ledger_item(row)])
    assert "白名单条目 #9101 取到 ux_a 的 index_usable 为 f" in text


@pytest.mark.parametrize("cols, values, expected", [
    (["table_name", "index_name", "index_kind"], ["t_a", "ix_a", "i"], "ix_a"),          # 索引先于表,不看列的先后
    (["relname", "indexrelname", "idx_note"], ["t_a", "ix_b", "x"], "ix_b"),
    (["table_name", "seq_name", "owner_col"], ["t_a", "seq_a", "col_a"], "seq_a"),       # 序列先于表
    (["relname", "proname"], ["t_a", "fn_a"], "fn_a"),                                  # 函数先于表
    (["table_name", "viewname"], ["t_a", "v_a"], "v_a"),                                # 视图先于表
    (["child_table", "parent_table"], ["t_c", "t_p"], "t_c"),                           # 同一档按列的先后
    (["slot_name", "obj_name"], ["slot_a", "o_a"], "o_a"),                              # 泛指对象先于复制槽
])
def test_one_name_column_is_picked_by_fixed_rank(cols, values, expected):
    (row,) = _readings([*cols, "state_col"], [[*values, "busy"]])
    bare = [o for o in row["objects"][1:] if "=" not in o]
    assert bare == [expected], row["objects"]
    others = [v for v in values if v != expected and re.fullmatch(r"[a-z_]\w*", v)]
    assert all(v in row["summary"] for v in others), "其余名称列照旧在读数文字里"


def test_numeric_row_keeps_the_reading_form_and_adds_the_name():
    (row,) = _readings(["index_name", "index_kind", "idx_scan"], [["ix_a", "I", "12"]])
    assert row["objects"] == ["index_name=ix_a，index_kind=I", "ix_a"]
    assert "条目 #9101：index_name=ix_a，index_kind=I 的 idx_scan = 12（整行：" in row["summary"]
    assert row["value"] == 12


def test_parameter_objects_still_follow_the_row_name():
    (row,) = _readings(["table_name", "index_name", "flag_a"], [["t_a", "ix_a", "t"]],
                       params={"schema_name": "s1", "table_name": "t_a"})
    assert row["objects"] == ["table_name=t_a，index_name=ix_a", "ix_a", "s1.t_a"]


# ---------------------------------------------------------------- 反例:维持原样
def test_row_without_any_name_column_is_unchanged():
    (row,) = _readings(["index_kind", "index_def", "state_col"], [["I", "CREATE INDEX ON s1.t_a (col_a)", "busy"]])
    assert row["objects"] == ["index_kind=I，index_def=CREATE INDEX ON s1.t_a (col_a)，state_col=busy"]


def test_database_account_and_app_columns_are_not_names():
    (row,) = _readings(["datname", "usename", "application_name", "cnt"], [["db_a", "u_a", "app_a", "3"]])
    assert row["objects"] == ["datname=db_a，usename=u_a，application_name=app_a"]


def test_name_values_that_are_not_identifiers_are_skipped():
    (row,) = _readings(["index_name", "index_kind"], [["ux a (old)", "I"]])
    assert row["objects"] == ["index_name=ux a (old)，index_kind=I"]


def test_rows_with_a_schema_column_keep_the_qualified_objects_only():
    cols = ["schema_name", "table_name", "index_name", "index_kind"]
    (row,) = _readings(cols, [["s1", "t_a", "ix_a", "I"]])
    assert row["objects"][1:] == ["s1.t_a", "s1.ix_a"], "有模式列时不另加不带模式的名字"


def test_row_without_text_columns_still_uses_the_query_targets():
    (row,) = _readings(["cnt"], [["5"]], params={"schema_name": "s1", "seq_name": "seq_a"})
    assert row["objects"] == ["s1.seq_a"]


# ---------------------------------------------------------------- 回执写法不受影响
RECEIPT_ROW = re.compile(r"Idle-in-Transaction by Statement：([^\n]*?) 的 会话数 = (\d+)(?![\d.])")


def test_skill_receipt_keeps_dimension_object_column_form():
    stmt = "UPDATE s1.t_a SET col_a = $1 WHERE col_b = $2"
    payload = {"checked_at": "2030-01-02 10:00:00", "mode": "now", "dims": [
        {"dimension": "Idle-in-Transaction by Statement", "headline": "事务中空闲会话共 9 个，按语句归并 1 类",
         "headers": ["语句", "会话数", "最长空闲(s)", "近10分钟新开"], "rows": [[stmt, "9", "300", "2"]]}]}
    counts = [it for it in health.convert(payload) if it.get("metric") == "会话数"]
    assert counts and RECEIPT_ROW.findall(skillrec._clip(counts[0]["summary"])) == [(stmt, "9")]
    wl = _readings(["index_name", "index_kind", "会话数"], [["ix_a", "I", "9"]])
    assert [it["summary"].split("，", 1)[1].split("（整行")[0] for it in wl] == ["条目 #9101：index_name=ix_a，index_kind=I 的 会话数 = 9"]


# ---------------------------------------------------------------- 有对象类型列时泛称对象名列排最前(v1.7.3 rc9)
@pytest.mark.parametrize("cols, values, expected", [
    (["obj_type", "object_name", "table_name", "detail_col"], ["fk", "fk_a_c01", "t_c", "x y"], "fk_a_c01"),
    (["object_type", "relname", "objname"], ["view", "t_a", "v_b"], "v_b"),
    (["index_kind", "table_name", "obj_name"], ["I", "t_a", "o_b"], "o_b"),
])
def test_typed_rows_name_the_generic_object_column(cols, values, expected):
    (row,) = _readings(cols, [values])
    assert [o for o in row["objects"][1:] if "=" not in o] == [expected], row["objects"]


@pytest.mark.parametrize("cols, values, expected", [
    (["table_name", "object_name", "state_col"], ["t_y", "o_a", "busy"], "t_y"),          # 没有类型列:表仍先于泛指对象
    (["index_kind", "index_name", "table_name"], ["I", "ix_a", "t_a"], "ix_a"),           # 有类型列、没有泛指对象列:不变
    (["obj_type", "table_name", "seq_name"], ["seq", "t_a", "seq_a"], "seq_a"),
])
def test_rank_is_unchanged_without_a_type_column_or_a_generic_name(cols, values, expected):
    (row,) = _readings(cols, [values])
    assert [o for o in row["objects"][1:] if "=" not in o] == [expected], row["objects"]
