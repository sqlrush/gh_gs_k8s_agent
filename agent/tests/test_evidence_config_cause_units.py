"""证据门 · 参数变更作根因(common/evidence/config_cause.py,v1.7.0)。

钉住:根因点名受害语句、把参数变更记录放进证据时,三类证据齐了才放行 —— 变更记录(旧值、新值、时刻)、
受害语句在变更之后劣化且变更之前同一机理正常(时间对得上)、受害语句的实测里有该参数的作用机理;
缺哪类就照旧拒,并在退回原因里点名缺什么。参数覆盖(此刻状态、没有设置时间)不是变更记录,仍按「另一个对象」拒。
样例是通用假名字。
"""
import pathlib
import sys

_ROOT = pathlib.Path(__file__).resolve().parents[1]
sys.path.insert(0, str(_ROOT))
sys.path.insert(0, str(pathlib.Path(__file__).resolve().parent))

import param_change_fixture as fx  # noqa: E402
from common.evidence import grounding  # noqa: E402
from common.evidence.gate import validate  # noqa: E402
from common.evidence.schema import RootCause, StructuredJudgment  # noqa: E402
from common.evidence.submission import prepare_submission  # noqa: E402


def _causal(ledger, data):
    return [v.message for v in validate(ledger, StructuredJudgment.from_dict(data)).violations
            if v.rule == "gate2.causal_support"]


def test_parameter_change_with_record_timing_and_mechanism_is_a_root_cause():
    ledger = fx.ledger(fx.standard_items())
    assert _causal(ledger, fx.judgment()) == []
    result = prepare_submission(ledger, fx.judgment())
    assert result.result.ok, result.result.violations
    assert result.judgment.status == "confirmed"
    assert result.judgment.confirmed_root_causes()[0].title.startswith("work_mem 由 64MB 改成 4MB")


def test_the_change_record_alone_used_to_be_another_object():
    """同一份判断,去掉变更前的读数:不再是「条件引用了另一个对象的记录」,而是点名缺哪类证据。"""
    ledger = fx.ledger(fx.standard_items())
    messages = _causal(ledger, fx.judgment(fx.root(time_match=("E1", "E4"))))
    assert any("缺变更之前同一机理的实测" in m for m in messages), messages
    assert not any(m.startswith("条件引用了另一个对象的记录") for m in messages)


def test_missing_mechanism_is_rejected():
    items = [fx.guc_record(), fx.avg_ms(), fx.calls(), fx.scan_after(), fx.spill_before()]
    messages = _causal(fx.ledger(items), fx.judgment())
    assert any("缺机理证据" in m and "排序 / 哈希放不下" in m for m in messages), messages


def test_change_record_without_change_time_is_rejected():
    items = [fx.guc_record(scope=fx.UNTIMED_SCOPE), fx.avg_ms(), fx.calls(), fx.spill_after(), fx.spill_before()]
    messages = _causal(fx.ledger(items), fx.judgment())
    assert any("没有变更时刻" in m and "--begin-snap" in m for m in messages), messages


def test_reading_after_the_change_must_be_worse_than_before():
    items = [fx.guc_record(), fx.avg_ms(), fx.calls(), fx.spill_after(), fx.spill_before(amount="9000.00MiB")]
    messages = _causal(fx.ledger(items), fx.judgment())
    assert any("没有高于变更前" in m for m in messages), messages


def test_victim_reading_that_overlaps_the_change_does_not_count_as_after():
    late = fx.item("E4", "record:gaussdb-wdr collect", "Database Stat", "临时文件溢出", "5000.00MiB", ["1001"],
                   "WDR 快照 101 → 102（2030-01-02 10:00 – 2030-01-02 11:00，60 分钟），Database Stat：1001 的 临时文件溢出 = "
                   "5000.00MiB（发现 WDR_TEMP_SPILL）", "2030-01-02 11:00:00")
    items = [fx.guc_record(), fx.calls(), late, fx.spill_before()]
    data = fx.judgment(fx.root(evidence=("E1", "E4"), confirm_check=None))
    data["root_causes"][0]["confirm_check"] = {"exists_ids": ["E3"], "time_match_ids": ["E1", "E5", "E4"],
                                               "magnitude_ids": ["E4"], "chain_closed_ids": ["E4"]}
    messages = _causal(fx.ledger(items), data)
    # (rc10)跨在变更区间上的读数单独写成「先后定不了」,不再报「缺变更之后」
    assert any("分不出在变更前还是变更后" in m and "E4" in m for m in messages), messages


