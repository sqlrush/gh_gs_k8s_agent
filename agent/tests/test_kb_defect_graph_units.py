"""已知缺陷进图谱(D2a):schema 与校验、两种图模式的缺陷路径、版本适用性三态、检索与渲染、红线与契约、导入流程;
外加案例节点对齐(三元组里的案例节点没写 canonical 时按登记的案例 ID 对齐,对不上报孤立)。都不需要库。
"""
import importlib.util
import json
import pathlib
import shutil
import sys
from types import SimpleNamespace

import pytest

_ROOT = pathlib.Path(__file__).resolve().parents[1]
sys.path.insert(0, str(_ROOT))
_IMPORT = _ROOT / "skills" / "gaussdb-kb-import"
_SCRIPTS = _IMPORT / "scripts"
_SAMPLE = _IMPORT / "testdata" / "sample-kb"
sys.path.insert(0, str(_SCRIPTS))

from common.kb import config as kbconfig, defect_match as kbdefect, defect_path as kbdpath, env_weight  # noqa: E402
from common.kb import graphfiles as gf  # noqa: E402
from common.kb import query, render as kbrender, store_files as sf, store_graph as sg, versions as kbv  # noqa: E402
from tools import answer_check as ac, inject_red_lines as rl  # noqa: E402

KD3 = """---
id: KD-0003
type: defect
title: 测试缺陷:批量提交时 WALWriteLock 争用放大
topics: [wait]
source: 厂商通告 测试
affected_versions: 505.2.0–505.2.1.SPC0700
fixed_in: 505.2.1.SPC0800, 503.2.0.SPC1500
vendor_status: 已确认
applies:
  product: GaussDB 集中式
---
## 摘要
批量提交时 WALWriteLock 等待放大。
## 鉴别条件
提交速率高且 WALWriteLock 等待随之起落。
## 规避办法
应用侧合并小事务批量提交。
"""
EDGE = "- {{src: {{kind: {sk}, name: {sn}}}, rel: {rel}, dst: {{kind: {dk}, name: {dn}}}, confidence: 1.0, source: {src}{extra}}}\n"


def _edge(sk, sn, rel, dk, dn, src="defects/KD-0003.md#鉴别条件", extra=""):
    return EDGE.format(sk=sk, sn=sn, rel=rel, dk=dk, dn=dn, src=src, extra=extra)


CHAIN = (_edge("symptom", "提交高峰 WALWriteLock 等待冲高", "caused_by", "rootcause", "批量小事务放大 WALWriteLock 争用")
         + _edge("rootcause", "批量小事务放大 WALWriteLock 争用", "identified_as", "defect", "KD-0003"))
ACT = _edge("defect", "KD-0003", "handled_by", "action", "应用侧合并小事务", src="defects/KD-0003.md#规避办法")


def _kb(tmp_path, graph=CHAIN + ACT, defects=None):
    kb = tmp_path / "kb"
    for sub in ("graph", "defects", "cases"):
        (kb / sub).mkdir(parents=True, exist_ok=True)
    for name, text in (defects if defects is not None else {"KD-0003.md": KD3}).items():
        (kb / "defects" / name).write_text(text, encoding="utf-8")
    (kb / "graph" / "t.yaml").write_text(graph, encoding="utf-8")
    return kb


@pytest.fixture()
def sample(tmp_path):
    d = tmp_path / "sample"
    shutil.copytree(_SAMPLE, d)
    (d / "kb.yaml").write_text("embeddings: {source: none}\n", encoding="utf-8")
    return d


def _kbmain():
    if "kb" in sys.modules and getattr(sys.modules["kb"], "__file__", "").startswith(str(_SCRIPTS)):
        return sys.modules["kb"]
    spec = importlib.util.spec_from_file_location("kb", _SCRIPTS / "kb.py")
    mod = importlib.util.module_from_spec(spec)
    sys.modules["kb"] = mod
    spec.loader.exec_module(mod)
    return mod


def _errors(findings):
    return [m for lvl, m in findings if lvl == "error"]


# ---------------------------------------------------------------- schema / 校验

def test_schema_has_defect_kind_and_identified_as():
    assert sg.DEFECT in sg.NODE_KINDS and sg.LABELS[sg.DEFECT] == "Defect"
    assert sg.IDENTIFIED_AS in sg.REL_TYPES and sg.REL_LABELS[sg.IDENTIFIED_AS] == "IDENTIFIED_AS"
    assert gf.canonical_id("defect", "kd-0003 WALWriteLock 争用", {}) == "defect:KD-0003"
    assert gf.canonical_id("defect", "某种争用", {}) == "defect:某种争用"     # 没编号:后面 _node_ref 会拒


