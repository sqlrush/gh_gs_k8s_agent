"""<kb>/graph/*.yaml(强类型三元组)与 graph/canonical.yaml(实体别名表)—— 解析、归一、校验。

三元组是图的真相;Neo4j 里的节点/边由它重建。每条边:
    src {kind, name[, canonical]} —rel→ dst {kind, name[, canonical]}
    confidence(0..1)· source(出处,必填)· case(案例 ID)· valid_from / valid_to · status
    · superseded_by(可选:handled_by 边的处置被哪个案例取代,与 valid_to 一起写,见 supersede.py)
status:accepted(用户在选择列表里接受)| candidate(模型提出,未确认)| rejected。
只有 accepted 且 confidence=1.0 的边进「本行历史路径」;candidate 只作"未确认"参照;rejected 不入库。

节点 id = canonical:先查别名表,查不到就按 kind + 归一化名字生成。同一个对象的不同叫法
(核心账户表 / core_acct / CORE_ACCT)必须落到同一个 id——否则图里就是三个孤岛。

案例节点 id 以 cases/ 里的案例 ID 为准(indexer 按 case:<案例ID> 原样建节点):三元组里的案例节点照例写
canonical: case:<案例ID>;没写或大小写不一致时,load_triples 按宽松键(不计大小写、全半角、空白)对齐到登记的
案例 ID,仍对不上的报 warn(孤立案例节点)。

已知缺陷节点 id 固定是 defect:KD-NNNN(name 或 canonical 里写缺陷编号),必须对上 defects/ 里登记过的条目;
只许 rootcause -identified_as-> defect 与 defect -handled_by-> action 两种边(见 defect_shape_error)。
"""
from __future__ import annotations

import pathlib
import re
from dataclasses import dataclass, replace
from typing import Dict, Iterable, List, Optional, Sequence, Set, Tuple

import yaml

from . import store_graph as sg
from . import text as kbtext

STATUSES = ("accepted", "candidate", "rejected")
_DATE_RE = re.compile(r"^\d{4}-\d{2}-\d{2}$")
_IDENT_RE = re.compile(r"^[a-z0-9_][a-z0-9_.:]*$")
_DEFECT_NO_RE = re.compile(r"KD-\d{4}", re.I)
_DEFECT_ID_RE = re.compile(r"defect:KD-\d{4}")


@dataclass(frozen=True)
class NodeRef:
    kind: str
    name: str
    canonical: str          # 节点 id

    @property
    def id(self) -> str:
        return self.canonical


@dataclass(frozen=True)
class Triple:
    src: NodeRef
    rel: str
    dst: NodeRef
    confidence: float
    source: str
    case_id: str = ""
    valid_from: str = ""
    valid_to: str = ""
    status: str = "accepted"
    file: str = ""
    superseded_by: str = ""     # 处置被哪个案例取代(配 valid_to,见 supersede.py)

    @property
    def in_path(self) -> bool:
        """能否进入确定性推理(路径小节)。组图后边上带着 status,路径查询按同一口径(sg.confirmed)。"""
        return sg.confirmed(self.status, self.confidence)


# ---------------------------------------------------------------- canonical

def slug(name: str) -> str:
    """归一化名字:全角→半角、小写、空白折叠为 _;中文保留。"""
    s = kbtext.normalize(name)
    s = re.sub(r"[\s]+", "_", s)
    s = re.sub(r"[^\w.:\-一-鿿]+", "", s)
    return s.strip("_") or "unnamed"


def canonical_id(kind: str, name: str, aliases: Dict[str, str]) -> str:
    """别名表命中 → 表里的 id;否则 kind:slug(name)。标识符类(对象/GUC/等待事件)直接用小写原名。"""
    key = kbtext.normalize(name)
    if key in aliases:
        return aliases[key]
    if kind == sg.DEFECT:                      # 缺陷节点按编号:「KD-0001」「KD-0001 某某争用」都落到 defect:KD-0001
        m = _DEFECT_NO_RE.search(name)
        return f"{sg.DEFECT}:{m.group(0).upper()}" if m else f"{kind}:{slug(name)}"
    if kind in ("object", "guc", "wait_event", "error", "component") and _IDENT_RE.match(key):
        return f"{kind}:{key}"
    return f"{kind}:{slug(name)}"


