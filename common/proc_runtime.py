"""存储过程的运行时线索:此刻有哪些会话在执行这个过程,过程里的语句在语句统计里各花了多少时间。

procinfo / proctune 原来只做源码静态分析,「## Runtime Attribution」只写一句「需运维开启嵌套语句统计才能取到」。
实际上两样东西不用开任何开关就能取:
  - 此刻在执行这个过程的会话:会话快照里顶层语句就是 CALL / SELECT <过程名>(…),按过程名对上即可。
    同一过程同时被拉起多份(调度重复触发、自动重试)时,这是最直接的线索,只看源码看不出来;
  - 过程里各条语句的累计耗时:过程里的语句在语句统计里与 CALL 那一行分开记、各有自己的 SQL_ID,
    按归一化后的语句正文与过程源码对上(源码里的变量在统计里是 $n 占位符,常量是 ?)。
取不到或对不上时照实说原因,不说成「没有」。只读,两条都是现成的白名单脚本。
"""
from __future__ import annotations

import re
from dataclasses import dataclass
from typing import Any, Dict, List, Mapping, Optional, Sequence, Tuple

from . import sysobjects
from .grmp.safe_call import SafeResult, safe_run

SESSIONS_SCRIPT = "emergency.snapshot_capture"
STATEMENTS_SCRIPT = "topsql.top_sql"
SESSION_LIMIT = 300
STATEMENT_LIMIT = 300
STATEMENT_ORDER = "total_elapse_time DESC"
QUERY_PREFIX_CHARS = 80          # topsql.top_sql 的 query 列截到 80 字符
MIN_MATCH_TOKENS = 5             # 少于这么多个词的语句不认,免得短语句误配
MAX_ROWS_SHOWN = 10

_PLACEHOLDERS = frozenset({"$", "?"})
_LITERALS = frozenset({"'", "#"})
_TOKEN = re.compile(
    r"""(?P<str>'(?:[^']|'')*'?)"""
    r"""|(?P<param>\$\d+)"""
    r"""|(?P<num>\d+(?:\.\d+)?)"""
    r"""|(?P<ident>"?[A-Za-z_][\w$]*"?(?:\s*\.\s*"?[A-Za-z_][\w$]*"?)*)"""
    r"""|(?P<op><>|!=|>=|<=|::|:=|\|\||[(),;=<>+\-*/%?])""")
_COMMENTS = re.compile(r"--[^\n]*|/\*.*?\*/", re.S)


@dataclass(frozen=True)
class RunningCall:
    """此刻在执行这个过程的一个会话(取自会话快照)。"""
    pid: str
    sessionid: str
    user: str
    app: str
    state: str
    call_sec: int            # 本次调用已执行秒数(从 CALL 开始算)
    xact_sec: int            # 当前事务已执行秒数(过程里按批提交时会远小于 call_sec)
    wait: str
    blocked_by: str          # 阻塞它的 sessionid,没有为空
    args: str
    client: str = ""         # 客户端地址(本机连接为 local)


@dataclass(frozen=True)
class StmtStat:
    """过程里的一条语句在语句统计里的累计值(自统计重置以来)。"""
    line: int
    sql_id: str
    calls: str
    total_sec: str
    avg_ms: str
    query: str
    cpu_sec: str = ""        # 其中 CPU 时间
    io_sec: str = ""         # 其中数据 IO 时间;总耗时减去这两项多为锁等待等其他等待


@dataclass(frozen=True)
class Runtime:
    calls: Tuple[RunningCall, ...] = ()
    sessions_ok: bool = False
    sessions_reason: str = ""
    call_stats: Tuple[StmtStat, ...] = ()        # CALL 本身那一行
    stmts: Tuple[StmtStat, ...] = ()
    statements_ok: bool = False
    statements_reason: str = ""
    statements_scanned: int = 0
    callees: Tuple[str, ...] = ()                # 过程里调用的其他(用户)函数 / 过程,带限定名
    # 对上统计的语句里又调用了哪几个(源码行 → 函数名):这条语句的耗时含函数里面语句的执行与等待
    stmt_callees: Tuple[Tuple[int, Tuple[str, ...]], ...] = ()


