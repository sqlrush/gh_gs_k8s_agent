"""首诊的知识库检索素材:从首诊实测抽特征词、拼检索用的话、把检索结果整理成首诊包的 kb_hits。

1.7.0 从 pack.py 拆出(pack.py 逼近 800 行上限),函数体与 1.6.2 一致;pack.py 里保留旧的私有名指向这里。
新增的只有 kb_text 的画像分支:巡检常常没有原话,特征词检索从「原话为空时的回退」转为正式路径,
画像给的特征词(common/inspect/profile.Profile.kb_terms)与首诊实测特征词一起拿去检索。
"""
from __future__ import annotations

from typing import TYPE_CHECKING, Any, Dict, List, Optional, Sequence, Tuple

from ..kb import query as kbquery
from .candidates import case_action_material, kb_action_conditions, runbook_action_material
from .dispatch import _SYS_OBJ_PREFIXES, _extract_sql_objects

if TYPE_CHECKING:
    from . import changes as tchanges
    from . import sql_delta as tsql
    from . import time_model as tmodel
    from .lock_chain import LockChainSummary

DEFAULT_TEXT = "数据库 性能 慢 阻塞"


def hits_from_result(res: kbquery.QueryResult, kb_dir=None) -> Dict[str, List[Dict[str, Any]]]:
    out: Dict[str, List[Dict[str, Any]]] = {"precedents": [], "rules": [], "runbooks": [], "defects": [], "docs": []}
    if not res.status.attached or not res.items:
        return out
    item = res.items[0]
    out["precedents"] = [case_action_material(c) for c in item.cases[:3]]
    for cl in item.clauses:
        out["rules"].append({"id": cl.short_id, "title": cl.title, "score": cl.score,
                             **kb_action_conditions(cl), **kbquery.rule_metadata(cl)})
    for r in item.typed:
        if r.kind == "runbook":
            out["runbooks"].append({"id": r.short_id, "title": r.title, "score": r.score, **runbook_action_material(r, kb_dir)})
        elif r.kind == "defect":
            out["defects"].append({"id": r.short_id, "title": r.title, "verdict": r.meta.get("_applies", ""), "score": r.score})
        elif r.kind == "product":
            out["docs"].append({"id": r.short_id, "title": r.title, "score": r.score})
    return out


def _lock_features(locks: "LockChainSummary") -> Tuple[List[str], List[str]]:
    signals = ["锁阻塞"] if locks.root_sessions or locks.has_cycle else []
    objects = []
    if locks.has_cycle:
        signals.append("死锁")
    for root in locks.root_sessions[:2]:
        state = str(root.get("state") or "").strip().lower()
        if state:
            signals.append(state)
            if state == "idle in transaction":
                signals.append("空闲事务")
            elif state == "active":
                signals.append("活跃事务")
        app = str(root.get("app_name") or "").strip()
        if app and app != "-":
            objects.append(app)
        objects.extend(_extract_sql_objects(str(root.get("query") or "")))
    return list(dict.fromkeys(signals)), list(dict.fromkeys(objects))


def extract_features(
    tm: tmodel.TimeModelSummary,
    locks: "LockChainSummary",
    sqls: Sequence[tsql.SqlDeltaItem],
    chg: Optional[tchanges.ChangesReport],
) -> Dict[str, Any]:
    """从首诊实测证据抽取结构化特征(主等待类、阻塞链、根会话状态、涉及对象、等待事件)。"""
    signals, objects = _lock_features(locks)
    wait_events: List[str] = []

    def _add(dst: List[str], val: str) -> None:
        v = str(val or "").strip()
        if v and v not in dst:
            dst.append(v)

    dom = tm.dominant_wait_class if tm.dominant_wait_class and tm.dominant_wait_class != "OTHER" else ""
    onset = tm.onset_shape if tm.onset_shape and tm.onset_shape != "unknown" else ""

    for ev in tm.top_events[:3]:
        ev_name = str(ev.get("event") or "").strip()
        if ev_name and not ev_name.startswith("Lock/realtime"):
            _add(wait_events, ev_name)

    biz_sqls = [s for s in sqls if not s.is_maintenance]
    for s in biz_sqls[:2]:
        if s.plan_drifted:
            _add(signals, "计划跳变")
        for obj in _extract_sql_objects(s.query_sample):
            _add(objects, obj)

    if chg and chg.ddl_items:
        for row in chg.ddl_items[:3]:
            obj = ".".join(p for p in (row.get("schema_name"), row.get("object_name")) if p)
            if obj and not obj.lower().startswith(_SYS_OBJ_PREFIXES):
                _add(objects, obj)

    return {
        "dominant_wait_class": dom,
        "onset_shape": onset,
        "signals": tuple(signals),
        "wait_events": tuple(wait_events),
        "objects": tuple(objects),
    }


def kb_text(query_text, features, kb_terms=None):
    """拿去检索知识库的话。没有画像(kb_terms 为 None)时与 1.6.2 一致:原话,原话为空才按实测特征词回退;
    有画像时特征词是正式路径(巡检常常没有原话):原话、画像特征词、首诊实测特征词与等待事件一并带上。"""
    if kb_terms is None:
        return (query_text or "").strip() or " ".join(features["signals"]) or DEFAULT_TEXT
    words = ((query_text or "").strip(), *kb_terms, *features["signals"], *features["wait_events"])
    return " ".join(dict.fromkeys(w for w in words if w)) or DEFAULT_TEXT
