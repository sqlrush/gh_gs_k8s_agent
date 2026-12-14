"""回放一致性检查 · 库内新能力(check.Checker 调):备库不可达、复制槽、归档进度、分钟级走势。

只拿同一时刻各脚本的结果互相对(结果都是 GRMP 取回的文字),不拿模型自己的派生函数去比自己:
  - 不可达:写了 down_at 的实例,那一刻起每条脚本都连不上(没有一条取回结果);主库的 health.replication 里没有
    此刻不可达的备库;跟着它走的物理槽此刻不活跃;
  - 复制槽:health.wal_slots 的 lag_bytes = current_lsn − restart_lsn(位置有效时);
  - 归档:health.archive_status 的 lag_bytes = current_lsn − archive_lsn,归档位置不超前、落在段边界上;
    current_lsn 与同一时刻 wal_slots 的 current_lsn 相同;
  - 分钟级走势:diag.asp_wait_series、diag.asp_sql_series 与 diag.asp_app_series(同一时段)每分钟的采样时刻数相同,
    按等待事件的行数之和不少于按应用的(后者只算业务库);avg_active = 行数 ÷ 采样时刻数;
    diag.stmt_hist_series 慢语句数不超过条数,平均耗时 × 条数 ≈ 总耗时,分钟严格递增;
  - 跨时刻(同一实例):归档位置只进不退;不活跃的槽 restart_lsn 不动、保留量只增不减;强制回收告警一旦为真不再变回假
    (世界写了 archive.until 的除外)。
"""
from __future__ import annotations

from typing import Callable, Dict, List, Mapping, Optional, Sequence, Tuple

from .check_params import SERIES_LIMIT

Rows = List[Dict[str, str]]
AddFn = Callable[[str, str, str], None]            # (脚本, 类别, 说明)

SEGMENT_BYTES = 16 * 1024 * 1024
AVG_SLACK = 0.0051                                 # round(…, 2)
MS_SLACK = 0.011
ASP_SCRIPTS = ("diag.asp_app_series", "diag.asp_wait_series", "diag.asp_sql_series")


def lsn(text: Optional[str]) -> Optional[int]:
    hi, sep, lo = str(text or "").partition("/")
    try:
        return (int(hi, 16) << 32) + int(lo, 16) if sep else None
    except ValueError:
        return None


def num(v: Optional[str]) -> Optional[float]:
    try:
        return float(v) if v not in (None, "") else None
    except ValueError:
        return None


# -- 同一时刻 -------------------------------------------------------------------------------

def cross(st, got: Mapping[str, Rows], add: AddFn) -> None:
    for fn in (_down, _slots, _archive, _asp, _stmt_hist):
        try:
            fn(st, got, add)
        except Exception as exc:                                       # noqa: BLE001 —— 核对自己出错也要说出来
            add(fn.__name__.lstrip("_"), "核对", "%s: %s" % (type(exc).__name__, str(exc)[:200]))


def _down_nodes(st) -> List[str]:
    return [i.node_name for i in st.model.doc.instances if i.is_down(st.t)]


def _down(st, got: Mapping[str, Rows], add: AddFn) -> None:
    if st.inst.is_down(st.t):
        if got:
            add(sorted(got)[0], "不可达", "实例从 down_at 起不可达,却取回了 %d 条脚本的结果" % len(got))
        return
    down = set(_down_nodes(st))
    if not down:
        return
    listed = {r.get("application_name") for r in got.get("health.replication") or []}
    if listed & down:
        add("health.replication", "不可达", "此刻不可达的备库 %s 仍在复制视图里" % sorted(listed & down))
    follows = {s.name: s.follows for s in _slot_specs(st)}
    for r in got.get("health.wal_slots") or []:
        if follows.get(r.get("slot_name")) in down and r.get("active") not in ("false", "f", "0"):
            add("health.wal_slots", "不可达", "槽 %s 跟着不可达的备库,却仍是活跃" % r.get("slot_name"))


def _slot_specs(st):
    from .model import health_repl                     # 只为认出物理槽跟着哪台备库(世界写法,不是派生量)
    return health_repl.slot_specs(st.model.doc)


def _slots(st, got: Mapping[str, Rows], add: AddFn) -> None:
    for r in got.get("health.wal_slots") or []:
        cur, restart, lag = lsn(r.get("current_lsn")), lsn(r.get("restart_lsn")), num(r.get("lag_bytes"))
        if cur is None or restart is None or restart == 0 or lag is None:
            continue
        if int(lag) != cur - restart:
            add("health.wal_slots", "复制槽", "槽 %s 的 lag_bytes=%s,与 current_lsn − restart_lsn=%d 不符"
                % (r.get("slot_name"), r.get("lag_bytes"), cur - restart))


def _archive(st, got: Mapping[str, Rows], add: AddFn) -> None:
    rows = got.get("health.archive_status") or []
    slots = got.get("health.wal_slots") or []
    for r in rows:
        arch, cur, lag = lsn(r.get("archive_lsn")), lsn(r.get("current_lsn")), num(r.get("lag_bytes"))
        if arch is None or cur is None:
            continue
        if lag is None or int(lag) != cur - arch:
            add("health.archive_status", "归档", "lag_bytes=%s 与 current_lsn − archive_lsn=%d 不符" % (r.get("lag_bytes"),
                                                                                                    cur - arch))
        if arch > cur or arch % SEGMENT_BYTES:
            add("health.archive_status", "归档", "归档位置 %s 超前于当前位置或不在段边界上" % r.get("archive_lsn"))
        other = {s.get("current_lsn") for s in slots if s.get("current_lsn")}
        if other and r.get("current_lsn") not in other:
            add("health.archive_status", "归档", "current_lsn=%s 与同一时刻 wal_slots 的 %s 不同"
                % (r.get("current_lsn"), sorted(other)))


