"""写作素材 · 讲清机制的关键读数(common/evidence/key_readings.py、renderer.py,v1.7.3 rc5)。

根因只引确证用的读数;估算与实际行数的偏差、通用计划遇上倾斜列、计划条件里的自定义函数、作业 / 自治事务这类现象读数
没被引用时,素材里没有,正文就缺了说明机制的数字。现在与根因同一对象(机制类)或同一现象(现象类)的单列一节、不进禁提;
别的对象、别的现象照旧。名称、数字都是合成输入。
"""
import pathlib
import sys

_ROOT = pathlib.Path(__file__).resolve().parents[1]
sys.path.insert(0, str(_ROOT / "skills" / "gaussdb-sqltune" / "scripts"))

import genericskew  # noqa: E402
from common.evidence import key_readings  # noqa: E402
from common.evidence.ledger import EvidenceItem, EvidenceLedger  # noqa: E402
from common.evidence.schema import StructuredJudgment  # noqa: E402
from common.skillrecord.base import CUT_METRIC  # noqa: E402
from common.skillrecord.explain import MISESTIMATE_METRIC  # noqa: E402

AT = "2030-01-05 10:00:00"
SLOW = EvidenceItem("E1", "record:gaussdb-topsql", "故障时段 SQL 2918406613 平均耗时 5300 ms（基线 40 ms）",
                    category="topsql", metric="平均耗时(ms)", value=5300, objects=("2918406613",), ts=AT)
PLAN_FLIP = EvidenceItem("E2", "record:gaussdb-sqltune", "计划指纹由 Hash Join 变为 Nested Loop",
                         category="计划", metric="计划指纹", value="flip", objects=("2918406613", "bat.t_task_run"), ts=AT)
MISEST = EvidenceItem("E3", "record:gaussdb-sqltune", "那次执行的实际计划：t_task_def 估算 2147 行、实际 27512 行，低估 12.8 倍",
                      category="计划", metric=MISESTIMATE_METRIC, value=12.8, objects=("t_task_def", "2918406613"), ts=AT)
SKEW = EvidenceItem("E4", "record:gaussdb-sqltune", "t_task_def.batch_grp = $1：通用计划按 1/n_distinct 估约 2147 行；"
                    "高频值 'G0' 占 71.2%，约 27512 行", category="计划风险", metric=genericskew.KIND, value="x",
                    objects=("bat.t_task_def", "2918406613"), ts=AT)
OTHER_TABLE = EvidenceItem("E5", "record:gaussdb-sqltune", "估算 10 行、实际 90000 行", category="计划",
                           metric=MISESTIMATE_METRIC, value=9000.0, objects=("t_audit_log",), ts=AT)
JOB = EvidenceItem("E6", "record:gaussdb-memanalyze", "会话 stm_job@JobWorker 内存 74.10 GB", category="内存",
                   metric="会话内存(GB)", value=74.1, objects=("pid=4411",), ts=AT)
NOTE = EvidenceItem("E7", "record:gaussdb-sqltune", "估算 2147 行、实际 27512 行", category="计划",
                    metric=MISESTIMATE_METRIC, value=12.8, objects=("t_task_def",), confirmed=False, ts=AT)


def _judgment(primary="2918406613", ids=("E1", "E2"), title="SQL 2918406613 计划翻转", mechanism=""):
    return StructuredJudgment.from_dict({"status": "confirmed", "root_causes": [{
        "primary_object": primary, "title": title, "db_mechanism": mechanism, "evidence_ids": list(ids),
        "confirm_check": {"exists_ids": [ids[0]], "time_match_ids": [ids[0]], "magnitude_ids": [ids[0]],
                          "chain_closed_ids": list(ids)}}], "actions": []})


def _ledger(*items):
    return EvidenceLedger("20300105-100000-abcdefabcdef", "inst__db", "GaussDB 集中式", items=items,
                          query_text="批量跑批的 SQL 突然变慢", eval_window={"begin": "now", "end": "now", "mode": "now"})


def test_sqltune_metric_names_are_the_same():
    assert key_readings.GENERIC_SKEW_METRIC == genericskew.KIND
    assert key_readings.CONDITION_UDF_METRIC == "condition_udf"


def test_mechanism_readings_of_the_root_object_are_listed():
    ledger = _ledger(SLOW, PLAN_FLIP, MISEST, SKEW, OTHER_TABLE, NOTE)
    lines, ids = key_readings.key_lines(ledger, _judgment(), {"E1", "E2"})
    assert ids == {"E3", "E4"} and lines[1] == key_readings.HEAD
    assert "- [E3] " + MISEST.summary in lines and "- [E4] " + SKEW.summary in lines


def test_schema_prefix_does_not_matter_for_tables():
    ledger = _ledger(SLOW, MISEST)
    _, ids = key_readings.key_lines(ledger, _judgment(primary="bat.t_task_def", ids=("E1",)), {"E1"})
    assert ids == {"E3"}


def test_other_objects_cited_or_unconfirmed_readings_are_not_listed():
    ledger = _ledger(SLOW, PLAN_FLIP, MISEST, OTHER_TABLE, NOTE)
    assert key_readings.key_lines(ledger, _judgment(), {"E1", "E2", "E3"}) == ([], set())


def test_phenomenon_readings_follow_the_root_phenomenon():
    ledger = _ledger(SLOW, JOB)
    job_root = _judgment(primary="pid=1", ids=("E1",), title="定时作业调用的存储过程内存持续上涨")
    assert key_readings.key_lines(ledger, job_root, {"E1"})[1] == {"E6"}
    assert key_readings.key_lines(ledger, _judgment(ids=("E1",)), {"E1"}) == ([], set())


