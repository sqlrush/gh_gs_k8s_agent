"""用系统视图列字典补充匹配(syscols):
- 条目正文是 SELECT * / 带 * 时,按字典展开数据来源的列,让列名能配上;
- 「要什么」里只点了列名、没点表时,按列反查所属视图当数据来源去配;
- 草稿里的列和视图对不上(列不在草稿写的视图里)时给一句提示,并按列所属的视图再配一次。
都只「加」候选的配法,原样的草稿照配;不据字典判定某个条目不能执行。
"""
from __future__ import annotations

import dataclasses
from typing import Callable, FrozenSet, List, Optional, Sequence, Tuple

from . import sqlparse, syscols
from .catalog import WlEntry

MAX_ALTS = 4          # 反查出的视图最多按几个分别再配
Drafts = List[Optional[sqlparse.Parsed]]
Plan = Tuple[Optional[sqlparse.Parsed], Drafts, List[str]]     # (展示用的草稿, 要配的几份草稿, 提示)


def entry_columns(e: WlEntry) -> Tuple[FrozenSet[str], bool]:
    """条目的输出列(小写)与列是否确知:带 * 时按字典展开来源的列;有来源不在字典里时不确知(照旧宽松算)。"""
    p = e.parsed
    cols = frozenset(c.lower() for c in p.columns)
    if not p.star:
        return cols, True
    expanded = syscols.load().columns_of_all(p.sources) if p.sources else None
    return (cols | expanded, True) if expanded is not None else (cols, False)


def lacks_column(e: WlEntry) -> Callable[[str], bool]:
    """判「条目取不到这一列」的函数。没有 * 的按输出列;带 * 且字典展开得了的,只有字典里确有其列、
    又不在展开结果里的才算缺(字典里没有的列名可能是 GaussDB 独有的,不判);展开不了的照旧不判缺。"""
    cols, sure = entry_columns(e)
    star, dic = e.parsed.star, syscols.load()
    if star and not sure:
        return lambda c: False
    return lambda c: (c or "").lower() not in cols and (not star or bool(dic.views_of(c)))


def known_columns(entries: Sequence[WlEntry]) -> FrozenSet[str]:
    out: FrozenSet[str] = frozenset()
    for e in entries:
        out = out | entry_columns(e)[0]
    return out


def _family(view: str) -> str:
    from .match import canon                        # 延迟导入:match 也导入本模块
    return canon(view)


def _ordered_views(views: Sequence[str]) -> Tuple[str, ...]:
    """同一族(按同义归一)只留一个;不带模式的 pg_* 排前面,global_* 排后面。"""
    ranked = sorted(views, key=lambda v: ("global_" in v, "." in v, v))
    seen: List[str] = []
    out: List[str] = []
    for v in ranked:
        fam = _family(v)
        if fam not in seen:
            seen, out = seen + [fam], out + [v]
    return tuple(out)


def common_views(columns: Sequence[str]) -> Tuple[str, ...]:
    """几个列共同所在的视图;没有共同的就取第一个列所在的视图。"""
    dic = syscols.load()
    sets = [set(dic.views_of(c)) for c in columns if dic.views_of(c)]
    if not sets:
        return ()
    both = set.intersection(*sets)
    return _ordered_views(sorted(both or sets[0]))


def by_columns(base: sqlparse.Parsed) -> Plan:
    """只有列名、没有数据来源的草稿(来自「要什么」):按列所属的视图分别配,另外照旧按关键词配(None)。"""
    dic = syscols.load()
    keys = [c for c in base.refs if dic.distinct(c)]
    views = common_views(keys)[:MAX_ALTS]
    if not views:
        return base, [None], []
    note = "「要什么」里的列 %s 属于视图 %s，按这些视图配" % ("、".join(keys), "、".join(views))
    return base, [dataclasses.replace(base, sources=(v,)) for v in views] + [None], [note]


def _drop_vague(base: sqlparse.Parsed, odd: Sequence[str]) -> sqlparse.Parsed:
    """「要什么」里的普通词碰巧是别处的列名(到处都有的那种)、又不在点名的视图里:不当所需列。"""
    drop = {c for c in odd if not syscols.load().distinct(c)}
    keep = tuple(c for c in base.columns if c not in drop)
    return dataclasses.replace(base, columns=keep, refs=tuple(c for c in base.refs if c not in drop))


def _with_view(base: sqlparse.Parsed, view: str) -> Tuple[str, ...]:
    """换成 view 后的数据来源:view 取不到的列还要原来的哪个来源,就留哪个。"""
    dic = syscols.load()
    have = dic.columns_of(view) or frozenset()
    rest = [c.lower() for c in base.refs if c.lower() not in have]
    keep = tuple(s for s in base.sources if any(c in (dic.columns_of(s) or ()) for c in rest))
    return tuple(dict.fromkeys(keep + (view,)))


def by_misplaced(base: sqlparse.Parsed, from_need: bool) -> Plan:
    """草稿的列不在它写的视图里:提示「列 X 属于视图 Y」,并把数据来源换成 / 加上 Y 再配。来源有不在字典里的不判。"""
    dic = syscols.load()
    have = dic.columns_of_all(base.sources)
    if have is None:
        return base, [base], []
    odd = [c for c in base.refs if c.lower() not in have and dic.views_of(c)]
    if from_need:
        base, odd = _drop_vague(base, odd), [c for c in odd if dic.distinct(c)]
    views = common_views(odd)[:MAX_ALTS]
    if not odd or not views:
        return base, [base], []
    alts = [dataclasses.replace(base, sources=_with_view(base, v)) for v in views]
    note = "按系统视图列字典，列 %s 不在 %s 里，属于视图 %s；已按所属视图再配一次" % (
        "、".join(odd), "、".join(base.sources), "、".join(views))
    return base, [base] + alts, [note]


def alternatives(base: Optional[sqlparse.Parsed], from_need: bool) -> Plan:
    """(展示用的草稿, 要配的几份草稿, 给模型看的提示)。字典读不了时只配原样的,提示里写明。"""
    dic = syscols.load()
    if dic.load_error:
        return base, [base], [dic.load_error + "；本次不做列名反查"]
    if base is None or not base.ok:
        return base, [base], []
    if not base.sources:
        return by_columns(base)
    return by_misplaced(base, from_need)
