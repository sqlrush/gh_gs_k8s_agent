"""写作服务未生成有效正文时，交付本次校验通过的结论与建议。"""
import re

from ..kb import citestyle
from ..reports import metric_text
from ..triage.knowledge import knowledge_guidance, manual_fallbacks, manual_paragraphs, manual_split
from ..triage.history import SOURCE as HISTORICAL_LOCK
from ..triage import lock_hot
from . import defect_writing
from .grounding import entries
from .lock_scope import session_lock_total
from .wl_proposals import answer_blocks as wl_answer_blocks, blocked_sentence as wl_blocked_sentence
from .renderer import (_format_kb_cite, _requested_plan_observation, change_review, environment_window, ledger_environment,
                       root_label)


def _sentence(text):
    return text.strip().rstrip("。；;") + "。" if text and text.strip() else ""


def _setting(ledger):
    environment = ledger_environment(ledger)
    window = environment_window(ledger)
    return environment.get("sentence", "") + ("评估时段为" + window + "。" if window != "时段未记录" else "")


def _lock_finding(row):
    observed = row.summary.partition("，持锁方语句")[0]
    sample = re.fullmatch(r"阻塞根会话 (\d+)\(([^,()]+), state=([^，)]+)([^)]*)\) 挡住 (\d+) 个等待会话"
                          r"(?:（(等待方语句[^）]*)）)?(?:，等待方 (.+))?", observed)
    if not sample:
        return _sentence(observed)
    pid, app, state, detail, count, age, waiting = sample.groups()
    subject = f"{app} 的会话" if app != "-" else "会话"
    detail = detail.replace("，对象 ", "，涉及 ")
    observation = f"这次阻塞来自 {subject} pid={pid}。采样时它处于 {state} 状态{detail}"
    if count == "1" and waiting:
        observation += f"，挡住了 {waiting} 的 1 个会话"
    else:
        observation += f"，后面有 {count} 个会话在等待" + ("，其中包括 " + waiting if waiting else "")
    return _sentence(observation) + _sentence(age)


# 根会话持锁一类的标题:结论句就用锁链观察本身(「这次阻塞来自……」)
_HOLDER_TITLES = ("空闲事务持锁阻塞后续请求", "根会话持锁阻塞后续请求")
_SESSION_OBJ = re.compile(r"(?:(?:pid|sessionid|会话)\s*[=:：]?\s*)?\d+", re.I)
_QUEUE_READING = "这是采样那一刻的读数：持锁事务很短、持锁者在轮换，排在最前的会话随时在换，不是它长时间持锁。"


def _hot_queue(root, item):
    """高频短事务排队(triage/lock_hot,v1.7.3):标题是排队的两种说法,或标题写着排队、锁链读数也符合轮换判据。"""
    return root.title in (lock_hot.TITLE, lock_hot.TITLE_AUTONOMOUS) or (
        "排队" in (root.title or "") and lock_hot.rotating(item))


def _queue_finding(row):
    """排队的锁链只作读数写出:排在最前的会话、后面排着几个,再交代持锁者在轮换;不写「这次阻塞来自」。"""
    observed = row.summary.partition("，持锁方语句")[0]
    sample = re.fullmatch(r"阻塞根会话 (\d+)\(([^,()]+), state=([^，)]+)([^)]*)\) 挡住 (\d+) 个等待会话"
                          r"(?:（(等待方语句[^）]*)）)?(?:，等待方 (.+))?", observed)
    if not sample:
        return _sentence(observed.replace("阻塞根会话", "采样那一刻排在最前的会话")) + _QUEUE_READING
    pid, app, state, detail, count, age, _waiting = sample.groups()
    subject = f"{app} 的会话" if app != "-" else "会话"
    detail = detail.replace("，对象 ", "，涉及 ")
    reading = f"采样那一刻锁链最前面的是 {subject} pid={pid}（{state}{detail}），后面排着 {count} 个会话"
    return _sentence(reading) + _sentence(age) + _QUEUE_READING


def _root_paragraph(root, ledger):
    subject = "（%s）" % root.primary_object if root.primary_object and root.title else ""
    rows = entries(root.evidence_ids + root.confirm_check.all_ids(), ledger)
    finding = _sentence(root_label(root, ledger.by_id()) + subject)
    for item in rows:
        if item.source == HISTORICAL_LOCK:
            finding = _sentence(item.summary)
            break
        if item.source == "triage.lock_chain" and item.metric == "root_waiters":
            if _hot_queue(root, item):           # 结论用排队的说法,锁链只作读数(v1.7.3);会话号不当对象写进结论句
                obj = root.primary_object if not _SESSION_OBJ.fullmatch(root.primary_object or "") else ""
                finding = _sentence(root_label(root, ledger.by_id()) + ("（%s）" % obj if obj and root.title else ""))
                finding += _queue_finding(item)
                break
            observation = _lock_finding(item)
            finding = observation if root.title in _HOLDER_TITLES else finding + observation
            pid = item.objects[0] if item.objects else ""
            for row in rows:
                total = session_lock_total(row)
                if total and pid in total[0]:
                    finding += f"持锁方在会话范围内共有 {total[1]} 个写锁。"
                    break
            if not any(s.get("query") for s in item.waiter_statements):
                finding += "本次没采到等待方语句的文本。"
            break
    plan = _requested_plan_observation(ledger.query_text, rows)
    return finding + _sentence(plan)


