"""common/limits.py:做不到的事统一怎么说(2026-11-30 口径)。"""
import pathlib
import re
import sys

import pytest

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parents[1]))

from common import limits  # noqa: E402

INFO = {"tables": "gmag.t1", "detail": "从未 ANALYZE", "name": "s.p", "compat": "M 兼容库", "limit": "20000",
        "feature": "SQL 调优的取数", "script": "sqltune.plan_yaml", "gap": "11-30 18:40 – 19:00"}


@pytest.mark.parametrize("key", sorted(limits.LIMITS))
def test_every_limit_says_what_why_what_to_open_and_what_it_gains(key):
    text = limits.note(key, **INFO)
    assert "这次做不到" in text
    if limits.LIMITS[key].gain:
        assert "要做到需要" in text and "做到之后" in text
    else:   # 不开放的(生产安全要求):不写「做到之后」,但要给替代办法
        assert "不开放" in text and "做到之后" not in text
    assert "{" not in text, "占位没填完"
    # 这段话模型原样转告用户,读的人就是用户本人:「由谁决定」只写用户(2026-11-30 真实对话里出现过别的称谓)
    assert set(re.findall(r"由(\S{1,4}?)决定", text)) <= {"用户"}, text
    assert not re.search(r"未找到已验证方案|未明确方案", text), "不用否定式结论代替原因"
    assert not re.search(r"https?://|\b\d{1,3}(\.\d{1,3}){3}\b", text), "不出现地址"


def test_missing_details_fail_loudly_instead_of_printing_half_a_sentence():
    with pytest.raises(KeyError):
        limits.note("stale_stats")


def test_a_section_lists_each_limit_once_and_is_empty_without_items():
    s = limits.section(["result_equivalence", "result_equivalence",
                        ("stale_stats", {"tables": "t", "detail": "页偏离 10%"})])
    assert s.startswith("\n## 限制说明") and s.count("改写前后的查询结果是否一致") == 1 and "对 t 做一次 ANALYZE" in s
    assert limits.section([]) == ""


def test_retired_index_measure_limit_is_removed():
    assert "index_measure" not in limits.LIMITS
    text = limits.note("result_equivalence")
    assert "白名单" in text and "中间件团队" in text


def test_the_asp_recent_gap_names_the_span_why_and_what_to_do_instead():
    """2026-12-01 v1.5.5:时段锁回看只读落表的 gs_asp;最近还没落表的那段看不到,原因是生产禁查 ASP 内存视图。"""
    text = limits.note("asp_recent_gap", gap="11-30 18:40 – 19:00")
    assert "回看 11-30 18:40 – 19:00 这一段的锁阻塞" in text
    assert "gs_asp 中没有这段时间的落表样本" in text and "主备倒换" in text and "不开放" in text
    assert "内存中是否有样本" in text and "样本还在数据库内存里" not in text
    assert "已落表的部分照常回看" in text and "数据库运行日志与应用日志" in text and "现在谁挡了谁" in text
    assert "asp_forbidden" not in limits.LIMITS, "「整项不开放」的旧说法已换掉"


# ---- 无法查询的部分(同因合并,2026-12-01 现场噪音报告 N1) --------------------------------------------

_E400 = "中间件只回了「执行失败」,数据库的原始报错只记在中间件日志里(详情编号 %s,完整原文见本机日志 /x/grmp-errors.log)"


def test_the_same_reason_is_said_once_with_every_affected_part_listed():
    items = [("概览", _E400 % "E-1A"), ("慢 SQL", _E400 % "E-2B"), ("WAL", "执行账号没有权限")]
    s = limits.unavailable_section(items, total=10)
    assert s.count("执行失败") == 1 and "概览、慢 SQL(2 项)" in s and "WAL(1 项)" in s
    assert "E-1A、E-2B" in s and "/x/grmp-errors.log" not in s, "编号汇总在句末,日志路径不重复"


def test_everything_failing_for_one_reason_is_a_single_sentence():
    items = [(name, _E400 % ("E-%d" % i)) for i, name in enumerate(["概览", "慢 SQL", "事务", "连接", "日志"])]
    s = limits.unavailable_section(items, total=5)
    assert "这次全部 5 项都查不了" in s and s.count("执行失败") == 1 and "概览" not in s
    assert "等 5 个" in s, "编号超过 3 个时只列前 3 个并给总数"


def test_no_items_means_no_section():
    assert limits.unavailable_section([], total=8) == ""
