"""DDL 引起的锁等待(2026-11-05):等锁的 DDL 后面排着的业务会话要补回来,DDL 持锁 / 等锁各出一条发现。

场景:会话 100 的长事务读着 fl.acct(AccessShareLock,已授予);会话 200 执行 ALTER TABLE 要 AccessExclusiveLock,
在等 100;会话 301、302 的业务查询要 AccessShareLock —— 与 100 不冲突,但排在 200 后面。lockwait.pairs 只把等待者
与已授予的持锁者配对,301、302 与 100 的组合会被当成旁观者滤掉。
"""
import json
import pathlib
import sys

_ROOT = pathlib.Path(__file__).resolve().parents[1]
sys.path.insert(0, str(_ROOT))
sys.path.insert(0, str(_ROOT / "skills" / "gaussdb-lockwait" / "scripts"))

import lockwait  # noqa: E402
from common import guc_policy  # noqa: E402

TAG = "16384:24576:0:0:0:0"


def _row(w, wmode, wait, wq, h=100, hmode="AccessShareLock", app="pay-svc"):
    return {"waiter_pid": str(w), "waiter_sessionid": str(w), "waiter_mode": wmode, "holder_pid": str(h),
            "holder_sessionid": str(h), "holder_mode": hmode, "locktype": "relation", "lock_object": "fl.acct",
            "locktag": TAG, "waiter_wait_s": str(wait), "waiter_user": "app", "waiter_app": app,
            "waiter_query": wq, "holder_state": "idle in transaction", "holder_user": "rpt",
            "holder_app": "report", "holder_xact_age_s": "900", "holder_query": "SELECT count(*) FROM fl.acct"}


RAW = [
    _row(200, "AccessExclusiveLock", 120, "ALTER TABLE fl.acct ADD COLUMN memo text", app="dba-tool"),
    _row(301, "AccessShareLock", 90, "SELECT bal FROM fl.acct WHERE id = 1"),
    _row(302, "AccessShareLock", 30, "SELECT bal FROM fl.acct WHERE id = 2"),
]


def test_business_sessions_queued_behind_a_waiting_ddl_are_kept():
    kept = lockwait._filter_conflicting(RAW)
    assert [p["waiter_sessionid"] for p in kept] == ["200"]          # 301/302 与持锁者 100 不冲突
    queued = lockwait._queued_behind(RAW, kept)
    assert sorted(p["waiter_sessionid"] for p in queued) == ["301", "302"]
    assert all(p["holder_sessionid"] == "200" and p["queued_behind"] for p in queued)


def test_ddl_queue_finding_names_the_ddl_and_the_queue_and_says_cancel_first():
    """保留原 DDL 队列输入与节点名。取消保留为有针对性授权的后备，负责人先核对。"""
    pairs = lockwait._filter_conflicting(RAW)
    pairs = pairs + lockwait._queued_behind(RAW, pairs)
    fs = {f.code: f for f in lockwait._ddl_findings(pairs)}
    q = fs["LOCK_QUEUE_BEHIND_DDL"]
    assert q.value == "2" and "会话 200" in q.evidence and "pay-svc" in q.evidence and "等待方语句已运行 120 秒" in q.evidence and "已等 120 秒" not in q.evidence
    assert "取消这条 DDL" in q.evidence and "低峰" in q.evidence
    assert q.evidence.index("负责人") < q.evidence.index("取消这条 DDL")
    assert all(x in q.evidence for x in ("应用侧无法处理", "同一阻塞仍在持续", "评估回滚影响", "针对该会话的明确授权"))
    assert not guc_policy.violations(q.evidence)                    # lockwait_timeout 按会话级写


def test_running_ddl_that_holds_the_lock_is_reported():
    raw = [_row(301, "AccessShareLock", 40, "SELECT 1 FROM fl.acct", h=200, hmode="AccessExclusiveLock")]
    raw[0].update(holder_query="TRUNCATE fl.acct", holder_state="active")
    pairs = lockwait._filter_conflicting(raw)
    fs = {f.code: f for f in lockwait._ddl_findings(pairs)}
    assert "LOCK_DDL_HOLDER" in fs and "会话 200" in fs["LOCK_DDL_HOLDER"].evidence
    detail = fs["LOCK_DDL_HOLDER"].evidence
    assert all(x in detail for x in ("应用侧无法处理", "同一阻塞仍在持续", "评估回滚影响", "针对该会话的明确授权"))
    for state in ("idle in transaction", ""):
        raw[0]["holder_state"] = state
        assert not lockwait._ddl_findings(lockwait._filter_conflicting(raw))
        assert lockwait._filter_conflicting(raw)[0]["holder_mode"] == "AccessExclusiveLock"


def test_no_queue_when_nothing_conflicts_ahead():
    raw = [_row(301, "AccessShareLock", 90, "SELECT 1"), _row(302, "AccessShareLock", 30, "SELECT 2")]
    assert lockwait._queued_behind(raw, lockwait._filter_conflicting(raw)) == []


