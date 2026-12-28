"""按命中条目逐项检查采用、动作禁忌及其区分证据。"""
from __future__ import annotations

import re
from typing import Mapping

from ..kb import supersede, versions
from . import action_policy, precedent_scope
from ..kb.text import normalize, query_tokens
from .grounding import _in_window, app_target_matches_session, entries, item_text, resolve_action_issue, resolve_action_root

HIGH_SCORE_PRECEDENT = 0.45
# 先例没写能逐项核对的鉴别特征时,区别说明至少要与先例标题 / 主因有这么多个相同的二字片段,才算针对这条先例写的
MIN_SHARED_BIGRAMS = 3
_NEG = r"(?:不应该?|不要|不宜|不可|不能|不得|不必|不建议|禁止|严禁|切勿|避免|无需|无须|拒绝|没有?|未曾|并未|勿|未|不)"
_SPLIT = re.compile(r"[。，；,;！!？?\n]|但(?:是)?|然而|而是|随后|然后|改为")
_VERBS = {
    "终止": r"终止|终结|结束|中止|断开|切断|强杀|杀掉|杀死|干掉|踢掉|踢出|掐断|断掉|关闭|关掉|停掉|kill|terminate",
    "回收": r"回收|归还",
    "回滚": r"回滚|rollback",
    "调大": r"调大|调高|增大|增高|提高|增加|上调|扩大|升高|加大|扩容",
    "调小": r"调小|调低|减小|降低|减少|下调|缩小|缩减",
    "调整": r"调整|修改|更改|改动|设置",
    "重启": r"重启|重新启动|restart",
    "删除": r"删除|移除|删掉|drop",
    "全量清理": r"vacuum\s+full",
}
_NOISE = re.compile(r"严禁|禁止|不要|不建议|切勿|避免|不得|不可|不应|直接|盲目|立即|随意|强制|执行|建议")
_SESSION = re.compile(
    r"后端(?:进程|线程|会话)?|后台(?:进程|线程)|(?<!审批)(?<!流程)进程|(?<!应用)线程|"
    r"会话|连接(?!池)|session_?id|session|backend_pid|backend|thread_id|lwtid|\bpid\b|\bthread\b",
    re.I | re.ASCII,
)
# 「清理」可以以日志为对象。只有实际处置的是会话/后端，才与终止会话具有同样的后果。
_SESSION_END = re.compile(
    _VERBS["终止"] + r"|清理掉?|清掉|清除|回收掉?|释放|(?<!误)杀(?=\s*(?:会话|进程|线程|连接|后端|根|阻塞|持锁|\d))",
    re.I,
)
_HARD_KILL_VERB = re.compile(r"强杀|杀掉|杀死|干掉|踢掉|踢出|掐断|kill|terminate|(?<!误)杀", re.I)
_DB_ACTOR = re.compile(r"数据库(?:侧|里|中|端)|服务端|(?:由|请|让)\s*(?:值班\s*)?(?:dba|运维|管理员)", re.I)
_APP_ACTOR = re.compile(r"应用(?:侧|端|方|组|负责人)?|连接池", re.I)
_APP_FAIL_SHIFT = re.compile(r"无法|不能|无响应|未响应|失败|超时|处理不了|失效|通知|告知|打招呼")
_DBA_DISPOSE = re.compile(
    r"DBA\s*(?:直接|强行|人工|手工)?(?:处置|处理|清理)(?:该|根|阻塞|持锁|异常|目标|\d+|\s)*(?:会话|进程|连接|后端)"
    r"|\bpg_(?:terminate|cancel)_backend\s*\("
    r"|\balter\s+system\s+kill\s+session\b",
    re.I,
)
_SESSION_QUALIFIER = re.compile(
    r"(?:掉|掉了|数据库(?:侧|端|里|中)?|库里|服务端|后台|后端|进程|异常|目标|相应|对应|指定|该|这个|这条|上述|当前|"
    r"残留|失效|业务|根|阻塞|阻塞源|空闲|持锁|故障|无响应|已经?核对(?:身份)?|已确认|直接|强行|强制|立即|人工|手工|"
    r"号|编号|pid|sessionid|为|[=:：#/]|\d+|的|[（(][^）)]{1,24}[）)]|"
    r"the|stuck|blocking|idle|root|\s)*",
    re.I,
)
_SESSION_SUFFIX = re.compile(
    r"(?:\s*(?:号|编号|为|[=:：#/]|pid|sessionid|\d+|[（(][^）)]{1,24}[）)]|"
    r"上|给|直接|强制|强行|安全|立即|立刻|马上|人工|手工|执行|进行|做|"
    r"由\s*(?:值班\s*)?(?:dba|运维|管理员)|请\s*(?:值班\s*)?(?:dba|运维|管理员)))*\s*",
    re.I,
)
_SESSION_ARTIFACT = re.compile(r"\s*(?:号?\s*[=:：#]?\s*\d+)?\s*(?:的\s*)?"
                               r"(?:过期|异常|运行|历史|采样|跟踪|诊断|临时|执行)*"
                               r"(?:日志|记录|文件|快照|缓存|指标|统计|列表|报告)")
