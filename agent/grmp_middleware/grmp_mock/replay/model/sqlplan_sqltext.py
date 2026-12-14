"""SQL 文本的轻量处理(计划家族用):归一化比对、取表与别名、拆谓词、对齐绑定值。

不是 SQL 解析器,只认业务 SQL 常见的写法(单条 SELECT / UPDATE / DELETE / INSERT,FROM + JOIN,WHERE 里 AND 连接的
简单比较)。认不出的部分一律放过,由调用方按「没有这条谓词」处理 —— 宁可计划粗一点,也不在这里报错。

- normalize(text):小写、去注释、压空白、字面量 / $n / ? 一律换成 ?、去掉限定前缀(schema. 与 别名.),
  用来把技能送来的文本(占位符已换成样例值、表名可能被补了 schema)对上世界里的 SQL。
- binds(world_text, given_text):两份文本按词法单元对齐,得到世界 SQL 里 $n 对应的样例值(EXPLAIN 带字面量时用)。
- shape(text):取表、别名、谓词、ORDER BY、LIMIT、GROUP BY、聚合,给自动生成计划用。
"""
from __future__ import annotations

import re
from dataclasses import dataclass, field
from typing import Dict, List, Optional, Sequence, Tuple

_TOKEN_RE = re.compile(r"""
    (?P<str>'(?:''|[^'])*')
  | (?P<param>\$\d+|\?|:\d+)
  | (?P<num>\d+(?:\.\d+)?(?:[eE][+-]?\d+)?)
  | (?P<ident>"[^"]+"|[A-Za-z_][A-Za-z0-9_$#]*)
  | (?P<op><>|!=|>=|<=|::|\|\||[=<>(),.*;+\-/%])
  | (?P<ws>\s+)
  | (?P<other>.)
""", re.X | re.S)

_TYPED_LITERAL = frozenset({"date", "timestamp", "time", "interval"})
_KEYWORDS_END_TABLE = frozenset({"where", "join", "inner", "left", "right", "full", "cross", "on", "group", "order",
                                 "limit", "having", "union", "set", "values", "using", "natural", "offset", "for",
                                 "returning", "window", "intersect", "except", "minus", "as", "partition"})


@dataclass(frozen=True)
class Token:
    kind: str
    text: str


def _strip_comments(text: str) -> str:
    text = re.sub(r"/\*.*?\*/", " ", text, flags=re.S)
    return "\n".join(line.split("--", 1)[0] if "'" not in line else line for line in text.splitlines())


def tokens(text: str) -> List[Token]:
    out: List[Token] = []
    for m in _TOKEN_RE.finditer(_strip_comments(text or "")):
        kind = m.lastgroup or "other"
        if kind == "ws":
            continue
        out.append(Token(kind, m.group(0)))
    return out


def _fold(tok: Token) -> str:
    if tok.kind in ("str", "param", "num"):
        return "?"
    if tok.kind == "ident":
        return tok.text.strip('"').lower()
    return tok.text


def _norm_tokens(toks: Sequence[Token]) -> List[Token]:
    """去掉 ident. 限定前缀、typed literal 的类型词(DATE '…')、末尾分号;IN (?, ?, …) 收成 IN (?)。"""
    out: List[Token] = []
    i = 0
    while i < len(toks):
        t = toks[i]
        nxt = toks[i + 1] if i + 1 < len(toks) else None
        if t.kind == "ident" and nxt is not None and nxt.text == "." and i + 2 < len(toks) \
                and toks[i + 2].kind == "ident":
            i += 2
            continue
        if t.kind == "ident" and t.text.lower() in _TYPED_LITERAL and nxt is not None and nxt.kind == "str":
            i += 1
            continue
        if t.text == "::" and nxt is not None and nxt.kind == "ident":
            i += 2
            continue
        out.append(t)
        i += 1
    while out and out[-1].text == ";":
        out.pop()
    return out


def normalize(text: str) -> str:
    folded = [_fold(t) for t in _norm_tokens(tokens(text))]
    joined = " ".join(folded)
    joined = re.sub(r"\(\s*\?(?:\s*,\s*\?)+\s*\)", "( ? )", joined)
    return joined


def placeholders(text: str) -> List[str]:
    """文本里未替换的占位符($n、?、:n),按出现顺序。"""
    return [t.text for t in tokens(text) if t.kind == "param"]


def binds(world_text: str, given_text: str) -> Dict[str, str]:
    """世界 SQL 的 $n → 给定文本同位置的字面量原文(含引号)。对不齐返回空字典。
    世界 SQL 里写死的常量('P'、0)在给定文本里换了值的,也记一条「原常量 → 新常量」:手写计划的条件跟着换,
    不会出现 EXPLAIN 给的是 'X1'、计划里还写着 'P' 的情形。"""
    wt = _norm_tokens(tokens(world_text))
    gt = _norm_tokens(tokens(given_text))
    if len(wt) != len(gt):
        return {}
    out: Dict[str, str] = {}
    for a, b in zip(wt, gt):
        if _fold(a) != _fold(b):
            return {}
        if a.kind == "param" and a.text.startswith("$") and b.kind in ("str", "num"):
            out[a.text] = b.text
        elif a.kind in ("str", "num") and b.kind in ("str", "num") and a.text != b.text:
            out.setdefault(a.text, b.text)
    return out


