"""已知缺陷归因的证据门与写法(v1.7.3):登记且命中、版本在受影响范围、鉴别条件逐条有实测才放「确认是已知缺陷」;
只缺版本只许「疑似」;产品系列 / 部署形态不符不适用;命中而不归因照常通过、不出缺陷的话;修正机会用完去掉归因收口。
另含修复版本那一句、版本号提取统一、首诊包合并缺陷路径与提醒、专题视图的区分依据。都不需要库。
"""
import pathlib
import sys
from types import SimpleNamespace

import pytest

_ROOT = pathlib.Path(__file__).resolve().parents[1]
sys.path.insert(0, str(_ROOT))

from common.env_profile import parsers as ep_parsers  # noqa: E402
from common.evidence import EvidenceItem, EvidenceLedger, prepare_submission, render_writing_brief  # noqa: E402
from common.evidence import defect_claim, defect_writing  # noqa: E402
from common.evidence.gate import _extract_kernel_version_str  # noqa: E402
from common.evidence.public_answer import render_public_answer  # noqa: E402
from common.evidence.submission import DEFECT_CLOSE_NOTE, DefectCloseOut  # noqa: E402
from common.kb import defect_match as kbdefect, defect_path as kbdpath, store_graph as sg, versions as kbv  # noqa: E402
from common.triage import kb_terms, summary as tsummary  # noqa: E402

TITLE = "定制计划下集合变量内存膨胀"
CRITERIA = ("1. 版本读数早于 505.2.1.SPC0900。\n2. 会话内存上下文 expanded record 数量随扫描行数增长。\n"
            "3. 定制计划下 app.orders 语句内存随行数增长，耗时从 1.6 秒升到 40 秒。")
WORKAROUND = "应用侧把集合变量改成临时表"


def _entry(kd="KD-0005", product="GaussDB", fixed_in="505.2.1.SPC0900", deployment="", sections=None):
    applies = {"product": product, **({"deployment": deployment} if deployment else {})}
    meta = {"affected_versions": "< 505.2.1.SPC0900", "fixed_in": fixed_in, "applies": applies,
            "sections": sections if sections is not None else {"鉴别条件": CRITERIA, "规避办法": "关闭定制计划"}}
    return SimpleNamespace(id=kd, title=TITLE, type="defect", archived=False, meta=meta, file=f"defects/{kd}.md", summary="")


def _catalog(*entries):
    found = {e.id: e for e in entries}
    return SimpleNamespace(find=lambda i: found.get(i))


def _record(kd="KD-0005", applicability=kbdpath.CONFIRMED):
    return {"id": kd, "title": TITLE, "applicability": applicability, "label": kbdpath.LABELS[applicability],
            "verdict": "本环境 505.2.1.SPC0800 受影响", "workarounds": [WORKAROUND], "source": "graph",
            "criteria": list(kbdpath.criteria_items(CRITERIA))}


def _ledger(defects=None, version="505.2.1.SPC0800"):
    hits = {"precedents": [], "rules": [], "runbooks": [], "docs": [],
            "defects": list(defects) if defects is not None else [_record()]}
    return EvidenceLedger("sample", "demo", f"GaussDB Kernel {version} 集中式 主库", eval_window={"begin": "09:10", "end": "09:20"},
                          query_text="存储过程升级后变慢", kb_hits=hits, items=(
        EvidenceItem("E1", "triage.lock_chain", "09:12 根会话 pid=139871 持锁阻塞 app.orders 更新，等待方语句已运行 21.3s",
                     objects=("139871", "app.orders"), category="lockwait", metric="root_waiters", value=2, ts="09:12"),
        EvidenceItem("E3", "wl.memctx", "会话 139871 内存上下文 expanded record 数量 520000，随扫描行数增长",
                     objects=("139871",), metric="expanded_record", value=520000, ts="09:13"),
        EvidenceItem("E5", "wl.plan", "app.orders 语句定制计划执行，内存随行数增长", objects=("app.orders",),
                     metric="custom_plan", value=1, ts="09:14"),
        EvidenceItem("E9", "推断", "app.orders 可能缺索引", objects=("app.orders",), kind="inferred"),
    ))


FULL = {"1": ["ENV"], "2": ["E3"], "3": ["E5"]}