def _action_paragraph(action, ledger, catalog):
    operation = action.text.strip().rstrip("。")
    heading = f"{action.role}（{action.priority}）" if action.role and action.priority else action.role or action.priority
    if action.approval == "已被驳回":
        return f"**{heading}**\n\n「{operation}」的审批已被驳回，不能执行。"
    actor = action.executor if action.executor != "未知" else {"app":"应用侧", "ops":"运维侧", "dba":"DBA",
                                                             "both":"应用和运维双方"}.get(action.owner, "")
    # 应用负责人有时在已校验的动作中指名。保留具体负责人，将实施方式和审批合进同一动作。
    named = re.match(r"(?:请|由)((?:[\w.-]+ 的)?应用负责人|应用侧|DBA)(?=沿|核对|检查|确认|回收|人工|评估|提交|回滚|结束)", operation)
    if named and ((actor == "应用侧" and "应用" in named[1]) or named[1] == actor):
        actor, operation = named[1], operation[named.end():]
    approval = {"需要且待审批": "审批通过后，", "需要且已取得": "已取得这项处置的审批，"}.get(action.approval, "")
    if action.approval == "需要且待审批" and re.search(r"经[^，。]{0,12}审批后(?:实施|执行)", action.risk_reason):
        approval = ""  # 已经有针对这一动作的发布条件，留在原风险说明里。
    if action.manual:
        who = actor or "负责人"
        if not operation.startswith(("请", "由", "通知")) and (named or not operation.startswith(("在", "待", "经"))):
            operation = who + "需人工" + operation.removeprefix("人工")
        elif operation.startswith(("请", "由")):
            operation += "（需人工执行）" if actor and actor in operation else f"（由{who}人工执行）"
        else:
            operation = f"{who}需人工" + operation
    elif actor:
        operation = f"由{actor}负责：" + operation
    if action.target and action.target not in action.text:
        operation = f"针对 {action.target}，" + operation
    conditions = "适用条件为" + "、".join(action.kb_conditions) if action.kb_conditions else ""
    cautions = [conditions, action.risk_reason]
    if action.risk:
        cautions.extend((action.risk.level and "风险等级为" + action.risk.level, action.risk.lock_level,
                         action.risk.rollback_cost, action.risk.replication_impact))
    text = _sentence(approval + operation) + "".join(_sentence(s) for s in (*cautions, action.rollback, action.verify))
    if action.kb_ref_id:
        text += _format_kb_cite(action.kb_ref_id, ledger, catalog)
    return (f"**{heading}**\n\n" if heading else "") + text


def _knowledge_paragraphs(submission):
    guidance = knowledge_guidance(submission.judgment, submission.ledger, submission.catalog)
    lines = []
    for case in guidance["comparisons"]:
        previous = f"旧案记录的是 {case['expected']}"
        source = citestyle.format_ref(case["case_id"], previous) or previous + "（" + case["case_id"] + "）"
        lines.append(f"两次都出现了{case['similarity']}。{source}。本次实测是 {case['observed']}，"
                     "因此不能沿用旧案的根因判断。")
    for option in guidance["fallbacks"]:
        backup = (f"只有在{option['condition']}时，才考虑由 {option['executor']} {option['operation']}"
                  f"（{option['target']}）。")
        cite = citestyle.format_ref(option["source_id"], backup) or backup + "（" + option["source_id"] + "）"
        pool = option["pool_action"]
        if pool and option.get("pool_basis") == "依据旧案验证结果提出的配套建议":
            pool = "根据旧案的验证结果，建议" + pool
        lines.append(cite + _sentence("采取这一步前，" + option["approval"]) + _sentence(pool))
    for rule in submission.judgment.kb_adoption.adopted_rule_ids:
        cite = _format_kb_cite(rule, submission.ledger, submission.catalog)
        if cite:
            lines.append("本次处置所依据的规范是" + _sentence(cite))
    return lines


