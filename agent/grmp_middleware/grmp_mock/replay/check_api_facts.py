"""回放一致性检查 · 管控 API 与库内同一事实的核对(check_api.ApiChecker.run_at 调 check_all)。

库内一侧尽量取库里看得到的东西(会话视图、pg_settings 口径的参数表、health.replication 脚本、执行历史),
不拿平台模型自己的派生函数去比自己;平台时间一律按产品口径换回场景时刻(ck.rt,check_clock.RealTime:真实时刻 − T 的真实时刻),
不用回放的 platform_time —— 回放把显示钟点当成真实时刻时,下面各项会对不上:
  - 实例 IP 与角色:实例列表、组件、主机列表里每个节点按数据 IP / 节点 ID 对到世界里的实例,主备角色一致;
    节点名是文档风格的平台节点名(GaussDB `<实例名>_gaussdbv5dn<序号>_0`、TPOPS `<实例名>_root_<序号-1>`,
    与库内 dn_6001 不同,只能按 IP 对),TPOPS 的 hostname、主机列表的主机名与 TPOPS 节点名相同;
  - 会话数:监控曲线上在线会话、活跃会话的最后一个采样点 = 该节点在那一刻库内的客户端会话数 / 活跃客户端会话数;
    实时会话的 pid 集合 = 此刻库内客户端会话(主节点主机异常时平台给空);会话建立、事务开始、语句开始的毫秒时间戳换回库钟与会话视图一致;
  - SQL 编号:TopSql 的 unique_sql_id 都是世界里的语句;慢 SQL 列表的编号与调用次数 = 该节点执行历史(平台保留期)里
    耗时达到阈值的记录;慢 SQL 详情的开始时刻换回库钟能对上一条执行记录;
  - 参数:实例参数的平台值与各节点库内值相同,不同的必须出现在实例参数差异里;修改历史的时刻换回库钟后,
    改动前一刻库内是旧值、改动后一刻是新值;
  - 复制延迟:监控曲线上备节点的主备延迟 = 那一刻主库上 health.replication 的 primary_lsn − replay_lsn;
  - 曲线:采样点不晚于此刻、落在步长整倍数上、严格递增,各节点序列与时间戳等长,主机宕机的点为空;
    请求的时间窗到此刻为止时,最后一个采样点离此刻不超过一个步长(平台把请求时刻按错的钟点理解就取不到);
  - 告警:首次告警时刻换回库钟与剧本写的一致;指标告警的数值(描述里的「当前值」)与派生曲线在首次告警时刻的值偏差 ≤ 5%;
  - 可恢复时间段:从最早一次成功全量备份结束起,逐日查到此刻,连续且不晚于此刻,不跨归档缺口,
    断开后的每段都从某次成功全量备份结束开始;
  - 复制槽与归档(库内新能力):监控曲线上主节点的复制槽保留量 = 那一刻 health.wal_slots 里最大的 lag_bytes;
    数据盘已用不少于被扣住的 WAL(复制槽保留量与 health.archive_status 的归档落后量取大);
    每次成功的全量备份结束那一刻,库内归档已经追上(health.archive_status 落后不到一个段);
  - 备份窗口:自动备份(派生的每晚备份与剧本写明的 auto 备份)的开始时刻换回库钟,落在当时生效的策略窗口里
    (现在的窗口取策略接口的 start_time;策略改过的,改之前的那些按旧窗口)—— 挂钟写法同在一个钟点框架里。
"""
from __future__ import annotations

import bisect
import re
from typing import Any, Dict, List, Mapping, Optional, Tuple

from .model import env_params, platform_backup, platform_metrics
from .model import platform_alarms as pa
from .model import platform_changes as pc
from .model import platform_ids
from .model import platform_nodes as pn
from .model import platform_time as pt
from .model.platform_sql import SLOW_RETENTION_S

