"""结论包(ConclusionPack)原子落盘与「看排查过程」零连库展开。

职责:
  1. 封装一次诊断的最终交付(渲染正文、StructuredJudgment、复查锚点 recheck_targets、排查过程 trace);
  2. 原子 0600 落盘 <state_dir>/conclusions/<instance_key>/<pack_id>.json,保留近 30 份并同步 latest.json;
  3. 供 diagnose.py trace 零连库展开被排除假设、分支与知识库命中;
  4. 供 diagnose.py recheck 读取上一次复查锚点(recheck_targets)。
"""
from __future__ import annotations

import datetime as _dt
import json
import os
import pathlib
import re
import threading
from dataclasses import dataclass
from typing import Any, Dict, List, Mapping, Optional, Tuple

from .. import config as gconfig
from .corrections import Correction, matches_target, measured_targets
from .grounding import entries, root_ids
from .ledger import EvidenceLedger
from .schema import FollowupItem, StructuredJudgment

CONCLUSIONS_DIR = "conclusions"
MAX_CONCLUSION_FILES = 30
_SAFE_RE = re.compile(r"[^A-Za-z0-9_.-]+")


def _slug(raw: str) -> str:
    cleaned = _SAFE_RE.sub("-", str(raw or "").strip()).strip("-.")
    return cleaned or "default"


@dataclass(frozen=True)
class ConclusionPack:
    pack_id: str
    instance_key: str
    created_at: str
    env_summary: str
    eval_window: Dict[str, Any]
    status: str
    rendered_markdown: str
    ledger_id: str
    judgment: Optional[StructuredJudgment] = None
    recheck_targets: Tuple[FollowupItem, ...] = ()
    degraded: bool = False
    degrade_reason: str = ""
    corrections: Tuple[Correction, ...] = ()
    connection_basis: str = ""
    ranked_sqls: Tuple[Dict[str, Any], ...] = ()

    def to_dict(self) -> Dict[str, Any]:
        return {
            "pack_id": self.pack_id,
            "instance_key": self.instance_key,
            "created_at": self.created_at,
            "env_summary": self.env_summary,
            "eval_window": dict(self.eval_window),
            "status": self.status,
            "rendered_markdown": self.rendered_markdown,
            "ledger_id": self.ledger_id,
            "connection_basis": self.connection_basis,
            "judgment": self.judgment.to_dict() if self.judgment else None,
            "recheck_targets": [f.to_dict() for f in self.recheck_targets],
            "degraded": self.degraded,
            "degrade_reason": self.degrade_reason,
            "corrections": [c.to_dict() for c in self.corrections],
            "ranked_sqls": [dict(r) for r in self.ranked_sqls],
        }

    @classmethod
    def from_dict(cls, data: Mapping[str, Any]) -> "ConclusionPack":
        j_raw = data.get("judgment")
        targets = tuple(
            FollowupItem.from_dict(x) for x in (data.get("recheck_targets") or ())
            if isinstance(x, Mapping)
        )
        ranked = tuple(
            dict(x) for x in (data.get("ranked_sqls") or ())
            if isinstance(x, Mapping)
        )
        return cls(
            pack_id=str(data.get("pack_id") or "").strip(),
            instance_key=str(data.get("instance_key") or "default").strip(),
            created_at=str(data.get("created_at") or "").strip(),
            env_summary=str(data.get("env_summary") or "").strip(),
            eval_window=dict(data.get("eval_window") or {}),
            status=str(data.get("status") or "inconclusive").strip(),
            rendered_markdown=str(data.get("rendered_markdown") or ""),
            ledger_id=str(data.get("ledger_id") or "").strip(),
            connection_basis=str(data.get("connection_basis") or ""),
            judgment=StructuredJudgment.from_dict(j_raw) if isinstance(j_raw, Mapping) else None,
            recheck_targets=targets,
            degraded=bool(data.get("degraded", False)),
            degrade_reason=str(data.get("degrade_reason") or "").strip(),
            corrections=tuple(Correction.from_dict(x) for x in (data.get("corrections") or ()) if isinstance(x, Mapping)),
            ranked_sqls=ranked,
        )