def test_snapshot_change_counts_from_the_later_snapshot():
    """快照差异给的是区间(变更发生在两次快照之间):读数时段从区间起点开始、跨过区间的,不算「变更之后」。"""
    inside = fx.item("E4", "record:gaussdb-wdr collect", "Database Stat", "临时文件溢出", "5000.00MiB", ["1001"],
                     "WDR 快照 101 → 104（2030-01-02 10:00 – 2030-01-02 13:00，180 分钟），Database Stat：1001 的 临时文件溢出 = "
                     "5000.00MiB（发现 WDR_TEMP_SPILL）", "2030-01-02 13:00:00")
    items = [fx.guc_record(), fx.avg_ms(), fx.calls(), inside, fx.spill_before()]
    messages = _causal(fx.ledger(items), fx.judgment())
    assert any("分不出在变更前还是变更后" in m for m in messages), messages      # (rc10)不算之后,写成先后定不了
    assert _causal(fx.ledger(fx.standard_items()), fx.judgment()) == []


def test_parameter_without_registered_mechanism_is_not_a_cross_object_cause():
    items = [fx.guc_record(param="foo_bar_size"), fx.avg_ms(), fx.calls(), fx.spill_after(), fx.spill_before()]
    data = fx.judgment(fx.root(title="foo_bar_size 改小后语句 1001 变慢", db_mechanism="foo_bar_size 改小后语句 1001 变慢"))
    messages = _causal(fx.ledger(items), data)
    assert any("没有登记可核对的作用机理" in m for m in messages), messages


def test_parameter_override_state_is_not_a_change_record():
    items = [fx.override_record(), fx.avg_ms(), fx.calls(), fx.spill_after(), fx.spill_before()]
    messages = _causal(fx.ledger(items), fx.judgment())
    assert any(m.startswith("条件引用了另一个对象的记录（") for m in messages), messages


def test_title_must_name_the_parameter_and_primary_object_stays_the_victim():
    ledger = fx.ledger(fx.standard_items())
    unnamed = _causal(ledger, fx.judgment(fx.root(title="语句 1001 排序落盘变慢", db_mechanism="语句 1001 排序写临时文件")))
    assert any("标题和机制里却没写这个参数" in m for m in unnamed), unnamed
    as_param = _causal(ledger, fx.judgment(fx.root(primary_object="work_mem")))
    assert any("primary_object 写受害对象" in m for m in as_param), as_param


def test_platform_parameter_history_is_a_timed_change_record():
    items = [fx.platform_history(), fx.avg_ms(), fx.calls(), fx.spill_after(), fx.spill_before()]
    data = fx.judgment(fx.root(evidence=("E6", "E2", "E4"), time_match=("E6", "E5", "E4")))
    assert _causal(fx.ledger(items), data) == []
    from common.evidence import config_cause
    found = config_cause.link(RootCause.from_dict(data["root_causes"][0]), fx.ledger(items))
    assert found.ok and found.change.param == "work_mem" and found.change.old == "64MB"


def test_roots_without_change_records_take_the_original_path():
    ledger = fx.ledger(fx.standard_items())
    plain = RootCause.from_dict(fx.root(evidence=("E2", "E4"), time_match=("E4",)))
    from common.evidence import config_cause
    assert not config_cause.link(plain, ledger).cited
    assert list(grounding.proof_errors(plain, ledger)) == []


def test_record_values_ground_the_numbers_written_in_other_units():
    rows = [fx.guc_record()]
    assert grounding.ungrounded_number("work_mem 由 64MB 改成 4MB", rows) == ""
    assert grounding.ungrounded_number("work_mem 由 32MB 改成 4MB", rows) == "32mb"
