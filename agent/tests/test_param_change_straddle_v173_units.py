"""参数变更作根因:读数时段跨在变更区间上、先后定不了时单独写出(config_cause.STRADDLE,v1.7.3 rc10)。

守这几条:
  · 受害对象同一机理的读数时段与变更区间相交(既不在变更前结束、也不在变更后开始),缺前或缺后时,
    报一条「读数时段和参数变更区间重叠，分不出在变更前还是变更后」,不再报「缺变更之后 / 之前的实测」;
  · 括注给提交者两条出路(缩到紧邻变更的两次快照、把读数时段切到区间两侧),进素材「还差」时去掉,只留前一句;
  · 前后各有一段不重叠的读数时照旧放行;读数都在区间之外时照旧报缺前缺后。
样例的参数名、语句号、时刻与数值都是虚构的(变更区间见 param_change_fixture.TIMED_SCOPE:10:00–11:00)。
"""
import pathlib
import sys

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parent))

import param_change_fixture as fx  # noqa: E402
from common.evidence import config_cause, public_gaps  # noqa: E402
from common.evidence.schema import StructuredJudgment  # noqa: E402

PARAM = "track_demo_level"
OVERLAP = "读数时段和参数变更区间（2030-01-02 10:00 至 2030-01-02 11:00）重叠，分不出在变更前还是变更后"


def _avg(eid, value, begin, end, obj="1001"):
    return fx.item(eid, "record:gaussdb-topsql span --by time", "Top SQL（时段增量）", "avg_ms", value, [obj],
                   "评估时段 %s – %s，Top SQL（时段增量）：%s 的 avg_ms（平均耗时(毫秒)）= %s" % (begin, end, obj, value), end)


def _link(*readings):
    ids = ["E1", *(it.id for it in readings)]
    root = fx.root(evidence=tuple(ids), time_match=tuple(ids),
                   title="%s 由 off 改成 on 后语句 1001 单次执行变慢" % PARAM,
                   db_mechanism="%s 打开后语句 1001 每次执行多出采集开销，平均耗时上升" % PARAM,
                   confirm_check={"exists_ids": [ids[-1]], "time_match_ids": ids, "magnitude_ids": [ids[-1]],
                                  "chain_closed_ids": [ids[-1]]})
    rc = StructuredJudgment.from_dict(fx.judgment(root)).confirmed_root_causes()[0]
    return config_cause.link(rc, fx.ledger([fx.guc_record(param=PARAM, old="off", new="on", unit=""), *readings]))


EARLY = _avg("E2", 50.0, "2030-01-02 07:00:00", "2030-01-02 09:30:00")         # 变更开始前结束
LATE = _avg("E3", 160.0, "2030-01-02 11:00:00", "2030-01-02 13:00:00")         # 变更结束后开始
EARLY_ACROSS = _avg("E2", 50.0, "2030-01-02 08:00:00", "2030-01-02 10:30:00")  # 跨进变更区间
LATE_ACROSS = _avg("E3", 160.0, "2030-01-02 10:30:00", "2030-01-02 13:00:00")  # 从变更区间里开始


def test_readings_across_the_change_window_are_reported_as_undecidable_order():
    found = _link(EARLY_ACROSS, LATE_ACROSS)
    assert not found.ok
    overlap = [m for m in found.missing if OVERLAP in m]
    assert len(overlap) == 1 and "E2、E3" in overlap[0]
    assert not any(m.startswith("缺 1001 在变更之后") or m.startswith("缺变更之前") for m in found.missing)


def test_one_side_across_still_names_the_overlap_instead_of_the_missing_side():
    found = _link(EARLY_ACROSS, LATE)
    assert not found.ok and any(OVERLAP in m and "E2" in m for m in found.missing)
    assert not any(m.startswith("缺变更之前") for m in found.missing)


def test_the_way_out_is_for_the_submitter_and_the_material_keeps_the_first_sentence():
    detail = next(m for m in _link(EARLY_ACROSS, LATE_ACROSS).missing if OVERLAP in m)
    assert "gaussdb-changes" in detail and "区间两侧" in detail
    assert public_gaps.public(detail) == "1001 的" + OVERLAP


def test_clean_before_and_after_still_pass_and_outside_readings_keep_the_old_gaps():
    assert _link(EARLY, LATE).ok
    found = _link(_avg("E2", 50.0, "2030-01-02 07:00:00", "2030-01-02 08:00:00"))
    assert not any(OVERLAP in m for m in found.missing)
    assert any(m.startswith("缺 1001 在变更之后") for m in found.missing)
