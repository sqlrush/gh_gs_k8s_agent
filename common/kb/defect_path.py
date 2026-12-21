"""本行历史路径走到已知缺陷:命中哪条缺陷、对本实例版本适不适用、规避措施、修复版本。

图谱里 根因 -identified_as-> defect:KD-NNNN 说「这一机制是已知缺陷 X」(store_graph.defect_paths 两种图模式同一口径)。
这里把每条这样的路径落成 DefectFinding,版本比较复用 defect_match.defect_applicability(认 505.2.1.SPC0800 写法):

  · not_applicable  条目写明的产品系列 / 部署形态与本实例不符(如条目是分布式、本环境是集中式)→ 不适用,不出结论;
  · confirmed  版本在受影响范围内 → 版本适用(不等于命中:鉴别条件逐条有实测读数,证据门才放「确认是已知缺陷」);
  · suspected  版本不在受影响范围内(含已带修复)→ 潜在根因「疑似 KD-xxx」,下一步核对实例版本和补丁情况;
  · unknown    实例版本未知、或受影响版本写法解析不了 → 同样只说「疑似」,先核对实例版本。

条目写了部署形态(applies.deployment)而本实例画像没登记时,部署形态记成一条鉴别条件(criteria「部署形态」),
同样要有现场读数。

结论的措辞顺序按产品口径(common/red_lines.md「已知缺陷」):先规避措施,再点名缺陷,再写修复版本与「升级需厂商评估、
走变更审批」。知识库没登记(缺陷条目找不到)的路径不出——不凭推测归为缺陷。现场读数是否满足鉴别条件由证据门对照
criteria 核对,这里只给条目里的鉴别依据原文。
"""
from __future__ import annotations

import re
from dataclasses import dataclass, field
from typing import Any, Callable, Dict, List, Mapping, Optional, Sequence, Tuple

from . import defect_match as kbdefect
from . import types as kbtypes
from . import versions as kbversions
from .feature_recall import PathRef

CONFIRMED, SUSPECTED, UNKNOWN, NOT_APPLICABLE = "confirmed", "suspected", "unknown", "not_applicable"
LABELS = {CONFIRMED: "确认适用", SUSPECTED: "疑似", UNKNOWN: "待核对版本", NOT_APPLICABLE: "不适用"}
NEXT_STEP = "下一步核对实例版本和补丁情况"
UPGRADE_NOTE = "升级需厂商评估、走变更审批"
VENDOR_FIX_NOTE = "修复版本需向厂商核实，" + UPGRADE_NOTE
DEPLOYMENT_CRITERION = "部署形态"
_ITEM_RE = re.compile(r"(?:^|\s|[；;。：:，,])\(?([0-9]{1,2})[)）.、．](?!\d)\s*")
_WORKAROUND_MAX = 200


@dataclass(frozen=True)
class DefectFinding:
    id: str                                  # KD-NNNN
    title: str
    applicability: str                       # confirmed / suspected / unknown / not_applicable
    verdict: str                             # 判定原文:本环境 X 受影响 / 不受影响 / 已含修复(…)/ 是否受影响未知(…)/ 不适用本环境:…
    version: str = ""                        # 判定用的实例版本;空 = 未知
    affected_versions: str = ""
    fixed_in: str = ""
    vendor_status: str = ""
    workarounds: Tuple[str, ...] = ()        # 规避措施:图上 defect -handled_by-> action;没连边时取条目「规避办法」
    workaround_source: str = ""              # graph / entry / 空(都没有)
    criteria: Dict[str, str] = field(default_factory=dict)   # 鉴别依据原文:鉴别条件 / 现象 / 复现条件 / 判断边界
    symptom: str = ""
    rootcause: str = ""
    cases: Tuple[str, ...] = ()
    sources: Tuple[str, ...] = ()
    file: str = ""

    @property
    def label(self) -> str:
        return LABELS.get(self.applicability, LABELS[UNKNOWN])

    def naming(self) -> str:
        """点名缺陷的那一句:确认 / 疑似(带下一步)。"""
        name = f"{self.id}（{self.title}）" if self.title else self.id
        if self.applicability == NOT_APPLICABLE:
            return f"{name} 不适用本实例：{re.sub(r'^不适用本环境[:：]', '', self.verdict)}，不出结论"
        if self.applicability == CONFIRMED:
            return f"确认是已知缺陷 {name}"
        why = "实例版本未知" if self.applicability == UNKNOWN and not self.version else self.verdict
        return f"疑似 {name}：{why}，{NEXT_STEP}"

    def fix_note(self) -> str:
        return fix_note(self.fixed_in)

    def conclusion(self) -> Tuple[str, ...]:
        """按产品口径排好的三句:规避措施 → 点名缺陷 → 修复版本与升级审批;不适用本实例的不出结论(空)。"""
        if self.applicability == NOT_APPLICABLE:
            return ()
        avoid = "；".join(self.workarounds) if self.workarounds else "知识库未登记规避措施"
        return (f"规避：{avoid}", self.naming(), self.fix_note())

    def to_dict(self) -> Dict[str, Any]:
        return {
            "id": self.id, "title": self.title, "applicability": self.applicability, "label": self.label,
            "verdict": self.verdict, "version": self.version, "affected_versions": self.affected_versions,
            "fixed_in": self.fixed_in, "vendor_status": self.vendor_status, "workarounds": list(self.workarounds),
            "workaround_source": self.workaround_source, "criteria": dict(self.criteria),
            "symptom": self.symptom, "rootcause": self.rootcause, "cases": list(self.cases),
            "sources": list(self.sources), "file": self.file, "conclusion": list(self.conclusion()),
        }


