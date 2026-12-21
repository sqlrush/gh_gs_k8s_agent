"""写作素材 · 讲清机制的关键读数:计划条件里自定义函数的易变性 / 调用次数、事务号跨度(v1.7.3)。

这几类读数是讲「为什么会这样」要引的数字;根因没直接引用时原先落进「正文禁提」,正文就缺了机制的读数。
现在记进 MECHANISM_METRICS:与根因同一对象的单列一节;节点级(对象只是「实例」)的事务号跨度,与根因所引读数
同一次取数(来源、类别、时刻相同)也单列。指标名与技能输出逐字对齐。名称、数字都是合成输入。
"""
import pathlib
import sys

_ROOT = pathlib.Path(__file__).resolve().parents[1]
sys.path.insert(0, str(_ROOT))
sys.path.insert(0, str(_ROOT / "skills" / "gaussdb-vacuum" / "scripts"))

import xidspan  # noqa: E402
from common.evidence import key_readings  # noqa: E402
from common.evidence.ledger import EvidenceItem, EvidenceLedger  # noqa: E402
from common.evidence.schema import StructuredJudgment  # noqa: E402
from common.skillrecord import findings_env, udfcond  # noqa: E402

AT = "2030-03-02 09:00:00"
LATER = "2030-03-02 09:30:00"
NEXT_XID = 5_000_000_000


def _judgment(primary, ids, title="合成根因"):
    return StructuredJudgment.from_dict({"status": "confirmed", "root_causes": [{
        "primary_object": primary, "title": title, "db_mechanism": "", "evidence_ids": list(ids),
        "confirm_check": {"exists_ids": [ids[0]], "time_match_ids": [ids[0]], "magnitude_ids": [ids[0]],
                          "chain_closed_ids": list(ids)}}], "actions": []})


def _ledger(*items):
    return EvidenceLedger("20300302-090000-abcdefabcdef", "inst__db", "GaussDB 集中式", items=items,
                          query_text="合成问题", eval_window={"begin": "now", "end": "now", "mode": "now"})


def _vacuum_items():
    lag = [{"node": "dn_a", "oldest_xmin": 100, "next_xid": NEXT_XID}]
    slot = [{"source": "replication_slot", "identifier": "slot_a",
             "detail": "xmin= catalog_xmin=200 active=false"}]
    found = xidspan.findings(slot, lag)
    return findings_env.convert_vacuum({"checked_at": AT, "findings": [f.to_dict() for f in found]})


# ---------------------------------------------------------------- 指标名与技能输出对齐

def test_udf_condition_metrics_are_mechanism_readings():
    for metric in (udfcond.VOLATILITY_METRIC, udfcond.CALLS_METRIC, udfcond.CALLS_CAP_METRIC):
        assert metric in key_readings.MECHANISM_METRICS


def test_xid_span_metric_names_match_what_the_vacuum_skill_records():
    metrics = {row["metric"] for row in _vacuum_items()}
    assert "最老 xmin 落后下一个事务号" in metrics and "catalog_xmin 与当前事务号的差值" in metrics
    assert metrics <= key_readings.MECHANISM_METRICS
    source = (_ROOT / "skills" / "gaussdb-vacuum" / "scripts" / "xidspan.py").read_text(encoding="utf-8")
    assert "最老 xmin 落后下一个事务号" in source and "%s 与当前事务号的差值" in source
    assert set(key_readings.XID_SPAN_METRICS) == {"最老 xmin 落后下一个事务号"} | {
        "%s 与当前事务号的差值" % key for key in ("catalog_xmin", "xmin")}


# ---------------------------------------------------------------- 与根因同一对象

SLOW = EvidenceItem("E1", "record:gaussdb-sqltune", "SQL 7001 单次耗时 2.0 ms 升至 6.0 ms", category="计划",
                    metric="单次耗时(ms)", value=6.0, objects=("7001",), ts=AT)
VOLATILITY = EvidenceItem("E2", "record:gaussdb-sqltune", "计划条件里的自定义函数：fn_demo 的 易变性 = 未取到",
                          category=udfcond.CATEGORY, metric=udfcond.VOLATILITY_METRIC, value="未取到",
                          objects=("fn_demo", "7001"), ts=AT)
CALLS = EvidenceItem("E3", "record:gaussdb-sqltune", "计划条件里的自定义函数：fn_demo 的 每次执行调用次数 = 1200",
                     category=udfcond.CATEGORY, metric=udfcond.CALLS_METRIC, value=1200,
                     objects=("fn_demo", "7001"), ts=AT)
OTHER_SQL = EvidenceItem("E4", "record:gaussdb-sqltune", "计划条件里的自定义函数：fn_other 的 易变性 = volatile",
                         category=udfcond.CATEGORY, metric=udfcond.VOLATILITY_METRIC, value="volatile",
                         objects=("fn_other", "7002"), ts=AT)


def test_udf_readings_on_the_root_statement_are_listed_not_forbidden():
    ledger = _ledger(SLOW, VOLATILITY, CALLS, OTHER_SQL)
    lines, ids = key_readings.key_lines(ledger, _judgment("7001", ("E1",)), {"E1"})
    assert ids == {"E2", "E3"} and lines[1] == key_readings.HEAD
    assert any("fn_demo" in line and "未取到" in line for line in lines)


# ---------------------------------------------------------------- 节点级的事务号跨度

def _as_items(rows, ts=AT):
    out = []
    for n, row in enumerate(rows, 1):
        out.append(EvidenceItem("X%d" % n, "record:gaussdb-vacuum", row["summary"], category=row["category"],
                                metric=row["metric"], value=row["value"], objects=tuple(row["objects"]), ts=ts))
    return out


def test_instance_level_span_from_the_same_fetch_is_listed():
    lag, slot = _as_items(_vacuum_items())
    assert lag.metric == "最老 xmin 落后下一个事务号" and lag.objects == ("实例",)
    _, ids = key_readings.key_lines(_ledger(lag, slot), _judgment("复制槽 slot_a", (slot.id,)), {slot.id})
    assert ids == {lag.id}


def test_instance_level_span_from_another_fetch_stays_out():
    (lag, _), (_, slot) = _as_items(_vacuum_items(), ts=LATER), _as_items(_vacuum_items())
    _, ids = key_readings.key_lines(_ledger(lag, slot), _judgment("复制槽 slot_a", (slot.id,)), {slot.id})
    assert ids == set()
