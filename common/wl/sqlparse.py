"""轻量 SQL 解析:归一化、指纹,数据来源 / 输出列 / 过滤列 / 占位符。

不是完整的 SQL 解析器:只认白名单条目与模型草稿里常见的查询形态(SELECT、WITH、UNION、子查询、JOIN、SHOW、EXPLAIN)。
认不出结构时 ok=False(note 写原因),调用方退回关键词匹配;keywords 总有值。
"""
from __future__ import annotations

import dataclasses
import hashlib
import re
from typing import Dict, List, Optional, Sequence, Tuple

from . import onerow
from . import sqlparts as sp
from . import sqltoken as st
from .sqlwords import KEYWORDS

UNNAMED = sp.UNNAMED
_SPLIT_WORDS = re.compile(r"[a-z0-9]+")


@dataclasses.dataclass(frozen=True)
class Parsed:
    ok: bool = False
    kind: str = ""
    sources: Tuple[str, ...] = ()
    columns: Tuple[str, ...] = ()
    star: bool = False
    filters: Tuple[str, ...] = ()
    param_filters: Tuple[Tuple[str, Tuple[str, ...]], ...] = ()
    placeholders: Tuple[str, ...] = ()
    refs: Tuple[str, ...] = ()
    functions: Tuple[str, ...] = ()
    limited: bool = False
    aggregated: bool = False
    grouped: bool = False
    ordered: bool = False
    joined: bool = False
    nested: bool = False
    complete: bool = True
    statements: int = 1
    keywords: Tuple[str, ...] = ()
    explain_target: str = ""
    clauses: Tuple[Tuple[str, str], ...] = ()
    note: str = ""
    # 主查询各输出项取自哪些原始列(v1.7.3 rc6):(输出列名, ((原始列, 包着它的函数), …), 是否原样取一列——只改名或转类型)。
    # 「包着它的函数」为空表示这一列在表达式里直接出现(CASE、运算等);*、聚合、子查询、窗口函数的输出项不记
    origins: Tuple[Tuple[str, Tuple[Tuple[str, Tuple[str, ...]], ...], bool], ...] = ()
    # 只在函数调用里出现的列 → 包着它的函数(v1.7.3 rc6):f(c.oid, …) 里的 oid 要的是函数结果,不是这一列
    wrapped: Tuple[Tuple[str, Tuple[str, ...]], ...] = ()
    single_row: bool = False              # 主查询没有 FROM、也不是合并查询:只出一行(v1.7.3 rc7)
    # 结果最多一行(v1.7.7,onerow.py):不是合并查询、选择列表里没有集合返回函数,且整体聚合、没有 FROM、
    # LIMIT 1,或 FROM 里每一项都只出一行(序列、本身最多一行的子查询)
    one_row: bool = False

    @property
    def whole_aggregate(self) -> bool:
        """整体聚合(有聚合、没有 GROUP BY):只出一行。"""
        return self.aggregated and not self.grouped

    def filter_columns_of(self, param: str) -> Tuple[str, ...]:
        return dict(self.param_filters).get(param, ())

    def clause(self, name: str) -> str:
        return dict(self.clauses).get(name, "")

    def to_summary(self) -> Dict[str, list]:
        return {"sources": list(self.sources), "columns": list(self.columns), "filters": list(self.filters)}


# ---------------------------------------------------------------- 归一化与指纹

def normalize(sql: str) -> str:
    """小写、去注释、折叠空白、常量与 {{x}} 换成 ?、去掉末尾分号。"""
    toks = st.tokenize(sql).items
    while toks and toks[-1].kind == st.PUNCT and toks[-1].text == ";":
        toks = toks[:-1]
    out = []
    for tok in toks:
        if tok.kind in (st.STRING, st.NUMBER, st.PLACEHOLDER, st.PARAM):
            out.append("?")
        elif tok.kind == st.WORD:
            out.append(tok.text.lower())
        elif tok.kind == st.QIDENT:
            out.append('"%s"' % tok.text)
        else:
            out.append(tok.text)
    return " ".join(out)


