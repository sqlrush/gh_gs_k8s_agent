"""WDR 的「下一步」:给**模型**执行的计划,走标准错误,不进用户看的报告(纯函数,不连库)。

**这组测试守着一个设计错误的修正。** 第一版把下一步写成报告里的一段:

    ## 下一步
    - 这条在真干活——看执行计划
      `python3 ../gaussdb-explain/scripts/explain.py --sql-id 4198238080`

报告是逐字呈现给用户的最终输出,于是:
  · 用户拿到的是一行 shell,而他要的是执行计划本身,在聊天窗口里也跑不了;
  · 报告既然是「最终输出」,模型渲染完就收工 —— 那几条命令**一条都不会被执行**。
两头落空。改成在 collect 阶段从标准错误交代给模型,模型跑完把结论写进 interp.json。

下面几条分别钉住:命令要带对窗口、只反映当下的检查不许套在历史窗口上、填不出参数的命令不发。
"""
from __future__ import annotations

import datetime as _dt
import pathlib
import sys

import pytest

_ROOT = pathlib.Path(__file__).resolve().parents[1]
_SCRIPTS = _ROOT / "skills" / "gaussdb-wdr" / "scripts"

for _m in ("followup", "model", "thresholds", "util", "collectors", "report",
           "native", "snaps", "interp", "recheck", "finalreport", "kbrefs", "appendix", "mdreport", "render", "ansi"):
    sys.modules.pop(_m, None)
sys.path.insert(0, str(_SCRIPTS))
sys.path.insert(0, str(_ROOT))

import followup as F                                  # noqa: E402
from model import Finding, Severity, Window           # noqa: E402


def _f(code, sql_id=""):
    return Finding("Top SQL", code, Severity.WARN, "m", "v", "t", "e", sql_id=sql_id)


def _skew(wait_class, pct=86):
    """等待类倾斜的发现:value 是「<等待类> <占比>%」,与 collectors.collect_waits 一致。"""
    return Finding("Wait Events / Classes", "WDR_WAIT_CLASS_SKEW", Severity.WARN, "等待类倾斜",
                   "%s %d%%" % (wait_class, pct), ">60%", "e")


_W = Window(begin_id=2981, end_id=2987, begin_ts="2026-10-17 10:46:29",
            end_ts="2026-10-17 11:06:30")


def _cmds(steps):
    return [s.cmd for s in steps]


# ---------------------------------------------------------------- 窗口要带对

def test_the_wait_findings_look_back_at_this_windows_time():
    """等待类倾斜追到业务(2026-11-05):原先发 waitevent,它同样只到等待事件,是死胡同;改为回看同一时段谁持锁。
    **命令必须带本次窗口的时间**:不带窗口的检查跑出来是「现在」,而报告分析的是另一段时间(第一版的实打实的 bug)。
    2026-12-01 v1.5.5:时段回看改为只读落表的 gs_asp(生产禁查 ASP 内存视图),两条锁类发现照旧发命令,
    说明里写明最近还没落表的那段看不到。"""
    for f in (_skew("LOCK_EVENT"), _f("WDR_DBTIME_WAIT_HEAVY")):        # 等待类倾斜只在锁类时发 lockwait
        code = f.code
        steps = F.plan([f], _W)
        assert not any("waitevent" in c for c in _cmds(steps))
        cmd = next(c for c in _cmds(steps) if "lockwait" in c)
        assert "--from '2026-10-17 10:46'" in cmd and "--to '2026-10-17 11:06'" in cmd, code
        why = next(s.why for s in steps if "lockwait" in s.cmd)
        assert "CPU 近零而耗时高" in why and "还没落表的那段看不到" in why, code
    assert F.look_instead_notes([_skew("LOCK_EVENT"), _f("WDR_DBTIME_WAIT_HEAVY")]) == []


def test_the_lock_lookback_block_reads_as_steps_for_the_agent():
    out = F.render_plan(F.plan([_skew("LOCK_EVENT"), _f("WDR_DBTIME_WAIT_HEAVY")], _W), 10.0)
    assert out.startswith(F.BLOCK_TITLE + "\n")
    assert out.count("lockwait.py --from '2026-10-17 10:46' --to '2026-10-17 11:06'") == 1, "同一条命令只发一次"
    assert "给你执行" not in out
    assert "回看不了" not in out


def test_a_window_without_times_drops_the_command_instead_of_guessing():
    """填不出窗口时间就不发 —— 不带窗口的回看会给出另一段时间的答案。"""
    steps = F.plan([_skew("LOCK_EVENT")], Window())
    assert not any("lockwait" in c for c in _cmds(steps))


