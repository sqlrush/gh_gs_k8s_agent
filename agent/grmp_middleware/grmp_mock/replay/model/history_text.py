"""语句文本在本家族视图里的样子:截断、计划签名(归一本身在核心 replay/sqltext.py,全库唯一口径)。

- normalize_query:即 sqltext.normalize(dbe_perf.statement / statement_history / snap_summary_statement 的写法)。
- short_query:topsql.top_sql / snap_statement 的 query 列先剥开头注释再压空白截 80 字,
  正则与脚本里的 REGEXP_REPLACE 相同;整条都是注释时退回原文。
- collapse:slowsql 的写法,不剥注释,只压空白截断。
- 计划签名(plan_signature):diag.sql_plan_drift 的 md5(regexp_replace(...)),去掉代价 / 实际耗时括号、数字与字符串常量,
  保留带引号的标识符;计划为空返回 None(SQL 里 md5(NULL) 是 NULL,不计入 count(DISTINCT))。
"""
from __future__ import annotations

import hashlib
import re
from typing import Optional

from .. import sqltext
from ..sqltext import strip_leading_comments

normalize_query = sqltext.normalize

_SPACES = re.compile(r"\s+")
_PLAN_NOISE = re.compile(
    r"(\"(?:[^\"]|\"\")*\")|'(?:[^']|'')*'|\((?:cost|actual)[^)]*\)|[-+]?\b[0-9]+(?:\.[0-9]+)?(?:[eE][-+]?[0-9]+)?\b")


def short_query(text: str, width: int = 80) -> str:
    """LEFT(REGEXP_REPLACE(COALESCE(NULLIF(剥注释, ''), 原文), '\\s+', ' ', 'g'), width)。"""
    return _SPACES.sub(" ", strip_leading_comments(text or ""))[:width]


def collapse(text: str, width: int) -> str:
    """LEFT(REGEXP_REPLACE(query, '\\s+', ' ', 'g'), width)(不剥注释,slowsql 的写法)。"""
    return _SPACES.sub(" ", text or "")[:width]


def plan_signature(plan: str) -> Optional[str]:
    body = (plan or "").strip()
    if not body:
        return None
    cleaned = _PLAN_NOISE.sub(lambda m: m.group(1) or "", body)
    return hashlib.md5(cleaned.encode("utf-8")).hexdigest()