def _raw(verdict="", evidence=None, title="app.orders 上 pid=139871 持锁阻塞更新", actions=()):
    kb = {"defect_verdict": verdict, **({"defect_evidence": evidence} if evidence is not None else {})}
    return {"status": "potential", "kb_adoption": kb, "actions": list(actions), "root_causes": [
        {"primary_object": "app.orders", "title": title, "evidence_ids": ["E1"], "missing": "还差故障时段该对象的执行计划"}]}


def _submit(raw, ledger=None, catalog=None, version=""):
    profile = {"version_layer": {"product": "GaussDB", "patch": version}} if version else None
    return prepare_submission(ledger or _ledger(), raw, catalog=catalog or _catalog(_entry()), env_profile=profile)


def _rules(sub):
    return [v.rule for v in sub.result.violations]


# ---------------------------------------------------------------- 三件齐:确认是已知缺陷,写法按规避 → 点名 → 修复版本

def test_all_three_present_confirms_named_defect_in_order():
    ledger = _ledger()
    sub = _submit(_raw("确认是已知缺陷 KD-0005", FULL), ledger)
    assert sub.result.ok, sub.result.violations
    assert sub.judgment.kb_adoption.defect_verdict == f"确认是已知缺陷 KD-0005（{TITLE}）"
    brief = render_writing_brief(ledger, sub)
    lines = brief.splitlines()
    at = lines.index(defect_writing.CONFIRMED_HEAD)
    assert lines[at + 1] == "  规避：" + WORKAROUND
    assert lines[at + 2] == f"  确认是已知缺陷 KD-0005（{TITLE}）"
    assert lines[at + 3] == "  该缺陷在 505.2.1.SPC0900 版本修复，升级需厂商评估、走变更审批"
    assert "第 1 条←实例版本；第 2 条←E3；第 3 条←E5" in brief
    assert defect_writing.ORDER_RULE in brief and defect_writing.SUSPECT_RULE not in brief
    answer = render_public_answer(sub)
    para = next(p for p in answer.split("\n\n") if "KD-0005" in p)
    assert para.index(WORKAROUND) < para.index("确认是已知缺陷 KD-0005") < para.index("升级需厂商评估、走变更审批")
    assert not any(w in answer for w in ("热补丁", "打补丁", "源码", "找厂商", "联系厂商"))


# ---------------------------------------------------------------- 缺鉴别读数:退回,提示照做即可通过

@pytest.mark.parametrize("given, missing", [
    ({"1": ["ENV"]}, ("第 2 条", "第 3 条")),
    ({**FULL, "2": ["E9"]}, ("E9 不是本次已确认的实测",)),          # 推断不算实测
    ({**FULL, "2": ["ENV"]}, ("ENV 只能用于版本那一条",)),
    ({**FULL, "2": ["E1"]}, ("所引 E1 与这一条对不上",)),            # 所引读数与这一条毫不相干
])
def test_missing_criteria_is_returned_with_a_followable_hint(given, missing):
    sub = _submit(_raw("确认是已知缺陷 KD-0005", given))
    assert _rules(sub) == ["gate4.defect_criteria"]
    message = sub.result.violations[0].message
    assert all(m in message for m in missing) and "kb_adoption.defect_evidence" in message
    assert _submit(_raw("确认是已知缺陷 KD-0005", FULL)).result.ok                  # 照提示补齐读数
    assert _submit(_raw("")).result.ok                                                # 或者不归因


def test_entry_without_criteria_only_allows_suspected():
    cat = _catalog(_entry(sections={"规避办法": "关闭定制计划"}))
    assert _rules(_submit(_raw("确认是已知缺陷 KD-0005", FULL), catalog=cat)) == ["gate4.defect_criteria"]
    assert _submit(_raw("疑似 KD-0005"), catalog=cat).result.ok


# ---------------------------------------------------------------- 只缺版本:只许「疑似」并写下一步

