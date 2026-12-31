"""gaussdb-whitelist run 的 --format json → 台账条目(v1.7.1,二级取数:白名单通用取数)。

run 的输出(common/wl,IMPL-SPEC 3.1):entry{id, name, origin}、params、exec_db、raw_rows、truncated、local_sql、
columns、rows(行列表或对象列表,最多 50 行)、row_count、saved_to、fetched_at,另有 notes(截断、落盘、切库的说明)。

记法:
- 一条概况:条目编号与名称、来源(本行条目 / 我方登记 / 宽口径条目)、参数、原始行数、是否截断、本地再加工的 SQL、
  加工后行数、取数时刻。数字照抄,不换算。概况里**不写条目的 SQL 正文**(内置 SQL 不进台账、不进回答)。
- 逐行:每行的对象取标识列(名称、库名、pid、sql_id 这类)与文字列,指标取数值列,一列一条;前 DEFAULT_ROWS 行直接记,
  其后到 DETAIL_ROW_LIMIT 行是逐行明细(--dims)。客户端地址这类列不进台账(安全红线,与 base.py 同一口径)。
- 与技能实测同等(v1.7.1 w3 起):中间件把数值都按字符串返回,整数 / 小数形态的取值记成数字(写法不变,只是类型),
  证据门的量级核对才认得出「412 次」这类读数;摘要用短标签「条目 #编号」,对象列与数值列排在前面、每格截短,
  record 回显截在 160 字以内时账号、对象、次数这些关键列也在里面(整行原文在台账里)。
- SQL 文本类的格(v1.7.2 rc7):列名含 query / sql / statement / 语句、或取值以 SELECT / UPDATE / INSERT / DELETE / WITH
  开头的,每格放宽到 SQL_CELL_MAX(160)字,其余仍 40 字,整行仍受 ROW_MAX 限制;语句写在读数后面
  (「标识 的 列 = 值，语句列=…」),回显截在 160 字时读数不被语句挤掉。
- 来源一律「gaussdb-whitelist run」(record 加前缀后是 record:gaussdb-whitelist run)。时刻:带 begin_time / end_time
  参数时按时段,否则按取数时刻。
"""
from __future__ import annotations

import re
from typing import Any, Dict, List, Mapping, Sequence, Tuple

from .. import boolflag
from . import index_order, row_context
from .base import (DETAIL_ROW_LIMIT, INSTANCE, SENSITIVE_COLUMNS, RecordError, Scope, as_detail, is_blank, item,
                   looks_like_address, now_scope, truncate, window_scope)

SKILL = "gaussdb-whitelist"
SOURCE = "gaussdb-whitelist run"
OVERVIEW = "取数概况"
ROW_METRIC = "行"               # 一行没有数值列时整行记一条,指标名是它(degraded 收口时按「列 为 值」读)
DEFAULT_ROWS = 5
MAX_METRICS = 6                  # 每行最多记几列数值(单次记录上限 40 条)
STMT_HISTORY_MAX_METRICS = 8     # statement_history 宽表放宽到 8 列,保住耗时与块读写核心指标
WIDE_ROW_MAX = 360               # statement_history / gs_asp 宽诊断表整行截断放宽,保住微秒时刻与核心列
ORIGIN_LABELS = {"site": "本行白名单条目", "ours": "我方登记条目", "adhoc": "宽口径条目"}
_NUM = re.compile(r"^-?\d+(?:\.\d+)?(?:[eE][-+]?\d+)?$")
_ID_COLUMN = re.compile(
    r"(?:^|_)(?:pid|p?session_?id|transaction_id|thread_id|sampleid|databaseid|lwtid|tid|"
    r"sql_?id|query_?id|unique_sql_id|oid|relid|datid|usesysid|xid|slot_name|datname|"
    r"relname|indexrelname|schemaname|usename|rolname|name)$",
    re.I,
)
_TS_VALUE = re.compile(r"^\d{4}-\d{2}-\d{2}[ T]\d{2}:\d{2}")
_STMT_HISTORY_REQUIRED = frozenset({"db_time", "cpu_time", "lock_wait_time"})
_STMT_HISTORY_METRICS = (
    "db_time", "cpu_time", "data_io_time", "lock_wait_time", "lwlock_wait_time",
    "n_blocks_fetched", "n_blocks_hit", "n_returned_rows", "execution_time",
    "parse_time", "plan_time",
)
_STMT_HISTORY_FRONT = (
    "db_name", "unique_query_id", "session_id", "start_time", "finish_time",
    "is_slow_sql", "origin_node",
)
_GS_ASP_REQUIRED = frozenset({"sample_time", "sessionid", "event", "block_sessionid"})
_GS_ASP_FRONT = (
    "sessionid", "unique_query_id", "event", "block_sessionid", "lockmode",
    "wait_status", "state", "sample_time", "query_start_time", "databaseid",
    "application_name",
)
_GS_ASP_META_NUMS = frozenset({"tlevel", "smpid", "userid", "user_id", "cn_id", "client_port"})