def fingerprint(sql: str) -> str:
    return hashlib.sha256(normalize(sql).encode("utf-8")).hexdigest()


def source_name(name: str) -> str:
    """数据来源的规范名:小写、去 pg_catalog. 前缀。"""
    low = (name or "").strip().lower()
    return low[len("pg_catalog."):] if low.startswith("pg_catalog.") else low


def placeholders(sql: str) -> Tuple[str, ...]:
    out: List[str] = []
    for tok in st.tokenize(sql).items:
        out.extend(p for p in tok.placeholders if p not in out)
    return tuple(out)


# ---------------------------------------------------------------- 文本重建

def _glue(prev: Optional[st.Token], tok: st.Token) -> bool:
    if prev is None:
        return True
    if (prev.kind == st.PUNCT and prev.text in "(.") or (prev.kind == st.OP and prev.text == "::"):
        return True
    if (tok.kind == st.PUNCT and tok.text in ",)." ) or (tok.kind == st.OP and tok.text == "::"):
        return True
    return tok.kind == st.PUNCT and tok.text == "(" and prev.kind == st.WORD and prev.text.lower() not in KEYWORDS


def render_tokens(items: Sequence[st.Token], strip_qualifiers: bool = False) -> str:
    """记号拼回文本(注释已去);strip_qualifiers 时 a.b → b。"""
    out: List[str] = []
    prev: Optional[st.Token] = None
    i = 0
    while i < len(items):
        tok = items[i]
        if strip_qualifiers and tok.kind in (st.WORD, st.QIDENT):
            name_end = sp.qualified(items, i)[1]
            if name_end > i + 1:
                i = name_end - 1
                tok = items[i]
        text = '"%s"' % tok.text if tok.kind == st.QIDENT else tok.text
        out.append(text if _glue(prev, tok) else " " + text)
        prev = tok
        i += 1
    return "".join(out).strip()


# ---------------------------------------------------------------- 主查询

def _skip_ctes(items: Sequence[st.Token]) -> Tuple[int, Tuple[str, ...]]:
    """WITH 列表之后主查询的起点与 CTE 名字;认不出返回 (-1, ())。"""
    i = 2 if (len(items) > 1 and items[1].is_word("recursive")) else 1
    names: List[str] = []
    while i < len(items):
        tok = items[i]
        if tok.kind not in (st.WORD, st.QIDENT):
            return -1, ()
        names.append(tok.text if tok.kind == st.QIDENT else tok.text.lower())
        i += 1
        if i < len(items) and items[i].kind == st.PUNCT and items[i].text == "(":
            i = sp.matching(items, i) + 1
        if not (i < len(items) and items[i].is_word("as")):
            return -1, ()
        i += 1
        while i < len(items) and items[i].is_word("not", "materialized"):
            i += 1
        if not (i < len(items) and items[i].kind == st.PUNCT and items[i].text == "("):
            return -1, ()
        i = sp.matching(items, i) + 1
        if i < len(items) and items[i].kind == st.PUNCT and items[i].text == ",":
            i += 1
            continue
        return i, tuple(names)
    return -1, ()


_MARKS = ("from", "where", "having", "limit", "offset", "fetch", "window")
_COMPOUND_TAIL = ("limit", "offset", "fetch")     # 合并查询末尾管整个结果的子句


