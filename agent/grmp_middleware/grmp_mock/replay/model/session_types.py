"""会话模型共用的数据类型与取值规则:会话视图、锁请求、等待信息、线程号生成。"""
from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any, Mapping, Optional, Tuple

from .. import noise

# 等待事件 → (pg_thread_wait_status.wait_status, 等待事件类型)。名字以 openGauss 源码为准,GaussDB 商用版个别待核实
WAIT_KINDS = {
    "relation": ("acquire lock", "LOCK_EVENT"),
    "transactionid": ("acquire lock", "LOCK_EVENT"),
    "tuple": ("acquire lock", "LOCK_EVENT"),
    "advisory": ("acquire lock", "LOCK_EVENT"),
    "virtualxid": ("acquire lock", "LOCK_EVENT"),
    "object": ("acquire lock", "LOCK_EVENT"),
    "page": ("acquire lock", "LOCK_EVENT"),
    "extend": ("acquire lock", "LOCK_EVENT"),
    "userlock": ("acquire lock", "LOCK_EVENT"),
    "partition": ("acquire lock", "LOCK_EVENT"),
    "partition_seq": ("acquire lock", "LOCK_EVENT"),
    "DataFileRead": ("wait io", "IO_EVENT"),
    "DataFileWrite": ("wait io", "IO_EVENT"),
    "WALWrite": ("wait io", "IO_EVENT"),
    "WALSync": ("wait io", "IO_EVENT"),
    "BufFileRead": ("wait io", "IO_EVENT"),
    "BufFileWrite": ("wait io", "IO_EVENT"),
}
LWLOCK_STATUS = ("acquire lwlock", "LWLOCK_EVENT")
STATUS_KIND = "STATUS"


@dataclass(frozen=True)
class Wait:
    """一个会话此刻在等什么。event 为 none 表示在 CPU 上(或空闲)。"""
    status: str = "none"
    event: str = "none"
    event_type: str = ""

    @property
    def on_cpu(self) -> bool:
        return self.status == "none"


CPU = Wait()
IDLE = Wait("wait cmd", "none", STATUS_KIND)


def wait_for_event(event: str) -> Wait:
    """事件名 → Wait。认不出的事件:名字里带 Lock 的按轻量级锁,其余按 STATUS 类(wait_status 即事件名)。"""
    if event in ("", "none", "cpu", "CPU"):
        return CPU
    if event in WAIT_KINDS:
        status, typ = WAIT_KINDS[event]
        return Wait(status, event, typ)
    if event.endswith("Lock") or event.endswith("lock") or event.startswith("LWLock"):
        return Wait(LWLOCK_STATUS[0], event, LWLOCK_STATUS[1])
    return Wait(event, "none", STATUS_KIND)


@dataclass(frozen=True)
class LockReq:
    """一把锁(持有或请求)。relation 用 schema.表;transactionid 锁用 xid_of 指向事务所属会话的 key;
    tuple 锁 relation 是表、xid_of 存行标识 "(页,偏移)"。"""
    locktype: str
    mode: str
    relation: str = ""
    xid_of: str = ""
    since: float = 0.0

    def target(self) -> Tuple[str, str, str]:
        return (self.locktype, self.relation.lower(), self.xid_of)

def lock_req(spec: Any, default_mode: str, since: float) -> Optional["LockReq"]:
    """世界里锁的三种写法 → LockReq:
    {relation: 表, mode} 表锁;{tuple: 表, row: "(页,偏移)", mode} 行(tuple)锁;{xid_of: 会话 key, mode} 事务号锁。"""
    if not isinstance(spec, Mapping):
        return None
    mode = str(spec.get("mode", default_mode))
    if "relation" in spec:
        return LockReq("relation", mode, relation=str(spec["relation"]), since=since)
    if "tuple" in spec:
        return LockReq("tuple", mode, relation=str(spec["tuple"]), xid_of=str(spec.get("row", "(0,1)")), since=since)
    if "xid_of" in spec:
        return LockReq("transactionid", mode, xid_of=str(spec["xid_of"]), since=since)
    return None


@dataclass(frozen=True)
class SessionView:
    key: str
    kind: str                      # pool / explicit / crowd / job / background / self
    instance: str
    pid: int
    lwtid: int
    app: str
    user: str
    db: str
    client_addr: str
    client_port: int
    backend_start: float
    state: str                     # active / idle / idle in transaction / ...
    query: str
    sql_id: int
    query_start: Optional[float]
    state_change: float
    xact_start: Optional[float]
    wait: Wait = CPU
    wait_start: Optional[float] = None
    lock_wait: Optional[LockReq] = None
    held: Tuple[LockReq, ...] = ()
    xid: Optional[int] = None
    mem_mb: float = 5.0
    tags: Mapping[str, Any] = field(default_factory=dict)

    @property
    def sessionid(self) -> int:
        return int(self.tags.get("sessionid", self.pid))

    @property
    def active(self) -> bool:
        return self.state == "active"

    @property
    def waiting_lock(self) -> bool:
        return self.lock_wait is not None


def thread_id(*parts: object) -> int:
    """15 位的线程号:glibc 的 pthread_t 是线程栈顶附近的地址,形如 0x7Fxxxxxxx700。"""
    page = int(noise.unit("tid", *parts) * 0x3FFFFFF)
    return 0x7F0000000000 + page * 0x1000 + 0x700


def lw_thread_id(*parts: object) -> int:
    """轻量级线程号(Linux TID),5–7 位。"""
    return 100000 + int(noise.unit("lwtid", *parts) * 3800000)


def client_port(*parts: object) -> int:
    return 30000 + int(noise.unit("port", *parts) * 30999)


def host_ip(subnet: str, index: int) -> str:
    """subnet 写前三段(10.31.12),index 从 0 起;主机号从 11 开始编。"""
    return "%s.%d" % (subnet, 11 + index)
