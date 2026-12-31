"""诊断写作素材的已核实实测明细表（纯 Python，仅作用于诊断档，巡检档不启用）。

从已核实台账（kind == "measured" and confirmed）中提取与当前诊断 SQL / 对象相关的三类结构化表格：
  1. SQL 逐次执行表（执行历史明细 / statement_history 白名单实测）；
  2. SQL 计划关键算子表（关键算子 / 计划节点，连同算子上的表对象一并释放，防止误入「正文禁提」）；
  3. Top N 重点 SQL 排行表（当台账存在 >= 2 条与本次诊断相关的重点 SQL 排行读数时）。

总输出受 MAX_SECTION_BYTES（~4 KiB）硬上限保护，绝不挤占 STDOUT_BUDGET_BYTES（30 KiB）。
"""
from __future__ import annotations

import re
from typing import Dict, Iterable, List, Optional, Sequence, Set, Tuple

from . import readings
from .ledger import EvidenceItem, EvidenceLedger
from .schema import StructuredJudgment

SECTION_TITLE = "### 已核实实测明细表（正文请保留表格原值与单位，在段落中解读因果与缺口）"
TABLE_RULE = "- 保留上方「已核实实测明细表」的原值与单位，不要删行或把未知项写成 0，在自然段落中讲透差异、反证、缺口与复验。"
MAX_SECTION_BYTES = 4096
MAX_EXEC_ROWS = 5
MAX_NODE_ROWS = 8
MAX_RANK_ROWS = 5

_PID_OBJ_RE = re.compile(r"^(?:pid|session_?id|会话号?|进程号)\s*[=:：]?\s*\d+$", re.I)
_LABELED_SQL_ID_RE = re.compile(r"(?:unique_query_id|unique_sql_id|sql_id)\s*[=:：]\s*(-?\d+)", re.I)
_WORD_SQL_ID_RE = re.compile(r"(?:\bSQL\s+|语句\s*)(-?\d{4,})", re.I)
_BARE_INT_RE = re.compile(r"^-?\d{4,}$")
_SQL_SOURCES = (
    "triage.sql_delta", "triage.sql_window_current", "triage.top_sql", "triage.running_sql",
    "triage.cpu_sessions", "sqltune", "explain", "topsql", "slowsql", "wdr",
)
_RANKED_SOURCES = frozenset({"triage.sql_delta", "triage.sql_window_current"})
_TOPSQL_CATEGORY = "Top SQL（时段增量）"
_TOPSQL_NOTE_METRICS = frozenset({"口径", "窗口提示", "reset", "未列入的系统 SQL 合计耗时(s)"})
_RANKING_QUERY_RE = re.compile(
    r"top\s*sql|排行|排名|榜单|前\s*[0-9一二三四五六七八九十]+|最慢.{0,6}sql|耗时最[高长]|哪些\s*sql",
    re.I,
)
_PAREN_BLOCK_RE = re.compile(r"（([^（）]*(?:（[^（）]*）[^（）]*)*)）\s*$")
_ROW_TEXT_RE = re.compile(r"（整行：(.*?)）(?:$|（)")
_METRIC_QUAL_RE = re.compile(r"^(.+?)（([^（）]+)）$")


def _cell(value: object, missing: str = "未采集", max_len: int = 120) -> str:
    text = " ".join(str(value if value is not None else "").split()).strip()
    if not text:
        return missing
    text = text.replace("|", "｜")
    return text if len(text) <= max_len else text[:max_len] + "…"


def _is_verified(item: EvidenceItem) -> bool:
    return item.kind == "measured" and item.confirmed


def _is_sql_source(source: str) -> bool:
    low = str(source or "").lower()
    return any(tok in low for tok in _SQL_SOURCES)


def _extract_sql_ids_from_text(text: str) -> List[str]:
    out: List[str] = []
    for rx in (_LABELED_SQL_ID_RE, _WORD_SQL_ID_RE):
        for m in rx.finditer(str(text or "")):
            sid = m.group(1)
            if sid and sid != "0" and sid not in out:
                out.append(sid)
    return out


def _item_sql_ids(item: EvidenceItem) -> List[str]:
    out: List[str] = []
    allow_bare = _is_sql_source(item.source) or item.category in (
        "执行历史明细", "关键算子", "执行计划", "执行计划（SQL 历史）", _TOPSQL_CATEGORY,
    )
    for obj in item.objects:
        token = str(obj or "").strip()
        if not token or _PID_OBJ_RE.fullmatch(token):
            continue
        found = _extract_sql_ids_from_text(token)
        if found:
            for sid in found:
                if sid not in out:
                    out.append(sid)
        elif allow_bare and _BARE_INT_RE.fullmatch(token) and token != "0":
            if token not in out:
                out.append(token)
    for sid in _extract_sql_ids_from_text(item.summary):
        if sid not in out:
            out.append(sid)
    return out


