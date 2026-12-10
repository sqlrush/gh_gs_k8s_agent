"""时段锁回看(common/histchain.gaps):时段边缘离首 / 末个落表样本不到一个样本间隔,不算缺口。

终点取「此刻」时,gs_asp 最新的样本常是几秒前的;这几秒里本来就还不到下一个样本(落表样本每
asp_sample_interval × asp_flush_rate 秒一个),原先也报成「这一段没有落表样本、回看不了」并附限制说明,
要求模型原样转告用户 —— 是误报。钉住:
- 时段跨过最新样本、尾巴短于一个间隔:不算缺口,不附限制说明,技能输出与 record 都不再出现那句话;
- 尾巴够一个间隔、整段都在最新样本之后、间隔不知道:照旧算缺口;
- 起点那头(最早样本之前)同理;
- 首诊(common/triage/assessment)经 recent_gap 判「为什么回看不了」时口径一致。
"""
import pathlib
import sys
from types import SimpleNamespace

_ROOT = pathlib.Path(__file__).resolve().parents[1]
_SCRIPTS = _ROOT / "skills" / "gaussdb-lockwait" / "scripts"
sys.path.insert(0, str(_ROOT))
sys.path.insert(0, str(_SCRIPTS))

import histrender as hr  # noqa: E402
from common import histchain as hc  # noqa: E402
from common.triage import assessment  # noqa: E402

BEGIN, END = "2026-03-02 09:00:00", "2026-03-02 09:20:00"
QUERY = "订单库刚才卡了一阵，查当时谁挡了谁"


def _status(*, first="2026-03-01 00:00:00", last="2026-03-02 09:19:55", samples=120, interval="1", flush="10"):
    """落表样本每 interval × flush 秒一个(默认 10 秒)。"""
    rows = {"asp_flush_rate": flush, "asp_retention_days": "2", "asp_sample_interval": interval,
            "enable_asp": "on", "asp_flush_mode": "table", "asp_sample_num": "100000",
            "samples_in_window": str(samples), "table_first": first, "table_last": last,
            "now": "2026-03-02 09:20:00"}
    return [{"item": k, "value": v} for k, v in rows.items()]


PAIR = {"waiter_sessionid": "71", "holder_sessionid": "70", "wait_event": "transactionid",
        "waiter_mode": "ShareLock", "locktag": "", "lock_decoded": "", "lock_object": "", "waiter_sql_id": "11",
        "waiter_query": "UPDATE t SET v = ? WHERE id = ?", "samples": "40",
        "first_seen": "2026-03-02 09:10:00", "last_seen": "2026-03-02 09:19:50"}
SESSION = {"sessionid": "70", "state": "idle in transaction", "last_event": "wait cmd", "sql_id": "",
           "query": "", "application_name": "app", "client_addr": "", "xact_start": "2026-03-02 09:09:00",
           "samples": "40"}


class _Runner:
    def __init__(self, status, pairs=(PAIR,), sessions=(SESSION,)):
        self.data = {hc.STATUS_SCRIPT: status, hc.PAIRS_SCRIPT: list(pairs), hc.SESSIONS_SCRIPT: list(sessions)}

    def run(self, script, values=None):
        return self.data[script]


def _rep(begin=BEGIN, end=END, **kw):
    pairs = () if kw.get("samples") == 0 else (PAIR,)
    return hc.collect(_Runner(_status(**kw), pairs=pairs), begin, end)


# ---------------------------------------------------------------- 末尾

def test_tail_shorter_than_one_sample_step_is_not_a_gap():
    rep = _rep(last="2026-03-02 09:19:55")                      # 终点前 5 秒,间隔 10 秒
    assert rep.status.step_s == 10.0 and rep.unavailable == ""
    assert rep.gaps == () and hc.recent_gap(rep) is None
    assert hc.limit_items(rep) == (), "不附「最近还没落表」的限制说明"
    data = hr.to_dict(rep)
    assert data["gaps"] == [] and data["available"] is not False
    assert "没有落表样本" not in hr.basis_note(rep) and "没有落表样本" not in hr.summary(rep)


def test_tail_of_one_full_step_or_more_is_still_named():
    for last in ("2026-03-02 09:19:50", "2026-03-02 09:15:00"):
        rep = _rep(last=last)
        assert rep.gaps == (hc.Gap(last, END, "recent"),), last
        assert hc.limit_items(rep), "够一个间隔的尾巴照旧附限制说明"


def test_unknown_step_keeps_every_tail_as_a_gap():
    rep = _rep(last="2026-03-02 09:19:55", interval="")
    assert rep.status.step_s is None
    assert rep.gaps == (hc.Gap("2026-03-02 09:19:55", END, "recent"),), "间隔不知道时不自己定余量"


def test_window_entirely_after_the_newest_sample_is_still_a_gap():
    begin, end = "2026-03-02 09:19:57", "2026-03-02 09:19:59"
    rep = _rep(begin=begin, end=end, last="2026-03-02 09:19:55", samples=0)
    assert rep.gaps == (hc.Gap(begin, end, "recent"),)
    assert "gs_asp 最新的样本到 2026-03-02 09:19:55" in rep.unavailable
    assert hc.limit_items(rep), "整段都没落表:说明与限制说明照旧"


# ---------------------------------------------------------------- 起点

def test_head_shorter_than_one_step_before_the_first_sample_is_not_a_gap():
    rep = _rep(first="2026-03-02 09:00:04")
    assert rep.gaps == ()


def test_head_of_one_full_step_before_the_first_sample_is_named():
    rep = _rep(first="2026-03-02 09:00:10")
    assert rep.gaps == (hc.Gap(BEGIN, "2026-03-02 09:00:10", "early"),)


# ---------------------------------------------------------------- 首诊(assessment)

def _request(begin=BEGIN, end=END):
    return SimpleNamespace(query_text=QUERY, begin_time=begin, end_time=end)


def test_triage_gets_no_gap_reason_when_only_a_short_tail_is_uncovered():
    rep = _rep(last="2026-03-02 09:19:55")
    assert assessment._lock_gap_from_report(rep) == ""
    assert assessment.lock_history_gap({"historical_locks": rep}, _request()) == ""


def test_triage_keeps_the_not_flushed_reason_for_a_real_recent_gap():
    begin, end = "2026-03-02 09:30:00", "2026-03-02 09:40:00"
    rep = _rep(begin=begin, end=end, last="2026-03-02 09:19:55", samples=0)
    assert hc.recent_gap(rep) is not None
    reason = assessment.lock_history_gap({"historical_locks": rep}, _request(begin, end))
    assert "落表样本未覆盖所问时段" in reason and "gs_asp 最新样本到 2026-03-02 09:19:55" in reason


def test_triage_reason_for_a_window_inside_one_step_after_the_newest_sample():
    begin, end = "2026-03-02 09:19:57", "2026-03-02 09:19:59"
    rep = _rep(begin=begin, end=end, last="2026-03-02 09:19:55", samples=0)
    reason = assessment.lock_history_gap({"historical_locks": rep}, _request(begin, end))
    assert "落表样本未覆盖所问时段" in reason, "整段在最新样本之后:与缺口口径一致"
