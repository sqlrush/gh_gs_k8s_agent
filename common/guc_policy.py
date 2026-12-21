"""参数建议的允许清单 —— 诊断站在应用 DBA / 运维 DBA 的角度(2026-11-05 本行要求)。

本行原话:内核指标异常多是业务、SQL、场景、存储设备引起的,优化是解决应用的异常而不是改内核逻辑,
只有非常典型的场景才允许调内核 GUC 参数(例:最大连接数、vacuum 并发数、vacuum 触发阈值)。

所以技能输出与回答里**建议修改**的参数只能是下面四类,每类有自己的写法:

  A 典型场景(实例级)   只在对应场景给方向、不给数值,写明「需运维评估」
  B 表级 / 会话级       不动实例,写在应用侧处置里,写明只对哪张表 / 哪条 SQL / 哪个会话或应用账号(ALTER ROLE … SET);
                       回退到变更记录里的旧值是撤销一次变更,由证据门核对后豁免作用域写法(evidence/param_rollback.py)
  C 可观测性开关         只在数据确实缺失时说明「需运维开启 X 才能诊断」,不是处置
  D 配置与安全基线       配置审计发现的客观错误,写成「与基线不符,请运维核对」

清单外的参数(random_page_cost、shared_buffers、checkpoint_segments……)诊断时可以读、可以当证据,但不作为建议出现。
清单只维护这一份:安全红线的「视角」条、gaussdb-config 的规则、回答检查(tools/answer_check.py)、
守卫测试(tests/test_guc_policy_units.py 扫描全部技能的输出与文档)都以它为准。只用标准库。
"""
from __future__ import annotations

import re
from typing import Dict, List, Tuple

TYPICAL: Dict[str, str] = {        # A
    "max_connections": "连接数长期打满,且已核对是哪些应用占满了连接",
    "thread_pool_attr": "开了线程池时与 max_connections 配套",
    "autovacuum_max_workers": "autovacuum 长期追不上(待清理的表多),且已排除长事务卡住 xmin",
    "autovacuum_naptime": "同上",
    "autovacuum_vacuum_threshold": "死元组长期达不到触发线(大表)或触发过于频繁",
    "autovacuum_vacuum_scale_factor": "同上",
    "autovacuum_analyze_threshold": "统计信息长期陈旧且确认是触发阈值的问题",
    "autovacuum_analyze_scale_factor": "同上",
}
SCOPED: Dict[str, str] = {         # B
    "work_mem": "只对某条处理大量数据的 SQL 在会话级设置",
    "lockwait_timeout": "在执行 DDL 的会话上设锁等待上限",
    "autovacuum_enabled": "表级存储参数(表上关了 autovacuum 时改回)",
    # v1.7.3 rc8:计划突变且通用计划在倾斜列上低估时的止血,只对执行那条语句的应用账号设(ALTER USER … SET),新连接生效
    "plan_cache_mode": "只对应用账号设 force_custom_plan(通用计划在倾斜列上低估、计划已突变时的止血)",
}
OBSERVABILITY: Dict[str, str] = {  # C
    "enable_stmt_track": "全量 SQL 采集", "track_stmt_parameter": "SQL 参数采集", "track_stmt_stat_level": "SQL 统计级别",
    "enable_wdr_snapshot": "WDR 快照", "enable_asp": "活跃会话采样", "enable_resource_track": "资源监控",
    "resource_track_level": "资源监控粒度", "enable_resource_record": "资源监控落表", "use_workload_manager": "负载管理",
    "track_functions": "函数统计", "track_activity_query_size": "SQL 文本长度", "track_activities": "活动会话采集",
    "plan_collect_thresh": "执行计划采集",
}
BASELINE: Dict[str, str] = {       # D
    "fsync": "数据可靠性", "full_page_writes": "数据可靠性", "zero_damaged_pages": "数据可靠性",
    "ignore_checksum_failure": "数据可靠性", "logging_collector": "日志",
    "archive_mode": "归档", "archive_command": "归档", "archive_dest": "归档",
    "password_encryption_type": "口令加密", "synchronous_commit": "无备机时的提交方式",
    "statement_timeout": "语句超时", "idle_in_transaction_session_timeout": "事务中空闲超时",
}
# autovacuum 总开关不在识别范围:这个词多半指清理进程本身(「autovacuum 追不上」),关掉它属配置审计的 D 类,由 gaussdb-config 自己的规则写。
# 不作为建议的参数(诊断时可以读)。这里只列出来供识别 —— 不在任何一类里的参数名同样不许建议。
NOT_ADVISED = (
    "random_page_cost", "seq_page_cost", "cpu_tuple_cost", "effective_cache_size", "shared_buffers", "wal_buffers",
    "checkpoint_segments", "checkpoint_timeout", "checkpoint_completion_target", "max_wal_size", "wal_keep_segments",
    "max_process_memory", "maintenance_work_mem", "temp_buffers", "from_collapse_limit",
    "join_collapse_limit", "default_statistics_target", "query_dop", "max_parallel_workers_per_gather",
    "effective_io_concurrency", "bgwriter_delay", "bgwriter_lru_maxpages", "wal_writer_delay", "commit_delay",
    "deadlock_timeout", "update_lockwait_timeout", "ddl_lockwait_timeout", "session_timeout", "enable_seqscan",
    "enable_indexscan", "enable_hashjoin", "enable_nestloop", "enable_mergejoin", "enable_bitmapscan", "enable_sort",
    "enable_hashagg", "cursor_tuple_fraction", "geqo", "geqo_threshold", "vacuum_cost_delay", "vacuum_cost_limit",
    "autovacuum_vacuum_cost_delay", "autovacuum_vacuum_cost_limit", "autovacuum_freeze_max_age",
    "vacuum_freeze_min_age", "vacuum_freeze_table_age", "max_locks_per_transaction", "max_prepared_transactions",
    "enable_thread_pool", "max_files_per_process", "standby_names", "synchronous_standby_names",
)

