"""自治事务会话与它们的调用方(v1.7.3)。

**为什么要有。** 存储过程或函数里声明了 PRAGMA AUTONOMOUS_TRANSACTION 时,每次调用由数据库在本机另开一个会话
执行过程体(应用名 autonomoustransaction,客户端地址是本机回环),调用方(父会话)在调用里干等它返回。
这时会话视图里有两拨容易读错的会话:
  · 自治事务会话本身:应用名不是业务应用,锁链上的根与等待方常全是它们,模型会把它们当成「某个会话长时间持锁」;
  · 父会话:正在执行过程调用、没有等待事件,看上去「在 CPU 上」,其实在等自治事务返回,一直占着应用的连接。
所以从首诊已有的会话采样(emergency.snapshot_capture,不加白名单脚本)把两拨分开数:自治事务会话按客户端地址、
等待状态归并;同一账号、此刻活跃、没有等待事件、正在执行过程调用的会话按应用和语句归并,作「候选调用方」。
候选调用方只是读数上的对应(同账号、同一时刻、在调用里),不是确证;哪一路是排队开始的触发方要对时间与调用量。
"""
from __future__ import annotations

import re
from collections import Counter, defaultdict
from typing import Any, Callable, Dict, List, Mapping, Optional, Sequence, Tuple

SOURCE = "triage.autonomous"
METRIC = "autonomous_sessions"
APP = "autonomoustransaction"        # GaussDB 自治事务后台会话的应用名(产品固定值)
LOOPBACK = frozenset(("127.0.0.1", "::1", "localhost", "local"))
MIN_SESSIONS = 10                    # 自治事务会话至少这么多个才记一条(偶发的一两个是常态)
TOP_CALLERS = 5
ACTIVE_KEY, CALLERS_KEY = "active", "callers"   # breakdown 的两项
QUERY_CHARS = 80

_CALL = re.compile(r"^\s*(?:call|exec(?:ute)?)\s+([a-z_][\w$]*(?:\.[a-z_][\w$]*){0,2})\s*\(?|"
                   r"^\s*select\s+(?:\*\s+from\s+)?([a-z_][\w$]*(?:\.[a-z_][\w$]*){1,2})\s*\(", re.I)

NOTE = ("自治事务会话（应用名 autonomoustransaction）是过程或函数声明了 PRAGMA AUTONOMOUS_TRANSACTION 后，"
        "每次调用由数据库在本机另开的会话；调用方在调用里等它返回，会话视图里显示为活跃、没有等待事件，"
        "看起来像在 CPU 上，其实一直占着应用的连接。")
NEXT_STEP = ("用 gaussdb-procinfo 取被调用过程的定义（procinfo.py <schema.过程名>），核对过程体里有没有 "
             "PRAGMA AUTONOMOUS_TRANSACTION、在哪张表上加行锁；再对照各调用方开始调用的时间和调用量，找出排队开始的触发方。")


def _foreground(rows: Sequence[Mapping[str, Any]]) -> List[Mapping[str, Any]]:
    return [r for r in rows if isinstance(r, Mapping) and str(r.get("client_connection")) == "1"]


def is_autonomous(row: Mapping[str, Any]) -> bool:
    return str(row.get("app_name") or "").strip().lower() == APP


def _no_wait(row: Mapping[str, Any]) -> bool:
    status = str(row.get("wait_status") or "").strip().lower()
    event = str(row.get("wait_event") or "").strip().lower()
    blocked = str(row.get("block_sessionid") or "0").strip() not in ("", "0")
    return status in ("", "none") and event in ("", "none") and not blocked


def called_object(query: Any) -> str:
    """过程调用语句里被调用的过程名(CALL / EXEC / SELECT schema.func(…));不是过程调用时为空串。"""
    m = _CALL.match(str(query or ""))
    return (m.group(1) or m.group(2) or "").lower() if m else ""


def _status(row: Mapping[str, Any]) -> str:
    status = str(row.get("wait_status") or "").strip()
    return "没有等待事件" if status.lower() in ("", "none") else status


def _brief(query: Any) -> str:
    text = " ".join(str(query or "").split())
    return text[:QUERY_CHARS] + "…" if len(text) > QUERY_CHARS else text


def sessions(rows: Sequence[Mapping[str, Any]]) -> List[Mapping[str, Any]]:
    return [r for r in _foreground(rows or ()) if is_autonomous(r)]


def callers(rows: Sequence[Mapping[str, Any]]) -> List[Mapping[str, Any]]:
    """候选调用方:与自治事务会话同账号、活跃、没有等待事件、正在执行过程调用的前台会话。
    自治事务会话不够一拨(MIN_SESSIONS)时为空 —— 没有读数支撑时不把「在 CPU 上」改读成在等自治事务。"""
    auto = sessions(rows)
    if len(auto) < MIN_SESSIONS:
        return []
    users = {str(r.get("usename") or "").strip() for r in auto} - {""}
    return [r for r in _foreground(rows) if not is_autonomous(r) and str(r.get("state") or "") == "active"
            and _no_wait(r) and called_object(r.get("query_sample"))
            and (not users or str(r.get("usename") or "").strip() in users)]