_NO_APPROVAL = re.compile(
    r"(?:无需|无须|不必|不用|不需要|不经(?:过)?|未经(?:过)?|没有(?:经过)?|没经过|没走|不走|未走|省去|省略|略过|缺乏|缺少|"
    r"跳过|绕过|免除|免去?|不等|不待|未获(?:得)?|未取得|没拿到|未拿到|正在|等待|尚待|有待|边等|在等)"
    r"[^，,。；;]{0,8}(?:变更)?(?:审批|工单|流程|业务(?:方)?(?:确认|同意|批准|授权|许可)|获准|获批)"
    r"|(?:无|待)\s*(?:任何|相关|正式)?(?:变更|业务(?:方)?)?(?:审批|确认|工单|授权|许可)"
    r"|(?:审批|申请|工单)[（(\s]*(?:前|中|流程中|待批|待审|未决|挂起|被(?:拒|驳回|否决|退回)|未予?(?:通过|批准|同意)|"
    r"(?:尚|仍|还)?(?:未|没)(?:有)?(?:通过|完成|同意|批准|获批|落[地实]|下来)|不通过|不同意|不批准|驳回|否决)"
    r"|业务(?:方)?(?:不同意|拒绝|未同意|未批准|驳回|否决|不予批准)"
    r"|(?:事后|后续|先.{0,6}后)(?:补|再走|再补)?(?:审批|确认|报备|工单)"
    r"|(?:未|不|没)获(?:准|批)"
)
_COST_ONLY_CONFIRM = re.compile(
    r"业务(?:方)?确认(?:(?![、，,；;。]|同意|批准|许可|授权|可(?:以)?断开|(?:并且?|且)评估).){0,30}?"
    r"(?:代价|影响|后果|风险|成本)"
)
_APP_POOL_VERB = re.compile(r"回收掉?|归还|释放|关闭|清理掉?|清掉", re.I)
_DB_TARGET_QUAL = re.compile(r"数据库|库里|服务端|后台|后端", re.I)
_SESSION_TO_CONN = re.compile(
    r"[\s=:：#/\d]*(?:对应的?|的)?(?:异常|空闲|持锁|阻塞|故障|该|这[个条]?|上述|应用(?:侧|端)?|连接池(?:中|里)?)*连接(?!池)",
    re.I,
)


def _parts(value):
    return (value,) if isinstance(value, str) else tuple(value or ())


def _verbs(text):
    return {name for name, pattern in _VERBS.items() if re.search(pattern, text, re.I)}


def _negated(clause, position):
    prefix = clause[max(0, position - 48):position]
    if re.search(r"(?:不是不|并非不|不能不|不得不|不可不)(?:去|把|将|首选|优先|数据库|侧|端|直接|强行|强制|立即|由|请|dba|\s)*$", prefix, re.I):
        return False
    negations = list(re.finditer(_NEG, prefix))
    if not negations:
        return False
    between = prefix[negations[-1].end():]
    return not re.sub(r"直接|立即|盲目|强行|强制|随意|自行|贸然|手工|人工|首选|优先(?:选择|采用|考虑)?|数据库|运维|异常|阻塞|会话|后端|进程|"
                      r"再|去|让|把|将|由|请|从|在|侧|里|[a-z_0-9=]+|\s", "", between)


def _is_app_only_conn(before, verb_text, obj_text, qualifier="", after_obj=""):
    if _HARD_KILL_VERB.fullmatch(verb_text) or _DB_TARGET_QUAL.search(qualifier):
        return False
    is_conn = bool(re.fullmatch(r"连接", obj_text))
    is_sess_conn = (bool(re.fullmatch(r"会话", obj_text))
                    and bool(_APP_POOL_VERB.fullmatch(verb_text))
                    and bool(_SESSION_TO_CONN.match(after_obj)))
    if not (is_conn or is_sess_conn):
        return False
    actors = list(_APP_ACTOR.finditer(before))
    if not actors:
        return False
    after_app = before[actors[-1].end():]
    return not _DB_ACTOR.search(after_app) and not _APP_FAIL_SHIFT.search(after_app)


def _ends_session(clause):
    for m in _DBA_DISPOSE.finditer(clause):
        if not _negated(clause, m.start()):
            return True
    for verb in _SESSION_END.finditer(clause):
        before, after = clause[:verb.start()], clause[verb.end():]
        if _negated(clause, verb.start()):
            continue
        for obj in _SESSION.finditer(after):
            qual, tail = after[:obj.start()], after[obj.end():]
            if _SESSION_QUALIFIER.fullmatch(qual) and not _SESSION_ARTIFACT.match(tail):
                if not _is_app_only_conn(before, verb.group(), obj.group(), qual, tail):
                    return True
        for obj in _SESSION.finditer(before):
            if _SESSION_SUFFIX.fullmatch(before[obj.end():]):
                qual = before[max(0, obj.start() - 12):obj.start()]
                if not _is_app_only_conn(before[:obj.start()], verb.group(), obj.group(), qual):
                    return True
    return False


