"""已知缺陷归因的证据门(v1.7.3)。

模型要把问题归为知识库登记的已知缺陷时,在 kb_adoption.defect_verdict 写结论(「确认是已知缺陷 KD-xxx」或
「疑似 KD-xxx」),在 kb_adoption.defect_evidence 按鉴别条件的条号填本次实测编号({"1": ["E3"], "2": ["E5"]})。
写「确认是已知缺陷」要三件齐:

  (a) 知识库登记了这条缺陷,且本次检索命中了它(首诊包 kb_hits["defects"]);
  (b) 实例版本在受影响范围内、没有被修复版本排除;条目写明的产品系列 / 部署形态与本实例不符的,不适用、不出结论;
  (c) 鉴别条件逐条有本次实测读数(版本那条可填 ENV,指环境画像里的实例版本;部署形态那条要有现场读数)。

缺 (a) 或 (c) 退回,提示照做即可通过(补齐读数,或去掉缺陷归因);修正机会用完时由 submission.DefectCloseOut
去掉缺陷归因、按一般原因或「还不能确定根因」收口。只缺 (b) 时只许写「疑似 KD-xxx」并写下一步核对实例版本和补丁情况。
首诊命中了缺陷、而判断没有归因的,照常通过:版本适用不等于命中,写作素材里也不出缺陷的话。

正文(根因、机制、处置、解读)里把问题归为缺陷的说法同样要有归因撑着:没有 defect_verdict 归因、或点了另一条编号的退回。
否定句(「不是 / 排除 / 不适用 / 未命中 KD-xxx」)不算归因。
"""
from __future__ import annotations

import re
from dataclasses import dataclass, replace
from typing import Any, Dict, Iterator, List, Mapping, Optional, Sequence, Tuple

from ..kb import defect_match as kbdefect
from ..kb import defect_path as kbdpath
from ..kb import text as kbtext
from ..kb import types as kbtypes
from ..kb import versions as kbversions
from . import grounding
from .schema import StructuredJudgment

RULE_PREFIX = "gate4.defect_"
FIELD = "kb_adoption.defect_verdict"
ENV_REF = "ENV"
KD_RE = re.compile(r"KD-\d{4}")
_NEGATION = re.compile(r"不是|并非|不属于|不归为|不能归为|不应归为|排除|不适用|未命中|没有命中|没命中|无关|不涉及|"
                       r"未发现|没有发现|没发现|不像是|不成立")
_SUSPECT = re.compile(r"疑似|可能是|怀疑")
_DEFECT_WORD = re.compile(r"(?:内核|已知|数据库|产品)缺陷")
_CLAUSE = re.compile(r"[^。；;！!？?\n，,]+")
_SENTENCE_END = re.compile(r"(?<=[。；;！!？?\n])")
_VERSION_ITEM = re.compile(r"版本|version", re.I)
_PG_PREFIX = re.compile(r"PostgreSQL\s*[\d.]+", re.I)
# 不当归因看的字段:采用说明本身、排查过程(排除项)、复查目标、转述的用户原话、处置里抄的知识原文条件
_SKIP_FIELDS = ("kb_adoption", "investigation_trace", "followups", "facts")
_SKIP_LEAF = re.compile(r"\.kb_conditions(?:\[\d+\])?$")
_EXCERPT = 40
_NOT_ATTRIBUTED = "清空 defect_verdict、去掉正文里的缺陷说法，按一般原因写"


@dataclass(frozen=True)
class Claim:
    id: str                 # KD-NNNN
    suspected: bool         # 写的是「疑似」


@dataclass(frozen=True)
class DefectInfo:
    """一条缺陷在本次台账与知识库里的样子:检索命中的那条(record)与条目原文(entry,目录可用时)。"""
    id: str
    title: str
    meta: Mapping[str, Any]
    record: Optional[Mapping[str, Any]]
    registered: bool


# ---------------------------------------------------------------- 说法解析

