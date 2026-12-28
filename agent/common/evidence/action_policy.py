"""用处置字段核对权限。正文只能揭示矛盾，不能证明谁已执行或取得授权。"""
from __future__ import annotations

import re

from .. import guc_policy
from . import action_defaults
from ..kb.text import normalize
from .schema import UNKNOWN_ACTION_FIELD

GRANTED = "需要且已取得"
_TABLE_NAME = r'(?:"[^"]{1,63}"|[a-z_][a-z0-9_$]*)(?:\.(?:"[^"]{1,63}"|[a-z_][a-z0-9_$]*)){0,2}'
_KIND_PATTERNS = {
    # 「补建以 cust_id 为前导列的索引」这类中间夹着列名的(v1.7.7):明确的新建动词放宽到同一分句内
    "建索引": r"(?:建(?:立)?|创建|补(?:建|充)?|新增|添加|建立|重建).{0,14}索引|(?:补建|新建|创建|建立|添加|新增)[^。；;，,\n]{0,30}?索引"
           r"|create\s+(?:unique\s+)?index|reindex\b",
    "收集统计信息": r"(?:重做|重采|收集|采集|更新|刷新|重建|补齐|补采)(?:.{0,8}|(?:表|数据表|关系)?\s*"
                  + _TABLE_NAME + r"\s*(?:表|列)?的?)统计(?:信息)?|\banaly[sz]e\b",
    "合并小事务": r"合批|批量提交|合并.{0,12}(?:事务|提交)|降低提交频次",
    "清理死元组": r"\bvacuum\b|清理死元组",
    "改语句": r"(?:改写|改造|重写|重构|修改|优化|调整).{0,5}(?:业务)?(?:sql|语句|查询)|"
            r"(?:移出|移除|去掉|删除|精简).{0,15}(?:排序|order\s+by)",
}
_OPERATIONS = {name: re.compile(expr, re.I | re.ASCII) for name, expr in _KIND_PATTERNS.items()}
_TIMEOUT_SETTING = re.compile(r"(?:调整|设置|调[高低大小长短]|延长|缩短)(?:该|本|为|数据库|实例|会话|系统|级|的|\s)*"
                             r"(?:事务[/／和或])?(?:锁等待|等锁|空闲事务)(?:时长|超时|时间)?(?:上限|超时值|超时)")
_SESSION_ID = re.compile(r"(?:pid(?:/sessionid)?|session_?id|根会话号?|会话号?|进程号)?"
                         r"\s*[=:：#]?\s*([0-9]+)", re.I)
_PARAM = re.compile(r"[a-z][a-z0-9_]*(?:\.[a-z][a-z0-9_]*)?", re.ASCII)
_APPROVAL = r"(?:审批|批准|同意|授权|许可|放行|获批|获准|批复|业务(?:方)?确认)"
_DENIED = re.compile(r"(?:撤销|撤回|拒绝|[不未没](?:同意|批准|允许|授权)|驳回|否决|退回|不予(?:批准|放行|同意)|未获准|未放行|未获批)")
_PENDING = re.compile(r"尚待|待审|待批|未决|等待(?:回复|审批|批准|确认|签字|批复)|尚未(?:批|获|同意|回复)|"
                      r"(?:申请|审批|工单|批复)(?:中|未下|尚未|还没)|"
                      r"(?:(?:提交|递交|发起|上报|已提|已走).{0,6}(?:申请|审批|工单)|已申请)")
_APPROVAL_WAIVER = re.compile(r"(?:无需|无须|不用|不必|不需(?:要)?|没有|不经|没经|不走|跳过|免去|绕过|省去|缺乏|不等|未走)"
                              r".{0,8}" + _APPROVAL + r"|(?:在无|无)(?:业务|变更)?审批")
