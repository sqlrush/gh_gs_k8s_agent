"""申请的可选字段 remedy(v1.7.3 rc8):判读确认后由 DBA 经审批人工执行的一条处置语句,写进申请区块的一行。

**为什么要有。** 申请的数据还没取到时结论只能是「待确认」,回答里常常连「确认后怎么处置」都没写;而权限、序列、
触发器、索引这几类缺口,处置通常就是一条语句。把它跟申请写在一起、注明由 DBA 审批后人工执行,
既不把它说成已经确证,也不丢掉处置。没有合适的处置就不填:这一项可选。

**收什么。** 只收四类,各认几种写法(大小写不限,末尾分号可有可无,只能一条):
- 授权:GRANT 权限 ON [对象类型] 对象 TO 角色;GRANT 角色 TO 角色;
- 推进序列:SELECT setval('序列', 值[, true|false]);ALTER SEQUENCE 序列 RESTART [WITH n];setval 的取值可写成
  标量子查询 (SELECT max(列) FROM 模式.表),只收这一种子查询(v1.7.3 rc9),里面不能有别的语句、分号或 DML;
- 启停触发器:ALTER TABLE 表 ENABLE|DISABLE [REPLICA|ALWAYS] TRIGGER 名|ALL|USER;
- 重建或新建索引:REINDEX INDEX|TABLE 名;ALTER INDEX 名 REBUILD;CREATE [UNIQUE] INDEX [CONCURRENTLY] [名] ON 表 (列…)。
DROP、TRUNCATE、DML、REVOKE、结束会话、调参一律拒收,各给一句缘由;其余写法按「不在可收的几类里」拒收。

**对象从哪来。** 语句里的标识符(去掉关键字、权限名、常用函数名、数字、新建索引的名字)逐个要在本次申请的 SQL、参数、
四项说明里,或台账读数(证据条目的摘要、指标、读数、对象)里出现过 —— 不允许凭空写对象。

**多长。** 区块里写成一行 LINE(单独成段),整行不超过 LINE_MAX_BYTES 字节(申请区块原样进写作素材,素材有预算;
v1.7.3 rc9 由 130 放宽到 200,容得下带子查询的 setval)。

拒收由 propose 抛 ProposalRejected(ERROR):不登记、不占申请次数。
"""
from __future__ import annotations

import json
import re
from typing import Any, Iterable, List, Optional, Sequence, Tuple

LINE = "判读确认后的处置（由 DBA 经审批后人工执行）：`%s`"     # 区块里单独成段(前后空行)
LINE_MAX_BYTES = 200
# LINE 只写了执行人和审批(v1.7.7,例如 setval):后面另起一段按语句类别写风险、回退、复验,
# 措辞取 action_defaults.elements(与 complete 补进处置的同一份)。LINE 原文与 LINE_MAX_BYTES 不动;这段不计入 LINE 的字节
ELEMENTS_LEAD = "按这条语句处置时，%s"
ERROR = "处置语句（remedy）不收"
RETRY = "去掉 remedy，或改成可收的一类再交；这次退回不登记申请、不占申请次数"
KINDS_TEXT = ("授权（GRANT）、推进序列（setval / ALTER SEQUENCE … RESTART）、启停触发器（ALTER TABLE … ENABLE|DISABLE TRIGGER）、"
              "重建或新建索引（REINDEX / ALTER INDEX … REBUILD / CREATE INDEX）")