def _clause_bounds(items: Sequence[st.Token], d: Sequence[int], start: int) -> Dict[str, Tuple[int, int]]:
    """主查询(从 start 的 SELECT 起、同一深度)各子句的 [起, 止) 下标;关键字本身含在内。
    UNION / INTERSECT / EXCEPT 之后只再认最末尾的 LIMIT / OFFSET / FETCH:它们管整个合并结果(v1.7.3 rc7)。"""
    base = d[start]
    marks: List[Tuple[str, int]] = [("select", start)]
    end, compound = len(items), False
    for j in range(start + 1, len(items)):
        tok = items[j]
        if d[j] < base:
            end = j
            break
        if d[j] != base or tok.kind != st.WORD:
            continue
        low = tok.text.lower()
        if compound:
            if low in _COMPOUND_TAIL:
                marks.append((low, j))
            continue
        if low in _MARKS and not (low == "from" and j > 0 and items[j - 1].is_word("distinct")):
            marks.append((low, j))
        elif low in ("group", "order") and j + 1 < len(items) and items[j + 1].is_word("by"):
            marks.append((low, j))
        elif low in ("union", "intersect", "except"):
            marks.append(("union", j))
            compound = True
    out: Dict[str, Tuple[int, int]] = {}
    stops = [m[1] for m in marks[1:]] + [end]
    for (name, pos), stop in zip(marks, stops):
        out.setdefault(name, (pos, stop))
    return out


def _select_items(items: Sequence[st.Token], span: Tuple[int, int]) -> List[Tuple[st.Token, ...]]:
    i = span[0] + 1
    while i < span[1] and items[i].is_word("distinct", "all"):
        if items[i].is_word("distinct") and i + 1 < span[1] and items[i + 1].is_word("on"):
            i = sp.matching(items, i + 2) + 1
        else:
            i += 1
    return sp.split_top(items[i:span[1]])


def _spans(items: Sequence[st.Token], d: Sequence[int], word: str) -> List[Tuple[st.Token, ...]]:
    """所有深度上 WHERE / HAVING 子句的记号段。"""
    out = []
    for i, tok in enumerate(items):
        if tok.is_word(word):
            end = i + 1
            while end < len(items) and d[end] >= d[i]:
                nxt = items[end]
                if d[end] == d[i] and nxt.kind == st.WORD and nxt.text.lower() in (
                        "group", "having", "order", "limit", "offset", "union", "intersect", "except", "window",
                        "fetch", "returning", "for", "where"):
                    break
                end += 1
            out.append(tuple(items[i + 1:end]))
    return out


def _keywords(*groups: Sequence[str]) -> Tuple[str, ...]:
    out: List[str] = []
    for group in groups:
        for text in group:
            for w in _SPLIT_WORDS.findall(text.lower()):
                if len(w) > 1 and w not in out and w not in ("pg", "gs", "stat", "dbe"):
                    out.append(w)
    return tuple(out)


def _uniq(values: Sequence[str]) -> Tuple[str, ...]:
    out: List[str] = []
    for v in values:
        if v and v not in out:
            out.append(v)
    return tuple(out)


# ---------------------------------------------------------------- 入口

def parse(sql: str) -> Parsed:
    """解析一条 SQL(多条时只解析第一条,statements 记条数)。不改入参。"""
    toks = st.tokenize(sql)
    stmts = st.statements(toks)
    base = {"placeholders": placeholders(sql), "complete": not toks.unterminated and st.balanced(toks.items),
            "statements": len(stmts)}
    if not stmts:
        return Parsed(note="没有可解析的语句", **base)
    items = stmts[0]
    head = items[0]
    kind = head.text.lower() if head.kind == st.WORD else ""
    funcs = _uniq(sp.functions(items))
    if kind == "show":
        return _parse_show(items, base, funcs)
    if kind == "explain":
        return _parse_explain(items, base, funcs)
    if kind not in ("select", "with"):
        words = [t.text for t in items if t.kind == st.WORD]
        return Parsed(kind=kind or "other", functions=funcs, keywords=_keywords(words), note="不是查询语句", **base)
    return _parse_query(items, kind, base, funcs)


def _parse_show(items: Sequence[st.Token], base: dict, funcs: Tuple[str, ...]) -> Parsed:
    name = ".".join(t.text.lower() for t in items[1:] if t.kind in (st.WORD, st.QIDENT))
    ok = bool(name) and base["complete"]
    return Parsed(ok=ok, kind="show", sources=("pg_settings",), columns=(name,) if name else (), functions=funcs,
                  keywords=_keywords(["settings", name]), note="" if ok else "SHOW 后面没有参数名", **base)