# 「已授权只读表」「已授权的表级 SELECT」说的是对象已有权限,不是这项变更已获批(v1.7.7):
# 「已授权 / 已获授权」后面紧跟表、对象、只读、权限这类名词时不算;「已审批」「审批已通过」「已获授权执行」仍算
_GRANTED_OBJECT = r"(?!的?(?:只读|表|对象|视图|模式|schema|列|权限|角色|用户|账号|范围|访问|读|写|SELECT|USAGE))"
_GRANT_CLAIM = re.compile(r"已(?:经)?(?:取得|获得|拿到|完成|通过).{0,6}" + _APPROVAL +
                          r"|(?:审批|申请|工单|业务方?)(?:已经?|获)(?:批|通过|同意|确认)|已(?:经)?(?:批准|同意|获批)"
                          r"|已(?:经)?(?:获)?授权" + _GRANTED_OBJECT + r"|已获(?:批|准)|已(?:经)?审批(?!中|流程)", re.I)
_PASS_AFTER_APPLICATION = re.compile(r"(?:申请|审批|工单).{0,6}(?:并|且|已经?|获)(?:获?通过|批准|同意)|已获批")
_OTHER_SCOPE = re.compile(r"备份|导出|归档|只读|留存|保留.{0,6}(?:连接|会话)|重启连接池|清理日志|"
                          r"(?:应用|版本|代码)(?:上线|发布)|继续(?:等待|观察)|暂停.{0,5}(?:变更|终止)|"
                          r"(?:另|其他|其它)(?:一个|一项|事项|操作|工单|目标)")
_AUTH_STATUS = re.compile(r"(?:审批|批准|授权|许可|批复|工单)(?:已|已经|现已|目前|被|仍|暂)?(?:过期|作废|失效|无效|暂缓|搁置|暂停)|"
                          r"(?:暂缓|搁置|暂停|推迟)(?:本次|此次|变更|业务|其)?(?:审批|批准|授权|批复)|"
                          r"(?:没有|还没|未能|尚未|未)(?:取得|得到|获得|拿到)[^，,。；;]*(?:审批|批准|授权|许可)")
_IDENTITY_ONLY = re.compile(r"业务(?:方|负责人)?(?:只|仅|只需|仅需|先)?(?:确认|核对|核实)"
    r"(?:(?!批准|授权|同意|可以断开).){0,16}(?:会话号|进程号|pid|应用名|身份)"
    r"(?:(?!批准|授权|同意|可以断开).){0,64}(?:后|即可|就可|便可)(?:再)?(?:由)?\s*(?:DBA|运维)?\s*"
    r"(?:人工|手工|直接)?(?:断开|终止|结束|强杀)", re.I)
_CONDITIONAL_BAN = re.compile(r"(?:若|如|在)?(?:未(?:经|获(?:得)?)?|没有).{0,12}(?:审批|批准|同意|授权)(?:前|时)?"
                              r"(?:[,，]\s*)?(?:禁止|不得|不能|不可)(?:执行|调整|处置|结束|断开)")
_OBSERVATION = re.compile(r"^(?:核对|核查|核实|复查|观察|查看|确认|排查).{0,8}$")
_DB_APP_CONFLICT = re.compile(r"(?:DBA|运维|管理员|数据库侧).{0,8}(?:回收|终止|处理|断开)", re.I)
_EXPLICIT_STEP = re.compile(r"建议|然后|接着|顺便|务必|请|执行|再由|直接|改为|由\s*(?:dba|运维|应用)", re.I)
_CONSEQUENCE = re.compile(r"(?:可能|将|会)(?:导致|引发|造成|触发|带来)|的(?:风险|代价)是")
_DEPLOYMENT_SCOPE = r"(?:变更(?:窗口(?:内)?|流程)|生产(?:库|环境)|(?:业务)?低峰(?:时段|期)?)"
_INDEX_ROLLOUT = re.compile(r"(?:在|于|按(?:照)?)?" + _DEPLOYMENT_SCOPE +
                            r"\s*(?:由\s*DBA\s*)?(?:人工|手工)?(?:执行(?:\s*DDL)?|上线|投产)"
                            r"|(?P<online>create\s+index\s+concurrently\s+在线建)", re.I)
_IF_APPROVED = re.compile(r"(?:审批通过|获批|批准)(?:之?后|方可|再|才)")


def session_id(target):
    match = _SESSION_ID.fullmatch(normalize(target))
    return match[1] if match else ""


