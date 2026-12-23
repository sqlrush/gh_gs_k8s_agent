"""waitevent 入口。用假 runner，不连库。"""
import json
import pathlib
import sys

_ROOT = pathlib.Path(__file__).resolve().parents[1]
sys.path.insert(0, str(_ROOT))
sys.path.insert(0, str(_ROOT / "skills" / "gaussdb-waitevent" / "scripts"))
# 别的技能有同名模块(baseline / render 等);整套一起跑时先清掉,保证导入的是 waitevent 自己的
for _m in ("baseline", "render", "waitevent", "dbtime", "eventstats", "parseplan", "rangesum", "readio", "snaplist"):
    sys.modules.pop(_m, None)

import waitevent  # noqa: E402


def _snaps(ids):
    return [{"snapshot_id": str(i)} for i in ids]


# dbtime.breakdown() 要求 snap_global_instance_time 十项（DB_TIME + 九项）齐全，
# 缺一项就整体抛 ValueError（"DB time 分解缺少 [...]"）—— 不是当 0 处理。
# 所以这里十项必须全给，PARSE_TIME / PLAN_TIME / REWRITE_TIME /
# PL_EXECUTION_TIME / PL_COMPILATION_TIME 这五项本组测试不关心，给 0，
# 不影响 DATA_IO_TIME=35%、CPU_TIME=40%、NET_SEND_TIME=10% 这几个阈值判定。
# 量级按真实负载给(1 小时窗口里 DB time 1000 秒,平均活跃会话 0.28):原先是 1 秒,
# 那是空闲窗口 —— 空闲窗口不判比例(dbtime.gate),这组阈值测试就测不到了。
_TIME_ROWS = [
    {"stat_name": "DB_TIME", "delta_us": "1000000000"},
    {"stat_name": "EXECUTION_TIME", "delta_us": "700000000"},
    {"stat_name": "CPU_TIME", "delta_us": "400000000"},
    {"stat_name": "DATA_IO_TIME", "delta_us": "350000000"},
    {"stat_name": "NET_SEND_TIME", "delta_us": "100000000"},
    {"stat_name": "PARSE_TIME", "delta_us": "0"},
    {"stat_name": "PLAN_TIME", "delta_us": "0"},
    {"stat_name": "REWRITE_TIME", "delta_us": "0"},
    {"stat_name": "PL_EXECUTION_TIME", "delta_us": "0"},
    {"stat_name": "PL_COMPILATION_TIME", "delta_us": "0"},
]

_EVENT_ROWS = [
    {"wait_class": "IO_EVENT", "event": "DataFileRead",
     "waits": "100", "wait_us": "120000000"},
    {"wait_class": "LOCK_EVENT", "event": "relation",
     "waits": "3", "wait_us": "150000000"},
]

# 一次真实的跨实例重启：十项全部为负（计数器整体清零重来），不是只挑
# 一两项。同样要十项齐全，理由见上面 _TIME_ROWS 的注释。两个 restart 测试
# （JSON 的 findings 契约、markdown 的渲染分支）共用这份数据，好让它们
# 明确是在检查同一个场景的两个不同出口。
_RESTART_TIME_ROWS = [
    {"stat_name": "DB_TIME", "delta_us": "-500"},
    {"stat_name": "EXECUTION_TIME", "delta_us": "-450"},
    {"stat_name": "CPU_TIME", "delta_us": "-100"},
    {"stat_name": "DATA_IO_TIME", "delta_us": "-80"},
    {"stat_name": "NET_SEND_TIME", "delta_us": "-20"},
    {"stat_name": "PARSE_TIME", "delta_us": "-5"},
    {"stat_name": "PLAN_TIME", "delta_us": "-5"},
    {"stat_name": "REWRITE_TIME", "delta_us": "-5"},
    {"stat_name": "PL_EXECUTION_TIME", "delta_us": "-5"},
    {"stat_name": "PL_COMPILATION_TIME", "delta_us": "-5"},
]