def _parse_explain(items: Sequence[st.Token], base: dict, funcs: Tuple[str, ...]) -> Parsed:
    i = 1
    if i < len(items) and items[i].kind == st.PUNCT and items[i].text == "(":
        i = sp.matching(items, i) + 1
    while i < len(items) and items[i].is_word("analyze", "analyse", "verbose", "costs", "performance"):
        i += 1
    rest = items[i:]
    if len(rest) == 1 and rest[0].kind == st.PLACEHOLDER:
        return Parsed(ok=base["complete"], kind="explain", explain_target=rest[0].placeholders[0], functions=funcs,
                      keywords=_keywords(["explain", "plan"]), **base)
    inner = parse(render_tokens(rest)) if rest else Parsed()
    return Parsed(ok=base["complete"] and bool(rest), kind="explain", sources=inner.sources, functions=funcs,
                  keywords=_keywords(["explain", "plan"], inner.sources), **base)


def _item_body(item: Sequence[st.Token]) -> List[st.Token]:
    """输出项去掉别名后的表达式记号。"""
    toks = list(item)
    alias = sp._explicit_alias(toks)
    if alias is not None:
        toks = toks[:-2] if (len(toks) >= 2 and toks[-2].is_word("as")) else toks[:-1]
    return toks


def _item_refs(item: Sequence[st.Token]) -> List[str]:
    return sp.column_refs(_item_body(item))


def _plain_column(item: Sequence[st.Token]) -> bool:
    """输出项是不是原样取一列(a.b、a.b::text,可带别名)。"""
    toks = sp._strip_casts(_item_body(item))
    return bool(toks) and toks[0].kind in (st.WORD, st.QIDENT) and all(
        t.kind in (st.WORD, st.QIDENT) or (t.kind == st.PUNCT and t.text == ".") for t in toks)


def _calls(toks: Sequence[st.Token]) -> List[Tuple[str, int, int]]:
    """记号里的函数调用(含嵌套的):(函数名小写短名, 名字起点, 右括号下标)。"""
    out: List[Tuple[str, int, int]] = []
    i = 0
    while i < len(toks):
        tok = toks[i]
        if tok.kind not in (st.WORD, st.QIDENT):
            i += 1
            continue
        name, nxt = sp.qualified(toks, i)
        single_kw = nxt == i + 1 and tok.kind == st.WORD and tok.text.lower() in sp._NOT_FUNC_WORDS
        if nxt < len(toks) and toks[nxt].kind == st.PUNCT and toks[nxt].text == "(" and not single_kw \
                and not sp._alias_position(toks, i):
            out.append((name.split(".")[-1].lower(), i, sp.matching(toks, nxt)))
        i = nxt
    return out


Uses = Dict[str, Optional[Tuple[str, ...]]]       # 列 → None(直接出现过)或包着它的函数


def _ref_uses(toks: Sequence[st.Token]) -> Uses:
    """一段记号里每个列引用的用法:在函数调用外直接出现过的记 None,只在函数调用里出现的记包着它的函数。"""
    calls = _calls(toks)
    inner: Dict[str, Tuple[str, ...]] = {}
    for fname, start, end in calls:
        for ref in sp.column_refs(toks[start + 1:end]):
            inner = {**inner, ref.lower(): tuple(dict.fromkeys(inner.get(ref.lower(), ()) + (fname,)))}
    inside = {k for _f, start, end in calls for k in range(start, end + 1)}
    bare = {r.lower() for r in sp.column_refs([t for k, t in enumerate(toks) if k not in inside])}
    return {ref: (None if ref in bare else inner.get(ref, ())) for ref in list(bare) + list(inner)}


def _merge_uses(parts: Sequence[Uses]) -> Uses:
    out: Uses = {}
    for part in parts:
        for ref, funcs in part.items():
            had = out.get(ref, ())
            out = {**out, ref: None if (funcs is None or had is None) else tuple(dict.fromkeys(had + funcs))}
    return out


