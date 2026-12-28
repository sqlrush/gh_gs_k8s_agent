"""核对判断与其所引实测记录的对象、量纲和因果证据。"""
from __future__ import annotations

import re
from datetime import time as clock_time
from decimal import Decimal
from typing import Mapping

from ..env_profile.expectations import timeout_setting
from ..kb.text import normalize
from ..timeline import parse_ts
from ..triage.candidates import historical_question, lock_question_text
from ..triage import idle_txn
from ..triage.time_model import TIMEOUT_METRICS
from . import (action_policy, condition_rows, config_cause, cumulative_scope, paramchange, period_match, persistent_state,
               readings, saturation)
from .claim_support import SQL_ID_NAME as _SQL_ID_NAME, pair_modes as _pair_modes, sql_id_named as _sql_id_named
from .ledger import EvidenceItem, EvidenceLedger
from .lock_scope import (
    QUALIFIED_TABLE as _TABLE, ROW_LOCK as _ROW_LOCK, TABLE_LOCK as _TABLE_LOCK, TYPED_ID as _TYPED_ID,
    identities_from_text as _identities_from_text, object_identities as _identities, object_names,
    session_targets as _session_targets, supports_lock_claim, supports_row_lock_claim, unsupported_table_lock_count,
    waiter_review_rows,
)
from .schema import ActionItem, RootCause

_IDENTIFIER = re.compile(r'(?<![a-z0-9_$])(?:' + _TABLE + r'|(?:pid|sql_id|会话号?|进程号)\s*[=:：]?\s*\d+(?![\d.]|\s*(?:个|条|[%％]|毫秒|秒|分钟|小时|等待|超时|被阻塞)))', re.I)
_NUM = r'\d+(?:,\d{3})*(?:\.\d+)?'
_AMOUNT = re.compile(r'(?<![a-z0-9_.])(' + _NUM + r')\s*(毫秒/秒|ms/s(?![a-z])|毫秒|分钟|小时|秒|ms\b|s(?![a-z])|%|个|条|行|次|页|字节|[kmgt]?b(?![a-z]))', re.I | re.ASCII)
_NUMBER = re.compile(r'(?<![a-z0-9_])' + _NUM + r'(?![a-z0-9_])', re.I)
_REFERENCE = re.compile(r'(?<![a-zA-Z0-9_])E[1-9]\d*(?![a-zA-Z0-9_])')
_KB_CODE = re.compile(r'(?<![a-z0-9_])(?:GS-[A-Z]+-\d+|S[1-4]-\d{8}(?:-[\w-]+)?|KD-\d{4}|P[012])', re.ASCII)
_DURATION = {"毫秒": 1, "ms": 1, "秒": 1000, "s": 1000, "分钟": 60000, "小时": 3600000}
_SIZE = {"字节": 1, "b": 1, "kb": 1024, "mb": 1024**2, "gb": 1024**3, "tb": 1024**4}
_LOCK = re.compile(r'阻塞|持锁|等锁|锁等待|排队|挡住|lock|block|waiter', re.I)
_SCAN = re.compile(r'扫描|索引|查询|执行计划|读盘|落盘|\bselect\b|seq scan|index scan|sort', re.I)
_LINK = re.compile(r'阻塞|排队|等待|挡住|持锁|落盘|扫描|耗时|突增|导致|引发|致使|造成|超时|拖慢|回收受阻|blocked|scan|waiter|spill|timeout', re.I)
_TIME = re.compile(r'\d{1,2}:\d{2}|持续|时段|同时|实时|采样|拐点|窗口|快照|当时|同期|发版前后|\d\s*(?:ms|s\b|秒|分钟|小时)', re.I)
# 根因中的具体机制需要同类实测；环境、应用及 SQL 的一般说明不作为异常信号。
_MECHANISMS = (
    (r"磁盘.{0,5}(?:满|耗尽|不足)|空间耗尽", r"磁盘|可用空间|disk|free_bytes"),
    (r"死元组|表膨胀", r"死元组|膨胀|dead_tup|bloat"),
    (r"统计信息(?:过期|陈旧|失真)", r"统计信息|上次收集|last_analyze|reltuples"),
    (r"索引(?:缺失|缺少)|缺(?:少)?索引|无索引", r"无索引|没有.{0,10}索引|缺.{0,8}索引|索引缺|仅有.{0,15}索引|无可用索引|已核对索引目录"),
    (r"(?:锁住|阻塞|挡住)(?:整张表|整个表|全表)(?:的)?(?:更新|写入)?", r"表级排他锁|AccessExclusiveLock|阻塞全表写入"),
    (r"全表扫描", r"全表扫描|顺序扫描|seq(?:uential)?\s*scan"),
    (r"网络抖动|网络丢包|网络延迟|tcp\s*重传", r"网络|丢包|重传|net_time|tcp"),
    (r"cpu.{0,4}(?:饱和|打满|耗尽)", r"cpu|处理器"),
    (r"内存.{0,4}(?:不足|耗尽)|内存压力", r"内存|oom|memory"),
    (r"连接池.{0,4}(?:满|耗尽)", r"连接池|pool"),
    (r"(?:rpc|远程调用|外部接口).{0,12}(?:超时|失败)", r"(?:rpc|远程调用|外部接口).{0,12}(?:超时|失败|timeout|failed)"),
)
_LOCK_MODE = re.compile(r"\b(?:Access(?:Share|Exclusive)|Row(?:Share|Exclusive)|Share(?:UpdateExclusive|RowExclusive)?|Exclusive)Lock\b", re.I)
_NEGATIVE = re.compile(r"(?:未发现|未见|不存在|没有|无|未|并非|排除|不是)\s*(?:任何|发生|明显|出现|正在|造成)?")
_PLACEHOLDER = re.compile(r'<[^<>]{1,100}>')
_EMPTY_DETAIL = re.compile(r'[.。…—\-]+|待(?:填(?:写)?|补充|核实|定)|略|同上|N/?A|TODO|TBD', re.I)
_SPECULATION = re.compile(
    r'候选(?:原因|根因)|(?:可能|可疑)(?:的)?(?:原因|根因)|可能性包括|以下几种可能|可能有以下几点|'
    r'(?<!不)可能(?:是|为|由|因|存在)|(?:不能|无法|难以|不)排除|疑似|怀疑|猜测|推测|'
    r'(?:大概|估计|多半)(?:是|由)|大概率|或许|也许|很可能|尚不确定.{0,12}可能|'
    r'(?:原因|根因)(?:尚未确定|不确定|可能|疑为)|\b(?:possibly|suspected|might be)\b', re.I)