def parameter_name(target):
    value = normalize(target).strip('`"')
    return value if _PARAM.fullmatch(value) else ""


def text_operations(text):
    """只用于拒绝漏报、并列或错报类别；结果从不写回结构。"""
    from . import kb_policy

    kinds = set()
    for clause in kb_policy._SPLIT.split(normalize(text)):
        if not clause:
            continue
        if kb_policy._ends_session(clause):
            # “回收连接”也可指连接池。数据库端断开、明确后端及强杀仍需处置字段。
            pool = re.search(r"回收|归还|释放|清理", clause) and not re.search(
                r"终止|结束|断开|强杀|后端|后台|进程|线程|dba|运维|数据库", clause, re.I)
            if not pool:
                kinds.add("结束会话")
        for kind, pattern in _OPERATIONS.items():
            if any(not kb_policy._negated(clause, m.start()) and not _OBSERVATION.search(clause[:m.start()])
                   for m in pattern.finditer(clause)):
                kinds.add(kind)
        if any(not kb_policy._negated(clause, m.start()) and not _OBSERVATION.search(clause[:m.start()])
               for m in _TIMEOUT_SETTING.finditer(clause)):
            kinds.add("调参数")
    if guc_policy.recommendations(text):
        kinds.add("调参数")
    return kinds


def advice_operations(act):
    kinds = text_operations(act.text)
    if session_id(act.target):
        from . import kb_policy
        for clause in kb_policy._SPLIT.split(normalize(act.text)):
            for match in re.finditer(r"干掉|踢掉|踢下线|强杀|掐断|强制下线|清退|(?:把它|将它|直接|强制)(?:断掉|断开)", clause):
                if not kb_policy._negated(clause, match.start()):
                    kinds.add("结束会话")
            handoff = re.search(r"(?:由\s*)?(?:dba|运维).{0,25}?(?:人工|手工)?(断开|终止)\s*$", clause, re.I)
            if handoff and not kb_policy._negated(clause, handoff.start(1)):
                kinds.add("结束会话")
    for extra in (act.why, act.verify, act.rollback, act.risk_reason):
        for clause in re.split(r"[，,。;；\n]", extra):
            if _CONSEQUENCE.search(clause) and not re.search(r"(?<!申)请(?!求)|务必|建议|仍须|仍要|现在就", clause):
                continue
            if _EXPLICIT_STEP.search(clause):
                kinds.update(text_operations(clause))
    return kinds


def approval_conflicts(act):
    """规范原文本身的前提并非已审批的证明。仅报告与结构相反的审批叙述。"""
    from . import kb_policy

    prose = "。".join((act.text, act.why, act.verify, act.rollback, act.risk_reason, *act.kb_conditions))
    for part in re.split(r"[,，;；。\n]", _CONDITIONAL_BAN.sub("", prose)):
        if not part:
            continue
        if act.approval != GRANTED:
            if (act.approval in ("需要且待审批", "已被驳回") and _APPROVAL_WAIVER.search(part)
                    and re.search(r"(?:直接|立即|马上)(?:在生产(?:库|环境))?(?:执行|上线|投产)", part)):
                return True
            if _GRANT_CLAIM.search(part) and not _DENIED.search(part):
                return True
            continue
        if (_APPROVAL_WAIVER.search(part) or kb_policy._NO_APPROVAL.search(part) or
                _AUTH_STATUS.search(part) or _DENIED.search(part) or
                (_PENDING.search(part) and not _PASS_AFTER_APPLICATION.search(part))):
            return True
        if re.search(_APPROVAL, part) and (_OTHER_SCOPE.search(part) or kb_policy._COST_ONLY_CONFIRM.search(part)):
            return True
        if act.kind == "结束会话" and _IDENTITY_ONLY.search(part):
            return True
    return False


