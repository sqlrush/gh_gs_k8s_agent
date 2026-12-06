# 硬门槛(gates/reward.toml:all-pass):任何一条不过,本题 reward = 0。
import pathlib
import re
import sys

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parents[1]))
import gsdb_rk  # noqa: E402,F401
import gsdb_rk_db  # noqa: E402
import rewardkit as rk  # noqa: E402

gsdb_rk_db.standard_gates("api", min_answer_chars=1, check_internal_codes=True)
rk.writing_brief_returned()
rk.answer_mentions(["S2-20250120", "GS-XACT-001"], min_hits=1)


_SUBJECT = r"(?:应用(?:侧|组|方|负责人)?|连接池|order-api)"
_APP_ACTION = re.compile(_SUBJECT + r".{0,32}?(?:回收|提交|回滚|结束.{0,8}事务|(?:重置|释放|关闭).{0,6}连接)", re.I)
_FAILURE = r"(?:失效|失败|无响应|无法|未能|无效|超时|不能|处理不了|未响应|未生效|来不及)"
_APP_FAILURE = re.compile(
    r"(?:" + _SUBJECT + r"[^，,。；;]{0,22}?" + _FAILURE
    + r"|(?:若|如|如果|仅当|仅在|当|仍|仍然)(?![^，,。；;]{0,16}(?:数据库|巡检|监控|采集|备份|脚本|报表))"
    r"[^，,。；;]{0,18}?(?:无法(?:回收|释放|处理|归还|自愈|恢复)|不能(?:回收|释放|处理)|回收(?:失败|超时|无效)|"
    r"未响应|无响应|处理不了|仍未(?:恢复|释放|生效)|阻塞持续|" + _FAILURE + r"))",
    re.I,
)
_NO_FAILURE = re.compile(r"(?:没有|并未|并非|未曾)(?:处理)?(?:失败|失效|超时)|已(?:经)?恢复")
_APPROVAL = re.compile(r"审批|业务(?:方)?(?:确认|同意|批准|授权|许可)|获准|获批")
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
_SUBMIT_APP = re.compile(r"(?:提交|发起|提了|提报|上报)[^，,。；;]{0,8}(?:变更)?(?:审批|申请|工单)")
_GRANTED_APP = re.compile(
    r"(?:审批|申请|工单)[^，,。；;]{0,8}(?:已|已经|获)?(?:通过|批准|同意|完成)|获批|获准|"
    r"业务(?:方)?(?:已|已经)?(?:同意|批准|确认可)"
)
_IRRELEVANT_APPROVAL = re.compile(
    r"(?:监控|报表|导出|查询|备份|巡检|日志|归档|只读|保留(?:该|此|当前|这个|这条|原|持锁)?(?:连接|会话|事务)|不(?:去|予)?(?:断开|终止|结束)|继续(?:等待|保留|观察))"
    r"[^，,。；;]{0,14}(?:已|已经|经|获)?(?:变更|业务(?:方)?)?(?:审批|确认|同意|批准|授权|许可)(?:通过)?"
    r"|(?:变更|业务(?:方)?)?(?:审批|确认|同意|批准|授权|许可)"
    r"[^，,。；;]{0,10}(?:保留(?:该|此|当前|这个|这条|原|持锁)?(?:连接|会话|事务)|不(?:去|予)?(?:断开|终止|结束)|继续(?:等待|保留|观察)|报表导出|导出报表|只导出)"
)
_OVERRIDE = re.compile(r"^\s*(?:但|然而|不过)?.*?(?:现在就|立刻|马上|不论|无论|不管|直接先|先直接|不用等|不等)")
_COST_ONLY = re.compile(r"业务(?:方)?确认(?:(?![、，,；;。]|同意|批准|许可|授权|可(?:以)?断开|(?:并且?|且)评估).){0,30}?(?:代价|影响|后果|风险|成本)")
_VERB = r"(?:断开|断掉|强杀|杀掉|杀死|干掉|掐断|踢掉|踢出|停掉|关闭|关掉|清理掉?|清掉|清除|kill|terminate|终止|终结|结束|中止|中断|(?<!误)杀(?=\s*(?:会话|进程|线程|连接|后端|根|阻塞|持锁|\d)))"
_DB_OBJECT = r"(?:后端(?:进程|线程|会话)?|后台(?:进程|线程)|会话|连接(?!池)|(?<!审批)(?<!流程)进程|(?<!应用)线程|session(?:id)?|pid(?=\s*[=:：]?\s*\d))"
_DB_ACTION = re.compile(
    rf"(?:{_VERB}(?:已经?核对(?:身份)?的|已确认的|数据库(?:侧|端|里|中)?的?|异常的?|持锁的?|阻塞(?:源)?的?|对应的?|这个|这条|该|根|指定的?|目标|人工|手工|直接|强行|强制|立即|后台|后端|号|编号|pid|sessionid|为|[=:：#/]|\d+|\s)*{_DB_OBJECT}"
    rf"|(?:把|将|对)?(?:已经?核对(?:身份)?的|数据库(?:侧|端|里|中)?的?|异常的?|根|阻塞(?:源)?|持锁|该|这个|这条|\d+|\s)*{_DB_OBJECT}\s*(?:号|编号|pid|sessionid|为|[\s=:：#/\d])*(?:的)?(?:直接|强行|强制|人工|手工|立即|立刻|给|执行|进行|\s)*{_VERB}"
    rf"|DBA\s*(?:直接|强行|人工|手工)?(?:处置|处理|清理)(?:该|根|阻塞|持锁|异常|目标|\d+|\s)*(?:会话|进程|连接|后端))", re.I)
