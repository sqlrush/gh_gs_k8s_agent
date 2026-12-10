"""同一作业被重复拉起、两份互相等待:处置之外还要给防复发措施(common/reentry_guard.py)。

起因:模型认出了同一过程被拉起两份、轮流互等,处置也写对了(停掉重复的那份),但回答里没有防复发 ——
lockwait 此刻模式「同一条语句 ⇄」的处置、时段回看的「轮流互等」发现、procinfo 的「入参相同」都只写了
「停掉重复的那份」。只停一份,调度再重试一次又会拉起两份。
"""
import pathlib
import re
import sys

_ROOT = pathlib.Path(__file__).resolve().parents[1]
sys.path.insert(0, str(_ROOT))
sys.path.insert(0, str(_ROOT / "skills" / "gaussdb-lockwait" / "scripts"))
sys.path.insert(0, str(pathlib.Path(__file__).resolve().parent))

import histrender as hr  # noqa: E402
import lockwait  # noqa: E402
from common import histchain as hc  # noqa: E402
from common import proc_runtime as pr  # noqa: E402
from common import proc_runtime_md as md  # noqa: E402
from common import emergency  # noqa: E402
from common import reentry_guard as rg  # noqa: E402
from common.triage import lock_dup  # noqa: E402
from common.reentry_guard import REENTRY_GUARD, REENTRY_GUARD_BRIEF  # noqa: E402
from test_lockwait_r2_hist_units import CALL as HIST_CALL, MUTUAL, _pair as _hist_pair, _rep  # noqa: E402
from test_lockwait_r2_now_units import _dup_runner, _flip_runner  # noqa: E402


def test_the_guard_names_both_layers_and_says_who_does_it():
    assert "pg_try_advisory_lock" in REENTRY_GUARD and "取不到" in REENTRY_GUARD and "直接退出" in REENTRY_GUARD
    assert "单实例" in REENTRY_GUARD and "互斥" in REENTRY_GUARD and "上一份已经结束" in REENTRY_GUARD
    assert "需人工执行" in REENTRY_GUARD and "应用负责人" in REENTRY_GUARD
    assert "会话级" in REENTRY_GUARD and "异常退出" in REENTRY_GUARD and "显式释放" in REENTRY_GUARD
    assert "pg_try_advisory_lock" in REENTRY_GUARD_BRIEF and "单实例" in REENTRY_GUARD_BRIEF


def test_the_guard_says_it_comes_after_stopping_the_bleeding():
    # 模型常把处置和防复发并成一段写,先后要写在句子里
    assert REENTRY_GUARD.startswith("止血之后") and REENTRY_GUARD_BRIEF.startswith("止血之后")


_FUNC_EXAMPLE = re.compile(r"[（(]如 pg_\w+[）)]")


def test_the_measure_survives_dropping_the_function_name():
    """写作红线不许写系统 SQL:函数名只在括号里当示例,删掉括号后核心措施还在、也不剩函数名。"""
    for text in (REENTRY_GUARD, REENTRY_GUARD_BRIEF):
        assert len(_FUNC_EXAMPLE.findall(text)) == 1 and text.count("pg_") == 1
        bare = _FUNC_EXAMPLE.sub("", text)
        assert "pg_" not in bare
        for core in ("防重入", "会话级咨询锁", "取不到", "单实例", "互斥", "需人工执行"):
            assert core in bare, (core, text)
        assert text.index("防重入") < text.index("pg_") and text.index("会话级咨询锁") < text.index("pg_")


def test_the_guard_says_why_session_level_not_transaction_level():
    # 分批提交的过程里事务级的锁每次提交就放掉了,模型不能顺手改成事务级
    for text in (REENTRY_GUARD, REENTRY_GUARD_BRIEF):
        assert "分批提交" in text and "事务级" in text and "会话级" in text