def fix_note(fixed_in: Any) -> str:
    """修复版本那一句。修复版本写定的(每项都解析得了的版本号)才点版本;没登记说未登记;写着「待核实」「推定」
    或写法解析不了的,不把它当确定版本说,改说需向厂商核实。"""
    text = _text(fixed_in)
    if not text:
        return f"修复版本知识库未登记，{UPGRADE_NOTE}"
    exact = kbversions.exact_releases(fixed_in)
    if not exact:
        return VENDOR_FIX_NOTE
    return f"该缺陷在 {'、'.join(exact)} 版本修复，{UPGRADE_NOTE}"


def criteria_items(text: Any) -> Tuple[str, ...]:
    """鉴别条件原文 → 逐条(按「1. 2) 3、」这类顺次编号切);没编号的整段算一条。"""
    raw = " ".join(str(text or "").split())
    if not raw:
        return ()
    marks: List[Any] = []
    for m in _ITEM_RE.finditer(raw):                 # 只认 1、2、3… 顺次递增的编号(正文里的「1.6 秒」不算)
        if int(m.group(1)) == len(marks) + 1:
            marks.append(m)
    if len(marks) < 2:
        return (raw,)
    items = [raw[m.end():(marks[i + 1].start() if i + 1 < len(marks) else len(raw))].strip(" ；;。")
             for i, m in enumerate(marks)]
    return tuple(x for x in items if x)                # 编号前的引导语(「满足下列条件」)不算一条


def _text(value: Any) -> str:
    if isinstance(value, (list, tuple)):
        return ", ".join(str(v).strip() for v in value if str(v).strip())
    return str(value or "").strip()


def _sections(meta: Mapping[str, Any]) -> Mapping[str, Any]:
    sec = meta.get("sections")
    return sec if isinstance(sec, Mapping) else {}


def _applicability(affected: Optional[bool]) -> str:
    return CONFIRMED if affected is True else (SUSPECTED if affected is False else UNKNOWN)


def _criteria(meta: Mapping[str, Any], scope_note: str) -> Dict[str, str]:
    out = {k: " ".join(str(_sections(meta).get(k) or "").split())
           for k in kbtypes.DEFECT_CRITERIA_SECTIONS if str(_sections(meta).get(k) or "").strip()}
    if scope_note:
        out[DEPLOYMENT_CRITERION] = f"只限 {kbdefect.deployment_of(meta)}(本实例部署形态未登记,要有现场读数)"
    return out