def test_legal_defect_edges_load(tmp_path):
    triples, findings = gf.load_triples(_kb(tmp_path))
    assert not _errors(findings)
    assert {(t.src.id, t.rel, t.dst.id) for t in triples} >= {
        ("rootcause:批量小事务放大_walwritelock_争用", "identified_as", "defect:KD-0003"),
        ("defect:KD-0003", "handled_by", "action:应用侧合并小事务")}


@pytest.mark.parametrize("edge, needle", [
    (_edge("symptom", "提交慢", "identified_as", "defect", "KD-0003"), "只能从根因指向已知缺陷"),
    (_edge("symptom", "提交慢", "caused_by", "defect", "KD-0003"), "只能是 identified_as"),
    (_edge("rootcause", "争用", "identified_as", "action", "合并事务"), "只能从根因指向已知缺陷"),
    (_edge("defect", "KD-0003", "caused_by", "rootcause", "争用"), "只能经 handled_by 指向规避处置"),
    (_edge("defect", "KD-0003", "handled_by", "rootcause", "争用"), "只能经 handled_by 指向规避处置"),
    (_edge("rootcause", "争用", "identified_as", "defect", "某种争用"), "defect:KD-NNNN"),
])
def test_illegal_defect_edges_rejected(tmp_path, edge, needle):
    triples, findings = gf.load_triples(_kb(tmp_path, graph=edge))
    assert not triples and any(needle in m for m in _errors(findings)), findings


def test_unregistered_or_broken_defect_is_refused(tmp_path):
    graph = CHAIN + _edge("rootcause", "另一机制", "identified_as", "defect", "KD-0009")
    triples, findings = gf.load_triples(_kb(tmp_path, graph=graph))
    assert any("KD-0009 在 defects/ 里没有登记" in m for m in _errors(findings))
    assert {t.dst.id for t in triples if t.rel == "identified_as"} == {"defect:KD-0003"}
    broken = KD3.replace("affected_versions: 505.2.0–505.2.1.SPC0700\n", "")         # 缺必填字段 = 条目有 error
    triples, findings = gf.load_triples(_kb(tmp_path / "b", defects={"KD-0003.md": broken}))
    assert not [t for t in triples if sg.DEFECT in (t.src.kind, t.dst.kind)] and _errors(findings)
    triples, _ = gf.load_triples(_kb(tmp_path / "c"), defect_ids=[])               # 调用方给的登记表为准
    assert not [t for t in triples if sg.DEFECT in (t.src.kind, t.dst.kind)]


def test_defect_link_findings_warn_on_missing_workaround_and_criteria(tmp_path):
    triples, _ = gf.load_triples(_kb(tmp_path, graph=CHAIN))
    full = {"KD-0003": {"鉴别条件": "提交速率高", "规避办法": "合并小事务"}}
    assert gf.defect_link_findings(triples, full) == []
    bare = gf.defect_link_findings(triples, {"KD-0003": {"摘要": "x"}})
    assert len(bare) == 2 and all(lvl == "warn" for lvl, _ in bare)
    assert "规避办法" in bare[0][1] and "鉴别依据" in bare[1][1]
    with_edge, _ = gf.load_triples(_kb(tmp_path / "e"))
    assert not [m for _, m in gf.defect_link_findings(with_edge, {"KD-0003": {"现象": "y"}}) if "规避" in m]


def test_candidate_defect_error_for_review():
    reg = {"KD-0003": "测试缺陷"}
    ok = gf.candidate_defect_error({"kind": "rootcause", "name": "争用"}, "identified_as",
                                   {"kind": "defect", "name": "KD-0003"}, {}, reg)
    assert ok == ""
    assert "没有登记" in gf.candidate_defect_error({"kind": "rootcause", "name": "争用"}, "identified_as",
                                                   {"kind": "defect", "name": "KD-0042"}, {}, reg)
    assert "handled_by" in gf.candidate_defect_error({"kind": "defect", "name": "KD-0003"}, "caused_by",
                                                     {"kind": "rootcause", "name": "争用"}, {}, reg)


# ---------------------------------------------------------------- 两种图模式

