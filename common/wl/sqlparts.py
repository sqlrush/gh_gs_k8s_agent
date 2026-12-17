"""sqlparse 的部件:输出项列名、数据来源、过滤列、列引用、函数调用。都是记号流上的纯函数。"""
from __future__ import annotations

from typing import Dict, List, Optional, Sequence, Set, Tuple

from . import sqltoken as st
from .sqlwords import AGGREGATES, COLUMN_LIKE, FROM_IN_FUNC, KEYWORDS, NOT_ALIAS_AFTER, TYPE_WORDS

UNNAMED = "?column?"
_NAME_KINDS = (st.WORD, st.QIDENT)


def _at(items: Sequence[st.Token], i: int) -> Optional[st.Token]:
    return items[i] if 0 <= i < len(items) else None


def _is(tok: Optional[st.Token], kind: str, text: str = "") -> bool:
    return tok is not None and tok.kind == kind and (not text or tok.text.lower() == text)


def _ident(tok: st.Token) -> str:
    return tok.text if tok.kind == st.QIDENT else tok.text.lower()


def matching(items: Sequence[st.Token], i: int) -> int:
    depth = 0
    for j in range(i, len(items)):
        tok = items[j]
        if tok.kind == st.PUNCT and tok.text == "(":
            depth += 1
        elif tok.kind == st.PUNCT and tok.text == ")":
            depth -= 1
            if depth == 0:
                return j
    return len(items)


def qualified(items: Sequence[st.Token], i: int) -> Tuple[str, int]:
    parts = [_ident(items[i])]
    j = i + 1
    while _is(_at(items, j), st.PUNCT, ".") and _at(items, j + 1) is not None and items[j + 1].kind in _NAME_KINDS:
        parts.append(_ident(items[j + 1]))
        j += 2
    return ".".join(parts), j


def split_top(items: Sequence[st.Token], sep: str = ",") -> List[Tuple[st.Token, ...]]:
    """按本层的逗号拆(括号里的不拆)。"""
    out, buf, depth = [], [], 0
    for tok in items:
        if tok.kind == st.PUNCT and tok.text == "(":
            depth += 1
        elif tok.kind == st.PUNCT and tok.text == ")":
            depth -= 1
        if depth == 0 and tok.kind == st.PUNCT and tok.text == sep:
            out.append(tuple(buf))
            buf = []
        else:
            buf.append(tok)
    if buf:
        out.append(tuple(buf))
    return out


# ---------------------------------------------------------------- 输出项列名

def _strip_casts(toks: List[st.Token]) -> List[st.Token]:
    """去掉末尾的 ::类型 / ::类型(n,m)。"""
    while len(toks) >= 2:
        if toks[-1].kind == st.PUNCT and toks[-1].text == ")":
            k = len(toks) - 1
            depth = 0
            while k >= 0:
                if _is(toks[k], st.PUNCT, ")"):
                    depth += 1
                elif _is(toks[k], st.PUNCT, "("):
                    depth -= 1
                    if depth == 0:
                        break
                k -= 1
            if k >= 2 and toks[k - 1].kind == st.WORD and _is(toks[k - 2], st.OP, "::"):
                toks = toks[:k - 2]
                continue
            return toks
        if toks[-1].kind == st.WORD and _is(toks[-2], st.OP, "::"):
            toks = toks[:-2]
            continue
        if toks[-1].kind == st.WORD and toks[-1].text.lower() in ("precision", "zone", "varying") \
                and len(toks) >= 3:
            toks = toks[:-1]
            continue
        return toks
    return toks


def _explicit_alias(toks: Sequence[st.Token]) -> Optional[str]:
    if len(toks) >= 2 and toks[-1].kind in _NAME_KINDS and _is(toks[-2], st.WORD, "as"):
        return _ident(toks[-1])
    if len(toks) >= 2 and toks[-1].kind == st.QIDENT and not _is(toks[-2], st.PUNCT, "."):
        return toks[-1].text
    if len(toks) >= 2 and toks[-1].kind == st.WORD and toks[-1].text.lower() not in KEYWORDS:
        prev = toks[-2]
        if prev.kind == st.OP or (prev.kind == st.PUNCT and prev.text in ".(,"):
            return None
        if prev.kind == st.WORD and prev.text.lower() in NOT_ALIAS_AFTER:
            return None
        return _ident(toks[-1])
    return None