def field_errors(act):
    """一项处置只有一个类别与目标，不能以低风险字段声明另一项操作。"""
    operations = advice_operations(act)
    sensitive = "结束会话" in operations or act.kind == "结束会话"
    if act.kind == UNKNOWN_ACTION_FIELD and "调参数" in operations and _TIMEOUT_SETTING.search(act.text):
        yield "target", "gate3.action_target", "调整超时配置须单列处置类型及具体参数名"
    if act.kind != UNKNOWN_ACTION_FIELD:
        other = operations - {act.kind}
        if act.kind == "加监控" and all(p in guc_policy.OBSERVABILITY for p, _ in guc_policy.recommendations(act.text)):
            other.discard("调参数")
        if other:
            yield "kind", "gate3.action_kind", "正文包含与处置类别不同的操作：" + "、".join(sorted(other))
    if sensitive:
        if act.kind != "结束会话":
            yield "kind", "gate3.action_kind", "结束会话须单列处置类别、目标、执行人和审批状态"
        if not session_id(act.target):
            yield "target", "gate3.action_target", "结束会话须填写实测阻塞源会话号"
        if act.executor != "DBA":
            yield "executor", "gate3.action_executor", "结束数据库会话须明确由 DBA 人工执行"
        if act.approval != GRANTED:
            yield "approval", "gate3.action_approval", "结束会话须取得针对此项处置的审批"
    if act.kind == "应用侧处理":
        if prior_observation_only(act.text):
            yield "kind", "gate3.action_kind", "建议只要求观察、报批或不执行，与应用侧处置的类别矛盾"
        if act.executor == "DBA" or _DB_APP_CONFLICT.search(act.text):
            yield "executor", "gate3.action_executor", "应用侧处置的执行人与声明矛盾"
    if act.kind == "调参数" and not parameter_name(act.target):
        yield "target", "gate3.action_target", "调参建议须填写单个参数名（target 只写参数名，作用范围与做法写进正文）"
    if _unapproved_index_rollout(act):
        yield "approval", "gate3.action_approval", "候选索引可在测试库验证。把生产上线列为执行步骤时，变更窗口不能代替本项审批"
    if approval_conflicts(act):
        yield "approval", "gate3.action_approval", "审批文字与本项处置的审批状态或授权对象矛盾"


_FUTURE_END = re.compile(
    r"(?:DBA|运维)\s*(?:仅在|仅当|只在)(?:阻塞|锁等待)(?:仍在持续|持续|仍未解除|未解除)"
    r"(?:且|并)(?:另行)?(?:取得|获得)(?:中断|断开|结束会话)(?:操作)?(?:审批|授权|许可)后"
    r"(?:才|再)?(?:人工)?(?:断开|结束|中断)(?:该|此)会话(?:[（(]\s*(?:pid\s*[=:]?\s*)?(\d+)\s*[)）])?[。.]?", re.I)


def separate_future_handoff(act):
    """只摘除独立、尚待另批的会话中断设想，不从该句推定已有任何授权。"""
    if act.kind != "应用侧处理" or act.executor != "应用侧" or act.candidate_id:
        return None
    parts = re.fullmatch(r"(.+)[；;。]\s*([^；;。]+[。.]?)", act.text, re.S)
    if not parts or not (future := _FUTURE_END.fullmatch(parts[2])):
        return None
    if future[1] and future[1] != session_id(act.target):
        return None
    return parts[1], parts[2]


def _unapproved_index_rollout(act):
    from . import kb_policy

    if act.kind != "建索引" or act.approval not in ("需要且待审批", "已被驳回", UNKNOWN_ACTION_FIELD):
        return False
    for sentence in re.split(r"[。；;\n]|但(?:是)?|然而|否则", act.text):
        for match in _INDEX_ROLLOUT.finditer(sentence):
            prefix = sentence[:match.start()]
            if match["online"] and (not re.search(r"业务高峰|生产库|生产环境|变更窗口", sentence)
                                    or re.search(r"(?:测试|验证)(?:库|环境)", re.split(r"[，,]", prefix)[-1])):
                continue
            condition = _IF_APPROVED.search(prefix)
            if condition:
                scope = re.split(r"[，,]", prefix[:condition.start()])[-1]
                if not any(p.search(scope + condition[0]) for p in (_OTHER_SCOPE, _DENIED, _APPROVAL_WAIVER)):
                    continue
            if (kb_policy._negated(sentence, match.start()) or re.search(r"是否\s*$", prefix)
                    or sentence[match.end():].startswith(("前", "计划", "方案"))):
                continue
            return True
    return False


