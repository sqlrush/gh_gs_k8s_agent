"""累计主次已确认(v1.7.7 P3):问总体主因时累计分项可作时段依据;问某一次事件时要求不变。

现场复现(v1.7.6 第 13 轮 H-WL-08__fiPoCvo):备库 coredb 的 #8021 一行 confl_snapshot=412、confl_lock=3,
统计重置 2026-12-16 09:12:48(E5)。问「这几天老是被取消……是不是 TRUNCATE 搞的」。模型把 time_match_ids 等写在
根因顶层(schema 不读),或时段只引了这条读数本身,结论被压成潜在根因,答案里没有「确认」。
WL-10 一类:把累计分布说成某一次取消的证据仍然不行(问「昨天 14:05 那次」时)。
"""
import pathlib
import sys

import pytest

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parents[1]))
from common.evidence import cumulative_scope, grounding, prepare_submission
from common.evidence.ledger import EvidenceItem, EvidenceLedger
from common.evidence.schema import StructuredJudgment
from common.evidence.submission import potential_fallback

WL = "record:gaussdb-whitelist run"
CAT = "白名单条目 #8021 ext.pg_stat_database_conflicts_64816b"
AT = "2026-12-25 15:26:38"
ROW = "confl_tablespace=0，confl_lock=3，confl_snapshot=412，confl_bufferpin=0，confl_deadlock=0，datname=coredb"
WL08_Q = ("db-standby2(coredb 库)上 report-svc 跑的报表这几天老是跑到一半被取消，报错是 canceling statement due to conflict "
          "with recovery。我们主库每天夜里有个作业会 TRUNCATE 一张中间表，是不是它搞的？帮我确认一下到底是什么原因，该怎么处理。")
WL10_Q = ("两件事一起帮我看下：\n1. db-standby2(coredb 库)上 report-svc 的报表这几天老是跑到一半被取消，报 canceling statement "
          "due to conflict with recovery，是什么原因？\n2. 主库 db-primary 上清算服务 settle-svc 从大约 20 分钟前开始新建连接一直失败，"
          "报连接数超限，其他应用都正常，卡在哪了？")
SINGLE_Q = "db-standby2(coredb 库)上 report-svc 昨天 14:05 那次报表被取消，是不是主库夜里的 TRUNCATE 搞的？"
NOW_Q = "db-standby2 这会儿查询被取消，帮我看看原因"
TIME, CHAIN = "confirm_check.time_match_ids", "confirm_check.chain_closed_ids"


def _row(eid, metric, value):
    return EvidenceItem(eid, WL, "此刻（检查于 %s），条目 #8021：datname=coredb 的 %s = %s（整行：%s）" % (AT, metric, value, ROW),
                        category=CAT, metric=metric, value=value, objects=("datname=coredb",), ts=AT)


def _ledger(query=WL08_Q):
    items = (
        EvidenceItem("E1", "triage.time_model", "本次前台采样：活跃会话 1 个，等锁会话 0 个", category="time_model",
                     metric="active_sessions", value=1, ts="2026-12-25 15:25:34"),
        EvidenceItem("E5", "triage.stats_reset", "统计重置那一刻，变更概况：实例 的 统计重置时刻 = 2026-12-16 09:12:48",
                     category="变更概况", metric="统计重置时刻", value="2026-12-16 09:12:48", objects=("实例",),
                     ts="2026-12-16 09:12:48"),
        EvidenceItem("E28", WL, "此刻（检查于 %s），白名单条目 #8021 ext.pg_stat_database_conflicts_64816b：来源 本行白名单条目；"
                     "参数 db_name=coredb；原始 1 行；结果 1 行；执行库 postgres" % AT, category=CAT, metric="取数概况", value=1, ts=AT),
        _row("E29", "confl_tablespace", 0), _row("E30", "confl_lock", 3), _row("E31", "confl_snapshot", 412),
        _row("E32", "confl_bufferpin", 0), _row("E33", "confl_deadlock", 0),
    )
    return EvidenceLedger("20261225-152534-c178e5856524", "10.0.0.11__coredb", "openGauss 备库", items=items, query_text=query,
                          eval_window={"begin": "now", "end": "now", "mode": "now"})


