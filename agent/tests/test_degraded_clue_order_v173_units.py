"""「还不能确定根因」收口的最强线索取法(common/evidence/degraded.py,v1.7.3 rc9)。

机制:
  1. 所引读数里,对象是最后一次提交的根因 primary_object 的先当线索,其余照提交的编号顺序;
  2. 文字读数(计划条件里的函数易变性这类,没有数字)截到第一个括号前、够短的照用;截短过、以冒号收尾的不用;
  3. 取值为 0 的读数、榜外「未列入」合计不当最强线索;
  4. 不传 primary、不开文字读数时,别处(首诊候选等)的读数取法与之前一致。
样例是通用假名字与虚构数值。
"""
from common.evidence import degraded, renderer
from common.evidence.ledger import EvidenceItem, EvidenceLedger
from common.evidence.schema import StructuredJudgment
from common.skillrecord.base import EXCLUDED_METRIC


def _item(eid, metric, value, objects, category="计划条件里的自定义函数", ts=""):
    return EvidenceItem.from_dict({"id": eid, "source": "record:gaussdb-x", "kind": "measured", "category": category,
                                   "metric": metric, "summary": "%s 的 %s = %s" % ("、".join(objects), metric, value),
                                   "value": value, "objects": list(objects), "ts": ts})


PLAN = _item("E2", "condition_udf", "Filter: ((cat)::text = (s1.f_cut(1, '|', 2))…", ("1001",), category="计划风险")
VOLATILE = _item("E3", "易变性", "不是 immutable（volatile 或 stable；没声明时默认 volatile）", ("s1.f_cut", "1001"))
UNLISTED = _item("E4", EXCLUDED_METRIC, 51076.53, ("2002", "2003"), category="Top SQL（时段增量）")
IDLE_ZERO = _item("E5", "call_sec", 0, ("会话 77", "s1.f_cut"), category="正在执行该过程的会话")
SURGE = _item("E6", "平均活跃会话", 85.2, ("app-x",), category="按分钟活跃会话", ts="08:18")
CITED = [PLAN, UNLISTED, IDLE_ZERO, SURGE, VOLATILE]


def test_primary_object_readings_come_first_and_weak_ones_are_dropped():
    order = degraded.clue_order(CITED, primary=("1001",))
    assert [it.id for it in order] == ["E2", "E3", "E6"]
    assert [it.id for it in degraded.clue_order(CITED)] == ["E2", "E6", "E3"]       # 没有 primary 时照编号顺序


def test_clue_uses_the_root_cause_text_reading_instead_of_zero_or_unlisted_totals():
    clue = degraded._cited_clue(CITED, primary=("sql_id=1001",))
    assert "不是 immutable" in clue.text and "volatile 或 stable" not in clue.text
    assert "51076.53" not in clue.text and "call_sec" not in clue.text
    assert "Filter" not in clue.text                                       # 截短过的计划原文不当读数


def test_text_readings_are_opt_in_and_trimmed_before_the_bracket():
    assert degraded.reading_text(VOLATILE) == ""                           # 默认取法不变:没有数字的取值不说
    assert "易变性" in degraded.reading_text(VOLATILE, text_ok=True)
    assert degraded._short_text("不是 immutable（volatile）") == "不是 immutable"
    assert degraded._short_text("Filter: ((a)") == ""
    assert degraded._short_text("x" * 40) == ""
    assert degraded._short_text("计划…截短") == ""


def test_zero_and_unlisted_are_weak_but_small_numbers_are_not():
    assert degraded._weak(IDLE_ZERO) and degraded._weak(UNLISTED)
    assert degraded._weak(_item("E9", "m", "0.0", ("a",)))
    assert not degraded._weak(SURGE) and not degraded._weak(_item("E9", "m", 0.4, ("a",)))
    assert not degraded._weak(_item("E9", "m", False, ("a",)))


def test_primary_objects_split_and_keep_order():
    judgment = StructuredJudgment.from_dict({"status": "potential", "root_causes": [
        {"title": "a", "primary_object": "1001", "evidence_ids": ["E2"]},
        {"title": "b", "primary_object": "s1.t_a、1001 / s1.t_b", "evidence_ids": ["E3"]}]})
    assert renderer.primary_objects(judgment) == ("1001", "s1.t_a", "s1.t_b")
    assert renderer.primary_objects(None) == ()


def test_render_degraded_inconclusive_takes_the_primary_reading():
    ledger = EvidenceLedger(ledger_id="L", instance_key="k", env_summary="", query_text="今天比昨天慢",
                            items=tuple(CITED))
    ids = [it.id for it in CITED]
    before = renderer.render_degraded_inconclusive(ledger, cited=ids)
    after = renderer.render_degraded_inconclusive(ledger, cited=ids, primary=("1001",))
    assert "51076.53" not in after and "call_sec" not in after and "不是 immutable" in after
    assert "51076.53" not in before                                      # 弱读数不论有没有 primary 都不当线索
