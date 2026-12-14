"""plans 条目的宽松匹配:换了写法的语句也按世界声明的计划出(智能体照过程源码把变量换成常量、只取 SELECT 部分、
改成逗号连接 + WHERE、日期写成 to_date(…) 之类)。

  plans:
    - id: 2207341856
      match: {tables: [batch.t_settle_acct, acct.t_acct_txn]}   # 读的表(INSERT 的目标表不算),顺序无关
      variants: [...]

送来的语句按归一文本对不上任何世界 SQL 时才看这里。认作同一条要同时满足:
  1. 读的表集合与 match.tables 相同;
  2. 比较条件的「形状」与世界 SQL 相同:每个条件取 (左边表达式, 比较符, 右边是哪一列 / 常量),别名前缀与类型转换
     不算,常量、$n、过程变量都算「常量」—— 连接列不同或多了 / 少了条件的语句不会误认;
  3. variant 里出现的每个 $n 都能取到值:取计划中「表达式 比较符 $n」的左边,到送来的语句里找同一表达式比较的常量。
有一条不满足就不认(走自动规划),计划里不会留下 $n。送来的是 SELECT 而 variant 顶上是 Insert / Update / Delete 时
去掉这一层,在 sqlplan_engine 里做。
"""
from __future__ import annotations

from typing import Any, Dict, FrozenSet, Iterable, List, Mapping, Optional, Sequence, Set, Tuple

from .sqlplan_spec import entries
from .sqlplan_sqltext import Token, shape, tokens
from .sqlplan_stats import find_table

_CMP = {"=": "=", "<>": "<>", "!=": "<>", "<": "<", "<=": "<=", ">": ">", ">=": ">="}
_TYPED = frozenset({"date", "timestamp", "time", "interval"})
_COND_KEYS = ("cond", "filter", "hash_cond", "join_filter")
Sig = Tuple[str, str, str]


# ---------------------------------------------------------------- 表达式(按词法单元)

def _skip_cast(toks: Sequence[Token], end: int) -> int:
    while end >= 2 and toks[end].kind == "ident" and toks[end - 1].text == "::":
        end -= 2
    return end


def _expr_start(toks: Sequence[Token], end: int) -> int:
    """以 end 结尾(含)的表达式从哪开始:列 / 别名.列 / (…) / 函数(…)。"""
    if toks[end].text == ")":
        depth, k = 0, end
        while k >= 0:
            depth += 1 if toks[k].text == ")" else -1 if toks[k].text == "(" else 0
            if depth == 0:
                break
            k -= 1
        return k - 1 if k >= 1 and toks[k - 1].kind == "ident" else max(k, 0)
    if end >= 2 and toks[end - 1].text == "." and toks[end - 2].kind == "ident":
        return end - 2
    return end


def _norm(part: Sequence[Token]) -> str:
    """去别名前缀、去类型转换、小写、去掉整体外层括号。"""
    out: List[str] = []
    i = 0
    while i < len(part):
        t = part[i]
        if t.kind == "ident" and i + 1 < len(part) and part[i + 1].text == ".":
            i += 2
            continue
        if t.text == "::" and i + 1 < len(part) and part[i + 1].kind == "ident":
            i += 2
            continue
        out.append(t.text.strip('"').lower())
        i += 1
    while len(out) >= 2 and out[0] == "(" and out[-1] == ")" and _balanced(out[1:-1]):
        out = out[1:-1]
    return "".join(out)


def _balanced(parts: Sequence[str]) -> bool:
    depth = 0
    for p in parts:
        depth += 1 if p == "(" else -1 if p == ")" else 0
        if depth < 0:
            return False
    return depth == 0


def _lhs(toks: Sequence[Token], op_at: int) -> Optional[str]:
    if op_at < 1:
        return None
    end = _skip_cast(toks, op_at - 1)
    if toks[end].kind not in ("ident",) and toks[end].text != ")":
        return None
    return _norm(toks[_expr_start(toks, end):end + 1])


def _call_end(toks: Sequence[Token], start: int) -> int:
    """start 处的左括号配对的右括号位置。"""
    depth, k = 0, start
    while k < len(toks):
        depth += 1 if toks[k].text == "(" else -1 if toks[k].text == ")" else 0
        if depth == 0:
            return k
        k += 1
    return len(toks) - 1