CATEGORY: Dict[str, str] = {}
for _cat, _names in (("A", TYPICAL), ("B", SCOPED), ("C", OBSERVABILITY), ("D", BASELINE)):
    CATEGORY.update({n: _cat for n in _names})
KNOWN = frozenset(CATEGORY) | frozenset(NOT_ADVISED)

# 每类建议必须带的写法(同一句里出现即可)
MARKERS = {
    "A": re.compile(r"运维评估|需运维|由运维|DBA 评估|表级|ALTER TABLE"),
    # 只对某个应用账号的设置(ALTER ROLE / ALTER USER … SET,账号级)也算写明了作用域(v1.7.0)
    "B": re.compile(r"会话|表级|只对|这条 SQL|该 SQL|ALTER TABLE|单条|本条|DDL|账号级|应用账号|该账号|这个账号|"
                    r"\bALTER\s+(?:ROLE|USER)\s+\S+(?:\s+IN\s+DATABASE\s+\S+)?\s+SET\b|"
                    r"\b(?:this|that|current|single) (?:sql|query|session|connection)\b", re.I | re.ASCII),
    "C": re.compile(r"才能|采集|记录|看不到|取不到|缺|没有数据|无数据|监控|开启后|开启前|关着|未开启|没开"),
    "D": re.compile(r"基线|核对|配置审计|运维|安全|可靠"),
}
MARKER_TEXT = {"A": "「需运维评估」(或只在表级设置)", "B": "只对哪张表 / 哪条 SQL / 哪个会话或应用账号", "C": "缺数据、需开启才能诊断",
               "D": "与基线不符、请运维核对"}

# 开启 / 关闭这类词前面是「未 / 已 / 没 / 被 / 即使」时是在说状态或让步假设(「未开启」「即使打开」),不是建议
_ADVICE = re.compile(r"调大|调小|调高|调低|调到|调整|调成|调为|设为|设成|设置为|设置成|改为|改成|改到|改回|增大|加大|减小|"
                     r"提高|降低|缩小|(?<![未已没被是])(?<!即使)(开启|打开|关闭|关掉|启用|禁用)|建议设|ALTER SYSTEM|gs_guc|"
                     r"\b(?:increase|decrease|raise|lower|reduce|tune|adjust|enable|disable|set)\b", re.I | re.ASCII)
# 「不因单次指标调整」中，取数依据修饰调整。若两者之间另有「停库」等动作，否定只修饰该动作。
_OBSERVATION_BASIS = (r"(?:仅|只|单)?(?:因为?|根据|依据|基于|凭借?|据)(?:此|"
                      r"(?:该|这|本|单次|一次|一个|一条|当前|短时|瞬时|监控|观测|采样|指标|的){0,5}"
                      r"(?:指标|采样|快照|读数|告警|现象|结果|波动|尖峰))(?:而|就)?")