def test_the_sql_id_is_filled_in():
    steps = F.plan([_f("WDR_TOPSQL_CPU_HEAVY", "4198238080")], _W)
    cmds = _cmds(steps)
    assert any("--sql-id 4198238080" in c for c in cmds)
    assert not any("{sql_id}" in c or "<sql_id>" in c for c in cmds)


def test_a_command_whose_sql_id_is_unknown_is_not_sent():
    """甩一个带占位符的命令出去,跑起来必然报错。"""
    steps = F.plan([_f("WDR_TOPSQL_CPU_HEAVY", "")], _W)
    assert not any("explain" in c for c in _cmds(steps))


def test_the_spill_culprit_comes_from_the_top_sql_table():
    """溢出那条发现来自库级计数器,本身不知道是哪条语句落的盘;
    从 Top SQL 的 spill 列里取最大的那条,才填得出 sql_id。"""
    headers = ["sql_id", "calls", "elapsed_s", "cpu_s", "spill_MB", "query"]
    rows = [["a", "1", "10", "1", "12.00", "q"],
            ["b", "1", "10", "1", "4483.68", "q"],
            ["c", "1", "10", "1", "0.00", "q"]]
    steps = F.plan([_f("WDR_TEMP_SPILL")], _W, headers, rows)
    assert any("sqltune.py b" in c for c in _cmds(steps))


def test_a_malformed_top_sql_table_does_not_crash_the_plan():
    steps = F.plan([_f("WDR_TEMP_SPILL")], _W, ["没有这列"], [[None]])
    assert isinstance(steps, list)


# ---------------------------------------------------------------- 当下 vs 历史

def test_lock_victims_are_pointed_away_from_plan_tuning():
    steps = F.plan([_f("WDR_TOPSQL_LOW_CPU", "x")], _W)
    assert any("lockwait" in s.cmd for s in steps)
    why = " ".join(s.why for s in steps)
    assert "不要" in why and "执行计划" in why


def test_now_only_checks_are_withheld_on_a_stale_window():
    """**这条是为了不让一个「看起来有根据」的错误结论成立。**

    阻塞链、死元组、正在执行的 SQL 都是「此刻」的;拿它们去解释两小时前那个窗口,
    得到的结论与当时毫无关系 —— 那比老实说「查不到」更糟。
    """
    steps = F.plan([_f("WDR_TOPSQL_LOW_CPU", "x"), _f("WDR_DEADLOCK")], _W, fresh=False)
    assert not any("lockwait" in c for c in _cmds(steps))
    assert not any("vacuum" in c for c in _cmds(steps))


def test_window_independent_checks_survive_a_stale_window():
    """执行计划是**语句的**属性,不是那个窗口的 —— 窗口旧了照样该看。"""
    steps = F.plan([_f("WDR_TOPSQL_CPU_HEAVY", "s1")], _W, fresh=False)
    assert any("explain" in c for c in _cmds(steps))


def test_the_two_things_wdr_never_covers_are_always_checked():
    """膨胀/回收与「没跑完的 SQL」每次都要查 —— 不查就等于让用户以为查全了。"""
    cmds = _cmds(F.plan([], _W))
    assert any("vacuum" in c for c in cmds)
    assert any("slowsql" in c for c in cmds)


def test_the_same_command_is_not_sent_twice():
    steps = F.plan([_f("WDR_DEADLOCK"), _f("WDR_TOPSQL_LOW_CPU", "x")], _W)
    assert _cmds(steps).count("python3 $GSDB_SKILLS_DIR/gaussdb-lockwait/scripts/lockwait.py") == 1


# ---------------------------------------------------------------- 新鲜度

def _now(ts):
    return _dt.datetime.strptime(ts, "%Y-%m-%d %H:%M:%S")


def test_staleness_is_the_gap_from_the_window_end():
    assert F.staleness_s("2026-10-17 11:06:30",
                         _now("2026-10-17 11:16:30")) == pytest.approx(600)


@pytest.mark.parametrize("ts", ["2026-10-17 11:06", "2026-10-17 11:06:30",
                                "2026-10-17 11:06:30.123", " 2026-10-17 11:06:30 "])
def test_both_snapshot_timestamp_shapes_parse(ts):
    """快照时间两种长度都会出现(`…11:06:30` 与 `…11:06`)。只认一种会一个都解析不出来,
    然后静默地按「不知道」处理 —— 大盘链接那次就是这么错的。"""
    assert F.staleness_s(ts, _now("2026-10-17 11:16:30")) is not None


