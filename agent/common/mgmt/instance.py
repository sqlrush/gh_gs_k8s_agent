"""按 dataIp 在管控平台上认出本实例:实例 id、节点(id、角色、状态、IP)、版本、状态(巡检镜像设计 §4.2)。

**所有要 instance_id / node_id 的接口都经这里取,调用方不传 id。** 平台的 id 是环境数据(与白名单脚本 id 同理,
client.py 模块说明),只能现查;一次巡检内缓存(会话 memo)。

匹配规则:先看实例的 private_ips 有没有 dataIp(数组,或像文档样例那样一个元素里用「 / 」拼了几个),再看各节点的 IP 字段。平台文档里节点没写 IP 字段名,
实际返回因版本而异,所以 NODE_IP_KEYS 列了常见的几种,都认。匹配不到 → no_instance,不猜「大概是这台」。

接口选择:先 api.gaussdb.instance.list,**没开通**再试 api.tpops.instance.list(§4.4 表第 1 行);
前者开通了但报错 / 超时,不换平台 —— 换了也多半是同一个平台网关的问题,还会让同一次巡检的数据出处混着两边。
"""
from __future__ import annotations

import dataclasses
import re
from typing import Any, Dict, List, Mapping, Optional, Sequence, Tuple

from ..grmp.errors import NOT_ENABLED
from . import apis, flatten
from .result import NO_INSTANCE, MgmtResult
from .session import MgmtSession

PAGE_SIZE = 100
MAX_PAGES = 5                     # 500 个实例还找不到,多半是 dataIp 不是业务 IP,再翻也是白耗时
NODE_IP_KEYS = ("data_ip", "private_ip", "private_ips", "ip", "host_ip", "private_address", "address")
# 一个元素里拼了几个 IP 的写法(文档样例的形状:"192.0.2.9 / 192.0.2.10 / 192.0.2.11"):按这些分隔符拆开再比
_IP_SEPARATORS = re.compile(r"\s*[/,;，、]\s*|\s+")
PRIMARY_ROLES = frozenset({"master", "primary", "leader"})
STANDBY_ROLES = frozenset({"slave", "standby", "secondary", "follower", "cascade_standby"})


@dataclasses.dataclass(frozen=True)
class Node:
    id: str
    name: str = ""
    role: str = ""                # primary / standby / 平台原值(小写)
    status: str = ""
    ip: str = ""
    raw_role: str = ""
    host: str = ""                # 节点所在主机名(TPOPS 节点带 hostname;对主机列表用)
    ips: Tuple[str, ...] = ()     # 节点的全部 IP(监控曲线的 series 按节点数据 IP 分,要按它归到节点)


@dataclasses.dataclass(frozen=True)
class InstanceInfo:
    api: str
    instance_id: str
    name: str = ""
    status: str = ""
    version: str = ""
    kernel_version: str = ""
    type: str = ""
    port: Any = None
    private_ips: Tuple[str, ...] = ()
    nodes: Tuple[Node, ...] = ()
    config_id: str = ""
    matched_by: str = ""

    def node_ids(self, which: Optional[str] = None) -> Tuple[str, ...]:
        """节点 id:which 为空给全部;'primary' / 'standby' 按角色;否则按节点 id / 名字 / IP 精确匹配。"""
        if not which:
            return tuple(n.id for n in self.nodes if n.id)
        key = str(which).strip().lower()
        if key in ("primary", "standby"):
            return tuple(n.id for n in self.nodes if n.role == key and n.id)
        return tuple(n.id for n in self.nodes if key in (n.id.lower(), n.name.lower(), n.ip.lower()) and n.id)

    def primary_node(self) -> str:
        ids = self.node_ids("primary") or self.node_ids()
        return ids[0] if ids else ""


@dataclasses.dataclass(frozen=True)
class Located:
    """实例定位的结果:info 有值即定位成功;result 是 instance_info 那次的 MgmtResult(失败时说明原因)。"""

    info: Optional[InstanceInfo]
    result: MgmtResult


def norm_role(raw: Any) -> str:
    role = str(raw or "").strip().lower()
    if role in PRIMARY_ROLES:
        return "primary"
    if role in STANDBY_ROLES:
        return "standby"
    return role


def _ips(value: Any) -> Tuple[str, ...]:
    """IP 字段 → IP 元组:数组、单个串、一个串里用「 / 」等拼了几个 IP,都认。"""
    items = value if isinstance(value, (list, tuple)) else ([] if value in (None, "") else [value])
    return tuple(ip for x in items for ip in _IP_SEPARATORS.split(str(x).strip()) if ip)


def node_ips(node: Mapping[str, Any]) -> Tuple[str, ...]:
    return tuple(ip for key in NODE_IP_KEYS for ip in _ips(node.get(key)))


def _node(raw: Mapping[str, Any]) -> Node:
    ips = node_ips(raw)
    return Node(id=str(raw.get("id") or raw.get("node_id") or ""), name=str(raw.get("name") or ""),
                role=norm_role(raw.get("role")), status=str(raw.get("status") or ""),
                ip=ips[0] if ips else "", raw_role=str(raw.get("role") or ""),
                host=str(raw.get("hostname") or raw.get("host_name") or ""), ips=ips)


def match(instances: Sequence[Mapping[str, Any]], data_ip: str) -> Tuple[Optional[Mapping[str, Any]], str]:
    """在实例列表里找 dataIp:先实例的 private_ips,再节点 IP。返回 (实例, 命中方式);找不到 (None, '')。"""
    ip = str(data_ip or "").strip()
    if not ip:
        return None, ""
    for inst in instances:
        if ip in _ips(inst.get("private_ips")):
            return inst, "private_ips"
    for inst in instances:
        if any(ip in node_ips(n) for n in flatten.records(inst, "nodes")):
            return inst, "node_ip"
    return None, ""


