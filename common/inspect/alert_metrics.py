"""告警指标到库内口径、平台监控指标与首诊采集主题的对照表(v1.7.0 巡检)。

告警核实(alertcheck.py)与现象画像(profile.py)共用这一张表:
  · 告警怎么认:先按告警里的指标代码精确对(监控平台的指标名、TPOPS 监控指标项名),对不上再按告警名称的说法认。
    名称的说法按 TPOPS 告警与监控指标的常见叫法写,「主机 CPU」排在「CPU」前面 —— 先认更具体的那条;
  · 平台侧看哪条曲线:TPOPS 监控指标项名(《TPOPS API 参考》附录 A.4「监控指标项」,24.7.30.10 版);
  · 库内看哪个口径:db_probe 指向 alert_probe.py 里的一种取数(白名单 SQL),None = 库内没有这一口径;
  · 口径不一致怎么判:mismatch_probe 是「同一现象在库内的那一半」(例如主机 CPU 对库内 CPU),
    只有登记了它的指标才判 metric_mismatch;
  · 首诊开哪几路采集:topics 取 common/triage/switches.py 的主题常量。

direction:high = 超过阈值算异常(CPU、会话数……);low = 低于阈值算异常(TPS 骤降)。
累计量(TPS、死锁次数)在库内一律取两次相减的增量,不拿自统计重置以来的累计值比阈值。
"""
from __future__ import annotations

import re
from dataclasses import dataclass
from typing import FrozenSet, Mapping, Optional, Pattern, Tuple

from ..triage import switches as tsw

HIGH = "high"
LOW = "low"

# 库内取数口径(alert_probe.py 按这些键取数)
PROBE_HOST_CPU = "host_cpu"          # env.os_runtime 两次相减:操作系统口径的 CPU 使用率
PROBE_DB_CPU = "db_cpu"              # health.live_counters 两次相减:数据库 CPU 时间占全部核的比例
PROBE_MEMORY = "memory"              # memanalyze.instance:进程已用内存 ÷ 进程内存上限
PROBE_ACTIVE = "active_sessions"     # health.conn_states:state = active 的会话数
PROBE_CONN = "connections"           # health.overview:客户端会话数与 max_connections
PROBE_TPS = "tps"                    # health.live_counters 两次相减:每秒提交 + 回滚事务数
PROBE_REPL = "repl_lag"              # health.replication:各备库回放落后字节数(取最大)
PROBE_LOCK = "lock_wait"             # lockwait.chain:此刻在等锁的会话数
PROBE_SLOW = "slow_sql"              # diag.stmt_hist_series:每分钟慢语句条数(最近一段)
PROBE_DEADLOCK = "deadlocks"         # health.live_counters 两次相减:死锁次数增量


@dataclass(frozen=True)
class AlertMetric:
    key: str
    label: str
    pattern: Pattern[str]
    codes: Tuple[str, ...]
    platform_metrics: Tuple[str, ...]
    unit: str
    direction: str = HIGH
    db_probe: Optional[str] = None
    mismatch_probe: Optional[str] = None
    topics: FrozenSet[str] = frozenset()


def _re(text: str) -> Pattern[str]:
    return re.compile(text, re.I)