@pytest.mark.parametrize("bad", ["", None, "昨天下午", "2026/10/17 11:06"])
def test_an_unparsable_timestamp_is_unknown_not_zero(bad):
    """返回 0 就等于「刚刚结束」,会让只反映当下的检查照样发出去。"""
    assert F.staleness_s(bad, _now("2026-10-17 11:16:30")) is None


def test_a_future_timestamp_is_clamped_to_zero():
    """容器与库的时钟不一致会算出负数。负数不会被任何上限拦住。"""
    assert F.staleness_s("2026-10-17 12:00:00", _now("2026-10-17 11:00:00")) == 0.0


# ---------------------------------------------------------------- 交给模型的文本

def test_the_text_is_a_block_for_the_agent_not_for_the_user():
    """2026-12-01 v1.5.5(噪音报告 N7):原来是一句「下一步（给你执行，不要把命令贴给用户）」混在输出里;
    统一成「## 给智能体的下一步（不转述给用户）」区块,标题在第一行,提示词按这个标题引用。"""
    out = F.render_plan(F.plan([_f("WDR_TOPSQL_CPU_HEAVY", "s1")], _W), 10.0)
    assert out.splitlines()[0] == "## 给智能体的下一步（不转述给用户）" == F.BLOCK_TITLE
    # 2026-12-01 v1.5.5:判断不再写成 interp.json 文件(生产容器禁止),区块里叫「判断(interp)」
    assert "判断(interp)" in out and "explain.py --sql-id s1" in out
    assert "给你执行" not in out and "不要把命令贴给用户" not in out


def test_every_non_empty_block_carries_the_title():
    """只有撤掉检查的说明、或只有要请用户做的事时,也要在同一个标题下 —— 不能又变回散落的一句话。"""
    stale_only = F.render_plan([], 3 * 3600)
    manual_only = F.render_plan([], 10.0, manual=F.manual_notes([_f("WDR_DEADLOCK")]))
    for out in (stale_only, manual_only):
        assert out.startswith(F.BLOCK_TITLE + "\n")
    assert "用你自己的话告诉用户" in manual_only and "请把这段话转给用户" not in manual_only


def test_a_stale_window_explains_why_fewer_checks_were_sent():
    out = F.render_plan(F.plan([_f("WDR_DEADLOCK")], _W, fresh=False),
                        3 * 3600)
    assert "已过 180 分钟" in out
    assert "现场复测" in out


def test_an_unknown_freshness_says_so():
    out = F.render_plan(F.plan([], _W, fresh=False), None)
    assert "算不出窗口距今多久" in out


def test_nothing_to_do_prints_nothing():
    """宁可不打,也不要打一段空的「下一步」。"""
    assert F.render_plan([], 10.0) == ""


# ---------------------------------------------------------------- 死锁:给去处,不给猜测

def test_deadlock_sends_no_command_because_lockwait_cannot_see_past_rings():
    """**lockwait 只能抓正在发生的环。** 它是对 pg_thread_wait_status 的边做环检测，
    而 og5 的 `deadlock_timeout` 是 1 秒 —— 内核 1 秒内就杀掉牺牲者解开环。
    等命令跑起来环早没了，发它只会让模型拿到一份「当前无死锁」然后说不出话。
    """
    steps = F.plan([_f("WDR_DEADLOCK")], _W)
    assert not any("lockwait" in c for c in _cmds(steps))


def test_deadlock_tells_the_user_where_to_actually_look():
    """给不出命令时给**精确的去处** —— 那比给一个看起来有根据的猜测有用得多。"""
    notes = F.manual_notes([_f("WDR_DEADLOCK")])
    assert len(notes) == 1
    note = notes[0]
    assert "pg_log" in note and "deadlock detected" in note
    assert "initial account" in note          # 说明为什么本工具读不到
    assert "候选" in note                      # 反推时必须标候选


def test_the_manual_note_reaches_the_text_given_to_the_model():
    out = F.render_plan(F.plan([_f("WDR_DEADLOCK")], _W), 10.0,
                        manual=F.manual_notes([_f("WDR_DEADLOCK")]))
    assert "deadlock detected" in out


def test_a_manual_note_shows_up_even_when_there_is_no_command_to_run():
    """死锁是唯一发现、而它不产生任何命令时,这段去处仍然必须出现 ——
    否则模型什么都拿不到,只会说「死锁 24 次」然后停住。"""
    out = F.render_plan([], None, manual=F.manual_notes([_f("WDR_DEADLOCK")]))
    assert "pg_log" in out