def to_info(api: str, inst: Mapping[str, Any], matched_by: str) -> InstanceInfo:
    nodes = tuple(_node(n) for n in flatten.records(inst, "nodes"))
    return InstanceInfo(
        api=api, instance_id=str(inst.get("id") or inst.get("instance_id") or ""),
        name=str(inst.get("name") or ""), status=str(inst.get("status") or ""),
        version=str(flatten.first(inst, "datastore.version", "version", default="")),
        kernel_version=str(flatten.first(inst, "datastore.complete_kernel_version", default="")),
        type=str(inst.get("type") or ""), port=flatten.num(inst.get("port")),
        private_ips=_ips(inst.get("private_ips")), nodes=nodes,
        config_id=str(flatten.first(inst, "configuration_id", "config_id", "configuration.id", default="")),
        matched_by=matched_by)


def info_rows(info: InstanceInfo, data_ip: str) -> List[Dict[str, Any]]:
    """一节点一行(实例字段重复带上,与 SQL 结果同一口径);没有节点信息时一行。"""
    base = {"instance_id": info.instance_id, "instance_name": info.name, "instance_status": info.status,
            "version": info.version, "kernel_version": info.kernel_version, "type": info.type, "port": info.port,
            "private_ips": ", ".join(info.private_ips), "matched_by": info.matched_by}
    if not info.nodes:
        return [{**base, "node_id": None, "node_name": None, "role": None, "node_status": None, "node_ip": None,
                 "is_target": None}]
    return [{**base, "node_id": n.id, "node_name": n.name, "role": n.role or n.raw_role, "node_status": n.status,
             "node_ip": n.ip or None, "is_target": bool(n.ip) and n.ip == data_ip} for n in info.nodes]


def _scan(s: MgmtSession, api: str) -> Tuple[Optional[Mapping[str, Any]], str, MgmtResult, int]:
    """翻页找本实例。返回 (实例, 命中方式, 最后一页的结果, 已看过的实例数)。某页失败就停,带回那页的结果。"""
    seen, last = 0, None
    for page in range(MAX_PAGES):
        last = s.fetch(api, {"offset": page * PAGE_SIZE, "limit": PAGE_SIZE})
        if not last.ok:
            return None, "", last, seen
        items = flatten.records(last.raw, "instances")
        seen += len(items)
        found, how = match(items, s.data_ip)
        total = flatten.num(flatten.get(last.raw, "total_count"))
        if found is not None or len(items) < PAGE_SIZE or (total is not None and seen >= total):
            return found, how, last, seen
    return None, "", last, seen


def _locate(s: MgmtSession) -> Located:
    candidates = apis.PREFER["instances"]
    api = s.pick(*candidates)
    if api is None:
        return Located(None, s.not_enabled(*candidates))
    if not s.data_ip:
        return Located(None, s.fail(api, NO_INSTANCE, "没有 dataIp,无法在管控平台上匹配实例"))
    found, how, last, seen = _scan(s, api)
    while last.status == NOT_ENABLED:    # 平台答复本环境未开通(HTTP 501):与清单里没有同等对待,换下一个平台
        api = s.pick(*candidates)        # 会话已把刚才那个记为未开通,pick 不会再选它
        if api is None:
            return Located(None, s.settle(last))
        found, how, last, seen = _scan(s, api)
    if not last.ok:
        return Located(None, s.settle(last))
    if found is None:
        note = "管控平台实例列表(看了 %d 个实例)里没有 IP 为 %s 的实例或节点" % (seen, s.data_ip)
        return Located(None, s.fail(api, NO_INSTANCE, note))
    info = to_info(api, found, how)
    if not info.instance_id:
        return Located(None, s.fail(api, NO_INSTANCE, "匹配到的实例没有 id 字段,平台返回的形状与文档不符"))
    return Located(info, s.finish(last, info_rows(info, s.data_ip)))


def locate(s: MgmtSession) -> Located:
    """本次会话内只定位一次。"""
    return s.memo("instance", lambda: _locate(s))


def target(s: MgmtSession, *candidates: str) -> Tuple[Optional[str], Optional[InstanceInfo], Optional[MgmtResult]]:
    """家族函数的开场:按顺序选开通了的接口,再定位实例。返回 (api, info, 失败结果);失败结果非空时调用方直接返回它
    (已记账:都没开通记 not_enabled,定位不到记 no_instance)。"""
    api = s.pick(*candidates)
    if api is None:
        return None, None, s.not_enabled(*candidates)
    loc = locate(s)
    if loc.info is None:
        return api, None, s.blocked(api, loc.result)
    return api, loc.info, None


def instance_info(s: MgmtSession, start: Optional[str] = None, end: Optional[str] = None, **kw: Any) -> MgmtResult:
    """本实例在管控平台上的身份:先调 api.gaussdb.instance.list,没开通再调 api.tpops.instance.list,按 dataIp 匹配。

    rows 一节点一行:instance_id、instance_name、instance_status、version(大版本)、kernel_version、type、port、
    private_ips(逗号分隔)、matched_by(private_ips / node_ip)、node_id、node_name、role(primary / standby / 平台原值)、
    node_status、node_ip、is_target(该节点 IP 就是 dataIp)。匹配不到 → status=no_instance。start / end 不用。"""
    return locate(s).result
