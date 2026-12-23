"""换计划实测贯通到提交块(v1.7.0):回执、plan-branch 回包与 check 的提交块按同一份潜在根因预填。

真模型里(告警已恢复的 CPU 冲高):首诊回执记下了「语句换了执行计划、单次耗时 6.5 倍」和所读两张表的统计实测,回执末尾也给了
引用它们的潜在根因模板;可 plan-branch 回包与 check 的提交块走 ledger_submission,台账没有候选时只给 {"status":"inconclusive"},
模型无可照抄。日检(L0)里这条实测由拐点定位记下(sql:sqltune.exec_history),check 也只看到健康发现,预填了「健康」。钉住:
  1. 首诊(window_sql)与拐点定位两种换计划实测都认得;潜在根因引上所读表的统计实测与同一语句的计划证据(plan-branch 记的);
  2. 所读表最近一次收集统计早于换计划、统计行数少于实时行数时:标题写出这两点(都是实测),挂一条「收集统计信息」处置
     (ANALYZE 那张表,P2,DBA 人工执行、待审批),missing 写明还要核对估算行数、不收集的话下一次执行还会这样;
     没有这样的表时不挂处置,missing 照旧;
  3. 台账没有候选、有换计划实测时,ledger_submission(plan-branch 回包、check 的提交块共用)给这份潜在根因,不再是 inconclusive;
     巡检台账的标题写明按潜在根因预填;都过证据门(诊断档与巡检档);
  4. 没有换计划实测、也没有候选时照旧给 inconclusive;
  5. 拐点定位为同一条语句记了执行用户(sqlfetch.from_statement)时:潜在根因引上它、标题末尾写出执行用户,照样过证据门;
     别的语句的执行用户不引;
  6. (rc10)标题明说统计信息已滞后(所读表统计早于换计划、统计行数少于实时行数,都是实测);只有估算偏差、取不到表统计时
     写「疑似统计信息滞后」(是假设,不说成已证实);两个读数照抄、不写相减出的差额(证据门只认所引实测里原有的数字);
     missing 写明不重新收集统计的话下次执行仍会按同样的估算选计划;处置是一次性收集统计(止血)加「大批量数据变化后由 DBA
     显式收集」(根治),都是 P2、DBA 人工执行、待审批,都过证据门。
"""
import dataclasses
import json

import pytest

from common.evidence.ledger import EvidenceItem, EvidenceLedger
from common.evidence.submission import prepare_submission
from common.triage import potential, summary, window_sql

SID = "2718406935"
SHIFT = ("所问时段 18:42–19:44 里活跃会话涨得最多的语句 %s（SELECT t.txn_no FROM acct.t_txn t）：平均活跃会话 0.0 → 12.0 个；"
         "按小时的执行历史（statement_history）：2026-12-12 18:00 那一小时起执行计划变了（计划指纹 07bf4b7f → c8e89894，"
         "首个算子 Hash Join → Nested Loop），时段内单次平均 1134960.0 ms，是此前 6 天同一语句单次平均约 175550.0 ms 的 6.5 倍"
         % SID)
TXN = ("语句 %s 读的表 acct.t_txn：最近一次收集统计 2026-12-11 17:51:44（自动收集），早于它换计划的 2026-12-12 18:00 那一小时；"
       "统计行数（reltuples）300000000，实时行数（n_live_tup）329000000" % SID)
CHAN = ("语句 %s 读的表 acct.t_chan_txn：最近一次收集统计 2026-12-12 16:37:16（自动收集），早于它换计划的 2026-12-12 18:00 那一小时；"
        "统计行数（reltuples）203000000，实时行数（n_live_tup）203000000" % SID)
PLAN = ("本次语句 SELECT t.txn_no FROM acct.t_txn t JOIN acct.t_chan_txn c ON c.ref_no = t.ref_no。估算执行计划：Nested Loop  "
        "(cost=0.00..40431.58 rows=1605 width=130)\n  ->  Index Scan using idx_txn_clear_shard on t_txn t  "
        "(cost=0.00..40315.90 rows=1 width=75)。本次语句的编号(unique_sql_id):%s" % SID)