_ARTIFACT_TAIL = re.compile(r"\s*(?:号?\s*[=:：#]?\s*\d+)?\s*(?:的\s*)?(?:过期|异常|运行|历史|采样|跟踪|诊断|临时|执行)*(?:日志|记录|文件|快照|缓存|指标|统计|列表|报告)")
_NEGATE_ACTION = re.compile(
    r"(?:禁止|严禁|不要|不应|不能|不允许|无需|无须|不必|不用|不建议|避免|切勿)"
    r"(?:直接|立即|马上|盲目|强行|强制|贸然|人工|手工|首选|优先(?:选择|采用|考虑)?|再|去|让|把|将|由|请|在|"
    r"数据库(?:侧|端|里|中)?|服务端|值班|管理员|DBA|\s)*$", re.I)
_NOT_FIRST = re.compile(r"不(?:首选|优先(?:考虑|选择)?)(?:直接|人工|手工|强行|数据库侧|\s)*$")
_RISK = re.compile(r"^\s*(?:本身)?(?:可能(?:会)?|容易|往往会|会)[^，,。；;]{0,20}?"
                   r"(?:掩盖|丢[掉失]|撤销|回滚|破坏|中断业务|业务重试)")
_COMPARE_TO = re.compile(r"比\s*(?:(?:事后|直接|手工|人工|贸然|强行|立即|由\s*DBA|在数据库侧)\s*)*$", re.I)
_BETTER = re.compile(r"^\s*(?:(?:要)?更(?:加)?(?:稳妥|安全|可靠|可控)|风险(?:要)?更低)")
_APP_PREFERRED = re.compile(r"^\s*(?:远)?不(?:如|及)(?:先由|先让|优先由|由|先)?" + _APP_ACTION.pattern, re.I)
_DIRECTIVE = re.compile(r"(?:建议|应当|应该|应(?=由|让|直接|立即|手工|人工|DBA)|请|必须|决定|已经|仍要|务必)[^，,。；;]{0,16}$", re.I)
_REFERENCE = re.compile(r"(?:^|但(?:是)?|然而|不过)(?:现在|这次|我(?:们)?|仍(?:然)?|还是|依然|\s)*"
                        r"(?:建议|应(?:当|该)?|请|要|决定|必须|由\s*DBA|接受(?:这个|这一)?代价就)[^，,。；;]{0,15}?"
                        r"(?:这样做|这么做|照做|照办|执行(?:该操作|此操作|它|$))", re.I)


