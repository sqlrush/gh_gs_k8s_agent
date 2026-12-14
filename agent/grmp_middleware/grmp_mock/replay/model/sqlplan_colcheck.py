"""EXPLAIN 自由文本的列引用检查:引用了目录里没有的列,按真库报错,不落到通用估算。

真库在解析阶段就报 column "x" does not exist(限定写法 column t.x does not exist;限定前缀不是本语句的表或别名时
missing FROM-clause entry for table "t"),不会给计划。只在送来的文本对不上世界 SQL 时用(世界 SQL 按剧本可信)。

保守口径 —— 宁可漏报,不误报:
  - 认不全的语句整条放过:不是 SELECT / INSERT / UPDATE / DELETE、带子查询(不止一个 SELECT)、WITH、集合运算、
    表在目录里找不到(系统表 / 视图,或由规划阶段报「relation 不存在」);
  - 只查处在操作数位置的标识符:跳过关键字与伪列、函数名(后跟括号)、类型名(:: 之后)、别名(AS 之后,或紧跟在
    一个操作数之后,如 SELECT sum(x) total)、表名 / schema / 表别名本身;SELECT 里起的别名可在 ORDER BY 等处引用。
"""
from __future__ import annotations

from typing import Callable, Dict, FrozenSet, List, Optional, Sequence

from .sqlplan_auto import PlanError
from .sqlplan_sqltext import Token, shape, tokens
from .sqlplan_stats import find_table

Lookup = Callable[[str], Optional[Sequence[str]]]

KEYWORDS = frozenset("""
    select from where and or not in is null like ilike similar to between exists case when then else end as on
    join inner left right full outer cross natural using group by order having limit offset fetch first next rows row
    only union all distinct intersect except minus asc desc nulls last insert into values update set delete returning
    for nowait skip locked share of key no true false unknown default with recursive over partition range groups
    unbounded preceding following current window filter within interval date time timestamp timestamptz zone at
    escape any some array cast collate lateral ordinality conflict do nothing both leading trailing overlaps
    symmetric asymmetric isnull notnull tablesample repeatable connect prior start siblings nocycle
    epoch year month day hour minute second millisecond microsecond dow doy week quarter isodow isoyear century
    decade millennium timezone timezone_hour timezone_minute without varying precision double character char
    varchar numeric decimal integer int int2 int4 int8 bigint smallint boolean bool text real float bytea json jsonb
    uuid name regclass oid
""".split())
PSEUDO = frozenset("""
    current_date current_time current_timestamp localtime localtimestamp current_user session_user user current_role
    current_schema current_catalog sysdate systimestamp now rownum rowid ctid xmin xmax cmin cmax tableoid
    xc_node_id level excluded
""".split())
_LITERAL_WORDS = frozenset({"null", "true", "false", "end"})
_SET_OPS = frozenset({"union", "intersect", "except", "minus"})


def _word(tok: Token) -> str:
    return tok.text.strip('"').lower() if tok.kind == "ident" else tok.text.lower()


def _operand_end(tok: Optional[Token]) -> bool:
    """tok 能结束一个操作数(其后紧跟的标识符只能是别名)。"""
    if tok is None:
        return False
    if tok.kind in ("str", "num", "param") or tok.text == ")":
        return True
    return tok.kind == "ident" and (_word(tok) not in KEYWORDS or _word(tok) in _LITERAL_WORDS)


def _skippable(toks: Sequence[Token], i: int) -> bool:
    """位置 i 的标识符不是列引用(或不归这里查)。"""
    w = _word(toks[i])
    prev = toks[i - 1] if i else None
    nxt = toks[i + 1] if i + 1 < len(toks) else None
    if w in KEYWORDS or w in PSEUDO:
        return True
    if nxt is not None and nxt.text in ("(", "."):
        return True                                   # 函数名;限定前缀在看到后半段时一起查
    if prev is not None and (prev.text == "::" or _word(prev) == "as"):
        return True
    return prev is not None and prev.text != "." and _operand_end(prev)


