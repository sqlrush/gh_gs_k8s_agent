"""本机节点名(pgxc_node_name):主库复制视图里的备节点就按这个名字出现(application_name)。

登录建档时调一次本机的 wdr.node_name(`SHOW pgxc_node_name`,单行),记进档案的
config_layer.replication["node_name"];取不到时退回 config.settings 里的 pgxc_node_name(同一建档已采)。
两处都取不到才把 wdr.node_name 的失败留在跳过项里 —— 只要有一处给出了名字,另一处失败不算降级。
取不到时也记一个空值,表示「建档时取过」,复用缓存时不再反复去取。

复用缓存时旧档案里还没有这一项(本字段之前建的档),登录会顺带补采一次,补上后落盘。
用处见 standby_map.py(主库摘要「备节点 ↔ 实例别名」、备机摘要「本机节点名」)与 standby_probe.py(按需现查)。
"""
from __future__ import annotations

from dataclasses import replace
from typing import Any, List, Optional, Sequence

from ..grmp.safe_call import SafeResult

SCRIPT = "wdr.node_name"
PARAM = "pgxc_node_name"
FIELD = "node_name"


def parse(res: Optional[SafeResult]) -> str:
    """wdr.node_name 的结果 → 节点名;失败或空结果得空串。列名按 pgxc_node_name 取,取不到用第一列。"""
    if res is None or not res.ok or not res.rows:
        return ""
    row = res.rows[0]
    value = row.get(PARAM) if PARAM in row else next(iter(row.values()), "")
    return str(value or "").strip()


def of_profile(profile: Any) -> str:
    """档案里的本机节点名:先看建档时记下的,旧档案退回参数表里的 pgxc_node_name;都没有得空串。"""
    if profile is None:
        return ""
    repl = getattr(getattr(profile, "config_layer", None), "replication", None) or {}
    name = str(repl.get(FIELD) or "").strip()
    if name:
        return name
    params = getattr(profile, "param_layer", None)
    return str(params.get(PARAM) or "").strip() if params is not None else ""


def recorded(profile: Any) -> bool:
    """档案里是否已经有这一项(本字段之后建的档;取过但本机没给出时是空值,同样算有)。"""
    repl = getattr(getattr(profile, "config_layer", None), "replication", None) or {}
    return FIELD in repl


def attach(config_layer: Any, res: Optional[SafeResult], param_layer: Any = None) -> Any:
    """把节点名记进 config_layer.replication(返回新对象,不改入参);两处都没有时记空值(表示取过)。"""
    name = parse(res) or (str(param_layer.get(PARAM) or "").strip() if param_layer is not None else "")
    return replace(config_layer, replication={**dict(config_layer.replication or {}), FIELD: name})


def settle_skipped(skipped: Sequence[str], config_layer: Any) -> List[str]:
    """节点名已经有了(哪怕来自参数表),wdr.node_name 的失败不再算跳过项。"""
    if not str((config_layer.replication or {}).get(FIELD) or "").strip():
        return list(skipped)
    return [item for item in skipped if not item.startswith(SCRIPT + ":")]


def backfill(profile: Any, res: Optional[SafeResult]) -> Any:
    """复用缓存时给旧档案补这一项(取不到也记空值,下次不再补);已有这一项时原样返回。"""
    if recorded(profile):
        return profile
    return replace(profile, config_layer=attach(profile.config_layer, res, profile.param_layer))


__all__ = ["FIELD", "PARAM", "SCRIPT", "attach", "backfill", "of_profile", "parse", "recorded", "settle_skipped"]
