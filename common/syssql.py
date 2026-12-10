"""慢 SQL / Top SQL 排行里排除 GaussDB 自己的系统 SQL —— 慢 SQL、Top SQL、健康检查、WDR 共用。

要求(用户 2026-10-22 定):所有技能定位慢 SQL 时,排除「高斯自己的系统 SQL」,报告里写明排除了几条,
不悄悄藏掉。

**判定只能看语句正文。** 排行取自 dbe_perf.statement / snapshot.snap_summary_statement,这两张视图
**没有应用名列**(内核后台线程 WDRXdb、statement flush thread 等的名字只在 statement_history 与
pg_stat_activity 里),所以「按应用名认内核线程」在排行里用不上。好在内核线程发的语句只碰系统对象
(openGauss 5.0.3 实测 WDRXdb 的语句全是 `select ?, ?, t.* from dbe_perf.summary_statio_all_indexes t` 一类),
按正文判同样能认出来;诊断工具(含我方智能体)查系统视图的语句也一并排除 —— 它们同样会污染慢 SQL 榜。

2026-11-04 现场要求收紧:**Top SQL 等排行只列本行的业务 SQL**,内核自己的 SQL、查数据字典的 SQL 一条都不出现。
命中任一即为非业务 SQL(报告按类说排除了几条,不列正文):
  ① 内核与数据字典:引用的表 / 视图**全部**是系统对象(系统 schema、pg_ / gs_ 前缀、文档里的系统表与系统视图名单
     common/sysdict.py —— 含 ADM_* / DB_* / MY_* / V$* / DUAL 这类没有前缀的 A 兼容数据字典视图);
     或不引用任何表,只调用系统函数(generate_wdr_report、pg_* / gs_* 等;pg_sleep 除外 —— 那是业务在等)。
  ② 会话设置、事务控制与连接探活:SET / SHOW / RESET / BEGIN / COMMIT / ROLLBACK / SAVEPOINT …;
     不引用任何表、只有常量或系统信息函数的语句(select 1、select version()、select current_schema() …)。
     连接池与驱动每次建连都发,调用次数上千,会把业务 SQL 挤出榜(2026-11-04 测试环境实测前 10 名里占 4 名)。
  ③ 运维管理:建删库 / 用户 / 角色 / 表空间、GRANT / REVOKE、ALTER SYSTEM、VACUUM / ANALYZE / CHECKPOINT、
     EXPLAIN(包括我方 explain / sqltune 技能分析业务 SQL 时发的那条)。
  ④ 中间件自身:只碰中间件 schema(grmp,我方交付的白名单与配置表)的语句。
  ⑤ 审计日志查询(2026-12-01 v1.5.5 现场反馈):调用审计函数(pg_query_audit / pg_delete_audit / pgxc_query_audit,
     以及 pg_ / gs_ / pgxc_ 开头、名字里带 audit 的函数)的语句,一律非业务 —— 哪怕同一句里还有别的表。
     现场多套库慢 SQL 榜第一是审计平台查审计日志(平均 1.6 秒、183 次、一次返回 300 多万行)。
     被排除的审计查询合计耗时占本榜涵盖耗时较多时,末尾那行之外单独说一句(Screening.audit_note),要转告用户。
  ⑥ 数据同步与导入导出(COPY,2026-12-01 v1.5.5 现场反馈):COPY 语句(TO / FROM 两个方向)一律非业务。
     现场 Top SQL 里多条 `COPY (select REGEXP_REPLACE(t.OPERATION_NO, …), …) TO STDOUT` 是 DRS 同步取数,
     调不了优,走 SQL 调优也会报错。`select * from 包.过程(…)`、`CALL 包.过程(…)` 是业务,不在此列。
  另:FROM 里调用的内核表函数(pg_ / gs_ 开头,如 pg_stat_get_activity(…))按系统对象算,与系统视图同类 ——
     原先只看「调用的函数是不是全是系统函数」,`FROM pg_query_audit(now() - interval …, now())` 因为多了个
     now() 被判成业务,同一个函数换个写法(带 where)又判成系统,前后不一致。

判定对业务 SQL 仍是**保守**的:看得到业务对象(或带 schema 的业务函数、认不得的函数、序列函数)就是业务 SQL。
  - 排行里的正文是截断的(slowsql 180 字、topsql 80 字),FROM 可能在截掉的那一半里 —— 截断且只看到系统
    对象时先按 sql_id 补取全文(白名单里已有的 sqlfetch.from_statement / from_history,不改白名单)再判;
    补不到时:看得到的部分**有系统对象、没有业务对象** → 按非业务排除(现场要求宁可不列);一个表都看不到 → 保留,
    并在说明里写明有几条是这样处理的。
  - WITH 子句的名字不是表;`extract(epoch from now())` 里的 now 是函数不是表。两者都不算用户对象。

2026-12-01 v1.5.5(噪音报告 N5):排除说明从榜首挪到榜单末尾,压成一行「另有 N 条系统 SQL 未列入(合计 X 秒)」
(Screening.footer);sql_id 清单只进 JSON(as_dict 的 excluded)。补取全文时不再往标准错误打进度提示,
补取次数进 JSON(as_dict 的 lookups)。
2026-12-01 v1.5.5(N6):榜单条目能不能直接取执行计划(plan_hint)—— 归一化文本(带占位符)走 SQL 调优,
非查询语句(COPY / INSERT …)不取计划。慢 SQL、Top SQL 两张榜共用,放在这里。
"""
from __future__ import annotations

import json
import os
import pathlib
import re
from dataclasses import dataclass, field
from typing import Callable, Dict, Iterable, List, Optional, Sequence

from common import sqlrefs, syscommit, sysdict, sysobjects
from common.grmp import statement as _stmt

