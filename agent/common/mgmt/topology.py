"""对象槽(①)的库外来源:组件、主机、主备平衡、空间水位、容灾(巡检镜像设计 §3.2、§4.4 表第 2–4、9、19 行)。

统一签名 fn(s, start=None, end=None, **kw) -> MgmtResult;这几项都是「此刻状态」,start / end 不用。
要实例 id 的一律经 instance.locate 取;定位不到时 status=no_instance,不调平台。
"""
from __future__ import annotations

import dataclasses
from typing import Any, Dict, FrozenSet, Iterable, List, Mapping, Optional, Sequence

from . import apis, flatten, instance
from .result import MgmtResult
from .session import MgmtSession

COMPONENT_PAGE = 100
HOST_PAGE = 100
MAX_UNMATCHED_HOSTS = 50          # 主机对不上本实例时最多列这么多台(平台可能纳管上百台,全列会把上下文挤爆)
HOST_IP_KEYS = ("data_ip", "data_ipv6")   # 主机的 ip 对象里拿来对节点 IP 的(管理 IP、浮动 IP 不对)
DEFAULT_DISASTER_TYPE = "stream"  # GaussDB 流式容灾;现场若是别的类型由调用方传 disaster_type


def _component_rows(raw: Any) -> List[Dict[str, Any]]:
    """组件响应 → 一组件一行。GaussDB 的是 {nodes: [...]},TPOPS 的顶层是数组 [{nodes: [...]}],两种都认。"""
    groups = raw if isinstance(raw, list) else [raw]
    rows: List[Dict[str, Any]] = []
    for group in groups:
        for node in flatten.records(group, "nodes"):
            base = {"node_id": node.get("id"), "node_name": flatten.first(node, "name", "hostname"),
                    "node_status": node.get("status"), "availability_zone": node.get("availability_zone_id")}
            comps = flatten.records(node, "components") or [{}]
            rows.extend({**base, "component_id": c.get("id"), "component_type": c.get("type"),
                         "role": instance.norm_role(c.get("role")) or None, "raw_role": c.get("role"),
                         "component_status": c.get("status"), "detail": c.get("detail")} for c in comps)
    return rows


def components(s: MgmtSession, start: Optional[str] = None, end: Optional[str] = None, **kw: Any) -> MgmtResult:
    """实例的组件(CN / DN / GTM / CM / ETCD)及状态。先 api.gaussdb.instance.components,没开通用
    api.tpops.instance.components。

    rows 一组件一行:node_id、node_name(节点名或主机名)、node_status、availability_zone、component_id(如 dn_6001)、
    component_type、role(primary / standby / 平台原值)、raw_role(平台原值)、component_status、detail(状态详情)。
    节点下没有组件时也出一行,组件列为空。"""
    api, info, fail = instance.target(s, *apis.PREFER["components"])
    if fail is not None:
        return fail
    res = s.fetch(api, {"instance_id": info.instance_id, "limit": COMPONENT_PAGE, "offset": 0})
    if not res.ok:
        return s.settle(res)
    return s.finish(res, _component_rows(res.raw))


@dataclasses.dataclass(frozen=True)
class _HostKeys:
    """把主机对到本实例用的几样东西(都已转小写)。"""

    instance_id: str
    node_ids: FrozenSet[str]
    ips: FrozenSet[str]
    names: FrozenSet[str]


def _lower(values: Iterable[Any]) -> FrozenSet[str]:
    return frozenset(str(x).strip().lower() for x in values if str(x or "").strip())


def _keys(info: instance.InstanceInfo, extra_names: Iterable[str] = ()) -> _HostKeys:
    nodes = info.nodes
    return _HostKeys(instance_id=str(info.instance_id or "").strip().lower(),
                     node_ids=_lower(n.id for n in nodes),
                     ips=_lower(ip for n in nodes for ip in (n.ips or (n.ip,))),
                     names=_lower([x for n in nodes for x in (n.id, n.name, n.host)] + list(extra_names)))


