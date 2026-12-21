"""重建索引的处置句按原句采用(v1.7.3)。

写作投影(corrections.action_step)只认「建索引 / 创建」这类动词,「重建 <表> 的全局唯一索引 <索引>」「REINDEX INDEX
<索引>」「ALTER INDEX <索引> REBUILD」都被当成没有可采用的做法整条舍弃;「经审批后」又因审批字样被当成条件。
这里只放宽这一种动作:
  · 认的写法:「重建(全局 / 唯一……)索引 <对象>」「重建 <表> 的……索引 <对象>」「REINDEX INDEX <对象>」
    「ALTER INDEX <对象> REBUILD」,句末可带一个给出同类语句的括注;
  · 对象写「模式.索引」或只写索引名都行,但必须在所引读数里出现,且该读数是索引的取数;写了表名时表名也要出现;
  · 句首的执行人、「人工」、「在低峰窗口 / 业务低峰时 / 经审批后」这类时间与审批限定语不改变动作,一并保留;
    限定语单独成句时,只有紧跟着的是重建索引句才保留;
  · 「若……则重建」这类真条件、别的动作(删除、断开、调参……)不在此列,照旧走原逻辑。
"""
from __future__ import annotations

import re
from typing import Sequence

from .grounding import item_text, mentions

_NAME = r"[a-z_][a-z0-9_$]*(?:\.[a-z_][a-z0-9_$]*)?"
_WHO = r"(?:由\s*)?(?:DBA|运维(?:人员)?|数据库管理员)"
_WHEN = (r"(?:在|于|选择?|择机在?)?\s*(?:业务)?(?:低峰|闲时|维护)(?:窗口|时段|期间?)?(?:内|中|时)?|"
         r"经(?:业务|变更)?(?:审批|批准)(?:通过)?后")
_LEAD = re.compile(r"(?:(?:请|建议|需要?|应|可)\s*)?(?:(?:" + _WHO + r"|" + _WHEN + r")\s*)*"
                   r"(?:人工|手工|手动)?\s*", re.I)
_QUALIFIER = re.compile(r"(?:(?:" + _WHO + r"|" + _WHEN + r")\s*)+", re.I)
_REBUILD = re.compile(r"(?:执行\s*)?重建\s*(?:(?P<table>" + _NAME + r")\s*(?:表)?\s*上?\s*的\s*)?"
                      r"(?:该|其)?(?:全局|唯一|分区|本地|主键|二级|普通)*\s*索引\s*(?P<index>" + _NAME + r")", re.I)
_SQL = re.compile(r"`?\s*(?:执行\s*)?(?:reindex\s+index\s+(?P<index>" + _NAME + r")|"
                  r"alter\s+index\s+(?P<other>" + _NAME + r")\s+rebuild)\s*;?\s*`?", re.I)
_ASIDE = re.compile(r"[（(]\s*(?:可执行|执行|即|如|例如|语句(?:为)?\s*[:：]?)?\s*(?P<sql>.+?)\s*[）)]")
_INDEX_READING = re.compile(r"索引|\bindex|\bindis[a-z]+\b|\bidx", re.I)
_TAIL = "，,。；;\n"


def _observed(name: str, rows: Sequence, index: bool) -> bool:
    return any(mentions(text, name) and (not index or _INDEX_READING.search(text))
               for text in (item_text(row) for row in rows))


def _named(match: re.Match) -> list:
    table = match.groupdict().get("table")
    index = match["index"] or match.groupdict().get("other")
    return [(index, True), *([(table, False)] if table else [])]


def rebuild_clause(value: str, rows: Sequence) -> bool:
    """整句是对所引索引读数里某个索引的重建(可带执行人、时间与审批限定语、同类语句括注)。"""
    text = value.strip().rstrip(_TAIL).strip()
    body = text[_LEAD.match(text).end():]
    core = _REBUILD.match(body) or _SQL.match(body)
    if not core or not rows:
        return False
    names = _named(core)
    rest = body[core.end():].strip()
    if rest:
        aside = _ASIDE.fullmatch(rest)
        sql = _SQL.fullmatch(aside["sql"]) if aside else None
        if not sql:
            return False
        names += _named(sql)
    return all(_observed(name, rows, index) for name, index in names)


def leads_rebuild(value: str, following: Sequence[str], rows: Sequence) -> bool:
    """单独成句的执行人、时间或审批限定语,后面紧跟重建索引句时保留(「经审批后，由 DBA 重建索引 …」)。"""
    text = value.strip().rstrip(_TAIL).strip()
    if not following or not _QUALIFIER.fullmatch(text):
        return False
    after = following[0].strip().rstrip(_TAIL).strip()
    return rebuild_clause(after, rows) or leads_rebuild(after, following[1:], rows)
