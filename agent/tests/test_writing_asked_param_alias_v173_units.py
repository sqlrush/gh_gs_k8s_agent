"""写作素材 · 用户用中文说法问到的参数不进「正文禁提」(common/evidence/asked_readings.py、renderer.py,v1.7.3 rc8)。

曾经:超时类配置上限记进台账(对象就是参数名),判断没引用时参数名原样列进禁提;用户问「要不要调大超时」,
回答连「不建议调大」都写不了。原先只认用户原话里带下划线的参数名,中文说法认不出。现在:
  · 登记的中文说法(语句超时、锁等待超时……)出现在原话里就算问到这个参数:读数单列进「用户点名问到的读数」,不进禁提;
  · 笼统的「超时」只在紧挨调整类动词、或写成「超时参数 / 设置」时才算,问到全部超时类参数;
    「大面积超时」「老超时」这类描述现象的说法不算,素材与之前一样;
  · 判断里「已排除」的假设点到用户问到的参数时不进禁提;点到的不是参数(表名这类)或用户没问时照旧。
样例是手工构造的通用假名字(夹具沿用 test_writing_asked_readings_units)。
"""
import pytest

from common.evidence import asked_readings
from test_writing_asked_readings_units import TIMEOUT, _brief, _ledger, JUDGMENT  # noqa: F401
from common.evidence import renderer
from common.evidence.submission import prepare_submission

ALL_TIMEOUTS = set(asked_readings.PARAM_ALIASES)


@pytest.mark.parametrize("query, names", [
    ("要不要调大超时？", ALL_TIMEOUTS),
    ("超时要不要放宽一点", ALL_TIMEOUTS),
    ("把超时时间调大行不行", ALL_TIMEOUTS),
    ("超时参数现在是多少", ALL_TIMEOUTS),
    ("应用报语句超时，帮我看看", {"statement_timeout"}),
    ("锁等待超时设的多少", {"lockwait_timeout"}),
    ("空闲事务超时要不要开", {"idle_in_transaction_session_timeout"}),
    ("订单请求大面积超时，是谁挡住的？", set()),
    ("这几天接口老超时，帮我看看", set()),
    ("超时太多要不要扩容", set()),
    ("大面积超时后降低了流量", set()),
])
def test_chinese_wording_of_a_parameter_counts_as_asking(query, names):
    assert asked_readings.asked_names(query) == frozenset(names)


def test_asking_to_raise_the_timeout_lists_the_reading_instead_of_banning_it():
    head, excluded = _brief("最近接口老是报错，要不要调大超时？")
    assert asked_readings.ASKED_HEAD in head and "- [E10] " + TIMEOUT.summary in head
    assert "statement_timeout" not in excluded
    assert "datname=archivedb" in excluded, "无关对象的读数照旧禁提"


def test_describing_timeouts_as_a_symptom_changes_nothing():
    head, excluded = _brief("订单请求大面积超时，帮我看看卡在哪")
    assert asked_readings.ASKED_HEAD not in head and "[E10]" not in head
    assert "statement_timeout" in excluded


def _excluded_with(query, hypothesis):
    ledger = _ledger(query)
    raw = {**JUDGMENT, "investigation_trace": {"excluded": [{"hypothesis": hypothesis, "evidence_id": "E10",
                                                             "reason": "现值为 0，没有开"}]}}
    checked = prepare_submission(ledger, raw)
    assert checked.result.ok, checked.result.violations
    return renderer.render_writing_brief(ledger, checked).partition("### 正文禁提")[2]


def test_an_excluded_hypothesis_on_the_asked_parameter_is_not_banned():
    assert "已排除 statement_timeout 设置过小" not in _excluded_with("要不要调大超时？", "statement_timeout 设置过小")
    assert "已排除 语句超时设得太短" not in _excluded_with("语句超时要不要放宽", "语句超时设得太短")


def test_other_excluded_hypotheses_stay_banned():
    assert "已排除 statement_timeout 设置过小" in _excluded_with("订单请求大面积超时，帮我看看", "statement_timeout 设置过小")
    assert "已排除 archivedb 占满连接" in _excluded_with("要不要调大超时？", "archivedb 占满连接")


def test_only_parameters_count_for_excluded_hypotheses():
    assert asked_readings.asks_param("statement_timeout 过小", "statement_timeout 要不要调大")
    assert asked_readings.asks_param("语句超时过短", "要不要调大超时")
    assert not asked_readings.asks_param("t_ord 上的行锁", "是不是 t_ord 的锁"), "表名不是参数"
    assert not asked_readings.asks_param("statement_timeout 过小", "这几天接口老超时")
