"""用系统视图列字典补充匹配(syscols):
- 条目正文是 SELECT * / 带 * 时,按字典展开数据来源的列,让列名能配上;
- 「要什么」里只点了列名、没点表时,按列反查所属视图当数据来源去配;
- 草稿里的列和视图对不上(列不在草稿写的视图里)时给一句提示,并按列所属的视图再配一次;
- 草稿里的列在写的视图里没有、字典里别的视图也没有时(可能写错,也可能是 GaussDB 独有的列):给提示,
  另按去掉这几列再配一次,不因为它把条目判成部分覆盖(只提示,不判不可用);
- 草稿解析正常、但「要什么」点名的列不在草稿任何来源里时(v1.7.2 rc7,match.need_column_drafts):按列所属的视图
  各加配一份只读该视图的草稿,标 NEED_NOTE、得分打 NEED_WEIGHT 折。
都只「加」候选的配法,原样的草稿照配;不据字典判定某个条目不能执行。
- 申请(v1.7.2 rc7,absent_columns):申请 SQL 引用了字典里它的数据来源没有的列时,不因为「去掉这一列再配」配上了
  就说已能覆盖;是否退回以执行计划预检为准(预检报列不存在才退回,这里的结果只作提示;预检没做成时写进预检说明)。
"""
from __future__ import annotations

import dataclasses
import difflib
import re
from typing import Callable, FrozenSet, Iterable, List, Optional, Sequence, Tuple

from . import matchfuncs, matchorigins, sqlparse, syscols
from .catalog import WlEntry

MAX_ALTS = 4          # 反查出的视图最多按几个分别再配
REDUCED_NOTE = "去掉了列字典里没有的列"    # 标在「去掉这几列再配」的那份草稿上(得分略打折,有这一列的条目排前面)
REDUCED_WEIGHT = 0.97
NEED_NOTE = "按「要什么」点名的列加配"      # 标在按「要什么」点名、草稿里没有的列反查视图拼的草稿上
NEED_WEIGHT = 0.9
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


def lacks_column(e: WlEntry, draft: Optional[sqlparse.Parsed] = None) -> Callable[[str], bool]:
    """判「条目取不到这一列」的函数。没有 * 的按输出列;带 * 且字典展开得了的,只有字典里确有其列、
    又不在展开结果里的才算缺(字典里没有的列名可能是 GaussDB 独有的,不判);展开不了的照旧不判缺。
    v1.7.3 rc6:正文里由这一列改名(列 AS 别名)或算出(CASE、函数)了输出列的,不算缺;草稿只在函数调用里用这一列的,
    条目要原样改名或在同一个函数里用它才算(matchorigins)。"""
    cols, sure = entry_columns(e)
    star, dic = e.parsed.star, syscols.load()
    if star and not sure:
        return lambda c: False
    origins, wrapped = matchorigins.column_origins(e.parsed), matchorigins.draft_wrapped(draft)

    def lacks(c: str) -> bool:
        low = (c or "").lower()
        if low in cols or matchorigins.covering_uses(origins, low, wrapped):
            return False
        return not star or bool(dic.views_of(c))
    return lacks


def renamed_columns(e: WlEntry, columns: Iterable[str],
                    draft: Optional[sqlparse.Parsed] = None) -> matchorigins.Renamed:
    """草稿要的列里,条目没有原样输出、但正文里由它改名或算出了输出列的(matchorigins.renamed_columns)。"""
    return matchorigins.renamed_columns(e.parsed, entry_columns(e)[0], columns, matchorigins.draft_wrapped(draft))


def known_columns(entries: Sequence[WlEntry]) -> FrozenSet[str]:
    out: FrozenSet[str] = frozenset()
    for e in entries:
        out = out | entry_columns(e)[0]
    return out


def _family(view: str) -> str:
    from .symptoms import family                    # 延迟导入:symptoms 经 match 间接用到本模块
    return family(view)


def _ordered_views(views: Sequence[str]) -> Tuple[str, ...]:
    """同一族(按同义归一,summary_ / global_ 等前缀不计)只留一个;不带模式的 pg_* 排前面,global_* 排后面。"""
    ranked = sorted(views, key=lambda v: ("global_" in v or "summary_" in v, "." in v, len(v), v))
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


def without(base: sqlparse.Parsed, cols: Sequence[str]) -> sqlparse.Parsed:
    """去掉这几列(输出列、引用列、过滤列)后的草稿,标上 REDUCED_NOTE。"""
    drop = {c.lower() for c in cols}

    def keep(names: Sequence[str]) -> Tuple[str, ...]:
        return tuple(c for c in names if c.lower() not in drop)
    return dataclasses.replace(base, columns=keep(base.columns), refs=keep(base.refs), filters=keep(base.filters),
                               note=REDUCED_NOTE)


def weight_of(draft: Optional[sqlparse.Parsed]) -> float:
    if draft is None:
        return 1.0
    return {REDUCED_NOTE: REDUCED_WEIGHT, NEED_NOTE: NEED_WEIGHT}.get(draft.note, 1.0)


NEAR_MAX = 3            # 写错的列最多给几个同一来源里相近的列(v1.7.3 rc5)
NEAR_RATIO = 0.75
_DIFF_MIN_TOKEN = 3


def near_columns(column: str, have: Iterable[str]) -> Tuple[str, ...]:
    """同一数据来源里与写错的列相近的列(v1.7.3 rc5):共有的词段(按下划线切、≥3 个字母,或 id)越多越前,再按字面相似度。
    pg_stat_activity 上写了 sql_id → unique_sql_id;pg_stat_database_conflicts 上写了 confl_standby → confl_* 几列。"""
    col = (column or "").lower()
    parts = {t for t in col.split("_") if len(t) >= _DIFF_MIN_TOKEN or t == "id"}
    scored = []
    for name in sorted(set(have)):
        shared = len(parts & set(name.split("_")))
        ratio = difflib.SequenceMatcher(None, col, name).ratio()
        if name != col and (shared or ratio >= NEAR_RATIO):
            scored.append((-shared, -ratio, name))
    return tuple(name for _s, _r, name in sorted(scored)[:NEAR_MAX])