def item_name(item: Sequence[st.Token]) -> Tuple[str, bool]:
    """一个输出项的列名(PG 的命名规则的常见部分);第二个值:是不是 * / t.*。"""
    toks = list(item)
    if toks and toks[0].is_word("distinct", "all"):
        toks = toks[1:]
    if not toks:
        return UNNAMED, False
    if _is(toks[-1], st.OP, "*") and (len(toks) == 1 or _is(toks[-2], st.PUNCT, ".")):
        return "*", True
    alias = _explicit_alias(toks)
    if alias:
        return alias, False
    toks = _strip_casts(toks)
    if not toks:
        return UNNAMED, False
    if all(t.kind in _NAME_KINDS or _is(t, st.PUNCT, ".") for t in toks) and toks[0].kind in _NAME_KINDS:
        name = _ident(toks[-1])
        plain = name not in KEYWORDS or name in COLUMN_LIKE or toks[-1].kind == st.QIDENT
        return (name, False) if plain else (UNNAMED, False)
    first = toks[0]
    if first.kind == st.WORD and first.text.lower() == "case":
        return "case", False
    if first.kind in _NAME_KINDS:
        fname, nxt = qualified(toks, 0)
        if _is(_at(toks, nxt), st.PUNCT, "(") and matching(toks, nxt) == len(toks) - 1:
            short = fname.split(".")[-1]
            if short == "cast":
                inner = toks[nxt + 1:len(toks) - 1]
                cut = next((k for k, t in enumerate(inner) if t.is_word("as")), len(inner))
                name, _ = item_name(inner[:cut])
                return (name if name != UNNAMED else UNNAMED), False
            return short, False
    return UNNAMED, False


# ---------------------------------------------------------------- 数据来源

def _enclosing_opener(items: Sequence[st.Token], depth_of: Sequence[int], i: int) -> str:
    """下标 i 所在括号前面那个词(小写);不在括号里返回空串。"""
    want = depth_of[i] - 1
    if want < 0:
        return ""
    for k in range(i - 1, -1, -1):
        if depth_of[k] == want and _is(items[k], st.PUNCT, "("):
            prev = _at(items, k - 1)
            return prev.text.lower() if prev is not None and prev.kind == st.WORD else ""
    return ""


def _from_item(items: Sequence[st.Token], i: int, ctes: Set[str], found: List[str], funcs: List[str]) -> int:
    """读一个 FROM 项,记下来源;返回这一项之后的下标。"""
    while _at(items, i) is not None and items[i].is_word("only", "lateral"):
        i += 1
    tok = _at(items, i)
    if tok is None:
        return i
    if _is(tok, st.PUNCT, "("):
        i = matching(items, i) + 1
    elif tok.kind in _NAME_KINDS:
        name, i = qualified(items, i)
        if _is(_at(items, i), st.PUNCT, "("):
            funcs.append(name)
            found.append(name)
            i = matching(items, i) + 1
        elif name.lower() not in ctes:
            found.append(name)
    if _is(_at(items, i), st.WORD, "as"):
        i += 1
    alias = _at(items, i)
    if alias is not None and alias.kind in _NAME_KINDS and (alias.kind == st.QIDENT or alias.text.lower() not in KEYWORDS):
        i += 1
        if _is(_at(items, i), st.PUNCT, "("):
            i = matching(items, i) + 1
    return i


def sources(items: Sequence[st.Token], depth_of: Sequence[int], ctes: Set[str]) -> Tuple[List[str], List[str]]:
    """全部 FROM / JOIN 后面的表、视图、函数源(任何深度);CTE 名字不算。返回 (来源, 其中的函数源)。"""
    found: List[str] = []
    funcs: List[str] = []
    for i, tok in enumerate(items):
        if not tok.is_word("from", "join"):
            continue
        if tok.text.lower() == "from":
            if _enclosing_opener(items, depth_of, i) in FROM_IN_FUNC:
                continue
            prev = _at(items, i - 1)
            if prev is not None and prev.is_word("distinct", "delete"):
                continue
        j = _from_item(items, i + 1, ctes, found, funcs)
        if tok.text.lower() == "join":
            continue
        while _is(_at(items, j), st.PUNCT, ",") and depth_of[j] == depth_of[i]:
            j = _from_item(items, j + 1, ctes, found, funcs)
    return found, funcs


# ---------------------------------------------------------------- 列引用、函数

def _skip_alias(items: Sequence[st.Token], i: int) -> int:
    if _is(_at(items, i), st.WORD, "as"):
        i += 1
    tok = _at(items, i)
    if tok is not None and tok.kind in _NAME_KINDS and (tok.kind == st.QIDENT or tok.text.lower() not in KEYWORDS):
        i += 1
    return i