BACKGROUND = "background"
ONLINE, ACTIVE = "rds143_gaussv5_online_session", "rds117_gaussv5_active_session"
DELAY = "rds083_gaussv5_standby_delay"
SLOT_MB, DISK_USED_GB = "rds192_replication_slot_wal_log_size", "sys063_disk_used_size"
MB = 1024.0 * 1024.0
GIB = 1024.0 ** 3
SEGMENT_BYTES = 16 * MB
ALARM_TOLERANCE = 0.05
ROUND_SLACK = 0.01                 # 平台数值保留两位小数
MS_SLACK_S = 0.002                 # 毫秒时间戳向下取整
SECOND_SLACK_S = 1.0               # 只到秒的时间串
PARAM_PROBE_S = 2.0
DAY = 86400.0
_CURRENT = re.compile(r"当前值\s*(-?\d+(?:\.\d+)?)")


def check_all(ck, st, spec: str, got) -> None:
    for fn in (instance_nodes, components, hosts, sessions, realtime, sql_ids, slow_sql, params, param_changes,
               curves, replication, alarms, restore, wal_held, archive_backups, backup_windows):
        try:
            fn(ck, st, spec, got)
        except Exception as exc:                                       # noqa: BLE001 —— 核对自己出错也要说出来
            ck.add(spec, fn.__name__, "核对", "%s: %s" % (type(exc).__name__, str(exc)[:200]))


def _data(got, name: str) -> Optional[Any]:
    hits = got.get(name) or []
    return hits[0].data if hits else None


def _by_node(st) -> Dict[str, Any]:
    return {i.node_name: i for i in st.model.doc.instances}


def _by_ip(st) -> Dict[str, Any]:
    return {i.data_ip: i for i in st.model.doc.instances}


def _role(inst) -> str:
    return platform_ids.ROLE_SLAVE if inst.is_standby else platform_ids.ROLE_MASTER


# -- 实例 IP 与角色 ------------------------------------------------------------------

def _platform_of(api: str) -> str:
    return pn.TPOPS if api.startswith("api.tpops.") else pn.GAUSSDB


def _node_ids(st) -> Dict[str, Any]:
    return {n.node_id: n for n in pn.ids(st).nodes}


def _named_right(ck, spec: str, api: str, item: Mapping[str, Any], nid) -> None:
    """平台节点名是文档风格的那一个;TPOPS 的 hostname 与节点名相同。"""
    want = nid.shown(_platform_of(api))
    if item.get("name") != want or ("hostname" in item and item.get("hostname") != nid.hostname):
        ck.add(spec, api, "实例", "节点 %s 的名字 %s / hostname %s,应为 %s"
               % (nid.node_id, item.get("name"), item.get("hostname"), want))


def instance_nodes(ck, st, spec: str, got) -> None:
    ips, by_id = _by_ip(st), _node_ids(st)
    for name in ("api.gaussdb.instance.list", "api.tpops.instance.list"):
        data = _data(got, name)
        if data is None:
            continue
        insts = data.get("instances") or []
        if len(insts) != 1:
            ck.add(spec, name, "实例", "实例列表应只有本实例一条,实际 %d 条" % len(insts))
            continue
        nodes = insts[0].get("nodes") or []
        if {n.get("data_ip") for n in nodes} != set(ips):
            ck.add(spec, name, "实例", "节点数据 IP %s 与库内实例 %s 不一致"
                   % (sorted(str(n.get("data_ip")) for n in nodes), sorted(ips)))
        for n in nodes:
            inst, nid = ips.get(n.get("data_ip")), by_id.get(n.get("id"))
            if inst is None or nid is None or nid.instance != inst.name or n.get("role") != _role(inst):
                ck.add(spec, name, "实例", "节点 %s:data_ip=%s role=%s 对不上库内实例"
                       % (n.get("name"), n.get("data_ip"), n.get("role")))
                continue
            _named_right(ck, spec, name, n, nid)


