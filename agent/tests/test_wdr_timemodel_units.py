"""WDR 时间模型:各项耗时与上一窗口逐项比每秒耗时,解析 + 计划占比明显上升时出发现。

评测试跑发现:collect 取了实例时间模型(waitevent.instance_time)却只用 DB time、CPU 两项,
解析、生成计划的时间暴涨在报告里一个字都没有。本文件的数值都是虚构的。
"""
from __future__ import annotations

import pathlib
import sys

_ROOT = pathlib.Path(__file__).resolve().parents[1]
_SCRIPTS = _ROOT / "skills" / "gaussdb-wdr" / "scripts"

# 与 test_wdr_dbtime_units.py 同样的做法:wdr 与别的 skill 有同名模块,先清缓存再把 wdr 的目录放最前
for _m in ("model", "thresholds", "util", "collectors", "report", "native", "snaps", "interp", "recheck",
           "finalreport", "kbrefs", "appendix", "mdreport", "render", "ansi", "wdr_timemodel"):
    sys.modules.pop(_m, None)
sys.path.insert(0, str(_SCRIPTS))
sys.path.insert(0, str(_ROOT))

import collectors as C                                   # noqa: E402
import thresholds                                        # noqa: E402
import wdr_timemodel as T                                # noqa: E402
from common import access                                # noqa: E402
from model import DimResult, Options, Severity           # noqa: E402

S = 1_000_000                                            # 1 秒 = 1e6 微秒


def _it(**seconds):
    return [{"stat_name": k, "delta_us": str(int(v * S))} for k, v in seconds.items()]


CUR = _it(DB_TIME=2000, CPU_TIME=1000, EXECUTION_TIME=1200, PARSE_TIME=300, PLAN_TIME=400,
          REWRITE_TIME=2, DATA_IO_TIME=50, NET_SEND_TIME=5)
PREV = _it(DB_TIME=1000, CPU_TIME=900, EXECUTION_TIME=900, PARSE_TIME=10, PLAN_TIME=20,
           REWRITE_TIME=2, DATA_IO_TIME=50)


class Runner:
    """instance_time 按 (b, e) 给;wdr.window 按 (begin, end) 给时长(分钟)。值都是字符串。"""

    def __init__(self, times, minutes=None, db_summary=None):
        self.times, self.minutes, self.calls = times, minutes or {}, []
        self.db_summary = db_summary

    def run(self, name, params=None):
        self.calls.append((name, dict(params or {})))
        if name == "waitevent.instance_time":
            out = self.times.get((params["b"], params["e"]))
        elif name == "wdr.window":
            dur = self.minutes.get((params["begin"], params["end"]))
            out = None if dur is None else [{"b_start": "", "e_start": "", "dur": str(dur)}]
        elif name == "wdr.db_summary":
            out = self.db_summary
        else:
            raise AssertionError("测试没给 %s 的返回值" % name)
        if isinstance(out, Exception):
            raise out
        if out is None:
            raise access.QueryError("没有这一段")
        return out


def _opt(**kw):
    o = Options(begin=120, end=124, top=10, thresholds=thresholds.default_thresholds())
    o.window_s = 3600
    for k, v in kw.items():
        setattr(o, k, v)
    return o


def _runner(prev=PREV, prev_minutes=60):
    return Runner({(120, 124): CUR, (116, 120): prev}, {(116, 120): prev_minutes})


def test_previous_window_is_the_same_number_of_snapshots_right_before():
    assert T.prev_pair(120, 124) == (116, 120)
    assert T.prev_pair(3, 7) is None and T.prev_pair(5, 5) is None


def test_footer_lists_each_item_with_its_per_second_factor():
    tm = T.collect(_runner(), _opt())
    line = T.footer_line(tm)
    assert line.startswith("时间模型（窗口内各项耗时；括号里是每秒耗时与上一窗口 snap 116→120 之比）：")
    for part in ("DB time 2000s（×2.0）", "CPU 1000s（×1.1）", "执行 1200s（×1.3）", "解析 300s（×30）",
                 "计划 400s（×20）", "改写 2.00s（×1.0）", "数据 IO 50s（×1.0）"):
        assert part in line, part
    assert line.endswith("各项有包含关系，不能相加。") and "NET" not in line


def test_factors_compare_rates_not_totals_when_windows_differ_in_length():
    """上一窗口只有 30 分钟:同样的总量,每秒耗时是本窗口的两倍。"""
    tm = T.collect(_runner(prev_minutes=30), _opt())
    assert round(T.factor(tm, "DB_TIME"), 2) == 1.0
    assert round(T.factor(tm, "PARSE_TIME"), 2) == 15.0


