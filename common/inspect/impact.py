"""本次取证已证实的即时影响独立于根因判断。保留对应的台账编号。"""
from __future__ import annotations

import re
from datetime import datetime

from . import severity

SYNC = re.compile(r"synchronous_commit=on、standby_names=([A-Za-z0-9_-]{1,63})，但当前 0 个 sync 备库")
COMMIT = re.compile(r"(\d+)% \((\d+)/(\d+)\) 在: COMMIT;?", re.I)
FOLLOW = ("请值班团队先恢复同步备主机和进程，核实只读请求及写入积压。保留正在等待提交的业务会话，先核对交易结果，防止重复提交。若需临时降低同步要求，"
          "须评估 RPO 和数据丢失风险并按预案审批。恢复后确认同步备重回 Sync、提交等待消退且写入吞吐量回升。")


def current(ledger, verdict):
    """仅当同一巡检有同节点激活的故障、无可用同步备、同采样的集中提交等待时保留 P0。"""
    if verdict != "confirmed" or not getattr(ledger, "is_inspect", False):
        return None
    items = [it for it in ledger.items if it.confirmed and it.kind == "measured"]
    health = [it for it in items if it.source.split(" ")[0] == "record:gaussdb-health" and it.ts]
    alarms = [it for it in items if it.source == "api:api.tpops.alarm.records" and
              isinstance(it.value, dict) and isinstance(it.value.get("rows"), list)]
    if not health or not alarms:
        return None
    latest = max(i.ts for i in health if i.ts)
    # 同一次完成的快照必须同时包含两项。之后证据只采回一半时不跨快照配对。
    samples = sorted({it.ts for it in health if it.metric == "活跃集中在单条 SQL"}, reverse=True)
    if not samples:
        return None
    group = {it.metric: it for it in health if it.ts == samples[0]}
    sync, hot = group.get("同步提交无可用同步备"), group["活跃集中在单条 SQL"]
    if not sync:
        return None
    missing, blocked = SYNC.fullmatch(str(sync.value)), COMMIT.fullmatch(str(hot.value))
    if not missing or not blocked:
        return None
    share, count, total = map(int, blocked.groups())
    if count < 2 or total < count or not 60 < share <= 100 or abs(count / total * 100 - share) > 1:
        return None
    # 后续快照直接显示同步状态恢复时不能沿用旧判断。
    if any(it.ts > hot.ts and it.metric == "概况" and re.search(r"\bSync\b", str(it.value), re.I) for it in health):
        return None
    alarm = alarms[-1]
    try:
        when = datetime.fromisoformat(hot.ts)
        if max(abs((when - datetime.fromisoformat(t)).total_seconds()) for t in (latest, alarm.ts)) > 300:
            return None
    except (TypeError, ValueError):
        return None
    node = re.compile(r"(?<![\w-])" + re.escape(missing[1]) + r"(?![\w-])", re.ASCII)
    if not any(isinstance(row, dict) and row.get("active") is True and row.get("alarm_name") == "节点故障"
               and node.search(str(row.get("description"))) for row in alarm.value["rows"]):
        return None
    ids = (sync.id, hot.id, alarm.id)
    basis = severity.justification(ids, {it.id: it for it in items}, verdict)
    level = severity.grade(severity.P0, bool(basis), verdict)
    if level != severity.P0:
        return None
    return severity.Graded(f"同步备不可用，{count} 个活跃会话集中在 COMMIT，节点故障告警仍激活",
                           severity.P0, level, True, ids, basis=basis)
