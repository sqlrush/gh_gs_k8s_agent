"""截止收尾稿挑读数与线索句(v1.7.8,common/evidence/closing_facts.py select_facts、degraded.py)。

1.7.7 里问「动态内存一刻钟前一百二三十 G，现在两百 G 还在涨」,模型补采了 memanalyze、procinfo、config,到截止线
没交判断,插件按台账出截止收尾稿:
  · 挑读数的字节上限只有 1024,只挑进了会话、上下文、源码检查四条;与所报现象同口径的实例级读数(动态内存使用率
    80.3%,205.55 GB / 256.00 GB)和本轮点名查的参数现值(behavior_compat_options)都没进收尾稿;
  · 线索后面接的是「这些读数只能作为排查方向，还不能据此下结论；还差把这条线索和故障时段、影响直接对上的实测依据」,
    不说读数落在哪个对象上,也不说只差哪一项;
  · 卡在知识库上的收尾写「请核对相关规范或案例的适用条件」,不说是哪条规范或案例。
另外写作素材(已确证)里,计划变化那条读数还带着「若内层随外层逐行访问……若确认为参数敏感」这句带保留的后续步骤,
和已确证的结论对不上。
截止收尾的夹具是现场台账原样(tests/fixtures/v177/r178/6siSoGS_ledger.json),按插件原路出稿(deferred.py --ledger)。
"""
import json
import os
import pathlib
import shutil
import subprocess
import sys
from dataclasses import replace

from common.evidence import closing_facts, degraded
from common.evidence.ledger import EvidenceItem, EvidenceLedger, load_ledger
from common.evidence.renderer import render_degraded_inconclusive
from common.skillrecord import analyze_moment as am

FIX = pathlib.Path(__file__).resolve().parent / "fixtures" / "v177" / "r178"
DEFERRED = pathlib.Path(__file__).resolve().parents[1] / "common" / "evidence" / "deferred.py"
MEMORY_LEVEL = "实例的动态内存使用率为 80.3%（dynamic_used_memory 205.55 GB / max_dynamic_memory 256.00 GB）"
SETTING = "参数 behavior_compat_options 的现值为 proc_outparam_override（改过默认值）"
SESSION = "会话 1798268795.139792923838208"


def _closeout(tmp_path, name):
    src = FIX / (name + "_ledger.json")
    key = json.loads(src.read_text(encoding="utf-8"))["instance_key"]
    ledger = tmp_path / name / "evidence" / key / src.name
    ledger.parent.mkdir(parents=True)
    shutil.copy(src, ledger)
    done = subprocess.run([sys.executable, "-I", str(DEFERRED), "--ledger", str(ledger), "--reason", "采集时间已到"],
                          env=dict(os.environ, GSDB_HOME=str(tmp_path / name)), text=True, capture_output=True, timeout=60)
    assert done.returncode == 0, done.stderr
    return json.loads(done.stdout)["markdown"]


def test_closeout_keeps_the_instance_level_reading_and_the_setting_read_this_round(tmp_path):
    conclusion = _closeout(tmp_path, "6siSoGS").partition("**下一步**")[0]
    assert MEMORY_LEVEL in conclusion and SETTING in conclusion, conclusion
    for kept in ("78.92 GB", "SPI Proc 已用 71.00 GB", "第 14 行", "7.22 GB"):
        assert kept in conclusion, kept
    assert "statement_timeout" not in conclusion, "实例级读数只收与所报现象同口径的"
    ledger = load_ledger(str(FIX / "6siSoGS_ledger.json"))
    picked = closing_facts.select_facts(ledger, pair=True)
    assert [r.id for r in picked] == ["E18", "E9", "E8", "E54", "E43", "E20"], "补的两条排在前两条之后,原有四条照旧都在"
    assert sum(len(r.text.encode()) for r in picked) <= closing_facts.CLOSING_BYTES


def test_closeout_names_the_object_and_the_one_missing_item(tmp_path):
    text = _closeout(tmp_path, "6siSoGS")
    conclusion, _, step = text.partition("**下一步**")
    assert "只能作为排查方向" not in conclusion and "还差把这条线索和故障时段" not in conclusion, conclusion
    assert "这些读数还不能据此下结论；还差对%s 隔几分钟再取一次同样的读数，看是否随所报现象同步变化。" % SESSION \
        in conclusion, "读数句里已经写了会话号,方向不再重复,缺口点名它"
    assert "人工暂停相关作业" in step and "经审批人工结束会话" in step, "下一步照旧按第一条读数写"


def test_a_subject_not_in_the_reading_is_named_in_the_direction():
    row = closing_facts.Fact("E5", "record:gaussdb-health", ("order-svc",), "", "连接数", "本次检查，连接数为 812。", "")
    clue = degraded._reading_clue(row.text, [degraded.fact_subject(row)], "")
    assert clue.direction == "这些读数落在 order-svc 上，还不能据此下结论" and clue.subject == "order-svc"
    assert degraded.fact_subject(replace(row, objects=("123",), text="JobWorker 会话 123 已用内存 5 GB。")) == "会话 123"


