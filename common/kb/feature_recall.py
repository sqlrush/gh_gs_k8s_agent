"""知识库按证据特征补充召回与建档前置加载(从 query.py 拆出以保持单文件精简)。"""
from __future__ import annotations

import datetime
import re
from dataclasses import dataclass, field
from typing import Any, Callable, Dict, List, Mapping, Optional, Sequence, Set, Tuple

from ..reports import metric_text
from . import catalog as kbcatalog
from . import defect_match as kbdefect
from . import env_weight as kbenv
from . import store as spg
from . import supersede as kbsup
from . import text as kbtext
from . import versions as kbversions

RRF_K = 60


@dataclass(frozen=True)
class Ref:
    id: str
    kind: str
    title: str
    score: float
    snippet: str = ""
    source: str = ""
    meta: Dict[str, Any] = field(default_factory=dict)
    sections: Dict[str, str] = field(default_factory=dict)

    @property
    def short_id(self) -> str:
        return self.id.split(":", 1)[1] if ":" in self.id else self.id


@dataclass(frozen=True)
class PathRef:
    symptom: str
    rootcause: str
    action: str
    cases: Tuple[str, ...]
    sources: Tuple[str, ...]
    # 走到已知缺陷的路径(根因 -identified_as-> 缺陷):命中缺陷、版本适用性、规避措施、修复版本,
    # 形状见 defect_path.DefectFinding.to_dict();普通 现象→根因→处置 路径为空
    defect: Dict[str, Any] = field(default_factory=dict)

    @property
    def support(self) -> int:
        return len(self.cases)


@dataclass(frozen=True)
class FindingRefs:
    key: str
    label: str
    query: str
    clauses: Tuple[Ref, ...] = ()
    cases: Tuple[Ref, ...] = ()
    paths: Tuple[PathRef, ...] = ()
    raws: Tuple[Ref, ...] = ()
    guides: Tuple[Ref, ...] = ()
    notes: Tuple[str, ...] = ()
    typed: Tuple[Ref, ...] = ()
    topics: Tuple[str, ...] = ()
    hints: Tuple[str, ...] = ()

    @property
    def empty(self) -> bool:
        return not (self.clauses or self.cases or self.paths or self.raws or self.guides or self.typed)


@dataclass(frozen=True)
class KbStatus:
    attached: bool
    reason: str = ""
    version: str = ""
    counts: Dict[str, int] = field(default_factory=dict)
    vector: str = "未启用"
    graph: str = "未配置"
    mode: str = ""
    l0: Tuple[str, ...] = ()
    sync: str = ""          # 知识库同步中(诊断环境首轮还没拉完,v1.6.1):给人看的一句,见 syncstatus.syncing_note


@dataclass(frozen=True)
class QueryResult:
    status: KbStatus
    items: Tuple[FindingRefs, ...] = ()
    elapsed_ms: int = 0
_IDENT_RE = re.compile(r"^[a-z_][a-z0-9_]*(?:[.:][a-z0-9_]+)*$")
_GENERIC_WORDS = frozenset({
    "database", "databases", "table", "tables", "index", "indexes", "event", "events", "stat", "stats",
    "user", "users", "global", "snap", "snapshot", "query", "queries", "count", "total", "time", "local",
    "value", "values", "name", "null", "select", "update", "insert", "delete", "where", "from", "size",
    "read", "write", "hit", "high", "heavy", "class", "wait", "lock", "scan", "plan", "cpu", "io", "db",
})
_PHRASE_MIN_BIGRAMS = 3
SHORT_QUERY_TOKENS = 3


def rrf(lists: Sequence[Sequence[spg.Hit]], k: int = RRF_K) -> Dict[str, Tuple[float, spg.Hit, float, float]]:
    """id → (归一融合分, 代表 hit, 词法原始分, 向量原始分)。"""
    active = [lst for lst in lists if lst is not None]
    if not active:
        return {}
    fused: Dict[str, float] = {}
    best: Dict[str, spg.Hit] = {}
    raw: Dict[str, Tuple[float, float]] = {}
    for li, lst in enumerate(active):
        for rank, hit in enumerate(lst, 1):
            fused[hit.id] = fused.get(hit.id, 0.0) + 1.0 / (k + rank)
            if hit.id not in best or hit.score > best[hit.id].score:
                best[hit.id] = hit
            lex, vec = raw.get(hit.id, (0.0, 0.0))
            if li == 0:
                lex = max(lex, hit.score)
            else:
                vec = max(vec, hit.score)
            raw[hit.id] = (lex, vec)
    top = len(active) / (k + 1)
    return {i: (s / top, best[i], raw[i][0], raw[i][1]) for i, s in fused.items()}