def strings(value, path=""):
    if isinstance(value, str):
        yield path, value
    elif isinstance(value, Mapping):
        for key, part in value.items():
            yield from strings(part, f"{path}.{key}" if path else key)
    elif isinstance(value, (tuple, list)):
        for i, part in enumerate(value):
            yield from strings(part, f"{path}[{i}]")


def prose_errors(judgment, ledger):
    data = judgment.to_dict()
    for key in ("investigation_trace", "followups"):
        data.pop(key, None)
    if data.get("root_causes"):
        data.pop("root_cause", None)
    by_id = ledger.by_id()
    # 潜在根因(v1.6.1)本身就是尚未确证的原因,根因字段里的「可能 / 疑似」措辞放行;处置与其余字段照旧拦。
    potential = judgment.status == "potential"
    for field, text in strings(data):
        if field.startswith("actions[") and field.endswith(".note"):
            continue  # 候选的补充说明由提交入口单独核对字段矛盾。
        claims = re.sub(r"(?:无法|不能|无需|不再)(?:推测|猜测|判断)(?:根因|原因)?", "", text)
        if potential and field.startswith(("root_causes", "root_cause")):
            claims = ""
        if field == "kb_adoption.defect_verdict":
            claims = ""   # 「疑似 KD-xxx」是已知缺陷归因的规定写法,由 defect_claim 按版本与鉴别读数核对(v1.7.3)
        if _SPECULATION.search(claims):
            yield field, "gate1.no_candidate_list", "描述含有未确证原因，请只保留已核实的事实"
        if _PLACEHOLDER.search(text) or _EMPTY_DETAIL.fullmatch(text.strip()):
            yield field, "gate1.placeholder", "请用本次证据替换判断模板中的占位符"
        if field.startswith("actions") and re.search(r"(?:逐一|轮流|依次|逐个)(?:尝试|试)", text):
            yield field, "gate3.alternatives", "请针对实测根因选择处置，存在取舍时交代适用条件"
        if any(eid not in by_id for eid in _REFERENCE.findall(text)):
            yield field, "gate2.measured_only", "文字中引用了台账不存在的证据编号"


def recorded_summary(item):
    """同一数值字段统一用于核验与写作，兼容旧台账中的建档连接措辞。超时配置几项见 time_model.TIMEOUT_METRICS(v1.7.2 rc9)。"""
    if (item.source == "env.profile" and item.metric in TIMEOUT_METRICS
            and isinstance(item.value, (int, float))):
        return timeout_setting(item.metric.removesuffix("_seconds"), item.value,
                              connection=item.summary.startswith("当前连接配置"))
    return item.summary


def item_text(item):
    parts = [recorded_summary(item), item.metric, *item.objects, item.ts]
    if item.value is not None:
        parts.append(str(item.value))
    if item.baseline is not None:
        parts.append(str(item.baseline))
    if item.contribution_pct is not None:
        parts.append(f"{item.contribution_pct}%")
    return " ".join(parts)


def mentions(text, obj):
    """只在标识符边界匹配，避免会话号前缀、同名但不同模式的表混淆。"""
    if not obj:
        return False
    return bool(re.search(r"(?<![a-z0-9_$.])" + re.escape(normalize(obj)) + r"(?![a-z0-9_$])", normalize(text)))


def identifiers(text):
    return [normalize(m.group()) for m in _IDENTIFIER.finditer(text)]


def names_object(name, facts):
    if mentions(facts, name):
        return True
    sql = _SQL_ID_NAME.fullmatch(name.strip())
    if sql:
        return _sql_id_named(sql[1], facts)
    match = re.fullmatch(r"(pid|会话号?|进程号)\s*[=:：]?\s*(\d+)", name, re.I)
    if match:
        return bool(re.search(r"(?:pid|会话号?|进程号)\s*[=:：]?\s*" + match[2] + r"(?!\d)", facts, re.I))
    return False


def root_ids(root):
    return set(root.evidence_ids + root.confirm_check.all_ids())


def entries(ids, ledger):
    by_id = ledger.by_id()
    return [by_id[i] for i in dict.fromkeys(ids) if i in by_id and by_id[i].kind == "measured" and by_id[i].confirmed]


def duration_basis(action, ledger):
    """处置耗时的估算只能引用同类操作的实测时长。"""
    duration = action.risk.est_duration if action.risk else ""
    if not duration or not re.search(r"\d", duration):
        return ""
    operations = (r"回滚|rollback", r"建(?:立)?索引|创建索引|create\s+index",
                  r"收集统计|analy[sz]e", r"回收连接|断开(?:连接|会话)|结束会话", r"重启")
    action_text = action.text + " " + action.risk.rollback_cost
    for item in entries(action.evidence_ids, ledger):
        for clause in re.split(r"[；;。\n]", item.summary):
            if not any(re.search(op, action_text, re.I) and re.search(op, clause, re.I) for op in operations):
                continue
            if re.search(r"(?:实际|实测|曾|上次|历史|演练|同类).{0,60}?(?:耗时|用时|历时)\s*(?:为|约)?\s*"
                         + re.escape(duration) + r"(?![\d.])", clause):
                return clause.strip()
    return ""


# 对象前后的类别词(v1.7.2 rc7):「<库名> 库」「库 <库名>」「<应用名> 应用」里起区分作用的是名字本身。
OBJECT_KIND_WORDS = ("数据库", "库", "模式", "表空间", "表", "视图", "物化视图", "索引", "序列", "函数", "存储过程",
                     "应用", "应用程序", "实例", "账号", "账户", "用户", "角色", "会话", "进程", "连接", "复制槽", "节点")
_KIND_WORD = "|".join(sorted((re.escape(w) for w in OBJECT_KIND_WORDS), key=len, reverse=True))
_KIND_AROUND = re.compile(r"^\s*(?:" + _KIND_WORD + r")?\s*[`「'\"]?(.*?)[`」'\"]?\s*(?:" + _KIND_WORD + r")?\s*$")
ANCHOR_MIN_CHARS = 2              # 去掉类别词后短于这个就不用(不放宽成任意匹配)
_BARE_ANCHOR = re.compile(r"[a-z0-9_$][a-z0-9_$.\-]*", re.I)


def _bare_anchor(part):
    """去掉前后类别词与引号后的名字;剩下的不是一个标识符形状的名字(空、过短、带空白或中文)时返回空串。"""
    bare = _KIND_AROUND.match(part)[1].strip()
    if bare == part or len(bare) < ANCHOR_MIN_CHARS or not _BARE_ANCHOR.fullmatch(bare):
        return ""
    return bare


