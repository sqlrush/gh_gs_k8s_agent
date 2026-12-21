"""已知缺陷本地零延迟匹配 —— 读 <kb>/defects/KD-*.md,结合环境版本与首诊信号筛选受影响缺陷。

设计边界:
  · 纯本地只读、零网络、零数据库依赖;知识库目录缺失或格式异常时安全返回空元组;
  · 属于 COMMON["shared"](诊断包与导入包共用),不引入任何 diag 专属模块;
  · 先按产品系列与版本区间(affected_versions / fixed_in)过滤,已含修复或不受影响的版本直接排除
    (版本比较在 versions.py,认 505.2.1.SPC0800 这类补丁号;fixed_in 可写各发布线各自的修复版本);
  · 再按错误码、等待事件、复发信号与查询词交集计分排序;当未传任何信号时返回本版本受影响缺陷清单(用于建档前置检查)。
"""
from __future__ import annotations

import pathlib
import re
from dataclasses import dataclass
from typing import Any, Dict, List, Mapping, Optional, Sequence, Tuple

from . import catalog as kbcat
from . import text as kbtext
from . import versions as kbversions

_VENDOR_STATUS_WEIGHT = {"已确认": 1.15, "待确认": 0.90}
_BASE_SCORE = 0.35
_PROFILE_ONLY_SCORE = 0.50


@dataclass(frozen=True)
class DefectMatch:
    """单条命中的已知缺陷。"""
    id: str
    title: str
    verdict: str
    affected: bool
    vendor_status: str
    fixed_in: str
    affected_versions: str
    matched_signals: Tuple[str, ...]
    score: float
    summary: str
    workaround: str
    file: str

    def to_dict(self) -> Dict[str, Any]:
        return {
            "id": self.id,
            "title": self.title,
            "verdict": self.verdict,
            "affected": self.affected,
            "vendor_status": self.vendor_status,
            "fixed_in": self.fixed_in,
            "affected_versions": self.affected_versions,
            "matched_signals": list(self.matched_signals),
            "score": self.score,
            "summary": self.summary,
            "workaround": self.workaround,
            "file": self.file,
        }


def _versions_text(value: Any) -> str:
    if isinstance(value, (list, tuple)):
        return ", ".join(str(v).strip() for v in value if str(v).strip())
    return str(value or "").strip()


def _applies(meta: Mapping[str, Any]) -> Mapping[str, Any]:
    return meta.get("applies") if isinstance(meta.get("applies"), Mapping) else {}


def _norm(text: Any) -> str:
    return re.sub(r"\s+", "", str(text or "")).lower()


def deployment_of(meta: Mapping[str, Any]) -> str:
    """条目写明的部署形态(applies.deployment,如「Dorado 共享存储集群」);没写返回空串。"""
    return _versions_text(_applies(meta).get("deployment"))


def _deployment_fits(wanted: str, here: str) -> bool:
    w, h = _norm(wanted), _norm(here)
    if w in h or h in w:
        return True
    toks = [t for t in kbtext.query_tokens(wanted) if len(t) >= 2]
    return bool(toks) and sum(1 for t in toks if t in h) * 2 >= len(toks)


def defect_scope(meta: Mapping[str, Any], product: str = "", deployment: str = "") -> Tuple[Optional[bool], str]:
    """条目写明的产品系列 / 部署形态对本实例:(True 在范围内 / False 不适用 / None 部署形态待核对, 说明)。
    产品系列不符(如条目是分布式、本环境是集中式)、部署形态与画像登记的不符 → False,不适用、不出结论;
    条目写了部署形态而本实例没登记 → None,部署形态要当一条鉴别条件、有现场读数才算。"""
    prod = _applies(meta).get("product") or meta.get("product")
    if prod and product:
        v_prod = kbversions.judge({"product": prod}, {"product": product})
        if v_prod.state == kbversions.NOT_APPLICABLE:
            return False, v_prod.label
    wanted = deployment_of(meta)
    if not wanted:
        return True, ""
    here = str(deployment or "").strip()
    if not here:
        return None, f"条目只限 {wanted},本实例部署形态未登记"
    if _deployment_fits(wanted, here):
        return True, ""
    return False, f"不适用本环境:条目只限 {wanted},本环境是 {here}"


def defect_applicability(meta: Mapping[str, Any], product: str = "", version: str = "", deployment: str = ""
                         ) -> Tuple[Optional[bool], str]:
    """判断一条已知缺陷对当前产品与版本是否受影响: (True/False/None, 结论文案)。
    部署形态只在给了本实例部署形态时比对(不符算不受影响);没给时不在这里判,由缺陷路径当鉴别条件。"""
    in_scope, why = defect_scope(meta, product=product, deployment=deployment)
    if in_scope is False:
        return False, why

    applies = _applies(meta)
    ver = str(version or "").strip()
    if not ver:
        return None, "本环境是否受影响未知(未提供版本)"

    fixed = _versions_text(meta.get("fixed_in"))
    if fixed and kbversions.fixed_by(meta.get("fixed_in"), ver) is True:
        return False, f"本环境 {ver} 已含修复({fixed})"

    aff_spec = _versions_text(meta.get("affected_versions") or applies.get("versions"))
    hit = kbversions.version_matches(aff_spec, ver)
    if hit is True:
        return True, f"本环境 {ver} 受影响"
    if hit is False:
        return False, f"本环境 {ver} 不受影响"
    return None, f"本环境 {ver} 是否受影响未知(受影响版本写法解析不了)"


