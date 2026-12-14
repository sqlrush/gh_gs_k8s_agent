"""语句文本在统计视图里的写法(全库唯一口径,各家族直接 import)。

normalize(text):dbe_perf.statement / statement_history / WDR 快照 snap_summary_statement 存的语句文本。
  - 增删改查(SELECT / INSERT / UPDATE / DELETE / MERGE / WITH / VALUES,开头的注释与括号不影响判断):
    字符串常量 '…' 换成 ?;引号之外的数字常量(含负号、小数、科学计数)换成 ?;绑定参数 $1 原样保留;
    带双引号的标识符原样保留;开头的注释原样保留(基线录像里 /* … */ 开头的语句注释还在)。
  - 其余语句(DDL、COMMIT、SET、CALL、VACUUM …)原样:基线录像里 `CREATE DATABASE … 'A'` 没有归一。
  - 类型字面量 DATE '2026-01-01' 只换引号里的部分,得到 DATE ?(GaussDB 的写法待核实)。
  - 负数常量整体换成 ?(语法树里负号并进常量,位置从负号算起,与 pg_stat_statements 一致;GaussDB 待核实)。
  - 首尾空白去掉,中间的换行与缩进不动(视图里存的是原文排版)。
pg_stat_activity.query 给原文,不要用它。

unique_sql_id(text):世界里只写了正文、没给编号的语句的 unique_sql_id(10 位上下的正整数):
  按归一后的正文确定性地求出,同一正文处处同一个编号(算法与健康巡检家族原先的 text_sql_id 逐值相同)。

is_dml(text) / strip_leading_comments(text):给需要同一判断的调用方用。
"""
from __future__ import annotations

import re

from . import noise

_DML_HEADS = frozenset({"select", "insert", "update", "delete", "with", "merge", "values"})
_QUOTED = re.compile(r"'(?:[^']|'')*'|\"(?:[^\"]|\"\")*\"")
_NUM_LIT = re.compile(r"(?<![$\w.])[-+]?\d+(?:\.\d+)?(?:[eE][-+]?\d+)?(?![\w.])")
_SQL_ID_BASE = 1_000_000_000
_SQL_ID_SPAN = 3_200_000_000
_LEAD_COMMENTS = re.compile(r"^(\s*(--[^\n]*(\n|$)|/\*([^*]|\*+[^*/])*\*+/))+\s*")


def strip_leading_comments(text: str) -> str:
    """去掉开头的 -- 与 /* */ 注释;整条都是注释时退回原文(与脚本里 COALESCE(NULLIF(剥注释, ''), 原文) 一致)。"""
    stripped = _LEAD_COMMENTS.sub("", text or "", count=1)
    return stripped if stripped else (text or "")


def is_dml(text: str) -> bool:
    body = strip_leading_comments(text or "").lstrip("( \t\r\n").lower()
    words = body.split(None, 1)
    return bool(words) and re.split(r"\W", words[0], maxsplit=1)[0] in _DML_HEADS


def _replace_constants(text: str) -> str:
    """字符串常量换成 ?;数字常量只在引号(字符串、带引号的标识符)之外替换。"""
    out, pos = [], 0
    for m in _QUOTED.finditer(text):
        out.append(_NUM_LIT.sub("?", text[pos:m.start()]))
        out.append("?" if m.group(0).startswith("'") else m.group(0))
        pos = m.end()
    out.append(_NUM_LIT.sub("?", text[pos:]))
    return "".join(out)


def normalize(text: str) -> str:
    """统计视图里的语句文本。工具语句原样(去首尾空白)。"""
    raw = (text or "").strip()
    if not raw or not is_dml(raw):
        return raw
    lead = _LEAD_COMMENTS.match(raw)
    head = lead.group(0) if lead else ""
    return head + _replace_constants(raw[len(head):])


def unique_sql_id(text: str) -> int:
    """只有正文的语句的编号:归一后的正文 → [10 亿, 42 亿) 里的确定值。"""
    return _SQL_ID_BASE + int(noise.unit("usql", normalize(text).strip()) * _SQL_ID_SPAN)