def test_file_graph_defect_paths_only_confirmed_and_valid_edges(tmp_path):
    graph = (CHAIN + ACT
             + _edge("defect", "KD-0003", "handled_by", "action", "候选处置", extra=", status: candidate")
             + _edge("defect", "KD-0003", "handled_by", "action", "过期处置", extra=", valid_to: 2020-01-01")
             + _edge("rootcause", "批量小事务放大 WALWriteLock 争用", "identified_as", "defect", "KD-0004",
                     extra=", status: candidate"))
    kd4 = KD3.replace("KD-0003", "KD-0004")
    g = sf.load_graph(_kb(tmp_path, graph=graph, defects={"KD-0003.md": KD3, "KD-0004.md": kd4}))
    sid = gf.canonical_id("symptom", "提交高峰 WALWriteLock 等待冲高", {})
    hits = g.defect_paths([sid], today="2026-12-18")
    assert [(h.defect_id, h.actions) for h in hits] == [("defect:KD-0003", (("action:应用侧合并小事务", "应用侧合并小事务"),))]
    no_act = sf.load_graph(_kb(tmp_path / "n", graph=CHAIN)).defect_paths([sid], today="2026-12-18")
    assert len(no_act) == 1 and no_act[0].actions == ()
    assert g.defect_paths(["symptom:不存在"], today="2026-12-18") == []


class _RecordingGraph(sg.GraphStore):
    def __init__(self, chains, acts):
        super().__init__("http://127.0.0.1:1", "u", "p")
        self.calls, self._chains, self._acts = [], chains, acts

    def run(self, cypher, params=None):
        self.calls.append((cypher, dict(params or {})))
        return self._chains if "IDENTIFIED_AS" in cypher else self._acts


def test_graph_store_defect_paths_cypher_and_parity_with_file_graph(sample):
    sid = gf.canonical_id("symptom", "新建连接高峰时 ProcArrayLock 等待冲高", {})
    want = sf.load_graph(sample).defect_paths([sid], today="2026-12-18")
    assert len(want) == 1 and want[0].defect_id == "defect:KD-0002" and len(want[0].actions) == 2
    h = want[0]
    chain = {"sid": h.symptom_id, "sname": h.symptom, "rid": h.rootcause_id, "rname": h.rootcause,
             "did": h.defect_id, "dname": h.defect, "c1": [], "c2": [],
             "sources": ["defects/KD-0002.md#现象", "defects/KD-0002.md#鉴别条件"], "minc": 1.0}
    acts = [{"did": h.defect_id, "aid": aid, "aname": name, "sources": ["defects/KD-0002.md#规避办法"], "minc": 1.0}
            for aid, name in h.actions]
    g = _RecordingGraph([chain], acts)
    assert g.defect_paths([sid], today="2026-12-18") == want
    (c1, p1), (c2, p2) = g.calls
    assert "[e2:IDENTIFIED_AS]->(d:Defect)" in c1 and "e1.status = $accepted" in c1 and "e2.status = $accepted" in c1
    assert "(d:Defect)-[e:HANDLED_BY]->(a:Action)" in c2 and "e.status = $accepted" in c2
    assert p1["accepted"] == sg.PATH_STATUS and p1["min"] == 1.0 and p2["ids"] == [h.defect_id]
    assert _RecordingGraph([], acts).defect_paths([sid], today="2026-12-18") == []
    assert g.defect_paths([], today="2026-12-18") == []


# ---------------------------------------------------------------- 版本

def test_versions_understand_spc_and_multi_line_fixes():
    assert kbv.parse_version("505.2.1.SPC0800") == (505, 2, 1, 800)
    assert kbv.version_matches("< 505.2.1.SPC0800", "505.2.1.SPC0600") is True
    assert kbv.version_matches("< 505.2.1.SPC0800", "505.2.1.SPC0800") is False
    assert kbv.version_matches("505.2.0–505.2.1.SPC0700", "505.2.1.SPC0700") is True
    assert kbv.version_matches("505.2.0–505.2.1.SPC0700", "505.2.1.SPC0800") is False
    fixed = "505.2.1.SPC0800, 503.2.0.SPC1500"
    assert kbv.fixed_by(fixed, "503.2.0.SPC1600") is True and kbv.fixed_by(fixed, "505.2.1.SPC0900") is True
    assert kbv.fixed_by(fixed, "503.2.0.SPC1400") is False and kbv.fixed_by(fixed, "504.1.0") is False
    assert kbv.fixed_by(fixed, "") is None and kbv.fixed_by("看厂商通告", "505.2.0") is None