# ---- 词法 -------------------------------------------------------------------

def tokens(text: str) -> List[Tuple[str, int]]:
    """SQL / PL 文本切词,返回 (词, 行号)。去注释;字符串→「'」,数字→「#」,$n→「$」;标识符小写、去引号与点两边空白。"""
    text = _COMMENTS.sub(lambda m: "\n" * m.group(0).count("\n"), text or "")
    out: List[Tuple[str, int]] = []
    for m in _TOKEN.finditer(text):
        line = text.count("\n", 0, m.start()) + 1
        kind = m.lastgroup
        if kind == "str":
            out.append(("'", line))
        elif kind == "param":
            out.append(("$", line))
        elif kind == "num":
            out.append(("#", line))
        elif kind == "ident":
            out.append((re.sub(r'\s+|"', "", m.group(0)).lower(), line))
        else:
            out.append((m.group(0), line))
    return out


def _is_word(tok: str) -> bool:
    return bool(tok) and (tok[0].isalpha() or tok[0] == "_")


def _same_name(a: str, b: str) -> bool:
    """限定名兼容:一边带模式名、一边不带时按最后一段比。"""
    if a == b:
        return True
    if not (_is_word(a) and _is_word(b)) or ("." in a) == ("." in b):
        return False
    return a.rsplit(".", 1)[-1] == b.rsplit(".", 1)[-1]


def _step(stmt: str, body: str) -> bool:
    if stmt in _PLACEHOLDERS:            # 统计里的 $n / ? 对源码里的变量、常量或字段引用
        return _is_word(body) or body in _LITERALS
    return stmt == body or _same_name(stmt, body)


def _skip_select_into(body: Sequence[Tuple[str, int]], k: int) -> int:
    """SELECT … INTO v_a, v_b FROM …:PL 执行时去掉 INTO 子句,统计里没有它。返回跳过后的下标(没有 INTO 时原样返回)。"""
    if k >= len(body) or body[k][0] != "into":
        return k
    j = k + 1
    while j < len(body) and j - k < 40 and body[j][0] != "from":
        j += 1
    return j if j < len(body) and body[j][0] == "from" else k


_STMT_END = frozenset({";", "loop"})       # 源码里一条语句到此为止(FOR … IN SELECT … LOOP 的 LOOP)


def match_line(stmt: Sequence[str], body: Sequence[Tuple[str, int]], complete: bool = False) -> Optional[int]:
    """语句统计里的一条语句(词序列)在过程源码里第一次出现的行号;对不上返回 None。
    complete:统计里的正文没被截断,源码里那条语句也必须在这里结束(不能只是它的前半截)。"""
    if len(stmt) < MIN_MATCH_TOKENS:
        return None
    for i, (tok, line) in enumerate(body):
        if tok != stmt[0]:
            continue
        j, k = 1, i + 1
        while j < len(stmt) and k < len(body):
            if stmt[j] == "from":
                k = _skip_select_into(body, k)
            if not _step(stmt[j], body[k][0]):
                break
            j, k = j + 1, k + 1
        if j == len(stmt) and (not complete or k >= len(body) or body[k][0] in _STMT_END):
            return line
    return None


def _stmt_words(query: str) -> Tuple[List[str], bool]:
    """(词序列, 是否完整)。统计里的正文截到 QUERY_PREFIX_CHARS 字符:截断时最后一个词可能只有半截,去掉。"""
    words = [t for t, _ in tokens(query)]
    complete = len(query or "") < QUERY_PREFIX_CHARS
    if not complete and words:
        words = words[:-1]
    while words and words[-1] == ";":
        words = words[:-1]
    return words, complete


# ---- 此刻在执行这个过程的会话 -------------------------------------------------