def _payload(payload: Any) -> Mapping[str, Any]:
    if not isinstance(payload, Mapping) or not isinstance(payload.get("entry"), Mapping):
        raise RecordError("%s run 的输出不是 --format json 的形状(缺 entry)" % SKILL)
    return payload


def _entry_label(entry: Mapping[str, Any]) -> Tuple[str, str]:
    eid, name = str(entry.get("id") or "").strip(), str(entry.get("name") or "").strip()
    if not eid:
        raise RecordError("%s run 的输出缺条目编号" % SKILL)
    return eid, "白名单条目 #%s%s" % (eid, " %s" % name if name else "")


def _scope(payload: Mapping[str, Any]) -> Scope:
    params = payload.get("params") if isinstance(payload.get("params"), Mapping) else {}
    begin, end = params.get("begin_time"), params.get("end_time")
    if not is_blank(begin) and not is_blank(end):
        return window_scope(str(begin), str(end), "时段")
    return now_scope(str(payload.get("fetched_at") or "").strip())


def _rows(payload: Mapping[str, Any]) -> Tuple[List[str], List[Dict[str, Any]]]:
    cols = [str(c) for c in payload.get("columns") or []]
    out: List[Dict[str, Any]] = []
    for row in payload.get("rows") or []:
        if isinstance(row, Mapping):
            out.append({str(k): v for k, v in row.items()})
        elif isinstance(row, (list, tuple)):
            out.append(dict(zip(cols, row)))
    if not cols and out:
        cols = list(out[0])
    return cols, out


_INT = re.compile(r"^-?(?:0|[1-9]\d*)$")
_DEC = re.compile(r"^-?(?:0|[1-9]\d*)\.\d+$")
CELL_MAX = 40                    # 摘要里每一格的截断长度
SQL_CELL_MAX = 160               # SQL 文本类的格放宽到这么长:语句里起区分作用的列(SET 的第二列、WHERE 条件)常在 40 字之后
ROW_MAX = 240                    # 摘要里「整行」的截断长度
_SQL_COLUMN = re.compile(r"query|sql|statement|语句", re.I)
_SQL_VALUE = re.compile(r"^\s*\(?\s*(?:select|update|insert|delete|with)\b", re.I)


def _typed(value: Any) -> Any:
    """字符串形态的整数 / 小数 → 数字(写法不变:'412' → 412,'0.5' → 0.5;'007'、'1.50' 这类改了写法的不动)。"""
    if not isinstance(value, str):
        return value
    text = value.strip()
    if _INT.match(text):
        return int(text)
    if _DEC.match(text) and repr(float(text)) == text:
        return float(text)
    return value


def _is_number(value: Any) -> bool:
    if isinstance(value, bool):
        return False
    return isinstance(value, (int, float)) or bool(_NUM.match(str(value).strip()))


def _hidden(col: str, value: Any) -> bool:
    return col.lower() in SENSITIVE_COLUMNS or looks_like_address(value)


def _sql_text(col: str, value: Any) -> bool:
    """SQL 文本类的格:列名含 query / sql / statement / 语句,或取值以 SELECT / UPDATE / INSERT / DELETE / WITH 开头。
    数值(unique_sql_id、query_id 这类编号)与时刻(query_start)不算。"""
    if is_blank(value) or _is_number(value) or _TS_VALUE.match(str(value)):
        return False
    return bool(_SQL_COLUMN.search(col) or _SQL_VALUE.match(str(value)))


def _cell(col: str, value: Any) -> str:
    return truncate(value, SQL_CELL_MAX if _sql_text(col, value) else CELL_MAX)


