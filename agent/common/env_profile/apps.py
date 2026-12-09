"""接入应用连接画像:env.app_connections 的解析与登录摘要里的那一行(纯函数,无 IO / 无数据库调用)。

v1.6.1 起 env.app_connections 每组多三列(原有列不变):
  oldest_conn_sec  最早建立的那条连接已连了多久(秒)
  newest_conn_sec  最晚建立的那条连接已连了多久(秒)
  max_idle_sec     state = 'idle' 的会话自进入空闲以来最长多久(秒;非 idle 组是 0)
用途:应用经负载均衡转换后客户端地址都一样、又没开会话超时时,靠这三列分出长连接 / 连接池(连接建立得早、
长时间空闲)与连接风暴(连接都是刚建立的)。

**旧白名单降级。** 中间件没导本版增量时取回的行没有这三列:解析成 None(不是 0 —— 0 秒会被读成「刚建立」),
摘要照常给连接数,并写明「中间件上这条脚本还是旧正文,看不到连接建立时间与空闲时长」。旧缓存档案也没有这三列,同样处理。
"""
from __future__ import annotations

import datetime
from typing import Any, Dict, Iterable, List, Mapping, Optional, Sequence, Tuple

SCRIPT = "env.app_connections"
TIME_COLS = ("oldest_conn_sec", "newest_conn_sec", "max_idle_sec")
TOP_SOURCES = 3
IDLE_STATE = "idle"
LOCAL_IP = "local"

# 内核后台线程的 application_name(openGauss 源码里 pgstat_report_appname(...) 与 application_name = pstrdup(...)
# 的取值)。它们在 pg_stat_activity 里客户端地址为空(本脚本折成 'local'),一个线程一条,不是接入应用;摘要里不列。
# 名单之外的后台线程照常列出(每个只有 1 条,排在连接多的应用后面),不会误删真正的应用。
KERNEL_APPS = frozenset({
    "ApplyLauncher", "ApplyWorker", "ASP", "Asp", "AutoVacLauncher", "AutoVacWorker", "Background writer",
    "BarrierArch", "BarrierCreator", "Bgworker", "Catchup", "CBM Writer", "CfsShrinker", "CheckPointer",
    "clean statement thread", "Clean Statement thread", "ComputePoolMonitor", "Data Receiver",
    "Data Receive Writer", "DataSender to Build", "DataSender to Secondary", "DataSender to Standby", "Heartbeat",
    "InvalidBufferBgWriter", "JobScheduler", "JobWorker", "LogicalDecodeWorker", "LogicalReadWorker",
    "LWLock Monitor", "PageRedo", "PageRepair", "PageWriter", "PercentileJob", "PoolCleaner", "RbCleaner",
    "RbWorker", "stack perf", "stack_perf_main", "Startup", "statement flush thread", "Statement flush thread",
    "ThreadPoolListener", "ThreadPoolScheduler", "ThreadPoolWorker", "TwoPhase Cleaner", "TxnSnapCapturer",
    "TxnSnapWorker", "undo recycler", "UndoWorker", "Wal Receiver", "Wal Receive Writer", "Wal Writer",
    "Wal Writer Auxiliary", "WDRSnapshot", "WDRXdb", "WLMArbiter", "workload", "WorkloadMonitor", "xlog copy",
})

OLD_BODY_NOTE = ("中间件上 %s 还是旧正文，没有返回连接建立时间与空闲时长；导入本版白名单增量后可见" % SCRIPT)
OLD_CACHE_NOTE = "这份缓存档案建于本版之前，没有连接建立时间与空闲时长；login.py --refresh-env 重新建档后可见"
TIME_OK, TIME_OLD_BODY, TIME_OLD_CACHE = "ok", "old_body", "old_cache"


def _to_int(val: Any) -> int:
    try:
        return int(float(str(val).strip()))
    except (TypeError, ValueError):
        return 0


