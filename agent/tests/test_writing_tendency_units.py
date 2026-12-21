"""写作素材:潜在根因分不开时也给倾向,按语句归并的事务中空闲会话分开写(v1.7.2 rc7)。

守这几条:
  · 潜在根因的确定程度(CERTAINTY_RULE):实测分不开几个方向时仍按可能性排序,开头写更可能的那一个和素材里的依据
    (读数或参数、时长、时刻这类条件),「还不能确定」不能代替倾向;素材里确实没有能分出主次的依据时不凭空排序,
    写清靠哪份数据能分开。有依据、没依据两种台账都带这一句;已确证的写作要求不受影响;
  · 读数口径:同一次取数按语句归并的几类里,有的近 10 分钟还新开、有的没有新开时,点名两边、分开下结论;
    只写「近 10 分钟还新开 N 个」「没有新开」,不写成在增长;都在新开或都没新开、不是同一次取数的不出这句。
"""
from dataclasses import replace

from common.evidence import readings, renderer
from common.evidence.ledger import EvidenceItem, EvidenceLedger
from common.evidence.renderer import (CERTAINTY_RULE, CONFIRMED_CERTAINTY_RULE, render_writing_brief,
                                      render_writing_views)
from common.evidence.schema import StructuredJudgment
from common.evidence.submission import prepare_submission

AT = "2026-12-17 10:00:00"
HEALTH = "record:gaussdb-health"
DIM = "Idle-in-Transaction by Statement"
NEW_SHAPE = "UPDATE t_a SET status = ? WHERE id = ?"
OLD_SHAPE = "select * from t_b where k = ? for update"
QUERY = "库里事务中空闲的会话越来越多，帮我看看是哪来的"


def _iit(eid, shape, metric, value, earliest, latest, ts=AT, kind="measured"):
    return EvidenceItem(eid, HEALTH, "此刻（检查于 %s），%s：%s 的 %s = %s（用户=u1，最早一条事务开始于=%s，最近一条事务开始于=%s）"
                        % (ts, DIM, shape, metric, value, earliest, latest),
                        kind=kind, category=DIM, metric=metric, value=value, objects=(shape,), ts=ts)


def _two_waves(ts=AT):
    return (_iit("E1", NEW_SHAPE, "会话数", "14", "9 分钟前", "30 秒前", ts),
            _iit("E2", NEW_SHAPE, readings.RECENT_OPEN_METRIC, "14", "9 分钟前", "30 秒前", ts),
            _iit("E3", OLD_SHAPE, "会话数", "10", "2.0 小时前", "1.9 小时前", ts),
            _iit("E4", OLD_SHAPE, readings.RECENT_OPEN_METRIC, "0", "2.0 小时前", "1.9 小时前", ts))


def _ledger(*items, query=QUERY):
    return EvidenceLedger("20261217-100000-abcdefabcdef", "inst__db", "openGauss 主备", items=tuple(items), query_text=query)


def _potential(*roots):
    return {"status": "potential", "root_causes": [{
        "primary_object": obj, "title": "%s 的会话停在事务中" % obj, "evidence_ids": [eid],
        "missing": "还差这类会话对应的应用"} for obj, eid in roots]}


def _brief(ledger, judgment):
    sub = prepare_submission(ledger, judgment)
    assert sub.result.ok, sub.result.violations
    return render_writing_brief(ledger, sub)


# ── 潜在根因的确定程度 ────────────────────────────────────────────

def test_the_rule_asks_for_a_tendency_backed_by_the_material():
    assert "仍按可能性排序" in CERTAINTY_RULE and "开头写更可能的那一个和素材里的依据" in CERTAINTY_RULE
    assert "参数、时长、时刻对不对得上这类条件" in CERTAINTY_RULE
    assert "「还不能确定」可以说，但不能代替倾向" in CERTAINTY_RULE
    assert "才写只能缩小到这几个方向" not in CERTAINTY_RULE, "分不开时不再只停在缩小范围"
    assert "被实测排除的方向" in CERTAINTY_RULE and "「还差」只写这一环" in CERTAINTY_RULE, "已分开的写法照旧"


def test_with_a_basis_in_the_material_the_potential_brief_asks_for_the_leading_one():
    feedback = EvidenceItem("E7", "record:gaussdb-config", "此刻，参数：hot_standby_feedback = off", category="参数",
                            metric="hot_standby_feedback", value="off", objects=("hot_standby_feedback",), ts=AT)
    ledger = _ledger(*_two_waves(), feedback)
    brief = _brief(ledger, _potential((NEW_SHAPE, "E1"), (OLD_SHAPE, "E3")))
    assert CERTAINTY_RULE in brief and CONFIRMED_CERTAINTY_RULE not in brief
    assert "近 10 分钟还新开 14 个" in brief, "倾向能引的依据就在素材里"