def _origin(item: Sequence[st.Token]) -> Optional[Tuple[str, Tuple[Tuple[str, Tuple[str, ...]], ...], bool]]:
    """一个输出项 → (输出列名, ((原始列, 包着它的函数), …), 是否原样取一列);*、聚合、子查询、窗口函数、认不出列名的不记。"""
    name, star = sp.item_name(item)
    if star or name == UNNAMED or sp.has_aggregate(item) or any(t.is_word("select", "over") for t in item):
        return None
    refs = _uniq([r.lower() for r in _item_refs(item)])
    uses = _ref_uses(_item_body(item))
    pairs = tuple((r, uses.get(r) or ()) for r in refs)
    return (name, pairs, len(refs) == 1 and _plain_column(item)) if refs else None


def _wrapped(segments: Sequence[Sequence[st.Token]], refs: Sequence[str]) -> Tuple[Tuple[str, Tuple[str, ...]], ...]:
    """refs 里只在函数调用里出现的列 → 包着它的函数。"""
    uses = _merge_uses([_ref_uses(seg) for seg in segments])
    return tuple((r.lower(), uses[r.lower()] or ()) for r in refs
                 if r.lower() in uses and uses[r.lower()] is not None)


def _span_tokens(items: Sequence[st.Token], bounds: Dict[str, Tuple[int, int]], name: str,
                 skip: int) -> Tuple[st.Token, ...]:
    if name not in bounds:
        return ()
    a, b = bounds[name]
    return tuple(items[a + skip:b])


def select_outputs(sql: str) -> Tuple[Tuple[str, Tuple[str, ...]], ...]:
    """主查询(UNION 取第一段)每个输出项:(列名, 表达式里引用的原始列,小写;含聚合、子查询里的)。
    * 不算;不是查询或认不出结构时为空。同名的输出项合并。(v1.7.3 rc6,申请检查「判读规则逐列写到」用)"""
    stmts = st.statements(st.tokenize(sql or ""))
    if not stmts or stmts[0][0].kind != st.WORD or stmts[0][0].text.lower() not in ("select", "with"):
        return ()
    items = stmts[0]
    start, _ctes = (0, ()) if items[0].is_word("select") else _skip_ctes(items)
    if start < 0 or start >= len(items) or not items[start].is_word("select"):
        return ()
    found: Dict[str, Tuple[str, ...]] = {}
    for it in _select_items(items, _clause_bounds(items, st.depths(items), start)["select"]):
        name, star = sp.item_name(it)
        if not star:
            found = {**found, name: _uniq(list(found.get(name, ())) + [r.lower() for r in _item_refs(it)])}
    return tuple(found.items())


def select_calls(sql: str) -> Dict[str, Tuple[str, ...]]:
    """主查询(UNION 取第一段)每个输出项里调用的函数短名(小写,含子查询里的):{列名: (函数, …)}。* 不算;
    认不出结构时为空。(v1.7.3 rc7,申请检查「聚合算出的列写明怎么算」用)"""
    stmts = st.statements(st.tokenize(sql or ""))
    if not stmts or stmts[0][0].kind != st.WORD or stmts[0][0].text.lower() not in ("select", "with"):
        return {}
    items = stmts[0]
    start, _ctes = (0, ()) if items[0].is_word("select") else _skip_ctes(items)
    if start < 0 or start >= len(items) or not items[start].is_word("select"):
        return {}
    found: Dict[str, Tuple[str, ...]] = {}
    for it in _select_items(items, _clause_bounds(items, st.depths(items), start)["select"]):
        name, star = sp.item_name(it)
        if not star:
            found = {**found, name: _uniq(list(found.get(name, ())) + [n for n, _a, _b in _calls(list(it))])}
    return found