def mentions(text: str) -> Tuple[Tuple[str, ...], bool, bool]:
    """一段话里肯定说到的缺陷编号(否定分句里的不算)、有没有「疑似」、有没有说了缺陷却没点编号。"""
    ids: List[str] = []
    suspect = bare = False
    for clause in _CLAUSE.findall(text or ""):
        if _NEGATION.search(clause):
            continue
        found = KD_RE.findall(clause)
        ids.extend(found)
        suspect = suspect or bool(_SUSPECT.search(clause))
        bare = bare or (not found and bool(_DEFECT_WORD.search(clause)))
    return tuple(dict.fromkeys(ids)), suspect, bare


def claimed(judgment: StructuredJudgment) -> Optional[Claim]:
    """defect_verdict 里归因的那一条;没有归因、或点了几条(证据门另行退回)返回 None。"""
    ids, suspect, _bare = mentions(judgment.kb_adoption.defect_verdict)
    return Claim(ids[0], suspect) if len(ids) == 1 else None


def _prose(judgment: StructuredJudgment) -> Iterator[Tuple[str, str]]:
    data = judgment.to_dict()
    if data.get("root_causes"):
        data.pop("root_cause", None)
    for key in _SKIP_FIELDS:
        data.pop(key, None)
    yield from ((f, t) for f, t in grounding.strings(data) if not _SKIP_LEAF.search(f))


# ---------------------------------------------------------------- 本实例与缺陷条目

def instance(ledger: Any, env_profile: Any = None, env_version: str = "") -> Tuple[str, str]:
    """(产品系列, 实例版本):画像优先,没有时从台账的环境摘要取(version() 原文前面的 PostgreSQL x.y 不当产品)。"""
    summary = str(getattr(ledger, "env_summary", "") or "")
    version = str(env_version or "").strip() or kbversions.kernel_release(summary)
    layer = env_profile.get("version_layer") if isinstance(env_profile, Mapping) else getattr(env_profile, "version_layer", None)
    product = (layer.get("product") if isinstance(layer, Mapping) else getattr(layer, "product", "")) if layer else ""
    return str(product or "").strip() or kbversions.family(_PG_PREFIX.sub("", summary)), version


def hit_ids(ledger: Any) -> Tuple[str, ...]:
    rows = (getattr(ledger, "kb_hits", None) or {}).get("defects") or ()
    return tuple(dict.fromkeys(str(r["id"]) for r in rows if isinstance(r, Mapping) and r.get("id")))


def info(defect_id: str, ledger: Any, catalog: Any) -> DefectInfo:
    rows = (getattr(ledger, "kb_hits", None) or {}).get("defects") or ()
    record = next((r for r in rows if isinstance(r, Mapping) and r.get("id") == defect_id), None)
    entry = catalog.find(defect_id) if catalog is not None else None
    if entry is not None and (getattr(entry, "type", "") != "defect" or getattr(entry, "archived", False)):
        entry = None
    title = (entry.title if entry is not None else str((record or {}).get("title") or "")).strip()
    registered = entry is not None or (catalog is None and record is not None)
    return DefectInfo(defect_id, title, dict(entry.meta or {}) if entry is not None else {}, record, registered)


def _version(d: DefectInfo, product: str, version: str) -> Tuple[Optional[bool], str]:
    if d.meta:
        return kbdefect.defect_applicability(d.meta, product=product, version=version)
    state = str((d.record or {}).get("applicability") or "")
    affected = True if state == kbdpath.CONFIRMED else False if state == kbdpath.SUSPECTED else None
    return affected, str((d.record or {}).get("verdict") or "本环境是否受影响未知")


def _needs_deployment(d: DefectInfo) -> str:
    """条目只限某种部署形态、而首诊没认定本实例就是它(检索那条带着部署形态这一条,或只是条目检索命中)时,返回那种形态。"""
    wanted = kbdefect.deployment_of(d.meta) if d.meta else ""
    crit = (d.record or {}).get("criteria")
    listed = isinstance(crit, (list, tuple)) and any(str(c).startswith(kbdpath.DEPLOYMENT_CRITERION) for c in crit)
    return wanted if wanted and (listed or not isinstance(crit, (list, tuple))) else ""