def anchor_names(text):
    """根因所指对象 → 比对用的锚点(元组)。有 pid / sql_id / 模式.表 这类明确标识时只用它们;
    否则按「/、，,|」分段,每段原样一个,去掉前后类别词后是标识符形状的名字时再加一个(「<库名> 库」→ <库名>)。"""
    explicit = identifiers(text or "")
    if explicit:
        return tuple(explicit)
    out = []
    for part in (p.strip() for p in re.split(r'[/、，,|]', text or "") if p.strip()):
        out += [part, _bare_anchor(part)]
    return tuple(dict.fromkeys(a for a in out if a))


def _anchors(root):
    return list(anchor_names(root.primary_object or root.title))


def object_values(objects):
    """对象里「列=值」串拆出的值(不含列名,不含原串);供对象核对拿值来配。"""
    originals = {str(o) for o in objects or ()}
    return tuple(n for n in object_names(objects) if "=" not in n and n not in originals)


def _value_matches(anchor, objects):
    """锚点与「列=值」对象的值相配:值与锚点相同,或值在锚点里按标识符边界出现(名字只是另一个名字的前缀时不算)。"""
    key = normalize(anchor)
    return any(normalize(v) == key or mentions(anchor, v) for v in object_values(objects))


def _bare_table(name, rows):
    matches = {obj.lower() for it in rows for obj in it.objects
               if re.fullmatch(_TABLE, obj, re.I) and obj.rsplit(".", 1)[1].lower() == name.lower()}
    return len(matches) == 1


_TARGET_WORD = re.compile(r"(?:pid|session_?id|unique_sql_id|sql_id|语句号|进程号|会话号)\s*[=:：#]?\s*\d+|"
                          r"[a-z0-9_$][a-z0-9_$.-]*|[\u3400-\u9fff]+|\S", re.I)
_TARGET_CONTEXT = (
    (r"阻塞链|阻塞源|持锁方|等待方|锁等待", r"阻塞|持锁|挡住|等锁|waiter|block"),
    (r"(?:持锁|空闲|当前|异常)?事务(?:边界|状态)?", r"事务|transaction"),
    (r"(?:根|持锁|阻塞源|等待方)?会话", r"会话|session|\bpid\b"),
)
_COLUMN = r"[a-z_][a-z0-9_$]*"
_INDEX_COLUMNS = re.compile(r"(?P<table>" + _TABLE + r")\s*\(\s*(?P<columns>" + _COLUMN +
                            r"(?:\s*,\s*" + _COLUMN + r")*)\s*\)", re.I | re.ASCII)
_ORDERED_KEY = _COLUMN + r"(?:\s+(?:asc|desc))?"
_INDEX_SUBJECT = r"(?:建议|评估)?(?:为|在|对)\s*(?P<table>" + _TABLE + r")\s*"
_INDEX_CREATE = r"(?:增加|新?建(?:立)?|创建)"
_INDEX_PROPOSAL = _INDEX_SUBJECT + r"(?:表上|上)?\s*(?:评估)?" + _INDEX_CREATE + r"\s*"
_INDEX_KEYS = r"\(\s*(?P<columns>" + _ORDERED_KEY + r"(?:\s*,\s*" + _ORDERED_KEY + r")*)\s*\)"
_INDEX_NAME = r"(?:联合|复合|组合)?索引"
PROPOSED_INDEX = re.compile(_INDEX_PROPOSAL + _INDEX_KEYS + r"\s*" + _INDEX_NAME, re.I | re.ASCII)
_INDEX_THEN_KEYS = re.compile(_INDEX_PROPOSAL + _INDEX_NAME + r"\s*" + _INDEX_KEYS, re.I | re.ASCII)
_KEYS_THEN_CREATE = re.compile(_INDEX_SUBJECT + r"在\s*" + _INDEX_KEYS + r"\s*上\s*" + _INDEX_CREATE + _INDEX_NAME,
                               re.I | re.ASCII)
_LISTED_INDEX = re.compile(r"(?:为|在)\s*(?P<table>" + _TABLE + r")\s*的\s*(?P<columns>" + _COLUMN +
                           r"(?:\s*[、,]\s*" + _COLUMN + r")*)\s*(?:建立|创建)(?:复合|联合)?索引", re.I | re.ASCII)


def proposed_indexes(text):
    patterns = (PROPOSED_INDEX, _INDEX_THEN_KEYS, _KEYS_THEN_CREATE, _LISTED_INDEX)
    return (match for pattern in patterns for match in pattern.finditer(text))


_INDEX_KEY_POSITION = _COLUMN + r"\s*为(?:前导|第[一二三四五六七八九十]+)列"
_DESCRIBED_INDEX = re.compile(r"(?P<table>" + _TABLE + r")\s*(?:表)?上(?:建立|创建|补建)以\s*"
                              r"(?P<keys>" + _INDEX_KEY_POSITION + r"(?:[、,，]\s*" + _INDEX_KEY_POSITION +
                              r")*)的(?:复合|联合)?索引", re.I | re.ASCII)
_PLAN_KEYS = re.compile(r"(?:Sort Key|Filter|Index Cond|Recheck Cond|排序键|过滤条件)\s*[:：]\s*([^\n。]+)", re.I)
_APP_TXN_TARGET = re.compile(r"(?P<app>[a-z][a-z0-9_-]*)\s+执行\s+(?P<verb>update|insert\s+into|delete\s+from)"
                             r"\s+(?P<table>" + _TABLE + r")\s*的事务", re.I | re.ASCII)


def _index_plan_keys(plan, qualifiers):
    from ..sqlqualify import _tokens

    found = set()
    keywords = {"asc", "desc", "nulls", "first", "last", "and", "or", "not", "is", "null"}
    for expr in _PLAN_KEYS.findall(plan.split("已核对索引目录", 1)[0]):
        terms = [(kind, value.lower() if kind == "ident" else value.strip('"'))
                 for kind, value in _tokens(expr) if kind not in ("ws", "lcomment", "bcomment")]
        for i, (kind, name) in enumerate(terms):
            if kind not in ("ident", "qident") or kind == "ident" and name in keywords:
                continue
            if i + 1 < len(terms) and terms[i + 1][1] in ("(", "."):
                continue
            if i and terms[i - 1][1] == ":":
                continue
            if i and terms[i - 1][1] == ".":
                qualifier = terms[i - 2][1] if i >= 2 else ""
                if i >= 4 and terms[i - 3][1] == ".":
                    qualifier = terms[i - 4][1] + "." + qualifier
                if qualifier not in qualifiers:
                    continue
            found.add(name)
    return found