SYSTEM, USER, UNSURE = "system", "user", "unsure"
# 非业务 SQL 的类别(报告按类说排除了几条)
KIND_KERNEL, KIND_SESSION, KIND_ADMIN, KIND_TOOL = "内核与数据字典", "会话设置与事务控制", "运维管理", "中间件自身"
KIND_PLATFORM = "平台运维账号"
KIND_AUDIT, KIND_COPY = "审计日志查询", "数据同步与导入导出(COPY)"      # 2026-12-01 v1.5.5 现场反馈第 2、4 项
KINDS = (KIND_KERNEL, KIND_SESSION, KIND_ADMIN, KIND_TOOL, KIND_PLATFORM, KIND_AUDIT, KIND_COPY)
# 审计函数(openGauss / GaussDB 文档里的审计日志查询与清理函数;pgxc_ 是分布式版的跨节点查询)。
# 名单之外,pg_ / gs_ / pgxc_ 开头、名字里带 audit 的函数调用也算(is_audit_function)。
AUDIT_FUNCTIONS = frozenset({"pg_query_audit", "pg_delete_audit", "pgxc_query_audit"})
_AUDIT_PREFIXES = ("pg_", "gs_", "pgxc_")
# 被排除的审计查询合计耗时占「本榜涵盖的总耗时」(排除前走过的那些行的耗时之和)达到这个比例,末尾单独说一句。
# 依据:默认 10 行的 Top SQL 榜,每个榜位平均占 10%;20 行的慢 SQL 榜平均 5%。被藏起来的审计查询到了 10%,
# 就和榜上一条正常的条目一样重(慢 SQL 榜上相当于两个榜位),不说出来用户会以为负载都在业务 SQL 上。
AUDIT_NOTE_SHARE = 0.10
# 下限:近乎空闲的窗口里 2 秒也能占到 10%,那不值得请审计平台改什么。10 秒 ≈ 现场那条审计查询的 6 次执行。
AUDIT_NOTE_MIN_SECONDS = 10.0
# 时段榜另一条路(调用方给了窗口长度才生效):占比不到 10%,但窗口内平均有这么多个会话一直在查审计日志(合计秒数 ÷
# 窗口秒数)时也说 —— 窗口 DB time 很大时占 1% 也相当于一个会话整段都在查,已值得请审计平台缩小范围。
AUDIT_NOTE_BUSY_SESSIONS = 0.5
AUDIT_BASIS = "本榜涵盖总耗时"     # 那一句里占比的分母怎么叫;WDR 换成「窗口 DB time」
# 「全是非业务 SQL(…)」括号里的类别举例(2026-12-01 v1.5.5 加审计日志查询与 COPY)
_ALL_KINDS_SHORT = "内核、数据字典、会话设置、运维管理、审计日志查询、COPY 等"
# COPY 两个方向(TO / FROM)都算;前导注释在 _scrub 里已经抹成空白
_COPY_RE = re.compile(r"(?is)^\s*copy\b")
# 云平台自己的运维账号:它们跑的监控采样 / 备份 / 复制 SQL 不是业务,哪怕查的是看着像业务表的东西
# (2026-11-08 本行测试报告:Top SQL 第一名是 rdsAdmin 的 ASP 采样 SQL,查的是它自己 schema 下的表,按对象认不出来)。
# 按执行账号认;GSDB_PLATFORM_ACCOUNTS(逗号分隔)在默认之外再加,大小写不敏感。
PLATFORM_ACCOUNTS = ("rdsadmin", "rdsbackup", "rdsmetric", "rdsrepl", "rdsproxy")
ENV_PLATFORM_ACCOUNTS = "GSDB_PLATFORM_ACCOUNTS"
# 中间件 schema:我方交付的白名单与配置表(scripts.sql 里的 grmp.script_config)。中间件每调一次诊断脚本都查它
TOOL_SCHEMAS = frozenset({"grmp"})
# 我方白名单脚本自己建的探测表(explain.multi_stmt_probe 建临时表 t_probe 验多语句)。改脚本要本行重导白名单,所以按名字认
TOOL_TABLES = frozenset({"t_probe"})
# 文档名单里太像业务表名的:业务系统常把代码表叫 dict,不带 schema 时不据此判(宁可多列一行)
_DICT_TOO_GENERIC = frozenset({"dict", "dictionary"})
# 不引用任何表时,只调这些(或只有常量)= 连接探活 / 取会话信息,不是业务
PROBE_FUNCTIONS = frozenset({
    "version", "opengauss_version", "current_schema", "current_schemas", "current_database", "current_catalog",
    "current_user", "session_user", "user", "current_role", "getpgusername", "current_setting", "set_config",
    "now", "current_timestamp", "current_date", "current_time", "localtimestamp", "localtime", "sysdate",
    "systimestamp", "clock_timestamp", "statement_timestamp", "transaction_timestamp", "timeofday",
    "txid_current", "txid_current_snapshot", "inet_client_addr", "inet_client_port", "inet_server_addr",
    "inet_server_port", "obj_description", "col_description", "shobj_description", "format_type", "to_regclass",
    "to_regproc", "to_regtype", "to_regnamespace", "has_table_privilege", "has_schema_privilege",
    "has_database_privilege", "has_function_privilege", "has_column_privilege", "has_sequence_privilege",
})
# 会话设置 / 事务控制:看开头的关键字就够,正文截断也认得
_SESSION_RE = re.compile(r"(?is)^\s*(?:set|show|reset|discard|deallocate|start\s+transaction|commit|rollback|abort|"
                         r"savepoint|release|prepare\s+transaction)\b")
# BEGIN / END 单独成句才是事务控制;BEGIN … END; 是匿名块,里面是业务逻辑
_TXN_WORD_RE = re.compile(r"(?is)^\s*(?:begin|end)(?:\s+(?:transaction|work))?(?:\s+isolation\s+level\s+[\w ]+|"
                          r"\s+read\s+(?:only|write))*\s*;?\s*$")
_ADMIN_RE = re.compile(
    r"(?is)^\s*(?:(?:create|alter|drop)\s+(?:database|user|role|group|tablespace|resource\s+pool|workload\s+group|"
    r"app\s+workload\s+group|audit\s+policy|masking\s+policy|directory|data\s+source|node|schema)\b"
    r"|grant\b|revoke\b|alter\s+system\b|checkpoint\b|vacuum\b|analy[sz]e\b|explain\b|reindex\s+(?:database|system)\b"
    r"|clean\s+connection\b)")
# DDL 的对象不在 FROM 后面:CREATE TABLE grmp.script_config (…)、CREATE INDEX i ON grmp.t (…)
_DDL_RE = re.compile(r"(?is)^\s*(?:create|alter|drop|truncate)\s+(?:or\s+replace\s+)?(?:(?:global\s+|local\s+)?"
                     r"(?:temporary|temp)\s+|unlogged\s+)?(?:table|view|materialized\s+view|sequence|schema)\s+"
                     r"(?:if\s+(?:not\s+)?exists\s+)?([a-z_][\w.]*)")
_DDL_ON_RE = re.compile(r"(?is)^\s*(?:create|alter|drop)\s+(?:unique\s+)?(?:index|trigger)\b.*?\bon\s+([a-z_][\w.]*)")

