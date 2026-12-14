"""在跑的 autovacuum worker:为什么跑(触发原因)、限不限速。纯函数(1.6.2)。

缘由(试跑发现):判断「清理把盘打满、业务读盘变慢」要两样事实,原来报告里没有或散着:
  · 限速参数:关键 GUC 表没有 autovacuum_vacuum_cost_delay / autovacuum_vacuum_cost_limit。限速间隔为 0
    (或 -1 且沿用的 vacuum_cost_delay 为 0)时清理不限速、全速读写;有 worker 在跑时单独点出来。
  · 触发原因:worker 是防回卷(语句带 to prevent wraparound,或表年龄到了强制冻结阈值)还是死元组过了触发线,
    原来散在风险表和冻结下钻表里,要自己拼,「不是死元组触发的」说不清。现在 worker 表每行写明,并带上依据。
取值来自本报告已经取到的行(vacuum.autovac_settings / autovac_workers / dead_tuples / table_freeze_age),不新增查询。
"""
from __future__ import annotations

if __name__ == "__main__":  # 内部模块,不单独运行:说明该用哪个入口后退出(见 notentry.py)
    import notentry
    raise SystemExit(notentry.refuse(__file__))

import re
from typing import Mapping, Optional

from common.grmp.values import as_float, is_null

import inflight
import table_freeze

COST_KEYS = (("autovacuum_vacuum_cost_delay", "cost_delay（限速间隔，ms）", "vacuum_cost_delay"),
             ("autovacuum_vacuum_cost_limit", "cost_limit（每轮读写额度）", "vacuum_cost_limit"))
_WRAP = re.compile(r"to\s+prevent\s+wraparound", re.I)
_ANALYZE_ONLY = re.compile(r"^\s*autovacuum:\s*ANALYZE\b", re.I)
_GB = 1024.0 ** 3


def _setting(settings: Mapping, key: str) -> Optional[float]:
    raw = settings.get(key)
    return None if raw is None or is_null(raw) else as_float(raw)


def effective(settings: Mapping, key: str, fallback: str) -> Optional[float]:
    """autovacuum 的限速参数实际生效值:-1 表示沿用 vacuum_* 那一个。取不到 None。"""
    own = _setting(settings, key)
    if own is None or own >= 0:
        return own
    return _setting(settings, fallback)


def cost_rows(settings: Mapping) -> list:
    """关键 GUC 表里的两行限速参数;-1 时写明沿用的是哪个、值多少。"""
    rows = []
    for key, label, fallback in COST_KEYS:
        own = _setting(settings, key)
        if key not in settings:
            rows.append([label, "未取到（本实例可能没有这个 GUC）"])
        elif own is not None and own < 0:
            base = _setting(settings, fallback)
            rows.append([label, "-1（沿用 %s = %s）" % (fallback, "未取到" if base is None else "%g" % base)])
        else:
            rows.append([label, "（空值）" if own is None else "%g" % own])
    return rows


def throttle_note(settings: Mapping, workers) -> str:
    """有 worker 在跑、且清理不限速时的一句;其余情况空串。"""
    delay = effective(settings, "autovacuum_vacuum_cost_delay", "vacuum_cost_delay")
    if not workers or delay is None or delay > 0:
        return ""
    return ("> 有 %d 个 autovacuum worker 在跑，限速间隔实际为 0：**清理不限速、全速读写** —— 大表清理时会和业务抢磁盘读写，"
            "业务读盘变慢、IO 打满时先看这几个 worker。\n" % len(workers))


def _dead_text(row: Mapping) -> tuple:
    """(死元组是否过触发线, 「死元组 N / 触发线 M」);行里没有触发线时 (None, "")。"""
    if row is None or "trigger_line" not in row:
        return None, ""
    dead, line = as_float(row.get("n_dead_tup")), as_float(row.get("trigger_line"))
    return dead > line, "死元组 %d、触发线 %d" % (int(dead), int(line))


def _freeze_text(row: Optional[Mapping]) -> str:
    if row is None:
        return ""
    pct, size = table_freeze.pct(row), row.get("table_bytes")
    parts = [] if pct < 0 else ["表年龄占强制冻结阈值 %.1f%%" % pct]
    if not is_null(size):
        parts.append("表大小 %.1f GB" % (as_float(size) / _GB))
    return "，".join(parts)


def reason(worker: Mapping, tables, freeze_rows) -> str:
    """worker 表「触发原因」一格:防回卷 / 死元组触发 / 只做 ANALYZE / 看不出,带上依据。"""
    query = str(worker.get("query") or "")
    name = inflight.worker_table(query)
    if name is None:
        return "只更新统计信息（ANALYZE），不回收死元组" if _ANALYZE_ONLY.match(query) else "—"
    over, dead = _dead_text(inflight.find_row(tables, name))
    frow = inflight.find_row(freeze_rows, name, "schema_name", "table_name")
    if _WRAP.search(query) or (frow is not None and table_freeze.pct(frow) >= 100.0):
        basis = [x for x in ("语句带 to prevent wraparound" if _WRAP.search(query) else "", _freeze_text(frow)) if x]
        if over is False:
            basis.append("%s，不是死元组触发的" % dead)
        return "防回卷（%s）" % "；".join(basis)
    if over:
        return "死元组触发（%s）" % dead
    if over is False:
        return "看不出（%s，没过触发线；也不是防回卷）" % dead
    return "看不出（这张表不在本次死元组取数的前几名里）"
