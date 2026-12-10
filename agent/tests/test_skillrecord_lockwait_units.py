"""技能实测转台账条目 · lockwait(common/skillrecord/lockwait.py)。

钉住两种 --format json:
- 此刻(默认):summary 一条 + 发现逐条,时间口径是 checked_at;发现里点名的会话记成对象(「会话 N」),
  指标 / 数值里没点名时看依据;
- 时段回看(--from/--to):asp 段的根、阻塞对、阻塞链、没有落表样本的时段、样本数逐条记,
  阻塞对 / 链按各自采到的最后时刻;等待时长是技能写明的估算(采到次数 × 采样间隔),指标名里写明「估算」;
  客户端地址不进台账;asp 不可用时记「不可用」。死锁日志解析的输出不转(不是对库的实测)。
样例是通用假名字和文档地址。
"""
import pathlib
import sys

import pytest

_ROOT = pathlib.Path(__file__).resolve().parents[1]
sys.path.insert(0, str(_ROOT))

from common import skillrecord  # noqa: E402
from common.skillrecord import lockwait  # noqa: E402   这一版没登记进 record,直接测模块(连逐行明细)

SKILL = "gaussdb-lockwait"


def _f(code, metric, value, evidence):
    return {"dimension": "Locks", "code": code, "severity": 2, "metric": metric, "value": value,
            "threshold": ">0", "evidence": evidence, "sql_id": "", "skill": SKILL}


NOW = {
    "skill": SKILL, "summary": "此刻有 3 对阻塞关系，涉及 3 个等待会话（检查于 10:42:34）。", "checked_at": "2026-03-01 10:42:34",
    "findings": [
        _f("LOCK_WAIT_LONG", "等待方最长语句运行时间", "640.8s", "3 个会话被阻塞；最久的一条等在 s1.t1 上"),
        _f("LOCK_ROOT_IDLE_XACT", "空闲事务持锁", "会话 7001", "状态 idle in transaction，事务已持续 2435.5 秒"),
        _f("LOCK_QUEUE_BEHIND_DDL", "排在等锁 DDL 后面的会话数", "2", "s1.t1 上的 DDL(会话7002，应用 app-ops)自己在等锁"),
    ],
}

SPAN = {
    "skill": SKILL,
    "findings": [_f("LOCK_WAIT_LONG", "最长锁等待（时段回看）", "约 640s",
                    "最久的是会话 7101 等会话 7002（relation 锁，RowExclusiveLock），采到 64 次")],
    "summary": "03-01 10:27 – 03-01 10:42 活跃会话采样回看：1 条阻塞链、3 个会话被挡。",
    "asp": {
        "available": True, "begin": "2026-03-01 10:27:00", "end": "2026-03-01 10:42:36", "unavailable": "",
        "basis": "每 10 秒一个样本，等待时长 = 采到次数 × 10 秒，是估算", "step_s": 10.0, "samples": 13792,
        "sources": {"table": 13792}, "truncated": False,
        "gaps": [{"begin": "2026-03-01 10:42:32", "end": "2026-03-01 10:42:36", "kind": "recent"}],
        "chains": [{"path": [7101, 7002, 7001], "wait_s": 640.0, "first": "2026-03-01 10:32:02",
                    "last": "2026-03-01 10:42:32", "lock": "relation RowExclusiveLock", "lock_object": "",
                    "sql_id": "5001", "query": "UPDATE s1.t1 SET v = $1", "waiter_app": "app-a"}],
        "roots": [{"sessionid": 7001, "state": "未采到", "app": "app-b", "client": "192.0.2.10", "xact_start": "",
                   "sql_id": "", "query": "", "blocked": 3}],
        "pairs": [{"waiter": 7101, "holder": 7002, "event": "relation", "mode": "RowExclusiveLock", "lock_object": "",
                   "lock_decoded": "locktype:relation, relation:24587", "sql_id": "5001",
                   "query": "UPDATE s1.t1 SET v = $1", "samples": 64, "first": "2026-03-01 10:32:02",
                   "last": "2026-03-01 10:42:32", "wait_s": 640.0}],
    },
    "limits": "\n## 限制说明\n\n- 回看 10:42 – 10:42 这一段做不到\n",
}