class _Runner:
    def __init__(self, snap_ids=(1, 2, 3, 4, 5, 6), time_rows=None, event_rows=None):
        self._snap_ids = list(snap_ids)
        self._time = _TIME_ROWS if time_rows is None else time_rows
        self._events = _EVENT_ROWS if event_rows is None else event_rows
        self.calls = []

    def run(self, script, values=None):
        self.calls.append((script, dict(values or {})))
        if script == "wdr.snapshots":
            return _snaps(self._snap_ids)
        if script == "wdr.window":
            return [{"b_start": "2026-08-11 10:00", "e_start": "2026-08-11 11:00",
                     "dur": "60"}]
        if script == "waitevent.instance_time":
            return self._time
        if script == "waitevent.events":
            return self._events
        raise AssertionError("没料到的脚本 %s" % script)


def test_normal_report(monkeypatch, capsys):
    monkeypatch.setattr(waitevent.access, "for_conn", lambda *a, **k: _Runner())
    rc = waitevent.main(["-c", "x"])
    out = capsys.readouterr().out
    assert rc == 0
    assert "DB_TIME" in out


def test_six_snapshots_make_five_windows():
    """最近 6 个快照 → 5 个窗口。相邻两两成对，不是首尾一对。"""
    r = _Runner(snap_ids=(11, 12, 13, 14, 15, 16))
    rep = waitevent.collect(r, snapshots=6)
    assert len(rep.windows) == 5
    pairs = [(c[1]["b"], c[1]["e"]) for c in r.calls
             if c[0] == "waitevent.instance_time"]
    assert pairs == [(11, 12), (12, 13), (13, 14), (14, 15), (15, 16)]


def test_only_the_most_recent_snapshots_are_used():
    """给了 10 个快照但要 3 个 —— 用最近的 3 个，不是最早的。"""
    r = _Runner(snap_ids=tuple(range(1, 11)))
    waitevent.collect(r, snapshots=3)
    pairs = [(c[1]["b"], c[1]["e"]) for c in r.calls
             if c[0] == "waitevent.instance_time"]
    assert pairs == [(8, 9), (9, 10)]


def test_explicit_begin_end_skips_auto_selection():
    r = _Runner(snap_ids=(1, 2, 3, 4, 5, 6))
    rep = waitevent.collect(r, snapshots=6, begin=2, end=3)
    assert len(rep.windows) == 1
    assert not any(c[0] == "wdr.snapshots" for c in r.calls), \
        "显式给了窗口就不该再去列快照"


def test_too_few_snapshots_is_an_explicit_error(monkeypatch, capsys):
    """**不是空报告。** 一份空报告会被读成「这段时间没问题」。"""
    monkeypatch.setattr(waitevent.access, "for_conn",
                        lambda *a, **k: _Runner(snap_ids=(7,)))
    rc = waitevent.main(["-c", "x"])
    err = capsys.readouterr().err
    assert rc == 2
    assert "至少需要 2 个快照" in err
    assert "Traceback" not in err


def test_json_output_is_the_finding_contract(monkeypatch, capsys):
    monkeypatch.setattr(waitevent.access, "for_conn", lambda *a, **k: _Runner())
    rc = waitevent.main(["-c", "x", "--format", "json"])
    assert rc == 0
    payload = json.loads(capsys.readouterr().out)
    assert payload["skill"] == "gaussdb-waitevent"
    for f in payload["findings"]:
        assert f["skill"] == "gaussdb-waitevent"
        assert isinstance(f["severity"], int)


def test_io_heavy_window_produces_a_finding(monkeypatch, capsys):
    """DATA_IO_TIME 占 35%（阈值 30%）→ 该报 DBTIME_IO_HEAVY。"""
    monkeypatch.setattr(waitevent.access, "for_conn", lambda *a, **k: _Runner())
    waitevent.main(["-c", "x", "--format", "json"])
    payload = json.loads(capsys.readouterr().out)
    assert any(f["code"] == "DBTIME_IO_HEAVY" for f in payload["findings"])