def near_text(unknown: Sequence[str], have: Iterable[str]) -> str:
    """「（X 相近的列：a、b）」;都没有相近的为空。"""
    have = tuple(have)
    parts = ["%s 相近的列：%s" % (c, "、".join(near)) for c in unknown for near in [near_columns(c, have)] if near]
    return "（同一数据来源里 %s）" % "；".join(parts) if parts else ""


def _unknown_note(unknown: Sequence[str], sources: Sequence[str], have: Iterable[str] = ()) -> str:
    return ("列 %s 不在 %s 里，系统视图列字典里也没有这一列：可能写错了%s（若是 GaussDB 独有的列，以 show 看到的条目输出列为准）；"
            "已按去掉这一列再配一次，执行结果里没有这一列时，回答里不要写它的取值"
            % ("、".join(unknown), "、".join(sources), near_text(unknown, have)))


def unknown_source_notes(base: sqlparse.Parsed) -> List[str]:
    """草稿读了像系统视图、字典里却查不到的来源时的提示(v1.7.3 rc5):本实例可能没有,登记前先换成字典里有的来源。
    原先只在申请预检没过、中间件又不回原因时才退回(propose_hold);检索时就说,模型拟申请前能先改。"""
    from .propose_hold import unknown_system_sources          # 延迟导入:propose_hold 依赖较多
    label = syscols.load().label
    # 不按名字猜「相近的视图」:名字像的视图列常常不同(换过去照样取不到),只说这一个来源可能没有
    return ["数据来源 %s 不在本地系统视图列字典（%s）里：本实例可能没有这个视图；拟申请前先确认要的数据在哪个现有视图"
            "或对象本身里（可先 gaussdb-whitelist search 看哪些来源能读）" % (src, label)
            for src in unknown_system_sources(base)]


def by_misplaced(base: sqlparse.Parsed, from_need: bool) -> Plan:
    """草稿的列不在它写的视图里:属于别的视图的,提示「列 X 属于视图 Y」并把来源换成 / 加上 Y 再配;
    字典里哪个视图都没有的,提示可能写错、并按去掉它再配。来源有不在字典里的不判列,只提示来源可能不存在。"""
    dic = syscols.load()
    have = dic.columns_of_all(base.sources)
    if have is None:
        return base, [base], unknown_source_notes(base)
    known = have | syscols.SYSTEM_COLUMNS                     # 系统表的隐藏列(c.oid 等)不算不在来源里
    odd = [c for c in base.refs if c.lower() not in known and dic.views_of(c)]
    unknown = [] if from_need else [c for c in base.refs if c.lower() not in known and not dic.views_of(c)]
    if from_need:
        base, odd = _drop_vague(base, odd), [c for c in odd if dic.distinct(c)]
    drafts, notes = [base], []
    views = common_views(odd)[:MAX_ALTS]
    if odd and views:
        drafts += [dataclasses.replace(base, sources=_with_view(base, v)) for v in views]
        notes.append("按系统视图列字典，列 %s 不在 %s 里，属于视图 %s；已按所属视图再配一次" % (
            "、".join(odd), "、".join(base.sources), "、".join(views)))
    if unknown:
        drafts.append(without(base, unknown))
        notes.append(_unknown_note(unknown, base.sources, have))
    return base, drafts, notes


def alternatives(base: Optional[sqlparse.Parsed], from_need: bool) -> Plan:
    """(展示用的草稿, 要配的几份草稿, 给模型看的提示)。字典读不了时只配原样的,提示里写明。"""
    dic = syscols.load()
    if dic.load_error:
        return base, [base], [dic.load_error + "；本次不做列名反查"]
    if base is None or not base.ok:
        return base, [base], []
    if not base.sources:
        return _keep_functions(by_columns(base))
    return by_misplaced(base, from_need)


def _keep_functions(plan: Plan) -> Plan:
    """只调函数的草稿:按关键词配的那份(None)换成草稿本身 —— 条目调用了同样的取数函数也算覆盖(matchfuncs),
    没调用的照旧只按关键词。其余草稿原样返回。"""
    base, drafts, notes = plan
    if not matchfuncs.function_draft(base):
        return plan
    return base, [base if d is None else d for d in drafts], notes


_ALIAS = re.compile(r"\bas\s+\"?([a-z_][a-z0-9_$]*)\"?", re.I)


def absent_columns(parsed: Optional[sqlparse.Parsed], sql: str = "") -> List[Tuple[str, Tuple[str, ...]]]:
    """按列字典,SQL 里引用、但不在它任何数据来源里的列 [(列, 字典里含这一列的视图)](v1.7.2 rc7,申请检查用)。
    来源有不在字典里的、字典读不了、带子查询或 CTE(派生列名认不全)时不判;「AS 别名」不算。不改入参。"""
    if parsed is None or not parsed.ok or not parsed.sources or parsed.nested:
        return []
    dic = syscols.load()
    have = None if dic.load_error else dic.columns_of_all(parsed.sources)
    if have is None:
        return []
    have = have | syscols.SYSTEM_COLUMNS
    aliases = {a.lower() for a in _ALIAS.findall(sql or "")}
    cols = dict.fromkeys(c.lower() for c in parsed.refs if c.lower() not in have and c.lower() not in aliases)
    return [(c, _ordered_views(dic.views_of(c))) for c in cols]
