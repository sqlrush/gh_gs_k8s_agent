"""首诊的知识库检索素材:从首诊实测抽特征词、拼检索用的话、把检索结果整理成首诊包的 kb_hits。

1.7.0 从 pack.py 拆出(pack.py 逼近 800 行上限),函数体与 1.6.2 一致;pack.py 里保留旧的私有名指向这里。
新增的只有 kb_text 的画像分支:巡检常常没有原话,特征词检索从「原话为空时的回退」转为正式路径,
画像给的特征词(common/inspect/profile.Profile.kb_terms)与首诊实测特征词一起拿去检索。
"""
from __future__ import annotations

import re
import sys
from typing import TYPE_CHECKING, Any, Dict, List, Mapping, Optional, Sequence, Tuple

from ..kb import defect_path as kbdpath
from ..kb import query as kbquery
from .candidates import case_action_material, kb_action_conditions, runbook_action_material
from .dispatch import _SYS_OBJ_PREFIXES, _extract_sql_objects

if TYPE_CHECKING:
    from . import changes as tchanges
    from . import sql_delta as tsql
    from . import time_model as tmodel
    from .lock_chain import LockChainSummary

DEFAULT_TEXT = "数据库 性能 慢 阻塞"
DEFECT_ITEM_MAX = 160          # 首诊包里每条鉴别条件最多留几个字(全文在缺陷条目里,证据门按条目全文核对)


def defect_criteria(criteria: Mapping[str, Any]) -> List[str]:
    """缺陷路径的鉴别依据 → 逐条的鉴别条件(条目没写「鉴别条件」时用「复现条件」);条目只限某种部署形态而本实例
    没登记时,部署形态也算一条。"""
    text = criteria.get("鉴别条件") or criteria.get("复现条件") or ""
    items = [x if len(x) <= DEFECT_ITEM_MAX else x[:DEFECT_ITEM_MAX] + "…" for x in kbdpath.criteria_items(text)]
    deploy = criteria.get(kbdpath.DEPLOYMENT_CRITERION)
    return items + ([f"{kbdpath.DEPLOYMENT_CRITERION}{deploy}"] if deploy else [])


def _defect_record(d: Mapping[str, Any]) -> Dict[str, Any]:
    """一条走到已知缺陷的路径(defect_path.DefectFinding.to_dict())→ 首诊包 kb_hits["defects"] 的一条:
    适用性三态、鉴别条件原文(逐条)、规避措施与按产品口径排好的三句结论。"""
    return {"id": d["id"], "title": d.get("title") or "", "verdict": d.get("verdict") or "",
            "applicability": d.get("applicability") or "", "label": d.get("label") or "",
            "fixed_in": d.get("fixed_in") or "", "rootcause": d.get("rootcause") or "",
            "criteria": defect_criteria(d.get("criteria") or {}), "workarounds": list(d.get("workarounds") or ()),
            "conclusion": list(d.get("conclusion") or ()), "source": "graph"}


def _merge_defects(typed: List[Dict[str, Any]], items: Sequence[Any]) -> List[Dict[str, Any]]:
    """检索命中的缺陷条目与走到已知缺陷的图路径合并(同一编号合成一条,图路径的判定在前);
    产品系列 / 部署形态不适用本实例的不进首诊包(不出结论)。"""
    out: Dict[str, Dict[str, Any]] = {}
    for item in items:
        for d in kbdpath.findings_of(item):
            if d.get("id") and d.get("applicability") != kbdpath.NOT_APPLICABLE and d["id"] not in out:
                out[d["id"]] = _defect_record(d)
    for row in typed:
        out[row["id"]] = {**row, **out[row["id"]]} if row["id"] in out else row
    return list(out.values())