def test_now_mode_same_statement_turn_taking_gets_the_guard_in_conclusion_and_recovery():
    out = lockwait.render_markdown(lockwait.collect(_flip_runner(), limit=20))
    head, recovery = out[:out.index("## 阻塞明细")], out[out.index("## 快速恢复操作"):]
    assert REENTRY_GUARD in head
    _assert_stop_order(head)
    lines = recovery.splitlines()
    i = next(n for n, x in enumerate(lines) if "会话 7001 ⇄ 7002" in x)
    assert rg.STOP_HEAD in lines[i] and [x[:6] for x in lines[i + 1:i + 5]] == [">   %d." % k for k in range(1, 5)]
    assert rg.STOP_PAUSE in lines[i + 1] and "pid" in lines[i + 2] and REENTRY_GUARD in lines[i + 4]


def test_now_mode_two_copies_without_a_flip_also_get_the_guard():
    out = lockwait.render_markdown(lockwait.collect(_dup_runner(), limit=20))
    assert REENTRY_GUARD in out[:out.index("## 阻塞明细")]


def test_now_mode_different_statements_do_not_get_the_guard():
    out = lockwait.render_markdown(lockwait.collect(_flip_runner(same=False), limit=20))
    assert "防复发" not in out and "加锁顺序" in out


def test_history_mutual_finding_and_section_carry_the_guard_only_for_the_same_statement():
    rep = _rep(MUTUAL)
    fs = hc.judge(rep, "Locks", 5.0, 60.0)
    mutual = next(f for f in fs if f.code == "LOCK_MUTUAL_WAIT")
    _assert_stop_order(mutual.evidence)
    assert "\n" not in mutual.evidence, "发现的证据是一段话"
    section = hr.render_mutual(rep)
    assert "会话 801 ⇄ 802" in section and "需人工执行" in section
    _assert_stop_order(section)
    other = _rep([_hist_pair(801, 802, 106, "2026-01-05 10:05:00", "2026-01-05 10:39:50", sql="77", q=HIST_CALL),
                  _hist_pair(802, 801, 103, "2026-01-05 10:05:10", "2026-01-05 10:39:40", sql="78",
                             q="UPDATE t SET v = 1")])
    assert "防复发" not in hr.render_mutual(other)
    assert all("防复发" not in f.evidence for f in hc.judge(other, "Locks", 5.0, 60.0))


def _ses(pid, sid, query, block="0", sec=100):
    return {"pid": pid, "sessionid": sid, "usename": "u", "app_name": "a", "state": "active", "query_sec": sec,
            "xact_sec": 1, "wait_status": "", "wait_event": "", "block_sessionid": block, "query_sample": query}


class _Runner:
    def __init__(self, sessions):
        self.data = {pr.SESSIONS_SCRIPT: sessions, pr.STATEMENTS_SCRIPT: []}

    def run(self, script, params=None):
        return self.data[script]


def _runtime(sessions):
    return pr.collect(_Runner(sessions), "app", "", "p_job", "BEGIN NULL; END;")


def test_procinfo_gives_the_guard_when_copies_share_args_or_block_each_other():
    same = _runtime([_ses("1", "11", "CALL app.p_job('d1')"), _ses("2", "12", "CALL app.p_job('d1')")])
    assert REENTRY_GUARD in md.markdown(same) and REENTRY_GUARD_BRIEF in md.brief(same)
    blocked = _runtime([_ses("1", "11", "CALL app.p_job('d1')"), _ses("2", "12", "CALL app.p_job('d2')", block="11")])
    assert REENTRY_GUARD in md.markdown(blocked)
    apart = _runtime([_ses("1", "11", "CALL app.p_job('d1')"), _ses("2", "12", "CALL app.p_job('d2')")])
    single = _runtime([_ses("1", "11", "CALL app.p_job('d1')")])
    for rt in (apart, single):
        assert "防复发" not in md.markdown(rt) and "防复发" not in md.brief(rt)