def load_canonical(kb: pathlib.Path) -> Tuple[Dict[str, str], List[Tuple[str, str]]]:
    """canonical.yaml:`<id>: [别名, …]` → {normalize(别名): id}。"""
    path = kb / "graph" / "canonical.yaml"
    findings: List[Tuple[str, str]] = []
    if not path.is_file():
        return {}, findings
    try:
        data = yaml.safe_load(path.read_text(encoding="utf-8")) or {}
    except (OSError, yaml.YAMLError) as exc:
        return {}, [("error", f"graph/canonical.yaml 解析失败:{exc}")]
    if not isinstance(data, dict):
        return {}, [("error", "graph/canonical.yaml 顶层必须是 `<节点id>: [别名…]` 映射")]
    aliases: Dict[str, str] = {}
    for cid, names in data.items():
        cid = str(cid)
        if ":" not in cid or cid.split(":", 1)[0] not in sg.NODE_KINDS:
            findings.append(("error", f"graph/canonical.yaml: 节点 id `{cid}` 必须形如 <kind>:<名>,kind ∈ {'/'.join(sg.NODE_KINDS)}"))
            continue
        for n in (names or []):
            key = kbtext.normalize(str(n))
            if key in aliases and aliases[key] != cid:
                findings.append(("error", f"graph/canonical.yaml: 别名「{n}」同时指向 {aliases[key]} 与 {cid}"))
                continue
            aliases[key] = cid
        aliases.setdefault(kbtext.normalize(cid.split(":", 1)[1]), cid)
    return aliases, findings


# ---------------------------------------------------------------- triples

def _node_ref(raw, aliases: Dict[str, str], where: str, errors: List[str]) -> Optional[NodeRef]:
    if not isinstance(raw, dict):
        errors.append(f"{where}: 节点必须是 {{kind, name}} 映射")
        return None
    kind = str(raw.get("kind") or "").strip()
    name = str(raw.get("name") or "").strip()
    if kind not in sg.NODE_KINDS:
        errors.append(f"{where}: kind `{kind}` 非法,只能是 {'/'.join(sg.NODE_KINDS)}")
        return None
    if not name:
        errors.append(f"{where}: 节点缺 name")
        return None
    canonical = str(raw.get("canonical") or "").strip() or canonical_id(kind, name, aliases)
    if not canonical.startswith(kind + ":"):
        errors.append(f"{where}: canonical `{canonical}` 的前缀必须是 `{kind}:`")
        return None
    if kind == sg.DEFECT and not _DEFECT_ID_RE.fullmatch(canonical):
        errors.append(f"{where}: 缺陷节点 `{canonical}` 要写成 defect:KD-NNNN(name 或 canonical 里写已登记缺陷的编号)")
        return None
    return NodeRef(kind=kind, name=name, canonical=canonical)


def defect_shape_error(src_kind: str, rel: str, dst_kind: str) -> str:
    """缺陷相关的边只有两种:rootcause -identified_as-> defect、defect -handled_by-> action。不合法返回原因。"""
    if rel == sg.IDENTIFIED_AS and (src_kind, dst_kind) != ("rootcause", sg.DEFECT):
        return f"identified_as 只能从根因指向已知缺陷(rootcause → defect),这里是 {src_kind} → {dst_kind}"
    if dst_kind == sg.DEFECT and rel != sg.IDENTIFIED_AS:
        return f"指向已知缺陷的边只能是 identified_as(根因 → 缺陷),这里是 {rel}"
    if src_kind == sg.DEFECT and (rel, dst_kind) != ("handled_by", "action"):
        return f"已知缺陷只能经 handled_by 指向规避处置(defect → action),这里是 {rel} → {dst_kind}"
    return ""