def hits_from_result(res: kbquery.QueryResult, kb_dir=None) -> Dict[str, List[Dict[str, Any]]]:
    out: Dict[str, List[Dict[str, Any]]] = {"precedents": [], "rules": [], "runbooks": [], "defects": [], "docs": []}
    if not res.status.attached or not res.items:
        return out
    item = res.items[0]
    out["precedents"] = [case_action_material(c) for c in item.cases[:3]]
    # 普通图路径仅供比对。不能把路径包装成已核实先例，或带入处置候选。
    paths = {}
    for path in item.paths:
        if path.defect or not path.cases or not path.symptom or not path.rootcause:
            continue
        key = (path.symptom, path.rootcause)
        paths.setdefault(key, {"symptom": path.symptom, "cause": path.rootcause, "cases": list(path.cases)})
    if paths:
        out["graph_paths"] = list(paths.values())[:3]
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
    out["defects"] = _merge_defects(out["defects"], res.items)
    sys.audit("gsdb.kb.candidates", out)
    return out


# ---------------------------------------------------------------- 函数体里的表达式被逐行求值(v1.7.3 rc8)
# 起因(通用):首诊特征常常只有业务表名,先例只能按原话里的现象词排,讲同一现象的先例排不上来。PL 函数体里的
# 表达式以「SELECT 函数(变量, …)」的形式单独进语句统计:不带 FROM,参数全是标识符(函数的变量,不是 $n、常量)。
# 它的调用次数是同账号带 FROM 的语句最高调用次数的若干倍时,说明外层语句在对每一行调用这个函数。
# 这两个词只当知识库检索的特征(检索词与先例信号比对),不进首诊正文与写作素材。
ROW_EVAL_RATIO = 5                       # 调用次数至少是同账号带 FROM 语句最高调用次数的几倍
ROW_EVAL_MIN_ARGS = 1                    # 至少几个参数(无参函数 now() 这类不算)
ROW_EVAL_SIGNALS = ("自定义函数", "按行求值")
_EXPR_ONLY = re.compile(r"^\s*select\s+[a-z_][\w$]*(?:\.[a-z_][\w$]*)?\s*\(([^()]*)\)\s*;?\s*$", re.I)
_IDENT_ARG = re.compile(r"^[a-z_][\w$]*(?:\.[a-z_][\w$]*)?$", re.I)
_LITERAL_WORDS = frozenset({"null", "true", "false", "default", "current_date", "current_time", "current_timestamp",
                            "localtime", "localtimestamp", "current_user", "session_user", "user"})
_FROM = re.compile(r"\bfrom\b", re.I)


def _expr_only_call(sample: str) -> bool:
    """语句是不是只对标识符参数求一个函数值(没有 FROM、参数至少 ROW_EVAL_MIN_ARGS 个、全是标识符)。"""
    m = _EXPR_ONLY.match(sample or "")
    args = [a.strip() for a in m.group(1).split(",")] if m else []
    return len(args) >= ROW_EVAL_MIN_ARGS and all(
        _IDENT_ARG.match(a) and a.lower() not in _LITERAL_WORDS for a in args)


def row_eval_signals(sqls: Sequence[tsql.SqlDeltaItem]) -> Tuple[str, ...]:
    """语句榜里有函数体表达式、调用次数又是同账号带 FROM 语句的 ROW_EVAL_RATIO 倍以上时,给知识库检索的特征词。"""
    for s in sqls:
        user = str(s.user_name or "").strip()
        if not user or not _expr_only_call(s.query_sample):
            continue
        peers = [int(p.cur_calls or 0) for p in sqls if p is not s and str(p.user_name or "").strip() == user
                 and _FROM.search(p.query_sample or "")]
        top = max(peers, default=0)
        if top > 0 and int(s.cur_calls or 0) >= ROW_EVAL_RATIO * top:
            return ROW_EVAL_SIGNALS
    return ()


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
            if app.casefold() in {"autonomoustransaction", "autonomous_transaction"}:
                signals.append("自治事务")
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
    for sig in row_eval_signals(biz_sqls):
        _add(signals, sig)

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
