"""L1 instance / L2 contexts / L3 sessions / L6 config collectors.

Collectors never raise: on a failed query they return degraded(dim, reason), so
one missing view or permission gap cannot abort the other five layers.
"""
from __future__ import annotations

if __name__ == "__main__":  # 内部模块,不单独运行:说明该用哪个入口后退出(见 notentry.py)
    import notentry
    raise SystemExit(notentry.refuse(__file__))

from dataclasses import dataclass, field

import common
from common import access  # noqa: E402
# 结果值全是字符串：bool("f") 是 True、int("3704.0") 会抛异常。
# 类型还原一律走这里，不用裸 int()/float()/bool()。
from common.grmp.values import as_bool, as_float, as_int  # noqa: E402
import opclass
import probe
import sessrun
from model import (
    DIM_CONFIG, DIM_CONTEXT, DIM_INSTANCE, DIM_SESSION,
    Capability, Catalog, DimResult, Finding, Severity, degraded,
)
from thresholds import Thresholds
from util import f, human_mb, i64, pct, summarize_err, trunc

_MB = 1024.0 * 1024.0


# --------------------------------------------------------------------------
# L1 — instance memory
# --------------------------------------------------------------------------
_INSTANCE_COLS = ("memorytype", "memorymbytes")


def instance_memory(runner, cat: Catalog) -> dict:
    """memorytype -> MB. Raises DBError; watch mode calls this directly, so it
    can sample cheaply without rebuilding the whole DimResult each round."""
    vi = cat.get("instance")
    rows = runner.run("memanalyze.instance")
    return {str(r["memorytype"]).strip().lower(): f(r["memorymbytes"])
            for r in rows if r.get("memorytype")}


def collect_instance(runner, cat: Catalog, th: Thresholds, _top: int, mem: dict | None = None) -> DimResult:
    """mem:本次 snapshot 已读到的 L1(非空时直接用,不再读一次),L1 表与 L3「占动态内存已用」用同一份读数。"""
    vi = cat.get("instance")
    if not vi.available:
        return degraded(DIM_INSTANCE, vi.reason)

    if not mem:
        try:
            mem = instance_memory(runner, cat)
        except access.QueryError as exc:
            return degraded(DIM_INSTANCE, summarize_err(exc))

    d = DimResult(dimension=DIM_INSTANCE, available=True, source=vi.name,
                  headers=["内存类型", "大小"])
    for k in sorted(mem):
        d.rows.append([k, human_mb(mem[k])])

    max_dyn = mem.get("max_dynamic_memory", 0.0)
    used = mem.get("dynamic_used_memory", 0.0)
    peak = mem.get("dynamic_peak_memory", 0.0)
    proc_used = mem.get("process_used_memory", 0.0)
    other = mem.get("other_used_memory", 0.0)

    dyn_pct = pct(used, max_dyn)
    peak_pct = pct(peak, max_dyn)

    if dyn_pct >= th.dyn_critical_pct:
        sev = Severity.CRITICAL
    elif dyn_pct >= th.dyn_warn_pct:
        sev = Severity.WARN
    elif dyn_pct >= th.dyn_notice_pct:
        sev = Severity.NOTICE
    else:
        sev = Severity.OK

    if sev > Severity.OK:
        d.findings.append(Finding(
            DIM_INSTANCE, "MEM_DYNAMIC_HIGH", sev, "动态内存使用率",
            f"{dyn_pct:.1f}%", f">={th.dyn_notice_pct:.0f}%",
            f"dynamic_used_memory {human_mb(used)} / max_dynamic_memory "
            f"{human_mb(max_dyn)}"))

    # The spike already happened and is over — silence here would hide the incident.
    if peak_pct >= th.peak_fallback_pct and dyn_pct < th.dyn_notice_pct:
        d.findings.append(Finding(
            DIM_INSTANCE, "MEM_PEAK_FALLBACK", Severity.NOTICE, "动态内存历史峰值",
            f"{peak_pct:.1f}%", f">={th.peak_fallback_pct:.0f}%",
            f"dynamic_peak_memory {human_mb(peak)} 曾接近上限，当前已回落至 "
            f"{human_mb(used)}（{dyn_pct:.1f}%）——冲高已发生但已结束"))

    other_pct = pct(other, proc_used)
    if other_pct >= th.other_pct_notice:
        d.findings.append(Finding(
            DIM_INSTANCE, "MEM_OTHER_HIGH", Severity.NOTICE, "other 内存占比",
            f"{other_pct:.1f}%", f">={th.other_pct_notice:.0f}%",
            f"other_used_memory {human_mb(other)}（不归内存上下文管的部分）"))

    d.headline = (f"动态内存 {human_mb(used)} / {human_mb(max_dyn)}"
                  f"（{dyn_pct:.1f}%），历史峰值 {human_mb(peak)}（{peak_pct:.1f}%）")
    return d