def is_strong_token(tok: str) -> bool:
    if tok.isdigit() or tok in _GENERIC_WORDS:
        return False
    return any(ch in tok for ch in "_.:") or len(tok) >= 6


def _is_cjk_bigram(tok: str) -> bool:
    return len(tok) == 2 and tok[0] >= "㐀"


def cjk_phrase_hits(query_tokens: Sequence[str], have: Set[str]) -> int:
    hits, run, prev = 0, 0, ""
    for tok in query_tokens:
        matched = _is_cjk_bigram(tok) and tok in have
        if matched and (run == 0 or prev[1] == tok[0]):
            run += 1
        else:
            if run >= _PHRASE_MIN_BIGRAMS:
                hits += 1
            run = 1 if matched else 0
        prev = tok
    return hits + (1 if run >= _PHRASE_MIN_BIGRAMS else 0)


@dataclass(frozen=True)
class Relevance:
    strong: int
    matched: int
    coverage: float


def relevance(query_tokens: Sequence[str], text: str) -> Relevance:
    q = [t for t in dict.fromkeys(query_tokens) if not t.isdigit()]
    if not q:
        return Relevance(0, 0, 0.0)
    have = set(kbtext.tokenize(text))
    matched = [t for t in q if t in have]
    strong = sum(1 for t in matched if is_strong_token(t)) + cjk_phrase_hits(q, have)
    return Relevance(strong, len(matched), len(matched) / len(q))


def _short_query(tokens: Sequence[str]) -> bool:
    q = [t for t in dict.fromkeys(tokens) if not t.isdigit()]
    return 0 < len(q) <= SHORT_QUERY_TOKENS and any(len(t) >= 2 for t in q)


def identifiers_in(text: str) -> List[str]:
    out = []
    for tok in kbtext.tokenize(text):
        if _IDENT_RE.match(tok) and ("." in tok or "_" in tok or ":" in tok) and tok not in out:
            out.append(tok)
    return out


@dataclass(frozen=True)
class SimpleFinding:
    """给没有 common.finding.Finding 的 skill(如 sqltune)组装检索项用的最小形状。"""
    code: str
    dimension: str
    metric: str
    value: str
    evidence: str
    severity: str = ""
    threshold: str = ""


def finding_query_text(f: Any) -> str:
    parts = [str(getattr(f, "code", "") or ""), str(getattr(f, "dimension", "") or ""),
             str(getattr(f, "metric", "") or ""), str(getattr(f, "evidence", "") or "")]
    return " ".join(p for p in parts if p)


def finding_label(f: Any) -> str:
    sev = getattr(f, "severity", None)
    label = sev.label() if hasattr(sev, "label") else str(sev or "")
    metric = str(getattr(f, "metric", "") or "")
    value = str(getattr(f, "value", "") or "")
    detail = f"{metric} = {value}" if metric and value else metric or value
    return f"{label} {metric_text(detail) or '诊断发现'}".strip()


def rule_metadata(ref: Ref) -> Dict[str, Any]:
    """保留规则原文及其来源声明的强度、适用条件。"""
    return {k: ref.meta[k] for k in ("severity", "verification", "rule", "versions", "action_conditions")
            if ref.meta.get(k)}


def result_to_dict(result: Any) -> Dict[str, Any]:
    """JSON 形态(skill 的 --json 输出与 kb.py query --json 共用),随报告落盘可事后核对。"""
    return {
        "status": dict(result.status.__dict__),
        "elapsed_ms": result.elapsed_ms,
        "items": [{
            "key": it.key, "label": it.label,
            "clauses": [{"id": r.id, "title": r.title, "score": r.score, "source": r.source,
                         **rule_metadata(r)} for r in it.clauses],
            "cases": [{
                "id": r.id, "title": r.title, "score": r.score, "source": r.source,
                "conclusion": r.meta.get("conclusion"), "action": r.sections.get("处置", ""),
                "distinguishing_evidence": r.sections.get("区分证据", "") or (r.meta.get("sections") or {}).get("区分证据", ""),
                "superseded": list(r.meta.get("superseded") or []),
                **({"expires_at": r.meta["expires_at"]} if r.meta.get("expires_at") else {}),
                **{k: list(r.meta[k]) for k in ("versions", "anti_patterns", "related_runbooks", "action_conditions")
                   if r.meta.get(k)},
            } for r in it.cases],
            "paths": [dict(p.__dict__) for p in it.paths],
            "raws": [{"id": r.id, "title": r.title, "score": r.score} for r in it.raws],
            "typed": [{"id": r.id, "kind": r.kind, "title": r.title, "score": r.score,
                       "applies": r.meta.get("_applies", "")} for r in it.typed],
            "topics": list(it.topics),
            "notes": list(it.notes),
        } for it in result.items],
    }


