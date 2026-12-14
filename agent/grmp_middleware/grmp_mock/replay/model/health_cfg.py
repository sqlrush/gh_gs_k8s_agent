"""健康检查家族用到、核心模型里没有的几样事实(世界里的 health 一节),以及几个家族内共用的口径。

世界文件(统一环境在 _base/health.yaml 给默认,本题按需覆盖):
  health:
    pg_global_mb: 516                          # pg_global 表空间(共享系统表)的大小
    partitioned:                               # 目录(tables 一节)里没写分区明细的分区表:分区数与策略
      trade.t_transfer: {parts: 37, strategy: r}      # 策略同 pg_partition.partstrategy:r 范围 / i 间隔 / l 列表 / h 哈希
    toast_rows_per_insert:                     # 每插入 / 更新一行,写进 TOAST 表的行数(大字段切块,约 2 KB 一块)
      log.t_msg_log: 0.38
    prepared_xacts:                            # 悬挂的两阶段事务(pg_prepared_xacts);默认没有
      - {gid: "T1024_7781", at: T-3h, end: null, owner: trade_user, db: coredb}
检查点次数(bgwriter 一节的 checkpoints_req_per_day、req_checkpoints)与库级计数器(pg_stat_database)用核心的
st.bgwriter / st.db_stat,与其他家族同源;这里只把各库加成全实例。
"""
from __future__ import annotations

import math
import weakref
from dataclasses import dataclass
from typing import Any, Dict, Mapping, Optional, Tuple

from .. import noise
from ..world import WorldDoc, WorldError

_STRATEGIES = frozenset({"r", "i", "l", "a", "h", "n"})


@dataclass(frozen=True)
class PartHint:
    parts: int
    strategy: str


@dataclass(frozen=True)
class Prepared:
    gid: str
    at: float
    end: Optional[float]
    owner: str
    db: str

    def alive(self, t: float) -> bool:
        return self.at <= t and (self.end is None or t < self.end)


@dataclass(frozen=True)
class HealthCfg:
    pg_global_bytes: float
    partitioned: Mapping[str, PartHint]
    toast_ratio: Mapping[str, float]
    prepared: Tuple[Prepared, ...]


def _part_hints(spec: Any) -> Dict[str, PartHint]:
    if not spec:
        return {}
    if not isinstance(spec, dict):
        raise WorldError("health.partitioned 要写成「表名: {parts, strategy}」的映射")
    out = {}
    for name, item in spec.items():
        item = item or {}
        strategy = str(item.get("strategy", "r"))
        if strategy not in _STRATEGIES:
            raise WorldError("health.partitioned.%s 的 strategy 认不出:%r" % (name, strategy))
        out[str(name).lower()] = PartHint(parts=int(item.get("parts", 0)), strategy=strategy)
    return out


def _prepared(items: Any, doc: WorldDoc) -> Tuple[Prepared, ...]:
    out = []
    for i, it in enumerate(items or []):
        if not isinstance(it, dict) or "at" not in it:
            raise WorldError("health.prepared_xacts 的元素要写 at:%r" % (it,))
        out.append(Prepared(gid=str(it.get("gid", "T%d_%d" % (1000 + i, int(noise.unit("gid", i) * 9000)))),
                            at=doc.at(it["at"]), end=doc.at_or_none(it.get("end")),
                            owner=str(it.get("owner", doc.raw.get("initial_user", "rdsAdmin"))),
                            db=str(it.get("db", doc.raw.get("business_db", "postgres")))))
    return tuple(out)


def build(doc: WorldDoc) -> HealthCfg:
    """世界 → 健康检查家族的配置。只读世界,不缓存可变状态。"""
    spec = doc.section("health") or {}
    if not isinstance(spec, dict):
        raise WorldError("health 一节要写成映射")
    ratios = {str(k).lower(): float(v) for k, v in (spec.get("toast_rows_per_insert") or {}).items()}
    return HealthCfg(pg_global_bytes=float(spec.get("pg_global_mb", 516)) * 1024 * 1024,
                     partitioned=_part_hints(spec.get("partitioned")), toast_ratio=ratios,
                     prepared=_prepared(spec.get("prepared_xacts"), doc))


_CACHE: "weakref.WeakKeyDictionary" = weakref.WeakKeyDictionary()


def of(st) -> HealthCfg:
    """按世界缓存(世界编译一次、只读,配置跟着它走;世界对象回收时缓存随之消失)。"""
    cfg = _CACHE.get(st.model)
    if cfg is None:
        cfg = build(st.model.doc)
        _CACHE[st.model] = cfg
    return cfg


# -- 库级计数器 --------------------------------------------------------------------

_DB_KEYS = ("xact_commit", "xact_rollback", "deadlocks", "temp_bytes", "blks_read", "blks_hit")


def counter(value: float) -> int:
    """累计计数器取整:向下取整(计数器只在事件完成时加一,截断;与 wdr / realtime 家族同一写法)。"""
    return int(math.floor(float(value) + 1e-6))


def instance_counters(st, t: float) -> Dict[str, int]:
    """全实例(pg_stat_database 各库之和,核心 st.db_stat 口径)的库级计数器,live_counters / snap_counters 共用。
    各库先取整再相加(每个库一行整数),与 wdr 的快照表逐值相等。"""
    rows = [st.db_stat(d.name, t) for d in st.model.catalog.databases]
    return {k: sum(counter(r[k]) for r in rows) for k in _DB_KEYS}


def checkpoints(st, t: float) -> Tuple[int, int]:
    """(定时触发, 请求触发)的检查点次数,核心 st.bgwriter 口径。"""
    bgw = st.bgwriter(t)
    return int(bgw["checkpoints_timed"]), int(bgw["checkpoints_req"])


# -- 会话的几个共用口径 --------------------------------------------------------------

def now_t(st) -> float:
    """now():本条语句所在事务的开始时刻(GRMP 自己那条会话的 xact_start)。"""
    return st.self_view.xact_start if st.self_view.xact_start is not None else st.t


def clock_t(st) -> float:
    """clock_timestamp():语句执行到取值那一刻,比 now() 晚一点点。"""
    return st.t + 0.0004 + noise.unit("clk", st.inst.name, round(st.t, 3)) * 0.0011


def real_sessions(st) -> list:
    """pg_stat_activity 里 sessionid <> 0 的条目(线程池空闲工作线程的条目 sessionid = 0,不算)。"""
    return [v for v in st.sessions if v.sessionid != 0]


def is_client(v) -> bool:
    """client_port IS NOT NULL:客户端会话(TCP 端口或本地套接字 -1);内核后台线程为空。"""
    return v.kind != "background"
