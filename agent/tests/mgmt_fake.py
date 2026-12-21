"""common/mgmt 单测共用:假取数器(不连网)+ 按 catalog response_fields 造的平台响应样例。

假取数器每次调用都用仓库里的真实登记(scripts/registry/api)校验参数名与类型(api_entry.parse_values / check_window)
—— 适配层传错一个参数名,单测当场炸,等于把「我用到的每个 API 与参数名」逐一和登记核对了一遍。
响应默认按登记的 response.keep/drop 过滤(模拟 GRMP);grmp_filter=False 时原样返回,用来单测适配层自己那道敏感字段兜底。

**「此刻」固定(session() 用 FixedClock)。** 下面的平台响应样例,时刻都写死在 2026-12-08 ~ 12-11 10:00(库钟);
适配层的缺省时间窗(巡检 7 天、备份 3 天、告警与变更 24 小时……)从「此刻」往回推,有的还在本地按时间窗筛记录。
用真实当前时间时,日子一长记录就滑出窗口,断言跟着日期失效(到 2026-12-18 巡检两条记录都出了 7 天窗,
检查项接口不再被调到)。所以测试里的此刻固定在样例之后不久的 NOW_DB,只改测试侧,产品的时间窗语义不动。
"""
from __future__ import annotations

import datetime as _dt
import pathlib
from typing import Any, Dict, Iterable, List, Mapping, Optional

from common.grmp import api_entry
from common.grmp.api_registry import ApiRegistry
from common.grmp.errors import ApiNotEnabled
from common.mgmt import MgmtSession, apis
from common.mgmt.clock import Clock

REGISTRY = pathlib.Path(__file__).resolve().parents[1] / "scripts" / "registry"
REG = ApiRegistry(REGISTRY)
DATA_IP = "10.0.0.9"
INSTANCE_ID = "inst-9in14"
OFFSET = _dt.timedelta(hours=8)          # 库在东八区
EPOCH = _dt.datetime(1970, 1, 1)
NOW_DB = "2026-12-11 12:00:00"           # 测试里的「此刻」(库钟):最晚一条样例(12-11 10:00)之后不久


class FixedClock(Clock):
    """库钟固定在 NOW_DB;显式给 utc 时照常按偏移换算。"""

    def now(self, utc: Optional[_dt.datetime] = None) -> _dt.datetime:
        if utc is not None:
            return super().now(utc)
        return _dt.datetime.strptime(NOW_DB, "%Y-%m-%d %H:%M:%S")


CLOCK = FixedClock(OFFSET)


def ms(db_text: str) -> int:
    """库钟文本 → 毫秒时间戳(按东八区)。"""
    at = _dt.datetime.strptime(db_text, "%Y-%m-%d %H:%M:%S")
    return int((at - OFFSET - EPOCH).total_seconds() * 1000)


class FakeRunner:
    """responses:api → 响应 | callable(typed_values) | 异常。enabled 缺省 = responses 里的全部。"""

    def __init__(self, responses: Mapping[str, Any], enabled: Optional[Iterable[str]] = None,
                 grmp_filter: bool = True):
        self.responses = dict(responses)
        self.enabled = set(enabled) if enabled is not None else set(self.responses)
        self.grmp_filter = grmp_filter
        self.calls: List[tuple] = []

    def run(self, script, values=None):
        return []

    def api_enabled(self, api: str) -> bool:
        return api in self.enabled

    def api_entry(self, api: str):
        return REG.find(api) if api in self.enabled else None

    def run_api(self, api: str, values: Optional[Mapping[str, str]] = None) -> Any:
        if api not in self.enabled:
            raise ApiNotEnabled(api, "管控接口 %s 本环境未开通" % api)
        entry = REG.find(api)
        assert all(isinstance(v, str) for v in (values or {}).values()), "取值一律字符串承载"
        typed = api_entry.parse_values(entry, values or {})
        api_entry.check_window(entry, typed)
        self.calls.append((api, dict(values or {})))
        resp = self.responses[api]
        if isinstance(resp, Exception):
            raise resp
        data = resp(typed) if callable(resp) else resp
        return api_entry.filter_response(data, entry.keep, entry.drop) if self.grmp_filter else data

    def called(self, api: str) -> List[Dict[str, str]]:
        return [v for a, v in self.calls if a == api]