def _host_ips(h: Mapping[str, Any]) -> FrozenSet[str]:
    ip = h.get("ip") if isinstance(h.get("ip"), Mapping) else {}
    return _lower(ip.get(k) for k in HOST_IP_KEYS)


def _related(h: Mapping[str, Any], keys: _HostKeys) -> bool:
    """文档里主机自带 instance_id、node_id、ip.data_ip:按它们对;老版本没有这几项时按主机 id / 别名对节点的各种叫法。"""
    if keys.instance_id and str(h.get("instance_id") or "").strip().lower() == keys.instance_id:
        return True
    if str(h.get("node_id") or "").strip().lower() in keys.node_ids or _host_ips(h) & keys.ips:
        return True
    return bool(_lower((h.get("id"), h.get("name"))) & keys.names)


def _component_hosts(s: MgmtSession, info: instance.InstanceInfo) -> List[str]:
    """组件接口给的节点名 / 主机名(TPOPS 节点带 hostname)。只在按主机自带字段对不上时才多调这一次;不通就算了。"""
    api = s.pick(*apis.PREFER["components"])
    if api is None:
        return []
    res = s.fetch(api, {"instance_id": info.instance_id, "limit": COMPONENT_PAGE, "offset": 0})
    return [str(r["node_name"]) for r in _component_rows(res.raw) if r.get("node_name")] if res.ok else []


def _related_hosts(s: MgmtSession, info: instance.InstanceInfo,
                   items: Sequence[Mapping[str, Any]]) -> List[Mapping[str, Any]]:
    found = [h for h in items if _related(h, _keys(info))]
    if found:
        return found
    keys = _keys(info, _component_hosts(s, info))
    return [h for h in items if _related(h, keys)]


def _host_row(h: Mapping[str, Any], related: bool) -> Dict[str, Any]:
    ip = h.get("ip") if isinstance(h.get("ip"), Mapping) else {}
    return {"host_id": h.get("id"), "host_name": h.get("name"), "node_id": h.get("node_id") or None,
            "data_ip": ip.get("data_ip") or None, "data_center_id": h.get("data_center_id"),
            "type": h.get("type"), "os_version": flatten.get(h, "os.os_version"),
            "vcpus": flatten.num(flatten.get(h, "spec.vcpus")), "mem": flatten.num_or_raw(flatten.get(h, "spec.mem")),
            "status": h.get("status"), "related": related}


def hosts(s: MgmtSession, start: Optional[str] = None, end: Optional[str] = None, **kw: Any) -> MgmtResult:
    """本实例所在的主机及状态(api.tpops.host.list,只有 TPOPS 有)。

    对主机:文档里每台主机带 instance_id、node_id、ip.data_ip,按它们对本实例(实例 id、节点 id、节点 IP);
    都没对上(老版本不带这几项)再按主机 id / 别名对节点 id、节点名、组件主机名。对上的才列;一台都对不上时
    列平台前 MAX_UNMATCHED_HOSTS 台并在 note 里说明(related=false)。
    rows:host_id、host_name、node_id(主机上的节点,平台给的)、data_ip(主机数据 IP)、data_center_id(机房)、type、
    os_version、vcpus(核)、mem(GB;文档字段表未写单位,三个版本的示例都是 GB 整数,认不出数的原值照给)、
    status(平台原值,如「使用中」)、related(是否对上本实例)。"""
    api = apis.T_HOSTS
    if not s.pick(api):
        return s.not_enabled(api)
    res = s.fetch(api, {"limit": HOST_PAGE, "offset": 0})
    if not res.ok:
        return s.settle(res)
    items = flatten.records(res.raw, "hosts")
    loc = instance.locate(s)
    related = _related_hosts(s, loc.info, items) if loc.info is not None else []
    if related:
        return s.finish(res, [_host_row(h, True) for h in related],
                        flatten.window_note(len(items), len(related), "与本实例相关的"))
    why = "定位不到本实例" if loc.info is None else "主机与本实例节点对不上(实例 id、节点 id、IP、主机名都没对上)"
    note = "%s,列出平台主机前 %d 台(共 %d 台)供参考" % (why, min(len(items), MAX_UNMATCHED_HOSTS), len(items))
    return s.finish(res, [_host_row(h, False) for h in items[:MAX_UNMATCHED_HOSTS]], note)