def _index_columns_observed(spec, rows):
    """只取同表计划的排序或过滤列。另一张表的列以及字符串常量不能作证。"""
    table = spec["table"].lower()
    columns = {s.lower().split()[0] for s in re.split(r"[,、]", spec["columns"])}
    relation = re.compile(r"\bfrom\s+" + re.escape(table) +
                          r"(?:\s+(?:as\s+)?(?P<alias>" + _COLUMN +
                          r"))?\s*(?=\b(?:where|order|group|limit|having|offset)\b|$)",
                          re.I | re.ASCII)
    for row in rows:
        if row.source != "sqltune.plan" or table not in {obj.lower() for obj in row.objects}:
            continue
        sql, sep, plan = row.summary.partition("。")
        bound = relation.search(sql)
        if not sep or not bound or len(re.findall(r"\b(?:from|join|select)\b", sql, re.I)) != 2:
            continue
        qualifiers = {table, table.rpartition(".")[2], (bound["alias"] or "").lower()}
        if columns <= _index_plan_keys(plan, qualifiers):
            return True
    return False


def _target_word_supported(word, rows, facts):
    if names_object(word, facts) or _bare_table(word, rows):
        return True
    identities = _identities_from_text(word)
    if identities:
        return any(identities <= _identities(row) for row in rows)
    return any(re.fullmatch(r"的?(?:" + label + r")", word)
               and re.search(observed, facts, re.I) for label, observed in _TARGET_CONTEXT)


def supports_action_target(target, rows):
    """逐个核对复合目标。阻塞链等现场角色可与实测应用/会话并列。"""
    if not target:
        return True
    if not supports_lock_claim(target, rows):
        return False
    for lock in (_ROW_LOCK, _TABLE_LOCK):
        target = lock.sub(lambda match: match["table"] or "", target).strip()
    if not target:
        return True
    application = _APP_TXN_TARGET.fullmatch(target.strip())
    if application:
        sql = application["verb"] + r"\s+" + re.escape(application["table"]) + r"(?![a-z0-9_$.])"
        return any(row.source == "triage.lock_chain" and application["app"] in row.objects
                   and application["table"] in row.objects and re.search(sql, row.summary, re.I) for row in rows)
    if re.match(r"\s*" + _TABLE + r"\s*\(", target, re.I):
        spec = _INDEX_COLUMNS.fullmatch(target.strip())
        return bool(spec and _index_columns_observed(spec, rows))
    parts = [part.strip() for part in re.split(r"[/、，,|]", target) if part.strip()]
    facts = " ".join(item_text(row) for row in rows)
    return bool(parts) and all(names_object(part, facts) or
                               all(_target_word_supported(word, rows, facts) for word in _TARGET_WORD.findall(part))
                               for part in parts)


def _supports_object(root, rows):
    facts = " ".join(item_text(it) for it in rows)
    for obj in _anchors(root):
        if names_object(obj, facts) or _bare_table(obj, rows):
            return True
        # 首诊锁链以纯数字保存会话号，以原始应用名、表名保存其他对象；白名单取数的「列=值」串拆开后拿值再配。
        for it in rows:
            if _value_matches(obj, it.objects) or any(mentions(obj, name) for name in object_names(it.objects) if name):
                return True
    return False


def supports_root_object(root, rows):
    """根因所指对象是否出现在给定实测记录里(潜在根因的对象核对也用这一条)。"""
    return _supports_object(root, rows)


def _associated(root, row, witnesses):
    # 同名表上可能同时有多个会话或语句；不能通过表名给另一操作借用处置依据。
    root_keys = _identities_from_text(root.primary_object)
    if not root_keys:
        root_keys = {key for w in witnesses if w.id in root.confirm_check.chain_closed_ids for key in _identities(w)}
    keys = _identities(row)
    for kind in ("pid", "sql"):
        expected = {value for typ, value in root_keys if typ == kind}
        actual = {value for typ, value in keys if typ == kind}
        if expected and actual and expected.isdisjoint(actual):
            return False
    if _supports_object(root, [row]):
        return True
    return any(keys.intersection(_identities(w)) for w in witnesses if _supports_object(root, [w]))


# 白名单取数实测的 category 记成「白名单条目 #<编号> <条目名>」(common/skillrecord/whitelist.py)。条目名是取数来源、
# 不是库对象:说法里写「白名单条目 #8021（ext.seq_order_id_a1b2c3）实测……」时不当成没依据的对象(v1.7.8)
_WL_ENTRY_CATEGORY = re.compile(r"白名单条目 #\d+ (\S+)")


def _entry_names(rows):
    """所引实测里白名单取数的条目名(小写)。"""
    return {m.group(1).lower() for it in rows for m in [_WL_ENTRY_CATEGORY.match(getattr(it, "category", "") or "")]
            if m}


def _named_facts(text, rows, environment=""):
    facts = " ".join(item_text(i) for i in rows)
    entries = _entry_names(rows)
    for obj in identifiers(text):
        if names_object(obj, facts) or obj.lower() in entries:
            continue
        if re.search(r"(?:排序规则|lc_collate)\s*[=:：为]?\s*[\x60「']?" + re.escape(obj) +
                     r"(?![a-z0-9_.])", environment, re.I):
            continue
        number = re.fullmatch(r"(?:pid|会话号?|进程号)\s*[=:：]?\s*(\d+)", obj)
        if number and any(number[1] in object_names(it.objects) for it in rows):
            continue
        return obj
    for obj in re.findall(r"(?:应用(?:名)?|application_name|app_name)\s*[=：:]?\s*[`「]?([a-z][\w.-]*[-_][\w.-]+)", text, re.I | re.ASCII):
        if not mentions(facts, obj):
            return obj
    return ""


_IDENTITY_METRIC = re.compile(r"(?:^|_)(?:pid|oid|id|sessionid)$|^root_session$", re.I)
# 发现类条目的读数按字符串记账:整体是一个数(千分位、科学计数也算)时按数字认量级(v1.7.3)
_NUMERIC_TEXT = re.compile(r"[+-]?(?:\d{1,3}(?:,\d{3})+|\d+)(?:\.\d+)?(?:e[+-]?\d+)?", re.I)


def _text_number(value):
    text = value.strip() if isinstance(value, str) else ""
    return float(text.replace(",", "")) if _NUMERIC_TEXT.fullmatch(text) else 0.0


def _size_proof(it):
    if it.contribution_pct is not None:
        return 0 < it.contribution_pct <= 100
    if isinstance(it.value, (int, float)):
        return it.value > 0 and not _IDENTITY_METRIC.search(it.metric)
    if _text_number(it.value) > 0 and not _IDENTITY_METRIC.search(it.metric):
        return True
    return any(_amount(*m.groups())[1] > 0 for m in _AMOUNT.finditer(normalize(it.summary)))