def _case_body_text(entry: kbcatalog.Entry, sections: Mapping[str, Any], meta: Mapping[str, Any]) -> str:
    return " ".join([
        entry.title or "",
        entry.summary or "",
        " ".join(str(v) for v in sections.values()),
        " ".join(str(x) for x in (meta.get("signals") or [])),
        " ".join(str(x) for x in (meta.get("objects") or [])),
    ])


def _count_term_hits(terms: Sequence[str], body_low: str, body_toks: set, *, min_len: int = 1) -> int:
    hits = 0
    for term in terms:
        if len(term) < min_len:
            continue
        if term in body_low:
            hits += 1
            continue
        toks = kbtext.query_tokens(term)
        if toks and all(tok in body_toks for tok in toks):
            hits += 1
    return hits


def _preserve_superseded(meta: Dict[str, Any], prev: Any) -> Dict[str, Any]:
    """合并已有 Ref 的取代元数据,绝不让特征召回抹掉主检索已挂载的 superseded 状态。"""
    prev_meta = getattr(prev, "meta", None) or {}
    if prev_meta.get("superseded") and not meta.get("superseded"):
        meta["superseded"] = list(prev_meta["superseded"])
        if "current" in prev_meta and "current" not in meta:
            meta["current"] = prev_meta["current"]
    return meta


def _score_feature_case(entry, sections: Dict[str, Any], meta: Dict[str, Any], q_toks: Sequence[str],
                        dom_ctx: str, onset_ctx: str, sig_terms: Tuple[str, ...], obj_terms: Tuple[str, ...],
                        env_ctx: kbenv.EnvQueryContext, today: str) -> Optional[float]:
    body_low = _case_body_text(entry, sections, meta).lower()
    body_toks = set(kbtext.tokenize(body_low))
    dom_match = bool(dom_ctx and str(meta.get("dominant_wait_class") or "").strip().upper() == dom_ctx)
    q_cov = (sum(1 for t in q_toks if t in body_toks) / len(q_toks)) if q_toks else 0.0
    sig_hits = _count_term_hits(sig_terms, body_low, body_toks)
    obj_hits = _count_term_hits(obj_terms, body_low, body_toks, min_len=3)
    if q_toks and q_cov == 0.0:
        feature_ok = dom_match and (sig_hits >= 2 or obj_hits >= 1)
    else:
        feature_ok = (dom_match and (q_cov >= 0.5 or sig_hits >= 1 or obj_hits >= 1)) or (
            sig_hits >= 2 and (not q_toks or q_cov >= 0.5)
        )
    if not feature_ok:
        return None
    onset_hit = bool(onset_ctx and str(meta.get("onset_shape") or "").strip().lower() == onset_ctx)
    base = (0.45 if dom_match else 0.0) + min(0.30, q_cov * 0.30) + min(0.25, sig_hits * 0.10 + obj_hits * 0.08) + (0.05 if onset_hit else 0.0)
    return round(kbenv.score_hit(min(1.0, base), "case", meta, env_ctx, today=today, include_signal_bonus=False), 3)


