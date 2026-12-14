"""复制拓扑、各阶段位置、复制槽 —— 在 instance.py 的 WAL 位置与落后量之上,补健康检查家族要的那几样。

世界文件(replication 一节,与 instance.py 同一节;统一环境的默认值在 _base/health.yaml):
  replication:
    primary_addr: 172.16.10.11          # 主库复制通道地址(备库看到的对端)
    ha_port: 8001                       # 复制通道端口(待核实)
    standbys:
      dn_6002:
        addr: 172.16.10.12              # 备库复制通道地址(pg_stat_replication.client_addr)
        states: [[T-10m, down], [T-5m, Streaming]]   # 可选:复制状态按时刻切换;down = 断开(主库上没有这一行)
                                        # instances[].down_at 自动在那一刻加一个 down,之后不能再写回连上的状态
        replay_stall: {from: D0 13:12:01, until: null}  # 可选:回放停住(被备库上的查询挡住等),期间已回放位置不动
    slots:                              # 主库上的复制槽(按 name 合并,本题可加 / 改 / remove)
      - {name: dn_6002, type: physical, follows: dn_6002}           # 物理槽跟着备库已落盘的位置走(待核实)
      - name: dw_sync_slot
        type: logical
        database: coredb
        plugin: mppdb_decoding
        lag_bytes: 1500000              # 活跃时消费端落后当前写入位置的量
        inactive_since: D-3 15:20:13    # 从此未活跃,保留位置停住
        restart_lsn: "2BB/A7E40000"     # 停住的位置(不写按 inactive_since 那一刻推算)
        catalog_xmin: 2914736018        # 给 vacuum 家族用(逻辑槽挡系统表回收)
      - {name: roach_tmp_full, type: physical, active: false}     # 从未保留过日志的槽:restart_lsn 为空(也可写 "0/0")
  replication_slots: [...]              # 顶层同一写法也认(评测设计的写法),与上面合在一起,不能重名
复制槽保留的日志(此刻写入位置 − 各槽 restart_lsn 的最大值,只在主库)计入数据盘的 WAL 目录(model/platform_disk)。

位置的口径(openGauss walrcvwriter.cpp:备库接收线程先收进内存,写线程写完立即 fsync,「已写入」与「已落盘」一起推进):
  已发送 = instance.standby_lsn(sent);已接收 = standby_lsn(write)(落盘之前在内存里的那一段);
  已写入 = 已落盘 = standby_lsn(flush);已回放 = standby_lsn(replay)(回放停住时取停住那一刻)。
所有位置按 8 字节对齐,相减即落后字节数。
"""
from __future__ import annotations

import math
import re
from dataclasses import dataclass
from typing import Any, Dict, List, Mapping, Optional, Sequence, Tuple

from .. import noise
from ..world import WorldDoc, WorldError
from .instance import format_lsn, parse_lsn

DOWN = "down"
STREAMING = "Streaming"
SLOTS_ALIAS = "replication_slots"      # 评测设计里的写法:顶层 replication_slots,与 replication.slots 等价
_STAGES = ("sent", "write", "flush", "replay")


def align(value: float) -> int:
    return int(value) // 8 * 8


@dataclass(frozen=True)
class StandbySpec:
    node: str
    addr: str
    states: Tuple[Tuple[float, str], ...]
    stall_from: Optional[float]
    stall_until: Optional[float]

    def state(self, t: float) -> str:
        cur = STREAMING
        for at, val in self.states:
            if at <= t:
                cur = val
        return cur

    def down_since(self, t: float) -> Optional[float]:
        """此刻处于断开状态时,断开开始的时刻。"""
        since = None
        for at, val in self.states:
            if at > t:
                break
            since = at if val == DOWN else None
        return since


@dataclass(frozen=True)
class Positions:
    primary: int
    sent: int
    received: int
    write: int
    flush: int
    replay: int


def _with_down(node: str, states: List[Tuple[float, str]], down_at: Optional[float]) -> Tuple[Tuple[float, str], ...]:
    """instances[].down_at:从那一刻起断开(主库上没有这一行),之后不能再写回到连上的状态。"""
    ordered = sorted(states, key=lambda x: x[0])
    if down_at is None:
        return tuple(ordered)
    later = [(at, val) for at, val in ordered if at >= down_at and val != DOWN]
    if later:
        raise WorldError("备库 %s 写了 down_at,之后的复制状态不能再是 %s(down_at 之后一直不可达)" % (node, later[0][1]))
    return tuple(sorted(ordered + [(down_at, DOWN)], key=lambda x: x[0]))