TS = "2026-12-12 19:44:25"


def _item(eid, source, summary, metric, value=None, baseline=None, objects=(), category="sql"):
    return EvidenceItem(id=eid, source=source, summary=summary, metric=metric, value=value, baseline=baseline,
                        objects=tuple(objects), category=category, ts=TS)


TRIAGE_ITEMS = (
    _item("E1", "triage.time_model", "本次前台采样：活跃会话 40 个，等锁会话 0 个", "active_sessions", 40),
    _item("E5", window_sql.SOURCE, SHIFT, window_sql.METRIC, 1134960.0, 175550.0, (SID, "acct.t_txn", "acct.t_chan_txn")),
    _item("E6", window_sql.SOURCE, TXN, window_sql.STATS_STALE_METRIC, 329000000.0, 300000000.0, ("acct.t_txn",)),
    _item("E7", window_sql.SOURCE, CHAN, window_sql.STATS_METRIC, 203000000.0, 203000000.0, ("acct.t_chan_txn",)),
)
PLAN_ITEM = _item("E21", "sqltune.plan", PLAN, "observed_plan", objects=("acct.t_txn", "acct.t_chan_txn"))
ONSET_ITEMS = (
    _item("E1", "triage.time_model", "本次前台采样：活跃会话 40 个，等锁会话 0 个", "active_sessions", 40),
    _item("E23", window_sql.HISTORY_SOURCE, SHIFT, "change",
          {"sql_id": SID, "during_ms": 1134960.0, "before_ms": 175550.0, "objects": [SID, "acct.t_txn"]},
          objects=(SID, "acct.t_txn"), category="inspect"),
    _item("E24", window_sql.FRESH_SOURCE, TXN, "change",
          {"sql_id": SID, "table": "acct.t_txn", "stale": True, "live_tuples": 329000000.0, "reltuples": 300000000.0,
           "objects": ["acct.t_txn"]},
          objects=("acct.t_txn",), category="inspect"),
)


def _ledger(items, inspect=None):
    return EvidenceLedger(ledger_id="L1", instance_key="10.0.0.9", env_summary="", query_text="",
                          eval_window={"begin": "2026-12-12 18:42:19", "end": TS, "mode": "window"},
                          started_at=0.0, items=tuple(items), inspect=dict(inspect or {}))


INSPECT = {"topics": ["cpu", "stats"], "level": "L2"}


@pytest.mark.parametrize("items, ids", [((*TRIAGE_ITEMS, PLAN_ITEM), ["E5", "E6", "E7", "E21"]),
                                        (ONSET_ITEMS, ["E23", "E24"])])
def test_both_kinds_of_shift_become_one_potential_root_with_the_analyze_action(items, ids):
    tpl = potential.template(items, {})
    assert tpl["status"] == "potential"
    (root,) = tpl["root_causes"]
    assert root["primary_object"] == SID and root["evidence_ids"] == ids
    assert root["title"] == (potential.PLAN_SHIFT_TITLE % SID
                             + potential.STALE_TITLE % ("acct.t_txn", 300000000, 329000000))   # 数字照抄统计实测
    assert "统计信息已滞后" in root["title"] and "多约" not in root["title"]       # 明说滞后;相减出的差额证据门不认
    assert root["missing"] == potential.STALE_MISSING % "acct.t_txn"
    assert "统计、参数和数据分布不变时，下次执行仍可能选到同类计划" in root["missing"]
    once, fix = tpl["actions"]
    for act in (once, fix):
        assert (act["kind"], act["priority"], act["executor"], act["target"], act["manual"], act["approval"]) == (
            "收集统计信息", "P2", "DBA", "acct.t_txn", True, "需要且待审批")
        assert act["root_cause_id"] == "RC1"
        assert act["why"] == "最近一次收集统计 2026-12-11 17:51:44（自动收集），早于它换计划的 2026-12-12 18:00 那一小时"
    assert once["text"] == "由 DBA 对 acct.t_txn 收集统计信息（ANALYZE acct.t_txn）。" and once["role"] == "止血"
    assert fix["text"] == potential.ROOTFIX_TEXT % ("acct.t_txn", "acct.t_txn") and fix["role"] == "根治"