def _opt_int(row: Mapping[str, Any], key: str) -> Optional[int]:
    """列不在(旧正文)或取回空值 → None;其余按整数秒。"""
    if key not in row:
        return None
    raw = row.get(key)
    if raw is None or str(raw).strip() == "":
        return None
    try:
        return int(float(str(raw).strip()))
    except ValueError:
        return None


def parse_app_rows(rows: Iterable[Mapping[str, Any]]) -> Tuple[Dict[str, Any], ...]:
    """env.app_connections 的原始行 → 档案里的 apps(每组一个新字典,不改入参)。"""
    out: List[Dict[str, Any]] = []
    for r in rows or ():
        if not isinstance(r, Mapping):
            continue
        entry: Dict[str, Any] = {
            "datname": str(r.get("datname") or ""), "usename": str(r.get("usename") or ""),
            "app_name": str(r.get("app_name") or ""), "client_ip": str(r.get("client_ip") or ""),
            "state": str(r.get("state") or ""), "conn_cnt": _to_int(r.get("conn_cnt")),
            "max_xact_sec": _opt_int(r, "max_xact_sec"),
        }
        entry.update({col: _opt_int(r, col) for col in TIME_COLS})
        out.append(entry)
    return tuple(out)


def has_time_columns(apps: Sequence[Mapping[str, Any]]) -> bool:
    """取回的行里有没有本版新加的三列(旧白名单 / 旧缓存档案没有)。"""
    return any(a.get(col) is not None for a in apps for col in TIME_COLS)


def time_columns_state(apps: Sequence[Mapping[str, Any]]) -> str:
    """三列的来历:取到了 / 中间件旧正文没返回(本版解析过、值为 None)/ 旧缓存档案(连键都没有)。"""
    if has_time_columns(apps):
        return TIME_OK
    if any(col in a for a in apps for col in TIME_COLS):
        return TIME_OLD_BODY
    return TIME_OLD_CACHE


def is_kernel_thread(app: Mapping[str, Any]) -> bool:
    return str(app.get("client_ip") or "") == LOCAL_IP and str(app.get("app_name") or "") in KERNEL_APPS


def _merge_min(cur: Optional[int], val: Optional[int]) -> Optional[int]:
    return val if cur is None else (cur if val is None else min(cur, val))


def _merge_max(cur: Optional[int], val: Optional[int]) -> Optional[int]:
    return val if cur is None else (cur if val is None else max(cur, val))


def _fold(acc: Dict[str, Any], a: Mapping[str, Any]) -> Dict[str, Any]:
    """把一组(按库、账号、状态细分的)并进同一应用 + 地址的汇总,返回新字典。"""
    is_idle = str(a.get("state") or "") == IDLE_STATE
    cnt = _to_int(a.get("conn_cnt"))
    return {
        **acc,
        "conn_cnt": acc["conn_cnt"] + cnt,
        "idle_cnt": acc["idle_cnt"] + (cnt if is_idle else 0),
        "oldest_conn_sec": _merge_max(acc["oldest_conn_sec"], a.get("oldest_conn_sec")),
        "newest_conn_sec": _merge_min(acc["newest_conn_sec"], a.get("newest_conn_sec")),
        "max_idle_sec": _merge_max(acc["max_idle_sec"], a.get("max_idle_sec") if is_idle else None),
    }


def by_source(apps: Sequence[Mapping[str, Any]]) -> Tuple[Dict[str, Any], ...]:
    """按「应用名 + 客户端地址」汇总(跳过内核后台线程),连接数多的在前。"""
    groups: Dict[Tuple[str, str], Dict[str, Any]] = {}
    for a in apps:
        if is_kernel_thread(a):
            continue
        key = (str(a.get("app_name") or ""), str(a.get("client_ip") or ""))
        base = groups.get(key) or {"app_name": key[0], "client_ip": key[1], "conn_cnt": 0, "idle_cnt": 0,
                                   "oldest_conn_sec": None, "newest_conn_sec": None, "max_idle_sec": None}
        groups = {**groups, key: _fold(base, a)}
    return tuple(sorted(groups.values(), key=lambda g: (-g["conn_cnt"], g["app_name"], g["client_ip"])))