def test_manual_notes_are_deduplicated():
    notes = F.manual_notes([_f("WDR_DEADLOCK"), _f("WDR_DEADLOCK")])
    assert len(notes) == 1


def test_findings_without_a_manual_note_add_nothing():
    assert F.manual_notes([_f("WDR_TOPSQL_CPU_HEAVY", "x")]) == []


def test_the_deadlock_note_asks_for_the_log_and_names_the_parser():
    """用户贴回日志段之后要有地方接 —— 去处里点名 lockwait 的日志解析,不只是「去日志里看」。"""
    note = F.manual_notes([_f("WDR_DEADLOCK")])[0]
    assert "贴回对话里" in note and "--deadlock-log -" in note and "不连库" in note


# ------------------------------------- 等待类倾斜按倾斜的类给下一步(2026-12-08 v1.6.1)
# 原来不管哪类都发 lockwait:回放 SQL-3 倾斜的是磁盘 IO(48%,DataFileRead),也被引去查锁。

_TOP_HEADERS = ["sql_id", "calls", "elapsed_s", "cpu_s", "spill_MB", "物理读(块)", "占DB time%", "query"]
_TOP_ROWS = [["1736620984", "182364", "11179.11", "731.28", "0.00", "13682793", "6.46", "SELECT …"],
             ["2240718853", "3521433", "4824.36", "2500.22", "0.00", "281715", "2.79", "SELECT …"],
             ["3307719264", "6", "1281.00", "451.94", "0.00", "156904182", "0.74", "〔榜外·物理读冠军〕SELECT …"]]


def _lock_cmds(cmds):
    return [c for c in cmds if "lockwait" in c]


@pytest.mark.parametrize("cls", ["LOCK_EVENT", "LOCK", "lock_event"])
def test_lock_skew_still_looks_back_at_who_held_the_lock(cls):
    cmds = _cmds(F.plan([_skew(cls)], _W, _TOP_HEADERS, _TOP_ROWS))
    assert _lock_cmds(cmds) == ["python3 $GSDB_SKILLS_DIR/gaussdb-lockwait/scripts/lockwait.py "
                                "--from '2026-10-17 10:46' --to '2026-10-17 11:06'"]


def test_io_skew_drills_into_the_physical_read_champion_not_locks():
    steps = F.plan([_skew("IO_EVENT", 48)], _W, _TOP_HEADERS, _TOP_ROWS)
    cmds = _cmds(steps)
    assert not _lock_cmds(cmds), "磁盘 IO 倾斜不该引去查锁"
    assert "python3 $GSDB_SKILLS_DIR/gaussdb-sqltune/scripts/sqltune.py 3307719264" in cmds   # 物理读冠军,不是耗时第一
    why = next(s.why for s in steps if s.code == "WDR_WAIT_CLASS_SKEW")
    assert "物理读冠军" in why and "不用查锁" in why
    assert F.look_instead_notes([_skew("IO_EVENT", 48)]) == []


def test_io_skew_without_a_read_column_falls_back_to_the_window_ranking():
    rows = [r[:5] + ["未采到"] + r[6:] for r in _TOP_ROWS]
    cmds = _cmds(F.plan([_skew("IO_EVENT", 48)], _W, _TOP_HEADERS, rows))
    assert not _lock_cmds(cmds) and not any("sqltune" in c for c in cmds)
    assert ("python3 $GSDB_SKILLS_DIR/gaussdb-topsql/scripts/topsql.py --by time "
            "--from '2026-10-17 10:46' --to '2026-10-17 11:06'") in cmds


def test_lwlock_skew_ranks_the_waiting_statements_in_the_same_window():
    steps = F.plan([_skew("LWLOCK_EVENT", 55)], _W, _TOP_HEADERS, _TOP_ROWS)
    cmds = _cmds(steps)
    assert not _lock_cmds(cmds)
    assert any("topsql.py --by time --from '2026-10-17 10:46' --to '2026-10-17 11:06'" in c for c in cmds)
    assert "不是行锁 / 表锁" in next(s.why for s in steps if s.code == "WDR_WAIT_CLASS_SKEW")


def _blank_skew():
    return Finding("Wait Events / Classes", "WDR_WAIT_CLASS_SKEW", Severity.WARN, "等待类倾斜", "", ">60%", "e")