# 未限定 schema 时:openGauss 系统表 / 系统视图统一以 pg_ / gs_ 开头(与 sqltune/systables.py 同一口径)
_SYSTEM_NAME_PREFIXES = ("pg_", "gs_")
_SYSTEM_NAMES = frozenset({"dual", "sys_dummy", "statement_history"})

# 不在 pg_ / gs_ 前缀里的内核函数。openGauss 5.0.3(openGauss-lite 5.0.3)pg_proc 里逐个核对过都在 pg_catalog 下。
KERNEL_FUNCTIONS = frozenset({
    "generate_wdr_report", "create_wdr_snapshot", "kill_snapshot", "wdr_xdb_query",
    "reset_unique_sql", "get_instr_unique_sql", "get_instr_wait_event", "get_local_active_session",
})
# 业务语句里常见的「系统函数」,但耗时属于业务:pg_sleep 是应用在等,不是内核在干活
_NOT_KERNEL_FUNCTIONS = frozenset({"pg_sleep", "pg_sleep_for", "pg_sleep_until"})

# 排行要多取的行数(调用方用):不多取的话,排除掉系统 SQL 之后榜就短了。
# openGauss 5.0.3 实测(2026-10-23):智能体用了几天之后,慢 SQL 按平均耗时排的前 110 条**全是**系统 SQL(多是它自己查
# 系统视图的语句),余量 30、100 都不够。取数脚本只有 LIMIT、没法翻页,只能一次取宽;500 与 topsql 的
# 采样宽度(delta.SAMPLE_WIDTH)一样,是中间件上已经在用的量。
SCREEN_MARGIN = 500
# 补取全文的上限:每条一次中间件往返。理由同上 —— 截断的系统 SQL 可能有上百条排在业务 SQL 前面。
# 判过的进缓存(VerdictCache),所以只有第一次跑会补这么多次。
# 2026-12-01 v1.5.5(N5):原先补到第 10 次时往 stderr 打一句「第一次会慢一些」—— 那句经常排在榜单前面
# (stdout 有缓冲、stderr 没有),现场当噪音报。删掉,补了几次记进 Screening.lookups(JSON 里有)。
MAX_LOOKUPS = 200
# count_all 时榜满之后的行也补全文(共用 MAX_LOOKUPS,另限这么多次;判过进缓存):不补,截断的系统 SQL 会随 --limit 漏数
TAIL_MAX_LOOKUPS = 20
# 脚本没带 user_name 时按 sql_id 补查执行账号的上限:只为排在前面的行查(榜单本身就这么长),不为 WDR 的 200 行宽榜逐条查
MAX_ACCOUNT_LOOKUPS = 40
# 判定缓存:sql_id → system / user(只存靠全文判出来的)。sql_id 是归一化语句的哈希,同一个 id 就是同一条
# 语句,判一次就够 —— 不然每次跑都要按 sql_id 一条条补全文。放在状态目录(容器里是持久卷 /nas/me/gdaa)。
CACHE_NAME = "syssql-verdicts.json"
CACHE_MAX = 5000
# 补取全文用的白名单脚本,按顺序试。前者是统计视图(多数情况都在),后者是 SQL 历史(实例重启后统计清零时还有)
FULL_TEXT_SCRIPTS = ("sqlfetch.from_statement", "sqlfetch.from_history")

_SQL_IGNORED = re.compile(r"(?P<literal>'(?:[^']|'')*'|(?P<tag>\$(?:[a-z_]\w*)?\$).*?(?P=tag))"
                          r"|/\*.*?\*/|--[^\n]*", re.S | re.I)
_CTE_RE = re.compile(r"(?is)(?:\bwith\s+(?:recursive\s+)?|,\s*)([a-z_]\w*)\s*(?:\([^()]*\)\s*)?"
                     r"as\s*(?:not\s+)?(?:materialized\s*)?\(")
_CALL_RE = re.compile(r"(?i)\b([a-z_]\w*(?:\.[a-z_]\w*)?)\s*\(")
# ANALYZE / VACUUM 的对象不在 FROM 后面:`analyze snapshot.tables_snap_timestamp` 是内核 WDR 自己的维护语句
_MAINT_RE = re.compile(r"(?is)^\s*(?:analy[sz]e|vacuum)\b(?:\s*\([^)]*\))?"
                       r"(?:\s+(?:full|freeze|verbose|analy[sz]e))*\s+([a-z_][\w.]*(?:\s*,\s*[a-z_][\w.]*)*)")
# 紧跟括号但不是函数调用的关键字
_NOT_CALLS = frozenset({
    "in", "exists", "any", "all", "some", "values", "as", "and", "or", "not", "on", "using", "over",
    "filter", "within", "select", "from", "where", "join", "into", "with", "recursive", "materialized",
    "case", "when", "then", "else", "is", "like", "between", "returning", "group", "order", "by",
})
# 正文停在这些词上 = 被截断了(语句不可能这样结尾)
_DANGLING = frozenset({
    "select", "from", "where", "and", "or", "in", "not", "join", "on", "by", "group", "order",
    "having", "union", "as", "exists", "between", "like", "limit", "offset", "case", "when",
    "then", "else", "left", "right", "inner", "outer", "full", "cross", "using", "with",
})


def is_system_relation(ref: str) -> bool:
    """表引用(`s.t` 或 `t`)是不是数据库自带的。schema 限定的只按 sysobjects 那张名单判;
    不带 schema 的再查文档里的系统表 / 系统视图名单(A 兼容的数据字典视图没有 pg_ / gs_ 前缀)。"""
    ref = ref.lower()
    if "." in ref:
        return sysobjects.is_system_schema(ref[:ref.index(".")])
    return (ref.startswith(_SYSTEM_NAME_PREFIXES) or ref in _SYSTEM_NAMES
            or (ref in sysdict.NAMES and ref not in _DICT_TOO_GENERIC))


def is_tool_relation(ref: str) -> bool:
    """中间件自己的表(grmp.*)与我方脚本的探测表(t_probe)。"""
    ref = ref.lower()
    if "." in ref:
        return ref[:ref.index(".")] in TOOL_SCHEMAS
    return ref in TOOL_TABLES


def is_system_function(name: str) -> bool:
    name = name.lower()
    if "." in name:
        return sysobjects.is_system_schema(name[:name.index(".")])
    if name in _NOT_KERNEL_FUNCTIONS:
        return False
    return name.startswith(_SYSTEM_NAME_PREFIXES) or name in KERNEL_FUNCTIONS


