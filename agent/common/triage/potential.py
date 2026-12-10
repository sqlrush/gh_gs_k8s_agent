"""首诊判缺证、但台账里有带对象的实测异常时,给潜在根因骨架(status=potential),不再一律给「还不能确定」。

只认首诊自己实测出的异常(winprobe.ANOMALY_METRICS,例如所问时段活跃会话激增,带头号应用);同一段时间里
没有对象的实测(快照对回滚激增、动态内存峰值顶到上限)作为支撑一并引用。确证不了的条件写进 missing。

v1.6.2:首诊停止原因原先一律写「本次采样不足以将报告的现象与数据库对象建立因果联系」,和下方 potential 模板对不上,
模型照停止原因写成「查不出」。现在有落点时停止原因写明只能给潜在根因、缺口看模板 missing(gap_reason);引用的实测排在
摘要证据最前(cited),摘要按引用条数加预算(summary.stdout_budget),裁剪时不先丢。支撑里有「动态内存峰值顶到上限」(峰值没有时间)时,missing 写明缺的是
那几分钟的动态内存走势、各会话内存和按应用的连接数走势(白名单只有此刻的值和启动以来的峰值,没有这几样的历史)。
"""
from __future__ import annotations

from typing import Any, Dict, List, Optional, Sequence

from . import winprobe

MAX_ROOTS = 3
_TITLES = {winprobe.METRIC_ACTIVE_SURGE: "应用 %s 在所问时段活跃会话激增"}
MISSING = "各会话当时的资源用量没有历史可查；需应用侧核对那几分钟的发布、重启、连接池或流量记录"
MEMORY_MISSING = ("动态内存峰值是实例启动以来的最大值、没有时间；那几分钟按应用的连接数走势、动态内存走势和各会话内存"
                  "都没有历史可查；需应用侧核对那几分钟的发布、重启、连接池配置或流量记录")
GAP = "首诊实测只能指向潜在根因：所问时段有带对象的实测异常（%s），确证不了它就是所报现象的原因，还缺的证据见下方模板的 missing"


def _measured(ev) -> bool:
    return ev.kind == "measured" and ev.confirmed


def anomalies(evidence: Sequence[Any]) -> List[Any]:
    """带对象的实测异常(可作潜在根因的落点),按台账顺序,最多 3 条。"""
    return [ev for ev in evidence
            if ev.metric in winprobe.ANOMALY_METRICS and _measured(ev) and ev.objects][:MAX_ROOTS]


def _support(evidence: Sequence[Any]) -> List[Any]:
    return [ev for ev in evidence if ev.metric in winprobe.SUPPORT_METRICS and _measured(ev)]


def missing_for(evidence: Sequence[Any]) -> str:
    """还缺的证据:支撑里有已证实的动态内存峰值顶到上限时按内存类写,否则用通用写法。"""
    memory = any(ev.metric == winprobe.METRIC_PEAK_NEAR for ev in _support(evidence))
    return MEMORY_MISSING if memory else MISSING


def _title(ev) -> str:
    return _TITLES.get(ev.metric, "%s") % ev.objects[0]


def cited(evidence: Sequence[Any]) -> List[str]:
    """potential 模板会引用的证据编号(落点在前、支撑在后);没有落点时为空。"""
    seeds = anomalies(evidence)
    return [ev.id for ev in [*seeds, *_support(evidence)]] if seeds else []


def gap_reason(evidence: Sequence[Any]) -> str:
    """首诊判缺证时的停止原因:有落点就写明只能给潜在根因、缺口看模板 missing;没有落点返回空串(调用方用原写法)。
    缺口本身不写进停止原因:摘要只有 2 KB,停止原因写长了,模板引用的那几条实测会被裁掉。"""
    seeds = anomalies(evidence)
    if not seeds:
        return ""
    return GAP % "；".join(_title(ev) for ev in seeds)


def template(evidence: Sequence[Any], kb_tpl: Dict[str, Any]) -> Optional[Dict[str, Any]]:
    """有落点时返回 potential 判断骨架,否则 None(调用方照旧给 inconclusive)。"""
    seeds = anomalies(evidence)
    if not seeds:
        return None
    support = [ev.id for ev in _support(evidence)]
    missing = missing_for(evidence)
    roots = []
    for i, ev in enumerate(seeds, 1):
        roots.append({
            "id": "RC%d" % i, "title": _title(ev), "primary_object": ev.objects[0], "impact": "",
            "app_view": "", "db_mechanism": "", "evidence_ids": [ev.id, *support], "missing": missing,
        })
    return {"status": "potential", "root_causes": roots, "kb_adoption": kb_tpl, "actions": []}
