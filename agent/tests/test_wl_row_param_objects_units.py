"""白名单逐行读数的对象:调用参数里点名的业务对象挂到每一行上;带前缀的模式列与对象列成对拼(v1.7.3 rc7)。

曾经:条目按参数(模式名 + 表名)取某张父表的外键,行里只有 child_schema / child_table。判断的根因写父表,
证据门在所引的逐行读数里认不出它(父表只在调用参数里),判断三次被当成对象没依据退回后收口。
现在:
  · 调用参数里的业务对象(与 query_targets 同一口径 _param_objects)挂到该条目每一行读数的对象上;
  · child_* / parent_* / ref_* / referenced_* 这类前缀的模式列与同前缀的对象列拼成「模式.对象」;
    同前缀没有模式列时照旧用不带前缀的模式列;库名、账号这类列不拼;最多 3 个。
名称、数字都是合成输入。
"""
import time

from common.evidence.ledger import EvidenceItem, EvidenceLedger
from common.evidence.submission import prepare_submission
from common.skillrecord import whitelist as wlrec

FK_COLS = ["conname", "child_schema", "child_table", "fk_column", "has_leading_index"]
FK_ROWS = [["fk_bill_m1", "shop", "t_bill", "member_id", "f"], ["fk_addr_m2", "shop", "t_addr", "member_id", "t"]]


def _payload(columns=FK_COLS, rows=FK_ROWS, params=None):
    return {"entry": {"id": "9101", "name": "ext.fk_probe_abc123", "origin": "ext",
                      "sources": ["pg_constraint", "pg_class", "pg_namespace"]},
            "params": {"schema_name": "shop", "table_name": "t_member"} if params is None else params,
            "exec_db": "postgres", "raw_rows": len(rows), "truncated": False, "local_sql": None, "columns": columns,
            "rows": rows, "row_count": len(rows), "saved_to": None, "fetched_at": "2030-01-02 10:00:00"}


def _readings(payload):
    return [it for it in wlrec.convert(payload) if it["metric"] != wlrec.OVERVIEW]


def test_param_object_and_prefixed_pair_are_on_every_row():
    first, second = _readings(_payload())
    assert first["objects"] == ["conname=fk_bill_m1，child_schema=shop，child_table=t_bill", "shop.t_bill", "shop.t_member"]
    assert second["objects"][1:] == ["shop.t_addr", "shop.t_member"]


def test_each_prefix_pairs_with_its_own_schema():
    cols = ["parent_schema", "parent_table", "ref_schema", "ref_table", "child_table", "n_rows"]
    (row,) = _readings(_payload(cols, [["s_a", "t_head", "s_b", "t_line", "t_free", 3]], params={}))
    assert row["objects"][1:] == ["s_a.t_head", "s_b.t_line"]           # child_table 没有同前缀、也没有不带前缀的模式列


def test_unprefixed_schema_still_covers_prefixed_objects_without_their_own_schema():
    cols = ["nspname", "child_table", "referenced_schema", "referenced_table", "n_rows"]
    (row,) = _readings(_payload(cols, [["s_c", "t_kid", "s_d", "t_mom", 7]], params={}))
    assert row["objects"][1:] == ["s_c.t_kid", "s_d.t_mom"]


def test_database_and_account_columns_and_non_object_params_are_not_attached():
    cols = ["child_schema", "child_datname", "child_usename", "state", "n_rows"]
    (row,) = _readings(_payload(cols, [["s_e", "db_x", "u_x", "active", 1]],
                                params={"db_name": "db_x", "limit": "50", "user_name": "u_x"}))
    assert row["objects"] == ["child_schema=s_e，child_datname=db_x，child_usename=u_x"]


def test_rows_without_params_add_only_the_row_name():
    (row,) = _readings(_payload(["table_name", "index_name", "indisvalid"], [["t_orders", "ix_orders_day", "t"]],
                                params={}))
    # 没有参数对象可挂;行里没有模式列,取一个名称列的值(v1.7.3 rc9,索引先于表)
    assert row["objects"] == ["table_name=t_orders，index_name=ix_orders_day", "ix_orders_day"]


def _ledger():
    items = [EvidenceItem("E1", "triage.time_model", "本次前台采样：活跃会话 0 个，等锁会话 0 个", category="time_model",
                          metric="active_sessions", value=0, ts="2030-01-02 09:59:50")]
    for n, row in enumerate(_readings(_payload()), 2):
        items.append(EvidenceItem("E%d" % n, "record:gaussdb-whitelist run", row["summary"], category=row["category"],
                                  metric=row["metric"], value=row["value"], objects=tuple(row["objects"]), ts=row["ts"]))
    return EvidenceLedger("20300102-100000-abcdefabcdef", "inst__db", "GaussDB 集中式", items=tuple(items),
                          started_at=time.time(), query_text="删除 shop.t_member 的注销会员很慢",
                          eval_window={"begin": "now", "end": "now", "mode": "now"})


def test_a_root_naming_the_parent_from_params_is_supported_by_the_rows():
    judgment = {"status": "potential", "root_causes": [{
        "title": "shop.t_member 的子表 shop.t_bill 外键列没有前导索引，逐行删除时每次都要扫子表",
        "primary_object": "shop.t_member", "evidence_ids": ["E2"], "missing": "还差删除时段的执行计划"}], "actions": [],
        "kb_adoption": {"precedent_matched": False, "precedent_note": "知识库没有对应先例", "adopted_rule_ids": []}}
    checked = prepare_submission(_ledger(), judgment)
    assert not [v for v in checked.result.violations if v.rule == "gate2.unsupported_object"], checked.result.violations