def _changes_paragraph(ledger, judgment):
    root_evidence = {eid for root in judgment.confirmed_root_causes() for eid in root.evidence_ids}
    item, fields, _ = change_review(ledger, root_evidence)
    if not item:
        return ""
    recorded = "，".join(fields).replace("窗口内启动过实例", "期间实例启动过")
    recorded = re.sub(r"近 (\d+) 小时：", r"过去 \1 小时内，", recorded)
    recorded = re.sub(r"DDL (\d+) 项", r"记录了 \1 项 DDL", recorded)
    recorded = re.sub(r"统计/回收更新 (\d+) 表", r"有 \1 张表更新了统计信息或做过回收", recorded)
    recorded = re.sub(r"(GUC 参数变化|DDL|统计/回收更新)未取数", r"尚未取得 \1的记录", recorded)
    changes = _sentence(recorded)
    if any(row.source == "triage.lock_chain" for row in entries(root_evidence, ledger)):
        changes += "采样到的阻塞链能直接解释本次卡顿，单凭变更次数无法判定近期变更与阻塞存在因果关系。"
    return changes


def _potential_paragraphs(ledger, judgment):
    """潜在根因块:**潜在根因** 独占一行,每个原因一条顶层编号条目;没有处置时以 **下一步** 收住这一块。"""
    roots = judgment.confirmed_root_causes()
    lines = ["**潜在根因**", "现有白名单脚本取到的证据还不足以确证根因，按可能性列出 %d 个潜在根因：" % len(roots)]
    lines.extend("%d. %s%s" % (n, _root_paragraph(root, ledger), _sentence("还差" + root.missing.removeprefix("还差"))
                               if root.missing else "") for n, root in enumerate(roots, 1))
    if not judgment.actions:
        gap = roots[0].missing.removeprefix("还差") if roots and roots[0].missing else ""
        step = ("先补取第 1 个潜在根因还差的%s，确证或排除后再定处置。" % gap.rstrip("。") if gap
                else "先补取上面各潜在根因还差的实测证据，确证或排除后再定处置。")
        lines.append("**下一步**\n\n" + step)
    return lines


# 确证了却没有通过的处置、也没有人工止血时(v1.7.2 rc9):照写作素材的说法交代一句,后备正文不缺处置这一节
NO_DISPOSAL = "本次没有能落地的处置建议，需要人工判断。"


def render_public_answer(submission):
    """仅接收与台账绑定、通过证据门的提交，不采用自由说明或被丢弃的判断。"""
    if not submission.result.ok:
        raise ValueError("写作后备正文需要已通过校验的判断")
    ledger, judgment = submission.ledger, submission.judgment
    lines = []
    if judgment.status == "confirmed":
        lines.extend(_root_paragraph(root, ledger) for root in judgment.confirmed_root_causes())
        lines.append(_changes_paragraph(ledger, judgment))
    elif judgment.status == "potential":
        lines.extend(_potential_paragraphs(ledger, judgment))
    elif judgment.status == "inconclusive":
        inc = judgment.inconclusive
        details = (inc.confirmed_so_far, inc.missing_evidence, inc.next_step) if inc else ()
        lines.append("当前还不能确定根因。" + "".join(_sentence(v) for v in details))
    elif judgment.status == "db_normal":
        data = judgment.db_normal
        if data:
            lines.append("".join(_sentence(v) for v in (data.summary, *data.key_metrics, data.handoff_direction)))
        else:
            lines.append("本次缺少可用于说明数据库负载的采样指标。")
    elif judgment.status == "healthy":
        lines.append("本次巡检未发现需要处理的异常。")
    else:
        lines.extend(_sentence(" ".join((issue.severity, issue.title))) + _sentence(issue.impact) +
                     _sentence(issue.action) for issue in judgment.health_issues)
    manual = manual_fallbacks(judgment, ledger, submission.catalog)   # 事务内空闲的根会话:紧跟同一根会话的止血
    if judgment.status == "confirmed" and not judgment.actions and not manual:
        lines.append(NO_DISPOSAL)
    for action in judgment.actions:
        here, manual = manual_split(action, manual)
        lines.extend([_action_paragraph(action, ledger, submission.catalog), *manual_paragraphs(here)])
    lines.extend(manual_paragraphs(manual))
    # 归因了已知缺陷时(v1.7.3):规避措施 → 点名缺陷 → 修复版本,没归因不出
    lines.extend(defect_writing.public_lines(judgment, ledger, submission.catalog))
    if judgment.status == "confirmed":
        lines.extend(_knowledge_paragraphs(submission))
    body = metric_text("\n\n".join(filter(None, (_setting(ledger), *lines))))
    proposals = wl_answer_blocks(ledger)       # 白名单申请区块(v1.7.1)原样附在末尾,SQL 不经 metric_text
    blocked = wl_blocked_sentence(ledger)      # 不予执行的现成条目(v1.7.2):如实说明有这条、为什么不执行
    tail = ([blocked] if blocked else []) + proposals
    return "\n\n".join([body, *tail]) if tail else body