def human_secs(sec: Optional[int]) -> str:
    """秒 → 「40 秒」「12 分钟」「5.1 小时」「3.2 天」。"""
    if sec is None:
        return "未知"
    s = max(0, int(sec))
    if s < 60:
        return "%d 秒" % s
    if s < 3600:
        return "%d 分钟" % (s // 60)
    if s < 86400:
        return "%.1f 小时" % (s / 3600.0)
    return "%.1f 天" % (s / 86400.0)


def source_text(g: Mapping[str, Any]) -> str:
    """一个应用 + 地址的连接画像:多少条、空闲几条、最早 / 最晚什么时候建立、空闲最久多久。"""
    app = g.get("app_name") or "（未设置应用名）"
    head = "%s@%s 共 %d 条" % (app, g.get("client_ip") or "未知地址", _to_int(g.get("conn_cnt")))
    if _to_int(g.get("idle_cnt")):
        head += "（空闲 %d）" % _to_int(g.get("idle_cnt"))
    parts: List[str] = []
    if g.get("oldest_conn_sec") is not None:
        parts.append("最早一条已连 %s" % human_secs(g.get("oldest_conn_sec")))
    if g.get("newest_conn_sec") is not None:
        parts.append("最晚一条 %s前建立" % human_secs(g.get("newest_conn_sec")))
    if g.get("max_idle_sec") is not None:
        parts.append("空闲最久 %s" % human_secs(g.get("max_idle_sec")))
    return head + ("，" + "、".join(parts) if parts else "")


def _snapshot_label(built_at: str, from_cache: bool, live: bool = False, refresh_failed: bool = False) -> str:
    """这一行的连接分布是哪个时刻的。复用缓存时会重采(collector._refresh_app_connections):重采成功是登录时采样;
    重采失败、或读的是落盘档案(--status)时是建档时的快照,标「不是此刻」。"""
    if live and not refresh_failed:
        return "登录时采样"
    if not from_cache and not refresh_failed:
        return "登录时采样"
    try:
        stamp = datetime.datetime.fromisoformat(str(built_at or "")).strftime("%m-%d %H:%M")
    except ValueError:
        stamp = ""
    label = "建档时%s的快照，不是此刻" % (" %s " % stamp if stamp else "")
    return ("这次重采失败，以下是" + label) if refresh_failed else label


def summary_line(apps: Sequence[Mapping[str, Any]], *, built_at: str = "", from_cache: bool = False,
                 live: bool = False, refresh_failed: bool = False, top: int = TOP_SOURCES) -> str:
    """登录摘要里的「接入应用连接」一行;没有可列的应用返回空串。"""
    sources = by_source(apps)
    if not sources:
        return ""
    shown = "；".join(source_text(g) for g in sources[:top])
    more = "；另有 %d 组未列出" % (len(sources) - top) if len(sources) > top else ""
    state = time_columns_state(apps)
    old = {TIME_OLD_BODY: "（%s）" % OLD_BODY_NOTE, TIME_OLD_CACHE: "（%s）" % OLD_CACHE_NOTE}.get(state, "")
    label = _snapshot_label(built_at, from_cache, live, refresh_failed)
    return "- **接入应用连接**（%s）：%s%s%s" % (label, shown, more, old)


__all__ = ["SCRIPT", "TIME_COLS", "KERNEL_APPS", "OLD_BODY_NOTE", "OLD_CACHE_NOTE", "TIME_OK", "TIME_OLD_BODY",
           "TIME_OLD_CACHE", "parse_app_rows", "has_time_columns", "time_columns_state", "is_kernel_thread",
           "by_source", "human_secs", "source_text", "summary_line"]
