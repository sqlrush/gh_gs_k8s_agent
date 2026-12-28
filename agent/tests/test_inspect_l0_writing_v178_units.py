"""只给实例的巡检里,读数在台账却被素材禁提或没给出(v1.7.8 inspect_writing / leak_basis)。

现场(1.7.7):只给实例的巡检,结论是仍在执行的报表查询占着大量动态内存。台账里有三类读数,正文都没写:
  · 内存上下文 HashBatchContext 占 83.1%(E49):对象名 HashBatchContext 被列进「正文禁提」(keep_excluded
    只把关键健康数字的对象移出禁提,没管排除内存泄漏依据与告警核实依据的对象);
  · 平台核实:本实例没有告警、平台告警数全 0、存储使用率 38.23%、平台巡检异常 0 项(E18–E22)全在禁提里,
    写作要求却让开头交代「本次依据（…近 24 小时平台告警、平台最近一次巡检）」,正文只写了依据名、没写结果;
  · 动态内存使用率首诊 93.3%(E6)、内存分析 94.7%(E48):E48 不在排除内存泄漏的依据里,「续涨」没人写。
钉住:
  · 排除内存泄漏依据与告警核实依据条目的对象不进禁提;别的对象照旧禁提;
  · 上下文不足(要写「本次依据」)时单列一节平台核实结果(告警记录、告警数、存储使用率、平台巡检),这几条不进禁提;
    触发点名了具体对象的巡检不出这一节;
  · 动态内存使用率的几次读数按记录先后列进依据,写作要求让正文按先后写变化、不写成某个时刻的读数;
    结论不涉及内存、或台账里没有「内存是仍在执行的语句占着」的实测时照旧不出。
夹具 fixtures/v177/inspect_l0_mem/ins10l0_bhV9AYV:台账、state、触发与最后一次 render 的判断。"""
import json
import pathlib

from common.evidence import inspect_writing
from common.evidence.ledger import EvidenceLedger
from common.evidence.schema import StructuredJudgment
from common.inspect import leak_basis

FIXTURES = pathlib.Path(__file__).resolve().parent / "fixtures" / "v177"
L0 = FIXTURES / "inspect_l0_mem" / "ins10l0_bhV9AYV"
NAMED = FIXTURES / "inspect_autorender" / "v17418_Ab4KG9B"
MEMORY = {"status": "potential", "root_causes": [{
    "id": "RC1", "title": "长时间执行的语句占着大量动态内存", "primary_object": "140231864313600",
    "evidence_ids": ["E5", "E6", "E7"], "missing": "只有库内实测一类来源"}], "actions": []}
CONNECTIONS = {"status": "potential", "root_causes": [{
    "id": "RC1", "title": "空闲连接偏多", "primary_object": "trade-svc", "evidence_ids": ["E10"],
    "missing": "应用侧连接池配置"}], "actions": []}
# 素材「正文禁提」里的几行(原样,取自该次 render 的素材)
EXCLUDED = ["- statement_timeout", "- 2240718853", "- HashBatchContext", "- 1798247689.140231864313600",
            "- 140229417969408", "- pg_default",
            "- 时间窗内本实例没有告警记录（未给起点,取终点前 24 小时）",
            "- 平台当前告警数（全平台口径，不分实例）：系统/notice 0 条，系统/minor 0 条，系统/major 0 条，"
            "系统/critical 0 条，实例/notice 0 条，实例/minor 0 条，实例/major 0 条，实例/critical 0 条",
            "- 存储已用 1565.8 GB，共 4096.0 GB，使用率 38.23%",
            "- 时间窗内平台巡检 1 次；最近一次 2026-12-25 23:56:47「daily」状态 completed，异常项 0，执行失败项 0"
            "（未给起点,取终点前 168 小时）",
            "- 最近一次平台巡检检查项 17 项，不正常 0 项",
            "- 时间窗内本实例的平台任务 1 个：「CreateGaussDBV5AutoBackup」Completed（2026-12-26 01:26:49 ~ "
            "2026-12-26 01:51:06）（未给起点,取终点前 24 小时）"]


def _ledger(fixture=L0):
    return EvidenceLedger.from_dict(json.loads((fixture / "ledger.json").read_text(encoding="utf-8")))