def _active_sql_ids(ledger: EvidenceLedger, judgment: StructuredJudgment, cited_ids: Set[str]) -> Set[str]:
    sql_ids: Set[str] = set()
    by_id = ledger.by_id()

    def _add_from_text(text: str, allow_bare: bool = False) -> None:
        for sid in _extract_sql_ids_from_text(text):
            sql_ids.add(sid)
        if allow_bare:
            for part in re.split(r"[/、，,|\s]+", str(text or "")):
                p = part.strip()
                if p and not _PID_OBJ_RE.fullmatch(p) and _BARE_INT_RE.fullmatch(p) and p != "0":
                    sql_ids.add(p)

    for rc in judgment.confirmed_root_causes():
        _add_from_text(rc.primary_object, allow_bare=True)
        for eid in (*rc.evidence_ids, *rc.confirm_check.all_ids()):
            if eid in by_id:
                sql_ids.update(_item_sql_ids(by_id[eid]))
    for act in judgment.actions:
        _add_from_text(act.target, allow_bare=True)
        for eid in act.evidence_ids:
            if eid in by_id:
                sql_ids.update(_item_sql_ids(by_id[eid]))
    for eid in cited_ids:
        if eid in by_id:
            sql_ids.update(_item_sql_ids(by_id[eid]))

    if judgment.status == "inconclusive":
        inc = judgment.inconclusive
        if inc:
            for txt in (inc.confirmed_so_far, inc.missing_evidence, inc.next_step):
                _add_from_text(txt)
        _add_from_text(ledger.query_text)
        if not sql_ids:
            for it in ledger.items:
                if _is_verified(it) and it.category in ("执行历史明细", "关键算子"):
                    sql_ids.update(_item_sql_ids(it))
    return sql_ids


def _parse_kv_tail(summary: str) -> Dict[str, str]:
    """解析摘要末尾全角括号里的「键=值，键=值」结构化字段（保留值中括号与空格）。"""
    m = _PAREN_BLOCK_RE.search(str(summary or "").strip())
    if not m:
        return {}
    body = m.group(1)
    out: Dict[str, str] = {}
    for seg in body.split("，"):
        key, sep, val = seg.partition("=")
        if sep and key.strip():
            out[key.strip()] = val.strip()
        elif out:
            # 值内部含全角逗号时拼回上一字段
            last_k = next(reversed(out))
            out[last_k] = out[last_k] + "，" + seg
    return out


def _parse_wl_row(item: EvidenceItem) -> Dict[str, str]:
    """解析白名单条目摘要里的「整行：col=val，...」字段，并补上条目自身的 metric=value。"""
    fields: Dict[str, str] = {}
    m = _ROW_TEXT_RE.search(str(item.summary or ""))
    if m:
        for seg in m.group(1).split("，"):
            k, sep, v = seg.partition("=")
            if sep and k.strip():
                fields[k.strip().lower()] = v.strip()
    if item.metric and item.metric not in ("取数概况", "行") and item.value is not None:
        fields.setdefault(item.metric.lower(), str(item.value))
    return fields