_FORBIDDEN: Tuple[Tuple["re.Pattern[str]", str], ...] = (
    (re.compile(r"^drop\b"), "DROP 会删除对象"),
    (re.compile(r"^truncate\b"), "TRUNCATE 会删掉表里全部数据"),
    (re.compile(r"^(?:insert|update|delete|merge|upsert|copy)\b"), "DML 会改业务数据"),
    (re.compile(r"^revoke\b"), "REVOKE 会收回权限"),
    (re.compile(r"^alter\s+table\b.*\bset\s+logged\b"),      # v1.7.7 P5
     "openGauss 5.0.3 不支持 SET LOGGED，非日志表改成普通持久表要新建普通表、导入数据、换名切换再复验，不是一条语句"),
    (re.compile(r"\b(?:pg_terminate_backend|pg_cancel_backend|pg_terminate_session)\b|\bkill\b"), "结束会话会中断业务"),
    (re.compile(r"^(?:set|reset)\b|^alter\s+system\b|\bset_config\s*\(|\bgs_guc\b|"
                r"^alter\s+(?:database|role|user)\b.*\b(?:set|reset)\b"), "调参要走变更评估"),
)
_KINDS: Tuple[Tuple[str, "re.Pattern[str]"], ...] = (
    ("授权", re.compile(r"^grant\s+\S.*\s+to\s+\S.*$")),
    ("推进序列", re.compile(r"^select\s+(?:pg_catalog\.)?setval\s*\(.+\)(?:\s+from\s+\S.*)?$"
                         r"|^alter\s+sequence\s+(?:if\s+exists\s+)?\S+\s+restart\b.*$")),
    ("启停触发器", re.compile(r"^alter\s+table\s+(?:if\s+exists\s+)?(?:only\s+)?\S+\s+(?:enable|disable)\s+"
                          r"(?:(?:replica|always)\s+)?trigger\s+\S+$")),
    ("重建或新建索引", re.compile(r"^reindex\s+(?:index|table)\s+\S+(?:\s+force)?$|^alter\s+index\s+\S+\s+rebuild$"
                             r"|^create\s+(?:unique\s+)?index\s+.*\bon\s+\S+.*\(.+\).*$")),
)
# 不算对象的词:语句关键字、权限名、对象类型、索引方法、常用函数
_WORDS = frozenset("""
grant to on with option admin all privileges in table tables sequence sequences schema schemas function functions
procedure procedures database large object select insert update delete truncate references trigger execute usage create
connect temporary temp alter comment index public current_user session_user group enable disable replica always user
reindex rebuild force concurrently unique if not exists using btree ubtree hash gin gist psort asc desc nulls first last
restart start increment by setval nextval regclass max min coalesce lower upper greatest least from where and or is null
true false as only include tablespace local global partition
int int2 int4 int8 integer smallint bigint numeric text varchar char boolean date timestamp
""".split())
_TOKEN = re.compile(r"'(?:[^']|'')*'|\"[^\"]+\"(?:\.\"[^\"]+\"|\.[a-z_][\w$]*)*|[a-z_][\w$]*(?:\.(?:\"[^\"]+\"|[a-z_][\w$]*))*")
_NEW_INDEX = re.compile(r"^create\s+(?:unique\s+)?index\s+(?:concurrently\s+)?(?:if\s+not\s+exists\s+)?"
                        r"(\"[^\"]+\"|[a-z_][\w$]*)\s+on\b")
_SETVAL_NAME = re.compile(r"\bsetval\s*\(\s*'((?:[^']|'')*)'")
_PLACEHOLDER = re.compile(r"\{\{|\}\}|<[^<>]*[一-鿿][^<>]*>")
_OUTSIDE_STRINGS = re.compile(r"'(?:[^']|'')*'")
_NAME = r"(?:\"[^\"]+\"|[a-z_][\w$]*)"
_SETVAL_CALL = re.compile(r"^select\s+(?:pg_catalog\.)?setval\s*\(")
# setval 取值唯一收下的子查询:(SELECT max(列) FROM 模式.表)
_SCALAR_MAX = re.compile(r"\(\s*select\s+max\s*\(\s*%s\s*\)\s+from\s+%s\.%s\s*\)" % (_NAME, _NAME, _NAME))
_STATEMENT_WORD = re.compile(r"\b(?:select|with|values|insert|update|delete|merge|upsert|copy|truncate|drop|alter|create|"
                             r"grant|revoke|call|do|execute|perform)\b")
SETVAL_SUBQUERY = "setval 的取值只收数字或 (SELECT max(列) FROM 模式.表) 这一种子查询，子查询里不能有别的语句或条件"


def normalize(text: str) -> str:
    """一行、去掉末尾分号与空白。"""
    return " ".join(str(text or "").split()).rstrip("; ").strip()


def line(statement: str) -> str:
    return LINE % statement


def elements_line(statement: str) -> str:
    """LINE 后面那一段:语句类别的风险、回退、复验;认不出类别时为空串(不另起段)。"""
    from ..evidence import action_defaults
    kind = action_defaults.text_group(statement)
    return ELEMENTS_LEAD % action_defaults.elements(kind) if kind in action_defaults.ROLLBACK else ""