def is_audit_function(name: str) -> bool:
    """是不是审计函数(带不带 schema 都认)。名单里的,或 pg_ / gs_ / pgxc_ 开头且名字里带 audit 的。"""
    base = (name or "").lower().rsplit(".", 1)[-1]
    return base in AUDIT_FUNCTIONS or (base.startswith(_AUDIT_PREFIXES) and "audit" in base)


def audit_functions(sql_text: str) -> List[str]:
    """正文里调用到的审计函数名(去 schema、去重、按出现顺序)。注释与字符串常量里的不算。"""
    out: List[str] = []
    for m in _CALL_RE.finditer(_scrub(sql_text)):
        base = m.group(1).lower().rsplit(".", 1)[-1]
        if is_audit_function(base) and base not in out:
            out.append(base)
    return out


def _scrub(sql_text: str) -> str:
    """去掉注释与字符串常量 —— `'… from orders …'` 这类常量不能当成表引用。"""
    return _SQL_IGNORED.sub(lambda match: "''" if match["literal"] else " ", sql_text or "")


def looks_cut(sql_text: str) -> bool:
    """全文是不是被内核截断了(track_activity_query_size)。括号不配对、或停在不可能结尾的词上。"""
    s = _scrub(sql_text).strip().rstrip(";").strip()
    if not s:
        return False
    if s.count("(") != s.count(")") or s.count("'") % 2:
        return True
    # 最后一个记号把占位符 / 数字也算上:归一化的语句常以 `LIMIT ?` 结尾,只看英文单词会误判成停在 limit 上
    tokens = re.findall(r"[\w?$]+|[^\s\w]", s.lower())
    return bool(tokens) and tokens[-1] in _DANGLING


def classify(sql_text: str, complete: bool = True) -> str:
    """SYSTEM / USER / UNSURE。complete=False 表示正文是截断的:只能判出 USER,判不出 SYSTEM(开头关键字认得的除外)。"""
    return judge(sql_text, complete)[0]


def judge(sql_text: str, complete: bool = True):
    """(SYSTEM / USER / UNSURE, 类别)。类别:SYSTEM 时是 KINDS 之一;UNSURE 时是「看得到的部分像哪一类」,
    什么都看不到是空串(补不到全文时据此决定排除还是保留,见 screen)。"""
    text = _scrub(sql_text)
    if _SESSION_RE.match(text) or _TXN_WORD_RE.match(text):
        return SYSTEM, KIND_SESSION
    if _ADMIN_RE.match(text):
        return SYSTEM, KIND_ADMIN
    # 2026-12-01 v1.5.5:COPY(DRS 同步取数、导入导出)与审计日志查询,看开头 / 看到调用就认,正文截断也认得
    if _COPY_RE.match(text):
        return SYSTEM, KIND_COPY
    if audit_functions(text):
        return SYSTEM, KIND_AUDIT
    if not complete:
        # 截断处的最后一个词多半是半截(`JOIN dbe_pe`):当成表名会被判成业务对象,这一条就永远排除不掉
        text = re.sub(r"[\w.]+\s*$", "", text)
    ctes = {m.group(1).lower() for m in _CTE_RE.finditer(text)}
    relations, calls, table_funcs = [], set(), set()
    maint = _MAINT_RE.match(text)
    if maint:
        relations += [n.strip().lower() for n in maint.group(1).split(",")]
    for ddl in (_DDL_RE.match(text), _DDL_ON_RE.match(text)):
        if ddl:
            relations.append(ddl.group(1).lower())
    # INSERT INTO t (列, …):t 后面的括号是列清单,不是函数调用
    into = {m.group(1).lower() for m in re.finditer(r"(?is)\binto\s+([a-z_][\w.]*)", text)}
    for ref in sqlrefs.extract_table_refs(text):
        if ref in ctes:
            continue
        # FROM 后面紧跟括号的是函数:FROM create_wdr_snapshot()、extract(epoch from now())
        if ref.lower() not in into and re.search(r"(?i)\b%s\s*\(" % re.escape(ref), text):
            calls.add(ref)
            # FROM 里的内核表函数(pg_stat_get_activity(…)、generate_wdr_report(…) 等)读的是系统数据,
            # 与系统视图同类,按系统对象算(2026-12-01 v1.5.5:原先参数里多一个 now() 就判成业务,
            # 同一个函数换个写法又判成系统)。pg_sleep 不算(is_system_function 已排除)
            if is_system_function(ref):
                table_funcs.add(ref)
        else:
            relations.append(ref)
    calls |= {m.group(1).lower() for m in _CALL_RE.finditer(text)
              if m.group(1).lower() not in _NOT_CALLS}
    if any(not is_system_relation(r) and not is_tool_relation(r) for r in relations):
        return USER, ""
    # 带 schema 的业务函数(fl.calc_bonus(...))说明它在做业务的事
    if any("." in f and not is_system_function(f) and not is_tool_relation(f) for f in calls):
        return USER, ""
    kind = (KIND_TOOL if any(is_tool_relation(r) for r in relations) else KIND_KERNEL) if relations else ""
    kind = kind or (KIND_KERNEL if table_funcs else "")
    if not complete:
        return UNSURE, kind
    if relations or table_funcs:
        return SYSTEM, kind
    if calls and all(is_system_function(f) for f in calls):
        return SYSTEM, KIND_KERNEL
    if calls and all(is_tool_relation(f) or is_system_function(f) for f in calls) and any(is_tool_relation(f) for f in calls):
        return SYSTEM, KIND_TOOL
    # 不引用任何表:只有常量、或只调系统信息函数 = 连接探活;认不得的函数(业务函数、nextval 取业务序列)照样是业务
    if _is_probe(text):
        return SYSTEM, KIND_SESSION
    return USER, ""


# 探活语句里允许出现的词(函数名另查 PROBE_FUNCTIONS / 系统函数)
_PROBE_WORDS = frozenset({"as", "distinct", "null", "true", "false", "current_timestamp", "current_date", "current_time",
                          "localtimestamp", "localtime", "sysdate", "systimestamp", "current_user", "session_user",
                          "user", "current_role", "current_catalog", "current_schema"})


