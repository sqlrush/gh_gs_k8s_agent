"""平台侧看到的节点:每个节点一份 State、主机状态、实例与组件状态、机房、主备平衡;外加按世界缓存的小工具。

世界里的三个实例(主库、同步备、异步备)是平台上同一个集中式实例的三个节点(model/platform_ids.py)。
平台接口按实例或节点返回,不随调用方连在哪台实例上变化,所以每个节点各取一份 State(同一时刻、同一时钟)。

状态口径(平台侧剧本 platform.hosts 给主机状态时间线,默认全程 normal):
  - 主机 normal → 节点正常;fault(宕机)→ 节点 ABNORMAL、组件 Down、该节点监控无数据;
    abnormal(主机在线、组件异常)→ 节点 ABNORMAL、DN 组件 Down,监控照常有数据;
  - 实例状态:有节点不正常 → ABNORMAL;否则有全量备份在跑 → BACKING UP(由 platform_backup 判断后传入);否则 ACTIVE;
  - 机房:主库与同步备在 DC01,异步备在 DC02(统一环境 dn_6003 是异地机房的异步备);
  - 主备平衡:主库落在编号最小的 DN 上为平衡。
"""
from __future__ import annotations

import collections
import threading
import weakref
from dataclasses import dataclass
from typing import Any, Callable, Dict, Hashable, List, Optional, Tuple

from . import platform_ids, platform_spec
from .platform_ids import GAUSSDB, TPOPS, NodeIds, PlatformIds  # noqa: F401  GAUSSDB / TPOPS 供投影器取节点名
from .platform_spec import PlatformSpec

HOST_NORMAL, HOST_FAULT, HOST_ABNORMAL = "normal", "fault", "abnormal"
INSTANCE_ACTIVE, INSTANCE_ABNORMAL, INSTANCE_BACKING_UP = "ACTIVE", "ABNORMAL", "BACKING UP"
DC_LOCAL, DC_REMOTE = "DC01", "DC02"
AZ_LOCAL, AZ_REMOTE = "az1", "az2"
CACHE_SIZE = 20000


# -- 按世界缓存 ------------------------------------------------------------------------

_MEMO: "weakref.WeakKeyDictionary[Any, collections.OrderedDict]" = weakref.WeakKeyDictionary()
_MEMO_LOCK = threading.Lock()


def memo(model: Any, key: Hashable, fn: Callable[[], Any]) -> Any:
    """按世界缓存一个确定的派生量(同一世界、同一键结果不变),最近用过的留 CACHE_SIZE 条。"""
    with _MEMO_LOCK:
        table = _MEMO.get(model)
        if table is None:
            table = collections.OrderedDict()
            _MEMO[model] = table
        if key in table:
            table.move_to_end(key)
            return table[key]
    value = fn()
    with _MEMO_LOCK:
        table[key] = value
        while len(table) > CACHE_SIZE:
            table.popitem(last=False)
    return value


# -- 节点 --------------------------------------------------------------------------

@dataclass(frozen=True)
class NodeView:
    ids: NodeIds
    is_standby: bool
    sync: bool
    host_status: str          # normal / fault / abnormal

    @property
    def name(self) -> str:
        return self.ids.node_name

    @property
    def up(self) -> bool:
        """主机在线(fault 才算不在线;abnormal 是在线但组件异常)。"""
        return self.host_status != HOST_FAULT

    @property
    def healthy(self) -> bool:
        return self.host_status == HOST_NORMAL

    @property
    def dc(self) -> str:
        return DC_REMOTE if self.is_standby and not self.sync else DC_LOCAL

    @property
    def az(self) -> str:
        return AZ_REMOTE if self.dc == DC_REMOTE else AZ_LOCAL


def ids(st) -> PlatformIds:
    return platform_ids.ids_for(st.model)


def spec(st) -> PlatformSpec:
    return platform_spec.spec_for(st.model)


def node_view(st, node_name: str, t: float) -> NodeView:
    nid = ids(st).node_by_name(node_name)
    if nid is None:
        raise KeyError(node_name)
    inst = st.model.doc.instance(nid.instance)
    return NodeView(nid, inst.is_standby, inst.sync, spec(st).host_status(node_name, t))


