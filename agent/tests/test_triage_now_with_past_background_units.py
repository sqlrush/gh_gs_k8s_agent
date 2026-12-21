"""首诊:原话在说此刻的现象,只顺带提一句「以前也出过」时,问的是此刻(v1.7.3 rc8)。

起因(通用):「从大概二十分钟前开始大量超时……上周末夜里也出过一次，后来自己好了。现在怎么处理？」里的过去时间词让
historical_question 判成问过去,评估窗口又是此刻,首诊直接以「当前采样不能用于追溯」停下,此刻的采样没有用上。
钉住:每句去掉带过去时间词的分句后,剩下的仍有现象词与「此刻 / N 分钟前开始」、没说已恢复,且过去的分句没有钟点、
日期时,不算问过去;过去的分句写了钟点或日期、或此刻那句说已恢复、或只说过去,照旧算问过去。语句都是合成的。
"""
import pathlib
import sys

_ROOT = pathlib.Path(__file__).resolve().parents[1]
sys.path.insert(0, str(_ROOT))

from common.triage.candidates import historical_question  # noqa: E402

NOW_WITH_BACKGROUND = (
    "对账接口又不行了。平时一两秒就返回，从大概二十分钟前开始大量超时。上周末夜里也出过一次，后来自己好了。现在怎么处理？",
    "昨天也慢过，现在又慢了，一刻钟前开始的",
    "上周也有过一回。现在接口一直超时，从半小时前开始",
)
STILL_PAST = (
    "昨天下午 3 点到 4 点很慢，现在已经好了，原因是什么",
    "昨天 14:00 很慢，现在也很慢",
    "昨天凌晨报错了，当时很慢",
    "刚才那条查询很慢，现在怎么样",
    "上周末夜里也出过一次，后来自己好了",
)


def test_now_symptom_with_a_vague_earlier_occurrence_is_a_now_question():
    for text in NOW_WITH_BACKGROUND:
        assert historical_question(text) is False, text


def test_explicit_past_time_or_recovered_now_still_asks_about_the_past():
    for text in STILL_PAST:
        assert historical_question(text) is True, text
