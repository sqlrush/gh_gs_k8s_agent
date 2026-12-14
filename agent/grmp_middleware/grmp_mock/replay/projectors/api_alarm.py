"""管控 API 投影器:平台告警。数据全部取 model/platform_alarms.alarms_at(此刻平台上看得到的告警,新的在前)。

  api.tpops.alarm.records   POST /v3/alarm/records             TPOPS API 参考「告警结果列表」
  api.tpops.alarm.counts    GET  /v3/alarm/records/statistic   TPOPS API 参考「告警数量查询」

告警列表(字段照 catalog 与响应示例):
  - is_active=true 只列激活(activated)的告警,false 只列已恢复(recovered)/ 已清除(cleared)的历史告警;
  - is_convergence=false 一条告警一行,带 node_id(节点 ID,实例级告警为空串)与 description;
    is_convergence=true 按(告警名、级别、告警类型)收敛成一组一行:alarm_items_sum 是组内条数,首次 / 最新告警时间取组内
    最早 / 最晚,其余字段取组内最新的一条;收敛行不带 node_id、description(文档:两者只在 false 时生效);
  - alarm_id 过滤按相等;instance_id 过滤:不是本实例回空列表,是本实例只留实例告警(文档:instance_id 只对 metric / event
    类告警生效,系统告警的 instance_id / instance_name 为空串);
  - offset / limit 真分页(offset 从 0 起,limit 默认 10,1–100),total_count 是过滤后的总条数;
  - first_alarm_time / last_alarm_time 是毫秒时间戳;status 照模型 activated / recovered / cleared;
  - alarm_type 照世界写的类型(metric / event / system-metric / system-event / system),alarm_category 照模型
    (世界没写时指标类「性能监控」、事件类「实例状态」);
  - component_name:挂在节点上的告警为节点名(dn_6001 …),实例级告警为告警名(响应示例的写法);
  - alarm_duration「X小时Y分钟」(响应示例的写法,不足一分钟按 0 分钟):激活的算到此刻,已恢复 / 清除的算到恢复时刻;
  - 告警数值写在描述里(模型的 description:世界写了描述用世界的;指标告警为「<名称>:当前值 <值><单位>,阈值 …」,
    值以世界写的 value 为准,没写取派生曲线在首次告警时刻的值,与监控曲线该点的值相同)。
告警数量:只数激活的告警,按 notice / minor / major / critical 四级各一项;告警类型以 system 开头的计入系统告警,
其余计入实例告警。
"""
from __future__ import annotations

from typing import Any, Dict, List, Mapping, Tuple

from ..model import platform_alarms as pa
from ..model import platform_nodes as pn
from ..model import platform_time as pt
from . import _api_util as u

SYSTEM_PREFIX = "system"
ITEMS_ONE = 1
MINUTE, HOUR = 60, 3600
DURATION_FMT = "%d小时%d分钟"
DETAIL_ONLY = ("node_id", "description")


def is_system(a: pa.Alarm) -> bool:
    return a.spec.type.startswith(SYSTEM_PREFIX)


def _duration(st, a: pa.Alarm) -> str:
    end = st.t if a.active else (a.cleared if a.cleared is not None else a.last)
    seconds = max(0, int(end - a.first))
    return DURATION_FMT % (seconds // HOUR, seconds % HOUR // MINUTE)


def _node_id(st, a: pa.Alarm) -> str:
    hit = pn.ids(st).node_by_name(a.node) if a.node else None
    return hit.node_id if hit else ""


def _record(st, a: pa.Alarm) -> Dict[str, Any]:
    ids = pn.ids(st)
    own = not is_system(a)
    return {
        "severity": a.spec.severity, "status": a.status, "alarm_id": a.alarm_id, "alarm_name": a.spec.name,
        "alarm_category": a.category, "instance_id": ids.instance_id if own else "",
        "instance_name": ids.instance_name if own else "", "node_id": _node_id(st, a),
        "alarm_items_sum": ITEMS_ONE, "alarm_type": a.spec.type,
        "first_alarm_time": pt.epoch_ms(st, a.first), "last_alarm_time": pt.epoch_ms(st, a.last),
        "alarm_duration": _duration(st, a), "component_name": a.node or a.spec.name,
        "description": a.description,
    }


def _group_key(a: pa.Alarm) -> Tuple[str, str, str]:
    return a.spec.name, a.spec.severity, a.spec.type


def _converge(st, alarms: List[pa.Alarm]) -> List[Dict[str, Any]]:
    """收敛:同组一行;组按最新一条的先后排(alarms 已是新的在前)。"""
    groups: Dict[Tuple[str, str, str], List[pa.Alarm]] = {}
    for a in alarms:
        groups.setdefault(_group_key(a), []).append(a)
    out = []
    for members in groups.values():
        head = {k: v for k, v in _record(st, members[0]).items() if k not in DETAIL_ONLY}
        out.append(dict(head, alarm_items_sum=len(members),
                        first_alarm_time=min(pt.epoch_ms(st, m.first) for m in members),
                        last_alarm_time=max(pt.epoch_ms(st, m.last) for m in members)))
    return out


def _selected(st, typed: Mapping[str, Any]) -> List[pa.Alarm]:
    want_active = bool(typed.get("is_active"))
    hits = [a for a in pa.alarms_at(st, st.t) if a.active == want_active]
    if typed.get("alarm_id") not in (None, ""):
        hits = [a for a in hits if a.alarm_id == str(typed["alarm_id"])]
    if typed.get("instance_id") not in (None, ""):
        hits = [a for a in hits if not is_system(a)] if u.check_instance_opt(st, typed) else []
    return hits


def alarm_records(st, typed: Mapping[str, Any], request) -> Dict[str, Any]:
    hits = _selected(st, typed)
    rows = _converge(st, hits) if typed.get("is_convergence") else [_record(st, a) for a in hits]
    return {"records": u.page(rows, typed), "total_count": len(rows)}


def _stats(alarms: List[pa.Alarm]) -> List[Dict[str, Any]]:
    return [{"severity": s, "count": sum(1 for a in alarms if a.spec.severity == s)} for s in pa.SEVERITY_ORDER]


def alarm_counts(st, typed: Mapping[str, Any], request) -> Dict[str, Any]:
    active = pa.active_alarms(st, st.t)
    return {"system_severity_statistics": _stats([a for a in active if is_system(a)]),
            "instance_severity_statistics": _stats([a for a in active if not is_system(a)])}


API_PROJECTORS = {
    "api.tpops.alarm.records": alarm_records,
    "api.tpops.alarm.counts": alarm_counts,
}