def components(ck, st, spec: str, got) -> None:
    by_id = _node_ids(st)
    for name in ("api.gaussdb.instance.components", "api.tpops.instance.components"):
        for node in (_data(got, name) or {}).get("nodes") or []:
            nid = by_id.get(node.get("id"))
            inst = st.model.doc.instance(nid.instance) if nid is not None else None
            dn = next((c for c in node.get("components") or [] if c.get("type") == "DN"), None)
            if inst is None or dn is None or dn.get("id") != inst.node_name:
                ck.add(spec, name, "实例", "节点 %s 没有对应的库内实例或 DN 组件" % node.get("name"))
                continue
            _named_right(ck, spec, name, node, nid)
            expect = "Standby" if inst.is_standby else "Primary"
            if dn.get("status") not in (expect, pn.DOWN) or dn.get("role") != _role(inst):
                ck.add(spec, name, "实例", "DN %s 状态 %s / 角色 %s,库内是 %s"
                       % (node.get("name"), dn.get("status"), dn.get("role"), expect))


def hosts(ck, st, spec: str, got) -> None:
    by_id = {n.node_id: n for n in pn.ids(st).nodes}
    want = _by_node(st)
    for host in (_data(got, "api.tpops.host.list") or {}).get("hosts") or []:
        node = by_id.get(host.get("node_id"))
        ip = (host.get("ip") or {}).get("data_ip")
        if node is None or ip != want[node.node_name].data_ip or host.get("name") != node.hostname:
            ck.add(spec, "api.tpops.host.list", "实例", "主机 %s 的节点 / 数据 IP(%s)/ 主机名与库内实例对不上"
                   % (host.get("name"), ip))


# -- 会话 ----------------------------------------------------------------------------

def _metrics(got) -> Dict[str, Mapping[str, Any]]:
    out: Dict[str, Mapping[str, Any]] = {}
    for r in got.get("api.tpops.monitor.metrics") or []:
        for info in r.data.get("metric_infos") or []:
            for m in info.get("metrics") or []:
                out[m["name"]] = m
    return out


def _last_points(metric: Mapping[str, Any]) -> Dict[str, Tuple[int, float]]:
    out = {}
    stamps = metric.get("timestamps") or []
    for ip, values in (metric.get("series") or {}).items():
        hit = [(ts, v) for ts, v in zip(stamps, values) if v is not None]
        if hit:
            out[ip] = hit[-1]
    return out


def _online_db(s, x: float) -> int:
    return sum(1 for v in s.sessions_at(x) if v.kind != BACKGROUND)


def _active_db(s, x: float) -> int:
    return sum(1 for v in s.active_sessions_at(x) if v.kind != BACKGROUND)


def sessions(ck, st, spec: str, got) -> None:
    metrics, by_ip = _metrics(got), _by_ip(st)
    for name, count in ((ONLINE, _online_db), (ACTIVE, _active_db)):
        for ip, (ts, value) in _last_points(metrics.get(name) or {}).items():
            inst = by_ip.get(ip)
            if inst is None:
                ck.add(spec, "api.tpops.monitor.metrics", "会话", "%s 的序列键 %s 不是任何节点的数据 IP" % (name, ip))
                continue
            x = ck.rt.scene_ms(ts)
            want = count(ck.state(x, inst.name), x)
            if abs(float(value) - want) > 0.5:
                ck.add(spec, "api.tpops.monitor.metrics", "会话", "%s %s 在 %s 为 %s,库内 %d"
                       % (name, inst.node_name, st.local(x).strftime("%H:%M:%S"), value, want))


def _close(ck, ms: Optional[int], at: Optional[float]) -> bool:
    if ms is None or at is None:
        return ms is None and at is None
    return abs(ck.rt.scene_ms(ms) - at) <= MS_SLACK_S