def test_without_any_basis_the_rule_forbids_an_unfounded_order():
    assert "素材里确实没有能分出主次的依据时，不凭空排序" in CERTAINTY_RULE
    assert "写清靠哪份数据能把这几个方向分开" in CERTAINTY_RULE
    symptom = EvidenceItem("E5", "triage.sessions", "此刻事务中空闲的会话 24 个", category="sessions",
                           metric="idle_in_transaction", value=24, objects=("实例",), ts=AT)
    brief = _brief(_ledger(symptom), _potential(("实例", "E5")))
    assert CERTAINTY_RULE in brief
    assert readings.OPENING_RULE not in brief, "台账里没有按语句归并的读数时不出分开写那句"


def test_confirmed_instructions_are_unaffected():
    judgment = StructuredJudgment.from_dict({"status": "confirmed", "root_causes": []})
    plain = renderer._confirmed_instructions(judgment)
    assert CERTAINTY_RULE not in plain and not any("仍按可能性排序" in line for line in plain)
    assert renderer._confirmed_instructions(judgment, True)[1] == CONFIRMED_CERTAINTY_RULE
    assert "仍按可能性排序" not in CONFIRMED_CERTAINTY_RULE


# ── 按语句归并:还在新开的和早已不再新开的分开写 ──────────────────────

def test_a_class_still_opening_and_one_long_settled_are_written_apart():
    (line,) = readings.opening_lines(_two_waves())
    assert line.startswith("- 按语句归并的事务中空闲会话（%s 那一刻）：" % AT)
    assert "%s 近 10 分钟还新开 14 个" % NEW_SHAPE in line
    assert "%s 近 10 分钟没有新开（最近一条也是 1.9 小时前开始）" % OLD_SHAPE in line
    assert line.endswith(readings.OPENING_RULE)
    assert "最老的那几条不一定是主要来源" in line and "分开下结论" in line
    assert line.count("增长") == 1 and "不写成在增长" in line, "只写新开几个,不说在增长"


def test_no_line_when_every_class_opens_or_none_does():
    opening = [it for it in _two_waves() if it.objects == (NEW_SHAPE,)]
    settled = [it for it in _two_waves() if it.objects == (OLD_SHAPE,)]
    assert readings.opening_lines(opening) == [] and readings.opening_lines(settled) == []
    other_moment = [it for it in _two_waves("2026-12-17 09:00:00") if it.objects == (OLD_SHAPE,)]
    assert readings.opening_lines(opening + other_moment) == [], "不是同一次取数的不放在一起比"
    guessed = [replace(it, kind="inferred") if it.id == "E4" else it for it in _two_waves()]
    assert readings.opening_lines(guessed) == [], "只认实测读数"


def test_many_classes_name_the_first_few():
    rows = list(_two_waves())
    for n in range(3):
        rows.append(_iit("N%d" % n, "update t_%d set x = ?" % n, readings.RECENT_OPEN_METRIC, str(n + 1), "5 分钟前", "1 分钟前"))
    (line,) = readings.opening_lines(rows)
    assert "%s 近 10 分钟还新开 14 个" % NEW_SHAPE in line and "update t_2 set x = ? 近 10 分钟还新开 3 个" in line
    assert "等 4 类" in line and "update t_0" not in line, "还在新开的按个数从多到少,只点名前两类"


def test_the_material_section_carries_the_line():
    brief = _brief(_ledger(*_two_waves()), _potential((OLD_SHAPE, "E3")))
    section = brief.split(readings.SECTION_TITLE, 1)[1].split("###", 1)[0]
    assert readings.OPENING_RULE in section and "%s 近 10 分钟还新开 14 个" % NEW_SHAPE in section, \
        "判断只引了老的那一类,素材照样点出还在新开的那类"
    md, views = render_writing_views(_ledger(*_two_waves()), prepare_submission(
        _ledger(*_two_waves()), _potential((OLD_SHAPE, "E3"))))
    assert readings.OPENING_RULE in views[0]


def test_new_wording_carries_no_scene_or_test_words():
    for text in (CERTAINTY_RULE, readings.OPENING_RULE, readings.OPENING_HEAD, readings.OPENING_SOME,
                 readings.OPENING_NONE, readings.OPENING_LATEST):
        assert not any(word in text for word in ("评测", "mock", "题号", "备库", "冲突", "t_a", "t_b")), text