def _minute_points(rows: Rows) -> Dict[str, str]:
    return {r.get("minute_ts", ""): r.get("sample_points", "") for r in rows}


def _rows_per_minute(rows: Rows) -> Dict[str, float]:
    out: Dict[str, float] = {}
    for r in rows:
        out[r.get("minute_ts", "")] = out.get(r.get("minute_ts", ""), 0.0) + (num(r.get("sample_rows")) or 0.0)
    return out


def _asp(st, got: Mapping[str, Rows], add: AddFn) -> None:
    have = {s: got[s] for s in ASP_SCRIPTS if s in got}
    for script, rows in have.items():
        for r in rows:
            n, p, avg = num(r.get("sample_rows")), num(r.get("sample_points")), num(r.get("avg_active"))
            if n is None or not p or avg is None or abs(avg - n / p) > AVG_SLACK:
                add(script, "走势", "%s 的 avg_active=%s 与 %s ÷ %s 不符" % (r.get("minute_ts"), r.get("avg_active"),
                                                                       r.get("sample_rows"), r.get("sample_points")))
                break
    if len(have) < 2:
        return
    points = {s: _minute_points(rows) for s, rows in have.items()}
    names = sorted(points)
    for s in names[1:]:
        if not _full(have[s]) or not _full(have[names[0]]):
            continue
        if points[s] != points[names[0]]:
            add(s, "走势", "每分钟的采样时刻数与 %s 不一致" % names[0])
    waits, apps = have.get("diag.asp_wait_series"), have.get("diag.asp_app_series")
    if waits and apps and _full(waits) and _full(apps):
        w, a = _rows_per_minute(waits), _rows_per_minute(apps)
        short = [m for m, n in a.items() if w.get(m, 0.0) < n]
        if short:
            add("diag.asp_wait_series", "走势", "%s 按等待事件的行数少于按应用的" % short[0])


def _full(rows: Rows, limit: int = SERIES_LIMIT) -> bool:
    """结果没被 LIMIT 截断(check_params 给走势脚本的 limit;到了上限的不拿来逐分钟比)。"""
    return len(rows) < limit


def _stmt_hist(st, got: Mapping[str, Rows], add: AddFn) -> None:
    rows = got.get("diag.stmt_hist_series") or []
    mins = [r.get("minute_ts", "") for r in rows]
    if mins != sorted(set(mins)):
        add("diag.stmt_hist_series", "走势", "分钟不是严格递增")
    for r in rows:
        cnt, slow = num(r.get("stmt_cnt")) or 0.0, num(r.get("slow_cnt")) or 0.0
        avg, total = num(r.get("avg_ms")) or 0.0, num(r.get("total_ms")) or 0.0
        if slow > cnt or abs(avg * cnt - total) > MS_SLACK * cnt + MS_SLACK:
            add("diag.stmt_hist_series", "走势", "%s:慢语句 %s / 条数 %s,平均 %s × 条数 ≠ 总耗时 %s"
                % (r.get("minute_ts"), r.get("slow_cnt"), r.get("stmt_cnt"), r.get("avg_ms"), r.get("total_ms")))
            break


# -- 跨时刻 ---------------------------------------------------------------------------------

def across(model, inst: str, items: Sequence[Tuple[str, Mapping[str, Rows]]], add: Callable[[str, str, str, str], None]
           ) -> None:
    """同一实例在几个检查时刻的结果(按时刻先后)。add(时刻, 脚本, 类别, 说明)。"""
    prev_arch: Optional[Tuple[int, int]] = None
    prev_slots: Dict[str, Tuple[str, float]] = {}
    may_heal = _archive_heals(model)
    for spec, got in items:
        rows = got.get("health.archive_status") or []
        if rows:
            cur = (lsn(rows[0].get("archive_lsn")) or 0, 1 if rows[0].get("force_recycle_warn") == "1" else 0)
            if prev_arch is not None and cur[0] < prev_arch[0]:
                add(spec, "health.archive_status", "单调", "归档位置倒退")
            if prev_arch is not None and cur[1] < prev_arch[1] and not may_heal:
                add(spec, "health.archive_status", "单调", "强制回收告警从真变回假")
            prev_arch = cur
        for r in got.get("health.wal_slots") or []:
            if r.get("active") not in ("false", "f", "0") or not r.get("restart_lsn"):
                continue
            name, lag = r.get("slot_name", ""), num(r.get("lag_bytes")) or 0.0
            old = prev_slots.get(name)
            if old is not None and (old[0] != r.get("restart_lsn") or lag < old[1]):
                add(spec, "health.wal_slots", "单调", "不活跃的槽 %s 的 restart_lsn 变了或保留量变少" % name)
            prev_slots[name] = (r.get("restart_lsn", ""), lag)


def _archive_heals(model) -> bool:
    from .model import archive                         # 只看世界写没写恢复时刻(写法,不是派生量)
    spec = archive.spec_of(model.doc)
    return spec is not None and spec.until is not None