def _is_flag(value: Any) -> bool:
    """布尔取值(t / f / true / false):是读数,不是对象名(v1.7.3,曾把布尔列的取值 t 记成对象)。"""
    return boolflag.is_flag(value)


def _split(cols: Sequence[str], row: Mapping[str, Any]) -> Tuple[List[str], List[str]]:
    """(对象列, 数值列)。标识列(名称、pid、sql_id……)与非数值、非布尔的文字列做对象;时刻列、布尔列只进摘要。"""
    keys, nums = [], []
    for col in cols:
        value = row.get(col)
        if is_blank(value) or _hidden(col, value):
            continue
        if _ID_COLUMN.search(col) or not (_is_number(value) or _TS_VALUE.match(str(value)) or _is_flag(value)):
            keys.append(col)
        elif _is_number(value):
            nums.append(col)
    return keys, nums


def _object_parts(row: Mapping[str, Any], keys: Sequence[str]) -> Tuple[List[str], List[str]]:
    """对象取前 3 个对象列,分成标识部分与 SQL 文本部分(各为「列=值」;SQL 文本每格放宽到 SQL_CELL_MAX)。"""
    picked = list(keys[:3])
    head = ["%s=%s" % (k, truncate(row[k], CELL_MAX)) for k in picked if not _sql_text(k, row[k])]
    sql = ["%s=%s" % (k, truncate(row[k], SQL_CELL_MAX)) for k in picked if _sql_text(k, row[k])]
    return head, sql


def _object(row: Mapping[str, Any], keys: Sequence[str]) -> str:
    head, sql = _object_parts(row, keys)
    return "，".join(head + sql) or INSTANCE


def _qualified(row: Mapping[str, Any], keys: Sequence[str]) -> List[str]:
    """行里有模式列时,同一行的对象名列补成「模式.对象」(最多 MAX_QUALIFIED 个,v1.7.3)。

    行对象原先只有「列=值」串(「nspname=s，table_name=t，index_name=i」),判断里写「s.t」「s.i」时证据门在所引读数里
    认不出这个对象,整份判断被当成对象没依据退回;收口时连同读数一起丢掉。只拼列名像对象名的列(表、索引、序列……,
    与调用参数同一口径 _OBJECT_PARAM);库名、应用名、账号、状态这类列不拼。
    v1.7.3 rc7:带前缀的模式列与同前缀的对象列成对拼(child_schema + child_table、parent_* / ref_* / referenced_*);
    同前缀没有模式列的对象列照旧用不带前缀的模式列。"""
    schemas = _row_schemas(row, keys)
    if not schemas:
        return []
    found = []
    for k in keys:
        if not _name_column(k):
            continue
        m = _PAIR_PREFIX.match(k)
        prefix = m.group(1).lower() if m else ""
        schema, name = schemas.get(prefix) or schemas.get("", ""), str(row[k]).strip()
        if schema and _PLAIN_IDENT.match(name):
            found.append("%s.%s" % (schema, name))
    return list(dict.fromkeys(found))[:MAX_QUALIFIED]


def _name_column(col: str) -> bool:
    """名称类的对象列(表、索引、序列……,与调用参数同一口径 _OBJECT_PARAM;成对前缀去掉后再认);模式列、库名、
    应用名、账号这类不算。"""
    m = _PAIR_PREFIX.match(col)
    base = m.group(2) if m else col
    return bool(_OBJECT_PARAM.match(base)) and not (_SCHEMA_COLUMN.match(base) or _NOT_OBJECT_PARAM.match(base)
                                                    or _SCHEMA_COLUMN.match(col))


def _name_rank(col: str, typed: bool = False) -> int:
    """typed:行里有对象类型列(obj_type / object_type / *_kind)时,泛指的对象名列(object_name 这类)排最前 ——
    它就是这一行说的对象,表名列只是它所在的表(v1.7.3 rc9,曾把外键行记成子表、回答漏了约束名)。"""
    m = _PAIR_PREFIX.match(col)
    base = m.group(2) if m else col
    if typed and _GENERIC_NAME.search(base):
        return -1
    return next((i for i, p in enumerate(_NAME_RANKS) if p.search(base)), len(_NAME_RANKS))