_NEGATES_CHANGE = re.compile(
    r"(?:不(?:需要|用|必|再|建议|推荐|要|能|会|得|宜|应该?|可以?|允许)?|无需|无须|没必要|没有必要|"
    r"禁止|严禁|避免|切勿|勿|别|而非|而不是|并非)"
    rf"(?:{_OBSERVATION_BASIS}|直接|临时|手动|盲目|擅自|轻易|再|建议|推荐|尝试|一上来就|生产库|全局|全库|会话级|实例级|"
    r"执行|运行|调用|下发|使用|\bselect\b|\bperform\b|"
    r"在(?:该|本|生产|全局|实例|会话|数据库|库|上|中|级|层面)+|(?:将|把|对)\s*[\x60\"'「]?[a-z][a-z0-9_.]*[\x60\"'」]?\s*(?:的?参数值?)?|\s)*$"
    r"|\b(?:do\s+not|don['’]t|should\s+not|must\s+not|never|avoid|without|no\s+need\s+to)"
    r"(?:\s+(?:ever|directly|manually|temporarily|blindly|run|execute|call|select|perform))*\s*$", re.I | re.ASCII)
_NEGATIVE_RESULT = re.compile(r"(?:解决不了|无济于事|没有用|没用|无效|会放大|(?:后|会导致).{0,18}不再保证)")
_SENTENCE = re.compile(r"[^。;；\n!?！？]+")
_CLAUSE = re.compile(r"[，,（）()—]|但(?:是)?|而是|\b(?:but|instead|then)\b|(?<=[a-z])\.\s+", re.I | re.ASCII)
_NAME = re.compile(r"(?<![a-z0-9_./])(%s)(?![a-z0-9_]|\.[a-z_])" %
                   "|".join(sorted(map(re.escape, KNOWN), key=len, reverse=True)), re.I | re.ASCII)
# 显式调参命令中的任意 snake_case 参数名(覆盖 50 项 NOT_ADVISED 之外的数百个内核参数)
_SET_CONFIG_CALL = re.compile(r"\b(?:pg_catalog\.)?set_config\s*\([^;)]*\)", re.I | re.ASCII)
_MULTILINE_GUC_CMD = re.compile(
    r"\b(?:pg_catalog\.)?set_config\s*\([^;)]*\)|\bALTER\s+SYSTEM\s+SET\s+[^;]+",
    re.I | re.ASCII,
)
_CMD_GUC_PATTERNS = (
    re.compile(r"\bgs_guc\b[^\n;]*?-c\s*['\"]?([a-z][a-z0-9_.]*)\s*=", re.I | re.ASCII),
    re.compile(r"\b(?:ALTER\s+SYSTEM\s+)?SET\s+(?:(?:SESSION|LOCAL)\s+)?"
               r'["\x60]?([a-z][a-z0-9_.]*)["\x60]?\s*(?:=|TO\b)\s*(?=\S)', re.I | re.ASCII),
    re.compile(
        r"\b(?:pg_catalog\.)?set_config\s*\(\s*"
        r"(?:(?P<dq>\$[a-z0-9_]*\$)(?P<p1>[a-z][a-z0-9_.]*)(?P=dq)"
        r"|(?:E?'|[\"'\x60])(?P<p2>[a-z][a-z0-9_.]*)[\"'\x60])\s*,",
        re.I | re.ASCII,
    ),
)
# UPDATE 的 SET 引出表列赋值。只分隔可识别的赋值片段，保留后续语句及右侧函数供参数检查。
_SQL_IDENTIFIER = r'(?:"(?:[^"]|"")+"|\x60(?:[^\x60]|\x60\x60)+\x60|[a-z_][a-z0-9_$]*)'
_SQL_RELATION = _SQL_IDENTIFIER + r"(?:\s*\.\s*" + _SQL_IDENTIFIER + r"){0,2}"
_SQL_ALIAS = r"(?!(?:set|then|and|where|returning|from)\b)" + _SQL_IDENTIFIER
_SQL_SCALAR = r"(?:'(?:''|[^'])*'|[+-]?\d+(?:\.\d+)?|NULL\b|DEFAULT\b|TRUE\b|FALSE\b)"
_UPDATE_COLUMN = re.compile(
    r"(?:\bUPDATE\s+(?:ONLY\s+)?" + _SQL_RELATION + r"(?:\s*\*)?(?:\s+(?:AS\s+)?" + _SQL_ALIAS +
    r")?|\b(?:DO|THEN)\s+UPDATE)\s+SET\s+" + _SQL_IDENTIFIER + r"\s*=(?:\s*" + _SQL_SCALAR + r")?",
    re.I | re.ASCII)