# --------------------------------------------------------------------------
# L2 — memory contexts
# --------------------------------------------------------------------------
_CTX_COLS = ("contextname", "totalsize", "freesize", "usedsize")

# 占大头的上下文「是什么」(2026-12-01 v1.5.5):现场 L2 最大的是 StorageTopMemoryContext(28%),回答却去建议开算子级
# 采集 —— 它是每个线程一份的存储层内存(openGauss 5.0.3 实测父上下文 ThreadTopMemoryContext、每个线程各一份),算子级采集记不到。
# 归类见 opclass.py(以 openGauss 5.0.3 实测的上下文名为准)。
_CTX_WHY = {
    opclass.STORAGE: "它是存储层内存，每个线程各有一份，总量随线程数（连接数）增长，不属于任何算子 —— 算子级资源跟踪也记不到它；"
                     "先看连接数与连接来源（gaussdb-health 的 conn）",
    opclass.CACHE: "它是元数据 / 计划缓存，每个会话各有一份，随会话数与访问过的对象数增长（连接池长连接、分区与表多），不是算子内存",
    opclass.BASE: "它是线程 / 会话的基础内存，每个线程 / 会话各有一份，随连接数增长，不是算子内存",
}
_CTX_WHY_EXEC = "它是执行器内存（%s），说明有查询正在用大内存干活；按 L5 看是哪个会话、在跑哪条 SQL"
_CTX_WHY_OTHER = "缓存类 context 持续增长通常指向元数据膨胀或会话不释放"


def _ctx_why(kind: str) -> str:
    if opclass.is_executor(kind):
        return _CTX_WHY_EXEC % kind
    return _CTX_WHY.get(kind, _CTX_WHY_OTHER)


def collect_context(runner, cat: Catalog, th: Thresholds, top: int) -> DimResult:
    slot = "session_ctx" if cat.has("session_ctx") else "thread_ctx"
    vi = cat.get(slot)
    if not vi.available:
        return degraded(DIM_CONTEXT, vi.reason)

    try:
        rows = runner.run("memanalyze.context", {"limit": int(top)})
    except access.QueryError as exc:
        return degraded(DIM_CONTEXT, summarize_err(exc))

    d = DimResult(dimension=DIM_CONTEXT, available=True, source=vi.name,
                  headers=["memory context", "total", "free", "used", "占比", "归类"])
    total_used = sum(f(r["usedsize"]) for r in rows) or 1.0

    for r in rows:
        name = str(r["contextname"])
        kind = opclass.classify(name)
        total_b, free_b, used_b = (f(r["totalsize"]), f(r["freesize"]),
                                   f(r["usedsize"]))
        share = pct(used_b, total_used)
        d.rows.append([trunc(name, 48), human_mb(total_b / _MB),
                       human_mb(free_b / _MB), human_mb(used_b / _MB),
                       f"{share:.1f}%", kind])

        if share >= th.context_pct_warn:
            d.findings.append(Finding(
                DIM_CONTEXT, "MEM_CONTEXT_DOMINANT", Severity.WARN,
                f"context {trunc(name, 40)} 占比", f"{share:.1f}%",
                f">={th.context_pct_warn:.0f}%",
                f"该 context 已用 {human_mb(used_b / _MB)}，占本次采集全部 context "
                f"内存的 {share:.1f}%（{_ctx_why(kind)}）"))

        frag = pct(free_b, total_b)
        if frag >= th.context_frag_pct and total_b / _MB >= th.context_frag_min_mb:
            d.findings.append(Finding(
                DIM_CONTEXT, "MEM_CONTEXT_FRAGMENT", Severity.NOTICE,
                f"context {trunc(name, 40)} 空闲率", f"{frag:.1f}%",
                f">={th.context_frag_pct:.0f}%",
                f"total {human_mb(total_b / _MB)} 中有 {human_mb(free_b / _MB)} "
                f"空闲未归还（这个上下文申请过大块内存、用完后没有还给系统；多见于会话里跑过大查询后长期不断开）"))

    d.headline = (f"Top context：{d.rows[0][0]}（{d.rows[0][3]}，{d.rows[0][5]}）"
                  if d.rows else "未采集到内存上下文数据")
    return d


