"""写作素材保留「需人工执行」，并给本轮其他技能核实的事实一个进素材的入口。

终答由单独的写作请求只看素材写成，看不到对话里其他技能的输出：素材写着「实施方式=需人工执行」时终答可能改写或省略；
台账外的技能查到的写入大户(会话 pid、表名、日志生成速度)不进素材，终答就一个都写不出来。现在：
  · 有需人工执行的处置时，写作要求点名原样写出「需人工执行」；
  · 判断里的 facts 写本轮其他技能核实的关键事实，原样进素材(只作事实转述，不进证据门)；
    带建议或因果断言的分句、系统 SQL、没有数字或对象名的空话不采用。
"""
import json

from common.evidence.ledger import from_triage_pack
from common.evidence.renderer import render_writing_brief, render_writing_views
from common.evidence.schema import ActionItem, StructuredJudgment
from common.evidence.submission import prepare_submission
from common.evidence import relayed_facts
from common.triage import running_sql
from test_triage_running_sql_units import IO_QUERY, NOISE, _export, _triage  # noqa: E402

WAL_FACT = "health.py --include wal（主库）：日志生成 31.7 MB/s，写入最多的会话 pid=140207465372871（etl-app，etl_user）在写 t_ledger_old"
SAMPLES = [[*NOISE, _export(622)], [_export(623)], [_export(624, event="BufFileWrite")]]


def _ledger(tmp_path):
    _, result = _triage(tmp_path, SAMPLES)
    item = next(ev for ev in result.evidence if ev.source == running_sql.SOURCE)
    return from_triage_pack(result, query_text=IO_QUERY), item


def _confirmed(item, **extra):
    return {"status": "confirmed", "root_causes": [{"candidate_id": item.id}],
            "actions": [{"root_cause_id": "RC1", "candidate_id": "A-%s-APP" % item.id}], **extra}


def test_a_manual_action_asks_the_writer_to_keep_the_words_verbatim(tmp_path):
    ledger, item = _ledger(tmp_path)
    checked = prepare_submission(ledger, _confirmed(item))
    assert checked.result.ok, checked.result.violations
    _, (facts, instructions) = render_writing_views(ledger, checked)
    assert "实施方式=需人工执行" in facts
    assert relayed_facts.MANUAL_RULE in instructions and "「需人工执行」" in relayed_facts.MANUAL_RULE


def test_without_a_manual_action_there_is_no_manual_rule():
    automatic = ActionItem.from_dict({"priority": "P1", "text": "按计划调整", "manual": False})
    assert relayed_facts.rules(StructuredJudgment(status="confirmed", actions=(automatic,))) == []
    assert relayed_facts.rules(StructuredJudgment(status="inconclusive", facts=("表 t_a 有 3 个索引",))) == [
        relayed_facts.FACTS_RULE]


def test_facts_from_other_skills_reach_the_writer_verbatim(tmp_path):
    ledger, item = _ledger(tmp_path)
    checked = prepare_submission(ledger, _confirmed(item, facts=[WAL_FACT]))
    assert checked.result.ok, checked.result.violations
    assert checked.judgment.facts == (WAL_FACT,)
    _, (facts, instructions) = render_writing_views(ledger, checked)
    assert relayed_facts.HEADING in facts and "- " + WAL_FACT in facts.splitlines()
    assert relayed_facts.FACTS_RULE in instructions


def test_facts_also_reach_an_inconclusive_brief(tmp_path):
    ledger, _ = _ledger(tmp_path)
    checked = prepare_submission(ledger, {"status": "inconclusive", "facts": [{"skill": "health.py", "fact": "复制槽 2 个均在线"}]})
    assert checked.result.ok, checked.result.violations
    _, (facts, _) = render_writing_views(ledger, checked)
    assert "- health.py：复制槽 2 个均在线" in facts.splitlines()


def test_advice_cause_and_system_sql_clauses_are_left_out(tmp_path):
    ledger, item = _ledger(tmp_path)
    facts = [WAL_FACT + "，造成备库回放跟不上，建议立即结束该会话",
             "活跃会话很多",
             "SELECT pg_terminate_backend(140207465372871) 可以结束它",
             WAL_FACT]
    checked = prepare_submission(ledger, _confirmed(item, facts=facts))
    assert checked.judgment.facts == (WAL_FACT,)
    reasons = {c.reason for c in checked.corrections if c.field.startswith("facts")}
    assert reasons == {relayed_facts.CLAUSE_REASON, relayed_facts.VAGUE_REASON, relayed_facts.SQL_REASON,
                       relayed_facts.DUPLICATE_REASON}
    brief = render_writing_brief(ledger, checked)
    assert "建议立即结束" not in brief.split("### 正文禁提")[0]


def test_facts_are_capped_and_long_ones_cut_at_a_clause():
    long_fact = "；".join("表 t_part_%02d 本轮扫描 %d 万行" % (n, n * 10) for n in range(1, 30))
    kept, notes = relayed_facts.normalize([long_fact, *("会话 pid=%d 在等锁" % n for n in range(1000, 1010))])
    assert len(kept) == relayed_facts.MAX_FACTS
    assert len(kept[0]) <= relayed_facts.MAX_FACT_CHARS and kept[0].startswith("表 t_part_01 本轮扫描 10 万行")
    assert not kept[0].endswith("；")
    assert any(reason == relayed_facts.CAP_REASON for _, _, reason in notes)


def test_the_schema_round_trips_facts():
    judgment = StructuredJudgment.from_dict({"status": "db_normal", "facts": WAL_FACT})
    assert judgment.facts == (WAL_FACT,)
    assert StructuredJudgment.from_dict(json.loads(json.dumps(judgment.to_dict()))).facts == (WAL_FACT,)
    assert "facts" not in StructuredJudgment.from_dict({"status": "db_normal"}).to_dict()


def test_the_template_mechanism_is_not_listed_as_unverified(tmp_path):
    """判断模板把候选标题填作机制,照抄提交时素材不该把它列进「提交原文未作为写作依据」。"""
    ledger, item = _ledger(tmp_path)
    checked = prepare_submission(ledger, _confirmed(item, root_causes=[
        {"candidate_id": item.id, "db_mechanism": running_sql.CANDIDATE_TITLE}]))
    assert checked.result.ok, checked.result.violations
    assert not [c for c in checked.corrections if c.field.endswith(".db_mechanism")]
    assert running_sql.CANDIDATE_TITLE not in render_writing_brief(ledger, checked).split("### 正文禁提")[1]