def _in_window(ts, window):
    if not ts:
        return True
    begin, end = str(window.get("begin") or ""), str(window.get("end") or "")
    dated = [parse_ts(s) for s in (ts, begin, end)]
    if all(dated):
        return dated[1] <= dated[0] <= dated[2]
    try:
        point, start, stop = (clock_time.fromisoformat(str(s).split()[-1]) for s in (ts, begin, end))
        return start <= point <= stop if start <= stop else point >= start or point <= stop
    except (ValueError, IndexError, TypeError):
        return True


def _positive_link(summary):
    for clause in re.split(r"[。，、,；;！!？?]", summary):
        for match in _LINK.finditer(clause):
            if not re.search(_NEGATIVE.pattern + r"$", clause[:match.start()]):
                return True
    return False


def _timely(item, ledger):
    if re.search(r"(?:症状|阻塞|延迟|卡顿).{0,30}(?:早于|先于).{0,18}(?:事务|持锁|变更)", item.summary):
        return False
    times = re.search(r"(?:阻塞|延迟|卡顿|症状)(?:始于|开始于?)\s*(\d\d?:\d\d).{0,42}"
                      r"(?:直到|晚至)\s*(\d\d?:\d\d).{0,8}才", item.summary)
    if times and clock_time.fromisoformat(times[1].zfill(5)) < clock_time.fromisoformat(times[2].zfill(5)):
        return False
    if item.ts:     # 写明起止的时段读数按与窗口重叠判(v1.7.3 rc9,period_match)
        return _in_window(item.ts, ledger.eval_window) or period_match.overlaps(item, ledger.eval_window)
    times = [e["ts"] for e in ledger.timeline if e.get("evidence_id") == item.id and e.get("ts")]
    times.extend(re.findall(r"\b\d{1,2}:\d{2}(?::\d{2})?\b", item.summary))
    if times:
        return any(_in_window(ts, ledger.eval_window) for ts in times)
    return bool(_TIME.search(item.summary))


def _missing_mechanism(text, rows, implied=""):
    """implied:持久状态本身带出的机制(persistent_state.implied_mechanisms,v1.7.7 B),与实测读数一样算有依据。"""
    observed = " ".join((*(item_text(it) for it in rows), implied))
    modes = " ".join((observed, *_pair_modes(rows)))
    # 索引缺失等结论本身带否定，所以只去掉明确排除假设的句子。
    asserted = " ".join(c for c in re.split(r"[。，；,;]", text) if not re.search(r"排除|并非|不是", c))
    for mode in _LOCK_MODE.findall(asserted):
        if not mentions(modes, mode):
            return mode
    states = (r"idle in transaction|事务内空闲|空闲事务", r"state\s*[=:]\s*active|正在执行|活跃执行")
    measured_states = " ".join(it.summary + " " + it.metric + "=" + str(it.value) for it in rows
                               if it.metric.lower() == "state" or "state=" in it.summary.lower())
    for expected, contrary in (states, states[::-1]):
        match = re.search(expected, asserted, re.I)
        if match and re.search(contrary, measured_states, re.I) and not re.search(expected, measured_states, re.I):
            return match.group()
    return next((claim for pattern, witness in _MECHANISMS for claim in re.findall(pattern, asserted, re.I)
                 if not re.search(witness, observed, re.I)), "")


# 问题里否定的说法(「删的时候也没看到锁等待」):不算问到锁
_NO_SIGHT = re.compile(r"(?:没|未|无|不)(?:有|见|看到|看见|发现|出现)?\s*(?:明显的?|任何)?$")


def _asks_lock(question):
    """问题说到了锁等待 / 阻塞这类现象;紧跟在「没看到」「未见」这类否定后面的不算。"""
    for clause in re.split(r"[。，、,；;！!？?\n]", question):
        if any(not _NO_SIGHT.search(clause[:m.start()]) for m in _LOCK.finditer(clause)):
            return True
    return False


def _question_matches(rows, question):
    if not question:
        return True
    sources = {it.source for it in rows}
    if "triage.lock_chain" in sources and not any("plan" in s for s in sources):
        question = lock_question_text(question)
    question_objs = identifiers(question)
    facts = " ".join(item_text(it) for it in rows)
    if question_objs and not any(names_object(obj, facts) for obj in question_objs):
        return False
    if _asks_lock(question) and not _SCAN.search(question):
        return bool(_LOCK.search(facts))
    return True


CROSS_OBJECT = "条件引用了另一个对象的记录"     # 退回说明的开头(v1.7.2 rc7 起后面点名是哪条、对象是什么)
# 退回说明的后半句(v1.7.2 rc9 分开写):确证条件引了别的对象;只在 evidence_ids 里、根因文字又没点到它的对象(混进来的无关记录)
CROSS_CONDITION = "确证条件只引用与根因同一对象的读数，别的对象的读数放进 evidence_ids"
CROSS_CONTEXT = "evidence_ids 里别的对象的读数只放根因文字点到其对象的那几条（参数现值、概况这类出处），与根因无关的去掉"

# 白名单分项悬殊可作因果闭环(v1.7.2 rc7)。关掉时这一条与 rc6 逐字一致;认哪几族、下限多少见 readings.CHAIN_*
SEPARATES_CLOSES_CHAIN = True
CHAIN_MISSING = "需要将该对象和实际症状连起来的实测记录"
# 统计区间覆盖那条路不写进这句(这句会进潜在根因的「还差什么」):台账里真有能确证的分项读数时,退回提示另给现成组合
SEPARATES_MISSING = CHAIN_MISSING + ("（或白名单同一行按原因分项的计数里远多于其余各项、且故障时段内确实主要是它在增长的那一项"
                                     "——同一行前后两次读数之间主要是它在增加，或统计重置就在故障前后——另配一条时间吻合的其他实测）")
SATURATION_CLOSES_CHAIN = True     # 连接上限用满作因果闭环(v1.7.2 rc9,口径见 saturation.py;关掉时与 rc8 一致)
# 事务中空闲按语句归并里占大头、还在新开的那一类作因果闭环(v1.7.3,口径见 triage/idle_txn.py;关掉时与 v1.7.2 一致)
IDLE_LEAD_CLOSES_CHAIN = True


def _separating_link(item, timed, ledger):
    """白名单同一行按原因分项的计数里远多于其余各项的读数,两条路之一算连上了现象:
    统计区间覆盖故障时期(_covered_link),或故障时段内确实主要是它在增长(_grown_link)。"""
    if not (SEPARATES_CLOSES_CHAIN and readings.separates(item)):
        return False
    return _covered_link(item, timed, ledger) or _grown_link(item, timed, ledger)