def _derive_recheck_targets(
    ledger: EvidenceLedger,
    judgment: Optional[StructuredJudgment],
) -> Tuple[FollowupItem, ...]:
    ids = ({eid for root in judgment.confirmed_root_causes() for eid in root_ids(root)}
           if judgment and judgment.status in ("confirmed", "potential") else set(ledger.measured_confirmed_ids()))
    measured = measured_targets(entries((it.id for it in ledger.items if it.id in ids), ledger))
    if judgment and judgment.followups:
        chosen = [target for target in judgment.followups if any(matches_target(target, actual) for actual in measured)]
        return tuple(chosen[:3])
    return tuple(measured[:2])


def _connection_basis(ledger: EvidenceLedger) -> str:
    """仅保留同条连接构成实测中的计数与上限，不保存应用名或查询原文。"""
    for item in ledger.items:
        if (item.source != "triage.conn_mix" or item.metric != "connections_total"
                or not item.confirmed or item.kind != "measured" or type(item.value) is not int):
            continue
        head = item.summary.split("，按状态", 1)[0]
        pair = re.fullmatch(r"此刻客户端连接共 (\d+) 个（不含内核后台线程），连接使用率 [0-9.]+%（(\d+) / max_connections = ([1-9]\d*)）", head)
        if (pair and pair[1] == pair[2] == str(item.value) and re.fullmatch(r"E[0-9]+", item.id)):
            state = "未达到上限" if item.value < int(pair[3]) else "达到或超过上限"
            return f"[{item.id}] 当次采样客户端连接 {pair[1]}/{pair[3]}（不含内核后台线程），{state}。不代表应用连接池或其他时刻的用量。"
    return ""


_RANKED_SOURCES = frozenset({"triage.sql_delta", "triage.sql_window_current"})
_RANKED_CATEGORY = "Top SQL（时段增量）"
_RANKED_SQL_ID_RE = re.compile(r"^(?:(?:unique_)?sql_id\s*[=:：]\s*|sql\s+)?(-?\d+)$", re.I)
_TOPSQL_NOTE_METRICS = frozenset({"口径", "窗口提示", "reset", "未列入的系统 SQL 合计耗时(s)"})


def _extract_ranked_sql_id(objects: Tuple[str, ...]) -> str:
    for obj in objects:
        m = _RANKED_SQL_ID_RE.fullmatch(str(obj or "").strip())
        if m:
            return m.group(1)
    return ""


def _derive_ranked_sqls(ledger: EvidenceLedger) -> Tuple[Dict[str, Any], ...]:
    """从台账提取有序的重点 SQL 排行条目(供追问「第三条为什么慢」时按原榜精确定位 sql_id)。"""
    order: List[str] = []
    chosen: Dict[str, Dict[str, Any]] = {}
    for item in ledger.items:
        if not item.confirmed or item.kind != "measured":
            continue
        is_triage = item.source in _RANKED_SOURCES
        is_topsql = item.category == _RANKED_CATEGORY and item.metric not in _TOPSQL_NOTE_METRICS
        if not (is_triage or is_topsql):
            continue
        sql_id = _extract_ranked_sql_id(item.objects)
        if not sql_id:
            continue
        entry = {
            "sql_id": sql_id,
            "source": item.source,
            "summary": item.summary,
            "value": item.value,
        }
        if sql_id not in chosen:
            order.append(sql_id)
            chosen[sql_id] = entry
        elif is_topsql and item.metric == "total_sec" and chosen[sql_id].get("source") == item.source:
            chosen[sql_id] = entry
    return tuple({"rank": idx, **chosen[sid]} for idx, sid in enumerate(order[:10], 1))


def build_pack(
    ledger: EvidenceLedger,
    rendered_markdown: str,
    *,
    judgment: Optional[StructuredJudgment] = None,
    degraded: bool = False,
    degrade_reason: str = "",
    corrections: Tuple[Correction, ...] = (),
) -> ConclusionPack:
    now_iso = _dt.datetime.now().strftime("%Y-%m-%d %H:%M:%S")
    pid = _dt.datetime.now().strftime("C-%Y%m%d-%H%M%S")
    status = "inconclusive" if degraded else (judgment.status if judgment else "inconclusive")
    return ConclusionPack(
        pack_id=pid,
        instance_key=ledger.instance_key or "default",
        created_at=now_iso,
        env_summary=ledger.env_summary,
        eval_window=dict(ledger.eval_window),
        status=status,
        rendered_markdown=rendered_markdown,
        ledger_id=ledger.ledger_id,
        connection_basis=_connection_basis(ledger),
        judgment=judgment,
        recheck_targets=_derive_recheck_targets(ledger, judgment),
        degraded=degraded,
        degrade_reason=degrade_reason,
        corrections=corrections,
        ranked_sqls=_derive_ranked_sqls(ledger),
    )