@pytest.mark.parametrize("a, b", [
    ("503.1.0.SPC2000c", "503.1.0.SPC2000C"), ("503.1.0.spc2000A", "503.1.0.SPC2000a"),
    ("505.2.1.Spc0800", "505.2.1.SPC0800"),
])
def test_spc_and_letter_suffix_are_case_insensitive(a, b):
    assert kbv.parse_version(a) == kbv.parse_version(b) is not None
    assert kbv.version_matches(a, b) is True and kbv.fixed_by(a, b) is True
    assert kbv.version_matches(f"< {a}", b) is False                   # 同一个版本:不比自己小


def test_letter_suffix_orders_after_its_spc_and_keeps_existing_order():
    order = ["503.1.0", "503.1.0.SPC2000", "503.1.0.spc2000A", "503.1.0.SPC2000b", "503.1.0.SPC2000C",
             "503.1.0.SPC2001", "503.1.1", "505.2.1.SPC0600"]                  # 主版本先比:505.2.1 在 503.1.0 之后
    parsed = [kbv.parse_version(x) for x in order]
    assert parsed == sorted(parsed) and len(set(parsed)) == len(parsed)
    assert kbv.version_matches("< 503.1.0.SPC2000C", "503.1.0.spc2000b") is True
    assert kbv.version_matches("503.1.0.SPC2000a–503.1.0.spc2000C", "503.1.0.SPC2000B") is True
    assert kbv.version_matches("503.1.0.SPC2000a–503.1.0.spc2000C", "503.1.0.SPC2000d") is False
    assert kbv.version_matches("= 503.1.0.SPC2000", "503.1.0.SPC2000c") is True       # 前缀含它的字母后缀
    assert kbv.fixed_by("503.1.0.SPC2000c", "503.1.0.SPC2000B") is False
    assert kbv.parse_version("505.2.1.SPC0800build") == (505, 2, 1, 800)               # 后面是单词:不当字母后缀
    meta = {"affected_versions": "503.1.0.SPC2000a–503.1.0.SPC2000b", "fixed_in": "503.1.0.spc2000C"}
    assert kbdefect.defect_applicability(meta, version="503.1.0.SPC2000B")[0] is True
    affected, why = kbdefect.defect_applicability(meta, version="503.1.0.SPC2000c")
    assert affected is False and "已含修复" in why

# ---------------------------------------------------------------- 适用性三态与结论措辞

def _entry(**meta):
    base = {"affected_versions": "505.2.0–505.2.1.SPC0700", "fixed_in": "505.2.1.SPC0800",
            "applies": {"product": "GaussDB 集中式"},
            "sections": {"鉴别条件": "提交速率高且 WALWriteLock 等待随之起落", "规避办法": "应用侧合并小事务批量提交"}}
    return SimpleNamespace(id="KD-0003", title="WALWriteLock 争用放大", type="defect", archived=False,
                           file="defects/KD-0003.md", meta={**base, **meta})


_HIT = sg.DefectPathHit(symptom_id="symptom:s", symptom="提交高峰等待冲高", rootcause_id="rootcause:r",
                        rootcause="小事务放大争用", defect_id="defect:KD-0003", defect="KD-0003",
                        actions=(("action:a", "应用侧合并小事务"), ("action:b", "运维侧限制提交速率")),
                        cases=("case:S1-X",), sources=("defects/KD-0003.md#鉴别条件",), min_confidence=1.0)


@pytest.mark.parametrize("product, version, state, needle", [
    ("GaussDB 集中式", "505.2.1.SPC0600", kbdpath.CONFIRMED, "确认是已知缺陷 KD-0003（WALWriteLock 争用放大）"),
    ("GaussDB 集中式", "505.2.1.SPC0800", kbdpath.SUSPECTED, "疑似 KD-0003"),
    ("GaussDB 集中式", "505.1.0", kbdpath.SUSPECTED, "不受影响"),
    ("GaussDB 集中式", "", kbdpath.UNKNOWN, "实例版本未知"),
])
def test_judge_three_states(product, version, state, needle):
    f = kbdpath.judge(_HIT, _entry(), product, version)
    assert f.applicability == state and needle in f.naming()
    if state != kbdpath.CONFIRMED:
        assert kbdpath.NEXT_STEP in f.naming()
    avoid, naming, fix = f.conclusion()
    assert avoid == "规避：应用侧合并小事务；运维侧限制提交速率" and f.workaround_source == "graph"
    assert naming == f.naming() and fix == "该缺陷在 505.2.1.SPC0800 版本修复，升级需厂商评估、走变更审批"
    assert "热补丁" not in "".join(f.conclusion())
    d = f.to_dict()
    assert d["label"] == kbdpath.LABELS[state] and d["criteria"]["鉴别条件"].startswith("提交速率高")
    assert d["cases"] == ["S1-X"] and d["conclusion"] == list(f.conclusion())