def criteria(d: DefectInfo) -> List[str]:
    """逐条的鉴别条件(条目「鉴别条件」,没写时用「复现条件」);部署形态要现场核对时追加一条。"""
    sections = d.meta.get("sections") if isinstance(d.meta.get("sections"), Mapping) else {}
    if not sections:                    # 没有条目原文(没给知识库目录):检索那条的逐条原样用,部署形态那条也在里面
        return [str(c) for c in (d.record or {}).get("criteria") or () if str(c).strip()]
    items = list(kbdpath.criteria_items(sections.get("鉴别条件") or sections.get("复现条件") or ""))
    deploy = _needs_deployment(d)
    return items + ([f"{kbdpath.DEPLOYMENT_CRITERION}只限 {deploy}"] if deploy else [])


def workarounds(d: DefectInfo) -> Tuple[str, ...]:
    """规避措施:检索那条带的(图上 handled_by 的处置,或条目「规避办法」);没有时取条目原文。"""
    listed = tuple(str(w) for w in (d.record or {}).get("workarounds") or () if str(w).strip())
    if listed:
        return listed
    sections = d.meta.get("sections") if isinstance(d.meta.get("sections"), Mapping) else {}
    way = " ".join(str(sections.get(kbtypes.DEFECT_WORKAROUND_SECTION) or "").split())[:200]
    return (way,) if way else ()


def fixed_in(d: DefectInfo) -> str:
    raw = d.meta.get("fixed_in") if d.meta else (d.record or {}).get("fixed_in")
    return ", ".join(str(v) for v in raw) if isinstance(raw, (list, tuple)) else str(raw or "")


# ---------------------------------------------------------------- 鉴别读数

def _tokens(text: str) -> set:
    return {t for t in kbtext.query_tokens(text) if len(t) >= 2 and not t.isdigit()}


def _related(item: str, rows: Sequence[Any]) -> bool:
    """所引读数与这一条鉴别条件沾边:共有的词至少两个(这一条本身不到两个词时一个);只拦毫不相干的引用。"""
    wanted = _tokens(item)
    if not wanted:
        return True
    seen = set(kbtext.tokenize(" ".join(grounding.item_text(r) for r in rows)))
    return len(wanted & seen) >= min(2, len(wanted))


def _item_problem(item: str, ids: Sequence[str], ledger: Any, version: str) -> str:
    if not ids:
        return "没填实测编号"
    by_id = ledger.by_id()
    rows = []
    for eid in ids:
        if eid.upper() == ENV_REF:
            if item.startswith(kbdpath.DEPLOYMENT_CRITERION) or not _VERSION_ITEM.search(item) or not version:
                return "ENV 只能用于版本那一条（实例版本已知时）"
            continue
        row = by_id.get(eid)
        if row is None or row.kind != "measured" or not row.confirmed:
            return f"{eid} 不是本次已确认的实测"
        rows.append(row)
    return "" if not rows or _related(item, rows) else f"所引 {'、'.join(ids)} 与这一条对不上"


def missing_criteria(d: DefectInfo, judgment: StructuredJudgment, ledger: Any, version: str) -> List[str]:
    given = judgment.kb_adoption.defect_evidence_map()
    out = []
    for n, item in enumerate(criteria(d), 1):
        problem = _item_problem(item, given.get(str(n), ()), ledger, version)
        if problem:
            excerpt = item if len(item) <= _EXCERPT else item[:_EXCERPT] + "…"
            out.append(f"第 {n} 条「{excerpt}」{problem}")
    return out


def evidence_ids(judgment: StructuredJudgment) -> Tuple[str, ...]:
    """归因所引的鉴别读数编号(ENV 不算),给写作素材列依据、不落进禁提。"""
    return tuple(dict.fromkeys(e for _k, ids in judgment.kb_adoption.defect_evidence for e in ids
                               if e.upper() != ENV_REF))