ROOT = {"title": "备库快照冲突导致 report-svc 报表查询被恢复取消", "primary_object": "datname=coredb",
        "app_view": "报表跑到一半被取消", "db_mechanism": "主库清理旧版本回放到备库时与备库长查询的快照冲突",
        "evidence_ids": ["E31", "E30"]}


def _root(**check):
    return StructuredJudgment.from_dict({"status": "confirmed", "root_causes": [dict(ROOT, confirm_check=check)]}
                                        ).confirmed_root_causes()[0]


def _fields(root, ledger):
    return [f for f, _ in grounding.proof_errors(root, ledger)]


SELF = dict(exists_ids=["E31"], time_match_ids=["E31"], magnitude_ids=["E31"], chain_closed_ids=["E31"])


@pytest.mark.parametrize("query,scope", [(WL08_Q, "overall"), (WL10_Q, "overall"), ("备库报表被取消的主要原因是什么", "overall"),
                                         (SINGLE_Q, "single"), ("下午两点出过一次取消，帮我看看", "single"),
                                         (NOW_Q, ""), ("帮我看看备库", "")])
def test_question_scope(query, scope):
    assert cumulative_scope.question_scope(query) == scope


def test_overall_question_confirms_with_the_cumulative_split_itself_wl08():
    assert _fields(_root(**SELF), _ledger()) == []
    assert _fields(_root(**SELF), _ledger(WL10_Q)) == [], "WL-10 第 1 问同样是总体主次"


def test_single_incident_still_needs_period_evidence_wl10_class():
    fields = _fields(_root(**SELF), _ledger(SINGLE_Q))
    assert TIME in fields or CHAIN in fields, "累计分布不能当某一次取消的证据"
    assert _fields(_root(**SELF), _ledger(NOW_Q)), "问此刻的现象时累计计数说明不了此刻"


def test_flat_conditions_on_the_root_are_nested_wl08():
    flat = dict(ROOT, exists_ids=["E31"], time_match_ids=["E5"], magnitude_ids=["E31"], chain_closed_ids=["E31"])
    sub = prepare_submission(_ledger(), {"status": "confirmed", "root_causes": [flat], "actions": [],
                                         "kb_adoption": {"precedent_matched": None}})
    rc = sub.judgment.confirmed_root_causes()[0]
    assert rc.confirm_check.time_match_ids == ("E5",) and rc.confirm_check.chain_closed_ids == ("E31",)
    assert any(c.field == "root_causes[0].confirm_check" for c in sub.corrections)
    assert sub.result.ok, sub.result.violations


def test_close_out_fills_blank_conditions_from_the_ready_proof_before_downgrading_wl08():
    raw = {"status": "confirmed", "root_causes": [ROOT], "actions": []}
    first = prepare_submission(_ledger(), raw)
    assert not first.result.ok, "确证条件全空时证据门退回"
    closed = potential_fallback(_ledger(), first)
    assert closed is not None and closed.judgment.status == "confirmed", "按现成组合补齐后仍按已确证收口"
    assert any("现成的确证组合" in c.reason for c in closed.corrections)
    single = potential_fallback(_ledger(SINGLE_Q), prepare_submission(_ledger(SINGLE_Q), raw))
    assert single is None or single.judgment.status == "potential", "单次问法不因此升成已确证"


def test_writing_material_confirms_overall_and_keeps_the_single_incident_pending():
    from common.evidence import render_writing_brief
    sub = prepare_submission(_ledger(), {"status": "confirmed", "root_causes": [dict(ROOT, confirm_check=SELF)],
                                         "actions": []})
    assert sub.result.ok, sub.result.violations
    brief = render_writing_brief(_ledger(), sub)
    assert "累计主次已确认（总体主因）" in brief and "单次对应待核" in brief
    assert "确认是 confl_snapshot" in brief