# --------------------------------------------------------------------------
# L3 — sessions (memory row <-> the SQL that session is running)
# --------------------------------------------------------------------------
@dataclass(frozen=True)
class SessionRow:
    sessid: str
    init_mb: float
    used_mb: float
    peak_mb: float
    usename: str = ""
    application_name: str = ""
    state: str = ""
    query: str = ""
    info: dict = field(default_factory=dict)   # pg_stat_activity 那一行(含 pid / sessionid / 已运行,见 sessrun.py)


_UNMATCHED = "（未关联到活动会话，当前状态未核实）"

# 「已用」为负:这一行的内存计数已经失真。openGauss 5.0.3(openGauss-lite 5.0.3,线程池开)实测都出现在以工作线程号
# 为后缀的行上(如 1792581802.281454235604640 -80 MB)—— 线程池下会话在工作线程间迁移,内存在一处记账、
# 在另一处释放,按行的计数会被减成负数。负值不能当用量,同一行的峰值也只能当下限参考;不参与任何判定。
_NEGATIVE_NOTE = ("%d 个会话的「已用」是负数（已标「不可信」）：dbe_perf.session_memory 按行记账，"
                  "线程池下会话在工作线程之间迁移、内存在一处申请在另一处释放，计数会被减成负数。"
                  "这几行的已用不能当真实用量，峰值也只能当下限参考，不参与判定。")

_SESS_COLS = ("sessid", "init_mem", "used_mem", "peak_mem")
_ACT_COLS = ("sessionid", "pid", "usename", "application_name", "state", "query")


def activity_of(sessid: str, activity: dict) -> dict:
    """sessid → pg_stat_activity 那一行(纯函数):先整串,再尾号。

    openGauss 5.0.3(线程池开)实测:执行中会话的 sessid 是「时间戳.会话号」,尾号就是 pg_stat_activity.sessionid
    (1796122727.3925 ↔ sessionid 3925);后台线程是「时间戳.线程号」,尾号是 pid。"""
    info = activity.get(sessid)
    if info is None and "." in sessid:
        info = activity.get(sessid.rsplit(".", 1)[-1])
    return info or {}


def correlate_sessions(mem_rows, activity: dict) -> list:
    """Join memory rows to running sessions (pure).

    openGauss reports `sessid` either as a plain thread id or as
    `<timestamp>.<threadid>`; pg_stat_activity keys on sessionid and pid. Rather
    than bet on one dialect's join, we try the whole id, then the trailing
    thread id, and keep the row either way — a session that already exited still
    consumed the memory, so dropping it would hide the culprit.
    """
    out: list[SessionRow] = []
    for r in mem_rows:
        sessid = str(r["sessid"])
        info = activity_of(sessid, activity)
        out.append(SessionRow(
            sessid=sessid,
            init_mb=f(r["init_mem"]), used_mb=f(r["used_mem"]),
            peak_mb=f(r["peak_mem"]),
            usename=str(info.get("usename", "")),
            application_name=str(info.get("application_name", "")),
            state=str(info.get("state", "")),
            query=str(info.get("query") or _UNMATCHED),
            info=dict(info),
        ))
    return out


def activity_map(runner, cat: Catalog) -> dict:
    """pid/sessionid -> session info. Best effort: no activity view is survivable.

    snapshot 只调一次,L3 与 L5(按会话拆内存上下文)共用(2026-12-01 v1.5.5;现场 5000 连接,不重复扫)。
    unique_sql_id 是 v1.5.5 给 memanalyze.activity 加的列:旧白名单没有这一列时取不到,照常留空。"""
    vi = cat.get("activity")
    if not vi.available:
        return {}
    try:
        rows = runner.run("memanalyze.activity")
    except access.QueryError:
        return {}

    out: dict[str, dict] = {}
    for r in rows:
        info = {"usename": r.get("usename") or "", "application_name": r.get("application_name") or "",
                "state": r.get("state") or "", "query": r.get("query") or "",
                "unique_sql_id": r.get("unique_sql_id") or "",
                "pid": _id_text(r.get("pid")), "sessionid": _id_text(r.get("sessionid"))}
        for key in (r.get("sessionid"), r.get("pid")):   # sessionid and pid both index it
            if key not in (None, ""):
                out[str(i64(key))] = info
    return out