def registered_defects(kb: pathlib.Path) -> Dict[str, str]:
    """defects/ 里校验通过的缺陷条目:编号 → 「标题(受影响 X,修复 Y)」。有 error 的条目不算登记。"""
    from . import types as kbtypes
    items, _ = kbtypes.load_items(kb, [sg.DEFECT])
    out: Dict[str, str] = {}
    for i in items:
        fixed = str(i.meta.get("fixed_in") or "").strip()
        out[i.id] = f"{i.title}(受影响 {i.meta.get('affected_versions')}" + (f",修复 {fixed})" if fixed else ")")
    return out


def candidate_defect_error(src: Dict, rel: str, dst: Dict, aliases: Dict[str, str], registered: Dict[str, str]) -> str:
    """导入候选边(review 用,节点是 {kind, name} 原样)里的缺陷规则:边的形状 + 缺陷必须已登记。合法返回空串。"""
    sk, dk = str(src.get("kind") or "symptom"), str(dst.get("kind") or "rootcause")
    why = defect_shape_error(sk, rel, dk)
    if why:
        return why
    for kind, name in ((sk, src.get("name")), (dk, dst.get("name"))):
        cid = canonical_id(kind, str(name or ""), aliases) if kind == sg.DEFECT else ""
        if cid and (not _DEFECT_ID_RE.fullmatch(cid) or cid.split(":", 1)[1] not in registered):
            return f"已知缺陷「{name}」在 defects/ 里没有登记——知识库没登记的缺陷不连边(先登记缺陷条目,或删掉这条边)"
    return ""


def defect_link_findings(triples: Sequence["Triple"], sections: Dict[str, Dict[str, str]]) -> List[Tuple[str, str]]:
    """validate 用:进了图谱的已知缺陷缺规避措施或鉴别依据时提醒(warn,不阻断)。sections:缺陷编号 → 条目小节。"""
    from . import types as kbtypes
    linked = {t.dst.id for t in triples if t.rel == sg.IDENTIFIED_AS and t.in_path}
    handled = {t.src.id for t in triples if t.src.kind == sg.DEFECT and t.rel == "handled_by" and t.in_path}
    out: List[Tuple[str, str]] = []
    for did in sorted(linked):
        kd = did.split(":", 1)[1]
        sec = sections.get(kd) or {}
        if did not in handled and not str(sec.get(kbtypes.DEFECT_WORKAROUND_SECTION) or "").strip():
            out.append(("warn", f"graph: 已知缺陷 {kd} 进了图谱,但既没有规避处置边({did} -handled_by-> action),"
                                f"条目里也没有「## {kbtypes.DEFECT_WORKAROUND_SECTION}」——路径结论写不出规避措施"))
        if not any(str(sec.get(k) or "").strip() for k in kbtypes.DEFECT_CRITERIA_SECTIONS):
            out.append(("warn", f"graph: 已知缺陷 {kd} 进了图谱,条目里没有鉴别依据(## {' / '.join(kbtypes.DEFECT_CRITERIA_SECTIONS)})"
                                f"——现场读数无从对照,不能据此归为该缺陷"))
    return out


