"""变更后巡检的参数变更归因预填(提交块 submit_block 用)。

**为什么要有。** 「参数变更后例行巡检」第 1 轮已取到平台参数修改历史(如 work_mem 64MB → 4MB 的时刻与结果),首诊也
排出了变慢最多的语句,可首诊不出候选原因,提交块原来只能给 healthy 或缺证模板;模型自己拼参数变更根因时,标题、机制
带了没出处的数字被证据门摘掉,参数名跟着没了,确证退成潜在根因,处置里也没写回退原值。这里按台账已有的实测预填:

  1. 变更:台账里的参数变更记录(paramchange,平台参数修改历史优先,其次库内快照间的参数差异),要有新旧值;
     参数要登记了作用机理(config_cause.mechanism_of),否则不预填;
  2. 受害语句:首诊增量清单里增加最多的那条(triage.sql_delta),它就是 primary_object;
  3. 机理读数:受害语句在变更之后带机理写法的实测(如临时文件溢出),以及变更之前同一机理的实例级读数(如变更前一小时
     WDR 的全库临时溢出)。两样都有时按确证预填(四组核对引机理读数,时间吻合再引变更记录与变更前读数);
     缺任何一样就按潜在根因预填,missing 写明还差哪一样、怎么取;
  4. 处置:按变更流程在管控平台把参数回退到变更记录里的原值(证据门 gate3.guc_rollback 认这种写法:引变更记录、写明原值、
     人工执行、影响面)。
标题、机制只用变更记录里的参数名与新旧值、语句号和机理的人话,不写别的数字。预填先用 prepare_submission 过一遍
证据门,过不了就不交出去(返回 None)。
"""
from __future__ import annotations

import datetime as _dt
import re
from typing import Any, Dict, List, Optional, Sequence, Tuple

SQL_DELTA = "triage.sql_delta"
RECORD_HINT = ("record -- gaussdb-wdr collect --focus top-sql 分别取变更前、变更后各一段快照区间（--begin / --end 用"
               "快照号），看这条语句与全库的%s读数")


def _change(ledger: Any) -> Any:
    """台账里的参数变更(要有新旧值、登记了机理):平台参数修改历史优先。"""
    from ..evidence import config_cause, paramchange
    found = [c for c in paramchange.param_changes(ledger.items)
             if c.complete and c.timed and config_cause.mechanism_of(c.param) is not None]
    platform = [c for c in found if c.kind == paramchange.PLATFORM_KIND]
    return (platform or found or [None])[0]


def _victim(ledger: Any) -> Any:
    """首诊增量清单里累计增加最多的语句(有语句号);没有为 None。"""
    rows = [it for it in ledger.items if it.source == SQL_DELTA and it.objects and it.confirmed]
    return max(rows, key=lambda it: float(it.contribution_pct or 0.0)) if rows else None


def _when(item: Any) -> Optional[_dt.datetime]:
    from ..evidence import paramchange
    return paramchange.parse_time(getattr(item, "ts", ""))


def _readings(ledger: Any, change: Any, sql: str, pattern: str) -> Tuple[List[str], List[str]]:
    """(受害语句变更之后的机理读数, 变更之前同一机理的实例级读数) 的编号。"""
    from ..evidence import config_cause, paramchange
    after, before = [], []
    for it in ledger.items:
        if paramchange.is_change_record(it) or not re.search(pattern, it.summary or "", re.I):
            continue
        begin, end = config_cause.window(it)
        if sql in it.objects and begin is not None and begin >= change.end.replace(second=0, microsecond=0):
            after.append(it.id)
        elif set(map(str, it.objects)) <= {"", "实例"} and end is not None and end <= change.begin:
            before.append(it.id)
    return after, before


def _rollback(change: Any, cited: Sequence[str], sql: str, label: str) -> Dict[str, Any]:
    return {"priority": "P2", "owner": "dba", "root_cause_id": "RC1", "kind": "调参数", "target": change.param,
            "text": "由 DBA 按变更流程在管控平台把参数模板的 %s 从 %s 回退到变更前的 %s" % (change.param, change.new,
                                                                           change.old),
            "why": "撤销这次参数变更，%s 回到变更前的值" % change.param,
            "verify": "语句 %s 的单次耗时回到变更前的水平，不再出现%s" % (sql, label),
            "risk_reason": "回退后全实例所有会话的 %s 都回到原值，即恢复到变更前的状态" % change.param,
            "evidence_ids": list(cited), "manual": True, "executor": "DBA", "approval": "需要且待审批"}


def _root(change: Any, sql: str, label: str, ids: Sequence[str]) -> Dict[str, Any]:
    return {"id": "RC1", "title": "%s 由 %s 改成 %s 后语句 %s 变慢（%s）" % (change.param, change.old, change.new, sql, label),
            "primary_object": sql,
            "db_mechanism": "%s 改成 %s 后，语句 %s %s" % (change.param, change.new, sql, label),
            "evidence_ids": list(dict.fromkeys(ids))}


def _gate_ok(ledger: Any, judgment: Dict[str, Any]) -> bool:
    from ..evidence.submission import prepare_submission
    try:
        return bool(prepare_submission(ledger, dict(judgment)).result.ok)
    except Exception:                 # noqa: BLE001 —— 预检本身出错就当没过,不交出去
        return False


def judgment(ledger: Any) -> Optional[Dict[str, Any]]:
    """参数变更 + 受害语句 → 确证(机理读数齐)或潜在根因(缺什么写进 missing),带回退原值的处置;对不上为 None。"""
    from ..evidence import config_cause
    change, victim = _change(ledger), _victim(ledger)
    if change is None or victim is None:
        return None
    pattern, label = config_cause.mechanism_of(change.param)
    sql = str(victim.objects[0])
    after, before = _readings(ledger, change, sql, pattern)
    records = [change.evidence_id]
    if after and before:
        root = dict(_root(change, sql, label, records + before + after + [victim.id]), confirm_check={
            "exists_ids": after[:1], "time_match_ids": records + before + after[:1], "magnitude_ids": after[:1],
            "chain_closed_ids": after[:1]})
        confirmed = {"status": "confirmed", "root_causes": [root],
                     "actions": [_rollback(change, records + after[:1], sql, label)]}
        if _gate_ok(ledger, confirmed):
            return confirmed
    need = "变更之后这条语句出现「%s」的实测" % label if not after else ""
    need += ("、" if need and not before else "") + ("变更之前同一机理的实例级读数" if not before else "")
    root = dict(_root(change, sql, label, records + before + after + [victim.id]),
                missing="%s（%s）" % (need or "把这次变更与语句变慢直接连起来的实测", RECORD_HINT % label))
    potential = {"status": "potential", "root_causes": [root],
                 "actions": [_rollback(change, records + [victim.id], sql, label)]}
    return potential if _gate_ok(ledger, potential) else None


__all__ = ["judgment"]