def ha_balance(s: MgmtSession, start: Optional[str] = None, end: Optional[str] = None, **kw: Any) -> MgmtResult:
    """主备是否平衡(api.gaussdb.instance.ha_balance,只有 GaussDB 管理面有)。切换后失衡常是单机负载偏高的原因。

    rows 一行:instance_id、balanced(布尔;平台没给时为 None)。"""
    api, info, fail = instance.target(s, apis.G_HA_BALANCE)
    if fail is not None:
        return fail
    res = s.fetch(api, {"instance_id": info.instance_id})
    if not res.ok:
        return s.settle(res)
    balanced = flatten.get(res.raw, "balanced")
    return s.finish(res, [{"instance_id": info.instance_id, "balanced": balanced if isinstance(balanced, bool)
                           else {"true": True, "false": False}.get(str(balanced).lower())}])


def storage_usage(s: MgmtSession, start: Optional[str] = None, end: Optional[str] = None, **kw: Any) -> MgmtResult:
    """实例存储空间水位(api.gaussdb.instance.volume_usage)。库内取不到磁盘总量时,估写满时间要靠它。

    rows 一行:instance_id、used_gb、total_gb(GB,数值)、used_pct(百分比,保留两位;总量为 0 或缺失时为 None)。"""
    api, info, fail = instance.target(s, apis.G_VOLUME)
    if fail is not None:
        return fail
    res = s.fetch(api, {"instance_id": info.instance_id})
    if not res.ok:
        return s.settle(res)
    used, total = flatten.num(flatten.get(res.raw, "used")), flatten.num(flatten.get(res.raw, "total"))
    pct = round(used * 100.0 / total, 2) if used is not None and total else None
    return s.finish(res, [{"instance_id": info.instance_id, "used_gb": used, "total_gb": total, "used_pct": pct}])


def dr_status(s: MgmtSession, start: Optional[str] = None, end: Optional[str] = None, *,
              disaster_type: str = DEFAULT_DISASTER_TYPE, synchronization_id: Optional[str] = None,
              **kw: Any) -> MgmtResult:
    """容灾链路实时状态:先 api.gaussdb.dr.monitor,没开通用 api.tpops.dr.monitor。没配容灾的实例平台会报错
    (status=platform_error),note 里是平台原话。

    rows 一行:instance_id、status(容灾状态)、rpo、rto、rpo_threshold、rto_threshold(秒;文档字段表未写单位,
    两份示例 rpo_threshold "10"、rto_threshold "900" 只有按秒说得通;能转成数的转成数)、
    switchover_progress、failover_progress(切换 / 升主进度)。"""
    api, info, fail = instance.target(s, *apis.PREFER["dr"])
    if fail is not None:
        return fail
    params = {"instance_id": info.instance_id, "disaster_type": disaster_type}
    if api == apis.T_DR and synchronization_id:
        params = {**params, "synchronization_id": synchronization_id}
    res = s.fetch(api, params)
    if not res.ok:
        return s.settle(res)
    raw = res.raw if isinstance(res.raw, Mapping) else {}
    row = {"instance_id": raw.get("instance_id") or info.instance_id, "status": raw.get("status"),
           **{k: flatten.num_or_raw(raw.get(k)) for k in ("rpo", "rto", "rpo_threshold", "rto_threshold")},
           "switchover_progress": raw.get("switchover_progress"), "failover_progress": raw.get("failover_progress")}
    return s.finish(res, [row])
