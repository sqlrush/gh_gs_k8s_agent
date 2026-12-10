"""WDR「各维度元凶」里 DB time 那一项:和上一窗口比,看 DB time 的上升来自谁。

评测试跑发现:窗口里耗时第一的语句被直接标成 DB time 元凶,而它的调用次数、物理读与上一窗口都一样,
DB time 上升是全体一起变慢。现在只有某条语句的增量占 DB time 增量的大头才点名。本文件的数值都是虚构的。
"""
from __future__ import annotations

import pathlib
import sys
from types import MappingProxyType

_ROOT = pathlib.Path(__file__).resolve().parents[1]
_SCRIPTS = _ROOT / "skills" / "gaussdb-wdr" / "scripts"

for _m in ("model", "thresholds", "util", "collectors", "report", "native", "snaps", "interp", "recheck",
           "finalreport", "kbrefs", "appendix", "mdreport", "render", "ansi", "wdr_culprit", "wdr_timemodel"):
    sys.modules.pop(_m, None)
sys.path.insert(0, str(_SCRIPTS))
sys.path.insert(0, str(_ROOT))

import collectors as C                                   # noqa: E402
import thresholds                                        # noqa: E402
import wdr_timemodel as T                                # noqa: E402
from common import access                                # noqa: E402
from model import Options                                # noqa: E402

S = 1_000_000
CUR, PREV = (40, 44), (36, 40)


def stmt(sid, elapsed_s, calls=100, phys=500, cpu_s=None, query="select * from t_demo where k = ?"):
    cpu = elapsed_s / 2 if cpu_s is None else cpu_s
    return {"window_status": "measured", "sid": sid, "query": query, "calls": str(calls),
            "elapsed_us": str(int(elapsed_s * S)), "cpu_us": str(int(cpu * S)), "spill_kb": "0",
            "phys_blocks": str(phys)}


class Runner:
    """wdr.top_sql 按起止快照给两个窗口的语句;上一窗口给异常时抛出。"""

    def __init__(self, cur_rows, prev_rows):
        self.rows = {CUR: cur_rows, PREV: prev_rows}
        self.windows = []

    def run(self, name, params=None):
        if name == "diag.sql_baseline_compare":
            return []
        assert name == "wdr.top_sql", name
        self.windows.append((params["b"], params["e"]))
        out = self.rows[(params["b"], params["e"])]
        if isinstance(out, Exception):
            raise out
        return out[: int(params["top"])]


def _opt(cur_db_s, prev_db_s, prev_minutes=60):
    o = Options(begin=CUR[0], end=CUR[1], top=10, thresholds=thresholds.default_thresholds())
    o.db_time_us, o.window_s = cur_db_s * S, 3600
    o.time_model = T.TimeModel(
        T.Side(CUR[0], CUR[1], 3600, MappingProxyType({"DB_TIME": cur_db_s * S})),
        T.Side(PREV[0], PREV[1], prev_minutes * 60, MappingProxyType({"DB_TIME": prev_db_s * S})))
    return o


_CODES = ("WDR_DBTIME_RISE_SOURCE", "WDR_DBTIME_BROAD_SLOWDOWN")   # 全体一起变慢单独一个码,其余判定共用一个


def _source(d):
    found = [f for f in d.findings if f.code in _CODES]
    assert len(found) <= 1
    return found[0] if found else None


def test_everyone_slowing_down_together_names_no_culprit():
    """耗时第一那条调用次数、物理读都没变,只是和大家一起变慢:不点名它。"""
    prev = [stmt("11", 200), stmt("12", 150, calls=50), stmt("13", 100, calls=30)]
    cur = [stmt("11", 300), stmt("12", 225, calls=50), stmt("13", 150, calls=30)]
    d = C.collect_topsql(Runner(cur, prev), _opt(1400, 1000))
    assert "各维度元凶 — DB time:全体一起变慢，不是单条语句造成(每秒较上一窗口 ×1.4；" in d.headline
    assert "耗时第一的 11 调用次数、物理读与上一窗口持平，单次耗时 ×1.5" in d.headline
    assert "DB time:11(" not in d.headline
    f = _source(d)
    assert f.sql_id == "" and "不要把耗时第一的语句说成元凶" in f.evidence and "snap 36→40" in f.evidence
    assert f.code == "WDR_DBTIME_BROAD_SLOWDOWN", "「给智能体的下一步」按这个码把第一步换成两窗口等待事件对比"
    assert "两窗口等待事件的次数与单次耗时" in f.evidence


