"""history 的时段回看 · 此刻还在的连接里,哪些是在所问时段建立的(按应用)。

依据:dbe_perf.session_memory 的 sessid 形如 `<线程启动时间(epoch 秒)>.<线程标识>`(openGauss / GaussDB 文档:
「线程启动时间+线程标识」),前段换成数据库本地时间就是这条连接的线程何时起来的。只看得到此刻还在的连接 ——
当时建了又断开的数不到;线程池模式下是线程启动时间,不一定是连接建立时间(待核实)。
应用名靠 pg_stat_activity(memanalyze.activity)按 sessid 尾号关联,关联不上的记作「（未关联到活动会话）」。
"""
from __future__ import annotations

if __name__ == "__main__":  # 内部模块,不单独运行:说明该用哪个入口后退出(见 notentry.py)
    import notentry
    raise SystemExit(notentry.refuse(__file__))

import datetime as _dt
from typing import Dict, List, Optional, Tuple

from common import access
from collectors import activity_map, activity_of
from model import Catalog, DimResult, Finding, Severity, degraded
from thresholds import Thresholds
from util import summarize_err

DIM_CONN = "时段内建立的连接"
SESSION_SCRIPT = "memanalyze.session"
SCAN_LIMIT = 5000                # 一次取全部会话(现场最多见过约 5000 连接);采满时如实说可能少数
_EPOCH_MIN = 946684800           # 2000-01-01:比这还早的前段不是启动时间
_UNMATCHED = "（未关联到活动会话）"
_FMT = "%m-%d %H:%M:%S"


def sessid_born(sessid: str, offset: Optional[_dt.timedelta]) -> Optional[_dt.datetime]:
    """sessid 前段(线程启动时间,epoch 秒)→ 数据库本地时间;没有前段或不像时间戳返回 None。"""
    head, dot, _tail = str(sessid or "").partition(".")
    if not dot or offset is None:
        return None
    try:
        secs = int(head)
    except ValueError:
        return None
    if secs < _EPOCH_MIN:
        return None
    return _dt.datetime.fromtimestamp(secs, _dt.timezone.utc).replace(tzinfo=None) + offset


def _tally(rows, activity, span, offset) -> Tuple[Dict[str, dict], int]:
    """应用 → {total, born: [时段内建立的时刻], oldest};以及认不出启动时间的会话数。"""
    apps: Dict[str, dict] = {}
    unknown = 0
    for r in rows:
        born = sessid_born(str(r.get("sessid") or ""), offset)
        if born is None:
            unknown += 1
            continue
        app = str(activity_of(str(r.get("sessid") or ""), activity).get("application_name") or "") or _UNMATCHED
        slot = apps.setdefault(app, {"total": 0, "born": [], "oldest": born})
        slot["total"] += 1
        slot["oldest"] = min(slot["oldest"], born)
        if span.begin <= born <= span.end:
            slot["born"].append(born)
    return apps, unknown


def _row(app: str, slot: dict) -> list:
    born = sorted(slot["born"])
    first, last = (born[0].strftime(_FMT), born[-1].strftime(_FMT)) if born else ("—", "—")
    return [app, str(slot["total"]), str(len(born)), first, last, slot["oldest"].strftime("%m-%d %H:%M")]


def _bursts(apps: Dict[str, dict], th: Thresholds, span) -> List[Finding]:
    out = []
    for app, slot in sorted(apps.items(), key=lambda kv: (-len(kv[1]["born"]), kv[0])):
        n = len(slot["born"])
        if n < th.conn_burst_min or app == _UNMATCHED:
            continue
        born = sorted(slot["born"])
        out.append(Finding(
            DIM_CONN, "MEM_CONN_BURST", Severity.WARN, "时段内集中建立的连接", "%s %d 条" % (app, n),
            ">=%d 条" % th.conn_burst_min,
            "%s 此刻的 %d 条连接里有 %d 条是在所问时段 %s 建立的（%s 至 %s），最老的一条建立于 %s。"
            "大批连接同时建立、初始化会话并加载元数据，会在很短时间里推高动态内存"
            % (app, slot["total"], n, span.label(), born[0].strftime(_FMT), born[-1].strftime(_FMT),
               slot["oldest"].strftime("%m-%d %H:%M"))))
    return out


def _note(n_rows: int, unknown: int) -> str:
    out = ("口径：sessid 前段是线程启动时间（换成数据库所在时区）；只数此刻还在的连接，当时建了又断开的数不到；"
           "线程池模式下是线程启动时间，不一定是连接建立时间（待核实）。")
    if n_rows >= SCAN_LIMIT:
        out += "本次取会话采满了 %d 条的上限，计数可能偏少。" % SCAN_LIMIT
    if unknown:
        out += "另有 %d 个会话的标识里没有启动时间，没有计入。" % unknown
    return out


def conn_dim(runner, cat: Catalog, span, offset: Optional[_dt.timedelta], th: Thresholds) -> DimResult:
    """按应用数此刻的连接与其中在所问时段建立的。"""
    if offset is None:
        return degraded(DIM_CONN, "取不到数据库时钟，没法把会话的启动时间换成数据库所在时区，这一项不做")
    vi = cat.get("session_mem")
    if not vi.available:
        return degraded(DIM_CONN, vi.reason)
    try:
        rows = runner.run(SESSION_SCRIPT, {"limit": SCAN_LIMIT}) or []
    except access.QueryError as exc:
        return degraded(DIM_CONN, summarize_err(exc))
    apps, unknown = _tally(rows, activity_map(runner, cat), span, offset)
    if not apps:
        return degraded(DIM_CONN, "会话标识里没有启动时间（sessid 只有线程号），数不了各连接何时建立")
    order = sorted(apps.items(), key=lambda kv: (-len(kv[1]["born"]), -kv[1]["total"], kv[0]))
    d = DimResult(dimension=DIM_CONN, available=True, source="dbe_perf.session_memory 的 sessid 前段",
                  headers=["应用", "此刻连接", "所问时段内建立", "时段内最早", "时段内最晚", "最老一条建立于"],
                  rows=[_row(app, slot) for app, slot in order])
    d.findings = _bursts(apps, th, span)
    total_born = sum(len(slot["born"]) for slot in apps.values())
    d.headline = "此刻 %d 条连接里，%d 条是在所问时段 %s 建立的" % (len(rows) - unknown, total_born, span.label())
    d.note = _note(len(rows), unknown)
    return d