def _grown_link(item, timed, ledger):
    """故障时段内确实主要是它在增长,另有一条不出自同一次取数、时间吻合的实测。只有一次累计读数(可能是旧账)不算。"""
    window = ledger.eval_window
    return (readings.grew_in_window(item, ledger.items, lambda ts: _in_window(ts, window),
                                    str(window.get("begin") or ""), str(window.get("end") or ""))
            and any(not readings.same_run(item, other) and _timely(other, ledger) for other in timed))


def _covers(item, ledger):
    """统计区间覆盖故障时期、其余各项少到解释不了现象(readings.covers_fault_period)。"""
    return SEPARATES_CLOSES_CHAIN and readings.covers_fault_period(
        item, ledger.items, str(ledger.eval_window.get("begin") or ""), ledger.query_text,
        overall=cumulative_scope.overall_question(ledger.query_text))


def _covered_link(item, timed, ledger):
    """统计区间覆盖故障时期:时间吻合由另一条记录承担 —— 统计重置时刻那条记录(说明统计区间从哪天起),
    或另一次取数的时间吻合实测。问到某一次事件时,一条读数照样包办不了四个条件。
    累计主次已确认(v1.7.7 P3):问的是总体主因(cumulative_scope.overall_question)时,覆盖故障时期的这一行累计分项
    本身就是时段依据(统计起点仍要在台账里,覆盖的判断照旧)。"""
    if not _covers(item, ledger):
        return False
    if any(readings.is_reset_record(other) or (not readings.same_run(item, other) and _timely(other, ledger))
           for other in timed):
        return True
    return cumulative_scope.overall_question(ledger.query_text) and any(readings.same_run(item, o) for o in timed)


def _saturated_link(item, chain, ledger):
    """上限用满(v1.7.2 rc9):同一对象、同一口径的上限与此刻合计两条都在因果闭环里,合计时间吻合、不小于上限。"""
    return SATURATION_CLOSES_CHAIN and saturation.closes(item, chain, ledger.items, lambda usage: _timely(usage, ledger))


def _idle_lead_link(item, chain, ledger):
    """事务中空闲按语句归并(v1.7.3):主次分明那一类的会话数与近 10 分钟新开两条都在因果闭环里(只有概况时是概况那一条)。"""
    return IDLE_LEAD_CLOSES_CHAIN and idle_txn.closes(item, chain, ledger.items)


def _chain_missing(ledger):
    """因果闭环没过时的说明:台账里真有分项悬殊的白名单读数时,才提「分项读数也能连上现象」这条路。"""
    if SEPARATES_CLOSES_CHAIN and any(readings.separates(it) for it in ledger.items):
        return SEPARATES_MISSING
    if SATURATION_CLOSES_CHAIN and saturation.limit_readings(ledger.items):     # 台账里有上限读数时才提(v1.7.2 rc9)
        return CHAIN_MISSING + saturation.LIMIT_MISSING
    return CHAIN_MISSING


def _foreign(root, item, witnesses):
    """别的对象的读数(超时配置另有规矩,不算);确证条件与处置范围(_scope_ids)共用(v1.7.2 rc9 抽出)。"""
    timeout = item.source == "env.profile" and item.metric in TIMEOUT_METRICS
    return (bool(item.objects) and not timeout and not _associated(root, item, witnesses)
            and item.category not in ("time_model", "wait_event"))


def _context_reading(root, item, conditions):
    """只在 evidence_ids 里、根因文字点到了它的对象(参数现值、概况这类出处),不是混进来的无关记录(v1.7.2 rc9)。"""
    text = " ".join((root.title, root.app_view, root.db_mechanism, root.impact, root.mechanism, *root.evidence_points))
    return item not in conditions and any(names_object(name, text) for name in object_names(item.objects) if name)


def proof_errors(root: RootCause, ledger: EvidenceLedger):
    cc = root.confirm_check
    exists = entries(cc.exists_ids, ledger)
    chain = entries(cc.chain_closed_ids, ledger)
    magnitude = entries(cc.magnitude_ids, ledger)
    direct = entries(root.evidence_ids, ledger)
    if (_named_facts(root.primary_object, exists + chain) or not _supports_object(root, exists + chain)
            or not _supports_object(root, direct)):
        yield "primary_object", "所指对象与存在性、因果或直接引用的实测对象不符"
    if not _question_matches(chain + direct, ledger.query_text):
        yield "confirm_check.chain_closed_ids", "实测因果链未关联提问涉及的对象或现象"
    if chain and all(it.source in ("triage.lock_chain", "sqltune.plan") for it in chain):
        window = ledger.eval_window
        begin, end = str(window.get("begin") or ""), str(window.get("end") or "")
        historical = historical_question(ledger.query_text)
        if ((historical and not any(it.ts and all(parse_ts(t) for t in (it.ts, begin, end))
                                    and _in_window(it.ts, window) for it in chain))
                or (window.get("mode") == "window" and begin.isdigit() and end.isdigit())):
            yield "confirm_check.chain_closed_ids", "当前锁链或当前计划不能证明过去故障时段的根因"
    # 持久状态已确认(v1.7.7 B):当次实测取到的结构 / 配置状态本身就是现象的直接机制时,它同时承担量级、因果闭环,
    # 状态持续存在承担时间吻合;问到某一次事件或只问此刻时不认(persistent_state.state_of)
    def held(it):
        return _associated(root, it, direct + exists) and persistent_state.state_of(it, ledger) is not None

    if not any(_size_proof(it) or held(it) for it in magnitude):
        yield "confirm_check.magnitude_ids", "所引实测记录不能证明该原因对问题有量级贡献"
    timed = entries(cc.time_match_ids, ledger)
    if not any(_associated(root, it, direct + exists) and (_positive_link(it.summary) or _separating_link(it, timed, ledger)
                                                           or _saturated_link(it, chain, ledger)
                                                           or _idle_lead_link(it, chain, ledger))
               or held(it) for it in chain):
        yield "confirm_check.chain_closed_ids", _chain_missing(ledger)
    # 统计区间覆盖故障时期的分项读数:统计重置时刻那条记录说明区间从哪天起,替它承担时间吻合(时刻本身早于故障时段)
    covered = any(_associated(root, it, direct + exists) and _covered_link(it, timed, ledger) for it in chain)
    if not (covered or any(held(it) for it in timed + chain) or any(_timely(it, ledger) for it in timed)):
        yield "confirm_check.time_match_ids", "需要表明该现象发生时间或持续区间的实测记录"
    missing = _missing_mechanism("。".join((root.title, root.app_view, root.db_mechanism, root.impact,
                                         *root.evidence_points)), direct + chain,
                                 persistent_state.implied_mechanisms(direct + chain, ledger))
    if missing:
        yield "db_mechanism", f"实测证据没有支持该机制：{missing}"
    # 参数变更作根因(v1.7.0):变更记录与受害对象不是同一对象,三类证据齐了才放行,不齐就点名缺什么
    change = config_cause.link(root, ledger)
    if change.cited and not change.ok:
        yield "confirm_check", change.reason()
    conditions = exists + magnitude + chain + timed
    for it in direct + conditions:
        if it.source == "env.profile" and it.metric in TIMEOUT_METRICS:
            if it in conditions:
                yield "confirm_check", f"{it.id} 是配置上限；存在性、时段、量级和因果链请引用现象本身的实测记录"
            continue
        if it in conditions and condition_rows.is_overview(it):     # 取数概况不是读数(v1.7.3 rc9)
            yield "confirm_check", condition_rows.overview_message(it)
            break
        if (it.id in change.allowed or (covered and readings.is_reset_record(it) and it in timed)
                or _context_reading(root, it, conditions)):       # 根因文字用到的别的对象的读数照退回说明放行(v1.7.2 rc9)
            continue
        if _foreign(root, it, direct + exists + chain):
            yield "confirm_check", "%s（%s 的对象是 %s）：%s" % (
                CROSS_OBJECT, it.id, it.objects[0], CROSS_CONDITION if it in conditions else CROSS_CONTEXT)
            break


