"""统计 / 跟踪 / 采集类参数的作用机理(config_cause.COLLECT)与「还差」一行的内部用语(public_gaps,v1.7.3 rc9)。

守这几条:
  · 参数名里有采集类的类别词(track、stat(s)、instr、audit、sampl… 以下划线分开)就归采集类机理,不点具体参数名;
    规划器的统计目标仍归执行计划,别的参数不受影响;
  · 采集类参数作根因,要有变更时刻,还要受害语句同一项单次执行读数变更前一段、变更后一段且变更后更高;
    缺变更前的读数、变更后没有更高、变更没有时刻,哪一条缺了都不放行;
  · 证据门退回给提交者的原话不动;进素材「还差」一行的去掉内部用语(跨对象根因、作用机理登记、字段名、取数命令),
    只留给用户也通顺的部分;整条都是内部话的不进素材。
样例的参数名、语句号与数值都是虚构的。
"""
import pathlib
import sys

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parent))

import param_change_fixture as fx  # noqa: E402
from common.evidence import config_cause, grounding, public_gaps, renderer  # noqa: E402
from common.evidence.gate import validate  # noqa: E402
from common.evidence.schema import StructuredJudgment  # noqa: E402

PARAM = "track_demo_level"
RISE_GAP = "单次执行读数的对比"


def _avg(eid, value, begin, end, obj="1001"):
    return fx.item(eid, "record:gaussdb-topsql span --by time", "Top SQL（时段增量）", "avg_ms", value, [obj],
                   "评估时段 %s – %s，Top SQL（时段增量）：%s 的 avg_ms（平均耗时(毫秒)）= %s" % (begin, end, obj, value), end)


BEFORE = _avg("E2", 50.0, "2030-01-02 07:00:00", "2030-01-02 09:30:00")      # 变更区间 10:00–11:00 之前结束
AFTER = _avg("E3", 160.0, "2030-01-02 11:00:00", "2030-01-02 13:00:00")      # 后一次快照之后开始


def _root(evidence=("E1", "E2", "E3"), time_match=("E1", "E2", "E3"), param=PARAM):
    return fx.root(evidence=evidence, time_match=time_match,
                   title="%s 由 off 改成 on 后语句 1001 单次执行变慢" % param,
                   db_mechanism="%s 打开后语句 1001 每次执行多出采集开销，平均耗时上升" % param,
                   confirm_check={"exists_ids": ["E3"], "time_match_ids": list(time_match), "magnitude_ids": ["E3"],
                                  "chain_closed_ids": ["E3"]})


def _link(items, root=None):
    rc = StructuredJudgment.from_dict(fx.judgment(root or _root())).confirmed_root_causes()[0]
    return config_cause.link(rc, fx.ledger(items))


def test_collection_parameters_are_matched_by_category_words_not_by_name():
    for name in (PARAM, "demo_stats_level", "enable_demo_instr", "audit_demo_state", "demo_sample_interval"):
        assert config_cause.mechanism_of(name) == config_cause.COLLECT[1:], name
    assert config_cause.mechanism_of("default_statistics_target")[1] == "执行计划改变"
    assert config_cause.mechanism_of("statement_timeout")[1] == "语句 / 会话超时被取消"
    assert config_cause.mechanism_of("work_mem")[1] == "排序 / 哈希放不下、写临时文件"
    for name in ("application_name", "foo_bar_size", "demo_status_flag"):
        assert config_cause.mechanism_of(name) is None, name


def test_timed_change_with_a_per_run_rise_passes():
    found = _link([fx.guc_record(param=PARAM, old="off", new="on", unit=""), BEFORE, AFTER])
    assert found.ok, found.missing
    assert {"E1", "E2"} <= found.allowed


def test_missing_before_reading_or_no_rise_or_no_change_time_is_rejected():
    record = fx.guc_record(param=PARAM, old="off", new="on", unit="")
    only_after = _link([record, AFTER], _root(evidence=("E1", "E3"), time_match=("E1", "E3")))
    assert not only_after.ok and any(RISE_GAP in m for m in only_after.missing)
    lower = _link([record, BEFORE, _avg("E3", 40.0, "2030-01-02 11:00:00", "2030-01-02 13:00:00")])
    assert not lower.ok and any(RISE_GAP in m for m in lower.missing)
    other = _link([record, _avg("E2", 50.0, "2030-01-02 07:00:00", "2030-01-02 09:30:00", obj="2002"), AFTER])
    assert not other.ok and any(RISE_GAP in m for m in other.missing)
    untimed = _link([fx.guc_record(scope=fx.UNTIMED_SCOPE, param=PARAM, old="off", new="on", unit=""), BEFORE, AFTER])
    assert not untimed.ok and any("没有变更时刻" in m for m in untimed.missing)


def test_spill_parameters_keep_their_rules():
    ledger = fx.ledger(fx.standard_items())
    assert [v.message for v in validate(ledger, StructuredJudgment.from_dict(fx.judgment())).violations
            if v.rule == "gate2.causal_support"] == []


def test_gap_line_keeps_only_what_the_user_can_read():
    items = [fx.guc_record(param="foo_bar_size"), fx.avg_ms(), fx.calls(), fx.spill_after(), fx.spill_before()]
    data = fx.judgment(fx.root(title="foo_bar_size 改小后语句 1001 变慢", db_mechanism="foo_bar_size 改小后语句 1001 变慢"))
    rc = StructuredJudgment.from_dict(data).confirmed_root_causes()[0]
    ledger = fx.ledger(items)
    returned = [detail for _, detail in grounding.proof_errors(rc, ledger)]
    assert any("没有登记可核对的作用机理" in d for d in returned)                 # 退回给提交者的原话不动
    gaps = "；".join(renderer.confirm_gaps(rc, ledger))
    assert "foo_bar_size 的这次变更怎样影响到 1001，还没有能核对的读数" in gaps
    assert not any(word in gaps for word in ("跨对象根因", "作用机理", "primary_object", "evidence_ids", "record gaussdb"))


def test_public_text_drops_internal_clauses_and_keeps_the_lead():
    cross = "%s（E6 的对象是 实例）：%s" % (grounding.CROSS_OBJECT, grounding.CROSS_CONDITION)
    # v1.7.8:跨对象的引子换成读者能懂的缺口,不再照留「E6 的对象是」(test_inspect_source_wording_v178_units.py)
    assert public_gaps.public(cross) == "%s（现有读数记的是实例）" % public_gaps.CROSS_GAP
    untimed = ("参数变更作根因的证据不全：变更记录 E1 没有变更时刻（重新 record gaussdb-changes --begin-snap <前一次快照>；"
               "或引用平台参数修改历史）；primary_object 写受害对象（语句号 / 表），变更记录编号放进 evidence_ids")
    assert public_gaps.public(untimed) == "参数变更作根因的证据不全：变更记录 E1 没有变更时刻"
    plain = "缺 1001 在变更之后变慢的实测（读数时段要在变更时刻之后；快照差异是在后一次快照之后）"
    assert public_gaps.public(plain) == plain
    assert public_gaps.public("primary_object 写受害对象（语句号 / 表）") == ""
