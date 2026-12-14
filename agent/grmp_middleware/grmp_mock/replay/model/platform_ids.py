"""平台侧 ID:项目、实例、节点。由世界种子确定性生成,同一世界里处处一致(实例列表、监控、告警等管控接口都从这里取)。

世界里的三个「实例」(主库加两台备库)在管控平台上是**同一个**集中式实例的三个节点:实例 ID 一个,节点 ID 三个。

世界文件(可选,不写全按种子生成):
  platform:
    ids:
      seed: core-2026                                   # 种子;不写用 identity.system_identifier(每个世界自带)
      project_id: 0a1b2c3d4e5f60718293a4b5c6d7e8f9      # 写死项目 ID(32 位十六进制);mock 的 --project-id 优先
      instance_id: auto                                 # auto(默认)或写死,如 b331ed66cc3249f78bc20737308c01f4in14
      instance_name: gauss-9e88                         # 不写按种子生成 gauss-xxxx

ID 形态照华为云 GaussDB API 参考(24.7.30.10 §4.3.4)的响应示例:实例 = 32 位十六进制 + in14,节点 = 32 位十六进制
+ no14,项目 = 32 位十六进制;实例名 gauss-<4 位十六进制>。

节点名分两套(lead 定,照两份文档示例的风格,待联调核实):
  - 平台接口里给调用方看的节点名:GaussDB 接口 `<实例名>_gaussdbv5dn<序号>_0`,TPOPS 接口 `<实例名>_root_<序号-1>`
    (TPOPS 的 hostname、主机列表的主机名也是它);序号按主节点在前、其余按世界里的顺序,从 1 起;
  - 平台模型内部与剧本里一律用世界里的节点名(dn_6001 …,即 NodeIds.node_name),库内也是这一套;
    DN 组件名、告警的 component_name 仍是 dn_6001 这一套。适配层要按数据 IP 把平台节点对到库内实例。
"""
from __future__ import annotations

import hashlib
import re
import threading
import weakref
from dataclasses import dataclass
from typing import Any, Dict, Mapping, Optional, Tuple

from ..world import WorldError

INSTANCE_SUFFIX = "in14"
NODE_SUFFIX = "no14"
ROLE_MASTER = "master"
ROLE_SLAVE = "slave"
SQL_BACKEND_SEED = "grmp-sql-backend"       # 连真库的后端没有世界,项目 ID 用这个固定种子

IDS_KEYS = frozenset({"seed", "project_id", "instance_id", "instance_name"})   # platform.ids 可写的键
GAUSSDB, TPOPS = "gaussdb", "tpops"
GAUSSDB_NODE_NAME = "%s_gaussdbv5dn%d_0"        # <实例名>_gaussdbv5dn<序号>_0
TPOPS_NODE_NAME = "%s_root_%d"                  # <实例名>_root_<序号-1>,与 hostname 相同

_HEX32 = re.compile(r"^[0-9a-f]{32}$")
_INSTANCE_ID = re.compile(r"^[0-9a-f]{32}in[0-9]{2}$")
_INSTANCE_NAME = re.compile(r"^[A-Za-z][A-Za-z0-9_-]{3,63}$")
_PATTERNS = (("project_id", _HEX32), ("instance_id", _INSTANCE_ID), ("instance_name", _INSTANCE_NAME))
_AUTO = "auto"
_UNSET = (None, "", _AUTO)


@dataclass(frozen=True)
class NodeIds:
    instance: str        # 世界里的实例名(db-primary …),即 GRMP 按 dataIp 路由到的那一台
    node_name: str       # 世界里的节点名(dn_6001 …):平台模型内部与剧本用的键,不直接给调用方看
    node_id: str
    data_ip: str
    host: str            # 世界里的主机名(db-primary …):只用来做确定性随机的种子
    role: str            # master / slave(管控平台的节点类型取值)
    gauss_name: str = ""     # GaussDB 接口里的节点名
    tpops_name: str = ""     # TPOPS 接口里的节点名与主机名

    def shown(self, platform: str) -> str:
        """给调用方看的节点名(platform 是 GAUSSDB / TPOPS)。"""
        return self.tpops_name if platform == TPOPS else self.gauss_name

    @property
    def hostname(self) -> str:
        """平台上的主机名(TPOPS 的 hostname、主机列表的 name)。"""
        return self.tpops_name

    def names(self) -> Tuple[str, ...]:
        """认这个节点的各种写法:节点 ID、两套节点名、世界节点名、数据 IP。"""
        return (self.node_id, self.gauss_name, self.tpops_name, self.node_name, self.data_ip)


@dataclass(frozen=True)
class PlatformIds:
    seed: str
    project_id: str
    instance_id: str
    instance_name: str
    nodes: Tuple[NodeIds, ...]

    def node_by_name(self, node_name: str) -> Optional[NodeIds]:
        return next((n for n in self.nodes if n.node_name == node_name), None)

    def node_by_instance(self, instance: str) -> Optional[NodeIds]:
        return next((n for n in self.nodes if n.instance == instance), None)


def hex32(*parts: object) -> str:
    """确定性的 32 位小写十六进制(sha256 截断,不依赖进程内 hash 随机化)。"""
    text = "\x1f".join(str(p) for p in parts)
    return hashlib.sha256(text.encode("utf-8")).hexdigest()[:32]