def test_judge_product_family_mismatch_is_not_applicable():
    """v1.7.3:产品系列不符(条目是集中式、本环境是 openGauss)不再判「疑似」,不适用、不出结论。"""
    f = kbdpath.judge(_HIT, _entry(), "openGauss", "505.2.0")
    assert f.applicability == kbdpath.NOT_APPLICABLE and f.conclusion() == ()
    assert "不适用本实例" in f.naming() and "疑似" not in f.naming() and kbdpath.NEXT_STEP not in f.naming()
    assert f.to_dict()["conclusion"] == [] and f.to_dict()["label"] == "不适用"


def test_judge_unparsable_spec_entry_workaround_and_missing_entry():
    f = kbdpath.judge(_HIT, _entry(affected_versions="看厂商通告"), "GaussDB 集中式", "505.2.0")
    assert f.applicability == kbdpath.UNKNOWN and "解析不了" in f.verdict
    bare = sg.DefectPathHit(**{**_HIT.__dict__, "actions": ()})
    g = kbdpath.judge(bare, _entry(fixed_in=""), "GaussDB 集中式", "505.2.0")
    assert g.workarounds == ("应用侧合并小事务批量提交",) and g.workaround_source == "entry"
    assert g.fix_note().startswith("修复版本知识库未登记")
    none = kbdpath.judge(bare, _entry(fixed_in="", sections={}), "", "")
    assert none.workarounds == () and none.conclusion()[0] == "规避：知识库未登记规避措施"
    assert kbdpath.judge(_HIT, None) is None
    assert kbdpath.judge(_HIT, SimpleNamespace(**{**_entry().__dict__, "archived": True})) is None
    assert kbdpath.judge(_HIT, SimpleNamespace(**{**_entry().__dict__, "type": "runbook"})) is None


def test_path_refs_skip_unregistered_and_never_raise():
    cat = SimpleNamespace(by_id=lambda: {})
    safe = lambda fn: fn()                                                     # noqa: E731
    graph = SimpleNamespace(defect_paths=lambda ids, today: [_HIT])
    refs, notes = kbdpath.path_refs(graph, ["symptom:s"], "2026-12-18", lambda: cat, lambda: {}, 3, safe)
    assert refs == [] and "KD-0003" in notes[0] and "不归为缺陷" in notes[0]
    assert kbdpath.path_refs(SimpleNamespace(), ["symptom:s"], "2026-12-18", lambda: cat, lambda: {}, 3, safe) == ([], [])

    def boom():
        raise ValueError("坏目录")
    refs, notes = kbdpath.path_refs(graph, ["symptom:s"], "2026-12-18", boom, lambda: {}, 3, safe)
    assert refs == [] and "已知缺陷路径未列出" in notes[0]


# ---------------------------------------------------------------- 检索 + 渲染(样例库)

Q = "新建连接高峰时 ProcArrayLock 等待冲高"


def _defects(res):
    return [d for item in res.items for d in kbdpath.findings_of(item)]


def test_query_file_mode_confirmed_with_profile_version(sample):
    res = query.from_text(Q, kb_dir=sample, alias="demoa")
    (d,) = _defects(res)
    assert d["id"] == "KD-0002" and d["applicability"] == kbdpath.CONFIRMED and d["version"] == "505.2.0"
    assert d["workaround_source"] == "graph" and len(d["workarounds"]) == 2 and "鉴别条件" in d["criteria"]
    line = next(x for x in kbrender.render_section(res).splitlines() if "已知缺陷 KD-0002" in x)
    assert "〔确认适用:本环境 505.2.0 受影响〕" in line
    assert line.index("规避：") < line.index("确认是已知缺陷 KD-0002") < line.index("505.2.1.SPC0800 版本修复")


def test_query_suspected_when_fixed_and_unknown_without_version(sample):
    ctx = env_weight.EnvQueryContext(product="GaussDB 集中式", version="505.2.1.SPC0800")
    (d,) = _defects(query.search_with_env(Q, ctx, kb_dir=sample, free_text=True))
    assert d["applicability"] == kbdpath.SUSPECTED and "已含修复" in d["verdict"]
    assert any("疑似 KD-0002" in s and kbdpath.NEXT_STEP in s for s in d["conclusion"])
    (u,) = _defects(query.from_text(Q, kb_dir=sample))
    assert u["applicability"] == kbdpath.UNKNOWN and u["label"] == "待核对版本"


