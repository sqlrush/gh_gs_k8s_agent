"""gaussdb-changes 的 --format json → 台账条目。

输出是一个 dict(--detail 只影响文字报告,JSON 带不带都同形):回溯小时数、实例启动 / 统计重置时刻、各类变更条数、
DDL 对象目录、统计 / 回收更新、两次 WDR 快照之间的 GUC 参数差异、库级 / 用户级参数覆盖(此刻的状态)、
新建索引的扫描次数、取不到的项、白名单没对齐的发现。

- 口径:回溯窗口「近 N 小时」—— 输出里没有检查时刻,ts 留空不编;行里自带时刻的(DDL 修改时刻、统计 / 回收时刻)
  按行给口径(ts 取那一刻);GUC 差异是所给两次快照之间 —— 输出带 config_diff_snapshots(快照号与两次快照的时刻,
  v1.7.0)时口径写成「WDR 快照 A → B（起 – 止）之间」、ts 取后一次快照的时刻,参数变更作根因时据此对时间;
  老输出没有这一项时写「输出里没有快照号与时刻」;参数行自带 snapshots(rc10,缩到相邻两次快照)时按行取口径;参数覆盖是此刻的状态
  (系统表里没有设置时间);新建索引的扫描次数是自统计重置以来的累计。
- 各类变更条数直接记,0 也记(回溯窗口内没有这类变更,是实测);条数为 null(没取到)记「不可用」,不当成 0。
- DDL、GUC 差异、统计 / 回收、参数覆盖(按这个先后)各取前 DEFAULT_ROWS 行直接记,其后到 DETAIL_ROW_LIMIT 行是逐行明细
  (--dims <类别名>)。
- 对象:DDL 是「模式.对象名」,统计 / 回收是「模式.表名」,GUC 差异与参数覆盖是参数名;建对象的账号、覆盖所属的
  库名 / 账号只进摘要,不当对象。数字与时刻原样照抄,不换算。解读提示(hints)不是实测,不记。
"""
from __future__ import annotations

import re
from typing import Any, Dict, List, Mapping, Sequence, Tuple

from .base import (DETAIL_ROW_LIMIT, INSTANCE, RecordError, Scope, as_detail, at_scope, finding_item, full_ts, is_blank,
                   item, looks_like_address, truncate)

SKILL = "gaussdb-changes"
DEFAULT_ROWS = 3            # 每类变更不带 --dims 时直接记前几行(统计 / 回收每行最多 10 个指标,单次记录上限 40 条)

CAT_OVERVIEW = "变更概况"
CAT_DDL = "DDL 变更"
CAT_STATS = "统计/回收更新"
CAT_GUC = "GUC 参数变化（快照区间）"
CAT_OVERRIDES = "库级/用户级参数覆盖（当前状态）"
CAT_INDEX_SCANS = "新建索引扫描次数"
UNAVAILABLE = "不可用"

COUNTS: Tuple[Tuple[str, str], ...] = (
    ("ddl_count", "DDL 条数"), ("stats_count", "统计/回收更新表数"), ("config_diff_count", "GUC 参数变化项数"),
)
STATS_TIMES = ("last_analyze", "last_autoanalyze", "last_vacuum", "last_autovacuum")
STATS_METRICS = STATS_TIMES + ("n_live_tup", "n_dead_tup", "reltuples", "relpages", "curpages", "total_bytes")
GUC_SCOPE = Scope("所给两次 WDR 快照之间（输出里没有快照号与时刻）")
OVERRIDE_SCOPE = Scope("此刻的覆盖设置（系统表里没有设置时间，不能据此判断是不是回溯窗口内设的）")
INDEX_SCOPE = Scope("此刻（自统计重置以来的累计；输出里没有检查时刻）")
# 参数差异缩到相邻两次快照(v1.7.3 rc10,common/triage/guc_narrow.py):行里带 snapshots 时按行记口径,摘要末尾注明
# 从哪一段缩来的,或没缩成的原因与可再比的一段(只写快照号、不写时刻,免得被当成变更区间);nextrec 据「可再比」给命令
SNAP_PAIR = "WDR 快照 %s → %s"
NARROWED_NOTE = "（由 %s 逐段比对缩小）"
NOT_NARROWED_NOTE = "（没缩到相邻两次快照：%s%s）"
LEFT_NOTE = "；可再比 %s"
LEFT_RE = re.compile(r"可再比 WDR 快照 (\d+) → (\d+)")