@pytest.mark.parametrize("cls", ["NETWORK_EVENT", "v"])
def test_other_skew_gets_a_note_and_no_lock_command(cls):
    f = _skew(cls)
    steps = F.plan([f], _W, _TOP_HEADERS, _TOP_ROWS)
    assert not [s for s in steps if s.code == "WDR_WAIT_CLASS_SKEW"]
    [note] = F.look_instead_notes([f, f])                  # 同一条说明只出一次
    assert "没有对应的下钻命令" in note and "不发查锁命令" in note and cls in note
    assert "## 给智能体的下一步" in F.render_plan(steps, 10.0, look=[note])


def test_a_skew_without_a_class_neither_drills_nor_claims_it_is_not_locks():
    f = _blank_skew()
    assert not [s for s in F.plan([f], _W, _TOP_HEADERS, _TOP_ROWS) if s.code == "WDR_WAIT_CLASS_SKEW"]
    assert F.look_instead_notes([f]) == []
    assert F.wait_kind([f]) is None


def test_skew_mapping_is_a_constant_table():
    assert {F.skew_kind(_skew(c)) for c in ("LOCK_EVENT", "IO_EVENT", "LWLOCK_EVENT")} == set(F._SKEW_PLAN)  # noqa: SLF001
    assert F.skew_kind(_skew("STATUS")) == ""


# ------------------------- 「时间主要花在等待上」照同一份报告的等待类倾斜分流(2026-12-08 v1.6.1)
# 它本身不知道等的是哪一类,原来一律发锁回看;现在复用 _SKEW_PLAN,只有锁类才发 lockwait,与倾斜那条发同一条命令时去重。

_LOCKWAIT_W = ("python3 $GSDB_SKILLS_DIR/gaussdb-lockwait/scripts/lockwait.py "
               "--from '2026-10-17 10:46' --to '2026-10-17 11:06'")


def _heavy():
    return Finding("Load Profile", "WDR_DBTIME_WAIT_HEAVY", Severity.WARN, "CPU 占 DB time", "12%", "<30%", "e")


def test_wait_heavy_with_io_skew_drills_reads_once_and_never_locks():
    steps = F.plan([_heavy(), _skew("IO_EVENT", 77)], _W, _TOP_HEADERS, _TOP_ROWS)
    cmds = _cmds(steps)
    assert not _lock_cmds(cmds)
    sqltune = "python3 $GSDB_SKILLS_DIR/gaussdb-sqltune/scripts/sqltune.py 3307719264"
    assert cmds.count(sqltune) == 1, "与等待类倾斜那条同一条命令,只发一次"
    step = next(s for s in steps if s.cmd == sqltune)
    assert step.code == "WDR_DBTIME_WAIT_HEAVY" and step.why.startswith("时间主要花在等待上，不是 CPU 不够；磁盘 IO")


def test_wait_heavy_with_lock_skew_sends_one_lockwait():
    for order in ([_heavy(), _skew("LOCK_EVENT")], [_skew("LOCK_EVENT"), _heavy()]):
        cmds = _cmds(F.plan(order, _W, _TOP_HEADERS, _TOP_ROWS))
        assert _lock_cmds(cmds) == [_LOCKWAIT_W]


def test_wait_heavy_with_lwlock_or_other_skew_sends_no_lockwait():
    cmds = _cmds(F.plan([_heavy(), _skew("LWLOCK_EVENT", 55)], _W, _TOP_HEADERS, _TOP_ROWS))
    assert not _lock_cmds(cmds)
    assert sum("topsql.py --by time --from '2026-10-17 10:46'" in c for c in cmds) == 1
    other = [_heavy(), _skew("NETWORK_EVENT", 50)]
    steps = F.plan(other, _W, _TOP_HEADERS, _TOP_ROWS)
    assert not [s for s in steps if s.code in ("WDR_DBTIME_WAIT_HEAVY", "WDR_WAIT_CLASS_SKEW")]
    assert len(F.look_instead_notes(other)) == 1


@pytest.mark.parametrize("extra", [[], [_blank_skew()]])
def test_wait_heavy_without_a_known_class_keeps_lockwait_but_says_to_check_the_waits_first(extra):
    steps = F.plan([_heavy(), *extra], _W, _TOP_HEADERS, _TOP_ROWS)
    assert _lock_cmds(_cmds(steps)) == [_LOCKWAIT_W]
    why = next(s.why for s in steps if s.cmd == _LOCKWAIT_W)
    assert "等待以哪类为主先看本报告等待事件一节" in why and "是锁类再" in why
