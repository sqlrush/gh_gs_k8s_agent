"""白名单读数里布尔格就地带译文(v1.7.3 rc9,common/boolflag)。

曾经:写作素材句末已有「（布尔列读法：x=f 即 x 为否）」,模型仍把某标记 =f 读成「是」;它第一次看到取值是在
record 回执、run 回包里,那里只有原值,句末的读法离取值又远。
现在:
  · 白名单行摘要(record 回执、台账原文、写作素材、退回时的台账原文都用它)与 run 回包的结果表里,布尔格写成
    「f（否）」「t（是）」,原值保留;run 的 JSON 输出不变;
  · 只按取值形态认(t / f / true / false,大小写不论),不看列名;
  · 锁定:对象串不变(布尔列本来就不当对象);一级技能回执「维：对象 的 列 = N」不变;bool_columns 对原值格照旧
    给句末读法,对已带译文的格不再重复。
列名、取值都是合成输入。
"""
import re

import pytest

from common import boolflag
from common.evidence import bool_columns, degraded, skillrec
from common.evidence.ledger import EvidenceItem
from common.skillrecord import health
from common.skillrecord import whitelist as wlrec
from common.wl import render


def _payload(columns, rows):
    return {"entry": {"id": "9103", "name": "ext.probe_c", "origin": "site", "sources": ["pg_class"]},
            "params": {}, "exec_db": "postgres", "raw_rows": len(rows), "truncated": False, "local_sql": None,
            "columns": columns, "rows": rows, "row_count": len(rows), "saved_to": None,
            "fetched_at": "2030-01-02 10:00:00"}


def _readings(columns, rows):
    return [it for it in wlrec.convert(_payload(columns, rows)) if it["metric"] != wlrec.OVERVIEW]


# ---------------------------------------------------------------- boolflag
@pytest.mark.parametrize("value, expected", [
    ("t", "t（是）"), ("f", "f（否）"), ("true", "true（是）"), ("FALSE", "FALSE（否）"), (" f ", "f（否）"),
    (True, "true（是）"), (False, "false（否）"),
])
def test_flag_values_get_the_gloss(value, expected):
    assert boolflag.is_flag(value) and boolflag.glossed(value) == expected


@pytest.mark.parametrize("value", ["tf", "0", "1", "yes", "off", "ix_t", "", None, 3])
def test_other_values_are_left_alone(value):
    assert not boolflag.is_flag(value) and boolflag.glossed(value) == str(value)


# ---------------------------------------------------------------- 白名单行摘要
def test_text_row_summary_glosses_each_flag_cell():
    (row,) = _readings(["index_name", "is_ready", "is_valid"], [["ix_a", "f", "t"]])
    assert row["summary"].endswith("条目 #9103：index_name=ix_a，is_ready=f（否），is_valid=t（是）")
    assert row["value"] == "index_name=ix_a，is_ready=f（否），is_valid=t（是）"


def test_numeric_row_keeps_the_reading_form_and_glosses_the_whole_row_note():
    (row,) = _readings(["index_name", "is_ready", "scans"], [["ix_a", "false", "3"]])
    assert "条目 #9103：index_name=ix_a 的 scans = 3（整行：scans=3，index_name=ix_a，is_ready=false（否））" in row["summary"]
    assert row["value"] == 3


def test_object_strings_are_unchanged():
    (row,) = _readings(["index_name", "is_ready", "is_valid"], [["ix_a", "f", "t"]])
    assert row["objects"] == ["index_name=ix_a", "ix_a"], "布尔列不当对象,对象串里没有译文"


def test_closing_text_carries_the_gloss():
    (row,) = _readings(["index_name", "is_ready"], [["ix_a", "f"]])
    item = EvidenceItem("E4", "record:gaussdb-whitelist run", row["summary"], category=row["category"],
                        metric=row["metric"], value=row["value"], objects=tuple(row["objects"]), ts=row["ts"])
    text, _ = degraded.readings_text([item])
    assert "白名单条目 #9103 取到 ix_a 的 is_ready 为 f（否）" in text


# ---------------------------------------------------------------- run 回包
def test_run_table_glosses_flags_and_leaves_the_json_rows_alone():
    rows = [["ix_a", "f", "3"], ["ix_b", "TRUE", None]]
    out = {"entry": {"id": "9103", "name": "ext.probe_c", "origin": "site"}, "params": {}, "exec_db": "postgres",
           "fetched_at": "2030-01-02 10:00:00", "raw_rows": 2, "truncated": False, "columns": ["index_name", "is_ready", "scans"],
           "rows": rows, "row_count": 2}
    text = render.run(out)
    assert "| ix_a | f（否） | 3 |" in text and "| ix_b | TRUE（是） |" in text
    assert out["rows"] == [["ix_a", "f", "3"], ["ix_b", "TRUE", None]]


# ---------------------------------------------------------------- bool_columns 正则(锁定)
def test_bool_note_still_reads_raw_cells():
    assert bool_columns.bool_note("条目 #1：x_a=f，x_b=t") == "（布尔列读法：x_a=f 即 x_a 为否；x_b=t 即 x_b 为是）"


def test_bool_note_skips_cells_that_already_carry_the_gloss():
    (row,) = _readings(["index_name", "is_ready", "is_valid"], [["ix_a", "f", "t"]])
    assert bool_columns.bool_note(row["summary"]) == ""
    assert bool_columns.bool_note("x_a=f（否），x_b=t") == "（布尔列读法：x_b=t 即 x_b 为是）"


# ---------------------------------------------------------------- 一级技能回执(锁定)
RECEIPT_ROW = re.compile(r"Idle-in-Transaction by Statement：([^\n]*?) 的 会话数 = (\d+)(?![\d.])")


def test_skill_receipt_keeps_dimension_object_column_form():
    stmt = "UPDATE s1.t_a SET col_a = $1 WHERE col_b = $2"
    payload = {"checked_at": "2030-01-02 10:00:00", "mode": "now", "dims": [
        {"dimension": "Idle-in-Transaction by Statement", "headline": "事务中空闲会话共 9 个，按语句归并 1 类",
         "headers": ["语句", "会话数", "最长空闲(s)", "近10分钟新开"], "rows": [[stmt, "9", "300", "2"]]}]}
    counts = [it for it in health.convert(payload) if it.get("metric") == "会话数"]
    assert counts and RECEIPT_ROW.findall(skillrec._clip(counts[0]["summary"])) == [(stmt, "9")]
    assert "（是）" not in counts[0]["summary"] and "（否）" not in counts[0]["summary"]
