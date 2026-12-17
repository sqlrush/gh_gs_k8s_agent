"""SQL 切词(白名单取数用):去注释,字符串、美元引号、{{占位}}、数字、标识符、运算符各成一个记号。

与 common/grmp/statement.py 的扫描器同一口径(-- 与 /* */ 是注释,'' 是引号内转义),另外认:
E'…' 里的反斜杠转义、$$…$$ / $tag$…$tag$、带引号的标识符、{{占位}}。没收尾的引号 / 注释记进 unterminated ——
清单里被截断的正文就是这样露馅的。不做语法分析,只给 sqlparse / readonly 一份干净的记号流。
"""
from __future__ import annotations

import dataclasses
import re
from typing import List, Tuple

WORD, QIDENT, STRING, NUMBER, PLACEHOLDER, OP, PUNCT, PARAM = (
    "word", "qident", "string", "number", "placeholder", "op", "punct", "param")

_PLACEHOLDER = re.compile(r"\{\{([A-Za-z_][A-Za-z0-9_]*)\}\}")
_WORD = re.compile(r"[A-Za-z_\u0080-\uffff][A-Za-z0-9_$\u0080-\uffff]*")
_NUMBER = re.compile(r"(?:\d+\.?\d*(?:[eE][+-]?\d+)?|\.\d+(?:[eE][+-]?\d+)?)")
_DOLLAR_TAG = re.compile(r"\$([A-Za-z_][A-Za-z0-9_]*)?\$")
_POS_PARAM = re.compile(r"\$\d+")
_OPS = ("::", "<=", ">=", "<>", "!=", "||", "->>", "->", "~*", "!~*", "!~", "=>", "@>", "<@", "&&")
_PUNCT = "(),;.[]"


@dataclasses.dataclass(frozen=True)
class Token:
    kind: str
    text: str
    start: int
    end: int
    placeholders: Tuple[str, ...] = ()

    @property
    def low(self) -> str:
        return self.text.lower() if self.kind == WORD else self.text

    def is_word(self, *words: str) -> bool:
        return self.kind == WORD and self.text.lower() in words


@dataclasses.dataclass(frozen=True)
class Tokens:
    items: Tuple[Token, ...]
    unterminated: str = ""          # "quote" / "comment" / "";正文没收尾


def _skip_comment(sql: str, i: int) -> Tuple[int, bool]:
    """从注释起点跳到注释后;第二个值:注释是否收尾。/* */ 可嵌套(PG 词法)。"""
    if sql.startswith("--", i):
        end = sql.find("\n", i)
        return (len(sql), True) if end < 0 else (end + 1, True)
    depth, j = 0, i
    while j < len(sql):
        if sql.startswith("/*", j):
            depth, j = depth + 1, j + 2
        elif sql.startswith("*/", j):
            depth, j = depth - 1, j + 2
            if depth == 0:
                return j, True
        else:
            j += 1
    return len(sql), False


def _read_quoted(sql: str, i: int, quote: str, backslash: bool) -> Tuple[int, bool]:
    j = i + 1
    while j < len(sql):
        ch = sql[j]
        if backslash and ch == "\\":
            j += 2
            continue
        if ch == quote:
            if sql[j + 1:j + 2] == quote:
                j += 2
                continue
            return j + 1, True
        j += 1
    return len(sql), False


def _string_token(sql: str, i: int, escaped: bool = False) -> Tuple[Token, bool]:
    """i 指向开引号;escaped:E'…' 写法(前缀 E 已在 i-1),里面反斜杠转义下一个字符。"""
    start = i - 1 if escaped else i
    end, ok = _read_quoted(sql, i, "'", escaped)
    text = sql[start:end]
    return Token(STRING, text, start, end, tuple(_PLACEHOLDER.findall(text))), ok


def _dollar_token(sql: str, i: int):
    m = _DOLLAR_TAG.match(sql, i)
    if not m:
        return None, True
    tag = m.group(0)
    close = sql.find(tag, m.end())
    end, ok = (len(sql), False) if close < 0 else (close + len(tag), True)
    text = sql[i:end]
    return Token(STRING, text, i, end, tuple(_PLACEHOLDER.findall(text))), ok