# 常见内核 GUC 前后缀模式:当中文调参句中出现清单外内核参数(如 enable_double_write / wal_level)时同样捕获
_GUC_PREFIXES = (
    "enable_", "wal_", "xlog_", "max_", "min_", "shared_", "work_", "temp_", "vacuum_",
    "autovacuum_", "checkpoint_", "bgwriter_", "synchronous_", "archive_", "log_", "logging_",
    "track_", "audit_", "query_", "statement_", "session_", "lockwait_", "deadlock_", "idle_",
    "tcp_", "ssl_", "password_", "default_", "effective_", "random_", "seq_", "cpu_", "plan_",
    "cursor_", "from_", "join_", "commit_", "full_page_", "thread_pool_", "instr_", "wdr_",
    "asp_", "use_workload_", "resource_track_", "memory_", "cstore_", "ustore_", "undo_",
    "pagewriter_", "double_write", "incremental_checkpoint", "recovery_", "hot_standby",
    "most_available_", "standby_", "replication_", "slot_", "cost_", "maintenance_",
)
_GUC_SUFFIXES = (
    "_timeout", "_mem", "_buffers", "_workers", "_segments", "_size", "_limit", "_delay",
    "_cost", "_ratio", "_level", "_mode", "_count", "_threshold", "_factor", "_interval",
    "_pages", "_age", "_sync", "_connections", "_writes", "_write", "_checkpoint",
)
_SNAKE_IDENT = re.compile(r"(?<![a-z0-9_./])([a-z][a-z0-9]*(?:_[a-z0-9]+)+)(?![a-z0-9_]|\.[a-z_])",
                          re.I | re.ASCII)
_PARAM_LABEL = r"(?:参数(?:值|项)?|配置(?:项|值)?|GUC\b|parameters?\b|settings?\b)"
_PARAM_BEFORE = re.compile(_PARAM_LABEL + r"[\s:：\x60\"'「]*$", re.I | re.ASCII)
_PARAM_AFTER = re.compile(r"^[\s\x60\"'」]*(?:的\s*)?" + _PARAM_LABEL, re.I | re.ASCII)
# 排除明显属于非 GUC 领域词汇(表/列/文件路径/错误码片段等)
_NON_GUC_STOP = frozenset({
    "unique_sql_id", "total_elapse_time", "db_time", "cpu_time", "data_io_time", "net_send_time",
    "lock_wait_time", "query_plan", "n_live_tup", "n_dead_tup", "seq_scan", "idx_scan",
    "last_analyze", "last_vacuum", "last_autovacuum", "last_autoanalyze", "stats_reset",
    "pg_stat_activity", "pg_stat_database", "pg_stat_user_tables", "pg_class", "pg_locks",
    "pg_settings", "pg_thread_wait_status", "statement_history", "session_memory",
    "max_wait_s", "xact_age_s", "total_bytes", "table_bytes", "heap_bytes", "used_mem_mb",
    "used_mem_kb", "root_cause", "root_causes", "kb_ref_id", "kb_conditions", "action_conditions",
    "anti_patterns", "related_runbooks", "dominant_wait_class", "onset_shape", "compat_mode",
    "wait_time_ms", "db_time_ms", "lock_wait_ms", "session_id", "block_sessionid",
    "enable_hypo_index",
})


_TABLE_LEVEL = re.compile(r"表级|ALTER TABLE|这张表|该表", re.I)


def _looks_like_guc(token: str) -> bool:
    low = token.lower()
    if low in _NON_GUC_STOP:
        return False
    if low in KNOWN:
        return True
    return low.startswith(_GUC_PREFIXES) or low.endswith(_GUC_SUFFIXES)


