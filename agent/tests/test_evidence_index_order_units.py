"""同一份白名单结果中按子表比对外键、索引列序。"""
import pytest

from common.evidence import row_guidance, skillrec
from common.skillrecord import whitelist

COLUMNS = ["obj_type", "object_name", "table_name", "definition"]
FKEY = ["fk", "fk_sale", "orders", "FOREIGN KEY (owner_id) REFERENCES app.owner(id)"]
INDEX = ["index", "ix_owner", "orders", "CREATE INDEX ix_owner ON app.orders USING btree (owner_id, dt) TABLESPACE pg_default"]


def readings(rows, columns=COLUMNS, **extra):
    return whitelist.convert(dict(entry={"id": 52, "name": "reader"}, columns=columns, rows=rows,
                                  row_count=len(rows), **extra))


def order(rows, **extra):
    return [it for it in readings(rows, **extra) if it["metric"] == "外键列序对照"]


def test_keeps_definitions_before_display_clips_and_checks_each_table():
    rows = [FKEY, INDEX, ["fk", "fk_invoice", "invoice", FKEY[3]],
            ["index", "ix_date", "invoice", "CREATE INDEX ix_date ON app.invoice (dt, owner_id)"],
            ["fk", "fk_item", "item", FKEY[3]]]
    found = order(rows)
    assert len(found) == 3
    a, b, c = [i["summary"] for i in found]
    assert "orders" in a and "ix_owner" in a and "owner_id" in a and "前导匹配" in a and "可用性未核实" in a
    assert "invoice" in b and "ix_date" in b and "非前导" in b and "ix_owner" not in b
    assert "未见" in c and "item" in c and "不能断定" in c
    assert "模式待核实" not in a and "app.orders.fk_sale" in a, "v1.7.8:索引定义给出与父表同一的模式时按它写"
    assert "模式待核实" in c, "没有索引定义的子表照旧待核实"
    assert all(not x["confirmed"] for x in found)
    assert "前导" in "".join(row_guidance.guidance([skillrec._item(i, "") for i in found]))


def test_composite_order_and_scoped_lookup():
    fk = [*FKEY[:3], "FOREIGN KEY (owner_id, dt) REFERENCES app.owner(id, stamp)"]
    ix = [*INDEX[:3], "CREATE UNIQUE INDEX ix_owner ON app.orders (dt, owner_id)"]
    r = order([fk, ix])[0]
    assert "前导匹配" not in r["summary"] and "非前导" in r["summary"]
    one = order([FKEY, ix])[0]
    assert "owner_id 在第 2 列" in one["summary"] and "首列 dt" in one["summary"]
    assert "在第" not in r["summary"]
    assert "前导匹配" in order([fk, INDEX])[0]["summary"]
    other = [*INDEX[:3], INDEX[3].replace("app.", "other.")]
    assert "模式歧义" in order([fk, INDEX, other])[0]["summary"]
    assert "ix_owner" not in order([fk, INDEX, other])[0]["summary"]


@pytest.mark.parametrize("extra", [dict(truncated=True), dict(raw_rows=100, row_count=2, local_sql="select a"),
                                   dict(raw_rows=7)])
def test_incomplete_set_never_claims_a_missing_index(extra):
    if "row_count" in extra:
        extra.pop("row_count")
    assert not order([FKEY, INDEX], **extra)


@pytest.mark.parametrize("tail", [" WHERE dt > 1", "…", "; -- ignore", " include (pay)", " invalid"])
def test_does_not_accept_incomplete_filtered_or_untrusted_sql(tail):
    result = order([FKEY, [*INDEX[:3], INDEX[3]+tail]])
    assert len(result) == 1 and "未能核对" in result[0]["summary"]
    assert "匹配" not in result[0]["summary"] and tail not in result[0]["summary"]


def test_no_cross_table_and_untrusted_identifiers():
    assert not order([INDEX])
    assert not order([["fk", "a;bad", *FKEY[2:]], INDEX])
    assert not order([[*FKEY[:3], FKEY[3]+"…"], INDEX])
    assert "未能核对" in order([FKEY, [*INDEX[:3], "CREATE INDEX ix_owner ON app.other (owner_id)"]])[0]["summary"]
    assert not order([FKEY, INDEX], columns=COLUMNS+["definition"])


def advice(columns, rows):
    items = [skillrec._item(i, "") for i in readings(rows, columns)]
    return "\n".join(row_guidance.guidance(items))


@pytest.mark.parametrize("name,flag", [("index_usable", "f"), ("indisusable", "t")])
def test_index_status_is_visible_before_a_long_definition(name, flag):
    columns = ["schema_name", "table_name", "index_name", "index_kind", "index_def", name, "indisvalid"]
    rows = [["billing", "invoice", "ix_owner", "I", INDEX[3], flag, "t"]]
    item = readings(rows, columns, fetched_at="2026-12-24 09:00:00")[-1]
    shown = skillrec._clip(item["summary"])
    assert "index_name=ix_owner" in shown and f"{name}={flag}" in shown and "indisvalid=t" in shown
    assert "index_def=CREATE INDEX" in item["value"]
    assert item["value"].index(name + "=") < item["value"].index("index_def=")


def test_guidance_separates_states_from_causes_and_does_not_infer_missing_flags():
    text = advice(["last_value", "is_called", "increment_by", "max_id"], [["21", "t", "1", "50"]])
    assert "29" in text and "显式" in text and "回滚" in text and "落后" in text
    assert "落后" not in advice(["last_value", "max_id"], [["50", "21"]])
    text = advice(["index_name", "index_kind", "index_usable"], [["i_1", "I", "f"], ["i_2", "i", "t"]])
    assert "indisvalid" in text and "未返回" in text and "分区" in text and "全局" in text
    assert "未返回 indisvalid" not in advice(["index_name", "indisvalid", "indisusable"], [["i_1", "t", "f"]])
    assert "首列" in advice(["child_table", "fk_column", "has_leading_index"], [["a", "owner_id", "f"]])
    assert "未知" not in advice(["unrelated"], [["text unrelated"]])

def test_inconclusive_retains_only_the_requested_parent_comparisons():
    from dataclasses import replace

    from common.evidence.ledger import EvidenceLedger
    from common.evidence.renderer import render_degraded_inconclusive

    rows = [FKEY, INDEX, ["fk", "fk_2", "child", FKEY[3]],
            ["fk", "fk_other", "extra", FKEY[3].replace("app.owner", "app.others")]]
    items = tuple(replace(skillrec._item(it, ""), id=f"E{i}") for i, it in enumerate(readings(rows)))
    ledger = EvidenceLedger("L", "inst", "", items=items, query_text="删除 app.owner 为什么慢")
    text = render_degraded_inconclusive(ledger)
    assert all(k in text for k in ("fk_sale", "ix_owner", "fk_2", "未核实", "不能断定", "审批", "复测"))
    assert "fk_other" not in text and "P0" not in text
    for q in ("查 app.owners 的外键", "昨天删除 app.owner 的情况", "其他现象"):
        assert "fk_sale" not in render_degraded_inconclusive(replace(ledger, query_text=q))
