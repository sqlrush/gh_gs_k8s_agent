"""巡检正文的开头两句与段落长度(v1.7.8 inspect_writing.instructions、巡检 SKILL.md)。

现场(1.7.7):写作要求只说「开头用 1–2 句『本次依据』……再写结论」(上下文不足时)、「开头先回答告警本身」(告警触发时),
触发点名了对象的巡检什么也没说;回答开头有的先铺现象、有的只交代依据不写实例和库,级别只留在状态注释里,
还有单段 800 字以上的文字墙。
钉住:每份巡检的写作要求都带开头两句的写法 —— 第一句交代本次依据、实例和库(实例与库取自巡检台账),第二句直接给
巡检状态里的级别和结论;正文每段不超过约 400 字。上下文不足、告警触发时的那一句与它一致,不再各说各的开头。
照旧:告警触发仍要先回答告警是否属实(用库内与平台实测各一个值);上下文不足仍要交代依据了什么。"""
import json
import pathlib

from common.evidence import inspect_writing
from common.evidence.ledger import EvidenceLedger
from common.evidence.schema import StructuredJudgment

FIXTURES = pathlib.Path(__file__).resolve().parent / "fixtures" / "v177"
L0 = FIXTURES / "inspect_l0_mem" / "ins10l0_bhV9AYV"
NAMED = FIXTURES / "inspect_autorender" / "v17418_Ab4KG9B"
SKILL = pathlib.Path(__file__).resolve().parents[1] / "skills" / "gaussdb-inspect" / "SKILL.md"
JUDGMENT = StructuredJudgment.from_dict({"status": "issues_found", "health_issues": []})


def _ledger(fixture):
    return EvidenceLedger.from_dict(json.loads((fixture / "ledger.json").read_text(encoding="utf-8")))


def _opening(lines):
    return [line for line in lines if line.startswith("开头两句")]


def test_every_inspection_gets_the_two_opening_sentences():
    for fixture in (L0, NAMED):
        ledger = _ledger(fixture)
        line, = _opening(inspect_writing.instructions(ledger, JUDGMENT))
        mark = ledger.inspect
        assert "第一句交代本次依据、实例和库" in line and "第二句直接给" in line and "级别" in line
        assert "对实例 %s（库 %s）" % (mark["instance"], mark["db"]) in line, fixture.name
        assert "400 字" in line


def test_sparse_and_alert_lines_agree_with_the_opening():
    sparse = _ledger(L0)
    assert sparse.inspect.get("sparse")
    lines = inspect_writing.instructions(sparse, JUDGMENT)
    assert "第一句" in inspect_writing.SPARSE_LINE and inspect_writing.SPARSE_LINE in lines
    assert "例行全量体检" in inspect_writing.SPARSE_LINE, "照旧:上下文不足时交代依据了什么"
    alert = EvidenceLedger("L-alert", "10.0.0.9-5432", "", inspect={
        "instance": "10.0.0.9", "db": "trade", "alert_verdict": "confirmed", "alert_basis": "库内 92%，平台 91%"})
    lines = inspect_writing.instructions(alert, JUDGMENT)
    line, = [x for x in lines if x.startswith("本次由告警触发")]
    assert "开头先回答告警本身" not in line and "第二句" in line
    assert "属实" in line and "库内实测和平台实测的值各一个" in line, "照旧:要回答告警是否属实"
    assert "对实例 10.0.0.9（库 trade）" in _opening(lines)[0]


def test_opening_without_instance_or_db_stays_generic():
    bare = EvidenceLedger("L-bare", "x", "", inspect={"alert_verdict": "n/a"})
    line, = _opening(inspect_writing.instructions(bare, JUDGMENT))
    assert "对实例 X（库 Y）" in line


def test_skill_rules_carry_the_opening_and_paragraph_length():
    rules = SKILL.read_text(encoding="utf-8").split("## 规则", 1)[1].split("## 回答模板", 1)[0]
    assert "第一句交代本次依据、实例和库" in rules and "第二句直接给巡检状态里的级别" in rules
    assert "不只留在状态注释里" in rules and "400 字" in rules


def test_agents_prompt_agrees_with_the_opening():
    text = (SKILL.parents[2] / "AGENTS-inspect.md").read_text(encoding="utf-8").split("## 写作", 1)[1]
    assert "第一句交代本次依据、实例和库，第二句直接给级别和结论" in text and "400 字" in text
    assert "开头用 1–2 句" not in text and "开头先回答告警本身" not in text