def realtime(ck, st, spec: str, got) -> None:
    for name in ("api.gaussdb.session.realtime", "api.tpops.session.realtime"):
        data = _data(got, name)
        if data is None:
            continue
        healthy = pn.node_view(st, st.model.doc.primary().node_name, st.t).healthy
        views = {str(v.pid): v for v in st.sessions_at(st.t) if v.kind != BACKGROUND} if healthy else {}
        rows = data.get("sessions") or []
        if {r.get("pid") for r in rows} != set(views):
            ck.add(spec, name, "会话", "实时会话 %d 条,库内客户端会话 %d 条,pid 对不上" % (len(rows), len(views)))
            continue
        for r in rows:
            v = views[r["pid"]]
            pairs = (("back_end_start", v.backend_start), ("transaction_start", v.xact_start),
                     ("query_start", v.query_start))
            bad = [k for k, at in pairs if not _close(ck, r.get(k), at)]
            if bad:
                ck.add(spec, name, "时间", "会话 %s 的 %s 换回库钟与会话视图不一致" % (r["pid"], bad))
                break


# -- SQL --------------------------------------------------------------------------

def sql_ids(ck, st, spec: str, got) -> None:
    rows = (_data(got, "api.tpops.topsql.list") or {}).get("rows") or []
    bad = [r.get("unique_sql_id") for r in rows if st.sql_by_id(int(r.get("unique_sql_id") or 0)) is None]
    if bad:
        ck.add(spec, "api.tpops.topsql.list", "SQL", "这些 unique_sql_id 不是库里的语句:%s" % bad[:5])


Runs = Dict[str, List[Tuple[float, float]]]          # sql_id → [(开始, 耗时毫秒)]


def _history(ck, st, cache: Dict[Tuple[str, str, str], Runs], node_id: str, params: Mapping[str, str]) -> Runs:
    """该节点(平台节点 ID)在请求时间窗内的执行历史(平台保留期),按语句编号归好;同一节点、同一时间窗只取一次。"""
    key = (node_id, params["start_time"], params["end_time"])
    if key not in cache:
        a, b = ck.rt.scene_text(params["start_time"]), ck.rt.scene_text(params["end_time"])
        runs: Runs = {}
        inst = _node_ids(st)[node_id].instance
        for r in ck.state(st.t, inst).statement_history(a, b, retention_s=SLOW_RETENTION_S):
            if r.sql_id:
                runs.setdefault(str(r.sql_id), []).append((r.start, r.duration_ms))
        cache[key] = {k: sorted(v) for k, v in runs.items()}         # 按开始时刻排好,详情按二分查
    return cache[key]


def _slow_lists(ck, st, spec: str, got, cache) -> None:
    for name in ("api.gaussdb.slowsql.list", "api.tpops.slowsql.list"):
        for res in got.get(name) or []:
            limit_ms = float(res.params.get("threshold", "1")) * 1000.0
            for row in res.data.get("slow_sql_infos") or []:
                runs = _history(ck, st, cache, row["node_id"], res.params).get(row["sql_id"], [])
                calls = sum(1 for _, ms in runs if ms >= limit_ms)
                if calls != row.get("calls"):
                    ck.add(spec, name, "SQL", "%s 上 %s 的慢执行 %s 次,执行历史里 %d 次"
                           % (row["node_name"], row["sql_id"], row.get("calls"), calls))


def _near(runs: List[Tuple[float, float]], at: float) -> bool:
    """按开始时刻排好的执行里有没有一条开始于 at 前后 1 秒内。"""
    i = bisect.bisect_left(runs, (at - SECOND_SLACK_S, float("-inf")))
    return i < len(runs) and runs[i][0] <= at + SECOND_SLACK_S


def _slow_details(ck, st, spec: str, got, cache) -> None:
    for name in ("api.gaussdb.slowsql.detail", "api.tpops.slowsql.detail"):
        for res in got.get(name) or []:
            for row in res.data.get("slow_sql_details") or []:
                runs = _history(ck, st, cache, row["node_id"], res.params).get(row["sql_id"], [])
                at = ck.rt.scene_text(row.get("start_time"))
                if at is None or not _near(runs, at):
                    ck.add(spec, name, "时间", "慢 SQL %s 的开始时刻 %s 对不上执行历史" % (row["sql_id"], row.get("start_time")))
                    break