def call_pattern(schema: str, package: str, name: str) -> "re.Pattern[str]":
    """顶层语句里调用这个过程的写法:[schema.][package.]name( ,大小写与引号不敏感。包内过程必须带包名。"""
    def part(x: str) -> str:
        return r'"?%s"?' % re.escape(x)
    prefix = r"(?:%s\s*\.\s*)?" % part(schema) if schema else ""
    pkg = r"%s\s*\.\s*" % part(package) if package else ""
    return re.compile(r'(?<![\w$."])%s%s%s\s*\(' % (prefix, pkg, part(name)), re.I)


def _call_args(query: str, open_idx: int) -> str:
    """从左括号起取到配对的右括号(跳过字符串);会话快照里的语句截断了取不全时末尾加「…」。"""
    depth, i, q = 0, open_idx, query
    while i < len(q):
        c = q[i]
        if c == "'":
            j = q.find("'", i + 1)
            while j != -1 and q[j + 1:j + 2] == "'":
                j = q.find("'", j + 2)
            if j == -1:
                break
            i = j
        elif c == "(":
            depth += 1
        elif c == ")":
            depth -= 1
            if depth == 0:
                return re.sub(r"\s+", " ", q[open_idx:i + 1])
        i += 1
    return re.sub(r"\s+", " ", q[open_idx:]) + "…"


def _int(v: Any) -> int:
    try:
        return int(float(str(v)))
    except (TypeError, ValueError):
        return 0


def _running_call(row: Mapping[str, Any], m: "re.Match[str]") -> RunningCall:
    q = str(row.get("query_sample") or "")
    wait = " / ".join(x for x in (str(row.get("wait_status") or ""), str(row.get("wait_event") or "")) if x)
    blocker = str(row.get("block_sessionid") or "")
    return RunningCall(
        pid=str(row.get("pid") or ""), sessionid=str(row.get("sessionid") or ""),
        user=str(row.get("usename") or ""), app=str(row.get("app_name") or ""), state=str(row.get("state") or ""),
        call_sec=_int(row.get("query_sec")), xact_sec=_int(row.get("xact_sec")), wait=wait,
        blocked_by="" if blocker in ("", "0") else blocker, args=_call_args(q, m.end() - 1),
        client=str(row.get("client_ip") or ""))


def args_key(args: str) -> str:
    """比较两份调用的入参是否相同:去掉全部空白(括号、逗号两边的空格不算不同)。"""
    return re.sub(r"\s+", "", args or "")


def running_calls(rows: Sequence[Mapping[str, Any]], pattern: "re.Pattern[str]") -> Tuple[RunningCall, ...]:
    found = []
    for r in rows:
        m = pattern.search(str(r.get("query_sample") or ""))
        if m:
            found.append(_running_call(r, m))
    return tuple(sorted(found, key=lambda c: (-c.call_sec, c.pid)))


# ---- 过程里的语句在语句统计里的累计值 ------------------------------------------

def _stat(row: Mapping[str, Any], line: int) -> StmtStat:
    return StmtStat(line=line, sql_id=str(row.get("unique_sql_id") or ""), calls=str(row.get("calls") or ""),
                    total_sec=str(row.get("total_sec") or ""), avg_ms=str(row.get("avg_ms") or ""),
                    query=str(row.get("query") or ""), cpu_sec=str(row.get("cpu_sec") or ""),
                    io_sec=str(row.get("io_sec") or ""))


def statement_stats(rows: Sequence[Mapping[str, Any]], body: str,
                    pattern: "re.Pattern[str]") -> Tuple[Tuple[StmtStat, ...], Tuple[StmtStat, ...]]:
    """(CALL 本身那几行, 过程里对上的语句)。一条语句对上多处时取第一次出现的行号。"""
    body_tokens = tokens(body)
    calls: List[StmtStat] = []
    stmts: List[StmtStat] = []
    for r in rows:
        q = str(r.get("query") or "")
        if pattern.search(q):
            calls.append(_stat(r, 0))
            continue
        words, complete = _stmt_words(q)
        line = match_line(words, body_tokens, complete)
        if line is not None:
            stmts.append(_stat(r, line))
    return tuple(calls), tuple(stmts)