def _bare_name(row: Mapping[str, Any], keys: Sequence[str]) -> List[str]:
    """行里没有模式列时,取一个名称类的列的值作对象,放在「列=值」串后面(v1.7.3 rc9)。

    曾经:白名单行只有索引名、索引类型、索引定义这类文字列时,对象只有「列=值」一整串,证据门拿根因对象比对时
    认不出。名称列按 _NAME_RANKS 的先后取一个(同一档按列的先后),其余名称列照旧只写在读数文字里;一个名称列
    都没有、或取值不是标识符时为空(维持原样)。有模式列的行由 _qualified 补「模式.对象」,这里不管。"""
    if _row_schemas(row, keys):
        return []
    names = [k for k in keys if _name_column(k) and _IDENT.match(str(row[k]).strip()) and not _is_flag(row[k])]
    if not names:
        return []
    typed = any(_TYPE_COLUMN.match(k) for k in keys)
    best = min(names, key=lambda k: (_name_rank(k, typed), list(keys).index(k)))
    return [str(row[best]).strip()]


def _index_def_objects(row: Mapping[str, Any], keys: Sequence[str]) -> List[str]:
    """索引定义列里的「模式.表」「模式.索引」(v1.7.3 rc9),先表后索引(收口取最后一个名字作主语,索引更具体)。

    曾经:行里只有索引名、索引类型、索引定义这类文字列(没有模式列)时,根因写「模式.索引」,证据门在所引读数里
    认不出;定义里本来就带着模式和表。只认「CREATE [UNIQUE] INDEX 名 ON [ONLY] 模式.表 …」这一种形态(列名含 def);
    没有索引名、表没写模式、定义在表名处被截断时不加。"""
    found: List[str] = []
    for k in keys:
        m = _INDEX_DEF.match(str(row[k])) if _DEF_COLUMN.search(k) else None
        if m:
            index_schema, index, schema, table = (_unquote(p) if p else "" for p in m.groups())
            found += ["%s.%s" % (schema, table), "%s.%s" % (index_schema or schema, index)]
    return list(dict.fromkeys(found))


def _unquote(part: str) -> str:
    """带引号的标识符:里面是普通标识符时去掉引号(「"Order"」→ Order),否则原样保留(含空格、点这类)。"""
    if not part.startswith('"'):
        return part
    inner = part[1:-1].replace('""', '"')
    return inner if _PLAIN_IDENT.match(inner) else part


def _row_schemas(row: Mapping[str, Any], keys: Sequence[str]) -> Dict[str, str]:
    """行里的模式列:{前缀(不带前缀为空串): 模式名};取值不是普通标识符的不算。同一前缀取第一个。"""
    out: Dict[str, str] = {}
    for k in keys:
        m = _PAIR_PREFIX.match(k)
        prefix = "" if _SCHEMA_COLUMN.match(k) else (m.group(1).lower() if m and _SCHEMA_COLUMN.match(m.group(2)) else None)
        value = str(row[k]).strip()
        if prefix is not None and prefix not in out and _PLAIN_IDENT.match(value):
            out[prefix] = value
    return out


def _wide_kind(cols: Sequence[str]) -> str:
    cols_lower = {c.lower() for c in cols}
    if _STMT_HISTORY_REQUIRED <= cols_lower:
        return "statement_history"
    if _GS_ASP_REQUIRED <= cols_lower:
        return "gs_asp"
    return ""


def _prioritize(names: Sequence[str], preferred: Sequence[str]) -> List[str]:
    rank = {name.lower(): idx for idx, name in enumerate(preferred)}
    return [c for _, c in sorted(enumerate(names), key=lambda pair: (rank.get(pair[1].lower(), len(preferred)), pair[0]))]


def _front_columns(cols: Sequence[str], preferred: Sequence[str]) -> List[str]:
    wanted = {name.lower() for name in preferred}
    return [c for c in _prioritize(cols, preferred) if c.lower() in wanted]


def _wide_sql_objects(cols: Sequence[str], row: Mapping[str, Any]) -> List[str]:
    out: List[str] = []
    for col in cols:
        if col.lower() in ("unique_query_id", "unique_sql_id") and not is_blank(row.get(col)):
            val = str(row[col]).strip()
            if val and val != "0" and val not in out:
                out.append(val)
    return out