def _execution_table(
    ledger: EvidenceLedger,
    active_sqls: Set[str],
    *,
    fallback_all: bool,
) -> Tuple[List[str], Set[str]]:
    """表 1：SQL 逐次执行表（执行历史明细优先，其次 statement_history 白名单实测）。"""
    exec_rows: List[Tuple[List[str], Set[str]]] = []
    seen_keys: Set[Tuple[str, str]] = set()
    for it in ledger.items:
        if not _is_verified(it) or it.category != "执行历史明细" or it.metric != "单次执行":
            continue
        sids = _item_sql_ids(it)
        if active_sqls and not (set(sids) & active_sqls):
            continue
        if not active_sqls and not fallback_all:
            continue
        kv = _parse_kv_tail(it.summary)
        start = kv.get("开始") or it.ts or "未采集"
        sid = sids[0] if sids else ""
        dedupe = (sid, start)
        if dedupe in seen_keys:
            continue
        seen_keys.add(dedupe)
        elapsed = kv.get("墙钟", "").removesuffix(" ms").strip()
        db_time = kv.get("db_time", "").removesuffix(" ms").strip()
        ret_rows = kv.get("返回", "").removesuffix(" 行").strip()
        plan_ref = kv.get("计划口径") or "未采集"
        notes: List[str] = []
        for k in ("CPU", "IO", "锁等", "入选", "缺口"):
            if kv.get(k):
                notes.append(f"{k}:{kv[k]}")
        row = [
            _cell(start, max_len=40),
            _cell(kv.get("库"), missing="未采集", max_len=24),
            _cell(elapsed, missing="未采集", max_len=20),
            _cell(db_time, missing="未采集", max_len=20),
            _cell(ret_rows, missing="未采集", max_len=16),
            _cell(plan_ref, missing="未采集", max_len=24),
            _cell("；".join(notes), missing="—", max_len=96),
        ]
        exec_rows.append((row, {it.id}))
        if len(exec_rows) >= MAX_EXEC_ROWS:
            break

    if exec_rows:
        header = "| 开始时间 | 库 | 墙钟(ms) | db_time(ms) | 返回行 | 计划口径 | 关键说明/缺口 |"
        sep = "| --- | --- | --- | --- | --- | --- | --- |"
        lines = ["#### SQL 逐次执行表（实测）", header, sep]
        released: Set[str] = set()
        for row, ids in exec_rows:
            lines.append("| " + " | ".join(row) + " |")
            released |= ids
        return lines, released

    # 回退：白名单 statement_history 实测行（同一执行按 unique_query_id + start_time + session_id 合并）
    grouped: Dict[Tuple[str, str, str], Dict[str, str]] = {}
    group_ids: Dict[Tuple[str, str, str], Set[str]] = {}
    group_order: List[Tuple[str, str, str]] = []
    for it in ledger.items:
        if not _is_verified(it) or not readings.is_wl(it) or it.metric == readings.WL_OVERVIEW:
            continue
        fields = _parse_wl_row(it)
        uid = fields.get("unique_query_id", "").strip()
        if not uid or not any(k in fields for k in ("db_time", "start_time", "cpu_time", "lock_wait_time")):
            continue
        if active_sqls and uid not in active_sqls:
            continue
        if not active_sqls and not fallback_all:
            continue
        gkey = (uid, fields.get("start_time", it.ts), fields.get("session_id", ""))
        if gkey not in grouped:
            grouped[gkey] = dict(fields)
            group_ids[gkey] = {it.id}
            group_order.append(gkey)
        else:
            grouped[gkey].update({k: v for k, v in fields.items() if v and k not in grouped[gkey]})
            group_ids[gkey].add(it.id)

    if not group_order:
        return [], set()

    header = "| 开始时间 | 库 | db_time(μs) | cpu_time(μs) | data_io(μs) | lock_wait(μs) | 块读/命中 | 返回行 |"
    sep = "| --- | --- | --- | --- | --- | --- | --- | --- |"
    lines = ["#### SQL 逐次执行表（statement_history 实测）", header, sep]
    released = set()
    for gkey in group_order[:MAX_EXEC_ROWS]:
        f = grouped[gkey]
        blk_f, blk_h = f.get("n_blocks_fetched", ""), f.get("n_blocks_hit", "")
        blk = f"{blk_f}/{blk_h}" if (blk_f or blk_h) else "未采集"
        row = [
            _cell(f.get("start_time") or gkey[1], max_len=40),
            _cell(f.get("db_name"), max_len=24),
            _cell(f.get("db_time"), max_len=20),
            _cell(f.get("cpu_time"), max_len=20),
            _cell(f.get("data_io_time"), max_len=20),
            _cell(f.get("lock_wait_time"), max_len=20),
            _cell(blk, max_len=24),
            _cell(f.get("n_returned_rows"), max_len=16),
        ]
        lines.append("| " + " | ".join(row) + " |")
        released |= group_ids[gkey]
    return lines, released


def _plan_anchor_keys(ledger: EvidenceLedger, active_sqls: Set[str], cited_ids: Set[str]) -> Set[Tuple[str, str]]:
    """活跃 SQL 对应的 explain / sqltune 来源与时间戳锚点，用于关联同一次产出的「计划节点」明细。"""
    anchors: Set[Tuple[str, str]] = set()
    for it in ledger.items:
        if not _is_verified(it):
            continue
        if it.category not in ("执行计划", "执行计划（SQL 历史）", "关键算子"):
            continue
        sids = set(_item_sql_ids(it))
        if it.id in cited_ids or (active_sqls and sids & active_sqls):
            anchors.add((it.source, it.ts))
    return anchors