def _has_positive_op(pattern: str, text: str) -> bool:
    from .kb_policy import _negated
    clauses = re.split(r"[。；;，,\n]|但(?:是)?|改为", normalize(text))
    return any(not _negated(c, m.start()) for c in clauses for m in re.finditer(pattern, c, re.I))


def resolve_action_root(action: ActionItem, roots, ledger: EvidenceLedger):
    """不改写建议，返回显式指定或实测编号唯一对应的根因。"""
    if action.root_cause_id:
        return next((r for r in roots if r.id == action.root_cause_id), None)
    ids = set(action.evidence_ids)
    if not ids or ids - set(ledger.measured_confirmed_ids()):
        return None
    matches = [r for r in roots if ids <= root_ids(r)]
    return matches[0] if len(matches) == 1 else None


def resolve_action_issue(action, issues):
    ids = set(action.evidence_ids)
    return next((issue for issue in issues if ids and ids <= set(issue.evidence_ids)), None)


def app_target_matches_session(app, end, root, ledger):
    pid = action_policy.session_id(end.target)
    if not pid or not app.target:
        return False
    app_pid = action_policy.session_id(app.target)
    if app_pid:
        return app_pid == pid
    # 连接池或应用名可以与会话号不同，须在同一实测记录中共同出现。
    primary = root.primary_object if isinstance(root, RootCause) else ""
    ids = root_ids(root) if isinstance(root, RootCause) else root.evidence_ids
    return any(_names_blocking_subject(app.target, pid, primary, row) for row in entries(ids, ledger))


def _names_blocking_subject(target, pid, primary, row):
    measured = _session_targets(primary, [row])
    if pid not in measured or not supports_action_target(target, [row]):
        return False
    if target in row.objects:
        return True
    if re.search(r"等待方|被阻塞", target):
        return False
    session_ids = {value for kind, value in _identities_from_text(target) if kind == "pid"}
    names = [word for word in _TARGET_WORD.findall(target) if re.match(r"[a-z_]", word, re.I)
             and not _TYPED_ID.fullmatch(word)]
    return bool(session_ids or names) and session_ids <= measured and all(
        name in row.objects or _bare_table(name, [row]) for name in names)


_REMOTE_CALL = r"(?:外部(?:接口|\s*RPC|调用)|远程调用|\bRPC\b)"


def _observed_call_in_transaction(rows):
    for row in rows:
        for clause in re.split(r"[。；;，,\n]", row.summary):
            if (re.search(r"事务(?:边界)?(?:内|中)", clause) and re.search(_REMOTE_CALL, clause, re.I)
                    and not (_SPECULATION.search(clause) or re.search(r"未见|未查到|未记录|没有|待核|是否", clause))):
                return True
    return False


def _action_mechanism_error(action, rows, kb_sources):
    facts = " ".join(f"{it.source} {it.metric} {it.summary}" for it in rows)
    cited = " ".join(kb_sources) if action.kb_ref_id else ""
    kinds = action_policy.advice_operations(action) | {action.kind}
    # 索引目录的取数(白名单逐行读数里的索引名列、pg_index 的 indis* 状态列)也算索引证据(v1.7.3)
    plan = re.search(r"全表扫描|顺序扫描|seq\s*scan|index\s*scan|索引|执行计划|sqltune.plan|"
                     r"排序|扫描|过滤列|慢查询|\bindex_?(?:name|relname|relid)\b|\bindis[a-z]+\b", facts, re.I)
    stats = re.search(r"统计信息.{0,6}(?:过期|陈旧|失真|缺失|没有)|(?:过期|陈旧|未收集).{0,4}统计|"
                      r"估算.{0,8}偏差|last_analyze|reltuples|stale", facts, re.I)
    if "建索引" in kinds and not plan:
        return "建议的索引处置缺少所挂根因的查询计划、扫描或索引证据"
    if "收集统计信息" in kinds and not (stats or plan and re.search(r"收集统计|更新统计|analyze", cited, re.I)):
        return "建议收集统计信息缺少统计陈旧、基数偏差或相应查询的规范依据"
    if "清理死元组" in kinds and not re.search(r"死元组|dead_tup|bloat|膨胀|vacuum|xid", facts, re.I):
        return "建议清理死元组缺少所挂根因的清理或膨胀证据"
    if "合并小事务" in kinds and not re.search(r"高频|小事务|批量提交|wal|xlog|刷盘|日志同步|提交频次|sql_calls_surge", facts, re.I):
        return "建议合并事务缺少所挂根因的频繁提交或日志同步证据"
    if "改语句" in kinds and not plan and not any(it.category in ("sql", "sql_delta", "topsql") for it in rows):
        return "建议改语句缺少所挂根因的查询证据"
    if (_has_positive_op(_REMOTE_CALL + r".{0,16}?移出(?:数据库)?事务", action.text)
            and not _observed_call_in_transaction(rows)):
        return "把外部调用移出事务需要本次该应用在事务内进行该调用的实测依据"
    if _has_positive_op(r"(?:去掉|删除|移除|移出|精简|裁掉|缩减).{0,24}(?:排序|order\s+by)|"
                        r"(?:排序|order\s+by).{0,16}(?:移除|移出|去掉|删除|精简)", action.text):
        if not re.search(r"\bsort\b|排序|work_mem|落盘|temp", facts, re.I):
            return "建议移除排序键缺少所挂根因的排序或落盘证据"
    return ""


