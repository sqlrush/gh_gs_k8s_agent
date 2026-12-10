"""「变慢」类问法的会话归属(common/triage/cpu_rank.py slow_question,1.6.1-r2)。

机制:原先只有点名 CPU 时才看「此刻在 CPU 上的会话是否集中在一条语句」;「上线后越来越慢」「业务都在变慢」
这类最常见的问法顶不上这条语句。现在整体变慢的问法也做归属,但只用首轮那一次会话采样、不补采,
不多调中间件;「卡住」「超时」这类多半在等锁、等提交的说法不在此列。
"""
import pytest

from common.triage import cpu_rank, pack
from test_triage_running_sql_units import _row  # noqa: E402
from test_triage_session_mix_units import Runner, _no_wait  # noqa: E402,F401

HOT = "SELECT count(*) FROM s4.t_chk WHERE ref_no = $1"


def _hot(n):
    return _row(700 + n, secs=1, status="none", event="none", sql_id="4242", query=HOT, app="app-h")


def _spread(n):
    return _row(800 + n, secs=0, status="none", event="none", sql_id=str(9100 + n), query="SELECT %d FROM s4.t_x%d" % (n, n),
                app="app-k")


@pytest.mark.parametrize("question, slow", [
    ("十来分钟前上线了一个版本，之后交易越来越慢，是变更引起的吗", True),
    ("今天库明显变慢了", True), ("业务都在变慢", True),
    ("CPU 很高，业务也变慢了", False),                     # 点名 CPU:走原来的三次采样
    ("柜面从十几分钟前开始大面积卡住，一直超时", False),     # 卡住 / 超时:多半在等,不在此列
    ("主备复制落后多少", False),
])
def test_slow_question_is_whole_slowdown_without_naming_cpu(question, slow):
    assert cpu_rank.slow_question(question) is slow


def _triage(tmp_path, snapshot, query):
    runner = Runner(snapshot)
    return runner, pack.collect_triage(runner, query_text=query, kb_dir=tmp_path / "missing", detail_dir=tmp_path)


def test_slow_question_names_the_statement_from_the_first_sample_only(tmp_path):
    snapshot = [*(_hot(n) for n in range(9)), *(_spread(n) for n in range(4))]
    _, result = _triage(tmp_path, snapshot, "上线后交易越来越慢，是不是变更引起的")
    item = next(ev for ev in result.evidence if ev.source == cpu_rank.SESSION_SOURCE)
    assert item.objects[0] == "4242" and "此刻 1 次会话采样里" in item.summary
    cause = next(c for c in result.candidate_causes if c["candidate_id"] == item.id)
    assert (cause["title"], cause["primary_object"]) == (cpu_rank.CANDIDATE_TITLE, "SQL 4242")


def test_waiting_questions_do_not_get_the_cpu_attribution(tmp_path):
    snapshot = [*(_hot(n) for n in range(9)), *(_spread(n) for n in range(4))]
    _, result = _triage(tmp_path, snapshot, "柜面从十几分钟前开始大面积卡住，一直超时")
    assert not any(ev.source == cpu_rank.SESSION_SOURCE for ev in result.evidence)


def test_spread_out_sessions_name_no_statement(tmp_path):
    _, result = _triage(tmp_path, [_spread(n) for n in range(12)], "今天库明显变慢了")
    assert not any(ev.source == cpu_rank.SESSION_SOURCE for ev in result.evidence)