def parse_triples(data, aliases: Dict[str, str], file: str) -> Tuple[List[Triple], List[str]]:
    errors: List[str] = []
    out: List[Triple] = []
    if data is None:
        return out, errors
    if not isinstance(data, list):
        return out, [f"{file}: 顶层必须是三元组列表"]
    for i, raw in enumerate(data):
        where = f"{file}[{i}]"
        if not isinstance(raw, dict):
            errors.append(f"{where}: 三元组必须是键值映射")
            continue
        src = _node_ref(raw.get("src"), aliases, where + ".src", errors)
        dst = _node_ref(raw.get("dst"), aliases, where + ".dst", errors)
        rel = str(raw.get("rel") or "").strip()
        if rel not in sg.REL_TYPES:
            errors.append(f"{where}: rel `{rel}` 非法,只能是 {'/'.join(sg.REL_TYPES)}(没有共现边)")
        try:
            confidence = float(raw.get("confidence"))
        except (TypeError, ValueError):
            errors.append(f"{where}: confidence 缺失或不是数字")
            confidence = -1.0
        if not 0.0 <= confidence <= 1.0:
            errors.append(f"{where}: confidence {confidence} 必须在 0..1")
        source = str(raw.get("source") or "").strip()
        if not source:
            errors.append(f"{where}: 缺 source(出处必填,没出处的边不入图)")
        # 没写 status 按 accepted:这是三元组文件一直以来的格式约定(Triple 的缺省也是它)——
        # kb.py apply 落盘时三种状态都显式写,省略 status 的只有用户自己手写进来的边,视同他确认过。
        # 派生索引(Neo4j)里没有 status 的边则相反,按候选处理,见 store_graph.EdgeRow。
        status = str(raw.get("status") or "accepted").strip()
        if status not in STATUSES:
            errors.append(f"{where}: status `{status}` 只能是 {'/'.join(STATUSES)}")
        vf = str(raw.get("valid_from") or "").strip()
        vt = str(raw.get("valid_to") or "").strip()
        for label, v in (("valid_from", vf), ("valid_to", vt)):
            if v and not _DATE_RE.match(v):
                errors.append(f"{where}: {label} `{v}` 不是 YYYY-MM-DD")
        shape = defect_shape_error(src.kind, rel, dst.kind) if src is not None and dst is not None else ""
        if shape:
            errors.append(f"{where}: {shape}")
        if (src is None or dst is None or rel not in sg.REL_TYPES or confidence < 0 or not source
                or status not in STATUSES or shape):
            continue
        out.append(Triple(src=src, rel=rel, dst=dst, confidence=confidence, source=source,
                          case_id=str(raw.get("case") or "").strip(), valid_from=vf, valid_to=vt,
                          status=status, file=file,
                          superseded_by=str(raw.get("superseded_by") or "").strip()))
    return out, errors


def iter_graph_files(kb: pathlib.Path) -> List[pathlib.Path]:
    root = kb / "graph"
    if not root.is_dir():
        return []
    return sorted(p for p in root.rglob("*.yaml") if p.is_file() and p.name != "canonical.yaml")


def _case_index(case_ids: Iterable[str]) -> Dict[str, Optional[str]]:
    """登记案例 ID 的宽松键(slug:不计大小写、全半角、空白)→ 原 ID;两个 ID 撞同一个键记 None,不猜。"""
    out: Dict[str, Optional[str]] = {}
    for cid in case_ids:
        key = slug(cid)
        out[key] = cid if out.get(key, cid) == cid else None
    return out


def align_case_node(ref: NodeRef, known: Set[str], index: Dict[str, Optional[str]]) -> NodeRef:
    """案例节点对齐到登记的案例 ID:canonical_id 按 slug 小写化(case:s3-…-app-…),indexer 的案例节点保留原样
    (case:S3-…-APP-…),不对齐 exhibits 边就挂在孤立节点上。按 id 后半段、再按 name 找;找不到原样返回。"""
    if ref.kind != "case" or ref.id.split(":", 1)[1] in known:
        return ref
    for probe in (ref.id.split(":", 1)[1], ref.name):
        hit = index.get(slug(probe))
        if hit:
            return replace(ref, canonical=f"case:{hit}")
    return ref