def test_version_out_of_range_only_allows_suspected():
    ledger = _ledger(version="505.2.1.SPC0900")
    sub = _submit(_raw("确认是已知缺陷 KD-0005", FULL), ledger, version="505.2.1.SPC0900")
    assert _rules(sub) == ["gate4.defect_version"] and "疑似 KD-0005" in sub.result.violations[0].message
    ok = _submit(_raw("疑似 KD-0005"), ledger, version="505.2.1.SPC0900")
    assert ok.result.ok, ok.result.violations
    verdict = ok.judgment.kb_adoption.defect_verdict
    assert verdict.startswith(f"疑似 KD-0005（{TITLE}）：本环境 505.2.1.SPC0900") and verdict.endswith(kbdpath.NEXT_STEP)
    brief = render_writing_brief(ledger, ok)
    assert defect_writing.SUSPECTED_HEAD in brief and defect_writing.SUSPECT_RULE in brief
    assert "确认是已知缺陷" not in brief


def test_unknown_version_is_suspected_with_version_next_step():
    ledger = EvidenceLedger("s", "d", "实例版本未记录", kb_hits=_ledger().kb_hits, items=_ledger().items)
    assert _rules(_submit(_raw("确认是已知缺陷 KD-0005", FULL), ledger)) == ["gate4.defect_version"]
    ok = _submit(_raw("疑似 KD-0005"), ledger)
    assert ok.result.ok and "实例版本未知" in ok.judgment.kb_adoption.defect_verdict


# ---------------------------------------------------------------- 产品系列 / 部署形态不符:不适用,不出结论

def test_product_family_mismatch_is_not_applicable():
    dist = _entry("KD-0016", product="GaussDB 分布式")
    hit = sg.DefectPathHit(symptom_id="symptom:s", symptom="批量写分区表内存冲高", rootcause_id="rootcause:r",
                           rootcause="大批量分区写放大内存", defect_id="defect:KD-0016", defect="KD-0016",
                           actions=(), cases=(), sources=(), min_confidence=1.0)
    f = kbdpath.judge(hit, dist, "GaussDB", "505.2.1.SPC0800")
    assert f.applicability == kbdpath.NOT_APPLICABLE and f.label == "不适用" and f.conclusion() == ()
    assert "不适用本实例" in f.naming() and "疑似" not in f.naming() and "分布式" in f.naming()
    item = SimpleNamespace(paths=(SimpleNamespace(defect=f.to_dict()),))
    assert kb_terms._merge_defects([], [item]) == []                           # 不进首诊包
    ledger = _ledger([_record(), {**_record("KD-0016"), "applicability": kbdpath.CONFIRMED}])
    sub = _submit(_raw("确认是已知缺陷 KD-0016", FULL), ledger, catalog=_catalog(_entry(), dist))
    assert _rules(sub) == ["gate4.defect_not_applicable"] and "不出结论" in sub.result.violations[0].message


def test_deployment_written_in_entry_is_scope_or_criterion():
    dorado = _entry(deployment="Dorado 共享存储集群")
    assert kbdefect.defect_scope(dorado.meta, "GaussDB", "Dorado 共享存储")[0] is True
    assert kbdefect.defect_scope(dorado.meta, "GaussDB", "本地盘主备")[0] is False
    assert kbdefect.defect_scope(dorado.meta, "GaussDB", "")[0] is None
    hit = sg.DefectPathHit(symptom_id="symptom:s", symptom="s", rootcause_id="rootcause:r", rootcause="r",
                           defect_id="defect:KD-0005", defect="KD-0005", actions=(), cases=(), sources=(), min_confidence=1.0)
    assert kbdpath.judge(hit, dorado, "GaussDB", "505.2.1.SPC0800", "本地盘主备").applicability == kbdpath.NOT_APPLICABLE
    unknown = kbdpath.judge(hit, dorado, "GaussDB", "505.2.1.SPC0800")
    assert unknown.applicability == kbdpath.CONFIRMED and "Dorado" in unknown.criteria[kbdpath.DEPLOYMENT_CRITERION]
    record = kb_terms._defect_record(unknown.to_dict())
    assert record["criteria"][-1].startswith(kbdpath.DEPLOYMENT_CRITERION)
    cat = _catalog(dorado)
    ledger = _ledger([record])
    sub = _submit(_raw("确认是已知缺陷 KD-0005", FULL), ledger, catalog=cat)      # 部署形态那条没读数
    assert _rules(sub) == ["gate4.defect_criteria"] and "第 4 条「部署形态只限 Dorado" in sub.result.violations[0].message
    assert _rules(_submit(_raw("确认是已知缺陷 KD-0005", {**FULL, "4": ["ENV"]}), ledger, catalog=cat)) == [
        "gate4.defect_criteria"]                                                    # 部署形态不能拿环境画像抵
    storage = EvidenceItem("E7", "wl.storage", "实例存储为 Dorado 共享存储集群", objects=("instance",), metric="storage", value=1)
    with_storage = EvidenceLedger(ledger.ledger_id, ledger.instance_key, ledger.env_summary, eval_window=ledger.eval_window,
                                  query_text=ledger.query_text, kb_hits=ledger.kb_hits, items=(*ledger.items, storage))
    assert _submit(_raw("确认是已知缺陷 KD-0005", {**FULL, "4": ["E7"]}), with_storage, catalog=cat).result.ok
    # 没给知识库目录时按检索那条的逐条核对,部署形态那条照样要读数
    alone = defect_claim.info("KD-0005", ledger, None)
    assert defect_claim.criteria(alone) == record["criteria"] and len(record["criteria"]) == 4
    no_cat = prepare_submission(ledger, _raw("确认是已知缺陷 KD-0005", FULL), catalog=None)
    assert _rules(no_cat) == ["gate4.defect_criteria"] and "部署形态只限 Dorado" in no_cat.result.violations[0].message
    assert prepare_submission(with_storage, _raw("确认是已知缺陷 KD-0005", {**FULL, "4": ["E7"]}), catalog=None).result.ok


