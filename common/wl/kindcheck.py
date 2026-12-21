"""申请 SQL 的静态检查:拿种类不一的系统目录里的对象标识调函数,种类限定却不保证先过滤(v1.7.2 rc8)。

**按机制认,不认具体函数。** 系统目录里有一类表,一行一个对象、对象种类不一:列字典里同一张表同时有「<前缀>kind」
与「<前缀>name」两列的(mixed_kind_sources,如 relkind / relname)。拿这类表的对象标识(oid 列,或转成 ::reg* 标识类型的)
当参数调函数时,有的函数遇到别的种类的对象直接报错。种类限定(<前缀>kind = …)写在 WHERE / ON 里不保证先过滤:
- 函数写在过滤条件里(WHERE / ON / HAVING):执行器可能先算函数,再看种类;
- 函数写在子查询 / CTE / UNION 分支的输出列里、外层又按输出过滤:外层条件会被下推到这一层,同样可能先算函数。
写在最外层查询输出列里的,过滤之后才算;写进 CASE WHEN 的,只对限定种类的行求值 —— 这两种不查。
没有种类限定(比如按别的目录连到对象那一行)的不查。openGauss 5.0.3 上实测过这几种写法(rc8 交接)。
遇错不报错的函数同样会被退回一次,提示里说明原样重交即可。
"""
from __future__ import annotations

from typing import Dict, List, Optional, Sequence, Set, Tuple

from . import sqlparse, syscols
from . import sqlparts as sp
from . import sqltoken as st
from .sqlwords import FROM_IN_FUNC, KEYWORDS, TYPE_WORDS

KIND_SUFFIX, NAME_SUFFIX = "kind", "name"
IDENTIFIER_COLUMN = "oid"
IDENTIFIER_CAST_PREFIX = "reg"          # ::regclass、::regproc 这类对象标识类型
_FILTER_WORDS = frozenset({"where", "on", "having"})
_SCOPE_WORDS = frozenset({"select", "from", "where", "on", "having", "group", "order", "limit", "offset", "join",
                          "using", "union", "intersect", "except", "window", "fetch", "returning"})
FILTER, PUSHDOWN = "filter", "pushdown"
POSITION_TEXT = {FILTER: "函数写在过滤条件里，执行时不保证先按种类过滤",
                 PUSHDOWN: "函数在子查询 / CTE 的输出列里，外层按输出过滤时条件会被下推到这一层，执行时不保证先按种类过滤"}

Ref = Tuple[str, str, int, int]          # (限定名, 列名, 起, 止)


def mixed_kind_sources(dic: Optional[syscols.SysColumns] = None) -> Dict[str, str]:
    """列字典里一行一个对象、种类不一的目录 → 种类列(同一张表有 <前缀>kind 与 <前缀>name 两列)。"""
    dic = dic or syscols.load()
    out: Dict[str, str] = {}
    for view, cols in dic.views.items():
        names = set(cols)
        kinds = [c for c in cols if c.endswith(KIND_SUFFIX) and c[:-len(KIND_SUFFIX)] + NAME_SUFFIX in names]
        if kinds:
            out[view] = kinds[0]
    return out


def _aliases(items: Sequence[st.Token], d: Sequence[int]) -> Dict[str, str]:
    """FROM / JOIN 后面的表(任何深度)→ {别名或表名: 规范表名};函数源、子查询不记。"""
    out: Dict[str, str] = {}
    for i, tok in enumerate(items):
        if not tok.is_word("from", "join") or sp._enclosing_opener(items, d, i) in FROM_IN_FUNC:
            continue
        j = i + 1
        while True:
            j = _alias_item(items, j, out)
            if tok.is_word("join") or not (j < len(items) and items[j].kind == st.PUNCT and items[j].text == ","
                                            and d[j] == d[i]):
                break
            j += 1
    return out


def _alias_item(items: Sequence[st.Token], i: int, out: Dict[str, str]) -> int:
    """读一个 FROM 项,把表名与别名记进 out;返回这一项之后的下标。"""
    while i < len(items) and items[i].is_word("only", "lateral"):
        i += 1
    if i >= len(items) or items[i].kind not in (st.WORD, st.QIDENT):
        return i
    name, i = sp.qualified(items, i)
    if i < len(items) and items[i].kind == st.PUNCT and items[i].text == "(":
        return sp.matching(items, i) + 1
    source = sqlparse.source_name(name)
    out.setdefault(source.split(".")[-1], source)
    if i < len(items) and items[i].is_word("as"):
        i += 1
    if i < len(items) and (items[i].kind == st.QIDENT or (items[i].kind == st.WORD and items[i].low not in KEYWORDS)):
        out[sp._ident(items[i])] = source
        i += 1
    return i


def _case_spans(items: Sequence[st.Token]) -> List[Tuple[int, int]]:
    """CASE … END 的下标区间(含嵌套)。"""
    spans: List[Tuple[int, int]] = []
    stack: List[int] = []
    for i, tok in enumerate(items):
        if tok.is_word("case"):
            stack.append(i)
        elif tok.is_word("end") and stack:
            spans.append((stack.pop(), i))
    return spans


def _inside(spans: Sequence[Tuple[int, int]], i: int) -> bool:
    return any(a < i < b for a, b in spans)


def _clause_of(items: Sequence[st.Token], d: Sequence[int], i: int) -> Tuple[str, int]:
    """下标 i 所在的子句关键字与它的下标(往前找同层或外层最近的):where / on / having / select …;找不到为 ("", -1)。"""
    level = d[i]
    for k in range(i - 1, -1, -1):
        if d[k] > level:
            continue
        level = min(level, d[k])
        if items[k].kind == st.WORD and items[k].low in _SCOPE_WORDS:
            return items[k].low, k
    return "", -1