# ---------------------------------------------------------------- 证据门

def _bare_message(ledger: Any) -> str:
    hits = hit_ids(ledger)
    if not hits:
        return "本次检索没有命中已知缺陷，不归为缺陷：" + _NOT_ATTRIBUTED
    return "说了缺陷却没点名编号：要归因就点名本次命中的 KD 编号（本次命中：%s）；否则%s" % ("、".join(hits), _NOT_ATTRIBUTED)


def _text_errors(judgment: StructuredJudgment, claim: Optional[Claim]) -> Iterator[Tuple[str, str, str]]:
    for field, text in _prose(judgment):
        ids, _suspect, bare = mentions(text)
        if claim is None and (ids or bare):
            named = "（%s）" % "、".join(ids) if ids else ""
            yield (field, "gate4.defect_text",
                   "这里把问题归为已知缺陷%s，但 kb_adoption.defect_verdict 没有归因：要归因就在 defect_verdict 写"
                   "「确认是已知缺陷 KD-xxx」或「疑似 KD-xxx」、defect_evidence 按条号填实测编号；不归因就去掉这句缺陷说法" % named)
        elif claim is not None and any(i != claim.id for i in ids):
            other = "、".join(i for i in ids if i != claim.id)
            yield (field, "gate4.defect_text",
                   "这里点名的 %s 与 defect_verdict 归因的 %s 不是同一条：一次只归因一条，去掉另一条的说法" % (other, claim.id))


def gate_errors(ledger: Any, judgment: StructuredJudgment, catalog: Any = None, *, env_profile: Any = None,
                env_version: str = "") -> Iterator[Tuple[str, str, str]]:
    """(字段, 规则, 退回说明)。没有缺陷说法时什么都不出。"""
    ids, suspect, bare = mentions(judgment.kb_adoption.defect_verdict)
    if len(ids) > 1:
        yield FIELD, "gate4.defect_text", "一次只归因一条已知缺陷：defect_verdict 里点了 %s，只留鉴别读数最全的那一条" % "、".join(ids)
        return
    claim = Claim(ids[0], suspect) if ids else None
    yield from _text_errors(judgment, claim)
    if claim is None:
        if bare:
            yield FIELD, "gate4.defect_unregistered", _bare_message(ledger)
        return
    yield from _claim_errors(claim, ledger, judgment, catalog, *instance(ledger, env_profile, env_version))


def _claim_errors(claim: Claim, ledger: Any, judgment: StructuredJudgment, catalog: Any, product: str,
                  version: str) -> Iterator[Tuple[str, str, str]]:
    d = info(claim.id, ledger, catalog)
    if d.meta:
        in_scope, why = kbdefect.defect_scope(d.meta, product=product)
        if in_scope is False:
            yield FIELD, "gate4.defect_not_applicable", "%s %s，不出结论：%s" % (
                claim.id, re.sub(r"^不适用本环境[:：]", "不适用本实例：", why), _NOT_ATTRIBUTED)
            return
    if not d.registered or d.record is None:
        where = "知识库没有登记" if not d.registered else "本次检索没有命中"
        hits = "、".join(hit_ids(ledger)) or "无"
        yield FIELD, "gate4.defect_unregistered", "%s %s（本次命中的已知缺陷：%s），不归为缺陷：%s" % (
            claim.id, where, hits, _NOT_ATTRIBUTED)
        return
    affected, verdict = _version(d, product, version)
    if claim.suspected:
        return
    if affected is not True:
        yield FIELD, "gate4.defect_version", (
            "%s：%s，版本不在已确认的受影响范围，不能写「确认是已知缺陷」：defect_verdict 改写「疑似 %s」"
            "（下一步核对实例版本和补丁情况），或%s" % (claim.id, verdict, claim.id, _NOT_ATTRIBUTED))
        return
    if not criteria(d):
        yield FIELD, "gate4.defect_criteria", "%s 的条目没写鉴别条件，核对不了，只能写「疑似 %s」，或%s" % (
            claim.id, claim.id, _NOT_ATTRIBUTED)
        return
    missing = missing_criteria(d, judgment, ledger, version)
    if missing:
        first = re.search(r"第 (\d+) 条", missing[0]).group(1)
        yield "kb_adoption.defect_evidence", "gate4.defect_criteria", (
            "%s 的鉴别条件还缺本次实测读数：%s。逐条取到本次读数后在 kb_adoption.defect_evidence 按条号填实测编号"
            "（如 {\"%s\":[\"E5\"]}；版本那条可填 \"ENV\"）；取不到就不归为该缺陷：%s" % (
                claim.id, "；".join(missing), first, _NOT_ATTRIBUTED))