def _clause_hits(anti, clause):
    verbs = _verbs(anti)
    if _SESSION.search(anti) and ("终止" in verbs or _ends_session(_NOISE.sub("", anti))):
        return _ends_session(clause)
    if verbs:
        for verb in verbs:
            pattern = "|".join((_VERBS["调整"], _VERBS["调大"], _VERBS["调小"])) if verb == "调整" else _VERBS[verb]
            if not any(not _negated(clause, m.start()) for m in re.finditer(pattern, clause, re.I)):
                continue
            if verb == "回收" and _SESSION.search(anti):
                return bool(_SESSION.search(clause))
            if verb == "回滚" and "事务" in anti:
                return "事务" in clause or "rollback" in clause
            if verb == "全量清理":
                return True
            operands = re.findall(r"[a-z][a-z0-9_]+", re.sub(_VERBS[verb], "", anti))
            if operands:
                return all(re.search(r"(?<![a-z0-9_])" + re.escape(x) + r"(?![a-z0-9_])", clause) for x in operands)
            obj_tokens = set(query_tokens(_NOISE.sub("", re.sub(_VERBS[verb], "", anti))))
            if obj_tokens and obj_tokens & set(query_tokens(clause)):
                return True
        return False
    needle = _NOISE.sub("", anti).strip()
    if not needle:
        return False
    pos = clause.find(needle)
    if pos >= 0:
        return not _negated(clause, pos)
    tokens = set(query_tokens(needle))
    return (len(tokens) >= 2 and len(tokens & set(query_tokens(clause))) / len(tokens) >= 0.7
            and not re.search(_NEG, clause))


def _action_matches(instruction, action):
    return any(_clause_hits(normalize(instruction), normalize(clause)) for clause in _SPLIT.split(action) if clause.strip())


def _prohibition(clause):
    if re.search(r"禁止|严禁|不得|不可|不能|不宜|不应|不建议|不允许|不要|切勿|避免", clause):
        return True
    return any(_negated(clause, m.start()) for pattern in _VERBS.values()
               for m in re.finditer(pattern, clause, re.I))


def _required_operations(body):
    """有明确操作且无待核前提的强制条文，必须落实到实际建议。"""
    for clause in _SPLIT.split(body):
        if re.search(r"如果|若|仅当|除非|前提|满足.{0,16}时", clause):
            continue
        if not re.search(r"必须|务必|须先|需先|应当", clause) or _prohibition(clause):
            continue
        if _required_kind(clause) and not re.search(r"或者|或是|二选一|择一", clause):
            yield clause


# 在区分条件与实测值之间检查方向；只复述先例的适用条件是正证。
# v1.7.3 rc5:会话状态两侧补同义写法(「事务中空闲」「active 会话」「状态为 active」),说明里不必非写成 state=active
_IDLE = r"idle in transaction|事务[内中]空闲|空闲事务"
_ACTIVE = (r"state\s*=\s*active|活跃执行|正在执行|会话活跃|(?<![a-z_])active(?![a-z_])\s*(?:的\s*)?(?:会话|状态|事务)"
           r"|(?:状态|处于)\s*(?:为|是)?\s*active(?![a-z_])")
_OPPOSITES = (
    (_IDLE, _ACTIVE),
    (r"业务高峰|业务峰值|高峰期", r"停机(?:维护)?窗|维护时段|业务低峰|非业务高峰"),
    (r"主库|primary", r"备库|standby"),
    (r"全表扫描|seq scan", r"索引扫描|index scan"),
)
# 实例级的两侧读数(v1.7.3 rc5):先例本案写了一侧(「阻塞链三层」「等 DDL」「对象锁」),本次台账里有另一侧的实测
# (「等锁会话 0 个」「近 24 小时 DDL 0 项」「tuple 锁」),说明里也写了另一侧,就算反证。这几组只作反证途径,
# 不让先例变成「可核对」(不据此要求相反实测)。(甲, 乙, 乙优先):乙优先的组,同一分句先认乙(否定写法里含甲的名词)。
_NONE = r"(?:没有|并无|无|未见|未发现|未出现|不存在|不涉及)"
_LEDGER_DIMS = (
    (r"阻塞链|锁等待|等锁|锁排队|等待会话|acquire lock|block_sessionid",
     _NONE + r"[^,;。]{0,8}?(?:锁等待|等锁|阻塞)|(?:锁等待|等锁)(?:的)?(?:会话)?(?:数)?\s*(?:为|是|=|:)?\s*0(?![\d.])"
     r"|waiters\s*=\s*0(?![\d.])", True),
    (r"(?<![a-z])ddl(?![a-z])|accessexclusivelock|create or replace",
     _NONE + r"[^,;。]{0,8}?(?<![a-z])ddl(?![a-z])"
     r"|(?<![a-z])ddl(?![a-z])\s*(?:条数|变更|操作|语句)?\s*(?:为|是|=|:)?\s*0(?![\d.])", True),
    (r"transactionid|(?<![a-z])tuple(?![a-z])|行锁|行级锁",
     r"accessexclusivelock|对象锁|表级锁|表锁|8 级锁|event\s*(?:=|为)\s*object", False),
    # 有没有事务中空闲(「无长事务/空闲事务」「IIT 0」);与上面 _OPPOSITES 的空闲 / 活跃是两回事
    (_IDLE,
     _NONE + r"[^,;。]{0,8}?(?:" + _IDLE + r")"
     r"|(?:(?<![a-z])iit(?![a-z])|" + _IDLE + r")(?:的)?(?:会话)?(?:数)?\s*(?:为|是|=|:)?\s*0(?![\d.])", True),
)
_CLAUSE = re.compile(r"[。;,!?\n|]")
_HYPOTHETICAL = re.compile(r"^\s*(?:若|如果|假如|倘若|如)")
_PROPERTY = re.compile(r"(?<![a-z0-9_])([a-z][a-z0-9_.]*)\s*=\s*([a-z0-9_.-]+)")
# 区分证据常写成对照(「与「某案」(S3-…)区分:那一案……;本案……」),分句点到别的案例就转到「别案」,点到本案转回来
_OTHER_CASE = re.compile(r"那一?[案例]|另一[案例]|[「『][^」』]+[」』]|(?<![a-z0-9])s[1-4]-\d{8}|与[^,:;。]{0,60}区分")
_THIS_CASE = re.compile(r"本案|本例|这一案|此案")
_SENTENCE = re.compile(r"[。;]")
_SUBCLAUSE = re.compile(r"[,:、]")


