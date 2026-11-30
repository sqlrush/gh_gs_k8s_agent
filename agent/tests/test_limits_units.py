"""common/limits.py:做不到的事统一怎么说(2026-11-30 口径)。"""
import pathlib
import re
import sys

import pytest

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parents[1]))

from common import limits  # noqa: E402

INFO = {"tables": "gmag.t1", "detail": "从未 ANALYZE", "name": "s.p", "compat": "M 兼容库", "limit": "20000",
        "feature": "SQL 调优的取数", "script": "sqltune.plan_yaml"}


@pytest.mark.parametrize("key", sorted(limits.LIMITS))
def test_every_limit_says_what_why_what_to_open_and_what_it_gains(key):
    text = limits.note(key, **INFO)
    assert "这次做不到" in text and "要做到需要" in text and "做到之后" in text
    assert "{" not in text, "占位没填完"
    # 这段话模型原样转告用户,读的人就是用户本人:「由谁决定」只写用户(2026-11-30 真实对话里出现过别的称谓)
    assert set(re.findall(r"由(\S{1,4}?)决定", text)) <= {"用户"}, text
    assert not re.search(r"未找到已验证方案|未明确方案", text), "不用否定式结论代替原因"
    assert not re.search(r"https?://|\b\d{1,3}(\.\d{1,3}){3}\b", text), "不出现地址"


def test_missing_details_fail_loudly_instead_of_printing_half_a_sentence():
    with pytest.raises(KeyError):
        limits.note("stale_stats")


def test_a_section_lists_each_limit_once_and_is_empty_without_items():
    s = limits.section(["index_measure", "index_measure", ("stale_stats", {"tables": "t", "detail": "页偏离 10%"})])
    assert s.startswith("\n## 限制说明") and s.count("索引收益实测") == 1 and "对 t 做一次 ANALYZE" in s
    assert limits.section([]) == ""


def test_the_index_limit_names_the_real_reason_and_who_can_open_it():
    text = limits.note("index_measure")
    assert "同一个数据库会话" in text and "多条语句" in text and "中间件团队" in text