def kind_of(statement: str) -> str:
    low = statement.lower()
    return next((name for name, pat in _KINDS if pat.match(low)), "")


def _shape_problems(statement: str) -> List[str]:
    """写法问题(一条语句、没有注释和占位、不是禁收的那几类、属于可收的四类);有问题就不再查对象。"""
    low = statement.lower()
    bare = _OUTSIDE_STRINGS.sub("''", low)
    if ";" in bare:
        return ["只写一条语句（去掉中间的分号）"]
    if "--" in bare or "/*" in bare or "`" in statement:
        return ["语句里不要带注释或反引号"]
    if _PLACEHOLDER.search(statement):
        return ["写具体对象和取值，不用 {{参数}} 或 <占位>"]
    for pat, why in _FORBIDDEN:
        if pat.search(bare):
            return ["「%s」：%s，不收。处置只收这几类：%s" % (statement, why, KINDS_TEXT)]
    if not kind_of(statement):
        return ["「%s」不在可收的几类里。只收：%s" % (statement, KINDS_TEXT)]
    if _SETVAL_CALL.match(bare) and _STATEMENT_WORD.search(_SCALAR_MAX.sub("0", bare[len("select"):])):
        return ["「%s」：%s" % (statement, SETVAL_SUBQUERY)]
    return []


def _parts(name: str) -> List[str]:
    return [p.strip('"').lower() for p in re.findall(r"\"[^\"]+\"|[^.]+", name) if p.strip('"')]


def objects(statement: str) -> List[str]:
    """语句里要核对出处的对象名(按出现顺序去重):去掉关键字 / 权限名 / 常用函数、数字、字符串常量
    (setval 的序列名除外)和新建索引的名字。"""
    low = statement.lower()
    new = _NEW_INDEX.match(low)
    skip = {new.group(1).strip('"')} if new else set()
    found = [m.group(1).replace("''", "'") for m in _SETVAL_NAME.finditer(low)]
    for tok in _TOKEN.findall(low):
        if tok.startswith("'"):
            continue
        name = tok[len("pg_catalog."):] if tok.startswith("pg_catalog.") else tok
        if name.strip('"') in _WORDS or name.strip('"') in skip:
            continue
        found.append(name)
    return list(dict.fromkeys(found))


def _seen(name: str, corpus: str) -> bool:
    return all(re.search(r"(?<![a-z0-9_$])" + re.escape(p) + r"(?![a-z0-9_$])", corpus) for p in _parts(name))


def ledger_readings(ledger: Any) -> List[str]:
    """台账读数:各证据条目的摘要、指标、读数与对象(只读)。"""
    out: List[str] = []
    for item in getattr(ledger, "items", ()) or ():
        value = getattr(item, "value", None)
        out += [str(getattr(item, "summary", "") or ""), str(getattr(item, "metric", "") or ""),
                value if isinstance(value, str) else json.dumps(value, ensure_ascii=False, default=str),
                " ".join(str(o) for o in getattr(item, "objects", ()) or ())]
    return out


def problems(remedy: str, texts: Sequence[str], readings: Iterable[str] = ()) -> List[str]:
    """remedy 不收的原因(逐条);收就返回空列表。texts:本次申请的 SQL、参数、四项说明;readings:台账读数。"""
    statement = normalize(remedy)
    if not statement:
        return []
    found = _shape_problems(statement)
    if found:
        return found
    size = len(line(statement).encode("utf-8"))
    if size > LINE_MAX_BYTES:
        room = LINE_MAX_BYTES - len(line("").encode("utf-8"))
        return ["处置语句太长：区块里这一行 %d 字节，要在 %d 字节以内（语句本身最多 %d 字节，对象写全名、只写一条）"
                % (size, LINE_MAX_BYTES, room)]
    corpus = "\n".join(str(t or "") for t in list(texts) + list(readings)).lower()
    missing = [n for n in objects(statement) if not _seen(n, corpus)]
    if missing:
        return ["对象 %s 在本次申请的 SQL、参数、四项说明和台账读数里都没出现过：处置只写已经点名或读到的对象"
                % "、".join(missing)]
    return []


def statement_of(remedy: Optional[str]) -> str:
    """登记进申请、写进区块的语句(一行、去掉末尾分号);没填为空串。"""
    return normalize(remedy or "")
