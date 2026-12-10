"""lockwait --from 时段回看(v1.6.1 r2):采到次数 × 间隔不是一次连续等待的三种形态,与轮换排队里的假根。

回放评测新题世界里看到的(RUN-replay「新题世界顺带发现的技能问题」第 7、37 条):
  · 等待者应用超时后重试、重新排到同一个阻塞者后面:同一对被采到上百次,「采到次数 × 10 秒」被说成一次等了
    十几分钟;轮换队列里相邻的对首尾相接成环,遇环就停的走法把还在等的会话当成根,列出十几个「挡住 299」的假根;
  · 两个会话交替持锁、彼此短暂等待:两个方向各被采到上百次,各算成一次「约 1000 多秒」的连续等待,标严重。
纯函数 + 假数据,不连库;会话号、时刻、语句都是编的。
"""
import pathlib
import sys

_ROOT = pathlib.Path(__file__).resolve().parents[1]
sys.path.insert(0, str(_ROOT))
sys.path.insert(0, str(_ROOT / "skills" / "gaussdb-lockwait" / "scripts"))

import histrender as hr  # noqa: E402
from common import histchain as hc  # noqa: E402
from common import histpattern as hp  # noqa: E402
from common.finding import Severity  # noqa: E402

BEGIN, END = "2026-01-05 10:00:00", "2026-01-05 10:40:00"
STEP = 10.0


def _status():
    return hc.Status(enabled=True, step_s=STEP, sample_interval="1", flush_rate="10", retention_days="2",
                     samples=4000, db_now="2026-01-05 10:41:00", table_first="2026-01-04 00:00:00",
                     table_last="2026-01-05 10:40:00", flush_mode="table", sample_num="100000")


def _pair(w, h, samples, first, last, event="transactionid", sql="11", q="UPDATE t SET v = v + 1 WHERE id = $1"):
    return hc.Pair(waiter=w, holder=h, event=event, mode="ShareLock", lock_object="", lock_decoded="",
                   sql_id=sql, query=q, samples=samples, first=first, last=last)


def _session(sid, state="active", xact="2026-01-05 10:00:00", event="transactionid", app="order-svc"):
    return hc.Session(sessionid=sid, state=state, last_event=event, sql_id="11", query="UPDATE t",
                      app=app, client="192.0.2.1", xact_start=xact, samples=1)


def _rep(pairs, sessions=(), truncated=False):
    pairs = tuple(pairs)
    return hc.HistReport(BEGIN, END, _status(), "", pairs, tuple(sessions), hc.build_chains(pairs, STEP),
                         truncated=truncated)


# ---------------------------------------------------------------- 轮流互等

CALL = "CALL s.p_batch('2026-01-01')"
MUTUAL = [_pair(801, 802, 106, "2026-01-05 10:05:00", "2026-01-05 10:39:50", sql="77", q=CALL),
          _pair(802, 801, 103, "2026-01-05 10:05:10", "2026-01-05 10:39:40", sql="77", q=CALL)]


def test_mutual_pairs_are_found_and_kept_out_of_chains_and_roots():
    rep = _rep(MUTUAL + [_pair(901, 900, 1, "2026-01-05 10:20:00", "2026-01-05 10:20:00")])
    assert rep.mutual == ((801, 802, 106, 103, "2026-01-05 10:05:00", "2026-01-05 10:39:50"),)
    assert all(801 not in c.path and 802 not in c.path for c in rep.chains)
    assert rep.roots == (900,)


def test_mutual_pairs_do_not_drive_the_longest_wait_and_get_their_own_finding():
    rep = _rep(MUTUAL + [_pair(901, 900, 1, "2026-01-05 10:20:00", "2026-01-05 10:20:00")])
    fs = hc.judge(rep, "Locks", 5.0, 60.0)
    longest = next(f for f in fs if f.metric == "最长锁等待（时段回看）")
    assert longest.value == "约 10s" and longest.severity is not Severity.CRITICAL
    mutual = next(f for f in fs if f.code == "LOCK_MUTUAL_WAIT")
    assert mutual.value == "会话 801 ⇄ 802"
    assert "不是一次连续等待" in mutual.evidence and "自动重试或重复触发" in mutual.evidence
    assert "调大锁等待超时" in mutual.evidence


def test_only_mutual_pairs_still_judge_and_render():
    rep = _rep(MUTUAL)
    fs = hc.judge(rep, "Locks", 5.0, 60.0)
    assert [f.code for f in fs] == ["LOCK_MUTUAL_WAIT"]
    md = hr.render_markdown(rep, fs, "c")
    assert "## 轮流互等" in md and "1060s（轮流互等，非连续）" in md
    assert "会话 801 与 802 轮流互等" in hr.summary(rep)


def test_one_direction_only_is_not_mutual():
    assert hp.mutual_keys([MUTUAL[0]]) == frozenset()