def _standby_spec(inst, spec: Mapping[str, Any], doc: WorldDoc, index: int) -> StandbySpec:
    node = inst.node_name
    try:
        states = [(doc.at(a), str(v)) for a, v in spec.get("states") or []]
    except (TypeError, ValueError) as exc:
        raise WorldError("replication.standbys.%s.states 要写成 [[时刻, 状态], …]:%s" % (node, exc)) from exc
    stall = spec.get("replay_stall") or {}
    addr = str(spec.get("addr", "172.16.10.%d" % (12 + index)))
    return StandbySpec(node=node, addr=addr, states=_with_down(node, states, inst.down_at),
                       stall_from=doc.at_or_none(stall.get("from")), stall_until=doc.at_or_none(stall.get("until")))


def _parse_standbys(doc: WorldDoc) -> Tuple[StandbySpec, ...]:
    repl = doc.section("replication") or {}
    given = repl.get("standbys") or {}
    return tuple(_standby_spec(inst, given.get(inst.node_name) or {}, doc, i)
                 for i, inst in enumerate(x for x in doc.instances if x.is_standby))


def standby_specs(doc: WorldDoc) -> List[StandbySpec]:
    """每台备库(instances 里 role=standby 的,按出现顺序)一份;写了 down_at 的从那一刻起断开。按世界缓存。"""
    return list(doc.memo("standby-specs", lambda: _parse_standbys(doc)))


def standby_spec(doc: WorldDoc, node: str) -> StandbySpec:
    for s in standby_specs(doc):
        if s.node == node:
            return s
    raise WorldError("世界里没有备库 %s" % node)


def primary_addr(doc: WorldDoc) -> str:
    return str((doc.section("replication") or {}).get("primary_addr", "172.16.10.11"))


def ha_port(doc: WorldDoc) -> int:
    return int((doc.section("replication") or {}).get("ha_port", 8001))


def _raw_positions(im, node: str, t: float) -> Dict[str, int]:
    return {s: align(im.standby_lsn(node, s, t)) for s in _STAGES}


def positions(im, spec: StandbySpec, t: float) -> Positions:
    """某台备库在 t 时刻的各阶段位置(主库视角)。断开期间停在断开那一刻;回放停住期间已回放不动。"""
    down = spec.down_since(t)
    at = down if down is not None else t
    raw = _raw_positions(im, spec.node, at)
    replay = raw["replay"]
    if spec.stall_from is not None and spec.stall_from <= at and (spec.stall_until is None or at < spec.stall_until):
        replay = align(im.standby_lsn(spec.node, "replay", spec.stall_from))
    flush = min(raw["flush"], raw["write"])
    received = min(raw["write"], raw["sent"])
    return Positions(primary=align(im.primary_lsn(t)), sent=raw["sent"], received=received, write=flush,
                     flush=flush, replay=min(replay, flush))


def time_at_lsn(im, lsn: float, lo: float, hi: float) -> float:
    """主库写入位置到达 lsn 的时刻(位置随时间单调,二分);早于 lo 时返回 lo。"""
    if im.primary_lsn(lo) >= lsn:
        return lo
    for _ in range(48):
        mid = (lo + hi) / 2.0
        if im.primary_lsn(mid) >= lsn:
            hi = mid
        else:
            lo = mid
    return hi


# -- 同步状态 ---------------------------------------------------------------------

_LIST_RE = re.compile(r"^\s*(?:(ANY|FIRST)\s+)?(?:(\d+)\s*)?\(\s*(.*?)\s*\)\s*$", re.I)


def _parse_names(text: str) -> Tuple[str, int, List[str]]:
    """synchronous_standby_names → (方式 priority / quorum, 个数, 名单)。"""
    text = str(text or "").strip()
    if not text:
        return "priority", 0, []
    m = _LIST_RE.match(text)
    if m:
        kind = "quorum" if (m.group(1) or "").upper() == "ANY" else "priority"
        names = [x.strip().strip('"') for x in m.group(3).split(",") if x.strip()]
        return kind, int(m.group(2) or 1), names
    return "priority", 1, [x.strip().strip('"') for x in text.split(",") if x.strip()]


def sync_states(names_param: str, connected: Sequence[str]) -> Dict[str, str]:
    """各已连接备库的 sync_state(Sync / Potential / Quorum / Async;openGauss 写法,待核实)。"""
    kind, num, names = _parse_names(names_param)

    def listed(node: str) -> Optional[int]:
        for i, n in enumerate(names):
            if n == "*" or n == node:
                return i
        return None

    out = {n: "Async" for n in connected}
    ranked = sorted((listed(n), n) for n in connected if listed(n) is not None)
    for k, (_prio, node) in enumerate(ranked):
        if kind == "quorum":
            out[node] = "Quorum"
        else:
            out[node] = "Sync" if k < num else "Potential"
    return out


# -- 复制槽 -----------------------------------------------------------------------

@dataclass(frozen=True)
class SlotSpec:
    name: str
    type: str
    database: str
    plugin: str
    follows: str
    created: Optional[float]
    dropped: Optional[float]
    inactive_since: Optional[float]
    active: Optional[bool]
    restart_lsn: Optional[str]
    lag_bytes: float
    xmin: Optional[int]
    catalog_xmin: Optional[int]


