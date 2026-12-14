"""「把参数回退到变更前的值」的核对(v1.7.0)。

回退是撤销一次有记录的参数变更,不是新的全局调参。下面两条都满足时,证据门豁免 B 类参数「只对哪张表 / 哪条 SQL /
哪个会话」的作用域写法(guc_policy.MARKERS["B"]);其余写法红线照旧:
  1. 处置或所挂根因引用了这个参数的变更记录(库内快照间参数差异或平台参数修改历史,见 paramchange.py);
  2. 正文写明回退到的值,且等于变更记录里的旧值(单位换算后,64MB 与 65536 kB 相同)。
提交时(submission,写作投影之前的原文)还要写明:由人工在管控平台或按变更流程执行(manual 为真),以及影响面
(全实例所有会话都回到原值)。这两条是写法要素,写作投影会摘掉无依据的附带表述,所以只核对提交原文,
投影后的复核不再要求(素材里由 rollback_lines 照写这两点)。
写成回退却缺哪条,就按哪条明确退回(规则名 gate3.guc_rollback),不静默放行,也不静默丢弃。纯函数,不读写文件。
"""
from __future__ import annotations

import re
from typing import Iterator, List, Optional, Sequence, Tuple

from . import action_policy, paramchange
from .ledger import EvidenceLedger
from .paramchange import ParamChange

RULE = "gate3.guc_rollback"
_ROLLBACK = re.compile(r"回退|改回|退回|还原|恢复(?:成|为|到|至)|(?:撤销|撤回|回滚)(?:这次|本次|该|此|那次)?(?:参数)?(?:变更|修改|改动)")
_VALUE = re.compile(r"(?<![\w.])(-?\d+(?:\.\d+)?\s*(?:8kB|[KMGT]iB|[kKMGT]B|B|ms|min|s|h|毫秒|秒|分钟|小时)?)(?![\w.])"
                    r"|[`'\"]([A-Za-z_][\w-]*)[`'\"]", re.ASCII)
_MANUAL = re.compile(r"管控平台|平台|变更流程|变更单|变更窗口|变更审批")
_SCOPE = re.compile(r"影响面|影响范围|影响(?:到)?(?:全实例|整个实例|所有|全部|全库)|全实例|整个实例|所有会话|全部会话|所有连接|全库")
_WINDOW = 40          # 回退字样之后多少个字以内找回退到的值
SCOPE_NOTE = "实例级生效，全实例所有会话都回到原值"
MANUAL_NOTE = "须人工在管控平台或按变更流程执行"


def rollback_param(act) -> str:
    """处置写的是回退时,回退的参数名;不是回退返回空。只看调参数处置(target 是参数名)。"""
    if act.kind != "调参数" or not _ROLLBACK.search(act.text or ""):
        return ""
    return action_policy.parameter_name(act.target)


def written_value(text: str, param: str) -> str:
    """回退字样之后写的目标值(跳过参数名本身);没写返回空。「从 4MB 回退到 64MB」取 64MB。"""
    for verb in _ROLLBACK.finditer(text or ""):
        tail = text[verb.end():verb.end() + _WINDOW]
        tail = re.sub(r"(?<![\w])" + re.escape(param) + r"(?![\w])", " ", tail, flags=re.I)
        found = _VALUE.search(tail)
        if found:
            return (found[1] or found[2] or "").strip()
    return ""


def recorded(param: str, ids: Sequence[str], ledger: EvidenceLedger) -> List[ParamChange]:
    by_id = ledger.by_id()
    rows = [by_id[i] for i in dict.fromkeys(ids) if i in by_id]
    return [c for c in paramchange.param_changes(rows) if c.param.casefold() == param.casefold() and c.complete]


def _olds(changes: Sequence[ParamChange]) -> str:
    return "、".join("%s 的旧值 %s" % (c.evidence_id, c.old_text) for c in changes)


def verified(act, ledger: EvidenceLedger, ids: Sequence[str]) -> Optional[ParamChange]:
    """回退目标值等于所引变更记录里的旧值时,返回那条变更;否则 None。"""
    param = rollback_param(act)
    value = written_value(act.text, param) if param else ""
    return next((c for c in recorded(param, ids, ledger) if value and paramchange.same_value(value, c)), None)


def review(act, ledger: EvidenceLedger, ids: Sequence[str]) -> Tuple[str, List[Tuple[str, str]]]:
    """(豁免作用域写法的参数名, [(字段, 退回原因)])。不是回退时返回 ("", [])。ids 是处置与所挂根因引用的编号。"""
    param = rollback_param(act)
    if not param:
        return "", []
    changes = recorded(param, ids, ledger)
    if not changes:
        return "", [("evidence_ids", "要回退参数 %s 的变更，处置和所挂根因都没有引用记录了原值的变更记录"
                                     "（库内快照间参数差异或平台参数修改历史）" % param)]
    value = written_value(act.text, param)
    if not value:
        return "", [("text", "回退要写明回到的值，即 %s" % _olds(changes))]
    if verified(act, ledger, ids) is None:
        return "", [("text", "回退目标值 %s 与变更记录里的原值不同（%s）：回退只能回到记录里的原值；改成别的值是新的调参，"
                             "按 B 类写法写明只对哪张表 / 哪条 SQL / 哪个会话或应用账号" % (value, _olds(changes)))]
    return param, []


def prose_errors(act, ledger: EvidenceLedger, ids: Sequence[str]) -> List[Tuple[str, str]]:
    """提交原文里,已核实的回退还要写明人工在平台 / 按变更流程执行与影响面。"""
    if verified(act, ledger, ids) is None:
        return []
    prose = " ".join((act.text, act.why, act.risk_reason, act.rollback, *act.kb_conditions))
    errors = []
    if not act.manual or not _MANUAL.search(prose):
        errors.append(("manual", "回退参数变更要写明由人工在管控平台或按变更流程执行（manual 填 true）"))
    if not _SCOPE.search(prose):
        errors.append(("risk_reason", "回退参数变更要写明影响面（例如全实例所有会话都回到原值）"))
    return errors


def submission_errors(judgment, ledger: EvidenceLedger) -> Iterator[Tuple[str, str, str]]:
    """(字段, 规则, 原因):提交原文里各条回退处置缺的写法要素。"""
    from .grounding import resolve_action_root, root_ids
    roots = judgment.confirmed_root_causes()
    for i, act in enumerate(judgment.actions):
        root = resolve_action_root(act, roots, ledger)
        ids = tuple(act.evidence_ids) + (tuple(root_ids(root)) if root else ())
        for key, message in prose_errors(act, ledger, ids):
            yield "actions[%d].%s" % (i, key), RULE, message


def rollback_lines(judgment, ledger: EvidenceLedger) -> List[str]:
    """写作素材:已核实的回退处置照写「撤销一次有记录的变更」、原值、影响面与执行途径。"""
    from .grounding import resolve_action_root, root_ids
    roots = judgment.confirmed_root_causes()
    lines = []
    for act in judgment.actions:
        root = resolve_action_root(act, roots, ledger)
        change = verified(act, ledger, tuple(act.evidence_ids) + (tuple(root_ids(root)) if root else ()))
        if change:
            lines.append("- %s：撤销变更记录 %s 的那次修改，回到原值 %s（%s）；%s；%s，写明审批与复查"
                         % (change.param, change.evidence_id, change.old_text, paramchange.moment_text(change),
                            SCOPE_NOTE, MANUAL_NOTE))
    if not lines:
        return []
    return ["", "### 参数回退（撤销一次有记录的变更，不是新的全局调参；正文照写原值、影响面与执行途径）", *lines]