def test_the_statement_whose_increase_is_the_bulk_is_named_even_when_not_first():
    prev = [stmt("21", 400), stmt("22", 50, calls=10)]
    cur = [stmt("21", 420), stmt("22", 400, calls=80)]
    d = C.collect_topsql(Runner(cur, prev), _opt(1600, 1000))
    assert "DB time:22(DB time 每秒较上一窗口 ×1.6，增量的 58% 来自它；耗时第一的 21 占 26%)" in d.headline
    assert _source(d).sql_id == "22" and _source(d).code == "WDR_DBTIME_RISE_SOURCE"


def test_the_first_statement_is_named_when_its_increase_is_the_bulk():
    prev = [stmt("31", 100, calls=10), stmt("32", 300)]
    cur = [stmt("31", 700, calls=70), stmt("32", 300)]
    d = C.collect_topsql(Runner(cur, prev), _opt(1600, 1000))
    assert "DB time:31(44%,CPU 时间/耗时 50%；DB time 每秒较上一窗口 ×1.6，增量的 100% 来自它)" in d.headline
    assert _source(d).sql_id == "31"


def test_without_a_clear_rise_the_label_is_unchanged_and_no_extra_query_is_sent():
    r = Runner([stmt("41", 300)], [stmt("41", 280)])
    d = C.collect_topsql(r, _opt(1100, 1000))
    assert "各维度元凶 — DB time:41(27%,CPU 时间/耗时 50%) ｜ " in d.headline
    assert r.windows == [CUR] and _source(d) is None


def test_rates_are_compared_per_second():
    """上一窗口只有 30 分钟:总量少一半,每秒耗时其实一样,不算上升。"""
    r = Runner([stmt("41", 300)], [stmt("41", 150)])
    d = C.collect_topsql(r, _opt(1000, 500, prev_minutes=30))
    assert "DB time:41(30%," in d.headline and r.windows == [CUR]


def test_statements_that_did_not_run_before_taking_the_bulk_are_said_so():
    prev = [stmt("51", 400)]
    cur = [stmt("51", 420)] + [stmt(str(60 + i), 60, calls=5) for i in range(10)]
    d = C.collect_topsql(Runner(cur, prev), _opt(1600, 1000))
    assert "DB time:不点名(每秒较上一窗口 ×1.6，增量的 100% 来自上一窗口没跑过的 10 条语句，没有单条占大头" in d.headline
    assert _source(d).sql_id == ""


def test_a_spread_increase_with_a_changed_first_statement_is_not_called_everyone_slowing():
    prev = [stmt("71", 200, calls=100), stmt("72", 200), stmt("73", 200)]
    cur = [stmt("71", 330, calls=200), stmt("72", 300), stmt("73", 300)]
    d = C.collect_topsql(Runner(cur, prev), _opt(1500, 1000))
    assert "DB time:不点名(每秒较上一窗口 ×1.5，增量分散，单条最多占 26%；耗时第一的 71 占 22%)" in d.headline
    assert "全体一起变慢" not in d.headline


def test_when_the_previous_statements_cannot_be_read_nobody_is_named():
    d = C.collect_topsql(Runner([stmt("81", 300)], access.QueryError("超时")), _opt(1500, 1000))
    assert "DB time:不点名(每秒较上一窗口 ×1.5，增量来自哪条语句判断不了：上一窗口的语句耗时取不到" in d.headline