def _contradicts(condition, fact, reason, own_sides=None):
    for pair in _OPPOSITES:
        for expected, actual in (pair, pair[::-1]):
            if re.search(expected, condition) and re.search(actual, fact) and re.search(actual, reason):
                return True
    observed = dict(_PROPERTY.findall(fact))
    for key, expected in _PROPERTY.findall(condition):
        actual = observed.get(key)
        if actual and actual != expected and (key, actual) in _PROPERTY.findall(reason):
            return True
    # 实例级两侧读数只给案例先例用(own_sides 由 _case_refuted 传入);规范条目与对照写法照旧不按它比
    return any(_opposite_side(dim, side, fact) and _opposite_side(dim, side, reason)
               for dim, side in (own_sides or {}).items())


def _clause_side(clause, dim):
    """一个分句落在第 dim 组的哪一侧(0 甲 / 1 乙 / None 没说或两侧都说)。"""
    first, second, second_first = _LEDGER_DIMS[dim]
    hit_second = bool(re.search(second, clause))
    if second_first and hit_second:
        return 1
    hit_first = bool(re.search(first, clause))
    if hit_first and hit_second:
        return None
    return 0 if hit_first else 1 if hit_second else None


def _sides_of(clauses, dim):
    return {s for c in clauses if not _HYPOTHETICAL.match(c) for s in [_clause_side(c, dim)] if s is not None}


def _own_sides(record):
    """先例本案在各组上的一侧。先看区分证据开头说本案关键读数的段落(不是「- 与……区分」的列表项),
    那里只说了一侧就按它;没说的再按列表项里说本案的分句(假设句不算)多数定,两侧一样多就不按这一组比。
    没写区分证据的按标题。"""
    text = str(record.get("distinguishing_evidence") or "")
    lead = [normalize(line) for line in text.splitlines() if line.strip() and not line.lstrip().startswith(("-", "*"))]
    lead_clauses = [c for line in lead for c in _CLAUSE.split(line)] or _CLAUSE.split(normalize(str(record.get("title") or "")))
    listed = [c for line in text.splitlines() if line.lstrip().startswith(("-", "*")) for c in _own_clauses(line)]
    out = {}
    for dim in range(len(_LEDGER_DIMS)):
        sides = _sides_of(lead_clauses, dim)
        if len(sides) == 1:
            out[dim] = sides.pop()
        elif not sides:
            votes = [s for c in listed if not _HYPOTHETICAL.match(c) for s in [_clause_side(c, dim)] if s is not None]
            if votes and votes.count(0) != votes.count(1):
                out[dim] = 0 if votes.count(0) > votes.count(1) else 1
    return out


def _opposite_side(dim, side, text):
    return (1 - side) in _sides_of(_CLAUSE.split(text), dim)


def _condition(record):
    notes = [record.get(k) for k in ("distinguishing_evidence", "title", "rule", "historical_observation")]
    notes.extend(_parts(record.get("anti_patterns")))
    return normalize(" ".join(str(n) for n in notes if n))


def _related(rows, roots):
    """引用的实测里与根因对象有关的(实测或根因没标对象的照收)。"""
    objects = {o for it in roots for o in it.objects}
    return [row for row in rows if not (row.objects and objects and not objects.intersection(row.objects))]


def _fact(row):
    return normalize(f"{item_text(row)} {row.metric}={row.value}")


def _refuted(record, rows, reason, roots, own_sides=None):
    if not rows or not reason:
        return False
    condition = _condition(record)
    for row in _related(rows, roots):
        if _contradicts(condition, _fact(row), normalize(reason), own_sides):
            return True
    return False