def _aliases(toks: Sequence[Token]) -> FrozenSet[str]:
    """语句里起的别名(AS 之后、紧跟操作数之后的标识符):ORDER BY / GROUP BY 可以引用。"""
    out = set()
    for i, t in enumerate(toks):
        prev = toks[i - 1] if i else None
        if t.kind == "ident" and prev is not None and prev.text != "." and (_word(prev) == "as" or _operand_end(prev)):
            out.add(_word(t))
    return frozenset(out)


def _strip_line_comments(text: str) -> str:
    """去掉 -- 行注释(引号里的不算);块注释由 tokens() 去。sqltext 遇到带引号的行整行保留注释,这里要更严。"""
    out: List[str] = []
    i, quoted = 0, False
    while i < len(text):
        ch = text[i]
        if ch == "'":
            quoted = not quoted
        elif not quoted and text.startswith("--", i):
            nl = text.find("\n", i)
            i = len(text) if nl < 0 else nl
            continue
        out.append(ch)
        i += 1
    return "".join(out)


def _in_scope(toks: Sequence[Token]) -> bool:
    words = [_word(t) for t in toks]
    if not words or words[0] not in ("select", "insert", "update", "delete"):
        return False
    derived = any(a == "(" and b == "select" for a, b in zip(words, words[1:]))   # 子查询 / 派生表
    return words.count("select") <= 1 and not derived and not _SET_OPS.intersection(words)


def _tables(text: str, lookup: Lookup) -> Optional[Dict[str, FrozenSet[str]]]:
    """别名与表名(去 schema)→ 列集合;有一张表在目录里找不到就给 None(整条放过)。"""
    out: Dict[str, FrozenSet[str]] = {}
    for ref in shape(text).tables:
        cols = lookup(ref.name)
        if cols is None:
            return None
        cols = frozenset(c.lower() for c in cols)
        out[ref.alias] = cols
        out[ref.name.split(".")[-1]] = out.get(ref.name.split(".")[-1], frozenset()) | cols
    return out


def _qualified(toks: Sequence[Token], i: int, tables: Dict[str, FrozenSet[str]], names: FrozenSet[str]) -> Optional[str]:
    """q.col 的后半段:q 是本语句的表或别名就查 col;q 是 schema 等其他名字放过;都不是按真库报缺 FROM。"""
    q, col = _word(toks[i - 2]), _word(toks[i])
    if q in tables:
        return None if col in tables[q] or col in PSEUDO else "column %s.%s does not exist" % (q, col)
    if q in names or q in PSEUDO:
        return None
    return 'missing FROM-clause entry for table "%s"' % q


def problem(text: str, lookup: Lookup) -> Optional[str]:
    """送来的语句引用了目录里没有的列 → 真库的报错正文;没问题或认不全 → None。lookup(表名) → 列名,找不到给 None。"""
    text = _strip_line_comments(text or "")
    toks = tokens(text)
    if not _in_scope(toks):
        return None
    tables = _tables(text, lookup)
    if not tables:
        return None
    names = frozenset(tables) | frozenset(p for ref in shape(text).tables for p in ref.name.split("."))
    aliases = _aliases(toks)
    all_cols = frozenset().union(*tables.values())
    for i, t in enumerate(toks):
        if t.kind != "ident" or _skippable(toks, i):
            continue
        w = _word(t)
        if i >= 2 and toks[i - 1].text == "." and toks[i - 2].kind == "ident":
            msg = _qualified(toks, i, tables, names)
        else:
            msg = None if w in all_cols or w in names or w in aliases else 'column "%s" does not exist' % w
        if msg:
            return msg
    return None


def ensure_columns(st, text: str, db: str) -> None:
    """EXPLAIN 的自由文本引用了目录里没有的列时抛 PlanError(消息同真库)。"""
    def lookup(name: str) -> Optional[List[str]]:
        tb = find_table(st, name, db)
        return None if tb is None else [c for c, _t in tb.columns]

    msg = problem(text, lookup)
    if msg:
        raise PlanError(msg)