def test_unmeasured_statements_that_could_hold_the_bulk_block_a_verdict():
    """还有缺完整窗口耗时的语句、末端累计够得上增量的大头:不说「全体一起变慢」。"""
    prev = [stmt("11", 200), stmt("12", 150, calls=50)]
    gap = {"window_status": "partial_endpoints", "sid": "19", "query": "q", "calls": "", "elapsed_us": "",
           "cpu_us": "", "spill_kb": "", "phys_blocks": "", "end_elapsed_us": str(900 * S)}
    cur = [stmt("11", 300), stmt("12", 225, calls=50), gap]
    d = C.collect_topsql(Runner(cur, prev), _opt(1500, 1000))
    assert "判断不了：还有缺少完整窗口耗时的语句" in d.headline and "全体一起变慢" not in d.headline


def test_a_statement_off_the_previous_capped_list_only_has_a_range():
    """上一窗口的榜取满了:不在榜上的语句只知道上一窗口不超过榜尾,够不上下界就不点名。"""
    prev = [stmt(str(900 + i), 10) for i in range(C.CHAMPION_WIDTH)]
    cur = [stmt("91", 600, calls=60)] + [stmt(str(900 + i), 10) for i in range(5)]
    d = C.collect_topsql(Runner(cur, prev), _opt(1600, 1000))
    assert "DB time:91(" in d.headline and _source(d).sql_id == "91"     # 下界 600-10 仍过半
    low = [stmt("92", 305, calls=60)] + [stmt(str(900 + i), 10) for i in range(5)]
    d2 = C.collect_topsql(Runner(low, prev), _opt(1600, 1000))
    assert "判断不了" in d2.headline and _source(d2).sql_id == ""


class BornRunner(Runner):
    """另给起点、终点快照的语句累计值:有 end_only 时按起点为零补算(wdr_newsql)。"""

    def __init__(self, cur_rows, prev_rows, snaps):
        super().__init__(cur_rows, prev_rows)
        self.snaps = snaps

    def run(self, name, params=None):
        if name == "topsql.snap_statement":
            return self.snaps[params["snap"]]
        return super().run(name, params)


def end_only(sid, end_s):
    return {"window_status": "end_only", "sid": sid, "query": "insert into t_demo_log values (?)", "calls": "",
            "elapsed_us": "", "cpu_us": "", "spill_kb": "", "phys_blocks": "", "end_elapsed_us": str(int(end_s * S))}


def snap(sid, total_s, calls=10):
    return {"unique_sql_id": sid, "query": "q", "calls": str(calls), "total_sec": "%.2f" % total_s,
            "cpu_sec": "%.2f" % (total_s / 2)}


def test_statements_new_in_the_window_did_not_run_before_even_when_the_previous_list_is_capped():
    """上一窗口的榜取满了,本来只知道「不超过榜尾」;可起点快照里都没有的语句,上一窗口必定没跑过。"""
    prev = [stmt("51", 290)] + [stmt(str(900 + i), 2) for i in range(C.CHAMPION_WIDTH - 1)]
    cur = [stmt("51", 300)] + [end_only(str(70 + i), 80) for i in range(5)]
    snaps = {CUR[0]: [snap("51", 5000)], CUR[1]: [snap("51", 5300)] + [snap(str(70 + i), 80) for i in range(5)]}
    d = C.collect_topsql(BornRunner(cur, prev, snaps), _opt(1500, 1000))
    assert ("DB time:不点名(每秒较上一窗口 ×1.5，增量的 80% 来自上一窗口没跑过的 5 条语句（其中 5 条窗口内才出现），"
            "没有单条占大头；耗时第一的 51 占 20%)") in d.headline
    assert "其中 5 条窗口内才出现" in _source(d).evidence


def test_when_the_visible_statements_do_not_explain_the_rise_it_says_so():
    """看得到的业务语句耗时都没涨:上升不在它们身上,不说「增量分散」,也不说「全体一起变慢」。"""
    prev = [stmt("71", 200), stmt("72", 200), stmt("73", 100)]
    cur = [stmt("71", 200), stmt("72", 200), stmt("73", 150)]
    d = C.collect_topsql(Runner(cur, prev), _opt(1500, 1000))
    assert "DB time:不点名(每秒较上一窗口 ×1.5，看得到的业务语句合计只占增量的 10%，上升不在这些语句上；" in d.headline
    assert "先看时间模型与等待事件" in _source(d).evidence