class _Neo4jLike:
    """Neo4j 模式的替身:paths 没有命中,defect_paths 返回样例库同一条缺陷路径。"""
    def __init__(self, hits): self.hits = hits
    def ping(self): return "Neo4j 5"
    def paths(self, ids, today, min_confidence=1.0, limit=20): return []
    def defect_paths(self, ids, today, min_confidence=1.0, limit=20): return [h for h in self.hits if h.symptom_id in ids]
    def clauses_for(self, ids, min_confidence=1.0): return {}
    def counts(self): return {"edges": 4, "edges.confirmed": 4}


def test_query_neo4j_mode_reaches_defect_too(sample):
    sid = gf.canonical_id("symptom", Q, {})
    hits = sf.load_graph(sample).defect_paths([sid], today="2026-12-18")
    cfg = kbconfig.KbConfig(kb_dir=sample, store=kbconfig.StoreConfig(), embeddings=kbconfig.EmbeddingConfig(),
                            thresholds=kbconfig.Thresholds(), defaults={})
    sess = query.KbSession(cfg, sf.FileStore.load(sample), _Neo4jLike(hits), None)
    (d,) = _defects(query.from_text(Q, session=sess, alias="demoa"))
    assert d["id"] == "KD-0002" and d["applicability"] == kbdpath.CONFIRMED
    old = query.KbSession(cfg, sf.FileStore.load(sample), SimpleNamespace(**{
        k: getattr(_Neo4jLike(hits), k) for k in ("ping", "paths", "clauses_for", "counts")}), None)
    assert _defects(query.from_text(Q, session=old, alias="demoa")) == []      # 旧替身没有 defect_paths:不出、不炸


# ---------------------------------------------------------------- 红线 / 契约 / 答案检查

def test_red_line_has_conditional_defect_clause_and_is_injected_everywhere():
    text = rl.canonical_text()
    assert "**已知缺陷**" in text and "确认是已知缺陷 KD-xxx（名称）" in text and "疑似 KD-xxx" in text
    assert "升级需厂商评估、走变更审批" in text and "不提热补丁" in text
    assert "不把问题归为数据库缺陷" not in text
    assert rl.check() == []


def test_kb_contract_is_current_and_drops_supplement_only_wording():
    kb = _kbmain()
    tpl = kb.load_contract_template()
    assert "补充依据" not in tpl and "已知缺陷" in tpl and "鉴别条件" in tpl
    targets = kb.contract_targets(_ROOT / "skills")
    assert len(targets) == 9 and {kb.contract_status(t, tpl) for t in targets} == {"current"}


@pytest.mark.parametrize("text, ok", [
    ("确认是已知缺陷 KD-0002（ProcArrayLock 争用放大），属于内核缺陷。", True),
    ("这是内核缺陷,建议升级。", False),
    ("疑似 KD-0002;可以打热补丁。", False),
    ("确认是已知缺陷 KD-0002。另外这也是数据库缺陷。", False),
])
def test_answer_check_allows_named_known_defect_only(text, ok):
    assert ac.perspective_checks(text, "fault")[0].ok is ok


# ---------------------------------------------------------------- 导入流程(review / apply)

TICKET = """---
item_id: "ITSM-1"
title: "提交高峰等待冲高"
source: "tickets.xlsx#row=2"
---
# 提交高峰等待冲高

- system: DEMOA
- occurred_at: 2026-10-01

## 问题描述

批量提交高峰 WALWriteLock 等待冲高。

## 处理过程

厂商确认为已知缺陷 KD-0003,批量小事务放大 WALWriteLock 争用。

## 解决方案

应用侧合并小事务批量提交。
"""


