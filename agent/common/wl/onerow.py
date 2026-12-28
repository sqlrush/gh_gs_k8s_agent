"""主查询的结果最多一行:FROM 里每一项都只出一行(v1.7.7)。

起因:申请读「序列 s CROSS JOIN (对表的整体聚合) t」,结果只有一行;
有界检查(propose_check._bounded)只认主查询自己的整体聚合、没有 FROM 或 LIMIT,退回要求加 LIMIT,模型多花一轮重交。
这里只认结构上能确定的几种,认不出的一律当作多行,照旧要求 LIMIT:
  · 括号里的子查询本身最多一行:整体聚合(没有 GROUP BY)、没有 FROM、LIMIT 1;不能是合并查询,不能有集合返回函数;
  · 序列:名字里有 seq 这个词(seq_x、x_seq)、不是系统对象,主查询经它读的列都是序列关系才有的列,
    且至少一列是序列独有的(last_value / is_called / log_cnt);名字像序列、却读了别的列的,当普通表;
  · 连接只认逗号、CROSS / INNER / LEFT / RIGHT JOIN(两边各一行时结果最多一行);FULL JOIN 两边对不上时出两行,不认;
  · 主查询不是合并查询,选择列表里没有集合返回函数(generate_series、unnest 这类把一行展开成多行):
    这两条与整体聚合、没有 FROM、LIMIT 1 一起由 sqlparse._one_row 先判,这里只看 FROM 各项。
"""
from __future__ import annotations

import collections
import re
from typing import Callable, Dict, FrozenSet, List, Optional, Sequence, Set, Tuple

from . import sqlparts as sp
from . import sqltoken as st

SEQUENCE_COLUMNS = frozenset({"sequence_name", "last_value", "start_value", "increment_by", "max_value", "min_value",
                              "cache_value", "log_cnt", "is_cycled", "is_called"})
SEQUENCE_ONLY = frozenset({"last_value", "is_called", "log_cnt"})
SET_RETURNING = frozenset({
    "generate_series", "generate_subscripts", "unnest", "regexp_split_to_table", "regexp_matches", "string_to_table",
    "json_array_elements", "jsonb_array_elements", "json_array_elements_text", "jsonb_array_elements_text",
    "json_each", "jsonb_each", "json_each_text", "jsonb_each_text", "json_object_keys", "jsonb_object_keys",
    "json_populate_recordset", "jsonb_populate_recordset", "json_to_recordset", "jsonb_to_recordset", "pg_ls_dir"})
_SEQ_NAME = re.compile(r"(?:^|_)seq(?:_|\d|$)|sequence", re.I)
_SYSTEM_SCHEMAS = ("pg_catalog", "information_schema", "dbe_perf", "db4ai", "snapshot")
_JOIN_WORDS = frozenset({"natural", "inner", "cross", "left", "right", "outer", "join"})
_MAIN_CLAUSES = (("select", 1), ("where", 1), ("group", 2), ("having", 1), ("order", 2))

# 子查询解析器:括号里的记号段 → (是否最多一行, 输出列;None 表示有 * 这类认不全的输出)
InnerRows = Callable[[Sequence[st.Token]], Tuple[bool, Optional[FrozenSet[str]]]]


def _punct(tok: st.Token, text: str) -> bool:
    return tok.kind == st.PUNCT and tok.text == text


def _top_level(tokens: Sequence[st.Token]) -> List[Tuple[int, st.Token]]:
    """本层(括号外)的记号与下标。"""
    out, depth = [], 0
    for i, tok in enumerate(tokens):
        if _punct(tok, ")"):
            depth -= 1
        if depth == 0:
            out.append((i, tok))
        if _punct(tok, "("):
            depth += 1
    return out


def compound(tokens: Sequence[st.Token]) -> bool:
    """本层有 UNION / INTERSECT / EXCEPT。"""
    return any(tok.is_word("union", "intersect", "except") for _i, tok in _top_level(tokens))


def set_returning(tokens: Sequence[st.Token]) -> bool:
    return any(name.split(".")[-1] in SET_RETURNING for name in sp.functions(tokens))


def _segments(span: Sequence[st.Token]) -> Optional[Tuple[List[Tuple[st.Token, ...]], List[st.Token]]]:
    """FROM 子句拆成各项(ON … / USING (…) 另收进第二个值);有 FULL JOIN 时返回 None。"""
    items: List[Tuple[st.Token, ...]] = []
    conditions: List[st.Token] = []
    for part in sp.split_top(span):
        cuts = [i for i, tok in _top_level(part) if tok.kind == st.WORD and tok.text.lower() in _JOIN_WORDS | {"full"}
                and not (tok.is_word("left", "right") and i + 1 < len(part) and _punct(part[i + 1], "("))]
        if any(part[i].is_word("full") for i in cuts):
            return None
        bounds = [-1] + cuts + [len(part)]
        for a, b in zip(bounds, bounds[1:]):
            seg = part[a + 1:b]
            if not seg:
                continue
            stop = next((i for i, tok in _top_level(seg) if tok.is_word("on", "using")), len(seg))
            items.append(tuple(seg[:stop]))
            conditions.extend(seg[stop + 1:])
    return items, conditions