def test_parse_and_plan_rising_sharply_is_a_warning():
    f = T.parse_plan_finding(T.collect(_runner(), _opt()), thresholds.default_thresholds())
    assert f.code == "WDR_PARSE_PLAN_HEAVY" and f.severity == Severity.WARN
    assert f.value == "35.0%" and "≥15%" in f.threshold and "≥3 倍" in f.threshold
    assert "上一窗口 snap 116→120 占 3.0%" in f.evidence and "解析 ×30、计划 ×20" in f.evidence


def test_a_stable_parse_share_is_not_reported():
    """上一窗口占比本来就高、没明显上升:那是负载本来的样子,不报。"""
    prev = _it(DB_TIME=2000, PARSE_TIME=300, PLAN_TIME=400)
    assert T.parse_plan_finding(T.collect(_runner(prev=prev), _opt()), thresholds.default_thresholds()) is None


def test_without_a_previous_window_the_footer_says_why_and_only_a_high_share_is_noted():
    r = Runner({(120, 124): CUR, (116, 120): access.QueryError("快照已清理")}, {})
    tm = T.collect(r, _opt())
    line = T.footer_line(tm)
    assert "未与上一窗口比较：快照已清理" in line and "×" not in line and "解析 300s" in line
    f = T.parse_plan_finding(tm, thresholds.default_thresholds())
    assert f.severity == Severity.NOTICE and "没有上一窗口可比" in f.threshold


def test_a_counter_going_backwards_in_the_previous_window_is_not_compared():
    tm = T.collect(_runner(prev=_it(DB_TIME=-5, PARSE_TIME=1)), _opt())
    assert tm.prev is None and "倒退" in tm.prev_why
    assert "未与上一窗口比较" in T.footer_line(tm) and T.db_time_rates(tm) is None


def test_no_previous_window_before_the_first_snapshots():
    tm = T.collect(Runner({(2, 6): CUR}), _opt(begin=2, end=6))
    assert tm.prev is None and "起点之前" in tm.prev_why


def test_missing_items_are_shown_as_not_collected_not_zero():
    tm = T.collect(Runner({(120, 124): _it(DB_TIME=100), (116, 120): _it(DB_TIME=100)}, {(116, 120): 60}), _opt())
    line = T.footer_line(tm)
    assert "解析 未采到" in line and "DB time 100s（×1.0）" in line
    assert T.parse_plan_finding(tm, thresholds.default_thresholds()) is None


def test_annotate_returns_a_new_result_and_leaves_the_input_alone():
    d = DimResult(dimension="Load Profile", headers=["DB time(s)"], rows=[["1"]])
    tm = T.collect(_runner(), _opt())
    out = T.annotate(d, tm, thresholds.default_thresholds())
    assert out is not d and d.footer == "" and d.findings == [] and d.notes == {}
    assert out.footer.startswith("时间模型") and [f.code for f in out.findings] == ["WDR_PARSE_PLAN_HEAVY"]
    items = out.notes["time_model"]["items"]
    assert items["PARSE_TIME"] == {"seconds": 300.0, "prev_seconds": 10.0, "factor": 30.0}
    assert out.notes["time_model"]["prev_window"] == [116, 120]


def test_load_profile_carries_the_time_model_and_keeps_its_columns():
    r = Runner({(120, 124): CUR, (116, 120): PREV}, {(116, 120): 60},
               db_summary=[{"xact_commit": "10", "blks_read": "20", "blks_hit": "30"}])
    opt = _opt()
    d = C.collect_loadprofile(r, opt)
    assert d.headers[:3] == ["DB time(s)", "CPU time(s)", "CPU占DBtime%"]
    assert "解析 300s（×30）" in d.footer and "WDR_PARSE_PLAN_HEAVY" in {f.code for f in d.findings}
    assert T.db_time_rates(opt.time_model) == (2000 * S, 3600, 1000 * S, 3600)


def test_load_profile_still_reports_when_the_time_model_cannot_be_read():
    """时间模型那一步出任何错,只少表后那一行,DB time 照常。"""
    r = Runner({(120, 124): CUR, (116, 120): PREV}, {(116, 120): "不是数字"},
               db_summary=[{"xact_commit": "10", "blks_read": "20", "blks_hit": "30"}])
    opt = _opt()
    d = C.collect_loadprofile(r, opt)
    assert d.available and "DB time 2000.0s" in d.headline
    assert "未与上一窗口比较" in d.footer and opt.time_model.prev is None
