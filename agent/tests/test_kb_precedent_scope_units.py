"""先例要求采用的范围(v1.7.7 第 15 轮,common/evidence/precedent_scope.py 与 kb_policy._case_errors 的 gate4.precedent_not_adopted)。

现场(第 14 轮 H-WLC-06-gold tudoS4y / RENEhKX):删父表 acct.t_customer 慢、子表外键列缺前导索引的题,知识库按分数带回
「S3-20250701 大对象追加异常·动态内存耗尽」「S3-20250808 定时统计任务·TOAST 冻结清理」这类高分已确认先例。台账里只有首诊背景
与外键行读数,没有内存、回收类读数,问题也没说到,证据门仍要求「采用或以实测反证」,第一次提交被退回(tudoS4y 到截止线降级)。
现在:台账里没有先例所属类别的读数、问题也没说到这一类时,不要求采用;问题或读数说到这一类、或先例推不出类别时照旧要求。
夹具:fixtures/v177/r15_wl/wlc06_tudos4y.json、wlc06_renehkx.json(第一次 render 交的判断原样)。
同时核对 gaussdb-diagnose SKILL.md 的「当次实测到的持久状态」一段与 persistent_state.py 同一口径。
"""
import io
import json
import pathlib
import re
import time
from dataclasses import replace

from common.evidence import kb_policy
from common.evidence.ledger import EvidenceItem, EvidenceLedger, save_ledger
from common.evidence.schema import StructuredJudgment
from test_evidence_probe_first_units import _diagnose

FIXTURES = pathlib.Path(__file__).resolve().parent / "fixtures" / "v177" / "r15_wl"
SKILL = pathlib.Path(__file__).resolve().parents[1] / "skills" / "gaussdb-diagnose" / "SKILL.md"
MEMORY = "S3-20250701-APP-大对象追加异常被忽略导致动态内存迅速耗尽"
TOAST = "S3-20250808-APP-定时统计任务反复中断TOAST表冻结清理"
ENV, TODAY = "openGauss 5.0.3", "2026-12-25"


def _fixture(name):
    data = json.loads((FIXTURES / name).read_text(encoding="utf-8"))
    return EvidenceLedger.from_dict(data["ledger"]), data["judgment"]


def _required(ledger, judgment):
    j = StructuredJudgment.from_dict(judgment) if isinstance(judgment, dict) else judgment
    return [m for _f, rule, m in kb_policy.adoption_errors(ledger, j, None, ENV, TODAY) if rule == kb_policy.NOT_ADOPTED_RULE]


def test_wlc06_first_submissions_are_not_asked_to_adopt_memory_or_toast_precedents():
    for name in ("wlc06_tudos4y.json", "wlc06_renehkx.json"):
        ledger, judgment = _fixture(name)
        assert _required(ledger, judgment) == [], name


def test_precedent_is_still_required_when_the_question_names_its_category():
    ledger, judgment = _fixture("wlc06_renehkx.json")
    asked = replace(ledger, query_text=ledger.query_text + "清理作业跑的时候动态内存也涨得很快，内存高。")
    assert any(MEMORY in m for m in _required(asked, judgment)), "问题说到内存:内存类先例照旧要求"
    assert not any(TOAST in m for m in _required(asked, judgment)), "回收类仍没读数、也没说到"


def test_precedent_is_still_required_when_the_ledger_has_a_reading_of_its_category():
    ledger, judgment = _fixture("wlc06_renehkx.json")
    mem = EvidenceItem("E11", "record:gaussdb-memanalyze snapshot", "此刻（检查于 2026-12-25 16:17:30），动态内存 dynamic_used_memory "
                       "= 812 GB", category="Cache / Memory", metric="dynamic_used_memory", value=812, ts="2026-12-25 16:17:30")
    vac = EvidenceItem("E12", "record:gaussdb-vacuum", "此刻（检查于 2026-12-25 16:17:31），acct.t_invoice 的 TOAST 表 "
                       "last_autovacuum 停在 2026-10-20，autovacuum 取消 120 次", category="Dead Tuples & Bloat",
                       metric="last_autovacuum", value="2026-10-20", ts="2026-12-25 16:17:31")
    got = _required(replace(ledger, items=(*ledger.items, mem, vac)), judgment)
    assert any(MEMORY in m for m in got) and any(TOAST in m for m in got), got


def test_precedent_without_any_category_is_still_required():
    ledger, judgment = _fixture("wlc06_renehkx.json")
    bare = {"id": "S3-20250901-APP-某次故障", "title": "某次故障", "score": 1.2, "conclusion": "已确认",
            "distinguishing_evidence": "关键读数是：某个对象的某个值。"}
    kb = {**ledger.kb_hits, "precedents": [*ledger.kb_hits["precedents"], bare]}
    assert any("S3-20250901-APP-某次故障" in m for m in _required(replace(ledger, kb_hits=kb), judgment))


def test_render_with_session_does_not_ask_the_wlc06_fk_question_to_adopt_unrelated_precedents(tmp_path, monkeypatch, capsys):
    """SKILL.md 原样写法:diagnose.py render --session <句柄> --ledger <台账> --judgment=- <<'JSON'(RENEhKX 第一次提交)。"""
    ledger, judgment = _fixture("wlc06_renehkx.json")
    mod = _diagnose(tmp_path, monkeypatch, ledger.instance_key)
    path = save_ledger(replace(ledger, started_at=time.time() - 5))
    monkeypatch.setattr("sys.stdin", io.StringIO(json.dumps(judgment, ensure_ascii=False)))
    code = mod.main(["render", "--session", "zjxx7wsmbtyr", "--ledger", str(path), "--judgment=-"])
    captured = capsys.readouterr()
    text = captured.out + captured.err
    assert "证据门校验未通过" in text and "gate2.causal_support" in text, (code, text[-800:])
    assert MEMORY not in text and TOAST not in text and kb_policy.NOT_ADOPTED_RULE not in text, text[-1500:]


def _persistent_paragraph():
    body = SKILL.read_text(encoding="utf-8")
    m = re.search(r"\*\*当次实测到的持久状态（1\.7\.7）\*\*：[^\n]+", body)
    assert m, "SKILL.md 里找不到持久状态一段"
    return m.group(0)


def test_skill_persistent_state_paragraph_matches_persistent_state_py():
    text = _persistent_paragraph()
    assert "`confirm_check`" in text and re.search(r"confirm_check[^。]*exists_ids", text), "编号写在 confirm_check 里"
    for phrase in ("索引不可用", "外键列缺前导索引", "序列落后于表内最大键值", "触发器被禁用", "UNLOGGED",
                   "session_replication_role", "default_transaction_read_only", "点名", "某一次具体事件", "只问此刻",
                   "之后才形成", "primary_object"):
        assert phrase in text, phrase