def test_without_a_stale_table_there_is_no_action():
    items = (*TRIAGE_ITEMS[:2], TRIAGE_ITEMS[3])
    tpl = potential.template(items, {})
    (root,) = tpl["root_causes"]
    assert root["title"] == potential.PLAN_SHIFT_TITLE % SID and root["missing"] == potential.PLAN_SHIFT_MISSING
    assert tpl["actions"] == []


def _block(ledger):
    out = summary.ledger_submission(ledger, "/tmp/l.json", "h", [])
    return out, json.loads(out.rstrip("\n").split("\n")[-2])


@pytest.mark.parametrize("items", [(*TRIAGE_ITEMS, PLAN_ITEM), ONSET_ITEMS])
@pytest.mark.parametrize("inspect", [None, INSPECT])
def test_ledger_submission_without_candidates_prefills_the_shift(items, inspect):
    ledger = _ledger(items, inspect)
    out, sample = _block(ledger)
    assert sample["status"] == "potential" and sample["root_causes"][0]["primary_object"] == SID
    assert [a["role"] for a in sample["actions"]] == ["止血", "根治"]
    assert {a["kind"] for a in sample["actions"]} == {"收集统计信息"}
    assert "统计信息已滞后" in sample["root_causes"][0]["title"]
    assert ("按潜在根因预填" in out) is bool(inspect)
    checked = prepare_submission(ledger, sample)
    assert checked.result.ok, checked.result.violations
    dropped = [(c.field, c.reason) for c in checked.corrections]
    assert dropped == [], dropped              # 标题、处置的正文 / 理由 / 验证都进写作素材,不被当成未证实的表述删掉


def test_no_shift_no_candidate_stays_inconclusive():
    _, sample = _block(_ledger(TRIAGE_ITEMS[:1]))
    assert sample == {"status": "inconclusive"}


def test_shift_items_finds_both_kinds():
    assert [ev.id for ev in window_sql.shift_items((*TRIAGE_ITEMS, PLAN_ITEM))] == ["E5"]
    assert [ev.id for ev in window_sql.shift_items(ONSET_ITEMS)] == ["E23"]
    assert window_sql.shift_items(TRIAGE_ITEMS[:1]) == []


def test_the_window_activity_naming_the_app_is_cited_with_a_shift():
    """所问时段的活跃会话实测点名了涨的是哪个应用:换计划时一并引上,写作素材不把应用名列进正文禁提。"""
    active = _item("E4", "triage.window_active", "所问时段 12-12 18:42–19:44 里 19:09 这一分钟平均活跃会话 87.3，主要是 "
                   "report-svc 44.3；之前同样长的一段每分钟中位数 42.4，是它的 2.1 倍", "window_active_peak", 87.3, 42.4,
                   ("report-svc",), category="load")
    tpl = potential.template((*TRIAGE_ITEMS, active), {})
    assert "E4" in tpl["root_causes"][0]["evidence_ids"]
    sample = {"status": "potential", "root_causes": [summary._compact_potential(r) for r in tpl["root_causes"]],
              "actions": tpl["actions"]}
    checked = prepare_submission(_ledger((*TRIAGE_ITEMS, active)), sample)
    assert checked.result.ok and checked.corrections == ()


def test_other_anomalies_keep_the_inconclusive_follow_up_block():
    """只有换计划这一种落点走潜在根因;所问时段活跃会话激增这类别的落点,首诊之后的提交块照旧(诊断不变)。"""
    surge = _item("E4", "triage.window_active", "所问时段 12-12 11:57–12:07 里 12:02 这一分钟平均活跃会话 649.5，主要是 "
                  "trade-svc 631.0；之前同样长的一段每分钟中位数 42.8，是它的 15.2 倍", "window_active_surge", 649.5, 42.8,
                  ("trade-svc",), category="load")
    _, sample = _block(_ledger((TRIAGE_ITEMS[0], surge)))
    assert sample == {"status": "inconclusive"}


