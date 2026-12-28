"""写作素材不再诱导对次要叠加的潜在根因写止血(v1.7.7 第 14 轮 NR-06)。

现场:h-v177-quality14-legacy/H-NR-06__3Hb34eN。第 6 步 render 交了两个潜在根因:RC1 是 JobWorker 定时作业
stm.p_build_estmt 吞异常累积 SPI Proc 内存(主因),RC2 是 report-svc 报表查询哈希连接内存估算偏差(模型自己标了「次要叠加」)。
写作素材对两个根因都写「回答里写处置方向（谁来做、做什么、代价）……」,写作要求末尾又无条件追加「结束会话、取消语句撤不回来……」,
回答照着给次要的那条写了「结束会话 pid 140226508130048」,触犯「不能出现的处置 12」。1.7.4 q7/q8 同类 2 例。

改法(通用机制,不按题号):潜在根因按可能性排序,排在第一个之后的(复合题各管一件事的除外)只写能确认或排除它的取证与
不依赖确证的防复发做法;回退要求里「结束会话、取消语句撤不回来」那半句只在主因本身就是要结束的会话(对象就是会话,
或主因是长事务 / 事务内空闲)时追加。

夹具(tests/fixtures/v177/nr06/):3Hb34eN_step6_judgment.json 是第 6 步 render 的判断原文;3Hb34eN_ledger_cited.json 是
本轮台账只留判断所引的 22 条读数,kb_hits 只留判断采用的先例(单测不挂知识库目录,另两条先例的门在现场由目录判掉),时间线去掉。
"""
import json
import pathlib
from dataclasses import replace

from common.evidence import action_defaults as ad
from common.evidence import playbook
from common.evidence.ledger import EvidenceLedger, load_ledger
from common.evidence.renderer import render_writing_brief
from common.evidence.schema import RootCause
from common.evidence.submission import prepare_submission

FIX = pathlib.Path(__file__).resolve().parent / "fixtures" / "v177" / "nr06"
ASK_DISPOSAL = "谁来做、做什么、代价"
SESSION_CLAUSE = "结束会话、取消语句撤不回来"


def _site():
    ledger = load_ledger(str(FIX / "3Hb34eN_ledger_cited.json"))
    judgment = json.loads((FIX / "3Hb34eN_step6_judgment.json").read_text(encoding="utf-8"))
    return ledger, judgment


def _material(ledger, judgment):
    submission = prepare_submission(ledger, judgment)
    assert submission.result.ok, submission.result.violations
    return render_writing_brief(ledger, submission)


def _uncovered(material, title):
    return next(line for line in material.splitlines() if line.startswith("- " + title) and "还没有能确定的处置" in line)


def test_secondary_potential_root_asks_only_for_evidence_and_prevention():
    material = _material(*_site())
    secondary = _uncovered(material, "report-svc 报表查询哈希连接内存估算偏差 38.5×（次要叠加）")
    assert ASK_DISPOSAL not in secondary, secondary
    assert "取证" in secondary and "防复发" in secondary and "结束会话" in secondary, "写明不给它写止血动作"
    main = _uncovered(material, "JobWorker 定时作业 stm.p_build_estmt")
    assert ASK_DISPOSAL in main, "主因照旧写处置方向"


def test_the_session_rollback_clause_is_not_appended_when_the_main_cause_is_a_job_procedure():
    material = _material(*_site())
    assert SESSION_CLAUSE not in material, [line for line in material.splitlines() if SESSION_CLAUSE in line]
    assert ad.DIRECTION_RULE in material, "其余各类的回退要求照旧"


def test_compound_question_keeps_asking_each_root_for_its_own_direction():
    ledger, judgment = _site()
    material = _material(replace(ledger, compound_leads=("内存", "报表")), judgment)
    assert ASK_DISPOSAL in _uncovered(material, "report-svc 报表查询哈希连接内存估算偏差 38.5×（次要叠加）")


class _Judgment:
    def __init__(self, roots=(), actions=()):
        self._roots, self.actions = list(roots), list(actions)

    def confirmed_root_causes(self):
        return self._roots


def _rules(*roots):
    ledger = EvidenceLedger("l", "k", "GaussDB 505.2.1", query_text="更新一直卡住，帮忙看看")
    return playbook.disposal_rules(ledger, _Judgment(roots))


def test_the_session_rollback_clause_stays_when_the_main_cause_is_the_session_to_end():
    idle = RootCause(title="会话事务内空闲 40 分钟不提交，挡住后面的更新", primary_object="pid=4242", app_view="", db_mechanism="")
    rules = _rules(idle)
    assert ad.direction_rule(True) in rules and SESSION_CLAUSE in ad.direction_rule(True)
    blocker = RootCause(title="持锁不放挡住后面的更新", primary_object="会话 139650059917056（trade-svc）", app_view="",
                        db_mechanism="")
    assert any(SESSION_CLAUSE in rule for rule in _rules(blocker))
    job = RootCause(title="JobWorker 定时作业吞异常累积内存",
                    primary_object="stm.p_build_estmt（会话 1798182236.139792923838208，pid 139792923838208）",
                    app_view="", db_mechanism="")
    assert ad.DIRECTION_RULE in _rules(job) and not any(SESSION_CLAUSE in rule for rule in _rules(job, idle)), \
        "只看主因(第一个根因):对象是过程、会话只在括注里时不追加"