def judge(hit: Any, entry: Any, product: str = "", version: str = "", deployment: str = "") -> Optional[DefectFinding]:
    """一条缺陷路径(store_graph.DefectPathHit)+ 缺陷条目(catalog.Entry)→ DefectFinding;条目找不到返回 None。
    产品系列 / 部署形态先判(不符 → not_applicable),再判版本。"""
    if entry is None or getattr(entry, "type", "") != "defect" or getattr(entry, "archived", False):
        return None
    meta = dict(entry.meta or {})
    in_scope, scope_note = kbdefect.defect_scope(meta, product=product, deployment=deployment)
    if in_scope is False:
        applicability, verdict = NOT_APPLICABLE, scope_note
    else:
        affected, verdict = kbdefect.defect_applicability(meta, product=product, version=version)
        applicability = _applicability(affected)
    actions = tuple(name for _aid, name in (getattr(hit, "actions", ()) or ()) if name)
    entry_way = " ".join(str(_sections(meta).get(kbtypes.DEFECT_WORKAROUND_SECTION) or "").split())[:_WORKAROUND_MAX]
    workarounds, source = (actions, "graph") if actions else (((entry_way,), "entry") if entry_way else ((), ""))
    criteria = _criteria(meta, scope_note if in_scope is None else "")
    return DefectFinding(
        id=entry.id, title=entry.title, applicability=applicability, verdict=verdict,
        version=str(version or "").strip(), affected_versions=_text(meta.get("affected_versions")),
        fixed_in=_text(meta.get("fixed_in")), vendor_status=_text(meta.get("vendor_status")),
        workarounds=workarounds, workaround_source=source, criteria=criteria,
        symptom=hit.symptom, rootcause=hit.rootcause,
        cases=tuple(c.split(":", 1)[1] if c.startswith("case:") else c for c in hit.cases),
        sources=tuple(hit.sources), file=getattr(entry, "file", ""))


def path_refs(graph: Any, symptom_ids: Sequence[str], today: str, catalog: Callable[[], Any],
              env_meta: Callable[[], Mapping[str, Any]], limit: int,
              safe: Callable[[Callable[[], Any]], Any]) -> Tuple[List[PathRef], List[str]]:
    """检索层入口:现象节点 → 走到已知缺陷的路径(PathRef.defect 带 DefectFinding.to_dict())+ 说明。
    catalog / env_meta 是取目录、取本实例画像的函数——有命中才去读。图没有 defect_paths(旧替身)、没有命中、
    目录读不了,都是空;永不抛(safe 由调用方给,出错返回 None)。"""
    fn = getattr(graph, "defect_paths", None)
    if fn is None or not symptom_ids:
        return [], []
    hits = safe(lambda: fn(symptom_ids, today=today)) or []
    if not hits:
        return [], []
    try:
        return _refs(hits, symptom_ids, safe(catalog), safe(env_meta) or {}, limit, safe)
    except Exception as exc:                          # noqa: BLE001  缺陷路径是附加的,坏条目不许炸掉整节
        return [], [f"已知缺陷路径未列出:{exc}"]


def _refs(hits: Sequence[Any], symptom_ids: Sequence[str], cat: Any, meta: Mapping[str, Any], limit: int,
          safe: Callable[[Callable[[], Any]], Any]) -> Tuple[List[PathRef], List[str]]:
    by_id = (safe(cat.by_id) or {}) if cat is not None else {}
    rank = {sid: i for i, sid in enumerate(symptom_ids)}
    product, version = str(meta.get("product") or ""), str(meta.get("version") or "")
    deployment = str(meta.get("deployment") or "")
    refs: List[PathRef] = []
    missing: List[str] = []
    for h in sorted(hits, key=lambda p: (rank.get(p.symptom_id, 99), -len(p.cases))):
        kd = h.defect_id.split(":", 1)[-1]
        f = judge(h, by_id.get(kd), product, version, deployment)
        if f is None:
            missing.append(kd)
            continue
        if len(refs) < int(limit):
            refs.append(PathRef(symptom=h.symptom, rootcause=h.rootcause, action="；".join(f.workarounds),
                                cases=f.cases, sources=tuple(h.sources), defect=f.to_dict()))
    notes = [f"图谱里的已知缺陷 {'、'.join(dict.fromkeys(missing))} 在缺陷条目里找不到,未列出(知识库没登记的不归为缺陷)"] \
        if missing else []
    return refs, notes


def findings_of(item: Any) -> Tuple[Dict[str, Any], ...]:
    """一组引用(FindingRefs)里走到已知缺陷的路径 → DefectFinding.to_dict() 列表,给首诊包与证据门取用。"""
    return tuple(dict(p.defect) for p in (getattr(item, "paths", ()) or ()) if getattr(p, "defect", None))
