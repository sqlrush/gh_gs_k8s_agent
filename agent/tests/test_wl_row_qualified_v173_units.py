"""白名单逐行读数的对象补上「模式.对象」;索引目录的取数算索引证据(v1.7.3)。

曾经:白名单条目取回某张表上各索引的状态,行对象只记成「nspname=s，table_name=t，index_name=i」这种「列=值」串。
判断里写「s.t」「s.i」,证据门在所引读数里认不出这个对象,整份判断被当成对象没依据退回;离收尾不到半分钟时
直接收口成「还不能确定根因」,取到的读数和处置全丢。重建索引的处置又因所引读数里没有「索引 / 扫描」字样被整条舍弃。
现在:
  · 行里有模式列时,同一行里列名像对象名(表、索引、序列……)的列补成「模式.对象」放在「列=值」串后面(最多 3 个);
    库名、应用名、账号、状态这类列不拼;没有模式列时照旧;
  · 判断写「模式.对象」时,所引的白名单行能证实它;
  · 索引处置所引的读数是索引目录的取数(索引名列、indis* 状态列)时,算有索引证据。
名称、数字都是合成输入。
"""
import time

from common.evidence import grounding
from common.evidence.ledger import EvidenceItem, EvidenceLedger
from common.evidence.schema import ActionItem
from common.evidence.submission import prepare_submission
from common.skillrecord import whitelist as wlrec

COLS = ["nspname", "table_name", "index_name", "indisready", "indisvalid"]
ROWS = [["s1", "t_orders", "ix_orders_day", "t", "t"], ["s1", "t_orders", "ux_orders_no", "f", "t"]]


def _payload(columns=COLS, rows=ROWS):
    return {"entry": {"id": "9001", "name": "ext.probe_idx", "origin": "ours", "sources": ["pg_index", "pg_class"]},
            "params": {"schema_name": "s1", "table_name": "t_orders"}, "exec_db": "postgres", "raw_rows": len(rows),
            "truncated": False, "local_sql": None, "columns": columns, "rows": rows, "row_count": len(rows),
            "saved_to": None, "fetched_at": "2030-01-02 10:00:00"}


def _readings(payload):
    return [it for it in wlrec.convert(payload) if it["metric"] != wlrec.OVERVIEW]


def test_rows_with_a_schema_column_also_name_the_qualified_objects():
    first, second = _readings(_payload())
    assert first["objects"] == ["nspname=s1，table_name=t_orders，index_name=ix_orders_day", "s1.t_orders", "s1.ix_orders_day"]
    assert second["objects"][1:] == ["s1.t_orders", "s1.ux_orders_no"]


def test_database_account_and_status_columns_are_not_qualified():
    cols = ["schemaname", "datname", "usename", "state", "relname"]
    (row,) = _readings(_payload(cols, [["s2", "db_a", "u_app", "active", "t_pay"]]))
    assert row["objects"][1:] == ["s2.t_pay", "s1.t_orders"]       # 末尾是调用参数里的对象(v1.7.3 rc7 起每行都挂)


def test_attribute_columns_are_not_qualified_as_objects():
    """v1.7.3 rc8:只认名称类的列。index_kind=I、relkind=r 这类属性取值不再拼成「模式.I」「模式.r」。"""
    cols = ["schema_name", "table_name", "index_name", "index_kind", "index_def", "index_usable"]
    (row,) = _readings(_payload(cols, [["s1", "t_orders", "ux_orders_no", "I",
                                        "CREATE UNIQUE INDEX ux_orders_no ON s1.t_orders (order_no)", "f"]]))
    assert row["objects"][1:] == ["s1.t_orders", "s1.ux_orders_no"]
    readings = _readings(_payload(["nspname", "relname", "relkind", "relpages"], [["s2", "t_pay", "r", 12]]))
    assert readings and all("s2.r" not in it["objects"] and "s2.t_pay" in it["objects"] for it in readings)
    assert wlrec._param_objects({"schema_name": "s1", "index_kind": "I", "table_name": "t_a"}) == ["s1.t_a"]


def test_rows_without_a_schema_column_are_not_qualified():
    (row,) = _readings(_payload(["table_name", "index_name", "indisvalid"], [["t_orders", "ix_orders_day", "t"]]))
    # 行里不拼「模式.对象」;v1.7.3 rc9 起取一个名称列的值(索引先于表,见 test_wl_row_bare_name_v173_units);参数对象照挂
    assert row["objects"] == ["table_name=t_orders，index_name=ix_orders_day", "ix_orders_day", "s1.t_orders"]


def _ledger():
    items = [EvidenceItem("E1", "triage.time_model", "本次前台采样：活跃会话 0 个，等锁会话 0 个", category="time_model",
                          metric="active_sessions", value=0, ts="2030-01-02 09:59:50")]
    for n, row in enumerate(_readings(_payload()), 2):
        items.append(EvidenceItem("E%d" % n, "record:gaussdb-whitelist run", row["summary"], category=row["category"],
                                  metric=row["metric"], value=row["value"], objects=tuple(row["objects"]), ts=row["ts"]))
    return EvidenceLedger("20300102-100000-abcdefabcdef", "inst__db", "GaussDB 集中式", items=tuple(items),
                          started_at=time.time(), query_text="按单号查 s1.t_orders 变慢",
                          eval_window={"begin": "now", "end": "now", "mode": "now"})


def test_a_root_named_by_schema_and_object_is_supported_by_the_row():
    judgment = {"status": "potential", "root_causes": [{
        "title": "s1.t_orders 上的索引 s1.ux_orders_no 状态异常，按单号查询用不上它", "primary_object": "s1.t_orders",
        "evidence_ids": ["E3"], "missing": "还差故障时段的执行计划"}], "actions": [],
        "kb_adoption": {"precedent_matched": False, "precedent_note": "知识库没有对应先例", "adopted_rule_ids": []}}
    checked = prepare_submission(_ledger(), judgment)
    assert not [v for v in checked.result.violations if v.rule == "gate2.unsupported_object"], checked.result.violations


def test_index_catalog_rows_count_as_index_evidence():
    rows = [it for it in _ledger().items if it.id == "E3"]
    act = ActionItem(priority="P1", owner="dba", text="由 DBA 重建索引 s1.ux_orders_no", kind="建索引", executor="DBA")
    assert grounding._action_mechanism_error(act, rows, ()) == ""
    other = [EvidenceItem("E9", "record:gaussdb-whitelist run", "条目 #9002：datname=db_a，numbackends=3", category="x",
                          metric="numbackends", value=3, objects=("datname=db_a",))]
    assert grounding._action_mechanism_error(act, other, ()) == "建议的索引处置缺少所挂根因的查询计划、扫描或索引证据"


def test_degraded_close_out_states_whitelist_row_readings():
    # 收口成「还不能确定根因」时,白名单逐行读数(没有数值列)也说得出:对象取补全的「模式.对象」,对象列之外的列写成「列 为 值」
    from common.evidence import degraded
    rows = [it for it in _ledger().items if it.id in ("E3", "E2")]
    text, _ = degraded.readings_text(rows)
    # v1.7.3 rc9:布尔格就地带译文(common/boolflag)
    assert "白名单条目 #9001 取到 s1.ux_orders_no 的 indisready 为 f（否）、indisvalid 为 t（是）" in text
    assert "s1.ix_orders_day 的 indisready 为 t" in text and text.startswith("2030-01-02 10:00:00，")
    assert "nspname" not in text and "table_name" not in text