def _is_probe(text: str) -> bool:
    """严格意义的探活:SELECT 后只有常量、占位符、系统信息函数(及 AS 别名)。出现带点的列(o.id)、*、
    认不得的名字 —— 多半是 FROM 被截掉的业务语句 —— 一律不算,宁可留着。"""
    m = re.match(r"(?is)^\s*select\s+(.*?)\s*;?\s*$", text)
    if not m:
        return False
    toks = re.findall(r"[a-z_][\w$]*|\?|\$\d+|\d+(?:\.\d+)?|''|\S", m.group(1).lower())
    prev = ""
    for i, tok in enumerate(toks):
        nxt = toks[i + 1] if i + 1 < len(toks) else ""
        if re.match(r"^(\?|\$\d+|\d+(\.\d+)?|'')$", tok) or tok in (",", "(", ")", "::", ":", "+", "-"):
            pass
        elif re.match(r"^[a-z_]", tok):
            if prev == "as":
                pass                                        # 别名
            elif nxt == "(":
                if not (tok in PROBE_FUNCTIONS or is_system_function(tok)):
                    return False
            elif tok not in _PROBE_WORDS and not (prev == ":" and toks[i - 2:i] == [":", ":"]):
                return False
        else:
            return False                                    # . * 等:引用了列或表
        prev = tok
    return bool(toks)


@dataclass(frozen=True)
class Screening:
    """一张排行按「排除系统 SQL」过一遍的结果。kept 保持原来的排名顺序。"""
    kept: list
    excluded: list = field(default_factory=list)
    excluded_ids: List[str] = field(default_factory=list)
    excluded_seconds: float = 0.0
    unresolved: int = 0          # 尚未取得可判定归属的正文
    kinds: Dict[str, int] = field(default_factory=dict)   # 排除的按类计数
    guessed: int = 0             # 正文截断、全文补取不到、看得到的只有系统对象 → 按非业务排除的条数
    lookups: int = 0             # 按 sql_id 补取全文的次数(2026-12-01 v1.5.5:原先在 stderr 打进度,改为进 JSON)
    # 审计日志查询(2026-12-01 v1.5.5 现场反馈第 2 项):被排除的条数、合计秒数、调用到的审计函数;
    # covered_seconds = 本榜涵盖的总耗时(排除前走过的每一行,留下的加排除的),算占比用
    audit_count: int = 0
    audit_seconds: float = 0.0
    audit_funcs: tuple = ()
    covered_seconds: float = 0.0
    unresolved_ids: tuple = ()
    unresolved_rows: tuple = ()
    # 1.6.2(只增,默认 = 原行为):scanned 见 screen 的 count_all;promoted_ids / commit_* 见 syscommit;span_seconds 窗口长度
    scanned: int = 0
    promoted_ids: tuple = ()
    commit_count: int = 0
    commit_seconds: float = 0.0
    commit_calls: int = 0
    span_seconds: float = 0.0

    def _candidate_note(self) -> str:
        ids = "、".join(self.unresolved_ids)
        return "%d 条 SQL 归属未定%s，正文不足，仅作候选" % (self.unresolved, "（SQL_ID " + ids + "）" if ids else "")

    def footer(self) -> str:
        """榜单**末尾**的一行(2026-12-01 v1.5.5 N5)。什么都没排除、也没有判不了的 → 空串(不加噪音)。

        原先那句「榜上只列业务 SQL:已排除 N 条非业务 SQL(按类计数),合计耗时…,sql_id 一长串」放在榜首,
        现场噪音报告 N5 点名。现在只说条数与合计秒数;sql_id 清单、按类计数、按非业务猜的条数只进 JSON(as_dict)。
        正文不足以判断的候选另列 SQL_ID，供按编号补查。
        """
        parts = []
        if self.excluded_ids:
            bits = ["合计 %s 秒" % _seconds(self.excluded_seconds)] if self.excluded_seconds > 0 else []
            bits += [x for x in (syscommit.footer_text(self.commit_count, self.commit_seconds,
                                                       self.commit_calls, _seconds),) if x]
            cost = "(%s)" % ";".join(bits) if bits else ""
            lead = "取到的前 %d 条里" % self.scanned if self.scanned else ""
            parts.append("%s另有 %d 条系统 SQL 未列入%s" % (lead, len(self.excluded_ids), cost))
        if self.unresolved:
            parts.append(self._candidate_note())
        return ";".join(parts)

    def promoted_note(self, labels: str = "") -> str:
        """慢提交照常入榜时要转告用户的一句(见 syscommit)。labels 是榜上的位次(#2、#5),不给就按 sql_id 说。"""
        if not self.promoted_ids:
            return ""
        return syscommit.promoted_note(labels or "sql_id " + "、".join(self.promoted_ids))

    def note(self) -> str:
        """给报告用的一句话 = footer 加句号。只说条数与合计秒数,不列正文、不列 sql_id。
        2026-12-01 v1.5.5 起与 footer 同口径(原先带类别与 sql_id 清单,见 footer 的说明)。"""
        text = self.footer()
        return text + "。" if text else ""

    def all_excluded(self) -> bool:
        """有取数但没有可确认的业务条目时，调用方应展示分类说明。"""
        return not self.kept and bool(self.excluded_ids or self.unresolved)

    def all_excluded_text(self, fetched_cap: int, what: str) -> str:
        """无可确认业务时，区分候选归属未定及全部为系统 SQL。"""
        n = len(self.excluded_ids)
        if self.unresolved:
            return "%s语句中尚无可确认的业务排名。%s" % (what, self.footer())
        if n >= fetched_cap:
            return ("%s前 %d 条全是非业务 SQL(%s),没有业务语句;"
                    "再往后的没取(一次最多取 %d 条)" % (what, n, _ALL_KINDS_SHORT, fetched_cap))
        return "%s %d 条全是非业务 SQL(%s),没有业务语句" % (what, n, _ALL_KINDS_SHORT)

    def brief(self) -> str:
        """标题行用的短句(健康检查、WDR 的维度标题)。"""
        parts = []
        if self.excluded_ids:
            cost = ",合计 %.1f 秒" % self.excluded_seconds if self.excluded_seconds > 0 else ""
            parts.append("已排除 %d 条非业务 SQL(%s%s)"
                         % (len(self.excluded_ids), "、".join(self.excluded_ids[:3])
                            + ("等" if len(self.excluded_ids) > 3 else ""), cost))
        if self.unresolved:
            parts.append(self._candidate_note())
        return ";".join(parts)

    def audit_share(self, basis_seconds: Optional[float] = None) -> float:
        """被排除的审计查询占多少:分母默认是本榜涵盖的总耗时;WDR 传窗口 DB time。"""
        total = basis_seconds if basis_seconds else self.covered_seconds
        return self.audit_seconds / total if total > 0 else 0.0

    def audit_note(self, basis_seconds: Optional[float] = None, basis: str = AUDIT_BASIS) -> str:
        """末尾那行**之外**单独的一句(2026-12-01 v1.5.5 现场反馈第 2 项)。这一句要转告用户 —— 与排除口径不同。

        只在被排除的审计查询合计 ≥ AUDIT_NOTE_MIN_SECONDS、且占比 ≥ AUDIT_NOTE_SHARE 时出(依据见两个常量);
        不够就空串,不加噪音。basis_seconds / basis:占比的分母与它的叫法(WDR 用窗口 DB time)。
        """
        share = self.audit_share(basis_seconds)
        busy = self.audit_seconds / self.span_seconds if self.span_seconds > 0 else 0.0
        if self.audit_seconds < AUDIT_NOTE_MIN_SECONDS or (share < AUDIT_NOTE_SHARE
                                                           and busy < AUDIT_NOTE_BUSY_SESSIONS):
            return ""
        funcs = "、".join(self.audit_funcs) or "审计函数"
        querying = any("query" in f for f in self.audit_funcs) or not self.audit_funcs
        doing = "在查审计日志" if querying else "在清理审计日志"
        load = ",相当于窗口内平均 %.1f 个会话一直%s" % (busy, doing) if busy >= AUDIT_NOTE_BUSY_SESSIONS else ""
        return ("其中审计日志查询(%s)%d 条、合计 %s 秒,占%s %d%%%s:这是审计平台%s,占用资源较多,"
                "可请审计平台缩小查询时间范围、降低频率。"
                % (funcs, self.audit_count, _seconds(self.audit_seconds), basis, int(share * 100 + 0.5),
                   load, doing))

    def audit_dict(self, basis_seconds: Optional[float] = None, basis: str = AUDIT_BASIS) -> dict:
        """JSON 里的审计明细(只增)。note 非空 = 文字输出里出了那一句。"""
        return {"count": self.audit_count, "seconds": round(self.audit_seconds, 3), "functions": list(self.audit_funcs),
                "share": round(self.audit_share(basis_seconds), 4), "basis": basis,
                "note": self.audit_note(basis_seconds, basis)}

    def tail_lines(self) -> List[str]:
        """榜单末尾要打的几行:排除口径(不转述)与审计那一句(要转述),各占一行,空的不出。"""
        return [line for line in (self.note(), self.audit_note()) if line]

    def as_dict(self) -> dict:
        """存档用(大盘与健康检查读)。字段只增不减:2026-12-01 v1.5.5 加 footer(榜单末尾那一行)、lookups(补取次数)、
        audit(审计日志查询的条数 / 秒数 / 占比 / 那一句)。"""
        return {"excluded": list(self.excluded_ids), "excluded_seconds": round(self.excluded_seconds, 3),
                "unresolved": self.unresolved, "guessed": self.guessed, "kinds": dict(self.kinds),
                "note": self.note(), "brief": self.brief(), "footer": self.footer(), "lookups": self.lookups,
                "audit": self.audit_dict(), "scanned": self.scanned,
                "commit": {"promoted": list(self.promoted_ids), "count": self.commit_count,
                           "seconds": round(self.commit_seconds, 3), "calls": self.commit_calls,
                           "note": self.promoted_note()}}


