"""参数变更作根因相关单测共用的台账与判断(通用假名字、假时刻)。

世界:10:00–11:00 之间(快照 101 → 102)把 work_mem 从 65536 kB 改成 4096 kB;之后语句 1001 每次排序写临时文件,
12:00–13:00 这条语句临时文件溢出 5000 MiB;变更前 09:00–10:00 全库只有 40 MiB。
"""
from __future__ import annotations

import json
from typing import Any, Dict, Iterable, List

from common.evidence.ledger import EvidenceItem, EvidenceLedger
from common.skillrecord.changes import CAT_GUC, CAT_OVERRIDES

QUERY = "参数变更以后语句 1001 变慢了，看看原因"
WINDOW = {"begin": "2030-01-02 09:00:00", "end": "2030-01-02 13:30:00", "mode": "window"}
TIMED_SCOPE = "WDR 快照 101 → 102（2030-01-02 10:00:00 – 2030-01-02 11:00:00）之间"
UNTIMED_SCOPE = "所给两次 WDR 快照之间（输出里没有快照号与时刻）"


def item(eid: str, source: str, category: str, metric: str, value: Any, objects: Iterable[str], summary: str,
         ts: str = "") -> EvidenceItem:
    return EvidenceItem.from_dict({"id": eid, "source": source, "kind": "measured", "category": category,
                                   "metric": metric, "value": value, "objects": list(objects), "summary": summary,
                                   "confirmed": True, "ts": ts})


def guc_record(eid: str = "E1", scope: str = TIMED_SCOPE, param: str = "work_mem", old: str = "65536",
               new: str = "4096", unit: str = "kB") -> EvidenceItem:
    summary = "%s，%s：%s 的 新值 = %s（旧值=%s，单位=%s，生效方式=user）" % (scope, CAT_GUC, param, new, old, unit)
    ts = "2030-01-02 11:00:00" if scope == TIMED_SCOPE else ""
    return item(eid, "record:gaussdb-changes", CAT_GUC, "新值", new, [param], summary, ts)


def override_record(eid: str = "E1") -> EvidenceItem:
    summary = ("此刻的覆盖设置（系统表里没有设置时间，不能据此判断是不是回溯窗口内设的），%s：work_mem 的 覆盖值 = 4MB"
               "（作用范围=账号 app_user）" % CAT_OVERRIDES)
    return item(eid, "record:gaussdb-changes", CAT_OVERRIDES, "覆盖值", "4MB", ["work_mem"], summary)


def avg_ms(eid: str = "E2") -> EvidenceItem:
    return item(eid, "record:gaussdb-topsql span --by time", "Top SQL（时段增量）", "avg_ms", 160.0, ["1001"],
                "评估时段 2030-01-02 10:00:00 – 2030-01-02 13:00:00，Top SQL（时段增量）：1001 的 avg_ms（平均耗时(毫秒)）= 160.0",
                "2030-01-02 13:00:00")


def calls(eid: str = "E3") -> EvidenceItem:
    return item(eid, "record:gaussdb-topsql span --by time", "Top SQL（时段增量）", "calls", 3000, ["1001"],
                "评估时段 2030-01-02 10:00:00 – 2030-01-02 13:00:00，Top SQL（时段增量）：1001 的 calls（调用次数）= 3000",
                "2030-01-02 13:00:00")


def spill_after(eid: str = "E4", amount: str = "5000.00MiB") -> EvidenceItem:
    return item(eid, "record:gaussdb-wdr collect", "Database Stat", "临时文件溢出", amount, ["1001"],
                "WDR 快照 103 → 104（2030-01-02 12:00 – 2030-01-02 13:00，60 分钟），Database Stat：1001 的 临时文件溢出 = %s"
                "（发现 WDR_TEMP_SPILL，阈值 >2048.00MiB）" % amount, "2030-01-02 13:00:00")


