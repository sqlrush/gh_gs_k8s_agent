"""健康检查 · 复制与 WAL:health.replication、standby_replay、wal_slots、xlog_position、sync_commit、archive_mode、
archive_status。

位置一律来自 st.im(主库当前写入位置、各备库各阶段落后量),经 model/health_repl 换成各阶段位置:
主库上 replication 每台已连接的备库一行;备库上 replication 没有下游(空),standby_replay 给本机的接收与回放;
wal_slots 列主库上的复制槽(物理槽跟着备库已落盘位置走)。两个位置相减即落后字节数,处处一致。
archive_status(GS_GLOBAL_ARCHIVE_STATUS 与强制回收告警)取 model/archive.status:归档正常时归档位置是当前段的起点,
世界写了 archive.failing_from 时停在失败那一刻所在段的起点;平台的归档积压、可恢复时间段、巡检「归档状态」同源。
"""
from __future__ import annotations

from ..backend import STANDBY_UNLOGGED, BackendHttpError
from ..model import archive
from ..model import health_cfg as hc
from ..model import health_repl as hr
from ..model.instance import format_lsn
from ..model.session_types import lw_thread_id, thread_id
from . import projector

# pg_current_xlog_location() 在恢复中报错的原文(openGauss xlogfuncs.cpp,与 PostgreSQL 同源),套上现场 JDBC 报错的外壳
_RECOVERY = ("ERROR: recovery is in progress\n  Hint: WAL control functions cannot be executed during recovery.")


def _recovery_error(st) -> BackendHttpError:
    head = STANDBY_UNLOGGED.split("ERROR:", 1)[0].format(node=st.inst.node_name)
    return BackendHttpError(400, head + _RECOVERY)


def _sync_names(st) -> str:
    return st.param("synchronous_standby_names", "") or ""


def _connected(st, specs):
    return [s for s in specs if s.state(st.t) != hr.DOWN]


def _repl_row(st, spec, sync_state: str) -> dict:
    p = hr.positions(st.im, spec, st.t)
    return {"application_name": spec.node, "client_addr": "%s/32" % spec.addr, "state": spec.state(st.t),
            "sync_state": sync_state, "lag_bytes": p.sent - p.replay, "primary_lsn": format_lsn(p.primary),
            "sent_lsn": format_lsn(p.sent), "write_lsn": format_lsn(p.write), "flush_lsn": format_lsn(p.flush),
            "replay_lsn": format_lsn(p.replay), "send_lag_bytes": p.primary - p.sent,
            "write_lag_bytes": p.sent - p.write, "flush_lag_bytes": p.write - p.flush,
            "replay_lag_bytes": p.flush - p.replay, "received_lsn": format_lsn(p.received),
            "net_lag_bytes": p.sent - p.received}


@projector("health.replication")
def replication(st, params):
    """application_name 写节点名(synchronous_standby_names 按它匹配;GaussDB 的实际写法待核实);
    client_addr 是 inet::text,带 /32。"""
    if st.is_standby:
        return []
    specs = _connected(st, hr.standby_specs(st.model.doc))
    states = hr.sync_states(_sync_names(st), [s.node for s in specs])
    return [_repl_row(st, s, states[s.node]) for s in specs]


def _standby_params(st) -> dict:
    return {"max_standby_streaming_delay": st.param("max_standby_streaming_delay", "3000"),
            "recovery_min_apply_delay": st.param("recovery_min_apply_delay", "0"),
            "enable_dcf": st.param("enable_dcf", "off")}


_RECEIVER_KEYS = ("receiver_pid", "receiver_state", "peer_role", "peer_state", "primary_flush_lsn", "received_lsn",
                  "write_lsn", "flush_lsn", "sync_percent", "channel")


def _receiver(st, spec, p) -> dict:
    """pg_stat_get_wal_receiver() 的那一行(列名按 openGauss 源码;取值写法待核实)。"""
    doc = st.model.doc
    local_port = 30000 + lw_thread_id("walrcvport", st.inst.name) % 30000
    return {"receiver_pid": str(thread_id("walreceiver", st.inst.name)), "receiver_state": "Normal",
            "peer_role": "Primary", "peer_state": "Normal", "primary_flush_lsn": format_lsn(p.primary),
            "received_lsn": format_lsn(p.received), "write_lsn": format_lsn(p.write), "flush_lsn": format_lsn(p.flush),
            "sync_percent": "100%",
            "channel": "%s:%d<--%s:%d" % (spec.addr, local_port, hr.primary_addr(doc), hr.ha_port(doc))}