def nodes(st, t: float) -> List[NodeView]:
    """全部节点,主节点在前,其余按世界里的顺序。"""
    out = [node_view(st, n.node_name, t) for n in ids(st).nodes]
    return sorted(out, key=lambda v: v.is_standby)


def node_state(st, node_name: str, t: Optional[float] = None):
    """某节点在 t(默认此刻)的 State;连在 postgres 库上(平台的采集账号就连这个库)。"""
    from ..state import State           # state 依赖模型包,放在函数里避免循环导入
    nid = ids(st).node_by_name(node_name)
    if nid is None:
        raise KeyError(node_name)
    when = st.t if t is None else t
    if nid.instance == st.inst.name and when == st.t:
        return st
    return State(st.model, nid.instance, when, "postgres", st.local)


def primary_name(st) -> str:
    return st.model.doc.primary().node_name


def find_node(st, key: Any) -> Optional[NodeIds]:
    """按节点 ID、平台节点名(两套)、世界节点名或数据 IP 认节点;认不出返回 None。"""
    text = str(key or "")
    return next((n for n in ids(st).nodes if text and text in n.names()), None)


# -- 实例与组件 ----------------------------------------------------------------------

def instance_status(st, t: float, backing_up: bool = False) -> str:
    if any(not v.healthy for v in nodes(st, t)):
        return INSTANCE_ABNORMAL
    return INSTANCE_BACKING_UP if backing_up else INSTANCE_ACTIVE


def node_number(node_name: str) -> int:
    digits = "".join(ch for ch in node_name if ch.isdigit())
    return int(digits) if digits else 0


@dataclass(frozen=True)
class Component:
    kind: str                 # CM / ETCD / DN
    name: str                 # cm_1 / etcd_7001 / dn_6001
    node: NodeView
    status: str               # CM:Primary / Standby;ETCD:StateLeader / StateFollower;DN:Primary / Standby;异常为 Down
    detail: str               # DN:Normal / Disconnected;其余为空
    distributed_id: str = ""

    @property
    def role(self) -> str:
        """组件所在节点的角色(平台的节点类型取值 master / slave)。"""
        return self.node.ids.role

    @property
    def healthy(self) -> bool:
        return self.status != DOWN


DOWN = "Down"
DN_GROUP_ID = "60011"


def components(st, t: float) -> List[Component]:
    """每个节点上的 CM、ETCD、DN 各一个(平台响应示例的集中式实例写法)。CM 与 ETCD 的主在主节点上;
    主机宕机(fault)的节点组件全 Down;主机 abnormal(在线、库异常)的节点只有 DN Down。"""
    out: List[Component] = []
    for i, v in enumerate(nodes(st, t), start=1):
        lead = not v.is_standby
        out.append(Component("CM", "cm_%d" % i, v, DOWN if not v.up else ("Primary" if lead else "Standby"), ""))
        out.append(Component("ETCD", "etcd_%d" % (7000 + i), v,
                             DOWN if not v.up else ("StateLeader" if lead else "StateFollower"), ""))
        out.append(Component("DN", v.name, v, DOWN if not v.healthy else ("Primary" if lead else "Standby"),
                             "Disconnected" if not v.healthy else "Normal", DN_GROUP_ID))
    return out


def balanced(st, t: float) -> bool:
    """主备平衡:主库落在编号最小的 DN 上。"""
    vs = nodes(st, t)
    primary = next(v for v in vs if not v.is_standby)
    return node_number(primary.name) == min(node_number(v.name) for v in vs)


def node_tuple(st) -> Tuple[str, ...]:
    return tuple(n.node_name for n in ids(st).nodes)


def node_names_by_instance(st) -> Dict[str, str]:
    return {n.instance: n.node_name for n in ids(st).nodes}


# -- 平台侧的其他 ID(UUID 形态,平台响应示例的写法)--------------------------------------

def uuid_of(*parts: object) -> str:
    h = platform_ids.hex32(*parts)
    return "%s-%s-%s-%s-%s" % (h[:8], h[8:12], h[12:16], h[16:20], h[20:32])


def host_id(st, node_name: str) -> str:
    """主机 ID(TPOPS 主机列表)。"""
    nid = ids(st).node_by_name(node_name)
    return uuid_of("host", ids(st).seed, nid.host if nid else node_name)


def datacenter_id(st, dc: str) -> str:
    return uuid_of("datacenter", ids(st).seed, dc)