# 限定名后面跟「(」但不是调用:INSERT INTO s.t (列…)、CREATE TABLE / INDEX … ON s.t (…)、外键 REFERENCES s.t (…)
_NOT_A_CALL_AFTER = frozenset({"into", "table", "on", "references", "index"})
# 集合方法(v_list.extend(1)、v_tab.exists(i))与数据库自带的包(dbms_output.put_line 等)
_COLLECTION_METHODS = frozenset({"extend", "delete", "exists", "count", "first", "last", "next", "prior", "trim", "limit"})
_BUILTIN_PREFIXES = ("dbms_", "utl_", "dbe_", "pg_")


def _is_user_routine(name: str) -> bool:
    parts = name.split(".")
    first, last = parts[0], parts[-1]
    return not (sysobjects.is_system_schema(first) or first.startswith(_BUILTIN_PREFIXES)
                or last in _COLLECTION_METHODS)


def callees(body: str, schema: str, package: str, name: str) -> Tuple[str, ...]:
    """过程里调用的其他函数 / 过程(只认带限定名的,不带的可能是内置函数),按出现顺序去重,不含自己。"""
    toks = [t for t, _ in tokens(body)]
    me = ".".join(p for p in (schema, package, name) if p).lower()
    out: List[str] = []
    for i, tok in enumerate(toks[:-1]):
        if "." not in tok or toks[i + 1] != "(" or (i and toks[i - 1] in _NOT_A_CALL_AFTER):
            continue
        if _is_user_routine(tok) and not (tok == me or me.endswith("." + tok)) and tok not in out:
            out.append(tok)
    return tuple(out[:MAX_ROWS_SHOWN])


def callees_in_statement(body_tokens: Sequence[Tuple[str, int]], line: int, names: Sequence[str],
                         first: str = "") -> Tuple[str, ...]:
    """源码第 line 行起的那条语句(到「;」或 LOOP 为止)里调用了 names 里的哪几个,按出现顺序。
    如 INSERT … VALUES (…, s.f_x(…), …):语句统计里这条 INSERT 的耗时含 s.f_x 里面语句的执行与等待。
    first 是语句的第一个词:同一行前面还有别的语句时从它开始数,没找到就从这一行的第一个词开始。"""
    at_line = [i for i, (_, ln) in enumerate(body_tokens) if ln == line]
    start = next((i for i in at_line if body_tokens[i][0] == first), at_line[0] if at_line else len(body_tokens))
    out: List[str] = []
    for i in range(start, len(body_tokens) - 1):
        tok = body_tokens[i][0]
        if tok in _STMT_END:
            break
        if tok in names and body_tokens[i + 1][0] == "(" and tok not in out:
            out.append(tok)
    return tuple(out)


def _first_word(query: str) -> str:
    toks = tokens(query)
    return toks[0][0] if toks else ""


def collect(runner: Any, schema: str, package: str, name: str, body: str) -> Runtime:
    """两条脚本各自降级:一条取不到不影响另一条。"""
    pattern = call_pattern(schema, package, name)
    ses: SafeResult = safe_run(runner, SESSIONS_SCRIPT, {"limit": SESSION_LIMIT})
    st: SafeResult = safe_run(runner, STATEMENTS_SCRIPT, {"order": STATEMENT_ORDER, "limit": STATEMENT_LIMIT})
    calls = running_calls(ses.rows, pattern) if ses.ok else ()
    call_stats, stmts = statement_stats(st.rows, body, pattern) if st.ok else ((), ())
    names = callees(body, schema, package, name)
    body_tokens = tokens(body) if names and stmts else []
    inner = tuple((s.line, c) for s in stmts
                  for c in (callees_in_statement(body_tokens, s.line, names, _first_word(s.query)),) if c)
    return Runtime(calls=calls, sessions_ok=ses.ok, sessions_reason="" if ses.ok else ses.reason,
                   call_stats=call_stats, stmts=stmts, statements_ok=st.ok,
                   statements_reason="" if st.ok else st.reason, statements_scanned=len(st.rows),
                   callees=names, stmt_callees=inner)