def _window(payload: Mapping[str, Any]) -> Scope:
    return Scope("近 %s 小时回溯窗口（截至检查时刻；输出里没有检查时刻）" % payload.get("hours"))


def _note(category: str, metric: str, value: Any, objects: Sequence[str], scope: Scope, extra: str = "",
          severity: int = 0) -> Dict[str, Any]:
    summary = "%s，%s：%s 的 %s = %s%s" % (scope.label, category, "、".join(objects), metric, value, extra)
    return item(SKILL, category, metric, value, objects, scope, summary, severity=severity)


def _extra(row: Mapping[str, Any], cols: Sequence[Tuple[str, str]]) -> str:
    bits = ["%s=%s" % (label, truncate(row.get(col))) for col, label in cols
            if not is_blank(row.get(col)) and not looks_like_address(row.get(col))]
    return "（%s）" % "，".join(bits) if bits else ""


def _joined(*parts: Any) -> str:
    return ".".join(str(p).strip() for p in parts if not is_blank(p))


def _rows(payload: Mapping[str, Any], key: str) -> List[Mapping[str, Any]]:
    rows = payload.get(key) or []
    if not isinstance(rows, list):
        raise RecordError("%s 的输出不是 --format json 的形状(%s 应是列表)" % (SKILL, key))
    return [r for r in rows if isinstance(r, Mapping)]


def _limited(per_row: Sequence[List[Dict[str, Any]]]) -> List[Dict[str, Any]]:
    """前 DEFAULT_ROWS 行直接记,其后到 DETAIL_ROW_LIMIT 行是逐行明细。"""
    out: List[Dict[str, Any]] = []
    for rank, items in enumerate([x for x in per_row if x][:DETAIL_ROW_LIMIT]):
        out += items if rank < DEFAULT_ROWS else as_detail(items)
    return out


def _count_items(payload: Mapping[str, Any], scope: Scope) -> List[Dict[str, Any]]:
    out = []
    for key, metric in COUNTS:
        value = payload.get(key)
        if value is None:
            out.append(_note(CAT_OVERVIEW, UNAVAILABLE, "%s没取到" % metric, [INSTANCE], scope))
        else:
            out.append(_note(CAT_OVERVIEW, metric, value, [INSTANCE], scope))
    return out


def _moment_items(payload: Mapping[str, Any], scope: Scope) -> List[Dict[str, Any]]:
    start, reset = str(payload.get("start_time") or "").strip(), str(payload.get("stats_reset") or "").strip()
    out = []
    if start:
        metric = "实例启动时刻（在回溯窗口内，期间重启过）" if payload.get("restarted_within_window") is True else "实例启动时刻"
        out.append(_note(CAT_OVERVIEW, metric, start, [INSTANCE], at_scope(start, "实例启动那一刻") or scope))
    if reset:
        out.append(_note(CAT_OVERVIEW, "统计重置时刻", reset, [INSTANCE], at_scope(reset, "统计重置那一刻") or scope))
    return out


def _skipped_items(payload: Mapping[str, Any], scope: Scope) -> List[Dict[str, Any]]:
    texts = payload.get("skipped_items") or []
    return [_note(CAT_OVERVIEW, UNAVAILABLE, str(t).strip(), [INSTANCE], scope)
            for t in (texts if isinstance(texts, list) else []) if not is_blank(t)]


def _ddl_row(row: Mapping[str, Any], scope: Scope) -> List[Dict[str, Any]]:
    obj = _joined(row.get("schema_name"), row.get("object_name")) or "未知对象"
    mtime, ctime = str(row.get("mtime") or "").strip(), str(row.get("ctime") or "").strip()
    metric, value = ("修改时刻", mtime) if mtime else ("创建时刻", ctime)
    if not value:
        return []
    extra = _extra(row, (("object_type", "类型"), ("is_primary", "主键"), ("ctime", "创建时刻"), ("creator", "账号")))
    return [_note(CAT_DDL, metric, value, [obj], at_scope(value, "DDL %s %s" % (metric, value)) or scope, extra)]


def _stats_row(row: Mapping[str, Any], scope: Scope) -> List[Dict[str, Any]]:
    obj = _joined(row.get("schema_name"), row.get("table_name")) or "未知表"
    latest = max((str(row.get(k) or "").strip() for k in STATS_TIMES), default="")
    row_scope = at_scope(latest, "最近一次统计 / 回收 %s" % latest) if latest else None
    return [_note(CAT_STATS, col, row.get(col), [obj], row_scope or scope)
            for col in STATS_METRICS if not is_blank(row.get(col))]