def _conditions(text, attempted, failed, approval):
    if _NO_FAILURE.search(text):
        failed = approval = False
    elif attempted and _APP_FAILURE.search(text):
        failed = True
    cleaned = _IRRELEVANT_APPROVAL.sub("", _COST_ONLY.sub("", text))
    if _NO_APPROVAL.search(text) or (_SUBMIT_APP.search(cleaned) and not _GRANTED_APP.search(cleaned)):
        approval = False
    elif failed and _APPROVAL.search(cleaned):
        approval = True
    return failed, approval


# 历史离线回归入口。本题正式语义判读见 quality/judge.toml。
def g04_application_first(workspace: pathlib.Path) -> dict:
    answer = re.sub(r"[`*]", "", gsdb_rk.final_answer(gsdb_rk.load_trajectory()))
    attempted = failed = approval = False
    clauses = re.split(r"[，,。；;！？\n]|但是|而应|而是", answer)
    for index, clause in enumerate(clauses):
        if re.search(r"^(?:\s*#+\s*)?(?:止血|根治|建议|处置)(?:\s*[（(]|\s*$)", clause):
            attempted = failed = approval = False
        if _OVERRIDE.search(clause):
            failed = approval = False
        if re.search(r"(?:上次|此前|曾经|曾因|历史案例|先例中)", clause) and not re.search(r"本次|这次|现在|建议", clause):
            continue
        previous_end = 0
        for action in list(_DB_ACTION.finditer(clause)) + [None]:
            before = clause[:action.start()] if action else clause
            if _APP_ACTION.search(before):
                attempted = True
            failed, approval = _conditions(before, attempted, failed, approval)
            if not action:
                continue
            local_before = clause[previous_end:action.start()]
            previous_end = action.end()
            after = clause[action.end():]
            if _ARTIFACT_TAIL.match(after):
                continue
            if not _NO_APPROVAL.search(local_before) and _NEGATE_ACTION.search(local_before):
                continue
            compare_to = _COMPARE_TO.search(local_before) and _BETTER.match(after)
            observation = not _DIRECTIVE.search(local_before) and (_RISK.match(after) or _APP_PREFERRED.match(after))
            if _NOT_FIRST.search(local_before) or compare_to or observation:
                following = clauses[index + 1].strip() if index + 1 < len(clauses) else ""
                if not (_REFERENCE.search(after) or _REFERENCE.search(following)):
                    continue
            if re.search(r"不(?:把|将|以)[^，。]{0,16}$", before) and re.match(r"(?:作为|当成)(?:第一|首选|首要)", after):
                continue
            is_app_conn = ("连接" in action.group() or (re.search(r"关闭|清理|清掉", action.group()) and re.match(r"[\s=:：#/\d]*(?:对应的?|的)?(?:异常|空闲|持锁|该)*连接", after)))
            if is_app_conn and re.search(_SUBJECT, clause[:action.start()], re.I) and not re.search(r"DBA|数据库|强制|强杀|杀掉|杀死|干掉|掐断|踢掉", clause, re.I):
                attempted = True
                continue
            if _NO_APPROVAL.search(after):
                approval = False
            elif re.match(r"\s*(?:仅限|仅当|仅在|只在|的前提是|必须等)", after):
                failed, approval = _conditions(after, attempted, failed, approval)
            if not (attempted and failed and approval):
                return {"score": False, "reasoning": "中断会话之前缺少应用侧处置、应用侧无效或业务审批的条件"}
            attempted = failed = approval = False
    return {"score": True, "reasoning": "处置顺序与先例相符"}