@dataclass(frozen=True)
class SlotState:
    spec: SlotSpec
    active: bool
    restart_lsn: Optional[str]    # 原样的文字(0/0 这类无效位置也照原样);None = 为空
    restart_pos: Optional[int]


def _slot_spec(it: Mapping[str, Any], doc: WorldDoc) -> SlotSpec:
    if "name" not in it:
        raise WorldError("replication.slots 的元素要写 name:%r" % (dict(it),))
    typ = str(it.get("type", "physical"))
    if typ not in ("physical", "logical"):
        raise WorldError("复制槽 %s 的 type 只能是 physical / logical" % it["name"])
    active = it.get("active")
    return SlotSpec(name=str(it["name"]), type=typ, database=str(it.get("database", "")),
                    plugin=str(it.get("plugin", "mppdb_decoding" if typ == "logical" else "")),
                    follows=str(it.get("follows", "")), created=doc.at_or_none(it.get("created")),
                    dropped=doc.at_or_none(it.get("dropped")), inactive_since=doc.at_or_none(it.get("inactive_since")),
                    active=None if active is None else bool(active),
                    restart_lsn=str(it["restart_lsn"]) if it.get("restart_lsn") is not None else None,
                    lag_bytes=float(it.get("lag_bytes", 1_200_000 if typ == "logical" else 0)),
                    xmin=int(it["xmin"]) if it.get("xmin") is not None else None,
                    catalog_xmin=int(it["catalog_xmin"]) if it.get("catalog_xmin") is not None else None)


def _parse_slots(doc: WorldDoc) -> Tuple[SlotSpec, ...]:
    items = list((doc.section("replication") or {}).get("slots") or []) + list(doc.section(SLOTS_ALIAS) or [])
    out = tuple(_slot_spec(it, doc) for it in items)
    names = [s.name for s in out]
    dup = sorted({n for n in names if names.count(n) > 1})
    if dup:
        raise WorldError("复制槽重名(replication.slots 与 %s 合在一起不能重名):%s" % (SLOTS_ALIAS, ", ".join(dup)))
    return out


def slot_specs(doc: WorldDoc) -> List[SlotSpec]:
    """replication.slots 加上顶层 replication_slots(同一写法,两处的槽合在一起;同名报错)。按世界缓存。"""
    return list(doc.memo("slot-specs", lambda: _parse_slots(doc)))


def _consumer_pos(im, spec: SlotSpec, t: float) -> int:
    lag = noise.jitter(spec.lag_bytes, 0.2, "slotlag", spec.name, math.floor(t)) if spec.lag_bytes > 0 else 0.0
    return align(im.primary_lsn(t) - lag)


def _follow_state(im, doc: WorldDoc, spec: SlotSpec, t: float) -> SlotState:
    sb = standby_spec(doc, spec.follows)
    pos = positions(im, sb, t).flush
    return SlotState(spec, sb.state(t) != DOWN, format_lsn(pos), pos)


def slot_state(im, doc: WorldDoc, spec: SlotSpec, t: float) -> Optional[SlotState]:
    """某个槽在 t 时刻的样子;此刻不存在(还没建 / 已删)返回 None。"""
    if (spec.created is not None and t < spec.created) or (spec.dropped is not None and t >= spec.dropped):
        return None
    if spec.follows:
        return _follow_state(im, doc, spec, t)
    if spec.inactive_since is not None and t >= spec.inactive_since:
        text = spec.restart_lsn or format_lsn(_consumer_pos(im, spec, spec.inactive_since))
        return SlotState(spec, False, text, _valid_pos(text))
    if spec.active is False or (spec.restart_lsn is not None and spec.inactive_since is None):
        text = spec.restart_lsn                       # 没写:从未保留过日志,restart_lsn 为空(GaussDB 现场实测)
        return SlotState(spec, bool(spec.active), text, _valid_pos(text) if text else None)
    pos = _consumer_pos(im, spec, t)
    return SlotState(spec, True, format_lsn(pos), pos)


def _valid_pos(text: str) -> Optional[int]:
    try:
        pos = parse_lsn(text)
    except (ValueError, AttributeError):
        return None
    return None if pos in (0, (1 << 64) - 1) else pos


def slots_at(im, doc: WorldDoc, t: float) -> List[SlotState]:
    out = []
    for spec in slot_specs(doc):
        s = slot_state(im, doc, spec, t)
        if s is not None:
            out.append(s)
    return out


def slot_retained_bytes(im, doc: WorldDoc, t: float) -> float:
    """主库上复制槽保留的日志:此刻写入位置 − 各槽有效 restart_lsn 里最早的(没有有效位置的槽不保留日志)。"""
    cur = align(im.primary_lsn(t))
    held = [cur - s.restart_pos for s in slots_at(im, doc, t) if s.restart_pos is not None]
    return float(max([0] + held))