def test_the_one_missing_item_is_the_unchecked_must_check_when_there_is_one():
    item = EvidenceItem("E3", "record:gaussdb-health", "此刻，Connections：order-svc 的 连接数 = 812", category="Connections",
                        metric="连接数", value=812, objects=("order-svc",))
    ledger = EvidenceLedger("L", "node", "", items=(item,), query_text="报表账号 rpt_user 查表报 permission denied")
    lines = degraded.conclusion_lines(("实例", "当前采样"), [item], cited=[item], live=True, query=ledger.query_text,
                                      ledger=ledger)
    body = lines[2]
    assert "这些读数还不能据此下结论；还差「实际角色的模式与表权限」这一项读数。" in body, body
    assert body.count("还差") == 1, body


def test_writing_material_keeps_its_limits_and_takes_no_extra_readings():
    ledger = load_ledger(str(FIX / "6siSoGS_ledger.json"))
    cited = tuple(it.id for it in ledger.items)
    writing = closing_facts.select_facts(ledger, cited=cited)
    assert len(writing) <= 4 and sum(len(r.text.encode()) for r in writing) <= 1024
    assert not {"E8", "E54"} & {r.id for r in writing}, "实例级读数与参数现值只补进截止收尾稿"
    closing = closing_facts.select_facts(ledger, cited=cited, pair=True)
    assert {"E8", "E54"} <= {r.id for r in closing} and closing[0].id == writing[0].id


def test_no_extra_readings_without_a_lead_reading():
    level = EvidenceItem("E1", "record:gaussdb-memanalyze snapshot", "此刻，L1 实例内存：实例 的 动态内存使用率 = 80.3%",
                         category="L1 实例内存", metric="动态内存使用率", value="80.3%", objects=("实例",))
    ledger = EvidenceLedger("L", "node", "", items=(level,), query_text="动态内存一直在涨")
    assert closing_facts.select_facts(ledger, pair=True) == (), "没有可当线索的读数时照旧走逐条列读数那一支"


PLAN = ("语句。已核对索引目录。本次语句的编号(unique_sql_id):7980。" + am.CHANGE_HEAD
        + "2031-03-02 01:00 那一小时起换了计划,变化前(2031-02-24 02:00)是 Hash Join,变化后是 Nested Loop"
        ";变化后计划里少估最严重的扫描节点:abc 估算 12 行、实际 299 行,少估 24.9 倍。")


def test_confirmed_writing_material_drops_the_hedged_plan_follow_but_the_closeout_keeps_it():
    item = EvidenceItem("E1", "sqltune.plan", PLAN, metric="observed_plan", objects=("acct.t",))
    ledger = EvidenceLedger("L", "node", "", items=(item,), query_text="批处理查询超时怎么办")
    writing = closing_facts.select_facts(ledger, cited=("E1",), primary=("acct.t",))
    assert [r.id for r in writing] == ["E1"] and "Nested Loop" in writing[0].text
    assert writing[0].next_step == "", "写作素材只在已确证 / 潜在根因时取,带保留的后续步骤不再塞进去"
    closing = closing_facts.select_facts(ledger, pair=True)
    assert "若确认为参数敏感" in closing[0].next_step
    assert "SQL PATCH" in render_degraded_inconclusive(ledger)


def test_kb_family_names_the_entry_and_what_to_check():
    item = EvidenceItem("E2", "record:gaussdb-health", "此刻，Connections：order-svc 的 连接数 = 812", category="Connections",
                        metric="连接数", value=812, objects=("order-svc",))
    hits = {"precedents": [{"id": "S3-1", "title": "连接池配置过大挤占会话处理线程", "score": 1.2}], "rules": []}
    ledger = EvidenceLedger("L", "node", "", items=(item,), query_text="应用拿不到连接", kb_hits=hits)
    lines = degraded.conclusion_lines(("实例", "当前采样"), [item], cited=[item], live=True, family="kb",
                                      query=ledger.query_text, ledger=ledger)
    text = "\n".join(lines)
    assert "核对相关规范或案例的适用条件" not in text and "还需要核对知识库原文" not in text, text
    assert "还差把知识库案例「连接池配置过大挤占会话处理线程」写明的适用条件与本次实测逐条对上" in text, text
    assert "请 DBA 对照知识库案例「连接池配置过大挤占会话处理线程」写明的适用条件，逐条核对本次实测里的 order-svc，" in text
    bare = degraded.conclusion_lines(("实例", "当前采样"), [item], cited=[item], live=True, family="kb",
                                     query=ledger.query_text, ledger=replace(ledger, kb_hits={}))
    assert "还差把所引规范或案例原文写明的适用条件与本次实测逐条对上" in "\n".join(bare)