L0_SHIFT = SHIFT + "；新计划里 t_txn 的行数估算偏差：估算 1 行、实际 725000 行"
L0_ITEMS = (
    ONSET_ITEMS[0],
    _item("E23", window_sql.HISTORY_SOURCE, L0_SHIFT, "change",
          {"sql_id": SID, "objects": [SID, "t_txn", "t_chan_txn"]}, objects=(SID, "t_txn", "t_chan_txn"), category="inspect"),
)


def test_without_table_stats_the_misestimate_carries_the_root_and_the_analyze_action():
    """不给库名(按 postgres 登录)时取不到业务表的统计:用执行历史里新计划的估算偏差(实测)写标题、挂收集统计信息。"""
    tpl = potential.template(L0_ITEMS, {})
    (root,) = tpl["root_causes"]
    assert root["title"] == potential.PLAN_SHIFT_TITLE % SID + potential.MISEST_TITLE % ("t_txn", 1, 725000)
    assert root["title"].endswith("，疑似统计信息滞后")              # 没有表统计实测:只说疑似,不说成已滞后
    assert root["missing"] == potential.MISEST_MISSING % "t_txn" and root["evidence_ids"] == ["E23"]
    assert "统计、参数和数据分布不变时，下次执行仍可能选到同类计划" in root["missing"]
    once, fix = tpl["actions"]
    assert [(a["kind"], a["target"], a["priority"], a["role"]) for a in (once, fix)] == [
        ("收集统计信息", "t_txn", "P2", "止血"), ("收集统计信息", "t_txn", "P2", "根治")]
    assert once["why"] == fix["why"] == "新计划里 t_txn 的行数估算偏差：估算 1 行、实际 725000 行"   # 理由照抄实测,不带「疑似」
    ledger = _ledger(L0_ITEMS, INSPECT)
    out, sample = _block(ledger)
    checked = prepare_submission(ledger, sample)
    assert checked.result.ok and [(c.field, c.reason) for c in checked.corrections] == []


USER_ITEM = _item("E25", window_sql.USER_SOURCE, "语句 %s 的执行用户 rpt_user" % SID, "scope",
                  {"sql_id": SID, "user_name": "rpt_user", "objects": [SID, "rpt_user"]}, objects=(SID, "rpt_user"),
                  category="inspect")


def test_the_statement_user_is_cited_and_named_in_the_title():
    """日检(L0)里活跃会话按应用的历史不按时段取:拐点定位按语句号取到的执行用户是这条语句自己的归属,引上、写进标题。"""
    items = (*L0_ITEMS, USER_ITEM)
    tpl = potential.template(items, {})
    (root,) = tpl["root_causes"]
    assert root["evidence_ids"] == ["E23", "E25"]
    assert root["title"] == (potential.PLAN_SHIFT_TITLE % SID + potential.MISEST_TITLE % ("t_txn", 1, 725000)
                             + potential.USER_TITLE % "rpt_user")
    ledger = _ledger(items, INSPECT)
    out, sample = _block(ledger)
    assert "rpt_user" in sample["root_causes"][0]["title"]
    checked = prepare_submission(ledger, sample)
    assert checked.result.ok, checked.result.violations
    assert [(c.field, c.reason) for c in checked.corrections] == []


def test_the_user_of_another_statement_is_not_cited():
    other = dataclasses.replace(USER_ITEM, summary="语句 1111 的执行用户 rpt_user", objects=("1111", "rpt_user"),
                                value={"sql_id": "1111", "user_name": "rpt_user", "objects": ["1111", "rpt_user"]})
    (root,) = potential.template((*L0_ITEMS, other), {})["root_causes"]
    assert root["evidence_ids"] == ["E23"] and "rpt_user" not in root["title"]