def test_restarted_window_reports_unavailable_not_percentages(monkeypatch, capsys):
    """**跨实例重启的窗口只报不可用。** 负增量算出的比例是假的，
    报出去比不报更糟 —— 它看起来是个正常数字。

    这条测的是 JSON 出口，即 dbtime.judge_dbtime() 的判定契约（Task 12 的
    冻结逻辑）：重启窗口只产出 DBTIME_RESTART，不产出任何阈值类 finding。
    它**不会**跑到本任务写的 markdown 渲染代码（_window_block 的提前返回
    分支）——那条路径由下面 test_restarted_window_markdown_shows_unavailable_
    not_percentages 单独守。两条测试都留着，因为它们各自守住不同的出口，
    缺一个都会让另一个出口的重启处理失去自动化保护。
    """
    monkeypatch.setattr(waitevent.access, "for_conn",
                        lambda *a, **k: _Runner(time_rows=_RESTART_TIME_ROWS))
    waitevent.main(["-c", "x", "--format", "json"])
    payload = json.loads(capsys.readouterr().out)
    codes = {f["code"] for f in payload["findings"]}
    assert "DBTIME_RESTART" in codes
    assert not (codes & {"DBTIME_IO_HEAVY", "DBTIME_CPU_HEAVY", "DBTIME_NET_HEAVY"})


def test_restarted_window_markdown_shows_unavailable_not_percentages(monkeypatch, capsys):
    """跨重启窗口在**默认 markdown 格式**下必须只报不可用，一个百分号都
    不能出现在输出里。

    这条守的是 `waitevent.py` 自己写的渲染代码（`_window_block` 里
    `bd.restarted` 的提前返回分支），不是 dbtime.py 的判定逻辑——JSON 格式
    根本不会调用 render_markdown()，所以上面那条 JSON 测试测不到这里。
    这是本任务风险最高的一段代码（重启窗口算出的比例看起来和正常数字一样，
    报出去比不报更危险），必须有测试直接盯着它渲染出的文本。
    """
    monkeypatch.setattr(waitevent.access, "for_conn",
                        lambda *a, **k: _Runner(time_rows=_RESTART_TIME_ROWS))
    rc = waitevent.main(["-c", "x"])
    out = capsys.readouterr().out
    assert rc == 0
    assert "该窗口累计计数倒退，数据不可用" in out and "窗口跨越了实例重启" not in out
    assert "%" not in out, "重启窗口的 markdown 输出里出现了百分号——算出来的比例是假的"


def test_lock_wait_share_produces_a_finding(monkeypatch, capsys):
    """时间模型里没有锁 —— 锁的占比来自等待事件（15% > 10% 阈值）。"""
    monkeypatch.setattr(waitevent.access, "for_conn", lambda *a, **k: _Runner())
    waitevent.main(["-c", "x", "--format", "json"])
    payload = json.loads(capsys.readouterr().out)
    assert any(f["code"] == "WAIT_LOCK_HEAVY" for f in payload["findings"])


def test_query_failure_is_reported_not_thrown(monkeypatch, capsys):
    from common.grmp.errors import QueryError

    class _Boom:
        def run(self, *a, **k):
            raise QueryError("ERROR: relation does not exist (SQLSTATE 42P01)")

    monkeypatch.setattr(waitevent.access, "for_conn", lambda *a, **k: _Boom())
    rc = waitevent.main(["-c", "x"])
    err = capsys.readouterr().err
    assert rc == 2
    assert "Traceback" not in err
    assert "SQLSTATE" in err


