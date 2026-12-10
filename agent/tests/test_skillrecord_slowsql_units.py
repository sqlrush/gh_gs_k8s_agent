"""技能实测转台账条目 · slowsql(common/skillrecord/slowsql.py,对应 gaussdb-slowsql --format json)。

钉住:输出是行列表;每行对象是 sql_id,指标是 JSON 原值(不取整),语句与取计划的提示只进摘要;
口径写明是统计重置以来的累计、ts 留空,一律 confirmed=False(只作背景);前 DEFAULT_ROWS 名直接记、
其后到 DETAIL_ROW_LIMIT 名是逐行明细;空列表记一条「榜单为空」;形状不对抛 RecordError。样例是通用假名字。
"""
import pathlib
import sys

import pytest

_ROOT = pathlib.Path(__file__).resolve().parents[1]
sys.path.insert(0, str(_ROOT))

from common.skillrecord import slowsql  # noqa: E402
from common.skillrecord.base import DETAIL_KEY, RecordError  # noqa: E402


def _row(sql_id, avg="1503.25", **over):
    base = {"sql_id": sql_id, "query": "select * from public.t_demo where c1 = $1", "calls": 12,
            "avg_ms": avg, "total_sec": 18.039, "cpu_sec": 0.5, "rows": 12, "plan_hint": "", "plan_hint_text": ""}
    return dict(base, **over)


def test_row_metrics_are_raw_and_object_is_sql_id():
    items = slowsql.convert([_row("123456")])
    metrics = {i["metric"]: i["value"] for i in items}
    assert metrics == {"calls": 12, "avg_ms": "1503.25", "total_sec": 18.039, "cpu_sec": 0.5, "rows": 12}
    assert all(i["objects"] == ["123456"] and i["category"] == slowsql.CATEGORY for i in items)
    assert "t_demo" in items[0]["summary"] and "t_demo" not in items[0]["objects"]


def test_cumulative_scope_is_background_only():
    items = slowsql.convert([_row("123456")])
    assert all(i["confirmed"] is False and i["ts"] == "" and "累计" in i["scope"] for i in items)
    assert all(i["severity"] == 0 for i in items)


def test_plan_hint_goes_into_summary():
    item = slowsql.convert([_row("123456", plan_hint="normalized", plan_hint_text="归一化文本,按 sql_id 取历史计划")])[0]
    assert "计划=归一化文本" in item["summary"]


def test_top_rows_direct_then_detail_up_to_limit():
    rows = [_row(str(100 + n)) for n in range(14)]
    items = slowsql.convert(rows)
    direct = {i["objects"][0] for i in items if not i.get(DETAIL_KEY)}
    detail = {i["objects"][0] for i in items if i.get(DETAIL_KEY)}
    assert direct == {str(100 + n) for n in range(slowsql.DEFAULT_ROWS)}
    assert detail == {str(100 + n) for n in range(slowsql.DEFAULT_ROWS, 10)}


def test_missing_sql_id_and_blank_metrics():
    items = slowsql.convert([_row("", cpu_sec="")])
    assert all(i["objects"] == [slowsql.NO_SQL_ID] for i in items)
    assert "cpu_sec" not in {i["metric"] for i in items}


def test_empty_list_records_one_note():
    items = slowsql.convert([])
    assert len(items) == 1 and items[0]["value"] == "空" and items[0]["confirmed"] is False


@pytest.mark.parametrize("payload", [{"rows": []}, ["x"], "text"])
def test_wrong_shape_raises(payload):
    with pytest.raises(RecordError):
        slowsql.convert(payload)
