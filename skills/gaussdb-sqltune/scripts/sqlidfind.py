"""按 SQL 文本找 unique_sql_id:按文本调优(--sql-stdin)时用,找到了就能带上现状、趋势和计划变化。

起因:按文本调优时报告只写「没有 sql_id,现状与趋势暂不可得」,模型就此停下,没去查 sql_id,
这条语句平时什么样、什么时候变慢的、计划变没变都没看。

找法(只用已注册的白名单脚本,不新增取数):
  · health.slow_sql 给语句统计(dbe_perf.statement)的清单:平均耗时阈值给负数 = 不按耗时筛掉任何语句,
    正文截到前 180 字、空白压成一个空格;
  · 两边都换成比对键再比(match_key):字符串 / 数字常量、绑定参数($n、:n、?)都归一成 ?,IN 列表不计个数,
    正负号、大小写、空白、注释、末尾分号都不计;
  · 清单正文满 180 字(被截断),或带行注释(换行压成空格后,注释后面的正文分不出来)时只能按前缀比,
    再用 sqlfetch 取全文核对;取不到全文的照用,但写明「未核对」并给出核对命令;
  · 同一个 sql_id 按执行账号分成几行,只算一个。
唯一对上 → 带回 sql_id;没有、多条或取数失败 → 写明原因,给出可以直接执行的取 id 命令。
尽力而为:任何失败都只写进说明,不影响调优主流程。
"""
from __future__ import annotations

if __name__ == "__main__":  # 内部模块,不单独运行:说明该用哪个入口后退出(见 notentry.py)
    import notentry
    raise SystemExit(notentry.refuse(__file__))

import re
import shlex
from dataclasses import asdict, dataclass, replace
from typing import List, Optional, Tuple

import samplevals
from sqlfetch import sql_fetch  # 先导入它:它把 agent 根目录放进 sys.path

import common  # noqa: E402
from common import access  # noqa: E402
from common.grmp.registry import RegistryError  # noqa: E402

LIST_SCRIPT = "health.slow_sql"
ALL_STATEMENTS_MS = -1      # 平均耗时 > -1 ms:不按耗时筛掉任何语句
LIST_LIMIT = 1000           # 清单按平均耗时从高到低最多取这么多条
LISTED_CHARS = 180          # health.slow_sql 把正文截到前 180 字(scripts/registry/health/slow_sql.yaml)
MIN_PREFIX = 20             # 按前缀比时,前缀的比对键至少这么长;再短什么都对得上
MAX_VERIFY = 3              # 按前缀对上的候选最多补取这么多条全文(分析类首诊有截止时间),其余标「未核对」
MAX_SHOWN = 5               # 对上多条时,报告里最多列这么多条
# 取数失败(含老白名单上没有这条脚本)只写进说明;ColumnError / ParamError 是脚本定义缺陷,照常响亮失败
_ERRORS = (access.QueryError, RegistryError, common.DBError, ValueError, KeyError)

NO_ID_NOTE = ("没有 sql_id(按 SQL 文本调优,语句统计里没有唯一对上的),现状与趋势暂不可得;"
              "按下面「取 SQL_ID」的命令找到 id 后用 sql_id 重跑。")
_FOUND = ("本次按 SQL 文本调优,id 是自动找到的:按归一化文本(常量、绑定参数、大小写、空白、注释不计)"
          "在语句统计 dbe_perf.statement 里唯一对上")
_UNCHECKED = ("本次按 SQL 文本调优,id 是按语句统计里正文的前 %d 字唯一对上的,全文未核对(取不到全文);"
              "现状、趋势与计划变化按这个 id 取,不放心就用下面的命令核对全文" % LISTED_CHARS)
_NO_SESSION = "(api 模式每条命令加 `--session <句柄>`。)"

# 字符串常量(含 E'' / N'' / B'' / X'')、注释、带引号的标识符:先整段认出来,里面的数字、引号不会被拆开误认
_LEXEME_RE = re.compile(r"(?P<str>(?:(?<![\w$])[ebnx])?'(?:[^']|'')*')"
                        r"|(?P<cmt>--[^\n]*|/\*.*?\*/)"
                        r"|(?P<ident>\"(?:[^\"]|\"\")*\")", re.I | re.S)
