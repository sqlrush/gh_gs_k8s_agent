"""中间件只回一句失败时的「人话」(2026-12-01 v1.5.5,上移到 common)。

Harbor 试跑:中间件对所有脚本都回 HTTP 400「agent诊断脚本执行失败」时,WDR / 健康检查把这句原文连同单项提示转出去,
模型三次里三次复述「执行失败」。现在 common/grmp/hints.plain_reason 把它换成一句人话(原因、找谁、常见原因),
详情编号照带;common/limits.unavailable_section 合并时自动用它 —— 走那里的技能(健康检查、WDR、内存分析……)都一样。
单项的提示(with_hint 追加在原文后面的那段)不变:单独一项查不了时照旧说清找谁。
"""
from __future__ import annotations

import pathlib
import sys

_ROOT = pathlib.Path(__file__).resolve().parents[1]
sys.path.insert(0, str(_ROOT))
sys.path.insert(0, str(_ROOT / "skills" / "gaussdb-wdr" / "scripts"))
sys.modules.pop("wdr_degrade", None)

import wdr_degrade  # noqa: E402
from common import limits  # noqa: E402
from common.grmp import hints  # noqa: E402

_RAW = ("调用中间件失败：HTTP 400 Bad Request；中间件返回：agent诊断脚本执行失败\n提示:" + hints.explain(
    "agent诊断脚本执行失败"))


def _with_id(eid: str) -> str:
    return _RAW + "(详情编号 %s,完整原文见本机日志 /home/x/logs/grmp-errors.log)" % eid


def test_plain_reason_replaces_the_raw_text_and_keeps_the_detail_id():
    out = hints.plain_reason(_with_id("E-ABC123"))
    assert out.startswith(hints.MIDDLEWARE_REASON) and "详情编号 E-ABC123" in out
    for raw in ("HTTP 400", "Bad Request", "执行失败", hints.ITEM_SCOPE):
        assert raw not in out


def test_other_reasons_are_left_alone():
    """原文是证据 —— 只有中间件那一句原文对用户没有信息量,别的报错照原样。"""
    raw = "ERROR: permission denied for schema dbe_perf\n提示:执行账号没有 dbe_perf 的权限"
    assert hints.plain_reason(raw) == raw and hints.plain_reason("") == ""


def test_all_down_sentence_from_limits_has_no_raw_text_and_lists_the_ids():
    items = [("概览", _with_id("E-AAAAAA")), ("连接", _with_id("E-BBBBBB")), ("日志", _with_id("E-CCCCCC")),
             ("复制", _with_id("E-DDDDDD"))]
    text = limits.unavailable_section(items, total=4)
    assert "这次全部 4 项都查不了,原因相同:" + hints.MIDDLEWARE_REASON in text
    assert "(详情编号 E-AAAAAA、E-BBBBBB、E-CCCCCC 等 4 个,原文在本机诊断日志)" in text
    for raw in ("HTTP 400", "Bad Request", "执行失败", "grmp-errors.log"):
        assert raw not in text


def test_partial_list_still_says_who_to_ask_and_keeps_other_reasons_apart():
    items = [("概览", _with_id("E-AAAAAA")), ("日志", "ERROR: permission denied for function pg_read_file")]
    text = limits.unavailable_section(items, total=10)
    assert "- 概览(1 项):" + hints.MIDDLEWARE_REASON in text and "中间件团队" in text
    assert "- 日志(1 项):ERROR: permission denied for function pg_read_file" in text, "不同原因分条"


def test_the_single_item_hint_still_names_the_middleware_team():
    """单项查不了(不经合并)时,提示照旧接在原文后面、说清找谁。"""
    h = hints.explain(_RAW)
    assert h.startswith(hints.ITEM_SCOPE) and "中间件团队" in h


def test_wdr_uses_the_common_implementation():
    assert wdr_degrade.MIDDLEWARE_REASON is hints.MIDDLEWARE_REASON
    assert wdr_degrade.plain_reason(_with_id("E-ABC123")) == hints.plain_reason(_with_id("E-ABC123"))
    assert wdr_degrade.one_line_reason(_with_id("E-ABC123")) == (
        hints.MIDDLEWARE_REASON + "(详情编号 E-ABC123,原文在本机诊断日志)")