def caller_filter(series: Sequence[Sequence[Mapping[str, Any]]]) -> Optional[Callable[[Mapping[str, Any]], bool]]:
    """按 CPU 归属数会话时要排除的候选调用方(它们在等自治事务,不在吃 CPU);首轮采样里没有这一拨时为 None。"""
    first = series[0] if series else ()
    picked = callers(first)
    if not picked:
        return None
    users = {str(r.get("usename") or "").strip() for r in sessions(first)} - {""}
    objs = {called_object(r.get("query_sample")) for r in picked}
    return lambda row: (not is_autonomous(row) and _no_wait(row) and called_object(row.get("query_sample")) in objs
                        and (not users or str(row.get("usename") or "").strip() in users))


def _auto_text(auto: Sequence[Mapping[str, Any]]) -> str:
    addrs = Counter(str(r.get("client_ip") or "").strip() or "未取到" for r in auto)
    loop = sum(n for ip, n in addrs.items() if ip.lower() in LOOPBACK)
    addr = ("全部来自本机回环地址（%s）" % "、".join(sorted(ip for ip in addrs if ip.lower() in LOOPBACK))
            if loop == len(auto) else "来自 %d 个客户端地址（其中本机回环 %d 个）" % (len(addrs), loop))
    states = Counter(_status(r) for r in auto if str(r.get("state") or "") == "active").most_common(4)
    users = sorted({str(r.get("usename") or "").strip() for r in auto} - {""})
    return "自治事务会话（应用名 %s）%d 个，%s，账号 %s；活跃的按等待状态：%s" % (
        APP, len(auto), addr, "、".join(users) or "未取到", "、".join("%s %d 个" % kv for kv in states) or "无")


def _callers_text(picked: Sequence[Mapping[str, Any]]) -> Tuple[str, Tuple[str, ...], Tuple[str, ...]]:
    groups: Dict[Tuple[str, str], List[Mapping[str, Any]]] = defaultdict(list)
    for r in picked:
        groups[(str(r.get("app_name") or "").strip() or "未标应用", called_object(r.get("query_sample")))].append(r)
    ranked = sorted(groups.items(), key=lambda kv: (-len(kv[1]), kv[0]))
    parts = []
    for (app, _), rows in ranked[:TOP_CALLERS]:
        sids = Counter(str(r.get("unique_sql_id") or "").strip() for r in rows if str(r.get("unique_sql_id") or "0") != "0")
        sid = sids.most_common(1)[0][0] if sids else ""
        parts.append("%s %d 个（%s%s）" % (app, len(rows), _brief(rows[0].get("query_sample")),
                                          "，语句号 %s" % sid if sid else ""))
    rest = sum(len(rows) for _, rows in ranked[TOP_CALLERS:])
    text = "；".join(parts) + ("；其余 %d 个" % rest if rest else "")
    apps = tuple(dict.fromkeys(app for (app, _), _ in ranked[:TOP_CALLERS]))
    objs = tuple(dict.fromkeys(obj for (_, obj), _ in ranked[:TOP_CALLERS] if obj))
    return text, apps, objs


def evidence(rows: Optional[Sequence[Mapping[str, Any]]]) -> Tuple[Dict[str, Any], ...]:
    """自治事务会话够一拨时给一条证据(objects:应用名 autonomoustransaction、候选调用方的应用、被调用的过程)。"""
    auto = sessions(rows or ())
    if len(auto) < MIN_SESSIONS:
        return ()
    picked = callers(rows or ())
    summary = "同次会话采样中" + _auto_text(auto) + "。"
    apps: Tuple[str, ...] = ()
    objs: Tuple[str, ...] = ()
    if picked:
        text, apps, objs = _callers_text(picked)
        summary += ("同账号、活跃、没有等待事件、正在执行过程调用的会话 %d 个（候选调用方，可能是在调用里等自治事务返回的"
                    "父会话，按应用：%s）。" % (len(picked), text))
    summary += NOTE
    active = sum(str(r.get("state") or "") == "active" for r in auto)
    # 构成:活跃的自治事务会话、候选调用方(都是 active 连接),只供首诊的量级核对(conn_mix.coverage)
    return ({"source": SOURCE, "category": "connection", "metric": METRIC, "value": len(auto),
             "summary": summary, "objects": (APP, *apps, *objs),
             "breakdown": ((ACTIVE_KEY, active), (CALLERS_KEY, len(picked)))},)


def present(items: Sequence[Any]) -> List[Any]:
    """台账里的自治事务证据(挂作锁候选的上下文)。"""
    return [it for it in items if getattr(it, "source", "") == SOURCE]


def called_objects(item: Any) -> Tuple[str, ...]:
    """证据对象里被调用的过程名(带模式的名字),给下一步取过程定义用。"""
    return tuple(o for o in (getattr(item, "objects", ()) or ())[1:] if "." in str(o))