def _seconds(value: float) -> str:
    """合计秒数的写法:10 秒以上四舍五入取整(「合计 309 秒」),以下留一位小数(「合计 2.5 秒」)。
    不用 %.0f:它是银行家舍入,52.5 会写成 52、11.5 却写成 12,读的人会以为算错了。"""
    return "%d" % int(value + 0.5) if value >= 10 else "%.1f" % value


def platform_accounts() -> frozenset:
    extra = os.environ.get(ENV_PLATFORM_ACCOUNTS, "")
    return frozenset(PLATFORM_ACCOUNTS) | {a.strip().lower() for a in extra.split(",") if a.strip()}


def _resolve(body, sid, shown_chars, cache, full_text):
    complete = bool(body.strip()) and (len(body) < shown_chars if shown_chars else not looks_cut(body))
    verdict, kind = judge(body, complete)
    if verdict == UNSURE and cache is not None:
        cached = cache.get(sid)
        if cached:
            known = (cache.kind(sid) or (KIND_KERNEL,))[0]
            return cached, (kind or known) if cached == SYSTEM else "", body, 0
    if verdict != UNSURE or full_text is None:
        return verdict, kind, body, 0
    whole = full_text(sid)
    if whole:
        verdict, kind = judge(whole, not looks_cut(whole))
        if verdict != UNSURE and cache is not None:
            funcs = tuple(audit_functions(whole)) if kind == KIND_AUDIT else ()
            cache.put(sid, verdict, (kind,) + funcs if kind else ())      # 类别只随 system 记(见 VerdictCache)
        body = whole
    return verdict, kind, body, 1


def screen(rows: Iterable, *, sql_id: Callable, text: Callable, want: Optional[int] = None,
           shown_chars: Optional[int] = None, full_text: Optional[Callable[[str], Optional[str]]] = None,
           seconds: Optional[Callable] = None, max_lookups: int = MAX_LOOKUPS,
           cache: Optional["VerdictCache"] = None, user: Optional[Callable] = None,
           count_all: bool = False, commit: Optional[syscommit.CommitCheck] = None,
           span_seconds: float = 0.0) -> Screening:
    """按原序返回可确认的业务，分别记下系统 SQL 和归属待核的候选。

    1.6.2 加的三个参数,默认值都是原行为:count_all 榜满后把其余行也过一遍、只数系统 SQL(补全文另限
    TAIL_MAX_LOOKUPS 次),「另有 N 条」不随 --limit 变,footer 写明「取到的前 M 条里」;commit 见 common/syscommit.py
    (慢提交照常入榜,其余排除并单独计数);span_seconds 时段榜窗口长度(见 AUDIT_NOTE_BUSY_SESSIONS)。
    """
    walk = _Walk(sql_id, text, shown_chars, full_text, seconds, max_lookups, cache, user, commit)
    scanned = 0
    for n, row in enumerate(rows):
        full = want is not None and len(walk.kept) >= want
        if full and not count_all:
            break
        walk.step(n, row, tail=full)
        scanned += 1
    if cache is not None:
        cache.save()
    return walk.result(scanned if count_all else 0, span_seconds)