def _conclusions_dir(instance_key: str) -> pathlib.Path:
    return gconfig.state_dir() / CONCLUSIONS_DIR / _slug(instance_key)


def _atomic_write_json(path: pathlib.Path, payload: Mapping[str, Any]) -> pathlib.Path:
    from .. import io_util
    return io_util.atomic_write_0600(path, json.dumps(payload, ensure_ascii=False, indent=2) + "\n")


def save_pack(pack: ConclusionPack) -> pathlib.Path:
    """原子 0600 落盘结论包并同步 latest.json,保留最近 30 份。"""
    root = _conclusions_dir(pack.instance_key)
    data = pack.to_dict()
    path = _atomic_write_json(root / ("%s.json" % _slug(pack.pack_id or "pack")), data)
    _atomic_write_json(root / "latest.json", data)
    files = sorted(
        (p for p in root.glob("*.json") if p.name != "latest.json"),
        key=lambda p: p.stat().st_mtime,
        reverse=True,
    )
    for old in files[MAX_CONCLUSION_FILES:]:
        try:
            old.unlink()
        except OSError:
            pass
    return path


def load_latest(instance_key: str) -> Optional[ConclusionPack]:
    path = _conclusions_dir(instance_key) / "latest.json"
    try:
        raw = json.loads(path.read_text(encoding="utf-8"))
    except (FileNotFoundError, OSError, UnicodeDecodeError, ValueError):
        return None
    if not isinstance(raw, dict):
        return None
    return ConclusionPack.from_dict(raw)


def render_trace(pack: ConclusionPack) -> str:
    """零连库展开上一次诊断的排查过程(被排除假设、分支查证、知识库命中与降级记录)。"""
    lines: List[str] = [
        "## 排查过程回放（%s ｜ %s）" % (pack.pack_id, pack.created_at),
        "- **实例**：%s ｜ **结论状态**：%s%s"
        % (pack.env_summary or pack.instance_key, pack.status, "（已降级）" if pack.degraded else ""),
    ]
    if pack.connection_basis:
        lines.append("- **连接水位复核**：" + pack.connection_basis)
    if pack.degrade_reason:
        lines.append("- **降级原因**：%s" % pack.degrade_reason)

    trace = pack.judgment.investigation_trace if pack.judgment else None
    if trace is not None:
        if trace.triage_summary:
            lines.append("- **首诊概况**：%s" % trace.triage_summary)
        if trace.branches_run:
            lines.append("- **执行分支**：%s" % "、".join(trace.branches_run))
        if trace.excluded:
            lines.append("")
            lines.append("### 已排除假设")
            for ex in trace.excluded:
                ev = ("（依据 %s）" % ex.evidence_id) if ex.evidence_id else ""
                lines.append("- %s%s：%s" % (ex.hypothesis, ev, ex.reason))
        if trace.kb_hits:
            lines.append("- **知识库检索命中**：%s" % "、".join(trace.kb_hits))
        if trace.skipped_items:
            lines.append("- **单项降级跳过**：%s" % "；".join(trace.skipped_items))
        if trace.timing_ms > 0:
            lines.append("- **排查总耗时**：%.1fs" % (trace.timing_ms / 1000.0))
    else:
        lines.append("- 本次结论包未记录额外排查过程明细。")

    if pack.recheck_targets:
        lines.append("")
        lines.append("### 复查锚点")
        for rt in pack.recheck_targets:
            baseline = ("（原基线 %s=%s）" % (rt.baseline_metric, rt.baseline_value)
                        if rt.baseline_metric and rt.baseline_value is not None else "")
            lines.append("- [%s] 目标=%s%s" % (rt.kind, rt.target, baseline))

    return "\n".join(lines).rstrip() + "\n"