# ---------------------------------------------------------------- 形状(自动生成计划用)

@dataclass(frozen=True)
class TableRef:
    name: str          # 原文里的表名(可能带 schema),小写
    alias: str         # 别名;没写就是表名本身(去 schema)


@dataclass(frozen=True)
class Pred:
    alias: str         # 列所属别名(可能为空:单表时不写前缀)
    column: str
    op: str            # = <> < <= > >= like in isnull
    rhs: str           # 原文:$1、'abc'、42、o.cust_no ……
    rhs_alias: str = ""
    rhs_column: str = ""

    @property
    def is_join(self) -> bool:
        return bool(self.rhs_column)


@dataclass(frozen=True)
class Shape:
    kind: str                                  # select / update / delete / insert / other
    tables: Tuple[TableRef, ...]
    preds: Tuple[Pred, ...]
    order_by: Tuple[Tuple[str, str, bool], ...]  # (alias, 列, 是否降序)
    limit: Optional[int]
    group_by: Tuple[Tuple[str, str], ...]
    aggregates: int
    select_cols: Tuple[Tuple[str, str], ...]
    left_joins: Tuple[str, ...] = field(default_factory=tuple)


def _lower(tok: Token) -> str:
    return tok.text.strip('"').lower() if tok.kind == "ident" else tok.text.lower()


def _table_refs(toks: List[Token]) -> Tuple[List[TableRef], List[str]]:
    refs: List[TableRef] = []
    left: List[str] = []
    depth = 0
    for i, t in enumerate(toks):
        if t.text == "(":
            depth += 1
        elif t.text == ")":
            depth -= 1
        word = _lower(t)
        if word not in ("from", "join", "update", "into") or i + 1 >= len(toks) or toks[i + 1].kind != "ident":
            continue
        j, name = i + 1, _lower(toks[i + 1])
        if j + 2 < len(toks) and toks[j + 1].text == "." and toks[j + 2].kind == "ident":
            name, j = name + "." + _lower(toks[j + 2]), j + 2
        if word == "from" and i >= 2 and _lower(toks[i - 2]) == "extract":
            continue
        alias, after = name.split(".")[-1], j + 1
        k = j + 1
        if k < len(toks) and _lower(toks[k]) == "as":
            k += 1
        if k < len(toks) and toks[k].kind == "ident" and _lower(toks[k]) not in _KEYWORDS_END_TABLE:
            alias, after = _lower(toks[k]), k + 1
        refs.append(TableRef(name, alias))
        if word == "join" and i >= 1 and _lower(toks[i - 1]) in ("left", "outer"):
            left.append(alias)
        if word == "from":
            refs.extend(_comma_tables(toks, after))
    return refs, left


def _comma_tables(toks: List[Token], k: int) -> List[TableRef]:
    """FROM a x, b y 这种逗号连接的表。"""
    out = []
    while k + 1 < len(toks) and toks[k].text == "," and toks[k + 1].kind == "ident":
        name, j = _lower(toks[k + 1]), k + 1
        if j + 2 < len(toks) and toks[j + 1].text == "." and toks[j + 2].kind == "ident":
            name, j = name + "." + _lower(toks[j + 2]), j + 2
        alias = name.split(".")[-1]
        if j + 1 < len(toks) and toks[j + 1].kind == "ident" and _lower(toks[j + 1]) not in _KEYWORDS_END_TABLE:
            alias, j = _lower(toks[j + 1]), j + 1
        out.append(TableRef(name, alias))
        k = j + 1
    return out


def _colref(toks: List[Token], i: int) -> Tuple[str, str, int]:
    """位置 i 起的列引用 → (别名, 列, 下一个位置);不是列引用返回 ("", "", i)。"""
    if i < len(toks) and toks[i].kind == "ident":
        if i + 2 < len(toks) and toks[i + 1].text == "." and toks[i + 2].kind == "ident":
            return _lower(toks[i]), _lower(toks[i + 2]), i + 3
        return "", _lower(toks[i]), i + 1
    return "", "", i


_OPS = ("=", "<>", "!=", "<", "<=", ">", ">=")


def _clause(toks: List[Token], start_words: Tuple[str, ...], stop: frozenset) -> List[Token]:
    depth, on, out = 0, False, []
    for t in toks:
        w = _lower(t)
        if t.text == "(":
            depth += 1
        elif t.text == ")":
            depth -= 1
        if depth == 0 and w in start_words:
            on = True
            continue
        if on and depth == 0 and w in stop:
            on = False
        if on:
            out.append(t)
    return out