def project_id(seed: str) -> str:
    return hex32("project", seed)


def instance_id(seed: str) -> str:
    return hex32("instance", seed) + INSTANCE_SUFFIX


def node_id(seed: str, node_name: str) -> str:
    return hex32("node", seed, node_name) + NODE_SUFFIX


def instance_name(seed: str) -> str:
    return "gauss-" + hex32("instance-name", seed)[:4]


def check_project_id(value: str) -> str:
    """--project-id 与世界里写死的项目 ID:32 位小写十六进制。它要拼进平台请求路径,不收别的写法。"""
    if not isinstance(value, str) or not _HEX32.match(value):
        raise ValueError("project_id 须为 32 位小写十六进制,收到 %r" % (value,))
    return value


def check_ids(raw: Any) -> Dict[str, Any]:
    """platform.ids 一节的写法校验(规则只此一份:世界载入时 platform_spec 调它,取 ID 时 ids_for 也调它)。

    没写(None / 空)当空映射;必须是映射、键只能是 IDS_KEYS;seed 是非布尔的字符串或整数;
    project_id / instance_id / instance_name 不写、写空或写 auto 表示按种子生成,写死的值形态必须对。
    不合法抛 WorldError,文案写明 platform.ids 的哪个键、收到什么。返回校验过的新字典,不改入参。"""
    if raw in (None, ""):
        return {}
    if not isinstance(raw, dict):
        raise WorldError("platform.ids 必须是映射,收到 %r" % (raw,))
    unknown = sorted(set(map(str, raw)) - IDS_KEYS)
    if unknown:
        raise WorldError("platform.ids 有认不出的键 %s(可写:%s)" % (", ".join(unknown), ", ".join(sorted(IDS_KEYS))))
    seed = raw.get("seed")
    if seed not in (None, "") and (isinstance(seed, bool) or not isinstance(seed, (str, int))):
        raise WorldError("platform.ids.seed 须为字符串或整数,收到 %r" % (seed,))
    for key, pattern in _PATTERNS:
        val = raw.get(key)
        if val not in _UNSET and (not isinstance(val, str) or not pattern.match(val)):
            raise WorldError("platform.ids.%s 写法不对:%r" % (key, val))
    return dict(raw)


def _ids_section(doc: Any) -> Dict[str, Any]:
    platform = doc.section("platform") or {}
    if not isinstance(platform, dict):
        raise WorldError("platform 一节必须是映射")
    return check_ids(platform.get("ids"))


def world_seed(model: Any) -> str:
    """世界种子:platform.ids.seed;没写就用 identity.system_identifier(每个世界自带,题与题不同)。"""
    seed = _ids_section(model.doc).get("seed")
    return str(seed) if seed not in (None, "") else str(model.identity.system_identifier)


def _pick(ids: Mapping[str, Any], key: str, derived: str) -> str:
    """ids 已经过 check_ids:没写死就用按种子生成的值。"""
    raw = ids.get(key)
    return derived if raw in _UNSET else raw


# WorldModel 启动时编译一次、之后只读,所以按对象缓存;弱引用,世界对象释放了缓存跟着走(单测里会载入多个世界)
_CACHE: "weakref.WeakKeyDictionary[Any, PlatformIds]" = weakref.WeakKeyDictionary()
_CACHE_LOCK = threading.Lock()


def ids_for(model: Any) -> PlatformIds:
    """本世界的平台 ID(model 是 WorldModel:用 model.doc 与 model.identity)。"""
    with _CACHE_LOCK:
        hit = _CACHE.get(model)
    if hit is not None:
        return hit
    ids = _build(model)
    with _CACHE_LOCK:
        _CACHE[model] = ids
    return ids


def node_names(inst_name: str, number: int) -> Tuple[str, str]:
    """第 number 个节点(从 1 起,主节点是 1)在 GaussDB / TPOPS 接口里的节点名。"""
    return GAUSSDB_NODE_NAME % (inst_name, number), TPOPS_NODE_NAME % (inst_name, number - 1)


def _numbers(instances) -> Dict[str, int]:
    """世界实例名 → 节点序号:主节点 1,其余按世界里的顺序。"""
    ordered = sorted(instances, key=lambda i: i.is_standby)
    return {i.name: k for k, i in enumerate(ordered, start=1)}


def _build(model: Any) -> PlatformIds:
    ids = _ids_section(model.doc)
    seed = world_seed(model)
    name = _pick(ids, "instance_name", instance_name(seed))
    numbers = _numbers(model.doc.instances)
    nodes = tuple(NodeIds(instance=i.name, node_name=i.node_name, node_id=node_id(seed, i.node_name), data_ip=i.data_ip,
                          host=i.host, role=ROLE_SLAVE if i.is_standby else ROLE_MASTER,
                          gauss_name=node_names(name, numbers[i.name])[0],
                          tpops_name=node_names(name, numbers[i.name])[1])
                  for i in model.doc.instances)
    return PlatformIds(seed=seed, project_id=_pick(ids, "project_id", project_id(seed)),
                       instance_id=_pick(ids, "instance_id", instance_id(seed)), instance_name=name, nodes=nodes)