def column_refs(items: Sequence[st.Token]) -> List[str]:
    """一段记号里的列引用(a.b 取 b);函数名、关键字、类型名、别名定义、占位不算。"""
    out: List[str] = []
    i = 0
    while i < len(items):
        tok = items[i]
        if tok.kind not in _NAME_KINDS:
            i += 1
            continue
        name, nxt = qualified(items, i)
        prev = _at(items, i - 1)
        if prev is not None and prev.is_word("from", "join") and not _is(_at(items, nxt), st.PUNCT, "("):
            i = _skip_alias(items, nxt)                 # 子查询里 FROM / JOIN 后面的表名与别名
            continue
        if _is(prev, st.PUNCT, "(") and _at(items, i - 2) is not None and items[i - 2].is_word("extract"):
            i = nxt                                     # EXTRACT(EPOCH FROM …) 里的字段名
            continue
        is_func = _is(_at(items, nxt), st.PUNCT, "(")
        is_type = _is(prev, st.OP, "::") or (prev is not None and prev.is_word("as"))
        low = name.split(".")[-1]
        column_like = low in COLUMN_LIKE and not _is(_at(items, nxt), st.WORD, "zone")
        keyword = tok.kind == st.WORD and nxt == i + 1 and not column_like and (
            low in KEYWORDS or low in TYPE_WORDS and is_type)
        if not (is_func or is_type or keyword) and _at(items, i + 1) is not None \
                and items[i + 1].kind == st.STRING and low in TYPE_WORDS:
            keyword = True                              # timestamp '…' / interval '…' 这类带类型的字面量
        if not (is_func or is_type or keyword):
            out.append(name.split(".")[-1] if "." not in name or tok.kind == st.WORD else name.split(".")[-1])
        i = nxt
    return out


_NOT_FUNC_WORDS = (KEYWORDS - {"any", "some", "left", "right"}) | {"explain"}


def _alias_position(items: Sequence[st.Token], i: int) -> bool:
    """i 处的名字是不是别名(… ) w(a, b) / 表名 w(a, b) / AS w(a, b)):前面是右括号、AS 或另一个名字。"""
    prev = _at(items, i - 1)
    if prev is None:
        return False
    if _is(prev, st.PUNCT, ")") or prev.is_word("as"):
        return True
    return prev.kind == st.QIDENT or (prev.kind == st.WORD and prev.text.lower() not in KEYWORDS)


def functions(items: Sequence[st.Token]) -> List[str]:
    """全部函数调用名(小写,带 schema 前缀时保留前缀)。"""
    out: List[str] = []
    i = 0
    while i < len(items):
        tok = items[i]
        if tok.kind in _NAME_KINDS:
            name, nxt = qualified(items, i)
            single_kw = nxt == i + 1 and tok.kind == st.WORD and tok.text.lower() in _NOT_FUNC_WORDS
            if _is(_at(items, nxt), st.PUNCT, "(") and not single_kw and not _alias_position(items, i):
                out.append(name.lower())
            i = nxt
            continue
        i += 1
    return out


def has_aggregate(item: Sequence[st.Token]) -> bool:
    """输出项里有没有聚合(窗口函数 … OVER 不算,子查询里的不算)。"""
    if any(t.is_word("select") for t in item):
        return False
    for i, tok in enumerate(item):
        if tok.kind == st.WORD and tok.text.lower() in AGGREGATES and _is(_at(item, i + 1), st.PUNCT, "("):
            end = matching(item, i + 1)
            if not _is(_at(item, end + 1), st.WORD, "over"):
                return True
    return False


# ---------------------------------------------------------------- 过滤与参数

def _conditions(span: Sequence[st.Token]) -> List[Tuple[st.Token, ...]]:
    out, buf = [], []
    for tok in span:
        if tok.is_word("and", "or"):
            out.append(tuple(buf))
            buf = []
        else:
            buf.append(tok)
    out.append(tuple(buf))
    return [c for c in out if c]


def _placeholders_of(tokens: Sequence[st.Token]) -> List[str]:
    out: List[str] = []
    for tok in tokens:
        if tok.kind in (st.PLACEHOLDER, st.STRING):
            out.extend(p for p in tok.placeholders if p not in out)
    return out


def param_filters(spans: Sequence[Sequence[st.Token]]) -> Dict[str, Tuple[str, ...]]:
    """WHERE / HAVING 里每个占位参数过滤的是哪些列(BETWEEN … AND 的后半截跟着前半截)。"""
    out: Dict[str, List[str]] = {}
    for span in spans:
        prev_cols: List[str] = []
        for cond in _conditions(span):
            cols = [c for c in column_refs(cond)]
            names = _placeholders_of(cond)
            use = cols or prev_cols
            for name in names:
                bucket = out.setdefault(name, [])
                bucket.extend(c for c in use if c not in bucket)
            prev_cols = cols or prev_cols
    return {k: tuple(v) for k, v in out.items()}