def _own_clauses(text):
    """区分证据里说本案的分句(已归一)。逐行看:分句点了别的案例(那一案、「标题」、案例号、与…区分)就转到别案,
    点了本案转回来,都没点的承接同一行上一个分句。归属拿不准的不算本案的,宁可走放宽,也不让反证无从下手。"""
    own = []
    for line in str(text or "").splitlines():
        about_this = True
        for sentence in _SENTENCE.split(normalize(line)):
            for clause in _SUBCLAUSE.split(sentence):
                if _OTHER_CASE.search(clause):
                    about_this = False
                elif _THIS_CASE.search(clause):
                    about_this = True
                if about_this:
                    own.append(clause)
    return own


def _checkable(record):
    """先例的区分证据里有没有本案能逐项核对的特征:四组对立状态词之一,或「参数=值」。
    只看 distinguishing_evidence(区分证据):标题、原案现场里顺带出现的「业务高峰」「空闲事务」这类词不是鉴别条件,
    按它们要求相反实测就没法反证(v1.7.3 rc2 小批量)。区分证据里描述被对照的别案的分句也不算:那一案是空闲事务、
    本次实测也是空闲事务,恰好说明本次不是这条先例,却拿不出与之相反的实测(v1.7.3 rc3 小批量)。"""
    return any(_PROPERTY.search(c) or any(re.search(p, c) for pair in _OPPOSITES for p in pair)
               for c in _own_clauses(record.get("distinguishing_evidence")))


def _bigrams(text):
    s = re.sub(r"[\W_]+", "", normalize(str(text or "")))
    return {s[i:i + 2] for i in range(len(s) - 1)}


def _addresses(record, reason):
    """区别说明确实是针对这条先例写的(防「先例不适用」这类空话和照抄的占位符):与先例标题 / 主因有足够多相同的二字片段。"""
    names = " ".join(str(record.get(k) or "") for k in ("title", "primary_factor", "summary"))
    return len(_bigrams(names) & _bigrams(reason)) >= MIN_SHARED_BIGRAMS


def _ledger_refuted(record, rows, reason, roots):
    """只按实例级两侧读数(_LEDGER_DIMS)在整本台账里找反证:这几组是实例层面的事实(有没有锁等待、有没有 DDL、
    等的是行锁还是对象锁),哪条实测说的都算;会话状态这类针对具体会话的,仍只认所引的实测。"""
    sides = _own_sides(record)
    if not sides:
        return False
    said = normalize(reason)
    return any(_opposite_side(dim, side, _fact(row)) and _opposite_side(dim, side, said)
               for row in _related(rows, roots) for dim, side in sides.items())


def _dimension_measured(record, rows):
    """区分证据里本案可核对的那一项(对立状态词的那一组、「参数=值」的参数),本次台账里有没有同类实测(哪一侧都算)。"""
    facts = [_fact(row) for row in rows]
    for clause in _own_clauses(record.get("distinguishing_evidence")):
        for pair in _OPPOSITES:
            if any(re.search(p, clause) for p in pair) and any(re.search(p, f) for f in facts for p in pair):
                return True
        keys = {key for key, _ in _PROPERTY.findall(clause)}
        if keys and any(key in keys for f in facts for key, _ in _PROPERTY.findall(f)):
            return True
    return False


def _case_refuted(case, kb, refs, roots, measured=(), anchored=False):
    """案例先例是否已被本次实测反证。

    1. 有与先例条件相反的实测(原规则):实测取 rejected_precedent_evidence_ids,没单列就取根因所引的实测;
       区别写在 not_adopted_reason 或 precedent_note 都认(v1.7.3 rc5)。
    2. 实例级的两侧读数(v1.7.3 rc5,_LEDGER_DIMS):先例本案是「有阻塞链 / 有 DDL / 对象锁」一侧,
       本次台账里任一实测是另一侧(等锁会话 0、DDL 0 项、tuple 锁),说明里也写了,就算反证。
    3. 其余按「针对这条先例写的区别说明 + 与根因相关的实测」放行(_addresses),以下情形除外:
       区分证据里写了可核对特征(对立状态词或「参数=值」)、本次台账里又确有同类实测、而且这次没有采用任何先例 ——
       这时只认 1、2。可核对特征本次根本没取数(锁冲突场景里复制槽的 active = f)时无从反证,按 3;
       已采用了一条先例(anchored)的,其余先例按 3(v1.7.3 rc5 小批量:采用了对的案例,仍被同类先例卡住)。
    规范条目不走这里。"""
    reason = "；".join(filter(None, (kb.not_adopted_reason, kb.precedent_note)))
    if _refuted(case, refs or roots, reason, roots, own_sides=_own_sides(case)):
        return True
    if reason and _ledger_refuted(case, measured, reason, roots):
        return True
    if _checkable(case) and not anchored and _dimension_measured(case, measured):
        return False
    return bool(reason) and bool(_related(refs or roots, roots)) and _addresses(case, reason)