def _row_text(cols: Sequence[str], row: Mapping[str, Any], first: Sequence[str] = (), *,
              row_max: int = ROW_MAX) -> str:
    """整行:对象列、数值列在前,其余在后;每格截短(SQL 文本类的格放宽),整行再截短。
    布尔格就地带译文(v1.7.3 rc9):「列=f（否）」「列=t（是）」,原值保留(boolflag)。"""
    order = list(dict.fromkeys([*first, *cols]))
    # 索引定义可能占满 record 的 160 字回显。先列对象和实际返回的状态，保留定义供核对。
    if any(c.lower() in ("index_usable", "indisusable", "indisvalid") for c in order):
        order.sort(key=lambda c: c.lower() in ("index_def", "indexdef", "definition"))
    return truncate("，".join("%s=%s" % (c, _flag_or_cell(c, row.get(c))) for c in order
                             if not is_blank(row.get(c)) and not _hidden(c, row.get(c))), row_max)


def _flag_or_cell(col: str, value: Any) -> str:
    return boolflag.glossed(value) if _is_flag(value) else _cell(col, value)


def _reading(head: Sequence[str], sql: Sequence[str], col: str, raw: Any) -> str:
    """「标识 的 列 = 值」在前,SQL 文本跟在读数后面:record 回显截在 160 字以内时读数还在(语句全文在台账里)。"""
    lead = "%s 的 %s = %s" % ("，".join(head), col, raw) if head else (
        "%s = %s" % (col, raw) if sql else "%s 的 %s = %s" % (INSTANCE, col, raw))
    if (col.lower() == "bytes" or col.lower().endswith("_bytes")) and type(_typed(raw)) in (int, float):
        lead += " 字节"
    return lead + ("，%s" % "，".join(sql) if sql else "")


_SYSTEM_SOURCE = re.compile(r"^(?:(?:pg_catalog|information_schema|dbe_perf|dbe_pldeveloper|snapshot|sys)\.|pg_|gs_|"
                            r"dbe_|plan_table|dual$)", re.I)
# 名称类的列 / 参数才算对象(v1.7.3 rc8 收紧):对象词本身(table、seq、idx、child_table……),或含对象词、以 name 结尾
# (table_name、relname、indexrelname、seqname、proname……)。index_kind、relkind、index_def、obj_type、*_usable 这类
# 属性列不算 —— 曾把 index_kind=I 拼成对象「模式.I」,收口文字点错了对象。
_OBJECT_WORDS = r"seq|sequence|table|tab|tbl|rel|relation|index|idx|view|obj|object|func|function|proc|procedure|slot|job"
_OBJECT_PARAM = re.compile(r"^(?:\w+_)?(?:%s)$|^\w*(?:seq|table|tab|rel|index|idx|view|obj|func|pro|slot|job)\w*name$"
                           % _OBJECT_WORDS, re.I)
_NOT_OBJECT_PARAM = re.compile(r"^(?:db_?name|datname|database|app(?:lication)?_?name|user_?name|usename|rolname)$", re.I)
_SCHEMA_PARAM = re.compile(r"^(?:schema|schemaname|schema_name|nspname|owner)$", re.I)
_IDENT = re.compile(r"^[A-Za-z_][\w$]*(?:\.[A-Za-z_][\w$]*)?$")
_PLAIN_IDENT = re.compile(r"^[A-Za-z_][\w$]*$")
_SCHEMA_COLUMN = re.compile(r"^(?:nspname|schemaname|schema_?name|table_schema|schema)$", re.I)
MAX_QUALIFIED = 3
# 成对出现的「前缀_模式列」与「前缀_对象列」(外键两端、依赖两端这类),v1.7.3 rc7
_PAIR_PREFIX = re.compile(r"^(child|parent|ref|referenced|referencing)_(.+)$", re.I)
# 没有模式列的行取哪一个名称列作对象(v1.7.3 rc9,_bare_name):越具体越前 —— 索引 → 序列 → 函数 / 过程 → 视图 →
# 表 → 泛指的对象 → 复制槽 → 作业;同一档按列的先后
_NAME_RANKS = tuple(re.compile(p, re.I) for p in (r"index|idx", r"seq", r"func|proc|^pro", r"view",
                                                   r"table|tab|tbl|rel", r"obj", r"slot", r"job"))