_activity_map = activity_map        # 旧名字,外部调用照旧可用


def _id_text(x) -> str:
    return "" if x in (None, "") else str(i64(x))


def fetch_session_rows(runner, cat: Catalog, top: int) -> tuple:
    """(会话内存行, None);取不到时 (None, degraded)。snapshot 先拿这些行挑要查已运行时长的会话(sessrun.py)。"""
    vi = cat.get("session_mem")
    if not vi.available:
        return None, degraded(DIM_SESSION, vi.reason)
    try:
        return runner.run("memanalyze.session", {"limit": int(top)}) or [], None
    except access.QueryError as exc:
        return None, degraded(DIM_SESSION, summarize_err(exc))


def _session_cells(s: SessionRow) -> tuple:
    """(表格一行, 已用是否为负)。"""
    used = human_mb(s.used_mb)
    if s.used_mb < 0:
        used = "⚠ %s（不可信）" % used
    return ([s.sessid, s.info.get("pid") or "—", s.usename, s.application_name, s.state,
             sessrun.running_cell(s.info), used, human_mb(s.peak_mb), trunc(s.query, 60)], s.used_mb < 0)


def dyn_share(used_mb, dyn_used_mb) -> str:
    """「，该会话此刻已用 A，占动态内存已用 B 的 P%」。L2 只有「占采到的上下文总和」的比例,分母不是动态内存已用,
    模型拿它估会话占动态内存的比例会估错,这里直接算好。L1 没取到动态内存已用、此刻已用不可信(≤0)
    或比动态内存已用还大(两次读数不同时刻)时为空串,不给比例。"""
    used, dyn = f(used_mb), f(dyn_used_mb)
    if dyn <= 0 or used <= 0 or used > dyn:
        return ""
    return "，该会话此刻已用 %s，占动态内存已用 %s 的 %.1f%%" % (human_mb(used), human_mb(dyn), pct(used, dyn))


def _hog_finding(s: SessionRow, th: Thresholds, dyn_used_mb=None) -> Finding:
    """单会话峰值内存过阈值。会话 active、此刻已用也过阈值时,带上下一步与处置(sessrun.py)。
    dyn_used_mb:同一次 snapshot 里 L1 读到的动态内存已用(MB);该会话此刻仍占着大内存(已用过阈值)时写出它占的比例,
    峰值高、此刻已释放的会话不写(比例近于 0,只会分散注意)。"""
    ids = sessrun.ids_text(s.info)
    tail, share = "", ""
    if s.used_mb >= th.session_hog_mb:
        tail = "".join("。" + x.rstrip("。") for x in (sessrun.next_step(s.info), sessrun.disposal(s.info)) if x)
        share = dyn_share(s.used_mb, dyn_used_mb)
    return Finding(
        DIM_SESSION, "MEM_SESSION_HOG", Severity.WARN, "单会话峰值内存",
        human_mb(s.peak_mb), f">={human_mb(th.session_hog_mb)}",
        f"会话 {s.sessid}（{ids + '，' if ids else ''}{s.usename or '?'}@{s.application_name or '?'}，"
        f"{s.state or '?'}）峰值 {human_mb(s.peak_mb)}{share}，SQL：{trunc(s.query, 80)}"
        f"{sessrun.run_clause(s.info)}{tail}")


