"""证据门 · 日检健康发现不被误退回(v1.7.0)。

钉住:
- 混淆对「复制延迟的网络与回放」只在真正说复制延迟时才要求表态(发送 / 网络传输 / 写盘 / 回放落后、复制延迟、
  主备延迟、备库落后……);「阻塞回收的事务/复制槽数」「复制槽 cdc_slot」这类不触发 —— 原来「复制」二字就触发,
  回收阻塞那条发现(点名了挡住回收的会话与应用)所有写法都被退回、被预填提交块悄悄去掉;
- 只做复查的处置点名了所引发现的指标 / 对象就照写采用:「复查LWLOCK_EVENT 耗时占 DB_TIME」原来因指标名里的
  「耗时」被写作投影当成未证实说法删成空串,轻量锁等待那条发现所有写法都被退回;
- 复查里点到别的表(所引实测里没有的对象)不按这条采用。
样例是通用假名字。
"""
import pathlib
import sys

_ROOT = pathlib.Path(__file__).resolve().parents[1]
sys.path.insert(0, str(_ROOT))

from common.evidence import inspect_gate  # noqa: E402
from common.evidence.ledger import EvidenceItem, EvidenceLedger  # noqa: E402
from common.evidence.schema import StructuredJudgment  # noqa: E402
from common.evidence.submission import prepare_submission  # noqa: E402

AT = "此刻（检查于 2030-01-02 08:00:00）"
XMIN = ("此刻（检查时刻未给出），Dead Tuples：会话 7654321 的 阻塞回收的事务/复制槽数 = 1（发现 VACUUM_XMIN_BLOCKED，"
        "阈值 0（存在即命中）；存在更老的事务/复制槽挡着回收：会话 7654321（应用 demo-svc，用户 demo_user）的事务：已持续 11590 秒。）")
LWLOCK = ("%s，DB Time：实例 的 LWLOCK_EVENT 耗时占 DB_TIME = 12.2%%（发现 WAIT_LWLOCK_HEAVY，阈值 >=10.0%%；"
          "snapshot.snap_global_wait_events wait_class=LWLOCK_EVENT 耗时之和/DB_TIME）" % AT)
STATS = "%s，Dead Tuples：public.t_demo 的 死元组占比 = 31%%（发现 VACUUM_DEAD_TUPLES，阈值 >=20%%）" % AT


def _item(eid, source, category, metric, value, objects, summary):
    return EvidenceItem.from_dict({"id": eid, "source": source, "kind": "measured", "category": category, "metric": metric,
                                   "value": value, "objects": list(objects), "summary": summary, "confirmed": True,
                                   "ts": "2030-01-02 08:00:00"})


def _ledger():
    items = (_item("E1", "record:gaussdb-vacuum", "Dead Tuples", "阻塞回收的事务/复制槽数", "1", ["会话 7654321"], XMIN),
             _item("E2", "record:gaussdb-health（gaussdb-waitevent）", "DB Time", "LWLOCK_EVENT 耗时占 DB_TIME", "12.2%",
                   ["实例"], LWLOCK),
             _item("E3", "record:gaussdb-health", "Dead Tuples", "死元组占比", "31%", ["public.t_demo"], STATS))
    return EvidenceLedger(ledger_id="L-h", instance_key="k", env_summary="示例实例｜主库", items=items, query_text="例行日检",
                          inspect={"session_id": "s", "window": {"begin": "2030-01-02 07:00:00", "end": "2030-01-02 08:10:00"}})


def _issue(title, action, eid, **extra):
    return {"status": "issues_found", **extra, "health_issues": [
        {"severity": "P2", "title": title, "impact": "示例", "action": action, "evidence_ids": [eid]}]}


def _pairs(title):
    data = _issue(title, "复查", "E1")
    return [m for _, _, m in inspect_gate.confusion_errors(StructuredJudgment.from_dict(data)) if "复制延迟" in m]


def test_replication_pair_is_only_for_real_replication_lag():
    for title in ("阻塞回收的事务/复制槽数：1", "复制槽 cdc_slot：未活跃，落后 300.0G", "写入延迟升高", "同步提交无可用同步备"):
        assert _pairs(title) == [], title
    for title in ("备库 dn_6002 回放落后 300 秒", "复制延迟 12 秒", "主备延迟升高", "日志发送落后 2.0G",
                  "replay_lag 30s", "备库追不上主库"):
        assert _pairs(title), title


def test_vacuum_blocker_finding_naming_the_session_and_app_passes():
    result = prepare_submission(_ledger(), _issue("阻塞回收的事务/复制槽数：1", "复查会话 7654321 的阻塞回收的事务/复制槽数", "E1"))
    assert result.result.ok, result.result.violations
    assert [h.action for h in result.judgment.health_issues] == ["复查会话 7654321 的阻塞回收的事务/复制槽数"]


def test_review_of_a_metric_whose_name_says_elapsed_time_is_kept():
    action = "复查LWLOCK_EVENT 耗时占 DB_TIME"
    note = "锁与 CPU：E2 是轻量级锁（LWLock）等待在数据库总耗时里的占比，说的是等待构成，不是表锁 / 行锁阻塞，也不是 CPU 不够"
    result = prepare_submission(_ledger(), _issue("LWLOCK_EVENT 耗时占 DB_TIME：12.2%", action, "E2",
                                                  data_interpretation=note))    # 预填提交块给轻量级锁发现带的表态
    assert result.result.ok, result.result.violations
    assert [h.action for h in result.judgment.health_issues] == [action]


def test_review_naming_another_table_is_not_adopted_by_this_rule():
    result = prepare_submission(_ledger(), _issue("死元组占比：31%", "复查 public.t_other 的死元组占比", "E3"))
    assert not (result.result.ok and [h.action for h in result.judgment.health_issues] == ["复查 public.t_other 的死元组占比"])