def resolve_reference(ref_id, ledger, catalog, group=None):
    """只接受实有编号、登记别名或唯一短案例号。"""
    groups = [ledger.kb_hits.get(group, ())] if group else ledger.kb_hits.values()
    hits = {p["id"]: p for rows in groups for p in rows if isinstance(p, Mapping) and p.get("id")}
    entry = catalog.by_id().get(ref_id) if catalog else None
    wanted = {"rules": "norm", "precedents": "case"}.get(group)
    hit = hits.get(ref_id) or {}
    if (entry and (entry.archived or (wanted and entry.type != wanted))) or hit.get("archived") or hit.get("status") in ("archived", "superseded", "deprecated"):
        return None, None
    if re.fullmatch(r"S[1-4]-\d{8}", ref_id):
        long_ids = {key for key in hits if key.startswith(ref_id + "-")}
        if catalog:
            long_ids.update(e.id for e in catalog.entries if e.type == "case" and e.id.startswith(ref_id + "-"))
        if len(long_ids) > 1:
            return None, None
        if long_ids:
            key = long_ids.pop()
            return (catalog.by_id().get(key) if catalog else None), hits.get(key) or hits.get(ref_id)
    return entry, hits.get(ref_id)


def canonical_id(ref_id, ledger, catalog, group=None):
    entry, hit = resolve_reference(ref_id, ledger, catalog, group)
    return entry.id if entry else (hit or {}).get("id", "")


def _source(hit, cat):
    entry = cat.by_id().get(hit.get("id")) if cat is not None else None
    if entry is None:
        return hit
    meta = entry.meta or {}
    return {**hit, **meta, "type": entry.type, "title": entry.title, "summary": entry.summary, "verification": entry.verification or hit.get("verification"),
            "archived": entry.archived, "distinguishing_evidence": (meta.get("sections") or {}).get("区分证据")
            or hit.get("distinguishing_evidence")}


def _applicable(row, env_version, today):
    if row.get("archived") or row.get("superseded_by") or supersede.fully_superseded(row) or row.get("status") in ("archived", "superseded", "deprecated"):
        return False
    if row.get("expires_at") and str(row["expires_at"])[:10] < today:
        return False
    return not (env_version and row.get("versions") and
                versions.judge(dict(row), {"version": env_version}).state == versions.NOT_APPLICABLE)


def _mandatory(row):
    if str(row.get("severity") or "").lower() in ("warn", "warning", "info"):
        return False
    strengths = " ".join(str(row.get(k) or "") for k in ("severity", "verification")).strip()
    if re.search(r"强制|必须|严禁|\b(?:error|must|mandatory|critical|high)\b", strengths, re.I):
        return True
    if re.match(r"^GS-[A-Z]+-\d+", str(row.get("id") or ""), re.I) and not str(row.get("severity") or "").strip():
        return True
    return bool(re.search(r"必须|严禁|不得|强制|不直接", str(row.get("rule") or row.get("title") or "")))


def _required_kind(clause):
    if re.search(r"合批|合并.{0,6}(?:提交|小事务)|批量提交", clause):
        return "合并小事务"
    if re.search(r"应用|连接池", clause) and re.search(r"回收|回滚|收短|归还|释放|结束.{0,4}事务", clause):
        return "应用侧处理"
    kinds = action_policy.text_operations(clause)
    return next(iter(kinds)) if len(kinds) == 1 else ""


def _app_first(body):
    return bool(re.search(r"(?:先|优先|首选|第一).*?(?:应用|连接池)|(?:应用侧|连接池).*?(?:优先|先行)", body)
                and re.search(r"回收|归还|回滚|释放|事务边界|收短事务|缩短事务", body))


def _prior_app_action(judgment, index, ledger):
    end = judgment.actions[index]
    roots = judgment.confirmed_root_causes()
    def subject(action):
        if judgment.status == "issues_found":
            return resolve_action_issue(action, judgment.health_issues)
        return resolve_action_root(action, roots, ledger)
    root = subject(end)
    if root is None:
        return False
    return any(a.kind == "应用侧处理" and a.executor == "应用侧" and a.approval in ("不需要", action_policy.GRANTED)
               and app_target_matches_session(a, end, root, ledger)
               and subject(a) == root for a in judgment.actions[:index])


def _app_failed(ledger, target):
    # 分支自报不能替代同一目标的应用回收结果。
    branch_items = [e for branch in ledger.branches for e in branch.evidence]
    for row in ledger.items:
        if (row.kind == "measured" and row.confirmed and row.metric == "connection_reclaim_failed"
                and row.value is True and target in {action_policy.session_id(o) for o in row.objects}
                and (not ledger.eval_window or row.ts and _in_window(row.ts, ledger.eval_window))
                and not any(e.source == row.source and e.metric == row.metric and e.objects == row.objects
                            and e.value == row.value for e in branch_items)):
            return True
    return False


def _decision_conflict(clause, row, judgment, index, ledger):
    act = judgment.actions[index]
    if (act.kind == "结束会话" and _SESSION.search(clause) and
            (_ends_session(_NOISE.sub("", clause)) or "终止" in _verbs(clause))):
        conditional = re.search(r"直接|首选|优先|首要|第一选择", clause)
        if not conditional or re.search(r"任何情况|一律|绝不允许", clause):
            return True
        return not _fallback_allowed(row, judgment, index, ledger)
    prohibited = action_policy.text_operations(_NOISE.sub("", clause))
    if act.kind in prohibited and act.kind != "调参数":
        return True
    if act.kind == "调参数" and "调参数" in prohibited:
        param = action_policy.parameter_name(act.target)
        if param and re.search(r"(?<![a-z0-9_])" + re.escape(param) + r"(?![a-z0-9_])", clause, re.I):
            if not (_verbs(clause) & {"调大", "调小"}) or not (_verbs(act.text) & {"调大", "调小"}):
                return True
    return _action_matches(clause, "。".join((act.text, act.verify, act.rollback)))