def _by(items, metric, objects=None):
    out = [i for i in items if i["metric"] == metric and (objects is None or i["objects"] == objects)]
    assert out, (metric, objects)
    return out[0]


def _common_checks(items):
    assert items
    for i in items:
        assert i["objects"] and i["metric"] and i["scope"], i
        assert str(i["value"]) in i["summary"] and i["scope"] in i["summary"], i
    assert not any("192.0.2.10" in str(i) for i in items)


def test_now_summary_and_findings_name_sessions():
    items = lockwait.convert(NOW)
    _common_checks(items)
    head = _by(items, "概况")
    assert head["value"] == NOW["summary"] and head["ts"] == "2026-03-01 10:42:34" and head["scope"].startswith("此刻")
    assert _by(items, "等待方最长语句运行时间")["objects"] == ["实例"]
    assert _by(items, "空闲事务持锁")["objects"] == ["会话 7001"]
    ddl = _by(items, "排在等锁 DDL 后面的会话数")
    assert ddl["objects"] == ["会话 7002"] and ddl["value"] == "2" and "LOCK_QUEUE_BEHIND_DDL" in ddl["summary"]
    assert all(i["source"] == "gaussdb-lockwait" for i in items)


def test_span_roots_pairs_chains_gaps():
    items = lockwait.convert(SPAN)
    _common_checks(items)
    root = _by(items, "被挡会话数", ["会话 7001"])
    assert root["value"] == 3 and root["ts"] == "2026-03-01 10:42:36" and "app-b" in root["summary"]
    assert "回看时段 2026-03-01 10:27:00 – 2026-03-01 10:42:36" in root["scope"]
    pair = _by(items, "等待时长(估算,s)", ["会话 7101", "会话 7002"])
    assert pair["value"] == 640.0 and pair["ts"] == "2026-03-01 10:42:32"
    assert "RowExclusiveLock" in pair["summary"] and "5001" in pair["summary"]
    assert _by(items, "采到次数", ["会话 7101", "会话 7002"])["value"] == 64
    chain = _by(items, "链首等待时长(估算,s)", ["会话 7101", "会话 7002", "会话 7001"])
    assert chain["value"] == 640.0 and chain["ts"] == "2026-03-01 10:42:32" and "app-a" in chain["summary"]
    gap = _by(items, "没有落表样本")
    assert gap["value"] == "2026-03-01 10:42:32 – 2026-03-01 10:42:36" and gap["ts"] == "2026-03-01 10:42:36"
    assert _by(items, "样本数")["value"] == 13792 and _by(items, "采样间隔(s)")["value"] == 10.0
    assert _by(items, "限制说明")["value"] == "回看 10:42 – 10:42 这一段做不到"     # 去掉 Markdown 标题与列表符号
    # 被等的一方(阻塞对里的持锁方)排前面:record 拿第一个对象作潜在根因落点
    assert _by(items, "最长锁等待（时段回看）")["objects"] == ["会话 7002", "会话 7101"]


def test_span_unavailable_is_recorded():
    gone = dict(SPAN, findings=[], asp={"available": False, "begin": "2026-03-01 10:27:00", "end": "2026-03-01 10:42:36",
                                        "unavailable": "gs_asp 读不到", "chains": [], "roots": [], "pairs": [], "gaps": []})
    items = lockwait.convert(gone)
    assert _by(items, "不可用")["value"] == "gs_asp 读不到"
    assert not [i for i in items if i["metric"] in ("被挡会话数", "样本数")]


@pytest.mark.parametrize("bad", [{"skill": SKILL}, {"deadlocks": 1, "patterns": []}])
def test_lockwait_rejects_other_shapes(bad):
    with pytest.raises(skillrecord.RecordError):
        lockwait.convert(bad)