def _candidate(defect="KD-0003"):
    rc = {"kind": "rootcause", "name": "批量小事务放大争用"}
    return {"schema": 1, "item_id": "ITSM-1",
            "case": {"title": "提交高峰等待冲高", "system": "DEMOA", "instance": "未知", "occurred_at": "2026-10-01",
                     "engine": "gaussdb", "severity": "S2", "primary_factor": "批量小事务放大 WALWriteLock 争用",
                     "secondary_factors": [], "conclusion": "已确认", "objects": [], "signals": [], "rules": [],
                     "sections": {"现场": "批量提交高峰 WALWriteLock 等待冲高。", "判断": "批量小事务放大 WALWriteLock 争用。",
                                  "处置": "应用侧合并小事务批量提交。", "复发标志": "提交高峰等待再冲高。"}},
            "quotes": {"现场": "批量提交高峰 WALWriteLock 等待冲高", "primary_factor": "批量小事务放大 WALWriteLock 争用",
                       "处置": "应用侧合并小事务批量提交"},
            "entities": [],
            "edges": [{"src": {"kind": "symptom", "name": "提交高峰等待冲高"}, "rel": "caused_by", "dst": rc,
                       "quote": "批量小事务放大 WALWriteLock 争用", "confidence": 0.9},
                      {"src": rc, "rel": "identified_as", "dst": {"kind": "defect", "name": defect},
                       "quote": f"已知缺陷 {defect}", "confidence": 0.9},
                      {"src": {"kind": "defect", "name": defect}, "rel": "handled_by",
                       "dst": {"kind": "action", "name": "应用侧合并小事务"}, "quote": "应用侧合并小事务批量提交",
                       "confidence": 0.9}]}


def _inbox(tmp_path, defect):
    kb = _kb(tmp_path, graph="[]\n")
    (kb / "inbox" / "q1" / "items").mkdir(parents=True)
    (kb / "inbox" / "q1" / "items" / "ITSM-1.md").write_text(TICKET.replace("KD-0003", defect), encoding="utf-8")
    (kb / "inbox" / "q1" / "candidates.json").write_text(json.dumps([_candidate(defect)], ensure_ascii=False),
                                                       encoding="utf-8")
    return kb


def test_review_refuses_unregistered_defect_edge(tmp_path):
    kb = _inbox(tmp_path, "KD-0042")
    kbm = _kbmain()
    kbm.main(["review", "q1", "--kb", str(kb)])
    review = json.loads((kb / "inbox" / "q1" / "review.json").read_text(encoding="utf-8"))
    assert any("KD-0042" in e and "没有登记" in e for e in review["errors"])
    assert kbm.main(["apply", "q1", "--kb", str(kb), "--all-but-edges"]) == 1


def test_registered_defect_edges_apply_and_validate(tmp_path, capsys):
    kb = _inbox(tmp_path, "KD-0003")
    kbm = _kbmain()
    kbm.main(["review", "q1", "--kb", str(kb)])
    review = json.loads((kb / "inbox" / "q1" / "review.json").read_text(encoding="utf-8"))
    assert not review["errors"]
    edges = [str(e["n"]) for e in review["entries"] if e["kind"] == "edge"]
    assert kbm.main(["apply", "q1", "--kb", str(kb), "--all-but-edges", "--accept", ",".join(edges)]) == 0
    triples, findings = gf.load_triples(kb, case_ids=[p.stem for p in (kb / "cases").glob("*.md")])
    assert not _errors(findings)
    assert {(t.rel, t.dst.id, t.status) for t in triples if sg.DEFECT in (t.src.kind, t.dst.kind)} == {
        ("identified_as", "defect:KD-0003", "accepted"), ("handled_by", "action:应用侧合并小事务", "accepted")}
    (kb / "kb.yaml").write_text("embeddings: {source: none}\n", encoding="utf-8")
    kbm.main(["index", "--kb", str(kb)])
    capsys.readouterr()
    kbm.main(["validate", "--kb", str(kb)])
    out = capsys.readouterr().out
    assert "[error]" not in out and "KD-0003" in out                  # 只剩条目小节的 warn,缺陷边本身没问题


def test_defect_linked_rootcause_takes_its_discriminator_from_the_entry(tmp_path):
    """v1.7.3:同一现象有几种根因时,落到已知缺陷的那条以缺陷条目的「鉴别条件」「判断边界」作区分依据,validate 不再提醒;
    别的根因没写区分证据的照旧提醒。"""
    from common.kb import catalog as kbcat, layers as kblayers
    other = _edge("symptom", "提交高峰 WALWriteLock 等待冲高", "caused_by", "rootcause", "磁盘写放大拖慢提交",
                  src="defects/KD-0003.md#现象")
    kb = _kb(tmp_path, graph=CHAIN + ACT + other)
    triples, _ = gf.load_triples(kb, case_ids=[])
    view = kblayers.topic_view(kbcat.load(kb, with_docsets=False), triples, "wal")
    by_root = {c.rootcause: c for c in view.causes}
    assert view.lookalikes == ("提交高峰 WALWriteLock 等待冲高",)
    linked = by_root["批量小事务放大 WALWriteLock 争用"]
    assert linked.disc_from == "鉴别条件" and linked.discriminator.startswith("提交速率高")
    assert by_root["磁盘写放大拖慢提交"].disc_from == ""
    findings = []
    _kbmain().validate_typed(kb, findings)
    warns = [m for _lvl, m in findings if "没写「区分证据」" in m]
    assert len(warns) == 1 and "磁盘写放大拖慢提交" in warns[0]