def _fallback_allowed(row, judgment, index, ledger):
    act = judgment.actions[index]
    if (act.executor != "DBA" or act.approval != action_policy.GRANTED or
            not _prior_app_action(judgment, index, ledger)):
        return False
    terms = "。".join((str(row.get("rule") or row.get("title") or ""),
                       *map(str, _parts(row.get("action_conditions")))))
    if re.search(r"(?:应用|回收|连接池).{0,18}(?:无响应|未响应|失败|未生效|无法|处理不了|超时)", terms):
        return _app_failed(ledger, action_policy.session_id(act.target))
    return True


def action_sources(action, kb_adoption, ledger, catalog, env_version="", today=""):
    """取该项实际采用且现行的处置原文，禁忌、标识和检索分数不能作为正面依据。"""
    ids = dict.fromkeys((getattr(action, "kb_ref_id", ""), *kb_adoption.adopted_rule_ids, *kb_adoption.matched_ids()))
    out = []
    for ref in filter(None, ids):
        entry, hit = resolve_reference(ref, ledger, catalog)
        row = _source({**(hit or {}), "id": entry.id} if entry else hit or {}, catalog)
        kind = (entry.type if entry else row.get("type") or row.get("kind") or
                next((t for g, t in (("rules", "norm"), ("precedents", "case"), ("runbooks", "runbook"))
                      if hit in ledger.kb_hits.get(g, ())), ""))
        if (kind not in ("norm", "rule", "runbook", "case") or row.get("docset")
                or not _applicable(row, env_version, today)):
            continue
        applies = row.get("applies") or {}
        bound = (applies.get("versions") if isinstance(applies, Mapping) else None) or row.get("versions")
        if bound and (not env_version or versions.version_matches(bound, env_version) is not True):
            continue
        if kind == "case" and (row.get("conclusion") or row.get("verification")) != "已确认":
            continue
        sections = row.get("sections") or {}
        parts = [row.get(k) for k in ("rule", "action", "title", "summary")]
        if isinstance(sections, Mapping):
            parts.extend(sections.get(k) for k in ("处置", "操作步骤", "处置步骤", "适用场景"))
        for part in parts:
            for word in re.split(r"[。；;，,\n]", str(part or "")):
                if word.strip() and not _prohibition(word):
                    out.append(word.strip())
    return tuple(dict.fromkeys(out))


NOT_ADOPTED_RULE = "gate4.precedent_not_adopted"
NOT_ADOPTED_MESSAGE = ("请采用先例 %s，或在 not_adopted_reason 说明区别并在 rejected_precedent_evidence_ids 引用实测编号"
                       "（几条先例都不采用时逐条写「先例编号：先例是……；本次实测……（E 编号）」）")
_NOT_ADOPTED_ID = re.compile(r"^请采用先例 (\S+?)，")
KEY_READING_HINT = "；该先例的关键读数：%s——说明里写本次对应读数的另一侧（E 编号）"
KEY_READING_MAX = 90


def _key_reading(case):
    """先例区分证据开头说本案关键读数的那一段(不是「- 与……区分」列表项),退回时提示模型核对哪条读数。"""
    for line in str(case.get("distinguishing_evidence") or "").splitlines():
        text = re.sub(r"^\s*关键读数(?:是)?\s*[:：]\s*", "", line.strip())
        if text and not line.lstrip().startswith(("-", "*")):
            return text if len(text) <= KEY_READING_MAX else text[:KEY_READING_MAX] + "…"
    return ""


def not_adopted_message(pid, case):
    key = _key_reading(case)
    return NOT_ADOPTED_MESSAGE % pid + (KEY_READING_HINT % key if key else "")


def pending_precedents(violations):
    """退回项里还要求采用或反证的先例编号(收口时据此把它们记成「关系尚未核清」,见 submission.precedent_waiver)。"""
    return tuple(dict.fromkeys(m.group(1) for v in violations if v.rule == NOT_ADOPTED_RULE
                               for m in [_NOT_ADOPTED_ID.match(v.message)] if m))


def _high_score(case):
    try:
        return case.get("conclusion") == "已确认" and float(case.get("score") or 0) >= HIGH_SCORE_PRECEDENT
    except (TypeError, ValueError):
        return False


