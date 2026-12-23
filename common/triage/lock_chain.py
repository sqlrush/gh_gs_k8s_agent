"""由实测阻塞边关联会话快照、锁明细与各自的计时来源。"""
from __future__ import annotations

import math
import re
from collections import defaultdict
from dataclasses import dataclass
from typing import Any, Dict, Tuple

from ..lockmodes import LOCK_MODES, conflicts
from .dispatch import _extract_sql_objects


@dataclass(frozen=True)
class LockChainSummary:
    """阻塞链上溯与死锁环检测摘要。"""
    edge_count: int = 0
    root_sessions: Tuple[Dict[str, Any], ...] = ()
    total_waiters: int = 0
    has_cycle: bool = False
    long_xact_count: int = 0

    def to_dict(self) -> Dict[str, Any]:
        return {
            "edge_count": self.edge_count,
            "root_sessions": list(self.root_sessions),
            "total_waiters": self.total_waiters,
            "has_cycle": self.has_cycle,
            "long_xact_count": self.long_xact_count,
        }


def _identifier(raw):
    value = str(raw or "").strip()
    return value if value.isascii() and value.isdecimal() and int(value) > 0 else ""


def _age(raw):
    try:
        value = float(raw)
    except (TypeError, ValueError):
        return None
    return round(value, 1) if math.isfinite(value) and value >= 0 else None


def _sql(raw):
    text = str(raw or "").strip()
    return "" if text.startswith("<") else text[:300]


def _first(rows, key):
    return next((r[key] for r in rows if r.get(key) not in ("", None)), "")


def _chain_edges(rows):
    holders = defaultdict(set)
    for row in rows:
        waiter, holder = _identifier(row.get("sessionid")), _identifier(row.get("block_sessionid"))
        if waiter and holder and waiter != holder:
            holders[waiter].add(holder)
    return {w: next(iter(h)) for w, h in holders.items() if len(h) == 1}


def _root_edges(edges):
    roots = defaultdict(dict)
    cycle = False
    for waiter in edges:
        current, seen = waiter, set()
        while current in edges and current not in seen:
            seen.add(current)
            current = edges[current]
        if current in seen:
            cycle = True
        else:
            roots[current][waiter] = edges[waiter]
    return roots, cycle


def _pair_fields(rows, pid_sessions):
    result = []
    for row in rows:
        hm, wm = row.get("holder_mode"), row.get("waiter_mode")
        waiter = _identifier(row.get("waiter_sessionid"))
        if not waiter or hm not in LOCK_MODES or wm not in LOCK_MODES or not conflicts(hm, wm):
            continue
        pair = {key: str(row.get(key) or "").strip() for key in (
            "holder_mode", "waiter_mode", "waiter_app", "locktype", "lock_object", "locktag")}
        pid = _identifier(row.get("waiter_pid"))
        pair.update(holder_sessionid=_identifier(row.get("holder_sessionid")), holder_pid=_identifier(row.get("holder_pid")),
                    waiter_sessionid=waiter, waiter_pid=pid if pid_sessions.get(pid) == {waiter} else "")
        if pair not in result:
            result.append(pair)
    return tuple(result)


def _edge_samples(links, pairs, snapshots, pid_sessions, root_id, root_pid):
    samples, direct_pairs = [], []
    for waiter, holder in sorted(links.items()):
        same_edge = [r for r in pairs if _identifier(r.get("holder_sessionid")) == holder
                     and _identifier(r.get("waiter_sessionid") or r.get("waiter_pid")) == waiter
                     and (holder != root_id or _identifier(r.get("holder_pid")) == root_pid)]
        locks = _pair_fields(same_edge, pid_sessions)
        # pg_locks 按线程号关联活动语句。线程复用时仅用以稳定会话号核对的另一次活动快照。
        matched = [r for r in same_edge if _identifier(r.get("waiter_pid"))
                   and pid_sessions.get(_identifier(r["waiter_pid"]), set()) <= {waiter, ""}]
        snapshot = next((r for r in snapshots if _identifier(r.get("sessionid")) == waiter
                         and _identifier(r.get("block_sessionid")) == holder and r.get("state") == "active"), {})
        query = next((sql for r in matched if (sql := _sql(r.get("waiter_query")))), "")
        age = _age(_first(matched, "waiter_wait_s"))  # 此历史列用 query_start 计时。
        if not query and _sql(snapshot.get("query_sample")):
            query, age = _sql(snapshot["query_sample"]), _age(snapshot.get("query_sec"))
        app = str(_first(matched, "waiter_app") or snapshot.get("app_name") or "")
        sample = {"sessionid": waiter, "holder_sessionid": holder, "app": app, "query": query}
        if snapshot.get("wait_status"):
            sample["wait_status"] = str(snapshot["wait_status"])
        if holder != root_id and (holder_age := _age(_first(matched, "holder_xact_age_s"))) is not None:
            sample["holder_xact_age_s"] = holder_age
        if age is not None:
            sample["query_age_s"] = str(age)
        if holder == root_id:
            direct_pairs.extend(locks)
        elif locks:
            sample["locks"] = locks  # 仅作间接边的实测展示，不授予根会话作用域。
        samples.append(sample)
    return tuple(samples), tuple(direct_pairs)