def _refs(items: Sequence[st.Token], start: int, stop: int) -> List[Ref]:
    """[start, stop) 里的列引用;不带限定的限定名为空串。函数名、类型名、关键字不算。"""
    out: List[Ref] = []
    i = start
    while i < stop:
        tok = items[i]
        if tok.kind not in (st.WORD, st.QIDENT):
            i += 1
            continue
        name, nxt = sp.qualified(items, i)
        is_call = nxt < len(items) and items[nxt].kind == st.PUNCT and items[nxt].text == "("
        prev = items[i - 1] if i > 0 else None
        is_type = prev is not None and ((prev.kind == st.OP and prev.text == "::") or prev.is_word("as")) \
            and (tok.low in TYPE_WORDS or tok.low.startswith(IDENTIFIER_CAST_PREFIX))
        bare_kw = nxt == i + 1 and tok.kind == st.WORD and tok.low in KEYWORDS
        if not (is_call or is_type or bare_kw):
            qual, _, col = name.rpartition(".")
            out.append((qual, col, i, nxt))
        i = nxt
    return out


def _identifier(items: Sequence[st.Token], ref: Ref) -> bool:
    """对象标识:oid 列,或紧跟 ::reg* 转换的列。"""
    _qual, col, _i, nxt = ref
    if col == IDENTIFIER_COLUMN:
        return True
    return (nxt + 1 < len(items) and items[nxt].kind == st.OP and items[nxt].text == "::"
            and items[nxt + 1].kind == st.WORD and items[nxt + 1].low.startswith(IDENTIFIER_CAST_PREFIX))


def _owners(qual: str, aliases: Dict[str, str], mixed: Dict[str, str]) -> List[str]:
    """列引用的限定名 → 它可能属于的种类不一的目录别名(不带限定时:本 SQL 里全部这类别名)。"""
    candidates = [a for a, src in aliases.items() if src in mixed]
    if not qual:
        return candidates
    key = qual.split(".")[-1]
    return [key] if key in candidates else []


def _kind_filtered(items: Sequence[st.Token], d: Sequence[int], aliases: Dict[str, str], mixed: Dict[str, str],
                   cases: Sequence[Tuple[int, int]]) -> Set[str]:
    """种类列出现在 WHERE / ON / HAVING 里、又不在 CASE 里的目录别名。"""
    out: Set[str] = set()
    for qual, col, i, _nxt in _refs(items, 0, len(items)):
        if _inside(cases, i) or _clause_of(items, d, i)[0] not in _FILTER_WORDS:
            continue
        out |= {a for a in _owners(qual, aliases, mixed) if col == mixed[aliases[a]]}
    return out


def _position(items: Sequence[st.Token], d: Sequence[int], i: int) -> str:
    """函数调用的位置会不会先于种类过滤求值:过滤条件里(FILTER)、被外层过滤的子查询输出列里(PUSHDOWN);否则空串。"""
    word, k = _clause_of(items, d, i)
    if word in _FILTER_WORDS:
        return FILTER
    if word == "select" and d[k] > 0 and any(t.is_word("where", "having") and d[j] < d[k] for j, t in enumerate(items)):
        return PUSHDOWN
    return ""


def _one_alias_per_source(owners: Set[str], aliases: Dict[str, str]) -> List[str]:
    """每张目录只留一个名字,有别名时用别名(提示里写 别名.种类列)。"""
    best: Dict[str, str] = {}
    for alias in sorted(owners, key=lambda a: (a == aliases[a], a)):
        best.setdefault(aliases[alias], alias)
    return [best[src] for src in sorted(best)]


def _call_owners(items: Sequence[st.Token], i: int, aliases: Dict[str, str], mixed: Dict[str, str],
                 filtered: Set[str]) -> List[str]:
    """下标 i 处函数调用的参数里,取自「种类限定写在 WHERE / ON 里」的目录的对象标识 → 那几个目录别名。"""
    args = _refs(items, i + 2, sp.matching(items, i + 1))
    owners = {a for ref in args if _identifier(items, ref) for a in _owners(ref[0], aliases, mixed) if a in filtered}
    return _one_alias_per_source(owners, aliases)


def problems(sql: str, dic: Optional[syscols.SysColumns] = None) -> List[str]:
    """退回说明(逐个函数调用);不查返回空列表。"""
    stmts = st.statements(st.tokenize(sql))
    if not stmts:
        return []
    items = stmts[0]
    d = st.depths(items)
    mixed = mixed_kind_sources(dic)
    aliases = _aliases(items, d)
    if not any(src in mixed for src in aliases.values()):
        return []
    cases = _case_spans(items)
    filtered = _kind_filtered(items, d, aliases, mixed, cases)
    out: List[str] = []
    for i, tok in enumerate(items):
        is_call = tok.kind == st.WORD and i + 1 < len(items) and items[i + 1].kind == st.PUNCT and items[i + 1].text == "("
        if not is_call or tok.low in KEYWORDS or _inside(cases, i):
            continue
        where = _position(items, d, i)
        for alias in (_call_owners(items, i, aliases, mixed, filtered) if where else ()):
            kind = mixed[aliases[alias]]
            text = ("%s(…) 的参数是 %s（别名 %s）里的对象标识，这张目录里对象种类不一；种类限定（%s）写在 WHERE / ON 里，%s。"
                    "按对象种类才能调用的函数请用 CASE WHEN 包住：CASE WHEN %s.%s IN (…) THEN %s(…) END，WHERE 不保证先过滤"
                    % (tok.low, aliases[alias], alias, kind, POSITION_TEXT[where], alias, kind, tok.low))
            if text not in out:
                out.append(text)
    return out