# 顺序即匹配优先级:更具体的说法在前
METRICS: Tuple[AlertMetric, ...] = (
    AlertMetric("host_cpu", "主机 CPU 使用率", _re(r"(?:主机|服务器|节点|os|host).{0,6}cpu"),
                ("host_cpu_usage", "sys001_cpu_usage", "host_cpu_util", "os_cpu_usage"), ("sys001_cpu_usage",),
                "%", db_probe=PROBE_HOST_CPU, mismatch_probe=PROBE_DB_CPU,
                topics=frozenset({tsw.TOPIC_CPU, tsw.TOPIC_IO})),
    AlertMetric("db_cpu", "CPU 使用率", _re(r"cpu|处理器"),
                ("cpu_usage", "cpu_util", "db_cpu_usage", "instance_cpu_usage"), ("sys001_cpu_usage",),
                "%", db_probe=PROBE_HOST_CPU, mismatch_probe=PROBE_DB_CPU,
                topics=frozenset({tsw.TOPIC_CPU, tsw.TOPIC_STATS})),
    AlertMetric("memory", "内存使用率", _re(r"内存|memory|\bmem\b"),
                ("mem_usage", "memory_usage", "sys010_mem_usage", "rds111_process_used_memory_usage",
                 "rds114_dynamic_used_memory_usage"),
                ("rds111_process_used_memory_usage", "sys010_mem_usage", "rds114_dynamic_used_memory_usage"),
                "%", db_probe=PROBE_MEMORY, topics=frozenset({tsw.TOPIC_MEMORY, tsw.TOPIC_CPU})),
    AlertMetric("disk", "磁盘使用率", _re(r"磁盘.{0,4}(?:使用率|空间|容量|满)|存储.{0,4}(?:使用率|空间)|disk.{0,4}usage"),
                ("disk_usage", "sys065_disk_usage", "volume_usage", "storage_usage"), ("sys065_disk_usage",),
                "%", topics=frozenset({tsw.TOPIC_REPLICATION})),
    AlertMetric("io", "磁盘 IO", _re(r"iops|(?<![a-z])i/?o(?![a-z])|读写|io\s*等待|iowait"),
                ("iops", "sys069_iops", "cpu_wait_usage", "io_util"), ("sys069_iops", "cpu_wait_usage"),
                "次/秒", mismatch_probe=PROBE_DB_CPU, topics=frozenset({tsw.TOPIC_IO, tsw.TOPIC_STATS})),
    AlertMetric("active_sessions", "活跃会话数", _re(r"活跃会话|active.{0,3}session|会话.{0,4}(?:堆积|过高|过多|暴涨)"),
                ("active_sessions", "active_session", "rds117_gaussv5_active_session"),
                ("rds117_gaussv5_active_session",), "个", db_probe=PROBE_ACTIVE,
                topics=frozenset({tsw.TOPIC_LOCK, tsw.TOPIC_CONN, tsw.TOPIC_IO, tsw.TOPIC_CPU})),
    AlertMetric("lock_wait", "等锁会话数", _re(r"锁等待|等锁|阻塞|lock.{0,3}wait|blocked"),
                ("lock_wait_sessions", "locks_session", "rds195_gaussv5_locks_session"),
                ("rds195_gaussv5_locks_session",), "个", db_probe=PROBE_LOCK,
                topics=frozenset({tsw.TOPIC_LOCK})),
    AlertMetric("deadlocks", "死锁次数", _re(r"死锁|deadlock"), ("deadlocks", "rds091_gaussv5_deadlocks"),
                ("rds091_gaussv5_deadlocks",), "次", db_probe=PROBE_DEADLOCK, topics=frozenset({tsw.TOPIC_LOCK})),
    AlertMetric("connections", "连接数", _re(r"连接数|连接使用率|在线会话|connection|conn_usage"),
                ("connections", "conn_usage", "connection_usage", "online_session", "rds143_gaussv5_online_session",
                 "rds144_online_ratio"),
                ("rds143_gaussv5_online_session", "rds144_online_ratio"), "个", db_probe=PROBE_CONN,
                topics=frozenset({tsw.TOPIC_CONN})),
    AlertMetric("tps", "TPS", _re(r"\btps\b|事务数|事务吞吐"),
                ("tps", "rds400_gaussv5_total_counter", "rds092_gaussv5_commit_counter"),
                ("rds400_gaussv5_total_counter",), "个/秒", direction=LOW, db_probe=PROBE_TPS,
                topics=frozenset({tsw.TOPIC_LOCK, tsw.TOPIC_REPLICATION, tsw.TOPIC_IO})),
    AlertMetric("qps", "QPS", _re(r"\bqps\b|sql\s*执行数|每秒.{0,4}(?:语句|sql)"),
                ("qps", "rds402_gaussv5_ddl_dml_dcl_count"), ("rds402_gaussv5_ddl_dml_dcl_count",),
                "条/秒", db_probe=PROBE_TPS, topics=frozenset({tsw.TOPIC_LOCK, tsw.TOPIC_CPU, tsw.TOPIC_IO})),
    AlertMetric("repl_lag", "主备复制延迟", _re(r"复制延迟|主备延迟|同步延迟|备机.{0,4}(?:延迟|落后)|replication.{0,3}lag|standby.{0,3}delay|\brto\b"),
                ("repl_lag", "replication_lag", "standby_delay", "rds083_gaussv5_standby_delay", "rds080_gaussv5_current_rto"),
                ("rds083_gaussv5_standby_delay", "rds080_gaussv5_current_rto"), "字节", db_probe=PROBE_REPL,
                topics=frozenset({tsw.TOPIC_REPLICATION})),
    AlertMetric("slow_sql", "慢 SQL 数", _re(r"慢\s*sql|慢查询|慢语句|slow.{0,3}(?:sql|query)|响应时间|p9[05]|p80"),
                ("slow_sql", "slow_sql_count", "rds104_gaussv5_p95", "rds096_gaussv5_resp_avg"),
                ("rds104_gaussv5_P95", "rds096_gaussv5_resp_avg"), "条", db_probe=PROBE_SLOW,
                topics=frozenset({tsw.TOPIC_STATS, tsw.TOPIC_SLOW, tsw.TOPIC_IO})),
)

BY_KEY: Mapping[str, AlertMetric] = {m.key: m for m in METRICS}


_LOW_WORDS = re.compile(r"低于|过低|骤降|下降|跌|below|drop", re.I)
_HIGH_WORDS = re.compile(r"高于|过高|超过|暴涨|飙升|above|exceed", re.I)


def direction_of(alert: Mapping, metric: AlertMetric) -> str:
    """这条告警是「过高」还是「过低」:告警名里说了就按说的(TPS 也可能告「过高」),没说按表里的默认。"""
    text = _alert_text(alert)
    if _LOW_WORDS.search(text):
        return LOW
    if _HIGH_WORDS.search(text):
        return HIGH
    return metric.direction


def _alert_text(alert: Mapping) -> str:
    return " ".join(str(alert.get(k) or "") for k in ("name", "metric", "title", "summary"))


def match(alert: Optional[Mapping]) -> Optional[AlertMetric]:
    """告警对应表里哪一条;认不出返回 None(调用方写明「这条告警的指标认不出,没法对照库内口径」)。"""
    if not alert:
        return None
    code = str(alert.get("metric") or "").strip().lower()
    if code:
        hit = next((m for m in METRICS if code in (c.lower() for c in m.codes)), None)
        if hit is not None:
            return hit
    text = _alert_text(alert)
    return next((m for m in METRICS if m.pattern.search(text)), None)