def session(responses: Mapping[str, Any], enabled: Optional[Iterable[str]] = None, **kw: Any) -> MgmtSession:
    runner = FakeRunner({**PLATFORM, **responses} if kw.pop("with_platform", True) else responses,
                        enabled=enabled, grmp_filter=kw.pop("grmp_filter", True))
    return MgmtSession(runner, kw.pop("data_ip", DATA_IP), db_clock=CLOCK, registry=REG)


# ---------------------------------------------------------------- 平台响应样例(字段名照 catalog)

def _instances(role_primary: str = "master", role_standby: str = "slave") -> Dict[str, Any]:
    return {"total_count": 2, "instances": [
        {"id": "other-in14", "name": "other", "status": "ACTIVE", "type": "Centralization",
         "private_ips": ["10.0.0.5"], "port": 8000, "datastore": {"version": "V2.0-3.2"},
         "nodes": [{"id": "o1", "role": role_primary, "status": "ACTIVE", "private_ip": "10.0.0.5"}]},
        {"id": INSTANCE_ID, "name": "core-db", "status": "ACTIVE", "type": "Centralization",
         "private_ips": ["10.0.0.9"], "port": 8000,
         "datastore": {"version": "V2.0-3.2", "complete_kernel_version": "505.1.0.SPC0100"},
         "flavor_info": {"spec_code": "gaussdb.opengauss.ee.dn.m6.2xlarge.8.in"}, "volume": {"size": 1000},
         "nodes": [{"id": "n1", "name": "core-db_node_1", "role": role_primary, "status": "ACTIVE",
                    "private_ip": "10.0.0.9"},
                   {"id": "n2", "name": "core-db_node_2", "role": role_standby, "status": "ACTIVE",
                    "private_ip": "10.0.0.10"}]}]}


def _alarms(typed: Mapping[str, Any]) -> Dict[str, Any]:
    if typed["is_active"]:
        return {"records": [
            {"alarm_id": "a1", "instance_id": INSTANCE_ID, "node_id": "n2", "alarm_name": "节点故障",
             "severity": "critical", "status": "activated", "first_alarm_time": {"time": ms("2026-12-11 09:40:00")},
             "last_alarm_time": ms("2026-12-11 09:44:00"), "description": "dn_6002 故障"},
            {"alarm_id": "a9", "instance_id": "other-in14", "alarm_name": "磁盘使用率过高", "severity": "major",
             "status": "activated", "first_alarm_time": ms("2026-12-11 08:00:00")}]}
    return {"records": [
        {"alarm_id": "a2", "instance_id": INSTANCE_ID, "node_id": "n1", "alarm_name": "CPU使用率过高",
         "severity": "major", "status": "cleared", "first_alarm_time": "2026-12-11T00:57:00Z",
         "last_alarm_time": "2026-12-11T01:15:00Z", "description": "93%"},
        {"alarm_id": "a3", "instance_id": INSTANCE_ID, "alarm_name": "连接数过高", "severity": "minor",
         "status": "recovered", "first_alarm_time": "2026-12-07T01:00:00Z", "last_alarm_time": "2026-12-07T02:00:00Z"}]}


NODE_IPS = {"n1": "10.0.0.9", "n2": "10.0.0.10"}
NODE_VALUES = {"n1": [10.5, 93.0], "n2": [12, None]}      # 备节点第二个点平台给 null(主机宕机时段)