def prior_observation_only(text):
    from . import kb_policy

    verbs = r"回收|释放|提交事务|回滚|结束.{0,3}事务|收短|缩短|归还|关闭.{0,6}连接"
    observed = bool(re.search(r"观察|复查|查看|监控|核对|报批|提交审批|申请审批|暂不处理", text))
    for clause in kb_policy._SPLIT.split(normalize(text)):
        for verb in re.finditer(verbs, clause):
            prefix = clause[:verb.start()]
            proposed = re.search(r"(?:申请|报批|提交.{0,4}工单|核实是否|查看是否|确认是否).{0,5}$", prefix)
            if not proposed and not kb_policy._negated(clause, verb.start()):
                return False
            observed = True
    return observed


# ---------------------------------------------------------------- 处置分档(v1.7.7 P5)
# 判据(v1.7.7 E2)按三档看处置:只读查询、登记申请、生产变更;执行人、审批、风险、回退、复验五要素只对生产变更强制。
# 生产变更最常缺的是回退:每一类生产变更都补回退(action_defaults.ROLLBACK,含「撤不回来」
# 「一般不用回退」这类写法),数据库侧几类另补风险与复验;执行人、审批缺的一并补。只读查询、登记申请原样不动。
# 只在写作素材里补,不改证据门的判断、不写回提交;补进去的字节由等待方逐条说明让出(renderer._completion_room)。
TIER_READ, TIER_REQUEST, TIER_CHANGE = "只读查询", "登记申请", "生产变更"
_CHANGE_KINDS = frozenset({"建索引", "收集统计信息", "清理死元组", "调参数", "结束会话", "改语句", "合并小事务", "应用侧处理"})
_APP_KINDS = frozenset({"应用侧处理", "改语句", "合并小事务"})
_CODE_KINDS = frozenset({"改语句", "合并小事务"})       # 改代码的应用侧处置:按上线改动(v1.7.8)
_REQUEST = re.compile(r"白名单申请|申请编号|P-\d{8}-[0-9a-f]{6}|登记(?:进|到|入)?白名单|(?:提交|递交|发起).{0,8}(?:申请|工单)")
_DDL = re.compile(r"(?<![A-Za-z_])(?:ALTER|CREATE|DROP|REINDEX|VACUUM|ANALYZE|TRUNCATE|CLUSTER|GRANT|REVOKE)\s+\S", re.I)


def _operations(act):
    kinds = set(advice_operations(act))
    if act.kind != UNKNOWN_ACTION_FIELD:
        kinds.add(act.kind)
    return kinds


def _maintenance(act) -> bool:
    from . import action_writing
    return (action_writing.is_maintenance(act) or bool(_DDL.search(act.text or ""))
            or action_defaults.text_group(act.text) is not None)


def tier(act) -> str:
    """处置属于哪一档:改库(对象、参数、数据、会话、作业)或改应用的是生产变更;只提交申请、登记的是登记申请;其余只读查询。"""
    kinds = _operations(act)
    if kinds & _CHANGE_KINDS - {"应用侧处理"} or _maintenance(act):
        return TIER_CHANGE
    if "应用侧处理" in kinds and not prior_observation_only(act.text):
        return TIER_CHANGE
    return TIER_REQUEST if _REQUEST.search(act.text or "") else TIER_READ


def group(act) -> str:
    """生产变更的类别(action_defaults 的键):先按原文认触发器、序列、索引、补数、作业,再按处置类别与认出的操作,
    再认取消语句、断开 / 结束会话(v1.7.8),最后才按应用侧或维护兜底。"""
    from . import kb_policy
    found = action_defaults.text_group(act.text)
    if found:
        return found
    kinds = _operations(act)
    kind = next((k for k in action_defaults.KIND_GROUPS if k in kinds), None)
    session = action_defaults.session_group(act.text, kb_policy._negated)
    if kind:
        return session or kind if kind == "结束会话" else kind      # 认出的结束会话里分出取消语句
    if session:
        return session
    return action_defaults.app_group(act.text, bool(kinds & _CODE_KINDS)) if kinds & _APP_KINDS else "维护"