def test_an_idle_window_says_why_nothing_was_judged(monkeypatch, capsys):
    """空闲窗口的 markdown 里要写明「不做比例判定」—— 空的发现表会被读成「查过了没问题」。"""
    idle = [dict(r, delta_us=str(int(r["delta_us"]) // 1000)) for r in _TIME_ROWS]     # DB time 1 秒 / 小时
    monkeypatch.setattr(waitevent.access, "for_conn", lambda *a, **k: _Runner(time_rows=idle))
    assert waitevent.main(["-c", "x"]) == 0
    out = capsys.readouterr().out
    assert "本窗口几乎空闲" in out and "不做比例判定" in out
    assert "未发现越过阈值的问题" not in out, "没判就不能写成「查过了没问题」"
    monkeypatch.setattr(waitevent.access, "for_conn", lambda *a, **k: _Runner(time_rows=idle))
    waitevent.main(["-c", "x", "--format", "json"])
    assert json.loads(capsys.readouterr().out)["findings"] == []


# ---------------------------------------------------------------- 锁等待的下一步(2026-12-01 v1.5.5)
# 生产环境禁止查询 ASP 内存视图:gaussdb-lockwait 的时段回看只读落表的 gs_asp,最近还没落表的那段看不到 ——
# WAIT_LOCK_HEAVY 照旧给同一时段的 lockwait --from/--to,并写明这个缺口;主要在等的 SQL 看 topsql 的等待占比。

def _lock_finding():
    from common.finding import Finding, Severity
    return Finding("Wait Events", "WAIT_LOCK_HEAVY", Severity.WARN, "锁等待占比", "45%", ">30%", "e")


def _win(label):
    return waitevent.Window(begin=1, end=2, label=label, breakdown=None, events=[])


def test_lock_heavy_next_step_points_at_the_gs_asp_lookback_and_names_the_gap():
    text = "\n".join(waitevent._next_steps([_lock_finding()], _win("2026-11-30 18:30:05 → 2026-11-30 19:30:07")))
    assert "`gaussdb-lockwait --from '2026-11-30 18:30' --to '2026-11-30 19:30'`" in text
    assert "只读已落表的活跃会话采样" in text and "最近还没落表的那段看不到" in text
    assert "`gaussdb-topsql --from '2026-11-30 18:30' --to '2026-11-30 19:30'`" in text and "等待占比" in text


def test_lock_heavy_next_step_without_window_drops_the_time_arguments():
    text = "\n".join(waitevent._next_steps([_lock_finding()], None))
    assert "{b}" not in text and "--from" not in text
    assert "`gaussdb-lockwait`" in text and "`gaussdb-topsql`" in text


# ---------------------------------------------------------------- CPU 耗时高的下一步(1.6.1 回放评测 CPU-3)
# topsql 的 `--by self` 是 CPU + 数据 IO:读冷数据的大报表 IO 占九成也会排第一,把真正吃 CPU 的语句盖住。
# CPU 耗时高时要按纯 CPU 时间排(`--by cpu`)。

def _cpu_finding():
    from common.finding import Finding, Severity
    return Finding("DB Time", "DBTIME_CPU_HEAVY", Severity.NOTICE, "CPU 占 DB time", "60%", ">50%", "e")


def test_cpu_heavy_next_step_ranks_by_pure_cpu_time_not_self_time():
    text = "\n".join(waitevent._next_steps([_cpu_finding()], _win("2026-12-09 08:06:00 → 2026-12-09 09:06:02")))
    assert "`gaussdb-topsql --from '2026-12-09 08:06' --to '2026-12-09 09:06' --by cpu`" in text
    assert "--by self" not in text


def test_cpu_heavy_next_step_names_a_sort_key_topsql_accepts():
    import re
    src = (_ROOT / "skills" / "gaussdb-topsql" / "scripts" / "topsql.py").read_text(encoding="utf-8")
    keys = set(re.findall(r'"(\w+)"', re.search(r"^SORT_KEYS\s*=\s*\[(.*?)\]", src, re.M).group(1)))
    for code, hint in waitevent._NEXT.items():
        for by in re.findall(r"--by (\w+)", hint):
            assert by in keys, (code, by)


def test_one_missing_source_retains_measurements_without_inference(monkeypatch, capsys):
    from types import SimpleNamespace
    for missing, keep in (("waitevent.instance_time", "DataFileRead"), ("waitevent.events", "DB_TIME"),
                          ("wdr.window", "DB_TIME")):
        r = _Runner()
        r.client = SimpleNamespace(registered=lambda name: name != missing)
        monkeypatch.setattr(waitevent.access, "for_conn", lambda *a, **k: r)
        rc = waitevent.main(["-c", "x", "--begin", "1", "--end", "2"])
        out = capsys.readouterr().out
        assert rc == 0 and missing in out and keep in out
        assert "无异常" not in out and "取数不全" in out
        assert waitevent.main(["-c", "x", "--begin", "1", "--end", "2", "--format", "json"]) == 0
        payload = json.loads(capsys.readouterr().out)
        assert not payload["findings"] and payload["partial_windows"] and payload["whitelist"]["items"]


def test_unavailable_snapshot_catalog_keeps_explicit_adjacent_pair(monkeypatch, capsys):
    from types import SimpleNamespace
    r = _Runner()
    r.client = SimpleNamespace(registered=lambda name: name != "wdr.snapshots")
    monkeypatch.setattr(waitevent.access, "for_conn", lambda *a, **k: r)
    assert waitevent.main(["-c", "x", "--begin", "1", "--end", "2"]) == 0
    output = capsys.readouterr().out
    assert "wdr.snapshots" in output and "DB_TIME" in output
    assert waitevent.main(["-c", "x"]) != 0