def _root_observation(sid, links, pair_rows, xacts, snapshots, pid_sessions):
    rows = [r for r in pair_rows if _identifier(r.get("holder_sessionid")) == sid]
    info = next((r for r in xacts if _identifier(r.get("sessionid")) == sid), {})
    snapshot = next((r for r in snapshots if _identifier(r.get("sessionid")) == sid), {})
    pid = _identifier(info.get("pid") or snapshot.get("pid")) or _identifier(_first(rows, "holder_pid")) or sid
    rows = [r for r in rows if _identifier(r.get("holder_pid")) == pid]
    if not info and pid_sessions.get(pid, {sid}) == {sid}:
        info = next((r for r in xacts if not _identifier(r.get("sessionid")) and _identifier(r.get("pid")) == pid), {})
    direct = [r for r in rows if links.get(_identifier(r.get("waiter_sessionid") or r.get("waiter_pid"))) == sid]
    samples, pairs = _edge_samples(links, pair_rows, snapshots, pid_sessions, sid, pid)
    durations = [float(sample["query_age_s"]) for sample in samples if "query_age_s" in sample]
    context = rows if pid_sessions.get(pid, {sid}) == {sid} else []
    app = str(_first(context, "holder_app") or info.get("application_name") or info.get("app_name") or snapshot.get("app_name") or "")
    state = str(_first(context, "holder_state") or info.get("state") or snapshot.get("state") or "")
    query = _sql(_first(context, "holder_query"))
    if info.get("state") == state:
        query = query or _sql(info.get("query"))
    if snapshot.get("state") == state:
        query = query or _sql(snapshot.get("query_sample"))
    # 同次活动快照的事务年龄与状态年龄共用采样时钟。
    xage = _age(info.get("xact_age_s")) if state == info.get("state") else None
    if xage is None:
        xage = _age(_first(context, "holder_xact_age_s"))
    idle = _age(info.get("state_age_s")) if info.get("state") == state and state == "idle in transaction" else None
    return {
        "sessionid": sid, "pid": pid, "app_name": app, "state": state, "query": query,
        "xact_start": str(info.get("xact_start") or ""), "xact_age_s": xage, "idle_age_s": idle,
        # 旧明细字段保留其原有的语句年龄口径，写作与核验使用 query_age_s。
        "max_wait_s": max(durations, default=None), "sum_wait_s": round(sum(durations), 1) if durations else None,
        "waiter_apps": list(dict.fromkeys(s["app"] for s in samples if s["app"])),
        "lock_object": str(_first(pairs, "lock_object") or _first(
            [r for r in direct if not r.get("locktype") and not r.get("holder_mode")], "lock_object")),
        "waiter_statements": samples, "waiter_pairs": pairs, "waiters": len(links),
    }


def analyze_lock_chain(chain_rows, long_xact_rows=(), pair_rows=(), snapshot_rows=()):
    """仅同一条直接等待边可提供等待端与锁对象。下游计数仍沿完整阻塞链上溯。"""
    edges = _chain_edges(chain_rows)
    by_root, cycle = _root_edges(edges)
    pid_sessions = defaultdict(set)
    for row in pair_rows:
        for role in ("holder", "waiter"):
            pid_sessions[_identifier(row.get(role + "_pid"))].add(_identifier(row.get(role + "_sessionid")))
    roots = tuple(_root_observation(sid, links, pair_rows, long_xact_rows, snapshot_rows, pid_sessions)
                  for sid, links in sorted(by_root.items(), key=lambda kv: (-len(kv[1]), kv[0])))
    return LockChainSummary(edge_count=len(edges), root_sessions=roots, total_waiters=len(edges),
                            has_cycle=cycle, long_xact_count=len(long_xact_rows))