def _operator_table(
    ledger: EvidenceLedger,
    active_sqls: Set[str],
    cited_ids: Set[str],
    *,
    fallback_all: bool,
) -> Tuple[List[str], Set[str]]:
    """表 2：SQL 计划关键算子表（合并「关键算子」与「计划节点」，并释放同计划所有节点 ID）。"""
    anchors = _plan_anchor_keys(ledger, active_sqls, cited_ids)
    rows: List[Tuple[Tuple[str, str], List[str]]] = []
    seen_op_obj: Set[Tuple[str, str]] = set()
    released: Set[str] = set()

    for it in ledger.items:
        if not _is_verified(it) or it.category != "关键算子":
            continue
        sids = set(_item_sql_ids(it))
        matched = (
            it.id in cited_ids
            or bool(active_sqls and (sids & active_sqls))
            or ((it.source, it.ts) in anchors)
            or (fallback_all and not active_sqls)
        )
        if not matched:
            continue
        anchors.add((it.source, it.ts))
        released.add(it.id)
        kv = _parse_kv_tail(it.summary)
        op = kv.get("算子") or "未采集"
        obj = kv.get("对象") or (it.objects[-1] if len(it.objects) > 1 else "—")
        idx_name = kv.get("索引", "")
        obj_cell = f"{obj} ({idx_name})" if idx_name and obj != "—" else obj
        est = kv.get("估算行") or "未采集"
        actual_rows = kv.get("实际行") or "未记录(估算)"
        loops = kv.get("loops") or "未记录(估算)"
        span = kv.get("首..末耗时", "").removesuffix(" ms").strip()
        if not span:
            span = f"代价 {kv['总代价']}" if kv.get("总代价") else "未记录(估算)"
        conds = kv.get("关键条件") or "—"
        key = (op.lower(), obj.lower())
        if key not in seen_op_obj and len(rows) < MAX_NODE_ROWS:
            seen_op_obj.add(key)
            rows.append((key, [
                _cell(op, max_len=28),
                _cell(obj_cell, missing="—", max_len=40),
                _cell(est, max_len=14),
                _cell(actual_rows, missing="未记录(估算)", max_len=16),
                _cell(loops, missing="未记录(估算)", max_len=14),
                _cell(span, missing="未记录(估算)", max_len=22),
                _cell(conds, missing="—", max_len=120),
            ]))

    # 收集同计划的「计划节点」逐行明细（--dims 计划节点）：释放其 ID 并补充尚未列出的节点
    node_groups: Dict[Tuple[str, str, str, str], Dict[str, str]] = {}
    node_order: List[Tuple[str, str, str, str]] = []
    for it in ledger.items:
        if not _is_verified(it) or it.category not in ("计划节点", "计划节点（SQL 历史）"):
            continue
        if not (it.id in cited_ids or (it.source, it.ts) in anchors):
            continue
        released.add(it.id)
        m = _METRIC_QUAL_RE.match(str(it.metric or ""))
        base_metric = m.group(1).strip() if m else str(it.metric or "").strip()
        op = m.group(2).strip() if m else ""
        obj = it.objects[0] if it.objects else op
        gkey = (it.source, it.ts, op, obj)
        if gkey not in node_groups:
            node_groups[gkey] = {"算子": op or obj, "对象": obj if obj != op else "—"}
            node_order.append(gkey)
        node_groups[gkey][base_metric] = str(it.value)

    for gkey in node_order:
        if len(rows) >= MAX_NODE_ROWS:
            break
        info = node_groups[gkey]
        op, obj = info.get("算子", ""), info.get("对象", "—")
        key = (op.lower(), obj.lower())
        if key in seen_op_obj:
            continue
        seen_op_obj.add(key)
        span = info.get("首..末耗时(ms)") or info.get("实际耗时(ms)") or "未记录(估算)"
        rows.append((key, [
            _cell(op, max_len=28),
            _cell(obj, missing="—", max_len=40),
            _cell(info.get("估算行数"), max_len=14),
            _cell(info.get("实际行数"), missing="未记录(估算)", max_len=16),
            _cell(info.get("loops"), missing="未记录(估算)", max_len=14),
            _cell(span, missing="未记录(估算)", max_len=22),
            _cell(info.get("关键条件"), missing="—", max_len=120),
        ]))

    if not rows:
        return [], set()

    header = "| 算子 | 对象 | 估算行 | 实际行 | loops | 首..末耗时(ms) | 关键条件 |"
    sep = "| --- | --- | --- | --- | --- | --- | --- |"
    lines = ["#### SQL 计划关键算子表（实测）", header, sep]
    for _, row in rows:
        lines.append("| " + " | ".join(row) + " |")
    return lines, released