# ---------------------------------------------------------------- 命中而不归因:照常通过,不出缺陷的话

def test_defect_hit_without_attribution_passes_and_says_nothing_about_defects():
    ledger = _ledger()
    assert ledger.kb_hits["defects"][0]["applicability"] == kbdpath.CONFIRMED
    sub = _submit(_raw())
    assert sub.result.ok, sub.result.violations
    brief, answer = render_writing_brief(ledger, sub), render_public_answer(sub)
    for text in (brief, answer):
        assert "缺陷" not in text and "KD-0005" not in text and "升级需厂商评估" not in text
    assert defect_writing.material_bytes(sub.judgment, ledger) == 0


def test_negated_mentions_are_not_attributions():
    sub = _submit(_raw("不是 KD-0005，版本虽在受影响范围，但鉴别条件对不上"))
    assert sub.result.ok and sub.judgment.kb_adoption.defect_verdict == ""
    assert "KD-0005" not in render_writing_brief(sub.ledger, sub)


# ---------------------------------------------------------------- 登记、编号与正文说法

@pytest.mark.parametrize("verdict, rule, needle", [
    ("确认是已知缺陷 KD-0099", "gate4.defect_unregistered", "知识库没有登记"),
    ("这是内核缺陷", "gate4.defect_unregistered", "本次命中：KD-0005"),
    ("确认是已知缺陷 KD-0005 或 KD-0006", "gate4.defect_text", "一次只归因一条"),
])
def test_claims_must_name_one_registered_hit(verdict, rule, needle):
    sub = _submit(_raw(verdict, FULL))
    assert rule in _rules(sub) and any(needle in v.message for v in sub.result.violations)


def test_registered_but_not_retrieved_is_not_a_hit():
    sub = _submit(_raw("确认是已知缺陷 KD-0006", FULL), catalog=_catalog(_entry(), _entry("KD-0006")))
    assert _rules(sub) == ["gate4.defect_unregistered"] and "本次检索没有命中" in sub.result.violations[0].message


def test_prose_attribution_needs_the_verdict_and_the_same_id():
    sub = _submit(_raw("", None, "KD-0005 导致 app.orders 上 pid=139871 持锁阻塞更新"))
    assert _rules(sub) == ["gate4.defect_text"] and sub.result.violations[0].field == "root_causes[0].title"
    other = _submit(_raw("确认是已知缺陷 KD-0005", FULL, "KD-0006 导致 app.orders 上 pid=139871 持锁阻塞更新"))
    assert "gate4.defect_text" in _rules(other) and "KD-0006" in other.result.violations[0].message


# ---------------------------------------------------------------- 修正机会用完:去掉缺陷归因收口