def slow_sql(ck, st, spec: str, got) -> None:
    cache: Dict[Tuple[str, str, str], Runs] = {}
    _slow_lists(ck, st, spec, got, cache)
    _slow_details(ck, st, spec, got, cache)


# -- 参数 ---------------------------------------------------------------------------

def _db_values(ck, st, inst: str, t: float) -> Dict[str, str]:
    s = ck.state(t, inst)
    return {r.name: pc.display(st, r.name, r.setting) for r in env_params.instance_rows(s, t)}


def params(ck, st, spec: str, got) -> None:
    plat = (_data(got, "api.gaussdb.config.instance") or {}).get("configuration_parameters") or []
    diffs = {d["name"]: d for d in (_data(got, "api.gaussdb.config.instance_difference") or {}).get("differences") or []}
    per_inst = {i.name: _db_values(ck, st, i.name, st.t) for i in st.model.doc.instances}
    for p in plat:
        name, value = p.get("name"), p.get("value")
        actual = {vals[name] for vals in per_inst.values() if name in vals}
        if actual and actual != {value} and (name not in diffs or diffs[name]["instance_value"] not in actual):
            ck.add(spec, "api.gaussdb.config.instance", "参数", "%s 平台值 %s,库内 %s,差异列表里没有"
                   % (name, value, sorted(actual)))
            return


def param_changes(ck, st, spec: str, got) -> None:
    primary = st.model.doc.primary().name
    for h in (_data(got, "api.gaussdb.config.change_history") or {}).get("histories") or []:
        at = ck.rt.scene_text(h.get("updated_at"))
        name = h.get("parameter_name")
        before = _db_values(ck, st, primary, at - PARAM_PROBE_S).get(name)
        after = _db_values(ck, st, primary, at + PARAM_PROBE_S).get(name)
        if before != h.get("old_value") or after != h.get("new_value"):
            ck.add(spec, "api.gaussdb.config.change_history", "参数", "%s 在 %s 由 %s 改为 %s,库内前后是 %s → %s"
                   % (name, h.get("updated_at"), h.get("old_value"), h.get("new_value"), before, after))


# -- 曲线与复制延迟 ----------------------------------------------------------------------

def _up_at(st, node: str, x: float) -> bool:
    return pn.node_view(st, node, x).up


def _curve(ck, st, spec: str, m: Mapping[str, Any], step_s: int, now_ms: int, ips: Mapping[str, Any]) -> None:
    stamps = m.get("timestamps") or []
    name = "api.tpops.monitor.metrics"
    if any(ts > now_ms for ts in stamps) or any(b <= a for a, b in zip(stamps, stamps[1:])):
        ck.add(spec, name, "曲线", "%s 的采样点晚于此刻或不递增" % m["name"])
    elif any(ts % (step_s * 1000) for ts in stamps):
        ck.add(spec, name, "曲线", "%s 的采样点不在 %d 秒整倍数上" % (m["name"], step_s))
    for ip, values in (m.get("series") or {}).items():
        if len(values) != len(stamps) or ip not in ips:
            ck.add(spec, name, "曲线", "%s 的序列 %s 与时间戳不等长或不是节点 IP" % (m["name"], ip))
            return
        down = [ts for ts, v in zip(stamps, values)
                if v is not None and not _up_at(st, ips[ip].node_name, ck.rt.scene_ms(ts))]
        if down:
            ck.add(spec, name, "曲线", "%s 在 %s 主机宕机时仍有数据" % (m["name"], ips[ip].node_name))