@projector("health.standby_replay")
def standby_replay(st, params):
    if not st.is_standby:
        row = {"is_standby": 0, "receive_lsn": None, "replay_lsn": None, "replay_gap_bytes": None,
               "last_replay_at": None, "replay_delay_s": None, "receiver_count": 0}
        return [dict(row, **{k: None for k in _RECEIVER_KEYS}, **_standby_params(st))]
    spec = hr.standby_spec(st.model.doc, st.inst.node_name)
    p = hr.positions(st.im, spec, st.t)
    replay_t = hr.time_at_lsn(st.im, p.replay, st.instance_start, st.t)
    clock = hc.clock_t(st)
    connected = spec.state(st.t) != hr.DOWN
    row = {"is_standby": 1, "receive_lsn": format_lsn(p.flush), "replay_lsn": format_lsn(p.replay),
           "replay_gap_bytes": p.flush - p.replay, "last_replay_at": st.local(replay_t).replace(microsecond=0),
           "replay_delay_s": int(round(clock - replay_t)), "receiver_count": 1 if connected else 0}
    recv = _receiver(st, spec, p) if connected else {k: None for k in _RECEIVER_KEYS}
    return [dict(row, **recv, **_standby_params(st))]


@projector("health.wal_slots")
def wal_slots(st, params):
    """备库上不列槽(待核实:openGauss 备库是否也有同名槽);主库上逐个求槽此刻的状态。"""
    if st.is_standby:
        return []
    cur = hr.align(st.im.primary_lsn(st.t))
    rows = []
    for s in hr.slots_at(st.im, st.model.doc, st.t):
        lag = cur - s.restart_pos if s.restart_pos is not None else None     # 位置有效才算(可为负,同 SQL)
        rows.append({"slot_name": s.spec.name, "slot_type": s.spec.type, "database": s.spec.database,
                     "active": "true" if s.active else "false", "restart_lsn": s.restart_lsn or "",
                     "current_lsn": format_lsn(cur), "lag_bytes": lag})
    return sorted(rows, key=lambda r: (r["lag_bytes"] is None, -(r["lag_bytes"] or 0), r["slot_name"]))


@projector("health.xlog_position")
def xlog_position(st, params):
    """at 是 to_char(clock_timestamp(), '… HH24:MI:SS.US'):固定 6 位微秒,这里直接给那段文字。"""
    if st.is_standby:
        raise _recovery_error(st)
    clock = hc.clock_t(st)
    return [{"lsn": format_lsn(hr.align(st.im.primary_lsn(clock))),
             "at": st.local(clock).strftime("%Y-%m-%d %H:%M:%S.%f")}]


def _peers_configured(st) -> int:
    """配了几条 replconninfo:世界参数里写了就数它们,否则一主两备里每个节点都配了其余节点。"""
    given = [k for k, v in st.params().items() if k.startswith("replconninfo") and str(v or "").strip()]
    return len(given) if given else max(0, len(st.model.doc.instances) - 1)


@projector("health.sync_commit")
def sync_commit(st, params):
    return [{"item": "peers_configured", "value": _peers_configured(st)},
            {"item": "in_recovery", "value": "true" if st.is_standby else "false"},
            {"item": "sync_commit", "value": st.param("synchronous_commit", "on")},
            {"item": "standby_names", "value": _sync_names(st)}]


@projector("health.archive_mode")
def archive_mode(st, params):
    return [{"setting": st.param("archive_mode", "off")}]


def shard_name(st) -> str:
    """GS_GLOBAL_ARCHIVE_STATUS.node_name(分片名):集中式实例只有一个分片,按 dn_<主>_<备>… 的写法(待核实)。"""
    nums = [i.node_name.rsplit("_", 1)[-1] for i in st.model.doc.instances]
    return "dn_" + "_".join(nums)


@projector("health.archive_status")
def archive_status(st, params):
    """只在主 DN 上能查:备库上按恢复中报错(待核实:GaussDB 对备库查这个视图的原文);归档没开时没有分片行(待核实)。
    archive_node 是实际在归档的节点(主库)。lag_bytes = 当前位置 − 归档位置,与平台的归档积压同一个数。"""
    if st.is_standby:
        raise _recovery_error(st)
    if str(st.param("archive_mode", "off") or "off").strip().lower() != "on":
        return []
    a = archive.status(st.model, st.t)
    return [{"node_name": shard_name(st), "archive_node": st.inst.node_name, "archive_lsn": format_lsn(a.archived_pos),
             "current_lsn": format_lsn(a.current_pos), "lag_bytes": a.lag_bytes,
             "force_recycle_warn": 1 if a.force_recycle_warn else 0, "now": st.now.replace(microsecond=0)}]