def _alias(tokens: Sequence[st.Token], i: int) -> Tuple[str, Optional[FrozenSet[str]]]:
    """第 i 个记号起的别名与列别名表;没写列别名表时第二个值为 None。"""
    if i < len(tokens) and tokens[i].is_word("as"):
        i += 1
    if i >= len(tokens) or tokens[i].kind not in (st.WORD, st.QIDENT):
        return "", None
    name = tokens[i].text if tokens[i].kind == st.QIDENT else tokens[i].text.lower()
    if i + 1 < len(tokens) and _punct(tokens[i + 1], "("):
        inner = tokens[i + 2:sp.matching(tokens, i + 1)]
        return name, frozenset(t.text if t.kind == st.QIDENT else t.text.lower()
                               for t in inner if t.kind in (st.WORD, st.QIDENT))
    return name, None


def _source(seg: Sequence[st.Token], inner_rows: InnerRows) -> Optional[Tuple[str, bool, Optional[FrozenSet[str]]]]:
    """一个 FROM 项:(限定名, 是否序列, 输出列);认不出或可能多行时返回 None。"""
    seg = tuple(seg)
    while seg and seg[0].is_word("lateral", "only"):
        seg = seg[1:]
    if not seg:
        return None
    if _punct(seg[0], "("):
        close = sp.matching(seg, 0)
        one, outputs = inner_rows(seg[1:close])
        alias, renamed = _alias(seg, close + 1)
        return (alias, False, renamed if renamed is not None else outputs) if one else None
    if seg[0].kind not in (st.WORD, st.QIDENT):
        return None
    name, j = sp.qualified(seg, 0)
    if j < len(seg) and _punct(seg[j], "("):
        return None                                     # 函数源:行数不定
    parts = name.split(".")
    system = (len(parts) > 1 and parts[-2].lower() in _SYSTEM_SCHEMAS) or parts[-1].lower().startswith(("pg_", "gs_"))
    if system or not _SEQ_NAME.search(parts[-1]):
        return None
    alias, _renamed = _alias(seg, j)
    return alias or parts[-1], True, SEQUENCE_COLUMNS


def _strip_subqueries(tokens: Sequence[st.Token]) -> List[st.Token]:
    """去掉括号里的子查询(标量子查询的列属于它自己的 FROM)。"""
    out: List[st.Token] = []
    i = 0
    while i < len(tokens):
        if _punct(tokens[i], "(") and i + 1 < len(tokens) and tokens[i + 1].is_word("select", "with"):
            i = sp.matching(tokens, i) + 1
            continue
        out.append(tokens[i])
        i += 1
    return out


def _refs(tokens: Sequence[st.Token]) -> List[Tuple[str, str]]:
    """列引用:(限定名, 列名),没写限定名的限定名为空。没写限定名的取 sqlparts.column_refs 的口径
    (关键字、类型名、别名定义、函数名不算),减去写了限定名的。"""
    toks = _strip_subqueries(tokens)
    qualified: List[Tuple[str, str]] = []
    i = 0
    while i < len(toks):
        prev = toks[i - 1] if i > 0 else None
        if toks[i].kind not in (st.WORD, st.QIDENT) or (prev is not None and (
                _punct(prev, ".") or (prev.kind == st.OP and prev.text == "::"))):
            i += 1
            continue
        name, nxt = sp.qualified(toks, i)
        parts = name.split(".")
        if len(parts) > 1 and not (nxt < len(toks) and _punct(toks[nxt], "(")):
            qualified.append((parts[-2], parts[-1]))
        i = max(nxt, i + 1)
    bare = collections.Counter(sp.column_refs(toks))
    bare.subtract(collections.Counter(col for _q, col in qualified))
    return qualified + [("", col) for col, n in bare.items() for _k in range(max(n, 0))]


def _main_tokens(items: Sequence[st.Token], bounds: Dict[str, Tuple[int, int]]) -> List[st.Token]:
    out: List[st.Token] = []
    for name, skip in _MAIN_CLAUSES:
        if name in bounds:
            a, b = bounds[name]
            out.extend(items[a + skip:b])
    return out


def _reads_sequences(sources: Sequence[Tuple[str, bool, Optional[FrozenSet[str]]]], refs: Sequence[Tuple[str, str]]) -> bool:
    """经序列读的列都是序列列、每个序列至少读一列序列独有的;没写限定名的列要么是子查询输出,要么是序列列。"""
    seqs: Set[str] = {q for q, is_seq, _o in sources if is_seq}
    derived: Set[str] = {c for _q, is_seq, outs in sources if not is_seq and outs for c in outs}
    known = {q for q, _s, _o in sources}
    for qual, col in refs:
        if qual and qual not in known:
            return False
        if (qual in seqs or not qual) and col not in SEQUENCE_COLUMNS and col not in (derived if not qual else ()):
            return False
    for q in seqs:
        used = {c for qq, c in refs if qq == q or (not qq and len(seqs) == 1)}
        if not used & SEQUENCE_ONLY:
            return False
    return True


def one_row_from(items: Sequence[st.Token], bounds: Dict[str, Tuple[int, int]], inner_rows: InnerRows) -> bool:
    """主查询 FROM 里每一项都只出一行(合并查询、选择列表里的集合返回函数由调用方先排除)。"""
    if "from" not in bounds:
        return False
    a, b = bounds["from"]
    split = _segments(items[a + 1:b])
    if not split or not split[0]:
        return False
    sources = []
    for seg in split[0]:
        found = _source(seg, inner_rows)
        if found is None:
            return False
        sources.append(found)
    if not any(is_seq for _q, is_seq, _o in sources):
        return True
    return _reads_sequences(sources, _refs(_main_tokens(items, bounds) + split[1]))