class _Walk:
    """screen 走一遍时的累计状态(只在 screen 内部用)。tail = 榜已经满了,只数系统 SQL。"""

    def __init__(self, sql_id, text, shown_chars, full_text, seconds, max_lookups, cache, user, commit):
        self.sql_id, self.text, self.shown_chars, self.full_text = sql_id, text, shown_chars, full_text
        self.seconds, self.max_lookups, self.cache, self.user, self.commit = seconds, max_lookups, cache, user, commit
        self.kept, self.excluded, self.ids, self.pending, self.pending_ids, self.promoted = [], [], [], [], [], []
        self.cost, self.lookups, self.guessed, self.tail_lookups = 0.0, 0, 0, 0
        self.kinds: Dict[str, int] = {}
        self.audit, self.commits = _AuditTally(), [0, 0.0, 0]
        self.platform = platform_accounts()

    def step(self, n: int, row, tail: bool) -> None:
        sec = float(self.seconds(row) or 0) if self.seconds else 0.0
        self.audit.covered += sec               # 本榜涵盖的总耗时:走过的每一行(留下的、排除的)都算
        who = _account(row, self.sql_id, self.user,
                       self.full_text if n < MAX_ACCOUNT_LOOKUPS and not tail else None)
        sid = str(self.sql_id(row))
        if who and who.lower() in self.platform:
            self._exclude(row, sid, KIND_PLATFORM, sec)
            return
        budget = self.lookups < self.max_lookups and (not tail or self.tail_lookups < TAIL_MAX_LOOKUPS)
        verdict, kind, body, fetched = _resolve(str(self.text(row) or ""), sid, self.shown_chars, self.cache,
                                                self.full_text if budget else None)
        self.lookups += fetched
        self.tail_lookups += fetched if tail else 0
        if verdict == UNSURE and kind:          # 补不到全文,看得到的只有系统 / 中间件对象:宁可不列
            verdict = SYSTEM
            self.guessed += 1
        if verdict == SYSTEM:
            self._system(row, sid, kind, body, sec, tail)
        elif tail:
            return
        elif verdict == UNSURE:
            self.pending.append(row)
            self.pending_ids.append(sid)
        else:
            self.kept.append(row)

    def _system(self, row, sid: str, kind: str, body: str, sec: float, tail: bool) -> None:
        if self.commit is not None and kind == KIND_SESSION and syscommit.is_commit(body):
            if not tail and self.commit.slow(row):
                self.kept.append(row)
                self.promoted.append(sid)
                return
            self.commits = [self.commits[0] + 1, self.commits[1] + sec, self.commits[2] + self.commit.calls_of(row)]
        self._exclude(row, sid, kind or KIND_KERNEL, sec)
        if kind == KIND_AUDIT:               # 缓存命中时正文是截断的,函数名取缓存里记下的
            cached = self.cache.kind(sid)[1:] if self.cache is not None else ()
            self.audit.add(sec, audit_functions(body) or list(cached))

    def _exclude(self, row, sid: str, kind: str, sec: float) -> None:
        self.excluded.append(row)
        self.ids.append(sid)
        self.kinds[kind] = self.kinds.get(kind, 0) + 1
        self.cost += sec

    def result(self, scanned: int, span_seconds: float) -> Screening:
        audit = self.audit
        return Screening(kept=self.kept, excluded=self.excluded, excluded_ids=self.ids, excluded_seconds=self.cost,
                         unresolved=len(self.pending), unresolved_ids=tuple(self.pending_ids),
                         unresolved_rows=tuple(self.pending), kinds=self.kinds, guessed=self.guessed,
                         lookups=self.lookups, audit_count=audit.count, audit_seconds=audit.seconds,
                         audit_funcs=tuple(audit.funcs), covered_seconds=audit.covered, scanned=scanned,
                         promoted_ids=tuple(self.promoted), commit_count=self.commits[0],
                         commit_seconds=self.commits[1], commit_calls=self.commits[2],
                         span_seconds=float(span_seconds or 0.0))


class _AuditTally:
    """screen 走一遍时顺带记下的审计查询条数 / 秒数 / 函数名,以及本榜涵盖的总耗时。只在 screen 内部用。"""

    def __init__(self):
        self.count, self.seconds, self.covered, self.funcs = 0, 0.0, 0.0, []

    def add(self, sec: float, funcs: Sequence[str]) -> None:
        self.count += 1
        self.seconds += sec
        self.funcs += [f for f in funcs if f not in self.funcs]


def keep_all(rows: Sequence) -> Screening:
    """--include-system:原样保留,说明为空。让调用方不必分两条代码路径。"""
    return Screening(kept=list(rows))


def _account(row, sql_id: Callable, user: Optional[Callable], full_text) -> str:
    """这一行的执行账号:脚本给了就用;没给且 full_text 能顺带查账号时按 sql_id 查(每个 sql_id 只查一次)。"""
    who = str((user(row) if user else "") or "").strip()
    if not who and full_text is not None and hasattr(full_text, "user"):
        who = str(full_text.user(str(sql_id(row))) or "").strip()
    return who


class _FullText:
    """sql_id → 全文(取不到返回 None),顺带记下执行账号(sqlfetch.from_statement 返回 user_name)。
    按 FULL_TEXT_SCRIPTS 的顺序试,同一个 sql_id 只取一次。

    取不到的原因(脚本没登记、备机、权限、统计已清零)一律不抛:后果只是这一条保留在榜上,
    screen 会把它计入 unresolved 并写进说明 —— 不是静默吞掉。
    """

    def __init__(self, runner):
        self.runner, self.texts, self.users = runner, {}, {}

    def __call__(self, sid: str) -> Optional[str]:
        if sid in self.texts:
            return self.texts[sid]
        self.texts[sid] = None
        try:
            key = int(sid)
        except ValueError:
            return None
        for script in FULL_TEXT_SCRIPTS:
            try:
                rows = self.runner.run(script, {"sid": key})
            except Exception:  # noqa: BLE001 —— 换下一个来源;都不行就按业务 SQL 保留(计入 unresolved)
                continue
            if rows and rows[0].get("user_name") and sid not in self.users:
                self.users[sid] = str(rows[0]["user_name"])
            body = str((rows[0].get("query") if rows else "") or "").strip()
            if body and not looks_cut(body):
                self.texts[sid] = body
                break
            if len(body) > len(self.texts[sid] or ""):
                self.texts[sid] = body
        return self.texts[sid]

    def user(self, sid: str) -> Optional[str]:
        if sid not in self.texts:
            self(sid)
        return self.users.get(sid)