def test_both_directions_at_different_times_are_not_mutual():
    late = _pair(802, 801, 5, "2026-01-05 10:39:55", "2026-01-05 10:40:00")
    early = _pair(801, 802, 5, "2026-01-05 10:00:00", "2026-01-05 10:00:40")
    assert hp.mutual_keys([early, late]) == frozenset()


# ---------------------------------------------------------------- 反复重试与轮换排队

ROOT = 500
FIRST, LAST = "2026-01-05 10:21:00", "2026-01-05 10:39:30"


def _rotating_queue():
    """根 500 不再等任何人;第一个等待者 601 等它;后面的 602..605 排成一圈(轮换排队首尾相接),
    链头 701、702 挂在圈上。等待者最后一次事务都在末次采到前几十秒才开始(超时后重试)。"""
    pairs = [_pair(601, ROOT, 112, FIRST, LAST)]
    ring = [602, 603, 604, 605]
    for a, b in zip(ring, ring[1:] + ring[:1]):
        pairs.append(_pair(a, b, 111, FIRST, LAST, event="tuple"))
    pairs.append(_pair(602, 601, 111, FIRST, LAST, event="tuple"))
    pairs += [_pair(701, 603, 110, FIRST, LAST, event="tuple"), _pair(702, 604, 110, FIRST, LAST, event="tuple")]
    sessions = [_session(s, xact="2026-01-05 10:38:50") for s in (601, 602, 603, 604, 605, 701, 702)]
    return pairs, sessions


def test_ring_members_are_not_reported_as_roots():
    pairs, sessions = _rotating_queue()
    rep = _rep(pairs, sessions)
    assert rep.roots == (ROOT,)
    assert all(c.path[-1] == ROOT for c in rep.chains)
    assert rep.blocked()[ROOT] == 7


def test_retry_turns_samples_into_blocking_duration_not_one_request():
    pairs, sessions = _rotating_queue()
    rep = _rep(pairs, sessions)
    longest = next(f for f in hc.judge(rep, "Locks", 5.0, 60.0) if f.metric == "最长锁等待（时段回看）")
    assert longest.value.startswith("约 1120s（阻塞持续时长；等待方反复重试")
    assert "最近一次请求约等了 50s 以内" in longest.value          # 10:39:30 − 10:38:50 + 10
    assert "不是哪一次请求等了这么久" in longest.evidence
    md = hr.render_markdown(rep, [longest], "c")
    assert "持续 1120s（重试，单次≤50s）" in md
    assert "阻塞持续约 1120 秒（等待方反复重试，单次请求更短）" in hr.summary(rep)


def test_waiter_transaction_that_started_before_the_pair_is_not_a_retry():
    p = _pair(601, ROOT, 112, FIRST, LAST)
    assert hp.retry_start(p, _session(601, xact="2026-01-05 10:20:00")) == ""
    assert hp.retry_start(p, _session(601, xact="2026-01-05 10:38:50")) == "2026-01-05 10:38:50"
    assert hp.retry_start(p, None) == ""


def test_intermittent_pair_is_cumulative_not_continuous():
    p = _pair(601, ROOT, 20, "2026-01-05 10:00:00", "2026-01-05 10:30:00")
    rep = _rep([p])
    assert hp.intermittent(p, STEP)
    value, text, extra = hc.wait_value(rep, p)
    assert value == 200 and text.startswith("累计约 200s（断续出现") and "不是一次连续等待" in extra
    assert not hp.intermittent(_pair(601, ROOT, 180, "2026-01-05 10:00:00", "2026-01-05 10:30:00"), STEP)


def test_truncated_pairs_do_not_promote_a_still_waiting_session_to_root():
    """阻塞对取满上限时,走到头却最后一次采到时自己也在等锁的会话,不算根。"""
    pairs = [_pair(601, ROOT, 50, FIRST, LAST), _pair(602, 601, 50, FIRST, LAST, event="tuple"),
             _pair(702, 610, 50, FIRST, LAST, event="tuple")]
    sessions = [_session(610, state="active", event="tuple"), _session(ROOT, state="idle in transaction", event="")]
    rep = _rep(pairs, sessions, truncated=True)
    assert rep.roots == (ROOT,) and rep.waiting_roots == (610,)
    md = hr.render_roots(rep)
    assert "不是根" in md and "| 610 |" not in md


def test_long_paths_are_folded_in_the_middle():
    assert hr.path_text([1, 2, 3]) == "1 → 2 → 3"
    folded = hr.path_text(list(range(1, 61)))
    assert folded.startswith("1 → 2 → …（中间 56 个会话）…") and folded.endswith("59 → 60")


def test_fetch_limit_covers_rotating_queues():
    assert hc.FETCH_LIMIT >= 2000


def test_json_marks_the_pattern_of_each_pair():
    pairs, sessions = _rotating_queue()
    d = hr.to_dict(_rep(pairs + MUTUAL, sessions))
    assert d["mutual"][0]["a"] == 801
    kinds = {(p["waiter"], p["holder"]): p["pattern"] for p in d["pairs"]}
    assert kinds[(801, 802)] == "mutual" and kinds[(601, ROOT)] == "retry"
