"""只读判定:白名单条目正文与三级申请的 SQL 用同一套规则(名单在 forbidden.yaml)。

结论三级:只读(可执行)、有疑问(例如调用了不认识的自定义函数;默认不执行,可经 GSDB_WL_DOUBTFUL=allow 放行)、
非只读(一律不执行)。判定在去掉注释与字符串字面量之后做,把关键字藏在注释或字符串里绕不过去;
反过来字符串里出现 'delete' 也不会误判。
"""
from __future__ import annotations

import dataclasses
import fnmatch
import functools
import pathlib
from typing import Dict, List, Sequence, Tuple

import yaml

from . import sqlparts as sp
from . import sqltoken as st

READONLY, DOUBTFUL, WRITE = "readonly", "doubtful", "write"
LEVEL_TEXT = {READONLY: "只读", DOUBTFUL: "有疑问", WRITE: "非只读"}
_RANK = {READONLY: 0, DOUBTFUL: 1, WRITE: 2}
FORBIDDEN_FILE = pathlib.Path(__file__).with_name("forbidden.yaml")
_FALSE_WORDS = ("false", "off", "0")


@dataclasses.dataclass(frozen=True)
class Rules:
    starters: Tuple[str, ...]
    keywords: Dict[str, str]
    row_locks: Tuple[str, ...]
    functions: Tuple[Tuple[str, str], ...]
    safe_functions: frozenset
    safe_prefixes: Tuple[str, ...]
    system_schemas: frozenset


@dataclasses.dataclass(frozen=True)
class Verdict:
    level: str
    reasons: Tuple[str, ...] = ()
    explain: bool = False

    @property
    def ok(self) -> bool:
        return self.level == READONLY

    @property
    def text(self) -> str:
        return LEVEL_TEXT[self.level] + ("：" + "；".join(self.reasons) if self.reasons else "")


@functools.lru_cache(maxsize=1)
def rules() -> Rules:
    """读 forbidden.yaml。文件缺失或格式不对直接抛错:没有名单就不能判只读,不能当成「全部放行」。"""
    data = yaml.safe_load(FORBIDDEN_FILE.read_text(encoding="utf-8")) or {}
    if not isinstance(data, dict) or not data.get("keywords") or not data.get("functions"):
        raise ValueError("只读判定名单 %s 格式不对" % FORBIDDEN_FILE)
    return Rules(
        starters=tuple(str(s).lower() for s in data.get("starters") or ()),
        keywords={str(k).lower(): str(v) for k, v in data["keywords"].items()},
        row_locks=tuple(str(s).lower() for s in data.get("row_locks") or ()),
        functions=tuple((str(k).lower(), str(v)) for k, v in data["functions"].items()),
        safe_functions=frozenset(str(s).lower() for s in data.get("safe_functions") or ()),
        safe_prefixes=tuple(str(s).lower() for s in data.get("safe_prefixes") or ()),
        system_schemas=frozenset(str(s).lower() for s in data.get("system_schemas") or ()),
    )


def _explain_options(items: Sequence[st.Token]) -> Tuple[List[str], int]:
    """EXPLAIN 的执行类选项(ANALYZE / PERFORMANCE 打开时)与选项之后的下标。"""
    hits: List[str] = []
    i = 1
    if i < len(items) and items[i].kind == st.PUNCT and items[i].text == "(":
        end = sp.matching(items, i)
        for opt in sp.split_top(items[i + 1:end]):
            words = [t.text.lower() for t in opt if t.kind in (st.WORD, st.NUMBER)]
            if words and words[0] in ("analyze", "analyse", "performance") and \
                    not (len(words) > 1 and words[1] in _FALSE_WORDS):
                hits.append(words[0].upper())
        i = end + 1
    while i < len(items) and items[i].is_word("analyze", "analyse", "verbose", "performance", "costs"):
        if items[i].is_word("analyze", "analyse", "performance"):
            hits.append(items[i].text.upper())
        i += 1
    return hits, i


def _keyword_hits(items: Sequence[st.Token], start: int, r: Rules) -> List[str]:
    out: List[str] = []
    for i in range(start, len(items)):
        tok = items[i]
        if tok.kind != st.WORD:
            continue
        low = tok.text.lower()
        prev = items[i - 1] if i > 0 else None
        nxt = items[i + 1] if i + 1 < len(items) else None
        if prev is not None and (prev.is_word("as") or (prev.kind == st.PUNCT and prev.text == ".")):
            continue
        if nxt is not None and nxt.kind == st.PUNCT and nxt.text == ".":
            continue
        if low == "for" and nxt is not None and nxt.is_word(*r.row_locks):
            out.append("FOR %s 会加行锁" % nxt.text.upper())
        elif low in r.keywords:
            out.append("含 %s（%s）" % (low.upper(), r.keywords[low]))
    return out


def judge_function(name: str, r: Rules) -> Tuple[str, str]:
    """(级别, 原因)。name 为小写、可带 schema 前缀。"""
    parts = name.replace('"', "").split(".")
    short, schema = parts[-1], ".".join(parts[:-1])
    for pattern, why in r.functions:
        if fnmatch.fnmatchcase(short, pattern):
            return WRITE, "调用了有副作用的函数 %s（%s）" % (name, why)
    if schema and schema not in r.system_schemas:
        return DOUBTFUL, "调用了自定义函数 %s" % name
    if short in r.safe_functions or any(short.startswith(p) for p in r.safe_prefixes) or schema:
        return READONLY, ""
    return DOUBTFUL, "调用了不认识的函数 %s" % name


def judge(sql: str) -> Verdict:
    """判一条 SQL(或一段正文)是否只读。不改入参。"""
    r = rules()
    toks = st.tokenize(sql or "")
    stmts = st.statements(toks)
    if not stmts:
        return Verdict(WRITE, ("没有可执行的语句",))
    if len(stmts) > 1:
        return Verdict(WRITE, ("含多条语句（%d 条），只允许单条语句" % len(stmts),))
    items = stmts[0]
    head = items[0].text.lower() if items[0].kind == st.WORD else items[0].text
    if head not in r.starters:
        return Verdict(WRITE, ("以 %s 开头，不是查询语句" % head.upper(),))
    found: List[Tuple[str, str]] = []
    start = 1
    explain = head == "explain"
    if explain:
        hits, start = _explain_options(items)
        found += [(WRITE, "EXPLAIN %s 会真执行语句" % h) for h in hits]
    found += [(WRITE, why) for why in _keyword_hits(items, start, r)]
    found += [judge_function(f, r) for f in sp.functions(items)]
    if toks.unterminated:
        found.append((DOUBTFUL, "正文没有收尾（%s未闭合）" % ("引号" if toks.unterminated == "quote" else "注释")))
    reasons = tuple(dict.fromkeys(why for level, why in found if level != READONLY))
    level = max((lv for lv, _ in found), key=lambda lv: _RANK[lv], default=READONLY)
    return Verdict(level, reasons, explain)