def test_at_most_key_shown():
    many = [EvidenceItem("E%d" % n, "record:gaussdb-sqltune", "估算 1 行、实际 %d 行" % (n * 1000), category="计划",
                         metric=MISESTIMATE_METRIC, value=float(n), objects=("2918406613",), ts=AT)
            for n in range(10, 17)]
    lines, ids = key_readings.key_lines(_ledger(SLOW, *many), _judgment(ids=("E1",)), {"E1"})
    assert len(ids) == key_readings.KEY_SHOWN and len(lines) == 2 + key_readings.KEY_SHOWN
    assert ids == {"E10", "E11", "E12", "E13"}


def test_renderer_lists_them_and_keeps_them_out_of_the_ban():
    from common.evidence import renderer
    from common.evidence.submission import prepare_submission
    ledger = _ledger(SLOW, PLAN_FLIP, MISEST, SKEW, OTHER_TABLE)
    raw = {"status": "confirmed", "root_causes": [{
        "primary_object": "2918406613", "title": "SQL 2918406613 计划翻转", "db_mechanism": "",
        "evidence_ids": ["E1", "E2"],
        "confirm_check": {"exists_ids": ["E1"], "time_match_ids": ["E1"], "magnitude_ids": ["E1"],
                          "chain_closed_ids": ["E1", "E2"]}}], "actions": []}
    checked = prepare_submission(ledger, raw)
    assert checked.result.ok, checked.result.violations
    head, _, excluded = renderer.render_writing_brief(ledger, checked).partition("### 正文禁提")
    assert key_readings.HEAD in head and "[E3]" in head and "[E4]" in head
    assert "t_audit_log" in excluded and "[E5]" not in head


# ---------------------------------------------------------------- 分布里的其余各类:同一次取数、同一指标、对象不同,
# 且这一维是技能明细截断说明指到的全量分布
IIT = "Idle-in-Transaction by Statement"
CUT = EvidenceItem("E0", "record:gaussdb-health", "此刻，Long & Idle Transactions 明细截断：事务中空闲会话：明细只列前 10 条"
                   "（共 92 个）；全量分布见「%s」" % IIT, category="Long & Idle Transactions", metric=CUT_METRIC,
                   value="x", objects=("实例",), ts=AT)
UPD = "UPDATE app_s.t_x SET status = $1, flag_y = $2 WHERE id = $3"
SEL = "SELECT id, status FROM app_s.t_x WHERE id = $1 FOR UPDATE"


def _iit(eid, stmt, metric, value, ts=AT, src="record:gaussdb-health"):
    return EvidenceItem(eid, src, "此刻，%s：%s 的 %s = %s" % (IIT, stmt, metric, value), category=IIT, metric=metric,
                        value=value, objects=(stmt,), ts=ts)


def test_other_classes_of_the_same_distribution_are_listed_as_contrast():
    rows = (_iit("E1", UPD, "会话数", 80), _iit("E2", UPD, "近10分钟新开", 19), _iit("E3", SEL, "会话数", 12),
            _iit("E4", SEL, "最长空闲(s)", 11333), _iit("E5", SEL, "会话数", 13, ts="2030-01-05 10:05:00"),
            EvidenceItem("E6", "record:gaussdb-health", "此刻，%s 概况：共 92 个" % IIT, category=IIT,
                         metric="概况", value="x", objects=("实例",), ts=AT))
    root = _judgment(primary=UPD, ids=("E1",), title="应用在 UPDATE 之后不提交")
    lines, ids = key_readings.key_lines(_ledger(CUT, *rows), root, {"E1"})
    assert ids == {"E3"} and "- [E3] " + rows[2].summary in lines      # 另一类的最长空闲、另一次取数、概况都不算
    _, ids2 = key_readings.key_lines(_ledger(CUT, *rows), _judgment(primary=UPD, ids=("E1", "E2")), {"E1", "E2"})
    assert ids2 == {"E3"}                                              # 近10分钟新开在另一类上没有这一行


def test_other_rows_of_a_dimension_that_is_not_a_pointed_distribution_are_not_listed():
    """没有截断说明指到这一维(白名单逐行取数、普通维度):同一指标的其他对象是无关对象,照旧不列。"""
    rows = (_iit("E1", UPD, "会话数", 80), _iit("E3", SEL, "会话数", 12))
    root = _judgment(primary=UPD, ids=("E1",), title="应用在 UPDATE 之后不提交")
    assert key_readings.key_lines(_ledger(*rows), root, {"E1"}) == ([], set())
    assert key_readings.distributions(_ledger(CUT, *rows)) == {IIT}


def test_contrast_class_is_kept_out_of_the_ban():
    """素材组装(证据门之后那一步):对照的那一类列进关键读数,它的语句不进禁提。"""
    from common.evidence import renderer
    rows = (_iit("E1", UPD, "会话数", 80), _iit("E2", SEL, "会话数", 12))
    root = _judgment(primary=UPD, ids=("E1",), title="应用在 UPDATE 之后不提交")
    lines, excluded, _ = renderer._render_confirmed_brief(_ledger(CUT, *rows), root)
    assert key_readings.HEAD in lines and "- [E2] " + rows[1].summary in lines
    assert not [e for e in excluded if "FOR UPDATE" in e]
    lines0, excluded0, _ = renderer._render_confirmed_brief(_ledger(CUT, rows[0], _iit("E2", SEL, "会话数", 12, ts="x")),
                                                            root)
    assert key_readings.HEAD not in lines0 and [e for e in excluded0 if "FOR UPDATE" in e]   # 不是同一次取数:照旧禁提