def orphan_case_findings(triples: Sequence["Triple"], known: Set[str]) -> List[Tuple[str, str]]:
    """对不上任何登记案例的案例节点(每个节点报一次,warn:边照常入图,只是连不到案例文档与 involves 对象)。"""
    orphans: Dict[str, str] = {}
    for t in triples:
        for r in (t.src, t.dst):
            if r.kind == "case" and r.id.split(":", 1)[1] not in known:
                orphans.setdefault(r.id, t.file)
    return [("warn", f"{f}: 案例节点 `{nid}` 对不上 cases/ 里的任何案例——它的边挂在孤立节点上,连不到案例文档;"
                     f"在节点上写 `canonical: case:<案例ID>`(案例 ID 即 cases/*.md 的 id)")
            for nid, f in sorted(orphans.items())]


def load_triples(kb: pathlib.Path, case_ids: Optional[Sequence[str]] = None,
                 defect_ids: Optional[Iterable[str]] = None) -> Tuple[List[Triple], List[Tuple[str, str]]]:
    """全部三元组 + 发现。case_ids 给了就校验 case 引用存在,并把案例节点对齐到登记的案例 ID(align_case_node),
    仍对不上的报 warn(orphan_case_findings)。
    缺陷节点总要对上登记过的缺陷条目(defect_ids 不给就读 defects/):对不上的边报 error、不入图——
    知识库没登记的缺陷,不能经图谱被推理成「已知缺陷」。"""
    aliases, findings = load_canonical(kb)
    triples: List[Triple] = []
    seen: Dict[Tuple[str, str, str, str], str] = {}
    known = set(case_ids or [])
    index = _case_index(known) if case_ids is not None else {}
    defects: Optional[Set[str]] = set(defect_ids) if defect_ids is not None else None
    for path in iter_graph_files(kb):
        rel = str(path.relative_to(kb))
        try:
            data = yaml.safe_load(path.read_text(encoding="utf-8"))
        except UnicodeDecodeError:
            findings.append(("error", f"{rel}: 不是 UTF-8 编码"))
            continue
        except (OSError, yaml.YAMLError) as exc:
            findings.append(("error", f"{rel}: 解析失败:{exc}"))
            continue
        parsed, errors = parse_triples(data, aliases, rel)
        findings += [("error", e) for e in errors]
        for t in parsed:
            if case_ids is not None:
                t = replace(t, src=align_case_node(t.src, known, index), dst=align_case_node(t.dst, known, index))
            key = (t.src.id, t.rel, t.dst.id, t.source)
            if key in seen:
                findings.append(("error", f"{rel}: 边 {t.src.id} -{t.rel}-> {t.dst.id}(出处 {t.source})与 {seen[key]} 重复"))
                continue
            seen[key] = rel
            if case_ids is not None and t.case_id and t.case_id not in known:
                findings.append(("error", f"{rel}: 边引用的案例 `{t.case_id}` 不存在"))
                continue
            refs = [r.id.split(":", 1)[1] for r in (t.src, t.dst) if r.kind == sg.DEFECT]
            if refs and defects is None:
                defects = set(registered_defects(kb))
            missing = [k for k in refs if k not in (defects or set())]
            if missing:
                findings.append(("error", f"{rel}: 边 {t.src.name} -{t.rel}-> {t.dst.name} 指向的已知缺陷 "
                                          f"{'、'.join(missing)} 在 defects/ 里没有登记(或条目有 error)——先登记缺陷条目再连边"))
                continue
            if t.status == "candidate":
                findings.append(("warn", f"{rel}: 候选边 {t.src.name} -{t.rel}-> {t.dst.name} 尚未确认(不入路径)"))
            triples.append(t)
    if case_ids is not None:
        findings += orphan_case_findings(triples, known)
    return triples, findings


def nodes_of(triples: Sequence[Triple]) -> Dict[str, NodeRef]:
    """去重后的节点表(id → NodeRef);同一 id 多个 name 时取第一个出现的。"""
    out: Dict[str, NodeRef] = {}
    for t in triples:
        for ref in (t.src, t.dst):
            out.setdefault(ref.id, ref)
    return out