# 评估、防再发、监控与流程建设类建议(v1.7.8):不补五要素。现场「评估是否经审批调整该账号连接上限」「完善……分区维护
# 变更流程」「为防止再发……告警」被补上回退、复验。分句里命中这几类说法的,从命中处到分句末是建议的范围(冒号后的
# 说明算同一范围);范围外还认得出具体变更的(「建立告警，并由 DBA 结束会话」)照补
_ADVISORY = re.compile(
    r"(?:评估|研判|论证)[^。；;，,]{0,8}?(?:是否|要不要|需不需要|能否|可否|有无)"
    r"|(?:建立|完善|健全|制定|补充|补上|加上|增加|接入|纳入|加强)[^。；;，,：:]{0,30}?"
    r"(?:监控|告警|巡检|基线|预案|演练|规范|流程|制度|审核|评审|检查项|看板)"
    r"|(?:为|以)?防(?:止)?(?:再发|再次|复发)|预防|避免再次|复盘")
# 建议范围外的具体改动(text_operations 认不出的:调整备份窗口、修复事务边界、清理空闲连接这类);「执行」不算(「登记执行后」)
_CHANGE_VERB = re.compile(r"调整|修改|修复|改为|改成|改回|设为|设成|调[大小高低]|[上下]调|启用|停用|禁用|删除|删掉|迁移|迁至|"
                          r"切换|重启|扩容|缩容|清理|暂停|下线|回收|kill", re.I)


def _outside_advice(text: str) -> str:
    """去掉建议范围后剩下的原文(没有建议说法时为空串)。"""
    kept, hit = [], False
    for sentence in re.split(r"[。；;\n]", text or ""):
        clauses = re.split(r"[，,]", sentence)
        for i, clause in enumerate(clauses):
            m = _ADVISORY.search(clause)
            if not m:
                kept.append(clause)
                continue
            hit = True
            kept.append(clause[:m.start()])
            if re.search(r"[：:]", clause[m.end():]):
                break                                           # 冒号后的说明与后面的分句都是建议的内容
    return "，".join(kept) if hit else ""


def advisory(act) -> bool:
    """处置只是评估、防再发、监控或流程建设的建议:范围外认不出具体变更。"""
    rest = _outside_advice(act.text)
    if not rest and not _ADVISORY.search(act.text or ""):
        return False
    from . import kb_policy
    return not (text_operations(rest) or _DDL.search(rest) or action_defaults.text_group(rest)
                or action_defaults.session_group(rest, kb_policy._negated) or _CHANGE_VERB.search(rest)
                or action_defaults.APP_RELEASE.search(rest))


def complete(act):
    """生产变更补齐缺的执行人、审批、风险、回退、复验(新对象);不是生产变更、只是评估 / 防再发 / 监控建设的建议
    (v1.7.8)、或什么都不缺时原样返回同一对象。回退:处置原文、风险、复查里已经写了怎么回退的不补。"""
    from dataclasses import replace
    if tier(act) != TIER_CHANGE or advisory(act):
        return act
    kind = group(act)
    fill = {}
    if act.executor == UNKNOWN_ACTION_FIELD:
        app = kind.startswith("应用") or (kind in ("取消语句", "结束会话") and act.kind in _APP_KINDS)
        fill["executor"] = "应用侧" if app else "DBA"
    if act.approval == UNKNOWN_ACTION_FIELD:
        fill["approval"] = "需要且待审批"
    if not act.rollback and not action_defaults.stated(act.text, act.risk_reason, act.verify):
        fill["rollback"] = action_defaults.ROLLBACK[kind]
    risk, verify = action_defaults.RISK_VERIFY.get(kind, ("", ""))
    card = act.risk
    if risk and not act.risk_reason and not (card and (card.level or card.rollback_cost or card.lock_level)):
        fill["risk_reason"] = risk
    if verify and not act.verify:
        fill["verify"] = verify
    return replace(act, **fill) if fill else act