def _reaches_now(ck, st, spec: str, r, m: Mapping[str, Any], step_s: int, now_ms: int) -> None:
    """请求的时间窗(真实时刻)到此刻为止的,最后一个采样点离此刻不超过一个步长:平台把时间窗按别的钟点理解时
    (差了显示偏移 Δ),要么一个点也取不到,要么取到的是另一段。"""
    end = ck.rt.scene_text(r.params.get("end_time"))
    stamps = m.get("timestamps") or []
    if end is None or end < st.t - step_s:
        return
    if not stamps or now_ms - stamps[-1] > (step_s + 1) * 1000:
        ck.add(spec, "api.tpops.monitor.metrics", "曲线", "%s 在请求的时间窗里取不到此刻附近的采样点" % m["name"])


def curves(ck, st, spec: str, got) -> None:
    now_ms, ips = ck.rt.epoch_ms(st.t), _by_ip(st)
    for r in got.get("api.tpops.monitor.metrics") or []:
        for info in r.data.get("metric_infos") or []:
            for m in info.get("metrics") or []:
                step = max(int(m.get("collection_frequency") or 0), int(info["time_interval"]))
                _curve(ck, st, spec, m, step, now_ms, ips)
                _reaches_now(ck, st, spec, r, m, step, now_ms)


def _lsn(text: str) -> Optional[int]:
    hi, sep, lo = str(text or "").partition("/")
    try:
        return (int(hi, 16) << 32) + int(lo, 16) if sep else None
    except ValueError:
        return None


def _replication_rows(ck, x: float) -> Dict[str, Mapping[str, Any]]:
    rows = ck.backend._projectors["health.replication"](ck.state(x), {})          # noqa: SLF001 —— 库内脚本的投影
    return {str(r.get("application_name")): r for r in rows}


def replication(ck, st, spec: str, got) -> None:
    ips = _by_ip(st)
    for ip, (ts, value) in _last_points(_metrics(got).get(DELAY) or {}).items():
        inst = ips.get(ip)
        if inst is None or not inst.is_standby:
            continue
        x = ck.rt.scene_ms(ts)
        row = _replication_rows(ck, x).get(inst.node_name)
        if row is None:
            continue                                   # 那一刻备库没连上:库里没有这一行,平台取的是断开时的位置
        primary, replay = _lsn(row.get("primary_lsn")), _lsn(row.get("replay_lsn"))
        want = max(0.0, (primary - replay) / MB) if primary is not None and replay is not None else None
        if want is not None and abs(float(value) - want) > ROUND_SLACK + 0.01 * want:
            ck.add(spec, "api.tpops.monitor.metrics", "复制", "%s 主备延迟 %s MB,库内 health.replication 为 %.2f MB"
                   % (inst.node_name, value, want))


# -- 告警 ---------------------------------------------------------------------------

def alarms(ck, st, spec: str, got) -> None:
    model = {a.alarm_id: a for a in pa.alarms_at(st, st.t)}
    for res in got.get("api.tpops.alarm.records") or []:
        if res.params.get("is_convergence") == "true":
            continue
        for rec in res.data.get("records") or []:
            a = model.get(rec.get("alarm_id"))
            if a is None:
                continue
            first = rec.get("first_alarm_time")
            if isinstance(first, int) and abs(ck.rt.scene_ms(first) - a.first) > MS_SLACK_S:
                ck.add(spec, "api.tpops.alarm.records", "时间", "%s 的首次告警时刻换回库钟是 %s,剧本写的是 %s"
                       % (a.spec.name, st.local(ck.rt.scene_ms(first)).strftime("%m-%d %H:%M:%S"),
                          st.local(a.first).strftime("%m-%d %H:%M:%S")))
            if not a.metric:
                continue
            curve = platform_metrics.value_at(st, pa.curve_node(st, a.spec), a.metric, a.first)
            shown = _CURRENT.search(str(rec.get("description") or ""))
            value = float(shown.group(1)) if shown else a.value
            if curve is not None and value is not None and abs(value - curve) > max(ALARM_TOLERANCE * abs(curve),
                                                                                     ROUND_SLACK):
                ck.add(spec, "api.tpops.alarm.records", "告警", "%s 的数值 %s 与曲线在首次告警时刻的值 %.2f 偏差超过 5%%"
                       % (a.spec.name, value, curve))