def test_is_ddl():
    for q in ("ALTER TABLE t ADD c int", " truncate t", "CREATE UNIQUE INDEX i ON t(c)", "VACUUM FULL t", "LOCK TABLE t"):
        assert lockwait.is_ddl(q), q
    for q in ("SELECT 1", "UPDATE t SET c=1", "VACUUM t", ""):
        assert not lockwait.is_ddl(q), q


def test_markdown_has_a_ddl_section_before_recovery():
    class _R:
        def run(self, script, values=None):
            if script == lockwait.PAIRS_SCRIPT:
                return RAW
            if script == lockwait.CHAIN_SCRIPT:
                return [{"sessionid": "200", "block_sessionid": "100"}, {"sessionid": "301", "block_sessionid": "200"},
                        {"sessionid": "302", "block_sessionid": "200"}]
            return []
    md = lockwait.render_markdown(lockwait.collect(_R(), 20))
    assert "## DDL 引起的锁等待" in md and md.index("## DDL 引起的锁等待") < md.index("## 快速恢复操作")
    assert "本身也在等锁" in md


def test_ddl_guidance_reaches_cli_markdown_and_json_with_the_same_conditions(monkeypatch, capsys):
    class Runner:
        def run(self, script, values=None):
            if script == lockwait.PAIRS_SCRIPT:
                return RAW
            return [{"sessionid": "200", "block_sessionid": "100"},
                    {"sessionid": "301", "block_sessionid": "200"}, {"sessionid": "302", "block_sessionid": "200"}]

    monkeypatch.setattr(lockwait.access, "for_conn", lambda *args, **kwargs: Runner())
    assert lockwait.main(["-c", "x", "--format", "json"]) == 0
    payload = json.loads(capsys.readouterr().out)
    note = next(f["evidence"] for f in payload["findings"] if f["code"] == "LOCK_QUEUE_BEHIND_DDL")
    assert "针对该会话的明确授权" in note and "先由 DBA" not in note
    assert lockwait.main(["-c", "x"]) == 0
    assert note in capsys.readouterr().out


class _LimitRunner:
    """像 lockwait.pairs 那样在 SQL 里按 limit 截断(按等待时长倒序)。原先的单测 runner 不理 limit,测不出截断后才计数。"""

    def __init__(self, raw, edges):
        self.raw, self.edges, self.limits = raw, edges, []

    def run(self, script, values=None):
        if script == lockwait.PAIRS_SCRIPT:
            self.limits.append(int(values["limit"]))
            return self.raw[:int(values["limit"])]
        return self.edges if script == lockwait.CHAIN_SCRIPT else []


def _big_queue(n=160):
    """LCK-3 的形状:200 的 ALTER 等着 100,后面排着 n 个业务会话(与 100 不冲突)。"""
    raw = [_row(200, "AccessExclusiveLock", 600, "ALTER TABLE fl.acct ADD COLUMN memo text", app="dba-tool")]
    raw += [_row(1000 + i, "AccessShareLock", 500 - i, "SELECT bal FROM fl.acct WHERE id = %d" % i) for i in range(n)]
    edges = [{"sessionid": "200", "block_sessionid": "100"}]
    edges += [{"sessionid": str(1000 + i), "block_sessionid": "200"} for i in range(n)]
    return raw, edges


def test_ddl_queue_is_counted_before_the_detail_is_cut_to_limit():
    """v1.6.1 #1:LCK-3 报「排在等锁 DDL 后面的会话数 19」,实际 160 —— 原先按 --limit 20 取数后再数。"""
    raw, edges = _big_queue(160)
    runner = _LimitRunner(raw, edges)
    rep = lockwait.collect(runner, 20)
    assert runner.limits == [lockwait.FETCH_CAP]                      # 计数按全量取,不再按 --limit
    q = next(f for f in rep.findings if f.code == "LOCK_QUEUE_BEHIND_DDL")
    assert q.value == "160" and "后面排着 160 个业务会话" in q.evidence
    assert len(rep.pairs) == 20 and len(rep.counted) == 161 and not rep.capped
    assert "161 对阻塞关系，涉及 161 个等待会话" in lockwait.summary(rep)
    md = lockwait.render_markdown(rep)
    assert "共 1 条阻塞链、161 对阻塞关系，涉及 161 个等待会话" in md
    assert "阻塞明细只列前 20 对（共 161 对，--limit 调整）" in md
    assert md.count("| 1159 |") == 0                                   # 第 160 个排队会话不在明细里


def test_no_truncation_note_when_everything_fits_and_cap_is_reported():
    raw, edges = _big_queue(3)
    md = lockwait.render_markdown(lockwait.collect(_LimitRunner(raw, edges), 20))
    assert "阻塞明细只列前" not in md and "取到了上限" not in md
    raw, edges = _big_queue(5)
    rep = lockwait.collect(_LimitRunner(raw, edges), 2)
    assert rep.capped is False and len(rep.pairs) == 2
    capped = lockwait.collect(_LimitRunner(raw * (lockwait.FETCH_CAP // len(raw) + 1), edges), 20)
    assert capped.capped and "取到了上限 %d 行" % lockwait.FETCH_CAP in lockwait.render_markdown(capped)