def _op_token(sql: str, i: int) -> Token:
    for op in _OPS:
        if sql.startswith(op, i):
            return Token(OP, op, i, i + len(op))
    return Token(OP, sql[i], i, i + 1)


def _next(sql: str, i: int):
    """(记号或 None, 新位置, 是否收尾的问题)。"""
    ch = sql[i]
    if ch.isspace():
        return None, i + 1, ""
    if sql.startswith("--", i) or sql.startswith("/*", i):
        end, ok = _skip_comment(sql, i)
        return None, end, "" if ok else "comment"
    if sql.startswith("{{", i):
        m = _PLACEHOLDER.match(sql, i)
        if m:
            return Token(PLACEHOLDER, m.group(0), i, m.end(), (m.group(1),)), m.end(), ""
    if ch == "'" or (ch in "eE" and sql[i + 1:i + 2] == "'" and (i == 0 or not re.match(r"\w", sql[i - 1]))):
        tok, ok = _string_token(sql, i + 1 if ch != "'" else i, escaped=ch != "'")
        return tok, tok.end, "" if ok else "quote"
    if ch == '"':
        end, ok = _read_quoted(sql, i, '"', False)
        return Token(QIDENT, sql[i + 1:end - 1].replace('""', '"') if ok else sql[i + 1:end], i, end), \
            end, "" if ok else "quote"
    if ch == "$":
        m = _POS_PARAM.match(sql, i)
        if m:
            return Token(PARAM, m.group(0), i, m.end()), m.end(), ""
        tok, ok = _dollar_token(sql, i)
        if tok is not None:
            return tok, tok.end, "" if ok else "quote"
    m = _NUMBER.match(sql, i) if (ch.isdigit() or (ch == "." and sql[i + 1:i + 2].isdigit())) else None
    if m:
        return Token(NUMBER, m.group(0), i, m.end()), m.end(), ""
    m = _WORD.match(sql, i)
    if m:
        return Token(WORD, m.group(0), i, m.end()), m.end(), ""
    if ch in _PUNCT:
        return Token(PUNCT, ch, i, i + 1), i + 1, ""
    tok = _op_token(sql, i)
    return tok, tok.end, ""


def tokenize(sql: str) -> Tokens:
    """切词。不改入参;注释直接丢掉。"""
    sql = sql or ""
    out: List[Token] = []
    problem = ""
    i = 0
    while i < len(sql):
        tok, i, issue = _next(sql, i)
        problem = problem or issue
        if tok is not None:
            out.append(tok)
    return Tokens(tuple(out), problem)


def statements(tokens: Tokens) -> List[Tuple[Token, ...]]:
    """按顶层分号拆语句(字符串、注释里的分号不算);只有分号的空片段丢掉。"""
    parts: List[Tuple[Token, ...]] = []
    buf: List[Token] = []
    for tok in tokens.items:
        if tok.kind == PUNCT and tok.text == ";":
            if buf:
                parts.append(tuple(buf))
            buf = []
        else:
            buf.append(tok)
    if buf:
        parts.append(tuple(buf))
    return parts


def depths(items: Tuple[Token, ...]) -> Tuple[int, ...]:
    """每个记号所在的括号深度(左括号本身算外层)。"""
    out, depth = [], 0
    for tok in items:
        if tok.kind == PUNCT and tok.text == ")":
            depth -= 1
        out.append(depth)
        if tok.kind == PUNCT and tok.text == "(":
            depth += 1
    return tuple(out)


def balanced(items: Tuple[Token, ...]) -> bool:
    depth = 0
    for tok in items:
        if tok.kind == PUNCT and tok.text == "(":
            depth += 1
        elif tok.kind == PUNCT and tok.text == ")":
            depth -= 1
            if depth < 0:
                return False
    return depth == 0