def _one_row(items: Sequence[st.Token], bounds: Dict[str, Tuple[int, int]], aggregated: bool) -> bool:
    if "union" in bounds or onerow.set_returning(_span_tokens(items, bounds, "select", 1)):
        return False
    if (aggregated and "group" not in bounds) or "from" not in bounds:
        return True
    if render_tokens(_span_tokens(items, bounds, "limit", 1)) == "1":
        return True
    return onerow.one_row_from(items, bounds, _inner_rows)


def _inner_rows(toks: Sequence[st.Token]) -> Tuple[bool, Optional[frozenset]]:
    """括号里的子查询:(结果是否最多一行, 输出列;有 * 时为 None)。"""
    toks = tuple(toks)
    kind = toks[0].text.lower() if toks and toks[0].kind == st.WORD else ""
    if kind not in ("select", "with") or not st.balanced(toks):
        return False, None
    inner = _parse_query(toks, kind, {"placeholders": (), "complete": True, "statements": 1}, ())
    return inner.one_row, None if inner.star else frozenset(inner.columns)


def _parse_query(items: Sequence[st.Token], kind: str, base: dict, funcs: Tuple[str, ...]) -> Parsed:
    d = st.depths(items)
    start, ctes = (0, ()) if kind == "select" else _skip_ctes(items)
    if start < 0 or start >= len(items) or not items[start].is_word("select"):
        words = [t.text for t in items if t.kind == st.WORD]
        return Parsed(kind=kind, functions=funcs, keywords=_keywords(words), note="WITH 结构认不出", **base)
    raw_sources, _ = sp.sources(items, d, set(ctes))
    srcs = _uniq([source_name(s) for s in raw_sources])
    bounds = _clause_bounds(items, d, start)
    sel = _select_items(items, bounds["select"])
    names = [sp.item_name(it) for it in sel]
    aliases = {n for n, _ in names}
    where_spans = _spans(items, d, "where") + _spans(items, d, "having")
    main_where = _span_tokens(items, bounds, "where", 1) + _span_tokens(items, bounds, "having", 1)
    tail = _span_tokens(items, bounds, "group", 2) + _span_tokens(items, bounds, "order", 2)
    refs = [r for it in sel for r in _item_refs(it)] + sp.column_refs(main_where) + \
        [r for r in sp.column_refs(tail) if r not in aliases]
    from_span = _span_tokens(items, bounds, "from", 1)
    clauses = (("select", ", ".join(render_tokens(it, strip_qualifiers=True) for it in sel)),) + tuple(
        (name, render_tokens(_span_tokens(items, bounds, name, skip), strip_qualifiers=True))
        for name, skip in (("where", 1), ("group", 2), ("having", 1), ("order", 2), ("limit", 1))
        if name in bounds)
    columns = _uniq([n for n, star in names if not star])
    ok = base["complete"] and bool(sel) and (bool(srcs) or "from" not in bounds)
    aggregated = "group" in bounds or any(sp.has_aggregate(it) for it in sel)
    return Parsed(
        ok=ok, kind=kind, sources=srcs, columns=columns, star=any(star for _, star in names),
        filters=_uniq([c for span in where_spans for c in sp.column_refs(span)]),
        param_filters=tuple(sorted(sp.param_filters(where_spans).items())),
        refs=_uniq(refs), functions=funcs,
        limited="limit" in bounds or "fetch" in bounds, single_row="from" not in bounds and "union" not in bounds,
        aggregated=aggregated, one_row=ok and _one_row(items, bounds, aggregated),
        grouped="group" in bounds, ordered="order" in bounds,
        joined=any(t.is_word("join") for t in from_span) or len(sp.split_top(from_span)) > 1,
        nested=bool(ctes) or any(t.is_word("select") for t in items[start + 1:]),
        keywords=_keywords(srcs, columns, funcs), clauses=clauses,
        origins=tuple(o for o in (_origin(it) for it in sel) if o is not None),
        wrapped=_wrapped([_item_body(it) for it in sel] + [main_where, tail], _uniq(refs)),
        note="" if ok else ("正文不完整" if not base["complete"] else "没认出输出列或数据来源"), **base)