def test_close_out_strips_the_attribution_and_falls_back_to_a_general_cause():
    ledger = _ledger()
    failed = _submit(_raw("确认是已知缺陷 KD-0005", {"1": ["ENV"]},
                          "KD-0005 导致 app.orders 上 pid=139871 持锁阻塞更新。app.orders 上 pid=139871 持锁阻塞更新"), ledger)
    assert not failed.result.ok and defect_claim.has_defect_violation(failed.result.violations)
    closing = DefectCloseOut(ledger, failed, catalog=_catalog(_entry()))
    assert closing.close_note == DEFECT_CLOSE_NOTE
    accepted = closing()
    assert accepted is not None and accepted.result.ok
    assert accepted.judgment.kb_adoption.defect_verdict == "" and accepted.judgment.kb_adoption.defect_evidence == ()
    assert accepted.judgment.root_causes[0].title == "app.orders 上 pid=139871 持锁阻塞更新"
    assert not any("KD-0005" in p for p in render_writing_brief(ledger, accepted).split("\n\n")[0].splitlines())
    assert "KD-0005" not in render_public_answer(accepted)
    plain = _submit({"status": "potential", "root_causes": [{"primary_object": "app.report", "title": "x",
                                                             "evidence_ids": ["E77"]}]}, ledger)
    assert DefectCloseOut(ledger, plain).close_note == "" and DefectCloseOut(ledger, plain)() is None   # 同 potential_fallback


def test_strip_keeps_negations_and_knowledge_conditions():
    j = _submit(_raw("确认是已知缺陷 KD-0005", {"1": ["ENV"]})).judgment
    data = j.to_dict()
    data["mechanism_notes"] = "不是 KD-0006 的情形。KD-0005 放大了内存。持锁是主因。"
    stripped = defect_claim.strip(type(j).from_dict(data))
    assert stripped.mechanism_notes == "不是 KD-0006 的情形。持锁是主因。"


# ---------------------------------------------------------------- 修复版本那一句

@pytest.mark.parametrize("fixed, sentence", [
    ("505.2.1.SPC0900", "该缺陷在 505.2.1.SPC0900 版本修复，升级需厂商评估、走变更审批"),
    ("503.1.0.SPC2000B, 505.2.1.SPC0900", "该缺陷在 503.1.0.SPC2000B、505.2.1.SPC0900 版本修复，升级需厂商评估、走变更审批"),
    (["505.2.1.SPC0900"], "该缺陷在 505.2.1.SPC0900 版本修复，升级需厂商评估、走变更审批"),
    ("505.2.1.SPC0900(由影响范围推定,待核实)", kbdpath.VENDOR_FIX_NOTE),
    ("待核实(建连线程池:505.2.1.SPC0800)", kbdpath.VENDOR_FIX_NOTE),
    ("推定 505.2.2", kbdpath.VENDOR_FIX_NOTE),
    ("看厂商通告", kbdpath.VENDOR_FIX_NOTE),
    ("", "修复版本知识库未登记，升级需厂商评估、走变更审批"),
])
def test_fix_note_names_a_version_only_when_it_is_settled(fixed, sentence):
    assert kbdpath.fix_note(fixed) == sentence
    assert kbdpath.VENDOR_FIX_NOTE == "修复版本需向厂商核实，升级需厂商评估、走变更审批"


def test_unsettled_fix_version_reaches_the_material():
    cat = _catalog(_entry(fixed_in="505.2.1.SPC0900(推定,待核实)"))
    ledger = _ledger()
    sub = _submit(_raw("确认是已知缺陷 KD-0005", FULL), ledger, catalog=cat)
    brief = render_writing_brief(ledger, sub)
    assert "  " + kbdpath.VENDOR_FIX_NOTE in brief.splitlines() and "推定" not in brief


# ---------------------------------------------------------------- 版本号提取统一

@pytest.mark.parametrize("raw, release", [
    ("PostgreSQL 9.2.4 (GaussDB Kernel 505.2.1.SPC0800 build 1234) compiled", "505.2.1.SPC0800"),
    ("PostgreSQL 9.2.4 (GaussDB Kernel 505.2.1.spc0800 build 1234)", "505.2.1.SPC0800"),
    ("GaussDB Kernel 503.1.0.SPC2000b build x", "503.1.0.SPC2000b"),
    ("GaussDB Kernel 503.1.0.spc2000B", "503.1.0.SPC2000B"),
    ("openGauss 7.0.0-RC3 build abc", "7.0.0-RC3"),
    ("GaussDB Kernel 505.2.1.SPC0800build", "505.2.1.SPC0800"),
])
def test_version_extraction_is_the_same_everywhere(raw, release):
    assert kbv.kernel_release(raw) == release
    assert _extract_kernel_version_str(raw) == release
    assert ep_parsers.parse_version_meta(raw)[2] == release
    assert kbv.parse_version(release) == kbv.parse_version(release.upper())