def _preds(toks: List[Token]) -> List[Pred]:
    out: List[Pred] = []
    i = 0
    while i < len(toks):
        alias, col, j = _colref(toks, i)
        if not col or j >= len(toks):
            i += 1
            continue
        op = _lower(toks[j])
        if op in _OPS and j + 2 < len(toks) and _lower(toks[j + 1]) in _TYPED_LITERAL and toks[j + 2].kind == "str":
            out.append(Pred(alias, col, op, toks[j + 2].text))
            i = j + 3
        elif op in _OPS and j + 1 < len(toks):
            ra, rc, k = _colref(toks, j + 1)
            rhs = toks[j + 1].text if not rc else (ra + "." + rc if ra else rc)
            out.append(Pred(alias, col, "<>" if op == "!=" else op, rhs, ra if rc and ra else "",
                            rc if rc and (ra or rc not in ("now", "current_date", "sysdate")) else ""))
            i = max(k, j + 2)
        elif op in ("like", "in") and j + 1 < len(toks):
            out.append(Pred(alias, col, op, toks[j + 1].text))
            i = j + 2
        elif op == "is" and j + 1 < len(toks) and _lower(toks[j + 1]) == "null":
            out.append(Pred(alias, col, "isnull", "null"))
            i = j + 2
        elif op == "between" and j + 3 < len(toks):
            out.append(Pred(alias, col, ">=", toks[j + 1].text))
            out.append(Pred(alias, col, "<=", toks[j + 3].text))
            i = j + 4
        else:
            i = j
    return [p for p in out if not (p.rhs_column and p.rhs_column in ("now", "sysdate"))]


def _order_by(toks: List[Token]) -> List[Tuple[str, str, bool]]:
    body = _clause(toks, ("order",), frozenset({"limit", "offset", "for", "fetch"}))
    out, i = [], 0
    if body and _lower(body[0]) == "by":
        body = body[1:]
    while i < len(body):
        alias, col, j = _colref(body, i)
        if not col:
            i += 1
            continue
        desc = j < len(body) and _lower(body[j]) == "desc"
        out.append((alias, col, desc))
        while j < len(body) and _lower(body[j]) in ("asc", "desc", "nulls", "first", "last"):
            j += 1
        i = j
    return out


def _limit(toks: List[Token]) -> Optional[int]:
    for i, t in enumerate(toks[:-1]):
        if _lower(t) == "limit" and toks[i + 1].kind == "num":
            return int(float(toks[i + 1].text))
        if _lower(t) == "first" and toks[i + 1].kind == "num":
            return int(float(toks[i + 1].text))
    return None


def _group_by(toks: List[Token]) -> List[Tuple[str, str]]:
    body = _clause(toks, ("group",), frozenset({"having", "order", "limit"}))
    if body and _lower(body[0]) == "by":
        body = body[1:]
    out, i = [], 0
    while i < len(body):
        alias, col, j = _colref(body, i)
        if col and (j >= len(body) or body[j].text in (",", ")")):
            out.append((alias, col))
        i = max(j, i + 1)
    return out


def _select_cols(toks: List[Token]) -> Tuple[List[Tuple[str, str]], int]:
    body = _clause(toks, ("select",), frozenset({"from"}))
    cols, aggs, i = [], 0, 0
    while i < len(body):
        w = _lower(body[i])
        if w in ("count", "sum", "avg", "min", "max") and i + 1 < len(body) and body[i + 1].text == "(":
            aggs += 1
        if w in ("as", "distinct"):
            i += 2 if w == "as" else 1
            continue
        alias, col, j = _colref(body, i)
        if col and (j >= len(body) or body[j].text != "("):
            cols.append((alias, col))
        i = max(j, i + 1)
    return cols, aggs


def shape(text: str) -> Shape:
    toks = tokens(text)
    head = _lower(toks[0]) if toks else ""
    kind = head if head in ("select", "update", "delete", "insert") else ("select" if head == "with" else "other")
    refs, left = _table_refs(toks)
    where = _clause(toks, ("where", "on"), frozenset({"group", "order", "limit", "having", "join", "left", "inner",
                                                       "right", "full", "returning", "where", "on"}))
    sel, aggs = _select_cols(toks)
    return Shape(kind=kind, tables=tuple(refs), preds=tuple(_preds(where)), order_by=tuple(_order_by(toks)),
                 limit=_limit(toks), group_by=tuple(_group_by(toks)), aggregates=aggs, select_cols=tuple(sel),
                 left_joins=tuple(left))


def quoted_names(raw: str) -> List[str]:
    """'a','b''c' → ['a', "b'c"](技能传的 IN 列表)。"""
    return [m.group(1).replace("''", "'") for m in re.finditer(r"'((?:''|[^'])*)'", raw or "")]