def merge_feature_precedents(
    *,
    cat: Optional[kbcatalog.Catalog],
    top_case: int,
    existing: Tuple[Any, ...],
    q_text: str,
    env_ctx: kbenv.EnvQueryContext,
    load_sections: Callable[[str], Mapping[str, Any]],
    make_ref: Callable[..., Any],
) -> Tuple[Any, ...]:
    """按结构化证据特征(主等待类、信号、对象、版本)补充召回相似本地先例并剔除版本不适用项。"""
    pmeta = env_ctx.profile_meta()
    kept_existing = tuple(
        r for r in existing
        if not (pmeta and kbversions.judge(dict(r.meta or {}), pmeta).state == kbversions.NOT_APPLICABLE)
    )
    if cat is None or not (env_ctx.dominant_wait_class or env_ctx.signals or env_ctx.wait_events or env_ctx.objects):
        return kept_existing
    q_toks = kbtext.query_tokens(q_text or "")
    dom_ctx, onset_ctx = env_ctx.dominant_wait_class.strip().upper(), env_ctx.onset_shape.strip().lower()
    sig_terms = tuple(dict.fromkeys(s.strip().lower() for s in (env_ctx.signals + env_ctx.wait_events) if s and s.strip()))
    obj_terms = tuple(dict.fromkeys(o.strip().lower() for o in env_ctx.objects if o and o.strip()))
    by_id: Dict[str, Any] = {r.id: r for r in kept_existing}
    today = datetime.date.today().isoformat()
    for entry in cat.of_type("case"):
        if entry.archived:
            continue
        doc_id = f"case:{entry.id}"
        meta = _preserve_superseded(dict(entry.meta or {}), by_id.get(doc_id))
        if pmeta and kbversions.judge(meta, pmeta).state == kbversions.NOT_APPLICABLE:
            continue
        sections = dict(load_sections(doc_id) or meta.get("sections") or {})
        w_score = _score_feature_case(entry, sections, meta, q_toks, dom_ctx, onset_ctx, sig_terms, obj_terms, env_ctx, today)
        if w_score is not None and (doc_id not in by_id or w_score > by_id[doc_id].score):
            by_id[doc_id] = make_ref(id=doc_id, kind="case", title=entry.title, score=w_score,
                                     snippet=(entry.summary or "")[:160], source=entry.source, meta=meta, sections=sections)
    if not by_id:
        return kept_existing
    ranked = sorted(by_id.values(), key=lambda r: (kbsup.fully_superseded(r.meta or {}), -r.score, r.id))
    return tuple(ranked[:top_case])


def build_profile_preload(
    *,
    cat: Optional[kbcatalog.Catalog],
    kb_dir: Any,
    thresholds: Any,
    prof: Optional[kbcatalog.Entry],
    key: str,
    label: str,
    env_ctx: kbenv.EnvQueryContext,
    make_ref: Callable[..., Any],
    merge_defects: Callable[[Tuple[Any, ...], Sequence[kbdefect.DefectMatch], kbenv.EnvQueryContext], Tuple[Any, ...]],
    make_finding_refs: Callable[..., Any],
) -> Any:
    """建档前置检索:零词法开销拉取本地匹配的 profile/baseline/norm/errata/defect。"""
    if cat is None or thresholds is None:
        return make_finding_refs(key=key, label=label, query="")
    pmeta = env_ctx.profile_meta()
    clauses = tuple(
        make_ref(id=f"rule:{e.id}", kind="rule", title=e.title,
                 score=round(kbenv.score_hit(0.6, "rule", e.meta, env_ctx), 3),
                 snippet=e.summary[:160], source=e.source, meta=dict(e.meta))
        for e in cat.of_type("norm")
        if not e.archived and kbversions.judge(dict(e.meta), pmeta).state != kbversions.NOT_APPLICABLE
    )[:thresholds.top_clause]
    guides = tuple(
        make_ref(id=f"errata:{e.id}", kind="errata", title=e.title,
                 score=round(kbenv.score_hit(0.6, "errata", e.meta, env_ctx), 3),
                 snippet=e.summary[:160], source=e.source, meta=dict(e.meta))
        for e in cat.of_type("errata") if not e.archived
    )[:thresholds.top_guide]
    typed_list: List[Any] = []
    if prof is not None:
        typed_list.append(make_ref(
            id=f"profile:{prof.id}", kind="profile", title=prof.title,
            score=round(kbenv.score_hit(0.6, "profile", prof.meta, env_ctx), 3),
            snippet=prof.summary[:160], source=prof.source, meta=dict(prof.meta),
        ))
    for b in cat.of_type("baseline"):
        if b.archived:
            continue
        bsys = str(b.meta.get("system") or "").strip().lower()
        if bsys and env_ctx.system and bsys != env_ctx.system.strip().lower():
            continue
        typed_list.append(make_ref(
            id=f"baseline:{b.id}", kind="baseline", title=b.title,
            score=round(kbenv.score_hit(0.6, "baseline", b.meta, env_ctx), 3),
            snippet=b.summary[:160], source=b.source, meta=dict(b.meta),
        ))
    matched = kbdefect.match_defects(kb_dir, product=env_ctx.product, version=env_ctx.version, catalog=cat)
    merged_typed = merge_defects(tuple(typed_list), matched, env_ctx)
    return make_finding_refs(key=key, label=label, query="", clauses=clauses, guides=guides, typed=merged_typed)