# 绑定参数(#{x} / $n / :n / :name)与数字常量;标识符里的数字(t1、p202412)和 :: 类型转换不算
_PARAM_RE = re.compile(r"#\{[^}]*\}|\$\d+|(?<![:\w]):(?:\d+|[a-z_]\w*)"
                       r"|(?<![\w$.])(?:\d+(?:\.\d*)?|\.\d+)(?:e[-+]?\d+)?(?![\w.])", re.I)
_SIGN_RE = re.compile(r"[-+]\s*\?")
_IN_LIST_RE = re.compile(r"\bin\s*\(\s*\?(?:\s*,\s*\?)*\s*\)")
_PUNCT_SPACE_RE = re.compile(r"\s*([^\w\s$\"?])\s*")
_OPENER_RE = re.compile(r"'|/\*|\"")


@dataclass(frozen=True)
class Candidate:
    sql_id: str
    query: str              # 清单里的正文(可能只有前 180 字)
    calls: str = ""
    avg_ms: str = ""
    user_name: str = ""
    checked: bool = True    # 整条比对过:清单正文完整,或已取全文核对


@dataclass(frozen=True)
class Step:
    why: str
    cmd: str


@dataclass(frozen=True)
class Located:
    sql_id: str = ""        # 唯一对上时的 id;空 = 没找到或有多条
    how: str = ""           # 怎么找到的 / 为什么没找到(一句话)
    candidates: Tuple[Candidate, ...] = ()
    commands: Tuple[Step, ...] = ()


def match_key(text: str) -> str:
    """比对键:两条语句的键相同 = 只差常量、绑定参数、IN 列表个数、正负号、大小写、空白、注释和末尾分号。"""
    text = text or ""
    parts, pos = [], 0
    for m in _LEXEME_RE.finditer(text):
        parts.append(_PARAM_RE.sub("?", text[pos:m.start()]))
        parts.append("?" if m.group("str") else " " if m.group("cmt") else m.group("ident"))
        pos = m.end()
    parts.append(_PARAM_RE.sub("?", text[pos:]))
    s = _IN_LIST_RE.sub("in(?)", _SIGN_RE.sub("?", "".join(parts).lower()))
    s = _PUNCT_SPACE_RE.sub(r"\1", " ".join(s.split()))
    return s.strip().rstrip(";").strip()


def cmd_suffix(conn: str = "", session: str = "") -> str:
    """命令里要带的连接参数:本次用了 -c / --session 就照带。"""
    return ((" -c " + shlex.quote(conn)) if conn else "") + ((" --session " + shlex.quote(session)) if session else "")


def locate(runner, sql_text: str, suffix: str = "") -> Located:
    """按归一化文本在语句统计里找这条 SQL 的 unique_sql_id。取数失败不抛异常,只写进说明。"""
    key = match_key(sql_text)
    try:
        rows = list(runner.run(LIST_SCRIPT, {"threshold_ms": ALL_STATEMENTS_MS, "limit": LIST_LIMIT}) or [])
    except _ERRORS as exc:
        return Located(how="按文本找 SQL_ID 没做成(%s 取数失败:%s)。" % (LIST_SCRIPT, _first_line(exc)),
                       commands=lookup_steps(suffix))
    exact, partial = _compare(key, rows)
    checked = [_check(runner, key, c) for c in partial[:MAX_VERIFY]]
    found = exact + [c for c in checked if c is not None and c.checked]
    if not found:
        found = [c for c in checked if c is not None] + partial[MAX_VERIFY:]
    return _decide(found, len(rows), suffix)


def _compare(key: str, rows: list) -> Tuple[List[Candidate], List[Candidate]]:
    """(整条对上的, 只能按前缀对上的,前缀长的在前);同一个 sql_id 只留第一行。"""
    exact, partial, seen = [], [], set()
    for r in rows:
        sid, listed = str(r.get("unique_sql_id") or "").strip(), str(r.get("query") or "")
        if not sid or sid in seen:
            continue
        if _needs_check(listed):
            pre = _prefix_key(listed)
            if len(pre) >= MIN_PREFIX and key.startswith(pre):
                seen.add(sid)
                partial.append((len(pre), _candidate(r, sid, checked=False)))
        elif match_key(listed) == key:
            seen.add(sid)
            exact.append(_candidate(r, sid))
    return exact, [c for _, c in sorted(partial, key=lambda p: -p[0])]