def _guc_scope(payload: Mapping[str, Any]) -> Scope:
    """GUC 差异的口径:输出带了两次快照的编号与时刻就写明是哪一段(变更发生在这一段里),否则照旧说没有。"""
    snaps = payload.get("config_diff_snapshots")
    if not isinstance(snaps, Mapping) or is_blank(snaps.get("begin_snap")) or is_blank(snaps.get("end_snap")):
        return GUC_SCOPE
    ids = SNAP_PAIR % (snaps.get("begin_snap"), snaps.get("end_snap"))
    begin, end = full_ts(snaps.get("begin_at")), full_ts(snaps.get("end_at"))
    if begin and end:
        return Scope("%s（%s – %s）之间" % (ids, begin, end), ts=end, begin=begin, end=end)
    return Scope("%s 之间（输出里没有这两次快照的时刻）" % ids)


def narrow_note(snaps: Any) -> str:
    """缩过的参数行跟在摘要末尾的一句;没缩过(没有 snapshots 或里面没有这两项)为空。"""
    if not isinstance(snaps, Mapping):
        return ""
    if snaps.get("narrowed_from"):
        return NARROWED_NOTE % snaps["narrowed_from"]
    if snaps.get("not_narrowed"):
        left = snaps.get("left")
        return NOT_NARROWED_NOTE % (snaps["not_narrowed"], LEFT_NOTE % left if left else "")
    return ""


def _guc_row(row: Mapping[str, Any], scope: Scope = GUC_SCOPE) -> List[Dict[str, Any]]:
    name = str(row.get("param_name") or "").strip()
    if not name or is_blank(row.get("new_val")):
        return []
    snaps = row.get("snapshots")
    own = _guc_scope({"config_diff_snapshots": snaps}) if isinstance(snaps, Mapping) else scope
    extra = _extra(row, (("old_val", "旧值"), ("unit", "单位"), ("context", "生效方式"))) + narrow_note(snaps)
    return [_note(CAT_GUC, "新值", row.get("new_val"), [name], own, extra)]


def _override_row(row: Mapping[str, Any]) -> List[Dict[str, Any]]:
    name = str(row.get("param") or "").strip()
    if not name or is_blank(row.get("value")):
        return []
    extra = _extra(row, (("scope", "作用范围"), ("kind", "类别")))
    return [_note(CAT_OVERRIDES, "覆盖值", row.get("value"), [name], OVERRIDE_SCOPE, extra)]


def _index_items(payload: Mapping[str, Any]) -> List[Dict[str, Any]]:
    usage = payload.get("new_index_scans") or {}
    out = [_note(CAT_INDEX_SCANS, "idx_scan", scans, [str(name)], INDEX_SCOPE)
           for name, scans in (usage.items() if isinstance(usage, Mapping) else []) if not is_blank(scans)]
    why = payload.get("new_index_scans_unavailable")
    return out + ([_note(CAT_INDEX_SCANS, UNAVAILABLE, str(why).strip(), [INSTANCE], INDEX_SCOPE)]
                  if not is_blank(why) else [])


def _finding_items(payload: Mapping[str, Any], scope: Scope) -> List[Dict[str, Any]]:
    found = payload.get("stale_findings") or []
    return [finding_item(f, scope, SKILL) for f in (found if isinstance(found, list) else []) if isinstance(f, Mapping)]


def convert(payload: Any) -> List[Dict[str, Any]]:
    if not isinstance(payload, Mapping) or "hours" not in payload:
        raise RecordError("%s 的输出不是 --format json 的形状(应是带 hours 的对象)" % SKILL)
    scope = _window(payload)
    out = _count_items(payload, scope) + _moment_items(payload, scope) + _skipped_items(payload, scope)
    out += _limited([_ddl_row(r, scope) for r in _rows(payload, "ddl_items")])
    # 参数差异排在统计 / 回收之前(v1.7.3 rc10):统计每表最多 10 个指标,排在后面时 record 回显只列前 12 条,参数行被挤掉
    guc_scope = _guc_scope(payload)
    out += _limited([_guc_row(r, guc_scope) for r in _rows(payload, "config_diffs")])
    out += _limited([_stats_row(r, scope) for r in _rows(payload, "stats_items")])
    out += _limited([_override_row(r) for r in _rows(payload, "db_role_overrides")])   # 没取覆盖时没有这个键
    return out + _index_items(payload) + _finding_items(payload, scope)
