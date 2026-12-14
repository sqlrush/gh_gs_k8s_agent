"""变更后巡检的参数变更归因预填(common/inspect/param_attribution.py)与它在提交块里的位置。

钉住:平台参数修改历史 + 首诊增量最大的语句 → 参数变更根因,primary_object 是语句,标题与机制点名参数和新旧值;
变更后这条语句的机理读数(临时文件溢出)与变更前实例级同一机理的读数都在时交确证,缺哪样交潜在根因并写明怎么补;
处置是按变更流程把参数回退到变更记录里的原值(人工、影响面);都过得了证据门。没有变更记录或没有登记机理的参数不预填。
变更类触发时它排在候选原因之前;首诊回执里派子代理、直接调诊断脚本的说法换成巡检会话能照做的。样例是通用假名字。
"""
import pathlib

from common.evidence import paramchange
from common.evidence.ledger import EvidenceItem, EvidenceLedger
from common.evidence.submission import prepare_submission
from common.inspect import param_attribution as pa, receipt, submit_block as sb

CHANGE = EvidenceItem(id="E9", source=paramchange.PLATFORM_SOURCE, category="inspect", metric="change",
                      ts="2030-01-03 09:05:00", objects=(),
                      summary="时间窗内参数模板修改 1 条：work_mem 64MB → 4MB（2030-01-03 09:05:00 修改，结果 SUCCESS）",
                      value={"probe": "param_history", "rows": [{"parameter_name": "work_mem", "old_value": "64MB",
                                                                 "new_value": "4MB", "updated_at": "2030-01-03 09:05:00",
                                                                 "update_result": "SUCCESS"}]})
DELTA = EvidenceItem(id="E3", source="triage.sql_delta", category="sql", metric="sql_window_total_ms", value=6519624.1,
                     baseline=1925287.9, contribution_pct=91.0, objects=("1234567890",), ts="2030-01-03 12:00:00",
                     summary="语句 1234567890：故障窗口与基线的累计耗时 6519624.1 / 1925287.9 ms，单次 129.4 ms / 38.2 ms")
BEFORE = EvidenceItem(id="E20", source="record:gaussdb-wdr collect", category="Database Stat", metric="概况",
                      value="临时溢出 41.31MiB", objects=("实例",), ts="2030-01-03 09:00:00",
                      summary="WDR 快照 18 → 19（2030-01-03 08:00 – 2030-01-03 09:00，60 分钟），Database Stat 概况："
                              "commit 1000 / rollback 1、临时溢出 41.31MiB")
AFTER = EvidenceItem(id="E30", source="record:gaussdb-wdr collect", category="Database Stat", metric="临时文件溢出",
                     value="57877.78MiB", objects=("1234567890",), ts="2030-01-03 12:00:00",
                     summary="WDR 快照 21 → 22（2030-01-03 11:00 – 2030-01-03 12:00，60 分钟），Database Stat：1234567890 的 "
                             "临时文件溢出 = 57877.78MiB（发现 WDR_TEMP_SPILL，阈值 >2048.00MiB）")
STATE = {"level": "L1", "handle": "h1", "ledger": "/l.json", "alert_verdict": "n/a",
         "trigger": {"instance": "10.0.0.9", "text": "参数变更后例行巡检", "source": "变更管理平台"}}


def _ledger(*items):
    return EvidenceLedger(ledger_id="L-p", instance_key="k-param", env_summary="e", items=tuple(items),
                          inspect={"window": {"begin": "2030-01-03 08:00:00", "end": "2030-01-03 12:00:00"}})


def test_mechanism_readings_on_both_sides_give_a_confirmed_rollback():
    ledger = _ledger(CHANGE, DELTA, BEFORE, AFTER)
    j = pa.judgment(ledger)
    root, act = j["root_causes"][0], j["actions"][0]
    assert j["status"] == "confirmed" and root["primary_object"] == "1234567890"
    assert "work_mem 由 64MB 改成 4MB" in root["title"] and root["confirm_check"]["exists_ids"] == ["E30"]
    assert root["confirm_check"]["time_match_ids"] == ["E9", "E20", "E30"]
    assert act["text"].endswith("work_mem 从 4MB 回退到变更前的 64MB") and act["manual"] and "全实例" in act["risk_reason"]
    assert prepare_submission(ledger, j).result.ok


def test_without_mechanism_readings_it_is_potential_and_says_how_to_get_them():
    ledger = _ledger(CHANGE, DELTA)
    j = pa.judgment(ledger)
    root = j["root_causes"][0]
    assert j["status"] == "potential" and root["evidence_ids"] == ["E9", "E3"]
    assert "gaussdb-wdr collect" in root["missing"] and "变更之前同一机理" in root["missing"]
    assert "回退到变更前的 64MB" in j["actions"][0]["text"] and prepare_submission(ledger, j).result.ok


def test_nothing_is_prefilled_without_a_change_or_a_slower_statement():
    assert pa.judgment(_ledger(DELTA, AFTER)) is None
    assert pa.judgment(_ledger(CHANGE)) is None
    odd = EvidenceItem.from_dict({**CHANGE.to_dict(), "value": {"rows": [{
        "parameter_name": "application_name", "old_value": "a", "new_value": "b", "updated_at": "2030-01-03 09:05:00",
        "update_result": "SUCCESS"}]}})
    assert pa.judgment(_ledger(odd, DELTA)) is None                                   # 没登记作用机理的参数


def test_change_triggers_get_the_parameter_block():
    text = sb.block(_ledger(CHANGE, DELTA, BEFORE, AFTER), STATE, "/s/inspect.py")
    assert "按参数变更根因预填（confirmed）" in text and '"status":"confirmed"' in text
    assert "只对受影响应用的账号单独设置" in text


def test_receipt_turns_diagnosis_fanout_into_inspection_wording():
    source = (pathlib.Path(__file__).resolve().parents[1] / "common" / "triage" / "summary.py").read_text("utf-8")
    first, second = receipt.FANOUT_LINE.split("。", 1)
    assert first + "。" in source and second in source                                # 与诊断回执的原话对得上
    text = ("调度计划：mode=fanout\n" + receipt.FANOUT_LINE + "\n"
            "B_SQL python3 $GSDB_SKILLS_DIR/gaussdb-diagnose/scripts/diagnose.py plan-branch --session h 1")
    got = receipt.for_inspection(text, "/s/inspect.py")
    assert "task 工具" not in got and receipt.INSPECT_FANOUT in got
    assert "B_SQL python3 /s/inspect.py plan-branch --session h 1" in got