# -- 可恢复时间段 ----------------------------------------------------------------------

def _full_backups(ck, st, spec: str) -> List[Tuple[float, float]]:
    res = ck.call(st, spec, "api.tpops.backup.list", {"instance_id": pn.ids(st).instance_id, "limit": "100"})
    rows = (res.data.get("backups") or []) if res is not None else []
    out = [(ck.rt.scene_text(b["begin_time"]), ck.rt.scene_text(b["end_time"])) for b in rows
           if b.get("status") == "COMPLETED" and b.get("end_time")]
    return sorted(out)


def _dates(ck, st, since: float) -> List[str]:
    """从 since 到此刻经过的每个 UTC 日期。"""
    out, day = [], since
    while day < st.t:
        out.append(ck.rt.utc_date(day))
        day += DAY
    out.append(ck.rt.utc_date(st.t))
    return list(dict.fromkeys(out))


def _windows(ck, st, spec: str, since: float) -> List[Tuple[float, float]]:
    """逐日查可恢复时间段,首尾相接的(跨 UTC 零点)并成一段。"""
    out: List[Tuple[float, float]] = []
    for date in _dates(ck, st, since):
        res = ck.call(st, spec, "api.tpops.backup.restore_windows", {"instance_id": pn.ids(st).instance_id, "date": date})
        for w in (res.data.get("restore_time") or []) if res is not None else []:
            a, b = ck.rt.scene_ms(w["start_time"]), ck.rt.scene_ms(w["end_time"])
            if out and abs(a - out[-1][1]) <= MS_SLACK_S:
                out[-1] = (out[-1][0], b)
            else:
                out.append((a, b))
    return out


def _gaps(st) -> List[Tuple[float, float]]:
    return [(float(a), float("inf") if b is None else float(b)) for fn in platform_backup.ARCHIVE_GAPS for a, b in fn(st)]


def restore(ck, st, spec: str, got) -> None:
    name = "api.tpops.backup.restore_windows"
    if name not in got and not any(e.name == name for e in ck.entries):
        return                                         # 本次没选这个接口(--scripts 筛掉了)
    fulls = _full_backups(ck, st, spec)
    if not fulls:
        if (_data(got, name) or {}).get("restore_time"):
            ck.add(spec, name, "恢复", "没有成功的全量备份,却给了可恢复时间段")
        return
    wins = _windows(ck, st, spec, fulls[0][1])
    ends = [e for _, e in fulls]
    if not wins or abs(wins[0][0] - fulls[0][1]) > SECOND_SLACK_S:
        ck.add(spec, name, "恢复", "可恢复时间段没有从最早一次成功全量备份结束时开始")
    if wins and wins[-1][1] > st.t + MS_SLACK_S:
        ck.add(spec, name, "恢复", "可恢复时间段晚于此刻")
    for a, _ in wins[1:]:
        if not any(abs(a - e) <= SECOND_SLACK_S for e in ends):
            ck.add(spec, name, "恢复", "断开后的一段不是从某次成功全量备份结束时开始")
            break
    if any(a < gb and ga < b for a, b in wins for ga, gb in _gaps(st)):
        ck.add(spec, name, "恢复", "可恢复时间段跨过了归档缺口")


# -- 复制槽与归档 ---------------------------------------------------------------------

def _sql_rows(ck, script: str, x: float) -> List[Mapping[str, Any]]:
    """主库在 x 时刻这条库内脚本的投影(行是 Python 值)。"""
    return list(ck.backend._projectors[script](ck.state(x), {}))                 # noqa: SLF001 —— 库内脚本的投影


