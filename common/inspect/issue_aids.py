"""预填健康问题时按发现代码补的两样东西(提交块 submit_block 用)。

**为什么要有。** 健康检查的发现照抄成健康问题,有两类发现单靠那一条实测交不好:
  · 处置原话里有高风险动作(如同步备不可用时「临时把 synchronous_commit 降为 local」):证据门要求写明人工确认的
    前置条件(「确认……后，再由运维……」),原话没写,整条处置被退回,只剩「由运维恢复备库」,风险也没交代。
    这里给原话补上前置条件与风险本身(RISK_PRECONDITION),其余一字不改;
  · 这类问题要库内、库外两类来源,或要把影响说清的旁证(CORROBORATE,按代码挑台账里已有的实测一起引上):
      - 同步备掉线:库外是平台上那台主机 / 节点 / 组件故障、节点故障告警(摘要里写着故障的);
      - 复制槽积压:平台存储空间(已用 / 总量)、健康检查的日志生成速度(WAL / Write Sources 概况)、程序估算的
        「约 N 天写满」(api:inspect.disk_fill_eta)—— 写满时间要从这几样推出来;
      - 归档落后:可恢复时间段与备份记录 —— 恢复能力的缺口有多长要从它们读出来。
都只认台账里的实测与健康检查的原话,不编数字;表里没有的代码不补。
"""
from __future__ import annotations

import re
from typing import Any, Iterable, List, Mapping, NamedTuple, Optional, Pattern, Sequence, Tuple

from ..mgmt import apis

SYNC_NO_STANDBY = "SYNC_COMMIT_NO_STANDBY"
# 高风险处置原话前补的前置条件(写明风险);插在原话里第一个「由运维 / 由 DBA」之前
RISK_PRECONDITION: Mapping[str, str] = {
    SYNC_NO_STANDBY: "确认业务能接受 RPO 不为 0（主库再故障会丢掉还没同步到备库的事务）后，再",
}
_HANDOVER = re.compile(r"由(?:运维|DBA|dba)")
_FAULT = re.compile(r"ABNORMAL|Down|fault|故障")
MAX_CORROBORATION = 4
FILL_ETA_SOURCE = "api:inspect.disk_fill_eta"      # 程序估算的「约 N 天写满」(common/inspect/fill_eta)


class Rule(NamedTuple):
    sources: Tuple[str, ...]          # 条目的 source(完全相同)
    category: str = ""                # 非空时还要条目的 category 相同(健康检查的维度)
    pattern: Optional[Pattern[str]] = None   # 非空时摘要里要有这种说法


def _api(*names: str) -> Tuple[str, ...]:
    return tuple("api:" + n for n in names)


_SLOT_RULES = (Rule(_api(apis.G_VOLUME)), Rule(("record:gaussdb-health",), "WAL / Write Sources"),
               Rule((FILL_ETA_SOURCE,)))
CORROBORATE: Mapping[str, Tuple[Rule, ...]] = {
    SYNC_NO_STANDBY: (Rule(_api(apis.G_INSTANCES, apis.G_COMPONENTS, apis.T_HOSTS, apis.T_ALARMS), pattern=_FAULT),),
    "WAL_SLOT_INACTIVE": _SLOT_RULES,
    "WAL_SLOT_LAG": _SLOT_RULES,
    "ARCHIVE_LAG": (Rule(_api(apis.G_RESTORE, apis.T_RESTORE)), Rule(_api(apis.G_BACKUPS, apis.T_BACKUPS))),
}


def guarded(code: str, steps: Sequence[str]) -> str:
    """处置原话(分句)里的高风险动作前补上前置条件,整句用「；」连起来;代码不在表里、没有高风险动作、
    或高风险的那句找不到「由运维 / 由 DBA」时为空串(不硬改)。"""
    pre = RISK_PRECONDITION.get(code)
    if not pre or not steps:
        return ""
    from ..evidence.health_disposal import risky
    out: List[str] = []
    for step in steps:
        if risky(step):
            hit = _HANDOVER.search(step)
            if hit is None:
                return ""
            step = step[:hit.start()] + pre + step[hit.start():]
        out.append(step)
    return "；".join(out) if out != list(steps) else ""


def _fits(rule: Rule, item: Any) -> bool:
    return (getattr(item, "source", "") in rule.sources and bool(getattr(item, "confirmed", False))
            and (not rule.category or getattr(item, "category", "") == rule.category)
            and (rule.pattern is None or bool(rule.pattern.search(str(getattr(item, "summary", "") or "")))))


def corroboration(code: str, items: Iterable[Any]) -> List[str]:
    """台账里能给这条发现作佐证的实测编号(按规则的顺序、同一规则取最新的一条,最多 MAX_CORROBORATION 条);
    代码不在表里为空。"""
    rows = list(items)
    out: List[str] = []
    for rule in CORROBORATE.get(code, ()):
        hits = [it.id for it in rows if _fits(rule, it)]
        out += hits if rule.pattern is not None else hits[-1:]
    return list(dict.fromkeys(out))[:MAX_CORROBORATION]


__all__ = ["CORROBORATE", "FILL_ETA_SOURCE", "RISK_PRECONDITION", "Rule", "SYNC_NO_STANDBY", "corroboration", "guarded"]