def estimated_lock_seconds(row, sample):
    """同一条锁等待边上，用当前语句年龄作近似；不早于持锁事务开始。"""
    age = _age(sample.get("query_age_s"))
    if not age or not sample.get("sessionid") or not sample.get("holder_sessionid"):
        return None
    status = (sample.get("wait_status") or "").strip().lower()
    if status and status != "acquire lock":
        return None
    matched = [p for p in (*row.waiter_pairs, *sample.get("locks", ()))
               if p.get("waiter_sessionid") == sample["sessionid"]
               and p.get("holder_sessionid") == sample["holder_sessionid"] and p.get("locktype")]
    if not matched and status != "acquire lock":
        return None
    bound = _age(sample.get("holder_xact_age_s"))
    if bound is None and (sample["holder_sessionid"] in row.objects or
                          any(p.get("holder_sessionid") == sample["holder_sessionid"] for p in row.waiter_pairs)):
        clock = re.search(r"事务已持续\s*([0-9.]+)\s*(?:s|秒)", row.summary.partition("持锁方语句")[0])
        bound = _age(clock[1]) if clock else None
    return age if bound is None or age <= bound else None


def _lock_modes(pairs):
    """直接等待边上的锁对象与双方锁模式(取自锁对数据):机制里写的锁模式要能在实测摘要里对上。最多列两个锁对象。"""
    groups = {}
    for pair in pairs:
        held, wanted = str(pair.get("holder_mode") or ""), str(pair.get("waiter_mode") or "")
        if not held or not wanted:
            continue
        obj, kind = str(pair.get("lock_object") or ""), str(pair.get("locktype") or "")
        label = "锁对象 " + obj if obj else (kind + " 锁" if kind else "锁")
        known = groups.get(label, ((), ()))
        groups = {**groups, label: (tuple(dict.fromkeys((*known[0], held))), tuple(dict.fromkeys((*known[1], wanted))))}
    return ["%s，持有模式 %s，等待方请求模式 %s" % (label, "/".join(held), "/".join(wanted))
            for label, (held, wanted) in list(groups.items())[:2]]


def lock_evidence_fields(root):
    times = []
    for key, label in (("xact_age_s", "事务已持续"), ("idle_age_s", "持锁方已空闲")):
        if root.get(key) is not None:
            times.append("%s %.1fs" % (label, root[key]))
    related_tables = []
    samples = root.get("waiter_statements", ())
    for sql in (root.get("query"), *(s.get("query") for s in samples if s.get("holder_sessionid") == root["sessionid"])):
        tables = _extract_sql_objects(sql)
        if tables and tables[0] not in related_tables:
            related_tables.append(tables[0])
    details = list(times)
    if related_tables:
        details.append("语句涉及 " + "、".join(related_tables))
    details.extend(_lock_modes(root.get("waiter_pairs", ())))
    summary = "阻塞根会话 %s(%s, state=%s%s) 挡住 %d 个等待会话" % (
        root["pid"], root["app_name"] or "-", root["state"] or "-",
        "，" + "，".join(details) if details else "", root["waiters"])
    if root.get("max_wait_s") is not None:
        summary += "（等待方语句最长已运行 %.1fs）" % root["max_wait_s"]
    if root.get("waiter_apps"):
        summary += "，等待方 " + "、".join(root["waiter_apps"])
    if root.get("query"):
        summary += "，持锁方语句 " + root["query"]
    objects = (root["pid"], root["app_name"] or "lock", root.get("lock_object"), *related_tables, root["sessionid"])
    return dict(summary=summary, metric="root_waiters", value=root["waiters"],
                waiter_statements=samples, waiter_pairs=root.get("waiter_pairs", ()),
                objects=tuple(dict.fromkeys(obj for obj in objects if obj)))


def live_count(rows, *, recheck=False):
    """计量阻塞边，重复采样行去重。不要由当前零边推断应用恢复。"""
    pairs = set()
    for row in rows:
        waiter = _identifier(row.get("sessionid"))
        holder = _identifier(row.get("block_sessionid"))
        if not waiter or not holder or waiter == holder:
            raise ValueError("阻塞链存在无法识别的会话，不能核实关系总数。")
        pairs.add((waiter, holder))
    lead = "复查" if recheck else "当前"
    text = f"{lead}读到 {len(pairs)} 条阻塞关系（等待会话与阻塞会话去重）。"
    if pairs:
        holders = sorted({h for _, h in pairs})
        text += "直接阻塞会话（最多列出 10 个）：" + "、".join(holders[:10]) + "。"
    if recheck:
        text += ("仍有阻塞，未完全恢复。" if pairs else "本次采样未见阻塞。") + "业务恢复情况还要核对应用耗时和成功率。"
    return text