def adoption_errors(ledger, judgment, cat, env_version, today):
    kb = judgment.kb_adoption
    if kb.precedent_matched and not kb.precedent_id:
        yield "kb_adoption.precedent_id", "gate4.precedent_id", "匹配先例时必须给出真实的案例编号"
    if not kb.precedent_matched and kb.adopted_precedent_ids:
        yield "kb_adoption.adopted_precedent_ids", "gate4.precedent_id", "补充采用的案例与未匹配先例的声明矛盾"
    if not kb.precedent_matched and not kb.precedent_note:
        yield "kb_adoption.precedent_note", "gate4.precedent_note", "请交代先例的核对结果"
    refs = entries(kb.rejected_precedent_evidence_ids, ledger)
    if len(refs) != len(set(kb.rejected_precedent_evidence_ids)):
        yield "kb_adoption.rejected_precedent_evidence_ids", "gate4.refutation", "反证必须全部来自已确认的实测记录"
        refs = []
    roots = entries([eid for r in judgment.confirmed_root_causes() for eid in r.evidence_ids], ledger)
    for hit in ledger.kb_hits.get("rules", ()):
        if not isinstance(hit, Mapping):
            continue
        row = _source(hit, cat)
        rid = row.get("id")
        if not rid or not _applicable(row, env_version, today) or not _mandatory(row):
            continue
        if _refuted(row, refs, kb.not_adopted_reason, roots):
            continue
        if rid not in kb.adopted_rule_ids:
            yield "kb_adoption.adopted_rule_ids", "gate4.rule_not_adopted", f"请采用规范 {rid} 或以实测说明不适用"
        body = str(row.get("rule") or row.get("title") or "")
        yield from _rule_operations(rid, row, body, judgment, ledger)
    yield from _case_errors(ledger, judgment, cat, env_version, today, refs, roots)


def _rule_operations(rid, row, body, judgment, ledger):
    forbidden = [c for c in _SPLIT.split(body) if _prohibition(c)]
    if judgment.status == "confirmed":
        for required in _required_operations(body):
            kind = _required_kind(required)
            if not any(a.kind == kind and (kind != "应用侧处理" or a.executor == "应用侧")
                       for a in judgment.actions):
                yield "actions", "gate4.rule_not_followed", f"建议缺少规范 {rid} 明确要求的操作：{required}"
    for i, act in enumerate(judgment.actions):
        if act.kind == "结束会话" and _app_first(body) and not _fallback_allowed(row, judgment, i, ledger):
            yield f"actions[{i}].kind", "gate4.rule_conflict", f"处置顺序或应用侧前提不符合规范 {rid}"
        elif any(_decision_conflict(c, row, judgment, i, ledger) for c in forbidden):
            yield f"actions[{i}].kind", "gate4.rule_conflict", f"建议与已命中规范 {rid} 的禁止条款相抵触"


def _case_errors(ledger, judgment, cat, env_version, today, refs, roots):
    from ..triage.knowledge import lock_comparisons

    kb = judgment.kb_adoption
    cases = {p["id"]: p for p in ledger.kb_hits.get("precedents", ()) if isinstance(p, Mapping) and p.get("id")}
    matched = {canonical_id(pid, ledger, cat, "precedents") for pid in kb.matched_ids()}
    matched.discard("")
    for pid in matched:
        cases.setdefault(pid, {"id": pid})
    direct = entries([eid for r in judgment.confirmed_root_causes() for eid in r.confirm_check.chain_closed_ids], ledger)
    contradicted = {row["case_id"] for row in lock_comparisons(direct, cases.values(), ledger, cat)}
    if refs and matched and not (set(cases) - matched):
        yield "kb_adoption.rejected_precedent_evidence_ids", "gate4.refutation", "同一先例不能同时采用和证伪"
    measured = [row for row in ledger.items if row.kind == "measured" and row.confirmed]
    anchored = bool(matched)
    waived = {canonical_id(pid, ledger, cat, "precedents") or pid for pid in kb.unresolved_precedent_ids}
    scope = precedent_scope.lazy_scope(ledger, cat)      # 本次台账与问题说到的类别(v1.7.7)
    for pid, hit in cases.items():
        case = _source(hit, cat)
        adopted = canonical_id(pid, ledger, cat, "precedents") in matched
        if not _applicable(case, env_version, today):
            if adopted:
                yield "kb_adoption.precedent_id", "gate4.inapplicable", f"先例 {pid} 不适用于当前环境"
            continue
        if adopted and pid in contradicted:
            yield "kb_adoption.precedent_matched", "gate4.refutation", f"先例 {pid} 的根会话状态与本次实测相反，请作为对照"
        if not adopted and not _high_score(case):
            continue
        refuted = not adopted and _case_refuted(case, kb, refs, roots, measured, anchored)
        if not adopted and not refuted and pid not in waived and not precedent_scope.out_of_scope(case, scope(), cat):
            yield "kb_adoption.not_adopted_reason", "gate4.precedent_not_adopted", not_adopted_message(pid, case)
        for i, act in enumerate(judgment.actions):
            if refuted:
                continue
            conditions = "。".join(map(str, _parts(case.get("action_conditions"))))
            if (act.kind == "结束会话" and _app_first(conditions) and not _fallback_allowed(case, judgment, i, ledger)
                    or any(_decision_conflict(anti, case, judgment, i, ledger)
                           for anti in _parts(case.get("anti_patterns")) if anti)):
                yield f"actions[{i}].text", "gate4.anti_pattern", f"建议触犯先例 {pid} 的禁忌，请核对区分证据"