def test_letter_suffix_changes_the_verdict():
    meta = {"affected_versions": "<= 503.1.0.SPC2000a", "applies": {"product": "GaussDB"}}
    assert kbdefect.defect_applicability(meta, "GaussDB", _extract_kernel_version_str("GaussDB Kernel 503.1.0.spc2000a"))[0] is True
    assert kbdefect.defect_applicability(meta, "GaussDB", _extract_kernel_version_str("GaussDB Kernel 503.1.0.SPC2000b"))[0] is False


# ---------------------------------------------------------------- 首诊包:合并缺陷路径、提醒只在有命中时出现

def test_triage_hits_merge_paths_and_hint_only_when_defects():
    hit = sg.DefectPathHit(symptom_id="symptom:s", symptom="存储过程变慢", rootcause_id="rootcause:r",
                           rootcause="定制计划放大内存", defect_id="defect:KD-0005", defect="KD-0005",
                           actions=(("action:a", WORKAROUND),), cases=(), sources=(), min_confidence=1.0)
    f = kbdpath.judge(hit, _entry(), "GaussDB", "505.2.1.SPC0800").to_dict()
    item = SimpleNamespace(paths=(SimpleNamespace(defect=f),))
    merged = kb_terms._merge_defects([{"id": "KD-0005", "title": TITLE, "verdict": "x", "score": 0.7}], [item])
    (rec,) = merged
    assert rec["applicability"] == kbdpath.CONFIRMED and rec["score"] == 0.7 and len(rec["criteria"]) == 3
    assert rec["workarounds"] == [WORKAROUND] and rec["conclusion"][1].startswith("确认是已知缺陷 KD-0005")
    line = tsummary._knowledge_line({"defects": merged})
    assert "KD-0005(确认适用)" in line and "版本适用不等于命中，鉴别条件逐条有实测读数前不得归为该缺陷" in line
    assert tsummary._knowledge_line({"defects": []}) == "" and tsummary.defect_hint([]) == ""
    pack = SimpleNamespace(evidence=(), candidate_causes=(), stop_decision=None, query_text="", kb_hits={"defects": merged})
    bare = SimpleNamespace(**{**pack.__dict__, "kb_hits": {"defects": []}})
    extra = len(tsummary.defect_hint(merged).encode("utf-8"))
    assert tsummary.stdout_budget(pack) - tsummary.stdout_budget(bare) == min(extra, tsummary.MAX_MULTI_BYTES
                                                                              - tsummary.stdout_budget(bare))


def test_criteria_items_split_on_sequential_numbers_only():
    assert kbdpath.criteria_items(CRITERIA)[2].endswith("耗时从 1.6 秒升到 40 秒")
    assert len(kbdpath.criteria_items(CRITERIA)) == 3
    assert kbdpath.criteria_items("满足下列条件:1) 甲 2) 乙") == ("甲", "乙")
    assert kbdpath.criteria_items("只有一段说明") == ("只有一段说明",) and kbdpath.criteria_items("") == ()


def test_kb_render_marks_confirmed_paths_as_conditional_and_skips_not_applicable():
    from common.kb import render as kbrender
    hit = sg.DefectPathHit(symptom_id="symptom:s", symptom="s", rootcause_id="rootcause:r", rootcause="r",
                           defect_id="defect:KD-0005", defect="KD-0005", actions=(), cases=(), sources=(), min_confidence=1.0)
    ok = kbdpath.judge(hit, _entry(), "GaussDB", "505.2.1.SPC0800").to_dict()
    na = kbdpath.judge(hit, _entry(product="GaussDB 分布式"), "GaussDB", "505.2.1.SPC0800").to_dict()
    path = SimpleNamespace(symptom="s", rootcause="r", action="", cases=(), support=0)
    assert kbrender._DEFECT_GATE in kbrender._path_line(SimpleNamespace(**path.__dict__, defect=ok))
    line = kbrender._path_line(SimpleNamespace(**path.__dict__, defect=na))
    assert "不适用本实例,不出结论" in line and "确认是" not in line and "疑似" not in line
