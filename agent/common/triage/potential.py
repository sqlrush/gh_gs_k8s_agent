"""首诊判缺证、但台账里有带对象的实测异常时,给潜在根因骨架(status=potential),不再一律给「还不能确定」。

只认首诊自己实测出的异常(winprobe.ANOMALY_METRICS,例如所问时段活跃会话激增,带头号应用);同一段时间里
没有对象的实测(快照对回滚激增、动态内存峰值顶到上限)作为支撑一并引用。确证不了的条件写进 missing。
"""
from __future__ import annotations

from typing import Any, Dict, List, Optional, Sequence

from . import winprobe

MAX_ROOTS = 3
_TITLES = {winprobe.METRIC_ACTIVE_SURGE: "应用 %s 在所问时段活跃会话激增"}
MISSING = "各会话当时的资源用量没有历史可查；需应用侧核对那几分钟的发布、重启、连接池或流量记录"


def _measured(ev) -> bool:
    return ev.kind == "measured" and ev.confirmed


def anomalies(evidence: Sequence[Any]) -> List[Any]:
    """带对象的实测异常(可作潜在根因的落点),按台账顺序,最多 3 条。"""
    return [ev for ev in evidence
            if ev.metric in winprobe.ANOMALY_METRICS and _measured(ev) and ev.objects][:MAX_ROOTS]


def template(evidence: Sequence[Any], kb_tpl: Dict[str, Any]) -> Optional[Dict[str, Any]]:
    """有落点时返回 potential 判断骨架,否则 None(调用方照旧给 inconclusive)。"""
    seeds = anomalies(evidence)
    if not seeds:
        return None
    support = [ev.id for ev in evidence if ev.metric in winprobe.SUPPORT_METRICS and _measured(ev)]
    roots = []
    for i, ev in enumerate(seeds, 1):
        title = _TITLES.get(ev.metric, "%s") % ev.objects[0]
        roots.append({
            "id": "RC%d" % i, "title": title, "primary_object": ev.objects[0], "impact": "",
            "app_view": "", "db_mechanism": "", "evidence_ids": [ev.id, *support], "missing": MISSING,
        })
    return {"status": "potential", "root_causes": roots, "kb_adoption": kb_tpl, "actions": []}