# ---------------------------------------------------------------- 通过之后的写法

def canonical(judgment: StructuredJudgment, ledger: Any, catalog: Any = None, env_version: str = "") -> str:
    """证据门通过后 defect_verdict 的写法(点名缺陷那一句);没有归因返回空串。"""
    claim = claimed(judgment)
    if claim is None:
        return ""
    d = info(claim.id, ledger, catalog)
    name = f"{claim.id}（{d.title}）" if d.title else claim.id
    if not claim.suspected:
        return f"确认是已知缺陷 {name}"
    product, version = instance(ledger, None, env_version)
    affected, why = _version(d, product, version)
    if affected is True:
        return f"疑似 {name}：{why}，鉴别条件还没有逐条核对，下一步逐条核对鉴别条件"
    return f"疑似 {name}：{why if version else '实例版本未知'}，{kbdpath.NEXT_STEP}"


def conclusion(judgment: StructuredJudgment, ledger: Any, catalog: Any = None) -> Tuple[str, ...]:
    """按产品口径排好的三句:规避措施 → 点名缺陷(defect_verdict 已是规范写法)→ 修复版本与升级审批;没有归因为空。"""
    claim = claimed(judgment)
    if claim is None:
        return ()
    d = info(claim.id, ledger, catalog)
    ways = workarounds(d)
    avoid = "；".join(ways) if ways else "知识库未登记规避措施"
    naming = judgment.kb_adoption.defect_verdict or canonical(judgment, ledger, catalog)
    return (f"规避：{avoid}", naming, kbdpath.fix_note(fixed_in(d)))


# ---------------------------------------------------------------- 收口时去掉缺陷归因

def _without_defect(text: str) -> str:
    parts = [p for p in _SENTENCE_END.split(text) if p]
    kept = [p for p in parts if not any(mentions(p)[i] for i in (0, 2))]
    return "".join(kept).strip()


def _strip_value(value: Any, key: str = "") -> Any:
    if key == "kb_conditions":
        return value
    if isinstance(value, str):
        return _without_defect(value)
    if isinstance(value, Mapping):
        return _titled({k: _strip_value(v, k) for k, v in value.items()}, value)
    if isinstance(value, list):
        return [_strip_value(v) for v in value]
    return value


def _titled(root: Dict[str, Any], before: Mapping[str, Any]) -> Dict[str, Any]:
    """根因标题整句都是缺陷说法、去空了时,用所指对象当标题。"""
    if "title" in root and before.get("title") and not root["title"]:
        return {**root, "title": root.get("primary_object") or ""}
    return root


def strip(judgment: StructuredJudgment) -> StructuredJudgment:
    """去掉缺陷归因:清空 defect_verdict / defect_evidence,正文里肯定说到缺陷的句子一并去掉(根因标题去空时用所指对象)。"""
    data = {key: value if key in _SKIP_FIELDS else _strip_value(value, key) for key, value in judgment.to_dict().items()}
    kb = replace(judgment.kb_adoption, defect_verdict="", defect_evidence=())
    return replace(StructuredJudgment.from_dict(data), kb_adoption=kb)


def has_defect_violation(violations: Sequence[Any]) -> bool:
    return any(str(getattr(v, "rule", "")).startswith(RULE_PREFIX) for v in violations)
