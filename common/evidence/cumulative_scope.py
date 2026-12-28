"""累计主次已确认(v1.7.7 P3):问的是总体主因时,同库同实例的累计分项可以确认总体主因。

**为什么。** 证据门的时间吻合原先要另引一条记录(统计重置时刻那条,或另一次取数的时段内实测)。例如
问「这几天老是被取消……是不是 TRUNCATE 搞的」,同一行 confl_snapshot=412、confl_lock=3,统计区间覆盖故障时期,
模型没引统计重置那条,或把确证条件写在根因顶层,结论被压成潜在根因,答案里没有「确认」。

**放宽什么、不放宽什么。**
  · 只放宽「总体主次」:问法是「这几天 / 老是 / 总体 / 主要原因 / 是不是 X 搞的」这类(question_scope = overall)时,
    统计区间覆盖故障时期的累计分项本身就承担时段依据(覆盖的判断照旧:分项悬殊、起点不晚于故障开始、
    其余各项少到解释不了现象;台账里得有统计起点);
  · 问到某一次事件(那次、某张报表、某个时刻、指定日期)时(single)要求不变:仍要该时段的日志或同一行前后两次读数的增量;
  · 问的是「此刻 / 这会儿」的现象、又没有反复出现的说法时不算总体问法(累计计数说明不了此刻)。
写作同步:总体结论用确认语气,单次事件另起一句「单次对应待核」(SINGLE_PENDING)。
"""
from __future__ import annotations

import re

from .readings import RECURRING

OVERALL = re.compile(r"总体|整体|总的(?:来说|来看)|主要原因|主因|主要是什么|是不是.{0,24}(?:搞的|导致|引起|造成|弄的)")
SINGLE = re.compile(r"(?<![每多])(?:那|这|上|某|头)一?次(?![数])|刚才那|单次|那一回|(?:出|发生)(?:过|了)一次|"
                    r"(?:昨天|前天|今天|\d{1,2}\s*[月日号]).{0,8}\d{1,2}\s*[:：点](?:\d{2})?.{0,6}(?:那|的那|这)|"
                    r"\d{1,2}[:：]\d{2}(?:\s*左右)?\s*(?:那|的那|这)|(?:那|这)(?:张|份|个)报表")
NOW = re.compile(r"这会儿|此刻|现在|眼下|当前|正在")
OVERALL_SCOPE, SINGLE_SCOPE = "overall", "single"
SINGLE_PENDING = ("- 单次对应待核：累计分项确认的是统计区间里的总体主因，说明不了某一次取消（某张报表、某个时刻）对应哪一类冲突；"
                  "正文在总体结论之后另起一句写明「单次对应待核」，还差该时段的取消日志或同一行前后两次读数的增量，"
                  "不因此把总体结论写成未确证。")


OVERALL_RULE = ("- 结论类型：累计主次已确认（总体主因）。问的是这几天 / 总体的原因，同一行的累计分项已确认总体主因，"
                "开头用确认语气，排除项带上这组对比的原值。")


def writing_rules(query_text: str, by_breakdown: bool) -> list:
    """因果闭环是分项对比、问的又是总体主因时的两句写法;其余情形为空(与之前一致)。"""
    return [OVERALL_RULE, SINGLE_PENDING] if by_breakdown and overall_question(query_text) else []


def question_scope(text: str) -> str:
    """overall:问总体主因 / 反复出现的问题;single:问到某一次事件;都不是为空串。"""
    q = str(text or "")
    if SINGLE.search(q):
        return SINGLE_SCOPE
    recurring = bool(RECURRING.search(q))
    if NOW.search(q) and not recurring:
        return ""
    return OVERALL_SCOPE if recurring or OVERALL.search(q) else ""


def overall_question(text: str) -> bool:
    return question_scope(text) == OVERALL_SCOPE
