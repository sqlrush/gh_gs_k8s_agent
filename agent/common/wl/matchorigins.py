"""按条目正文里的原始列判覆盖(v1.7.3 rc6):输出列换了名、或由几列算出来时,草稿要的原始列也算取得到。

- 「c.relname AS table_name」:草稿要 relname,条目输出的 table_name 就是它(原样改名);
- 「CASE c.relkind … END AS object_type」「pg_get_userbyid(c.relowner) AS owner」:草稿要 relkind、relowner,
  条目用它们算出了输出列(派生),也算覆盖;
- 草稿里某一列只在函数调用里出现(某个判断函数 f(c.oid, …) 里的 oid):草稿要的是函数结果,
  只有条目原样输出这一列、或在同一个函数里用了它才算覆盖 —— pg_relation_size(c.oid) 算出的大小不算覆盖 f 的判断结果。
聚合、子查询、窗口函数的输出项不算(取不回逐行的原始列)。都是纯函数,不改入参。
"""
from __future__ import annotations

from typing import Dict, FrozenSet, Iterable, Mapping, Optional, Tuple

from . import sqlparse

# 只做格式转换、不决定含义的函数:草稿和条目都用它包着同一列,不算用了同一个函数
GENERIC_FUNCS = frozenset({"coalesce", "nullif", "round", "trunc", "abs", "lower", "upper", "greatest", "least",
                           "concat", "to_char", "substr", "substring", "length", "btrim", "trim", "cast"})
Use = Tuple[str, bool, Tuple[str, ...]]              # (输出列, 是否原样改名, 包着这一列的函数)
Origins = Dict[str, Tuple[Use, ...]]                 # 原始列 → 用到它的输出项
Renamed = Tuple[Tuple[str, Tuple[Tuple[str, bool], ...]], ...]   # ((草稿的列, ((输出列, 是否原样改名), …)), …)

RENAMED_NOTE = "草稿的列在条目里换了名或用来算出了输出列（按条目正文认作覆盖，执行后按条目的输出列判读）：%s"
RENAMED_SHOW = 5          # 说明里最多列几个列
OUTPUTS_SHOW = 2          # 每个列最多列几个输出列


def column_origins(parsed: sqlparse.Parsed) -> Origins:
    """原始列(小写)→ 用到它的输出项 ((输出列, 是否原样改名, 包着它的函数), …);原始列本身就是输出列的不记。"""
    out_cols = {c.lower() for c in parsed.columns}
    found: Origins = {}
    for name, pairs, plain in parsed.origins:
        for ref, funcs in pairs:
            if ref not in out_cols:
                found = {**found, ref: found.get(ref, ()) + ((name, plain, tuple(funcs)),)}
    return found


def _qualifies(use: Use, need: Optional[Tuple[str, ...]]) -> bool:
    """need 为 None:草稿直接用这一列,条目改名或算出都算;否则草稿只在这些函数里用它,条目要原样改名或用了同一个函数。"""
    if need is None:
        return True
    _name, plain, funcs = use
    return plain or bool((set(funcs) & set(need)) - GENERIC_FUNCS)


def covering_uses(origins: Origins, column: str, wrapped: Mapping[str, Tuple[str, ...]]) -> Tuple[Use, ...]:
    """条目里能算作覆盖草稿这一列的输出项(没有就是空)。"""
    col = (column or "").lower()
    need = wrapped.get(col)
    return tuple(u for u in origins.get(col, ()) if _qualifies(u, need))


def draft_wrapped(draft: Optional[sqlparse.Parsed]) -> Dict[str, Tuple[str, ...]]:
    return dict(draft.wrapped) if draft is not None else {}


def renamed_columns(parsed: sqlparse.Parsed, have: FrozenSet[str], columns: Iterable[str],
                    wrapped: Mapping[str, Tuple[str, ...]]) -> Renamed:
    """草稿要的列里,条目没有原样输出(不在 have 里)、但正文里由它改名或算出了输出列的。"""
    origins = column_origins(parsed)
    out = []
    for col in dict.fromkeys((c or "").lower() for c in columns if c):
        uses = covering_uses(origins, col, wrapped) if col not in have else ()
        if uses:
            out.append((col, tuple((name, plain) for name, plain, _f in uses)))
    return tuple(out)


def renamed_note(renamed: Renamed) -> str:
    """「草稿的列在条目里换了名或用来算出了输出列：nspname → schema_name；relkind → object_type（由它算出）」。"""
    def one(col: str, outs: Tuple[Tuple[str, bool], ...]) -> str:
        names = "、".join(o for o, _plain in outs[:OUTPUTS_SHOW]) + ("等" if len(outs) > OUTPUTS_SHOW else "")
        return "%s → %s%s" % (col, names, "" if all(plain for _o, plain in outs) else "（由它算出）")
    shown = [one(c, outs) for c, outs in renamed[:RENAMED_SHOW]]
    return RENAMED_NOTE % "；".join(shown + (["…"] if len(renamed) > RENAMED_SHOW else []))