# 对象类型列与泛指的对象名列(v1.7.3 rc9,_name_rank):有类型列时 object_name 这类排最前
_TYPE_COLUMN = re.compile(r"^(?:obj|object)_?type$|^(?:\w+_)?kind$", re.I)
_GENERIC_NAME = re.compile(r"obj", re.I)
# 索引定义列(v1.7.3 rc9,_index_def_objects):标识符只认 ASCII 写法或带引号的写法,截断符「…」、中文都不算标识符的一部分;
# 表名后面要跟空白或括号(定义在表名处被截断时不认)
_DEF_COLUMN = re.compile(r"def", re.I)
_DEF_PART = r'(?:"(?:[^"]|"")+"|[A-Za-z_][A-Za-z0-9_$]*)'
_INDEX_DEF = re.compile(r"^\s*CREATE\s+(?:UNIQUE\s+)?INDEX\s+(?:(%s)\.)?(%s)\s+ON\s+(?:ONLY\s+)?(%s)\.(%s)(?=[\s(])"
                        % (_DEF_PART, _DEF_PART, _DEF_PART, _DEF_PART), re.I)


def _param_objects(params: Mapping[str, Any]) -> List[str]:
    """调用参数里的业务对象:取值写成「模式.对象」的,或参数名像对象名(序列、表、索引……)、取值是标识符的;
    有模式参数时补成「模式.对象」。库名路由、limit、时刻、数值、布尔这类不算,系统对象不算。"""
    schema = next((str(v).strip() for k, v in params.items() if _SCHEMA_PARAM.match(str(k)) and not is_blank(v)
                   and _IDENT.match(str(v).strip()) and "." not in str(v)), "")
    found = []
    for key, value in params.items():
        text = str(value).strip() if not is_blank(value) else ""
        if not text or not _IDENT.match(text) or _is_flag(text) or _SYSTEM_SOURCE.match(text):
            continue
        if _NOT_OBJECT_PARAM.match(str(key)):
            continue
        if "." in text:
            found.append(text)
        elif (_OBJECT_PARAM.match(str(key)) and not _SCHEMA_PARAM.match(str(key))
              and not _NOT_OBJECT_PARAM.match(str(key))):
            found.append("%s.%s" % (schema, text) if schema else text)
    return found


def query_targets(payload: Mapping[str, Any]) -> List[str]:
    """条目查询的对象(v1.7.3),行里没有名称列时拿它们作对象,不拿布尔列、数值列充当。先后:
    调用参数里的业务对象(序列名这类参数) → run 输出 entry.sources 里的业务表 / 序列 / 视图 → entry.sources 里的
    系统视图(只作兜底);都没有为空(记「实例」)。证据门拿根因对象比对时认的是业务对象。"""
    entry = payload.get("entry") if isinstance(payload.get("entry"), Mapping) else {}
    params = payload.get("params") if isinstance(payload.get("params"), Mapping) else {}
    sources = [str(s).strip() for s in entry.get("sources") or () if not is_blank(s)]
    business = [s for s in sources if not _SYSTEM_SOURCE.match(s)]
    system = [s for s in sources if _SYSTEM_SOURCE.match(s)]
    for group in (_param_objects(params), business, system):
        if group:
            return list(dict.fromkeys(group))[:3]
    return []