def _ranking_table(
    ledger: EvidenceLedger,
    judgment: StructuredJudgment,
    cited_ids: Set[str],
) -> Tuple[List[str], Set[str]]:
    """表 3：Top N 重点 SQL 排行表（仅在存在 >= 2 条且与本次诊断相关时输出）。"""
    order: List[str] = []
    primary: Dict[str, EvidenceItem] = {}
    ids_by_sql: Dict[str, Set[str]] = {}
    for it in ledger.items:
        if not _is_verified(it):
            continue
        is_triage = it.source in _RANKED_SOURCES
        is_topsql = it.category == _TOPSQL_CATEGORY and it.metric not in _TOPSQL_NOTE_METRICS
        if not (is_triage or is_topsql):
            continue
        sids = _item_sql_ids(it)
        if not sids:
            continue
        sid = sids[0]
        if sid not in primary:
            order.append(sid)
            primary[sid] = it
            ids_by_sql[sid] = {it.id}
        else:
            ids_by_sql[sid].add(it.id)
            if is_topsql and it.metric == "total_sec" and primary[sid].source == it.source:
                primary[sid] = it

    if len(order) < 2:
        return [], set()

    cited_ranked = [sid for sid in order if ids_by_sql[sid] & cited_ids]
    query_asks_rank = bool(_RANKING_QUERY_RE.search(ledger.query_text or ""))
    relevant = (
        len(cited_ranked) >= 2
        or query_asks_rank
        or (judgment.status == "inconclusive" and len(cited_ranked) >= 1)
    )
    if not relevant:
        return [], set()

    header = "| 排名 | sql_id | 指标 | 实测摘要 |"
    sep = "| --- | --- | --- | --- |"
    lines = ["#### Top N 重点 SQL 排行表（实测）", header, sep]
    released: Set[str] = set()
    for rank, sid in enumerate(order[:MAX_RANK_ROWS], 1):
        it = primary[sid]
        val_text = f"{it.metric}={it.value}" if it.value is not None and it.metric else (
            str(it.value) if it.value is not None else "—"
        )
        lines.append("| " + " | ".join((
            str(rank),
            _cell(sid, max_len=24),
            _cell(val_text, missing="—", max_len=32),
            _cell(it.summary, missing="—", max_len=140),
        )) + " |")
        released |= ids_by_sql[sid]
    return lines, released


def _utf8_bytes(lines: Sequence[str]) -> int:
    return sum(len(line.encode("utf-8")) + 1 for line in lines)


def _fit_block(block: Sequence[str], remaining: int) -> List[str]:
    """按整行裁剪表格，绝不在表行中间截断；至少保留标题+表头+1行数据才输出。"""
    if _utf8_bytes(block) <= remaining:
        return list(block)
    if len(block) < 4:
        return []
    head = list(block[:3])
    if _utf8_bytes(head) >= remaining:
        return []
    kept = list(head)
    used = _utf8_bytes(kept)
    for row in block[3:]:
        cost = len(row.encode("utf-8")) + 1
        if used + cost > remaining:
            break
        kept.append(row)
        used += cost
    return kept if len(kept) >= 4 else []


def build_sections(
    ledger: EvidenceLedger,
    judgment: StructuredJudgment,
    cited_ids: Iterable[str],
) -> Tuple[List[str], Set[str]]:
    """构造诊断档已核实实测明细表区块，返回 (lines, released_ids)。巡检档一律返回空。"""
    if ledger.is_inspect:
        return [], set()

    cited = set(cited_ids)
    active_sqls = _active_sql_ids(ledger, judgment, cited)
    fallback_all = judgment.status == "inconclusive"

    candidates = (
        _execution_table(ledger, active_sqls, fallback_all=fallback_all),
        _operator_table(ledger, active_sqls, cited, fallback_all=fallback_all),
        _ranking_table(ledger, judgment, cited),
    )

    out: List[str] = ["", SECTION_TITLE]
    used = _utf8_bytes(out)
    released: Set[str] = set()
    added_any = False

    for block, ids in candidates:
        if not block:
            continue
        spacer = [""] if added_any else []
        remaining = MAX_SECTION_BYTES - used - _utf8_bytes(spacer)
        fitted = _fit_block(block, remaining)
        if not fitted:
            continue
        out.extend(spacer)
        out.extend(fitted)
        used += _utf8_bytes(spacer) + _utf8_bytes(fitted)
        released |= ids
        added_any = True

    if not added_any:
        return [], set()
    return out, released