def _positive_change(clause, verb):
    """否定只作用于它所修饰的动作，例如「无需停库即可调大」仍在提出调参。"""
    return not _NEGATES_CHANGE.search(clause[:verb.start()]) and not _NEGATIVE_RESULT.search(clause[verb.end():])


def _split_clauses(sentence: str) -> List[str]:
    """按子句切分，但保护 set_config(...) 函数调用内的括号与逗号不被拆散。"""
    saved: List[str] = []

    def _mask(m: re.Match) -> str:
        saved.append(m.group(0))
        return f"__SET_CONFIG_{len(saved) - 1}__"

    masked = _SET_CONFIG_CALL.sub(_mask, sentence)
    if not saved:
        return _CLAUSE.split(sentence)
    out = []
    for part in _CLAUSE.split(masked):
        for idx, original in enumerate(saved):
            part = part.replace(f"__SET_CONFIG_{idx}__", original)
        out.append(part)
    return out


def _recommended_names(clause: str):
    commands = [m for pat in _CMD_GUC_PATTERNS for m in pat.finditer(clause)]
    for command in commands:
        if _positive_change(clause, command):
            gd = command.groupdict()
            yield (gd.get("p1") or gd.get("p2") or command[1]).lower()
    # 命令中的 SET 已按整条命令的起点核验，避免把被禁止的命令再读成自然语言建议。
    verbs = [v for v in _ADVICE.finditer(clause) if not any(c.start() <= v.start() < c.end() for c in commands)]
    if re.match(r"^\s*[\x60\"']*(?:SHOW|SELECT|INSERT)\s", clause, re.I | re.ASCII):
        # 单纯读数中可能出现 lower 等函数，紧随其后的明确命令或中文调参仍要检查。
        verbs = [v for v in verbs if not v[0].isascii()]
    if not verbs:
        return
    for m in (*_NAME.finditer(clause), *_SNAKE_IDENT.finditer(clause)):
        if any(c.start() <= m.start() < c.end() for c in commands):
            continue
        token = m[1].lower()
        relevant = [v for v in verbs if v.start() <= m.start() or not v[0].isascii()]
        if not relevant:
            continue
        nearest = min(relevant, key=lambda v: min(abs(v.end() - m.start()), abs(v.start() - m.end())))
        if (_positive_change(clause, nearest) and
                (_looks_like_guc(token) or _PARAM_BEFORE.search(clause[:m.start()]) or _PARAM_AFTER.match(clause[m.end():]))):
            yield token


def without_column_assignments(text: str) -> str:
    """保留字符位置，把 UPDATE 的列赋值头从处置命令语法中分开。"""
    return _UPDATE_COLUMN.sub(lambda m: " " * len(m[0]), text)


def recommendations(text: str) -> List[Tuple[str, str]]:
    """text 里「建议修改某参数」的句子 → [(参数名, 句子)]。

    一句里同时有参数名(已知清单或显式调参命令/内核参数名)与修改动词才算建议;
    真正禁止调参的否定句不算,但「不用重启即可调大 X」这类正向建议不会被误豁免。
    """
    normalized = _MULTILINE_GUC_CMD.sub(lambda m: re.sub(r"\s*\n\s*", " ", m.group(0)), text)
    checked = without_column_assignments(normalized)
    out: List[Tuple[str, str]] = []
    for m in _SENTENCE.finditer(normalized):
        sentence = m.group().strip()
        scope = checked[m.start():m.end()]
        names = dict.fromkeys(name for clause in _split_clauses(scope) for name in _recommended_names(clause))
        out.extend((name, sentence) for name in names)
    return out


def violations(text: str) -> List[Tuple[str, str, str]]:
    """不合规的参数建议 → [(参数名, 句子, 原因)]:清单外的参数,或清单内但没按本类写法写。"""
    out: List[Tuple[str, str, str]] = []
    for name, sentence in recommendations(text):
        if name.startswith("autovacuum_") and _TABLE_LEVEL.search(sentence):
            continue                     # autovacuum 的表级存储参数:只动这张表,属 B 类(应用 DBA 的范围)
        cat = CATEGORY.get(name)
        if cat is None:
            out.append((name, sentence, "不在允许清单里(诊断可以读它,不作为建议)"))
        elif not MARKERS[cat].search(sentence):
            out.append((name, sentence, "%s 类参数要写明%s" % (cat, MARKER_TEXT[cat])))
    return out