# ---------------------------------------------------------------- 案例节点对齐(canonical 大小写)

CASE_ID = "S3-20251001-APP-提交慢"
CASE_MD = f"""---
id: {CASE_ID}
title: 提交慢
system: APP
instance: 未知
occurred_at: 2025-10-01
engine: gaussdb
severity: S3
primary_factor: 小事务
secondary_factors: []
conclusion: 已确认
source: sources/x.docx#1
objects: [app.orders]
signals: [提交慢]
---
## 现场
提交慢。
## 判断
小事务。
## 处置
合并。
## 复发标志
提交慢。
"""


def _case_kb(tmp_path, case_node):
    kb = _kb(tmp_path, graph=(f"- {{src: {case_node}, rel: exhibits, dst: {{kind: symptom, name: 提交慢}}, "
                              f"confidence: 1.0, source: cases/{CASE_ID}.md#现场, case: {CASE_ID}}}\n"))
    (kb / "cases" / f"{CASE_ID}.md").write_text(CASE_MD, encoding="utf-8")
    return kb


@pytest.mark.parametrize("node", [
    f"{{kind: case, name: {CASE_ID}}}",                                   # 没写 canonical:slug 小写化后对齐回来
    f"{{kind: case, name: 提交慢, canonical: 'case:{CASE_ID.lower()}'}}",   # canonical 大小写写错
    f"{{kind: case, name: 提交慢, canonical: 'case:{CASE_ID}'}}",           # 规范写法,原样
])
def test_case_nodes_align_to_registered_case_id(tmp_path, node):
    kb = _case_kb(tmp_path, node)
    triples, findings = gf.load_triples(kb, case_ids=[CASE_ID])
    assert [t.src.id for t in triples] == [f"case:{CASE_ID}"]
    assert not [m for _, m in findings if "孤立" in m or "对不上" in m]
    g = sf.load_graph(kb)
    out = {(e.rel, e.dst) for e in g._by_src.get(f"case:{CASE_ID}", [])}          # 同一个节点:involves 与 exhibits 都在
    assert ("involves", "object:app.orders") in out and ("exhibits", "symptom:提交慢") in out


def test_unmatched_case_node_is_warned_not_dropped(tmp_path):
    kb = _case_kb(tmp_path, "{kind: case, name: 某次提交慢}")
    triples, findings = gf.load_triples(kb, case_ids=[CASE_ID])
    assert [t.src.id for t in triples] == ["case:某次提交慢"]                      # 边照常入图
    warns = [m for lvl, m in findings if lvl == "warn" and "对不上 cases/ 里的任何案例" in m]
    assert len(warns) == 1 and "canonical: case:<案例ID>" in warns[0] and not _errors(findings)
    raw, raw_findings = gf.load_triples(kb)                                           # 不给 case_ids:不对齐也不报
    assert raw[0].src.id == "case:某次提交慢" and not [m for _, m in raw_findings if "对不上" in m]
    assert gf.load_triples(_case_kb(tmp_path / "l", f"{{kind: case, name: {CASE_ID}}}"))[0][0].src.id \
        == f"case:{CASE_ID.lower()}"


def test_case_index_does_not_guess_between_ids_differing_only_in_case():
    assert gf._case_index(["S1-A", "s1-a"]) == {"s1-a": None}
    ref = gf.NodeRef(kind="case", name="x", canonical="case:S1-a")
    assert gf.align_case_node(ref, {"S1-A", "s1-a"}, gf._case_index(["S1-A", "s1-a"])) == ref


def test_sample_kb_has_no_orphan_case_nodes(sample):
    from common.kb import cases as kbcases
    cases, _ = kbcases.load_cases(sample)
    _, findings = gf.load_triples(sample, case_ids=[c.id for c in cases])
    assert not [m for _, m in findings if "对不上 cases/" in m] and not _errors(findings)