def _rhs(toks: Sequence[Token], at: int, columns: FrozenSet[str]) -> Tuple[str, Optional[str]]:
    """比较符右边 → (形状, 常量原文或 None)。形状:const / col:列 / expr:归一表达式。"""
    if at >= len(toks):
        return "", None
    t = toks[at]
    if t.kind in ("str", "num", "param"):
        return "const", t.text if t.kind != "param" else None
    if t.text == "-" and at + 1 < len(toks) and toks[at + 1].kind == "num":
        return "const", "-" + toks[at + 1].text
    if t.kind != "ident":
        return "", None
    word = t.text.strip('"').lower()
    if word in _TYPED and at + 1 < len(toks) and toks[at + 1].kind == "str":
        return "const", toks[at + 1].text
    if at + 1 < len(toks) and toks[at + 1].text == "(":
        body = toks[at:_call_end(toks, at + 1) + 1]
        inner = [x for i, x in enumerate(body) if x.kind == "ident" and i > 0 and body[i - 1].text != "::"
                 and not (i + 1 < len(body) and body[i + 1].text == "(")]
        if not inner:
            return "const", "".join(x.text + (" " if x.text == "," else "") for x in body)
        return "expr:" + _norm(body), None
    col = toks[at + 2].text.strip('"').lower() if at + 2 < len(toks) and toks[at + 1].text == "." else word
    return ("col:" + col, None) if col in columns else ("const", None)


def comparisons(text: str, columns: FrozenSet[str]) -> List[Tuple[Sig, Optional[str]]]:
    """语句里的比较条件:((左边, 比较符, 右边形状), 常量原文)。列与列的等值按两边排序,写反了也算同一条。"""
    toks = tokens(text)
    out = []
    for i, t in enumerate(toks):
        op = _CMP.get(t.text)
        if op is None:
            continue
        left = _lhs(toks, i)
        kind, lit = _rhs(toks, i + 1, columns)
        if not left or not kind:
            continue
        if op == "=" and kind.startswith("col:") and kind[4:] < left:
            left, kind = kind[4:], "col:" + left
        out.append(((left, op, kind), lit))
    return out


# ---------------------------------------------------------------- 匹配

def read_tables(st, text: str, db: str) -> FrozenSet[str]:
    sh = shape(text)
    refs = sh.tables[1:] if sh.kind == "insert" else sh.tables
    out = set()
    for ref in refs:
        tb = find_table(st, ref.name, db)
        out.add(tb.qualified.lower() if tb is not None else ref.name.lower())
    return frozenset(out)


def _columns(st, names: Iterable[str], db: str) -> FrozenSet[str]:
    cols: Set[str] = set()
    for name in names:
        tb = find_table(st, name, db)
        cols.update(c.lower() for c, _t in (tb.columns if tb is not None else ()))
    return frozenset(cols)


def _cond_texts(node: Any) -> List[str]:
    if isinstance(node, Mapping):
        out = []
        for k, v in node.items():
            if k in _COND_KEYS:
                out.extend(str(x) for x in (v if isinstance(v, (list, tuple)) else [v]))
            elif isinstance(v, (Mapping, list, tuple)):
                out.extend(_cond_texts(v))
        return out
    if isinstance(node, (list, tuple)):
        return [s for x in node for s in _cond_texts(x)]
    return []


def _param_lhs(entry: Mapping[str, Any]) -> Dict[str, str]:
    """各 variant 里 $n → 它比较的左边表达式(归一后)。"""
    out: Dict[str, str] = {}
    for var in entry.get("variants") or []:
        texts = [str(var["text"])] if var.get("text") else _cond_texts(var.get("tree"))
        for text in texts:
            toks = tokens(text)
            for i, t in enumerate(toks):
                if t.kind == "param" and t.text.startswith("$") and i >= 1 and toks[i - 1].text in _CMP:
                    left = _lhs(toks, i - 1)
                    if left:
                        out.setdefault(t.text, left)
    return out


def _binds(entry: Mapping[str, Any], given: Sequence[Tuple[Sig, Optional[str]]]) -> Optional[Dict[str, str]]:
    found = {sig[0]: lit for sig, lit in given if lit is not None}
    out = {}
    for param, left in _param_lhs(entry).items():
        if left not in found:
            return None
        out[param] = found[left]
    return out


def find(st, text: str, db: str) -> Optional[Tuple[int, Dict[str, str]]]:
    """送来的语句认作哪条世界 SQL(按 plans 的 match),连同计划里 $n 的取值;认不出返回 None。"""
    candidates = [(sid, e) for sid, e in entries(st.model.doc).items() if isinstance(e.get("match"), Mapping)]
    if not candidates:
        return None
    tables = read_tables(st, text, db)
    for sid, entry in candidates:
        want = frozenset(str(n).lower() for n in entry["match"].get("tables") or [])
        sql = st.sql_by_id(sid)
        if sql is None or not want or _resolved(st, want, db) != tables:
            continue
        cols = _columns(st, tables, db)
        given = comparisons(text, cols)
        if {s for s, _l in given} != {s for s, _l in comparisons(sql.text, cols)}:
            continue
        binds = _binds(entry, given)
        if binds is not None:
            return sid, binds
    return None


def _resolved(st, names: FrozenSet[str], db: str) -> FrozenSet[str]:
    out = set()
    for name in names:
        tb = find_table(st, name, db)
        out.add(tb.qualified.lower() if tb is not None else name)
    return frozenset(out)