def _row_items(cols, row, label: str, category: str, scope: Scope, targets: Sequence[str] = (),
               named: Sequence[str] = ()) -> List[Dict[str, Any]]:
    """named:调用参数里点名的业务对象(_param_objects),也挂到每一行的对象上(v1.7.3 rc7:根因写的是参数里的父表、
    行里只有子表列时,证据门在所引读数里认得出它)。"""
    wide = _wide_kind(cols)
    keys, nums = _split(cols, row)
    front_cols: List[str] = []
    max_metrics = MAX_METRICS
    row_max = ROW_MAX
    extra_objs: List[str] = []
    if wide == "statement_history":
        keys = _prioritize(keys, _STMT_HISTORY_FRONT)
        nums = _prioritize(nums, _STMT_HISTORY_METRICS)
        front_cols = _front_columns(cols, _STMT_HISTORY_FRONT)
        max_metrics = STMT_HISTORY_MAX_METRICS
        row_max = WIDE_ROW_MAX
        extra_objs = _wide_sql_objects(cols, row)
    elif wide == "gs_asp":
        keys = _prioritize(keys, _GS_ASP_FRONT)
        nums = [c for c in nums if c.lower() not in _GS_ASP_META_NUMS]
        front_cols = _front_columns(cols, _GS_ASP_FRONT)
        row_max = WIDE_ROW_MAX
        extra_objs = _wide_sql_objects(cols, row)
    objects = list(dict.fromkeys([_object(row, keys), *extra_objs, *_qualified(row, keys), *_bare_name(row, keys),
                                  *_index_def_objects(row, keys), *named])) if keys or not targets else list(targets)
    if not nums:
        text = _row_text(cols, row, (*front_cols, *keys) if front_cols else keys, row_max=row_max)
        lead = "" if keys or not targets else "%s：" % "、".join(targets)
        summary = "%s，%s：%s%s" % (scope.label, label, lead, text)
        return [item(SOURCE, category, ROW_METRIC, text, objects, scope, summary)]
    head, sql = _object_parts(row, keys)
    if not head and not sql and targets:
        head = ["、".join(targets)]
    shown = {k for k in keys[:3] if _sql_text(k, row[k])}        # 已在读数后面写出的语句,整行里不再重复
    first_cols = (*front_cols, *nums[:max_metrics]) if front_cols else nums
    rest = _row_text([c for c in cols if c not in shown], row, first_cols, row_max=row_max)
    out = []
    for col in nums[:max_metrics]:
        value = _typed(row[col])
        summary = "%s，%s：%s（整行：%s）" % (scope.label, label, _reading(head, sql, col, row[col]), rest)
        group = row_context.aggregate_line(row, col, value)
        if group:
            summary = f"{scope.label}，{label}：{group}"
            objects = [*head, group.split("，")[0]]
        out.append(item(SOURCE, category, col, value, objects, scope, summary))
    return out


def _overview(payload: Mapping[str, Any], category: str, scope: Scope) -> Dict[str, Any]:
    entry = payload["entry"]
    origin = ORIGIN_LABELS.get(str(entry.get("origin") or ""), "白名单条目")
    params = payload.get("params") if isinstance(payload.get("params"), Mapping) else {}
    shown = "，".join("%s=%s" % (k, truncate(v, 40)) for k, v in params.items()) or "无"
    local = str(payload.get("local_sql") or "").strip()
    bits = ["来源 %s" % origin, "参数 %s" % shown, "原始 %s 行" % payload.get("raw_rows", "未给出")]
    if payload.get("truncated"):
        bits.append("已截断，只基于前面的行")
    if local:
        bits.append("本地再加工 %s" % truncate(local, 200))
    bits.append("结果 %s 行" % payload.get("row_count", "未给出"))
    if not is_blank(payload.get("exec_db")):
        bits.append("执行库 %s" % payload["exec_db"])
    notes = [truncate(n, 80) for n in payload.get("notes") or () if not is_blank(n)]
    if notes:
        bits.append("说明：%s" % "；".join(notes[:3]))
    summary = "%s，%s：%s" % (scope.label, category, "；".join(bits))
    return item(SOURCE, category, OVERVIEW, payload.get("row_count"), [INSTANCE], scope, summary)


def convert(payload: Any) -> List[Dict[str, Any]]:
    data = _payload(payload)
    eid, category = _entry_label(data["entry"])
    label = "条目 #%s" % eid
    scope = _scope(data)
    cols, rows = _rows(data)
    targets = query_targets(data)
    params = data.get("params") if isinstance(data.get("params"), Mapping) else {}
    named = list(dict.fromkeys(_param_objects(params)))[:MAX_QUALIFIED]
    items = [_overview(data, category, scope)]
    for sample in (data.get("idle_samples") or [])[:5]:
        text = sample["text"]
        items.append(item(SOURCE, category, "sessions", sample["sessions"], [text.split("，")[0]], scope,
                          f"{scope.label}，{label}：{text}"))
    for name, target, text in index_order.comparisons(data, cols, rows):
        hint = item(SOURCE, category, index_order.METRIC, text, [target, name], scope,
                    f"{scope.label}，{label}列序核对：{text}")
        hint["confirmed"] = False
        items.append(hint)
    for rank, row in enumerate(rows[:DETAIL_ROW_LIMIT]):
        found = _row_items(cols, row, label, category, scope, targets, named)
        items += found if rank < DEFAULT_ROWS else as_detail(found)
    return items