def test_procinfo_gives_ordered_stop_steps_for_copies_with_the_same_args():
    """入参相同的几份:先暂停自动重试 → 按依据判断保留哪份(列出每份 pid / sessionid / 已执行多久)→ 数据安全 → 防复发,
    整条需人工执行;不写「停掉哪一份由应用侧判断」,也不替应用侧定保留哪一份。"""
    rt = _runtime([_ses("1", "11", "CALL app.p_job('d1')", sec=900), _ses("2", "12", "CALL app.p_job('d1')", sec=40)])
    out = md.markdown(rt)
    _assert_stop_order(out)
    assert "pid 1 / sessionid 11（本次调用已执行 900 秒）、pid 2 / sessionid 12（本次调用已执行 40 秒）" in out
    assert "由应用侧判断" not in out and "保留 pid" not in out and out.count(REENTRY_GUARD) == 1
    short = md.brief(rt)
    assert "pid 1 已执行 900 秒、pid 2 已执行 40 秒" in short and "暂停调度自动重试" in short
    assert "调度平台跟踪的是哪份" in short and "进度更靠前" in short and "保留 pid" not in short
    assert short.index("暂停调度") < short.index("调度平台跟踪") < short.index("幂等") < short.index(REENTRY_GUARD_BRIEF)


def test_which_copy_to_keep_is_left_to_the_two_criteria_not_a_default():
    pick = rg.STOP_PICK
    for must in ("不默认", "调度平台现在跟踪的是哪一份", "重试拉起的往往是后起的那份", "进度更靠前", "启动更早",
                 "已提交的批次更多", "应用负责人在调度平台确认", "DBA 取消另一份正在执行的语句", "写明 pid"):
        assert must in pick, must
    assert "第三份" in rg.STOP_PAUSE and "自动重试或重复触发" in rg.STOP_PAUSE
    for must in ("没提交的那一批", "幂等", "绝对值还是累加", "去重或冲突跳过", "gaussdb-procinfo 的源码"):
        assert must in rg.DATA_SAFETY, must
    assert "保留先启动" not in rg.stop_text("x") and "整条需人工执行" in rg.STOP_HEAD


def test_lockwait_and_procinfo_use_the_same_steps():
    """两边口径一致:lockwait 此刻(结论与快速恢复)、时段回看(发现与章节)、procinfo 都是 stop_steps 那四步。"""
    now = lockwait.render_markdown(lockwait.collect(_dup_runner(), limit=20))
    rt = _runtime([_ses("1", "11", "CALL app.p_job('d1')", sec=900), _ses("2", "12", "CALL app.p_job('d1')", sec=40)])
    finding = next(f for f in hc.judge(_rep(MUTUAL), "Locks", 5.0, 60.0) if f.code == "LOCK_MUTUAL_WAIT")
    for text in (now, hr.render_mutual(_rep(MUTUAL)), finding.evidence, md.markdown(rt)):
        _assert_stop_order(text)



def test_emergency_and_triage_use_the_same_steps():
    """首诊应急的止血要点、首诊候选的应用侧处置也是同一口径:不再写「由应用侧停掉重复的那份」「只保留一份继续跑」。"""
    root = {"pid": "101", "sessionid": "100", "state": "active", "xact_sec": "1", "query_sec": "2000",
            "query_sample": "CALL s.p_batch('d1')"}
    waiter = {"pid": "201", "sessionid": "200", "state": "active", "xact_sec": "0", "query_sec": "1800",
              "query_sample": "CALL s.p_batch('d1')", "block_sessionid": "100"}

    class _Snap:
        rows = [root, waiter]
    text = "\n".join(emergency.duplicate_advice(root, _Snap(), "100", "CALL s.p_batch('d1')"))
    _assert_stop_order(text)
    assert "停掉重复的那份" not in text and "pid 201 / sessionid 200" in text
    fix = lock_dup.fix_text("应用负责人")
    order = [fix.index(x) for x in (rg.STOP_PAUSE, rg.STOP_PICK, rg.DATA_SAFETY, "防重入")]
    assert order == sorted(order) and "只保留一份继续跑" not in fix and "作业侧停下" not in fix


def _assert_stop_order(text):
    order = [text.index(x) for x in (rg.STOP_HEAD, rg.STOP_PAUSE, rg.STOP_PICK, rg.DATA_SAFETY, REENTRY_GUARD)]
    assert order == sorted(order), order


def test_blocking_copies_with_different_args_get_only_the_guard_not_the_stop_steps():
    rt = _runtime([_ses("1", "11", "CALL app.p_job('d1')"), _ses("2", "12", "CALL app.p_job('d2')", block="11")])
    out = md.markdown(rt)
    assert REENTRY_GUARD in out and rg.STOP_PAUSE not in out and "暂停调度" not in md.brief(rt)