def _entry_corpus(entry: kbcat.Entry) -> Tuple[str, set]:
    sections = entry.meta.get("sections") if isinstance(entry.meta.get("sections"), Mapping) else {}
    parts = [
        entry.id,
        entry.title,
        entry.summary,
        " ".join(entry.aliases),
        " ".join(entry.topics),
        str(sections.get("现象") or ""),
        str(sections.get("复现条件") or ""),
        str(sections.get("判断边界") or ""),
        str(sections.get("规避办法") or ""),
    ]
    text = " ".join(p for p in parts if p)
    return text.lower(), set(kbtext.tokenize(text))


def _phrase_matches(phrase: str, corpus_low: str, corpus_tokens: set) -> bool:
    clean = str(phrase or "").strip()
    if not clean:
        return False
    if clean.lower() in corpus_low:
        return True
    toks = kbtext.query_tokens(clean)
    if not toks:
        return False
    hit = sum(1 for t in toks if t in corpus_tokens)
    return hit >= 1 and (hit / len(toks)) >= 0.5


def _match_query_tokens(query_text: str, corpus_tokens: set, seen_low: set, matched: List[str]) -> float:
    q_clean = str(query_text or "").strip()
    if not q_clean:
        return 0.0
    q_tokens = kbtext.query_tokens(q_clean)
    hits = [t for t in q_tokens if t in corpus_tokens]
    if not hits:
        return 0.0
    for tok in hits[:3]:
        low = tok.lower()
        if low not in seen_low:
            seen_low.add(low)
            matched.append(tok)
    return min(0.30, 0.10 * len(hits) + 0.15 * (len(hits) / len(q_tokens)))


def _score_signals(entry: kbcat.Entry, *, signals: Sequence[str], wait_events: Sequence[str],
                   error_codes: Sequence[str], query_text: str) -> Tuple[float, Tuple[str, ...]]:
    has_signal_input = bool(signals or wait_events or error_codes or (query_text or "").strip())
    vendor_status = str(entry.meta.get("vendor_status") or "").strip()
    status_mult = _VENDOR_STATUS_WEIGHT.get(vendor_status, 1.0)
    if not has_signal_input:
        return round(_PROFILE_ONLY_SCORE * status_mult, 3), ()

    corpus_low, corpus_tokens = _entry_corpus(entry)
    matched: List[str] = []
    seen_low: set = set()
    bonus = 0.0
    for raw_list, step, exact_only in ((error_codes, 0.40, True), (wait_events, 0.30, False), (signals, 0.25, False)):
        for item in raw_list:
            text = str(item or "").strip()
            if not text or text.lower() in seen_low:
                continue
            ok = (text.lower() in corpus_low) if exact_only else _phrase_matches(text, corpus_low, corpus_tokens)
            if ok:
                seen_low.add(text.lower())
                matched.append(text)
                bonus += step
    bonus += _match_query_tokens(query_text, corpus_tokens, seen_low, matched)
    if not matched:
        return 0.0, ()
    return round((_BASE_SCORE + min(bonus, 0.90)) * status_mult, 3), tuple(matched)


def _load_defect_entries(kb_dir: Optional[pathlib.Path], catalog: Optional[kbcat.Catalog]) -> Sequence[kbcat.Entry]:
    if catalog is not None:
        return catalog.of_type("defect")
    if kb_dir is None:
        return ()
    root = pathlib.Path(kb_dir)
    if not root.is_dir():
        return ()
    try:
        return kbcat.load(root, with_docsets=False).of_type("defect")
    except (OSError, ValueError, RuntimeError) as exc:
        import sys as _sys
        print("warn: 本地缺陷目录加载失败(%s)" % exc, file=_sys.stderr)
        return ()


def match_defects(kb_dir: Optional[pathlib.Path] = None, *, product: str = "", version: str = "",
                  signals: Sequence[str] = (), wait_events: Sequence[str] = (),
                  error_codes: Sequence[str] = (), query_text: str = "", limit: int = 5,
                  include_unknown: bool = False, catalog: Optional[kbcat.Catalog] = None
                  ) -> Tuple[DefectMatch, ...]:
    """本地零延迟匹配受影响的已知缺陷。已含修复与不受影响版本自动排除。"""
    entries = _load_defect_entries(kb_dir, catalog)
    matches: List[DefectMatch] = []
    for entry in entries:
        if entry.archived:
            continue
        meta = entry.meta or {}
        affected, verdict = defect_applicability(meta, product=product, version=version)
        if affected is False:
            continue
        if affected is None and not include_unknown:
            continue
        score, matched_sigs = _score_signals(
            entry, signals=signals, wait_events=wait_events,
            error_codes=error_codes, query_text=query_text,
        )
        if score <= 0.0:
            continue
        sections = meta.get("sections") if isinstance(meta.get("sections"), Mapping) else {}
        workaround = " ".join(str(sections.get("规避办法") or "").split())[:200]
        matches.append(DefectMatch(
            id=entry.id,
            title=entry.title,
            verdict=verdict,
            affected=bool(affected is True),
            vendor_status=str(meta.get("vendor_status") or ""),
            fixed_in=_versions_text(meta.get("fixed_in")),
            affected_versions=_versions_text(meta.get("affected_versions")),
            matched_signals=matched_sigs,
            score=score,
            summary=entry.summary,
            workaround=workaround,
            file=entry.file,
        ))
    matches.sort(key=lambda m: (-m.score, m.id))
    return tuple(matches[:max(0, int(limit))])