def collect_session(runner, cat: Catalog, th: Thresholds, top: int,
                    activity: dict | None = None, fetched: tuple | None = None,
                    dyn_used_mb: float | None = None) -> DimResult:
    rows, bad = fetched if fetched is not None else fetch_session_rows(runner, cat, top)
    if bad is not None:
        return bad

    sessions = correlate_sessions(rows, activity if activity is not None else activity_map(runner, cat))

    d = DimResult(dimension=DIM_SESSION, available=True, source=cat.get("session_mem").name,
                  headers=["会话", "pid", "用户", "应用", "状态", "已运行", "已用", "峰值", "SQL"])
    negative = 0
    for s in sessions:
        cells, is_negative = _session_cells(s)
        negative += int(is_negative)
        d.rows.append(cells)

        if s.peak_mb >= th.session_hog_mb:
            d.findings.append(_hog_finding(s, th, dyn_used_mb))

        if s.state.strip().lower().startswith("idle in transaction") \
                and s.used_mb >= th.idle_xact_mem_mb:
            d.findings.append(Finding(
                DIM_SESSION, "MEM_SESSION_IDLE_XACT", Severity.WARN,
                "空闲事务占用内存", human_mb(s.used_mb),
                f">={human_mb(th.idle_xact_mem_mb)}",
                f"会话 {s.sessid} 处于 idle in transaction 却仍占用 "
                f"{human_mb(s.used_mb)}，内存不会释放直到事务结束"))

    d.headline = (f"内存最高会话：{sessions[0].sessid}（峰值 "
                  f"{human_mb(sessions[0].peak_mb)}）" if sessions else "无会话内存数据")
    if negative:
        d.note = _NEGATIVE_NOTE % negative
    return d


# --------------------------------------------------------------------------
# L6 — configuration sanity (no query: the GUCs are already in Capability)
# --------------------------------------------------------------------------
def _dynamic_ceiling_kb(gucs, mem) -> float:
    """The dynamic-memory ceiling, in kB.

    On openGauss `max_dynamic_memory` is NOT a GUC — it only shows up as a row
    in gs_total_memory_detail (MB). Reading pg_settings alone made the overcommit
    check silently never fire. Fall back through: GUC -> L1 view -> the process
    ceiling, which is at least a real bound.
    """
    guc_kb = f(gucs.get("max_dynamic_memory", 0))
    if guc_kb:
        return guc_kb
    view_mb = f((mem or {}).get("max_dynamic_memory", 0))
    if view_mb:
        return view_mb * 1024.0
    return f(gucs.get("max_process_memory", 0))


def collect_config(_db, cap: Capability, th: Thresholds, _top: int,
                   mem: dict | None = None) -> DimResult:
    g = cap.gucs
    if not g:
        return degraded(DIM_CONFIG, "未能读取 pg_settings")

    d = DimResult(dimension=DIM_CONFIG, available=True, source="pg_settings", headers=["GUC", "值"])
    for name in sorted(g):
        d.rows.append([name, g[name]])

    # work_mem is per-operator, per-connection: the theoretical worst case is
    # work_mem x max_connections. If that exceeds the dynamic memory ceiling,
    # the instance is one concurrency spike away from OOM by configuration.
    work_mem_kb = f(g.get("work_mem", 0))
    max_conn = f(g.get("max_connections", 0))
    max_dyn_kb = _dynamic_ceiling_kb(g, mem)
    if work_mem_kb and max_conn and max_dyn_kb:
        worst_kb = work_mem_kb * max_conn
        ratio = worst_kb / max_dyn_kb
        if ratio > 1.0:
            d.findings.append(Finding(
                DIM_CONFIG, "MEM_CONFIG_OVERCOMMIT", Severity.NOTICE,
                "work_mem × max_connections 理论上限",
                f"{worst_kb / 1024:.0f} MB（{ratio:.1f}× 动态内存上限）",
                "<= max_dynamic_memory",
                f"work_mem {work_mem_kb / 1024:.0f} MB × max_connections "
                f"{max_conn:.0f} = {worst_kb / 1024:.0f} MB，超过 max_dynamic_memory "
                f"{max_dyn_kb / 1024:.0f} MB。理论最坏情况，非必然发生；"
                f"高并发下大排序/哈希可能撑爆动态内存。先按 L3 / L5 定位是哪些会话、哪类算子、哪条 SQL 在用大内存；"
                f"配置是否调整请 DBA 按配置基线评估，不作为这次的首要处置"))

    d.headline = (
        f"work_mem {human_mb(work_mem_kb / 1024)}｜"
        f"max_process_memory {human_mb(f(g.get('max_process_memory', 0)) / 1024)}｜"
        f"max_connections {g.get('max_connections', '?')}｜"
        f"resource_track_level {g.get('resource_track_level', '?')}")
    return d