def full_text_lookup(runner) -> _FullText:
    return _FullText(runner)


class VerdictCache:
    """sql_id → system / user 的判定缓存,存在状态目录的一个 JSON 文件里。

    读写失败(目录只读、文件坏了)只会让它退化成本次进程内的缓存:后果是下次还要补全文,结果不受影响。
    超过 CACHE_MAX 条时丢掉最早写入的。
    """

    def __init__(self, path: Optional[pathlib.Path]):
        self.path = path
        self._data: Dict[str, str] = {}
        self._kinds: Dict[str, tuple] = {}      # 系统 SQL 的类别(+ 审计函数名):缓存命中时还认得出审计查询
        self._dirty = False
        if path is not None:
            try:
                raw = json.loads(path.read_text(encoding="utf-8"))
                if isinstance(raw, dict) and raw.get("version") == 2 and isinstance(raw.get("verdicts"), dict):
                    self._data = {str(k): v for k, v in raw["verdicts"].items() if v in (SYSTEM, USER)}
                    kinds = raw.get("kinds") if isinstance(raw.get("kinds"), dict) else {}
                    self._kinds = {str(k): tuple(str(x) for x in v) for k, v in kinds.items()
                                   if isinstance(v, list) and v and v[0] in KINDS}
            except (OSError, ValueError):
                pass                     # 没有 / 读不了 / 坏了:从空的开始,下次 save 时覆盖

    def get(self, sid: str) -> Optional[str]:
        return self._data.get(sid)

    def kind(self, sid: str) -> tuple:
        """(类别, 审计函数名…);没记过是空元组(老缓存文件、业务 SQL)。"""
        return self._kinds.get(sid, ())

    def put(self, sid: str, verdict: str, kind: tuple = ()) -> None:
        if verdict in (SYSTEM, USER) and self._data.get(sid) != verdict:
            self._data.pop(sid, None)
            self._data[sid] = verdict
            self._dirty = True
        if verdict == SYSTEM and kind and self._kinds.get(sid) != tuple(kind):
            self._kinds[sid] = tuple(kind)
            self._dirty = True

    def save(self) -> None:
        if not self._dirty or self.path is None:
            return
        items = list(self._data.items())[-CACHE_MAX:]
        try:
            self.path.parent.mkdir(parents=True, exist_ok=True)
            tmp = self.path.with_name(self.path.name + ".tmp")
            kinds = {k: list(self._kinds[k]) for k, _ in items if k in self._kinds}
            tmp.write_text(json.dumps({"version": 2, "verdicts": dict(items), "kinds": kinds}), encoding="utf-8")
            os.replace(tmp, self.path)
            self._dirty = False
        except OSError:
            pass                         # 状态目录写不了:只是下次还要补全文


def verdict_cache() -> VerdictCache:
    """状态目录(GSDB_HOME)下的判定缓存。没设 GSDB_HOME 且默认目录不可写时退化为进程内缓存。"""
    from common import config
    return VerdictCache(config.state_dir() / CACHE_NAME)


# ---- 榜单条目能不能直接取执行计划(2026-12-01 v1.5.5 噪音报告 N6)------------------------------------------
# 现场从慢 SQL 榜点进去取计划,最常见的失败是:榜上(dbe_perf.statement)的正文是归一化文本,带 ? / $1 占位符,
# explain --sql-id 拿到的也是它,EXPLAIN 直接语法错;COPY / INSERT 这类非查询语句进了榜,explain 按设计拒绝。
# 在榜单上先标出来,用户从榜单点进去就不会撞错。慢 SQL、Top SQL 两张榜共用。
PLAN_HINT_SQLTUNE = "sqltune"        # 归一化文本:取计划与调优走 gaussdb-sqltune --sql-id(它按列类型合成占位符值)
PLAN_HINT_NOT_QUERY = "not_query"    # 非查询语句:explain 只受理只读查询,不取计划
PLAN_HINT_TEXT = {PLAN_HINT_SQLTUNE: "取计划请走 SQL 调优", PLAN_HINT_NOT_QUERY: "非查询语句,不取计划"}

# 占位符:与 skills/*/scripts/sqlfetch.py 的 count_placeholders 同一个正则(?、$n、:name;`::type` 不算)。
# sqlfetch 是各技能各带一份的同名模块,common 里引不到,所以照抄正则;单测核对两边判得一样。
_PLACEHOLDER_RE = re.compile(r"\?|\$\d+|(?:^|[^:])(:[a-zA-Z_]\w*)")


def has_placeholders(sql_text: str) -> bool:
    """正文是不是归一化文本(带占位符)。先去掉注释与字符串常量 —— `'a?b'`、`-- 要不要?` 里的问号不算。"""
    text = _scrub(sql_text)
    return any(m.group(1) or m.group(0).startswith(("?", "$")) for m in _PLACEHOLDER_RE.finditer(text))


def plan_hint(sql_text: str) -> str:
    """榜单上这一条取计划该怎么走:PLAN_HINT_NOT_QUERY / PLAN_HINT_SQLTUNE / 空串(直接 explain 就行)。

    非查询的判断复用 explain 的形态白名单(common/grmp/statement 的 READ_ONLY_STARTERS 与 is_dml):
    首关键字不是只读起始词(COPY / INSERT / UPDATE / DELETE / MERGE / CALL / DO …),或 WITH 里藏着写操作。
    认不出首关键字(正文空、以括号开头、开头的注释被截断)时不标 —— 宁可不标,也不把查询标成「非查询」。
    """
    body = str(sql_text or "").strip()
    keyword = _stmt.leading_keyword(body) if body else ""
    if not keyword:
        return ""
    if keyword not in _stmt.READ_ONLY_STARTERS or _stmt.is_dml(body):
        return PLAN_HINT_NOT_QUERY
    return PLAN_HINT_SQLTUNE if has_placeholders(body) else ""


def plan_hint_fields(sql_text: str) -> dict:
    """JSON 里每行追加的两个字段(只增不减):plan_hint(机器读的代码)与 plan_hint_text(给人看的那句)。"""
    code = plan_hint(sql_text)
    return {"plan_hint": code, "plan_hint_text": PLAN_HINT_TEXT.get(code, "")}