def scan_after(eid: str = "E4") -> EvidenceItem:
    """受害语句变慢,但读数说的是物理读而不是临时文件(没有 work_mem 的机理)。"""
    return item(eid, "record:gaussdb-wdr collect", "Top SQL", "物理读", 5000, ["1001"],
                "WDR 快照 103 → 104（2030-01-02 12:00 – 2030-01-02 13:00，60 分钟），Top SQL：1001 的 物理读 = 5000"
                "（发现 WDR_TOPSQL_IO，扫描读盘多）", "2030-01-02 13:00:00")


def spill_before(eid: str = "E5", amount: str = "40.00MiB") -> EvidenceItem:
    return item(eid, "record:gaussdb-wdr collect", "Database Stat", "概况", "临时溢出 %s" % amount, ["实例"],
                "WDR 快照 100 → 101（2030-01-02 09:00 – 2030-01-02 10:00，60 分钟），Database Stat 概况：commit 100 / "
                "rollback 1、死锁 0、临时溢出 %s、命中率 99.4%%" % amount, "2030-01-02 10:00:00")


def platform_history(eid: str = "E6", at: str = "2030-01-02 10:20:00") -> EvidenceItem:
    rows = [{"parameter_name": "work_mem", "old_value": "64MB", "new_value": "4MB", "update_result": "SUCCESS",
             "updated_at": at, "config_id": "cfg-demo"}]
    value = {"api": "api.gaussdb.config.change_history", "count": 1, "fetched_at": "2030-01-02 13:10:00", "rows": rows}
    return item(eid, "api:api.gaussdb.config.change_history", "inspect", "change", value, [],
                "取到 1 条：parameter_name=work_mem，old_value=64MB，new_value=4MB，update_result=SUCCESS", at)


def ledger(items: Iterable[EvidenceItem], query: str = QUERY) -> EvidenceLedger:
    return EvidenceLedger(ledger_id="L-param", instance_key="k", env_summary="示例实例｜GaussDB 505.2.1，主库",
                          items=tuple(items), query_text=query, eval_window=dict(WINDOW))


def standard_items() -> List[EvidenceItem]:
    return [guc_record(), avg_ms(), calls(), spill_after(), spill_before()]


def root(evidence=("E1", "E2", "E4"), time_match=("E1", "E5", "E4"), **over) -> Dict[str, Any]:
    base = {"id": "RC1", "title": "work_mem 由 64MB 改成 4MB 后语句 1001 排序落盘变慢", "primary_object": "1001",
            "app_view": "调用语句 1001 的业务变慢", "db_mechanism": "work_mem 改小后语句 1001 的排序放不下内存，写临时文件",
            "impact": "语句 1001 变慢", "evidence_ids": list(evidence),
            "confirm_check": {"exists_ids": ["E3"], "time_match_ids": list(time_match), "magnitude_ids": ["E2", "E4"],
                              "chain_closed_ids": ["E4"]}}
    return {**base, **over}


def action(text: str, **over) -> Dict[str, Any]:
    base = {"priority": "P2", "owner": "app", "root_cause_id": "RC1", "kind": "调参数", "target": "work_mem",
            "text": text, "why": "排序放不下内存时写临时文件", "verify": "复查语句 1001 的临时文件溢出",
            "risk_reason": "只影响这一类会话", "evidence_ids": ["E1", "E4"], "manual": True,
            "executor": "应用侧", "approval": "需要且待审批"}
    return {**base, **over}


def judgment(roots=None, actions=()) -> Dict[str, Any]:
    return json.loads(json.dumps({"status": "confirmed", "root_causes": [roots or root()], "actions": list(actions)}))


SESSION = "由应用在执行语句 1001 的会话里单独设置 work_mem = 64MB"
ROLLBACK = "由 DBA 按变更流程在管控平台把 work_mem 从 4MB 回退到变更前的 64MB"
ROLLBACK_RISK = "回退后全实例所有会话都回到原值"