def _candidate(r: dict, sid: str, checked: bool = True) -> Candidate:
    return Candidate(sql_id=sid, query=str(r.get("query") or ""), calls=str(r.get("calls") or ""),
                     avg_ms=str(r.get("avg_ms") or ""), user_name=str(r.get("user_name") or ""), checked=checked)


def _check(runner, key: str, cand: Candidate) -> Optional[Candidate]:
    """取全文核对按前缀对上的候选:全文对上 → 已核对;全文对不上 → None;取不到全文(或全文也被截断)→ 原样未核对。"""
    try:
        fr = sql_fetch(runner, cand.sql_id)
    except _ERRORS:
        return cand
    text = samplevals.recorded_params(fr.sql)[0]
    full = match_key(text)
    if full == key:
        return replace(cand, checked=True)
    cut_short = fr.truncated or len(full) < len(key)     # 内核留存的正文也有上限(track_activity_query_size)
    pre = _prefix_key(text)
    return cand if cut_short and len(pre) >= MIN_PREFIX and key.startswith(pre) else None


def _decide(found: List[Candidate], scanned: int, suffix: str) -> Located:
    if len(found) == 1 and found[0].checked:
        return Located(sql_id=found[0].sql_id, how=_FOUND + "。", candidates=tuple(found))
    if len(found) == 1:
        c = found[0]
        return Located(sql_id=c.sql_id, how=_UNCHECKED + "。", candidates=(c,),
                       commands=(Step("核对 SQL_ID %s 的全文是不是本条 SQL" % c.sql_id,
                                      _cmd("sqlfetch", suffix, c.sql_id)),))
    if found:
        unchecked = sum(1 for c in found if not c.checked)
        how = ("语句统计里有 %d 个 SQL_ID 的归一化文本与本条相同(同一文本在不同 schema 下各算一条),不自动挑选:"
               "逐个核对全文和 Schema 后按选定的 SQL_ID 调优。" % len(found))
        if unchecked:
            how += ("其中 %d 条只按正文前 %d 字对上、全文未核对(补取全文最多 %d 条)。"
                    % (unchecked, LISTED_CHARS, MAX_VERIFY))
        return Located(how=how, candidates=tuple(found), commands=_pick_steps(found[:MAX_SHOWN], suffix))
    how = ("语句统计 dbe_perf.statement(比对了 %d 条)里没有归一化文本与本条相同的语句。常见原因:贴的文本与应用"
           "实际执行的不完全一样(列、条件、写法改过),或这条语句在统计清零 / 实例重启后还没再执行过。" % scanned)
    if scanned >= LIST_LIMIT:
        how += "清单只取了平均耗时最高的前 %d 条,执行很快的语句可能不在里面。" % LIST_LIMIT
    return Located(how=how, commands=lookup_steps(suffix))


def _cmd(skill: str, suffix: str, tail: str) -> str:
    return "python3 $GSDB_SKILLS_DIR/gaussdb-%s/scripts/%s.py%s %s" % (skill, skill, suffix, tail)


def _finish_steps(suffix: str) -> Tuple[Step, ...]:
    return (Step("对上 SQL_ID 后先看全文是不是同一条(还能看到当时的 Schema)", _cmd("sqlfetch", suffix, "<sql_id>")),
            Step("再按 SQL_ID 调优:报告带现状、趋势和计划变化", _cmd("sqltune", suffix, "<sql_id>")))