def _judgment(data=None):
    return StructuredJudgment.from_dict(data or MEMORY)


def _section(lines, head):
    start = next(i for i, line in enumerate(lines) if line.startswith("### ") and head in line)
    end = next((i for i in range(start + 1, len(lines)) if lines[i].startswith("### ") or not lines[i]), len(lines))
    return lines[start + 1:end]


def test_leak_basis_objects_are_not_banned():
    kept = inspect_writing.keep_excluded(_ledger(), EXCLUDED, _judgment())
    assert "- HashBatchContext" not in kept and "- 1798247689.140231864313600" not in kept
    assert {"- statement_timeout", "- 2240718853", "- 140229417969408", "- pg_default"} <= set(kept), "别的对象照旧禁提"


def test_platform_check_results_are_listed_and_not_banned():
    ledger, judgment = _ledger(), _judgment()
    lines = inspect_writing.fact_lines(ledger, judgment)
    rows = _section(lines, inspect_writing.PLATFORM_CHECK_TITLE)
    assert [row.split("]")[0][3:] for row in rows] == ["E18", "E19", "E20", "E21", "E22"]
    assert "使用率 38.23%" in rows[2] and "（api.gaussdb.instance.volume_usage）" in rows[2]
    kept = inspect_writing.keep_excluded(ledger, EXCLUDED, judgment)
    assert not [line for line in kept if "告警" in line or "巡检" in line or "存储已用" in line]
    assert any(line.startswith("- 时间窗内本实例的平台任务") for line in kept), "平台任务不在这一节,照旧禁提"
    assert inspect_writing.PLATFORM_CHECK_LINE in inspect_writing.instructions(ledger, judgment)


def test_platform_check_heading_is_a_fact_section():
    """这一节的行形状与「库外实测（管控接口…」一节相同,标题也以它开头(读素材的一方按这个开头认台账行)。"""
    head = next(line for line in inspect_writing.fact_lines(_ledger(), _judgment())
                if inspect_writing.PLATFORM_CHECK_TITLE in line)
    assert head.startswith("### 库外实测（管控接口")


def test_no_platform_check_section_when_the_trigger_names_a_target():
    ledger = _ledger(NAMED)
    assert not ledger.inspect.get("sparse")
    judgment = StructuredJudgment.from_dict({"status": "issues_found", "health_issues": []})
    assert not [line for line in inspect_writing.fact_lines(ledger, judgment)
                if inspect_writing.PLATFORM_CHECK_TITLE in line]
    assert inspect_writing.PLATFORM_CHECK_LINE not in inspect_writing.instructions(ledger, judgment)


def test_dynamic_memory_usage_readings_are_listed_in_record_order():
    ledger, judgment = _ledger(), _judgment()
    ids = [it.id for it in inspect_writing.leak_items(ledger, judgment)]
    assert ids[:2] == ["E49", "E5"] and ids[-2:] == ["E6", "E48"]
    note = [line for line in inspect_writing.instructions(ledger, judgment) if "动态内存使用率" in line]
    assert len(note) == 1 and note[0].index("93.3%") < note[0].index("94.7%")
    assert "[E6]" in note[0] and "[E48]" in note[0] and "先后" in note[0]


def test_usage_readings_alone_do_not_make_a_leak_basis():
    """台账里只有使用率、没有「内存是仍在执行的语句占着」的实测时,不出排除内存泄漏的依据(使用率本身说明不了
    内存是谁占着;首诊那条使用率原来因为附注里有「仍在执行」也算进依据)。"""
    ledger = _ledger()
    usage = [it for it in ledger.items if it.id in ("E6", "E48")]
    assert leak_basis.basis(usage, ["E6"], _judgment()) == []


def test_conclusion_without_memory_keeps_the_old_behaviour():
    ledger, judgment = _ledger(), _judgment(CONNECTIONS)
    assert inspect_writing.leak_items(ledger, judgment) == []
    assert not [line for line in inspect_writing.instructions(ledger, judgment) if "动态内存使用率" in line]
    kept = inspect_writing.keep_excluded(ledger, EXCLUDED, judgment)
    assert "- HashBatchContext" in kept, "结论与内存无关时内存读数的对象照旧禁提"