def _slot_lag(ck, x: float) -> float:
    lags = [float(r["lag_bytes"]) for r in _sql_rows(ck, "health.wal_slots", x) if r.get("lag_bytes") is not None]
    return max([0.0] + lags)


def _archive_lag(ck, x: float) -> Optional[float]:
    rows = _sql_rows(ck, "health.archive_status", x)
    return float(rows[0]["lag_bytes"]) if rows and rows[0].get("lag_bytes") is not None else None


def wal_held(ck, st, spec: str, got) -> None:
    ip = st.model.doc.primary().data_ip
    ms = _metrics(got)
    slot = _last_points(ms.get(SLOT_MB) or {}).get(ip)
    if slot is not None:
        x = ck.rt.scene_ms(slot[0])
        want = _slot_lag(ck, x) / MB
        if abs(float(slot[1]) - want) > ROUND_SLACK + 1e-6 * want:
            ck.add(spec, "api.tpops.monitor.metrics", "复制槽", "复制槽保留量 %s MB,库内 health.wal_slots 为 %.2f MB"
                   % (slot[1], want))
    used = _last_points(ms.get(DISK_USED_GB) or {}).get(ip)
    if used is not None:
        x = ck.rt.scene_ms(used[0])
        held = max(_slot_lag(ck, x), _archive_lag(ck, x) or 0.0)
        if float(used[1]) * GIB + ROUND_SLACK * GIB < held:
            ck.add(spec, "api.tpops.monitor.metrics", "磁盘", "数据盘已用 %s GB,少于库内被扣住的 WAL %.2f GB"
                   % (used[1], held / GIB))


def archive_backups(ck, st, spec: str, got) -> None:
    if "api.tpops.backup.list" not in got and not any(e.name == "api.tpops.backup.list" for e in ck.entries):
        return
    for _begin, end in _full_backups(ck, st, spec):
        lag = _archive_lag(ck, end)
        if lag is not None and lag >= SEGMENT_BYTES:
            ck.add(spec, "api.tpops.backup.list", "恢复", "%s 结束的全量备份成功,但那一刻库内归档落后 %.0f MB"
                   % (st.local(end).strftime("%m-%d %H:%M:%S"), lag / MB))


# -- 备份窗口 ---------------------------------------------------------------------------

def _policy_window(ck, st, spec: str, got) -> Optional[str]:
    for name in ("api.tpops.backup.policy", "api.gaussdb.backup.policy"):
        data = _data(got, name)
        if data is not None:
            return (data.get("backup_policy") or {}).get("start_time")
    res = ck.call(st, spec, "api.tpops.backup.policy", {"instance_id": pn.ids(st).instance_id})
    return ((res.data.get("backup_policy") or {}).get("start_time")) if res is not None else None


def _db_clock_s(st, x: float) -> float:
    at = st.local(x)
    return at.hour * 3600.0 + at.minute * 60.0 + at.second + at.microsecond / 1e6


def backup_windows(ck, st, spec: str, got) -> None:
    if "api.tpops.backup.list" not in got and not any(e.name == "api.tpops.backup.list" for e in ck.entries):
        return
    current = _policy_window(ck, st, spec, got)
    pol = pn.spec(st).policy
    previous = pt.shown_window(st, pol.previous_start_time) if pol.changed_at is not None else None
    res = ck.call(st, spec, "api.tpops.backup.list", {"instance_id": pn.ids(st).instance_id, "limit": "100"})
    for row in (res.data.get("backups") or []) if res is not None and current else []:
        x = ck.rt.scene_text(row.get("begin_time"))
        if row.get("type") != "auto" or x is None:
            continue
        window = previous if previous and x < pol.changed_at else current
        if not pt.in_window(_db_clock_s(st, x), window):
            ck.add(spec, "api.tpops.backup.list", "备份", "自动备份 %s 开始于库钟 %s,不在当时的策略窗口 %s 里"
                   % (row.get("name"), st.local(x).strftime("%m-%d %H:%M:%S"), window))