def _metrics(typed: Mapping[str, Any]) -> Dict[str, Any]:
    """文档响应示例的形状:每个指标一条,node_id 是所查节点 ID 逗号拼接(主在前),series 以节点数据 IP 为键。"""
    t0 = typed["start_time"]
    nodes = typed.get("node_ids") or ["n1", "n2"]
    return {"metric_infos": [{"instance_id": typed["instance_id"], "time_interval": 60, "metrics": [
        {"name": name, "node_id": ",".join(nodes), "collection_frequency": 60,
         "series": {NODE_IPS[n]: NODE_VALUES[n] for n in nodes}, "timestamps": [t0, t0 + 60000]}
        for name in typed["metric_names"]]}]}


def _restore(typed: Mapping[str, Any]) -> Dict[str, Any]:
    return {"restore_time": [{"start_time": ms("2026-12-10 08:00:00"), "end_time": ms("2026-12-10 09:30:00")}]}


PLATFORM: Dict[str, Any] = {
    apis.G_INSTANCES: _instances(),
    apis.T_INSTANCES: _instances("master", "slave"),
    apis.G_COMPONENTS: {"total_count": 2, "nodes": [
        {"id": "n1", "name": "core-db_node_1", "availability_zone_id": "az1", "status": "ACTIVE", "components": [
            {"id": "dn_6001", "role": "master", "status": "Primary", "type": "DN", "detail": "Normal"},
            {"id": "cm_1", "role": "master", "status": "Normal", "type": "CM", "detail": ""}]},
        {"id": "n2", "name": "core-db_node_2", "availability_zone_id": "az1", "status": "FAULT", "components": [
            {"id": "dn_6002", "role": "slave", "status": "Down", "type": "DN", "detail": "Disconnected"}]}]},
    apis.T_COMPONENTS: [{"total_count": 2, "nodes": [
        {"id": "n1", "hostname": "host-a", "status": "ACTIVE", "components": [
            {"id": "dn_6001", "type": "DN", "role": "master", "status": "Primary", "detail": "Normal"}]},
        {"id": "n2", "hostname": "host-b", "status": "FAULT", "components": [
            {"id": "dn_6002", "type": "DN", "role": "standby", "status": "Down", "detail": "Disconnected"}]}]}],
    apis.T_HOSTS: {"total_count": 3, "hosts": [
        {"id": "h1", "name": "host-a", "data_center_id": "dc1", "type": "BMS", "os": {"os_version": "EulerOS 2.0"},
         "spec": {"vcpus": "64", "mem": "256"}, "status": "使用中"},
        {"id": "h2", "name": "host-b", "data_center_id": "dc1", "type": "BMS", "os": {"os_version": "EulerOS 2.0"},
         "spec": {"vcpus": "64", "mem": "256GB"}, "status": "使用中"},
        {"id": "h3", "name": "host-z", "data_center_id": "dc2", "type": "VM", "status": "使用中"}]},
    apis.G_HA_BALANCE: {"balanced": False},
    apis.G_VOLUME: {"used": "820.5", "total": "1000"},
    apis.G_DR: {"instance_id": INSTANCE_ID, "status": "Normal", "rpo": "2", "rto": "30", "rpo_threshold": "60",
                "rto_threshold": "600", "switchover_progress": "", "failover_progress": "0%"},
    apis.T_DR: {"instance_id": INSTANCE_ID, "status": "Normal", "rpo": "3", "rto": "40"},
    apis.T_ALARMS: _alarms,
    apis.T_ALARM_COUNTS: {"system_severity_statistics": [{"severity": "Critical", "count": 0},
                                                         {"severity": "major", "count": 2}],
                          "instance_severity_statistics": [{"level": "critical", "num": "1"}]},
    apis.T_METRIC_GROUPS: {"series": [{"name": "CPUMEMORY", "metrics": [{"name": "cpu_usage", "unit": "%"},
                                                                        {"name": "mem_usage", "unit": "%"}]},
                                      {"name": "IOSTORAGE", "metrics": [{"name": "disk_usage", "unit": "%"}]}]},
    apis.T_METRICS: _metrics,
    apis.T_TOPSQL: {"total_count": 1, "rows": [
        {"sql_template": "select * from t_account where id = ?", "calls": 3608, "db_time": 360.06, "cpu_time": 0.1,
         "io_time": 0.0, "avg_elapse_time": 0.1, "max_elapse_time": 0.42, "component_name": "dn_6001_6002_6003",
         "unique_sql_id": 1252930335, "cpu_percent": "0.03%", "io_percent": "0.00%", "db_user_name": "app",
         "time": "2026-12-11T01:55:23.71Z"}]},
    apis.G_SLOW_LIST: {"total": 2, "slow_sql_infos": [
        {"sql_id": "s1", "node_id": "n1", "sql_text": "select 1", "query_plan": "Result", "calls": 10,
         "avg_exec_time": "2500000", "avg_cpu_time": "1000000", "avg_io_time": "500000", "buffer_hit_ratio": "99.5"},
        {"sql_id": "s2", "node_id": "n2", "sql_text": "select 2", "query_plan": "Seq Scan", "calls": 3,
         "avg_exec_time": "9000000", "avg_cpu_time": "100", "avg_io_time": "8000000", "buffer_hit_ratio": "12"}]},
    apis.T_SLOW_LIST: {"total": 1, "slow_sql_infos": [
        {"sql_id": "s1", "node_id": "n1", "sql_text": "select 1", "calls": 10, "avg_exec_time": "2500",
         "avg_cpu_time": "1000", "avg_io_time": "500", "query_plan": "Result"}]},
    apis.G_SLOW_DETAIL: {"slow_sql_details": [
        {"sql_id": "s1", "node_id": "n1", "sql_text": "select 1", "query_plan": "Result",
         "start_time": "2026-12-11T01:00:02+0000", "finish_time": "2026-12-11T01:00:04+0000", "returned_rows": 5,
         "fetched_pages": 100},
        {"sql_id": "s1", "node_id": "n1", "start_time": "2026-12-11T00:59:00+0000"}]},
    apis.T_SLOW_DETAIL: {"slow_sql_details": [
        {"sql_id": "s1", "node_id": "n1", "start_time": ms("2026-12-11 09:00:02"),
         "finish_time": ms("2026-12-11 09:00:04"), "returned_rows": 5}]},
    apis.G_SQL_PATCH: {"patch_name": "p1", "hint": "tablescan(t)", "patch_status": "ENABLE"},
    apis.T_SQL_PATCH: {"patch_name": "p2", "hint": "indexscan(t)", "patch_status": "DISABLE"},
    apis.G_PLAN_BINDINGS: {"total": 1, "sql_plan_bind_state_list": [
        {"plan_id": "pl1", "sql_hash": "abc", "status": "bound", "cost": "123.5", "outline": "Index Scan"}]},
    apis.G_TASKS: {"tasks": [
        {"job_id": "j1", "name": "修改参数模板", "instance_info": {"instance_id": INSTANCE_ID}, "status": "Completed",
         "process": "100", "created_at": "2026-12-10T23:00:00Z", "ended_at": "2026-12-10T23:01:00Z", "fail_reason": ""},
        {"job_id": "j2", "name": "全量备份", "instance_info": {"instance_id": INSTANCE_ID}, "status": "Running",
         "process": "35", "created_at": "2026-12-11T01:25:00Z"},
        {"job_id": "j3", "name": "重启", "instance_info": {"instance_id": "other-in14"}, "status": "Completed",
         "created_at": "2026-12-11T00:00:00Z"}]},
    apis.T_OPERATIONS: {"total_count": 2, "traces": [
        {"occur_time": "2026-12-11T00:12:40Z", "resource_type": "instance", "resource_id": INSTANCE_ID,
         "resource_name": "core-db", "user_name": "ops_admin", "trace_name": "修改自动备份策略",
         "trace_rating": "success", "message": ""},
        {"occur_time": "2026-12-11T00:20:00Z", "resource_type": "instance", "resource_id": "other-in14",
         "resource_name": "other", "user_name": "x", "trace_name": "重启实例", "trace_rating": "success"}]},
    apis.G_PARAM_HISTORY: {"histories": [
        {"parameter_name": "work_mem", "old_value": "64MB", "new_value": "4MB", "update_result": "SUCCESS",
         "updated_at": "2026-12-10T23:00:00Z"},
        {"parameter_name": "shared_buffers", "old_value": "8GB", "new_value": "16GB", "update_result": "SUCCESS",
         "updated_at": "2026-11-01T00:00:00Z"}]},
    apis.G_CONFIG_TEMPLATES: {"configurations": [
        {"id": "cfg-default", "name": "Default-GaussDB-V5", "user_defined": False},
        {"id": "cfg-1", "name": "core-db-params", "user_defined": True},
        {"id": "cfg-other", "name": "other-params", "user_defined": True}]},
    apis.G_CONFIG_APPLIED: {"histories": []},
    apis.G_PARAM_DIFF: {"differences": [{"name": "work_mem", "instance_value": "4MB", "platform_value": "64MB"}]},
    apis.G_BACKUPS: {"total_count": 2, "backups": [
        {"id": "b1", "instance_id": INSTANCE_ID, "begin_time": "2026-12-09T17:30:00Z", "end_time": "2026-12-09T17:58:00Z",
         "status": "FAILED", "size": 0, "type": "auto", "detail_message": "归档日志不连续", "backup_method": "Physical"},
        {"id": "b2", "instance_id": INSTANCE_ID, "begin_time": "2026-12-10T17:30:00Z", "end_time": "2026-12-10T17:57:30Z",
         "status": "FAILED", "size": 0.0, "type": "auto", "detail_message": "归档日志不连续",
         "backup_method": "Physical"}]},
    apis.T_BACKUPS: {"total_count": 1, "backups": [
        {"id": "tb1", "instance_id": INSTANCE_ID, "begin_time": "2026-12-10T17:30:00Z", "status": "COMPLETED",
         "size": 2048.5, "type": "full"}]},
    apis.G_BACKUP_POLICY: {"backup_policy": {"keep_days": 7, "start_time": "09:30-10:30", "period": "1,2,3,4,5,6,7",
                                             "differential_period": "30", "rate_limit": "75", "status": "ON",
                                             "enable_standby_backup": "false", "backup_parallel_degree": "8"}},
    apis.T_BACKUP_POLICY: {"backup_policy": {"keep_days": "7", "start_time": "01:30-02:30", "period": "1,2,3,4,5,6,7",
                                             "differential_priod": "30", "rate_limit": 0}},
    apis.G_RESTORE: _restore,
    apis.T_RESTORE: _restore,
    apis.G_INSPECTIONS: {"records": [
        {"record_id": "r1", "task_name": "日常巡检", "instance_id": INSTANCE_ID, "start_time": ms("2026-12-11 06:00:00"),
         "status": "finished", "abnormal_count": 1, "failed_count": 0},
        {"record_id": "r0", "task_name": "日常巡检", "instance_id": INSTANCE_ID, "start_time": ms("2026-12-10 06:00:00"),
         "status": "finished", "abnormal_count": 0, "failed_count": 0}]},
    apis.T_INSPECTIONS: {"records": [
        {"record_id": "tr1", "task_name": "日常巡检", "instance_id": INSTANCE_ID,
         "start_time": ms("2026-12-11 06:00:00") // 1000, "status": "finished", "abnormal_count": 2,
         "failed_count": 1}]},
    apis.G_INSPECTION_ITEMS: {"inspection_results": [
        {"name": "连接数", "inspection_category": "性能", "status": "normal", "inspection_result": "正常"},
        {"name": "审计日志备份至OBS", "inspection_category": "备份", "status": "abnormal", "inspection_result": "未配置",
         "possible_causes": "未开启", "suggestions": "开启审计日志备份",
         "indicators": [{"name": "backup_enabled", "value": "false"}]}]},
    apis.T_INSPECTION_ITEMS: {"inspection_results": [
        {"name": "审计日志备份至OBS", "inspection_category": "备份", "status": "abnormal",
         "inspecticon_result": "未配置"}]},
}