def lookup_steps(suffix: str = "") -> Tuple[Step, ...]:
    """找不到时取 id 的命令:先按累计耗时、再按执行次数看语句统计,再看执行历史;对上后核对全文、按 id 调优。"""
    return (
        Step("语句统计里累计耗时最多的语句(按 SQL_ID 汇总各账号,QUERY 列是正文前 80 字):按表名和条件对上本条 SQL",
             _cmd("topsql", suffix, "--by time --limit 50")),
        Step("执行很频繁、单次很快的语句排不进上一条时,按执行次数再看一遍", _cmd("topsql", suffix, "--by calls --limit 50")),
        Step("语句统计里已经没有(统计清零 / 实例重启后)时,看近 7 天执行历史里记下的执行",
             _cmd("slowsql", suffix, "--threshold 0 --limit 50")),
    ) + _finish_steps(suffix)


def _pick_steps(cands: List[Candidate], suffix: str) -> Tuple[Step, ...]:
    picks = tuple(Step("核对 SQL_ID %s 的全文和 Schema" % c.sql_id, _cmd("sqlfetch", suffix, c.sql_id)) for c in cands)
    return picks + _finish_steps(suffix)[1:]


def header_lines(loc: Optional[Located]) -> List[str]:
    """报告头里 SQL_ID 下面的一行:说明 id 是按文本找到的。没找到不写(另有「取 SQL_ID」一节)。"""
    return ["- SQL_ID 来源: " + loc.how] if loc is not None and loc.sql_id else []


def markdown(loc: Optional[Located]) -> str:
    """没找到 / 多条 / 未核对时的一节:原因、候选和可以直接执行的命令。唯一且核对过时不写。"""
    if loc is None or not loc.commands:
        return ""
    lines = ["## %s" % ("核对 SQL_ID" if loc.sql_id else "取 SQL_ID"), "", "> " + loc.how, ""]
    if loc.candidates and not loc.sql_id:
        lines += ["| SQL_ID | 执行账号 | 次数 | 平均 ms | 全文 | 正文(语句统计里的前 %d 字) |" % LISTED_CHARS,
                  "|---|---|---|---|---|---|"]
        lines += ["| `%s` | %s | %s | %s | %s | %s |" % (c.sql_id, c.user_name, c.calls, c.avg_ms,
                                                       "已对上" if c.checked else "未核对", _cell(c.query))
                  for c in loc.candidates[:MAX_SHOWN]]
        lines.append("")
    for i, st in enumerate(loc.commands, 1):
        lines += ["%d. %s:" % (i, st.why), "", "   ```bash", "   " + st.cmd, "   ```", ""]
    if not any("--session" in st.cmd for st in loc.commands):
        lines += [_NO_SESSION, ""]
    return "\n".join(lines) + "\n"


def as_json(loc: Optional[Located]) -> Optional[dict]:
    if loc is None:
        return None
    return {"sql_id": loc.sql_id, "how": loc.how, "candidates": [asdict(c) for c in loc.candidates],
            "commands": [asdict(s) for s in loc.commands]}


def _needs_check(listed: str) -> bool:
    """清单正文只能按前缀比:满 180 字(被截断),或带行注释(注释后面的正文分不出来)。"""
    return len(listed) >= LISTED_CHARS or any(m.group("cmt") and m.group("cmt").startswith("--")
                                              for m in _LEXEME_RE.finditer(listed))


def _prefix_key(listed: str) -> str:
    """只有前一段的正文 → 前缀的比对键:去掉最后一个可能被截断的词,未闭合的字符串 / 注释 / 引号标识符从起点截掉。"""
    s = listed.rstrip()
    s = s[:s.rfind(" ")] if " " in s else ""
    cut = _unclosed_at(s)
    return match_key(s[:cut] if cut >= 0 else s)


def _unclosed_at(text: str) -> int:
    """第一个没闭合的字符串 / 块注释 / 引号标识符的起点;都闭合了返回 -1。"""
    pos = 0
    for m in _LEXEME_RE.finditer(text):
        hit = _OPENER_RE.search(text, pos, m.start())
        if hit:
            return hit.start()
        pos = m.end()
    hit = _OPENER_RE.search(text, pos)
    return hit.start() if hit else -1


def _cell(text: str) -> str:
    return text.replace("|", "\\|").replace("\n", " ")


def _first_line(exc: BaseException) -> str:
    return (str(exc).splitlines() or [type(exc).__name__])[0][:200]