def _parameter_scope(param, rows, sources):
    facts = " ".join(item_text(row) for row in rows)
    if mentions(facts, param):
        return True
    knowledge = " ".join(sources)
    if not mentions(knowledge, param):
        return False
    # 规范提供处置手段，仍须把它和本次根因实测的机制连起来。
    groups = (r"扫描|索引|执行计划|seq scan|random_page_cost|enable_nestloop|报表",
              r"持锁|阻塞|锁等待|锁超时|lock", r"内存|缓存|缓冲|memory",
              r"小事务|提交|日志同步|wal", r"清理|膨胀|死元组|vacuum")
    return any(re.search(p, facts, re.I) and re.search(p, knowledge, re.I) for p in groups)


def _scope_ids(root, ledger):
    """处置能借用的根因证据(v1.7.2 rc9):已确证根因只在 evidence_ids 里的别的对象的读数(参数变更记录除外)不算。"""
    cc = root.confirm_check
    only = entries([i for i in root.evidence_ids if i not in cc.all_ids()], ledger)
    allowed = config_cause.link(root, ledger).allowed if only else ()
    witnesses = entries(root.evidence_ids + cc.exists_ids + cc.chain_closed_ids, ledger)
    return root_ids(root) - {it.id for it in only if it.id not in allowed and _foreign(root, it, witnesses)}


def action_scope_error(action: ActionItem, root: RootCause, ledger: EvidenceLedger, *, kb_sources=(), confirmed=False):
    own = _scope_ids(root, ledger) if confirmed else root_ids(root)
    sources = entries(own, ledger)
    extra = entries(action.evidence_ids or [i for i in root.evidence_ids if i in own], ledger)
    foreign = [it for it in extra if it.id not in own and not _associated(root, it, sources)]
    if not extra or foreign:
        record = next((it.id for it in foreign if paramchange.is_change_record(it)), "")
        return ("建议未引用与所挂根因对应的实测记录" + (
            "：参数变更记录 %s 不在所挂根因的证据里，参数变更引起的问题先把它放进根因证据（见参数变更作根因的写法）" % record
            if record else ""))
    rows, waiter_error = waiter_review_rows(action, root, sources + extra, ledger)
    return waiter_error or _action_object_error(action, rows, root.primary_object, ledger, kb_sources)


def issue_scope_error(action, issues, ledger, kb_sources):
    if resolve_action_issue(action, issues) is None:
        return "建议须引用同一项已确认巡检异常的实测证据"
    return _action_object_error(action, entries(action.evidence_ids, ledger), "", ledger, kb_sources)


def _action_object_error(action, rows, primary_object, ledger, kb_sources):
    mechanism = _action_mechanism_error(action, rows, kb_sources)
    target = _action_target_error(action, rows, primary_object, ledger, kb_sources)
    return "；".join(error for error in (mechanism, target) if error)


def _action_target_error(action, rows, primary_object, ledger, kb_sources):
    facts = " ".join(item_text(it) for it in rows)
    details = " ".join((action.text, action.why, action.verify, action.rollback, action.risk_reason))
    text = re.sub(r"create\s+(?:unique\s+)?index\s+(?:concurrently\s+)?[a-z_][\w$.]*\s+on\b",
                  "建索引于", details, flags=re.I)
    if action.kind == "结束会话":
        pid = action_policy.session_id(action.target)
        if not pid or pid not in _session_targets(primary_object, rows):
            return "结束会话的目标不是根因证据中的会话号"
    if _named_facts(" ".join((text, action.target)), rows):
        return "建议操作的对象与所挂根因的实测对象不符"
    if action.kind == "建索引" or "建索引" in action_policy.text_operations(action.text):
        specs = [m.groupdict() for m in (*_INDEX_COLUMNS.finditer(action.text), *proposed_indexes(action.text))]
        for m in _DESCRIBED_INDEX.finditer(action.text):
            keys = re.findall(r"(" + _COLUMN + r")\s*为", m["keys"], re.I | re.ASCII)
            specs.append({"table": m["table"], "columns": ",".join(keys)})
        if any(not _index_columns_observed(spec, rows) for spec in specs):
            return "索引键须对应同一张表实测计划中的过滤列或排序列"
    for it in ledger.items:
        for obj in it.objects:
            if re.fullmatch(_TABLE, obj, re.I):
                bare = obj.rsplit(".", 1)[-1]
                if mentions(text, bare) and not (mentions(facts, obj) or mentions(facts, bare)):
                    return "建议涉及另一个未关联的表"
    if action.kind == "调参数":
        param = action_policy.parameter_name(action.target)
        if not _parameter_scope(param, rows, kb_sources):
            return ("建议的参数与已确证根因的实测记录及适用知识依据不符：所挂根因的实测里没有出现参数 %s。"
                    "参数变更引起的，把变更记录编号放进根因证据；否则去掉这条调参建议" % param)
    elif not supports_action_target(action.target, rows):
        return "建议的目标对象在根因证据中找不到"
    return ""


def _amount(value, unit):
    n = Decimal(str(value).replace(",", ""))
    unit = unit.lower()
    if unit in _DURATION:
        return "时间", n * _DURATION[unit]
    if unit in _SIZE:
        return "空间", n * _SIZE[unit]
    if unit in ("毫秒/秒", "ms/s"):
        return "毫秒/秒", n
    return unit, n


# 数字与对象的核对拆到 grounding_claims.py(本文件超过 800 行);外部仍按 grounding.<名字> 取用
_MOVED = frozenset({"ungrounded_number", "claim_errors", "sampled_wait_clause", "_wait_times", "_supported_wait",
                    "_WAIT_DURATION", "_metric_amounts", "_query_cap_in_context", "_kb_context", "_root_claim_errors",
                    "_check_numbers"})


def __getattr__(name):
    if name in _MOVED:
        from . import grounding_claims
        return getattr(grounding_claims, name)
    if name == "breakdown_proof":      # 现成组合搬到 proof_combo(v1.7.2 rc9),外部仍按 grounding.breakdown_proof 取用
        from . import proof_combo
        return proof_combo.find_breakdown
    raise AttributeError("module %r has no attribute %r" % (__name__, name))
