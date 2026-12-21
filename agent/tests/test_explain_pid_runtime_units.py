"""explain --pid 的会话时间(query_start / 已运行时长)与计划里「疑似缺关联条件」的通用规则。

一、--pid 出运行态计划时,只给计划不够:模型要知道这条语句跑了多久,才能判断它是不是问题的源头。
    query_start 来自已经调用的 explain.session_by_pid(白名单脚本本来就取它),不新增 SQL;
    「此刻」用数据库的钟点(已登记脚本的 now 项),不用本机时钟 —— 两边时钟可以不一致,回放环境里库里的
    钟点还整体平移到题面时刻,拿本机时钟去减会差出几小时(冒烟实测)。
    markdown 与 json 都要带上,json 只增字段(session),其他路径不出这个字段。
二、连接节点的估算行数接近(或超过)两侧输入估算行数的乘积 —— 典型的缺关联条件 / 笛卡尔积式连接。
    这时计划里的全表扫描、排序都是被放大后的结果,先提示核对关联条件,原来那些加索引的提示降级并注明
    「先排除缺关联条件」,不把模型往加索引上引。Nested Loop / Hash Join / Merge Join 同一条规则。

计划与对象名一律是通用写法(s.t_a / s.t_b / t_c),行数是随手取的整数,阈值从模块常量取。
"""
import importlib.util
import json
import math
import pathlib
import sys

import pytest

_ROOT = pathlib.Path(__file__).resolve().parents[1]
_SCRIPTS = _ROOT / "skills" / "gaussdb-explain" / "scripts"
# 同名模块(render 等)在多个 skill 下都有,先清掉别人留在 sys.modules 里的那份(同 test_explain_entry_units.py)
for _m in ("render", "audit", "baseline", "model", "rules", "thresholds", "util", "report",
           "joinrows", "runsession"):
    sys.modules.pop(_m, None)
sys.path.insert(0, str(_SCRIPTS))
sys.path.insert(0, str(_ROOT))


def _load():
    spec = importlib.util.spec_from_file_location("explain_pid_runtime_for_test", _SCRIPTS / "explain.py")
    mod = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = mod
    spec.loader.exec_module(mod)
    return mod


explain_mod = _load()
from common import dbclock  # noqa: E402
from common import kernel_funcs as kf  # noqa: E402


@pytest.fixture(autouse=True)
def _no_profile_clock(monkeypatch):
    """默认:环境档案里没有库钟点偏移(dbclock 退回本机时间),走查库那条路;不读本机真实的档案。"""
    monkeypatch.setattr(dbclock, "profile_for", lambda instance=None: None)

GAUSS_VER = "(GaussDB Kernel V500R002C10 build 1) compiled at 2025"
OG_VER = "(openGauss-lite 5.0.3 build 1) compiled at 2024"
PID = 4321


def _plan(*lines):
    return "\n".join(lines)


# ---------------------------------------------------------------- 通用计划样例(PostgreSQL TEXT 树形缩进)

HASH_CROSS = _plan(
    "Hash Join  (cost=1500.00..12500000.00 rows=1000000000 width=16)",
    "  Hash Cond: (a.c1 = b.c1)",
    "  ->  Seq Scan on t_a a  (cost=0.00..700.00 rows=20000 width=8)",
    "        Filter: (c2 > 0)",
    "  ->  Hash  (cost=900.00..900.00 rows=50000 width=8)",
    "        ->  Seq Scan on t_b b  (cost=0.00..900.00 rows=50000 width=8)",
)
NESTLOOP_CROSS = _plan(
    "Nested Loop  (cost=0.00..9000000.00 rows=200000000 width=16)",
    "  Join Filter: (a.c2 > b.c2)",
    "  ->  Seq Scan on t_a a  (cost=0.00..700.00 rows=20000 width=8)",
    "  ->  Materialize  (cost=0.00..300.00 rows=30000 width=8)",
    "        ->  Seq Scan on t_b b  (cost=0.00..250.00 rows=30000 width=8)",
)
MERGE_CROSS = _plan(
    "Merge Join  (cost=5000.00..8000000.00 rows=400000000 width=16)",
    "  Merge Cond: (a.c3 = b.c3)",
    "  ->  Sort  (cost=2000.00..2050.00 rows=20000 width=8)",
    "        Sort Key: a.c3",
    "        ->  Seq Scan on t_a a  (cost=0.00..700.00 rows=20000 width=8)",
    "  ->  Sort  (cost=3000.00..3075.00 rows=30000 width=8)",
    "        Sort Key: b.c3",
    "        ->  Seq Scan on t_b b  (cost=0.00..250.00 rows=30000 width=8)",
)
HASH_NORMAL = _plan(
    "Hash Join  (cost=1500.00..3200.00 rows=20000 width=16)",
    "  Hash Cond: (a.c1 = b.c1)",
    "  ->  Seq Scan on t_a a  (cost=0.00..700.00 rows=20000 width=8)",
    "  ->  Hash  (cost=900.00..900.00 rows=50000 width=8)",
    "        ->  Seq Scan on t_b b  (cost=0.00..900.00 rows=50000 width=8)",
)
NESTLOOP_ONE_ROW_SIDE = _plan(          # 大表连一行的小表:乘积比例天然是 100%,这是正常连接
    "Nested Loop  (cost=0.00..900000.00 rows=50000000 width=16)",
    "  ->  Seq Scan on t_a a  (cost=0.00..800000.00 rows=50000000 width=8)",
    "  ->  Materialize  (cost=0.00..1.01 rows=1 width=8)",
    "        ->  Seq Scan on t_b b  (cost=0.00..1.01 rows=1 width=8)",
)
NESTLOOP_SMALL = _plan(                 # 两张小表互连:就算是笛卡尔积也无关紧要
    "Nested Loop  (cost=0.00..200.00 rows=10000 width=16)",
    "  ->  Seq Scan on t_a a  (cost=0.00..2.00 rows=100 width=8)",
    "  ->  Materialize  (cost=0.00..2.50 rows=100 width=8)",
    "        ->  Seq Scan on t_b b  (cost=0.00..2.00 rows=100 width=8)",
)
NESTLOOP_INDEX = _plan(                 # 参数化内侧索引扫描:每次循环 1 行
    "Nested Loop  (cost=0.43..90000.00 rows=20000 width=16)",
    "  ->  Seq Scan on t_a a  (cost=0.00..700.00 rows=20000 width=8)",
    "  ->  Index Scan using t_b_pkey on t_b b  (cost=0.43..4.45 rows=1 width=8)",
    "        Index Cond: (c1 = a.c1)",
)
NESTED_JOINS = _plan(                   # 外层 Nested Loop 是笛卡尔积式,内层 Hash Join 正常
    " Nested Loop  (cost=1500.00..9500000.00 rows=600000000 width=24)",
    "   ->  Hash Join  (cost=1500.00..3200.00 rows=20000 width=16)",
    "         Hash Cond: (a.c1 = c.c1)",
    "         ->  Seq Scan on t_a a  (cost=0.00..700.00 rows=20000 width=8)",
    "         ->  Hash  (cost=900.00..900.00 rows=50000 width=8)",
    "               ->  Seq Scan on t_c c  (cost=0.00..900.00 rows=50000 width=8)",
    "   ->  Materialize  (cost=0.00..300.00 rows=30000 width=8)",
    "         ->  Seq Scan on t_b b  (cost=0.00..250.00 rows=30000 width=8)",
)

INDEX_WORDS = ("consider an index", "index matching order by", "index on the join key")


def _kinds(findings):
    return [f.kind for f in findings]


def _two_way(join_rows, outer, inner, node="Hash Join"):
    return _plan(f"{node}  (cost=1.00..2.00 rows={join_rows:.0f} width=16)",
                 f"  ->  Seq Scan on t_a a  (cost=0.00..1.00 rows={outer:.0f} width=8)",
                 f"  ->  Hash  (cost=1.00..1.00 rows={inner:.0f} width=8)",
                 f"        ->  Seq Scan on t_b b  (cost=0.00..1.00 rows={inner:.0f} width=8)")


# ---------------------------------------------------------------- 二、疑似缺关联条件

@pytest.mark.parametrize("plan,join_node", [
    (HASH_CROSS, "Hash Join"), (NESTLOOP_CROSS, "Nested Loop"), (MERGE_CROSS, "Merge Join")],
    ids=["hash", "nestloop", "merge"])
def test_join_rows_near_input_product_is_flagged_for_every_join_kind(plan, join_node):
    findings = explain_mod.scan_plan(plan)
    cross = [f for f in findings if f.kind == "cross_join_suspect"]
    assert len(cross) == 1, _kinds(findings)
    f = cross[0]
    assert f.severity == "warn"
    assert f.detail.startswith(join_node)
    assert "疑似缺关联条件" in f.advice and "笛卡尔积" in f.advice
    assert "Hash Cond" in f.advice and "Join Filter" in f.advice


@pytest.mark.parametrize("plan", [HASH_CROSS, NESTLOOP_CROSS, MERGE_CROSS], ids=["hash", "nestloop", "merge"])
def test_cross_join_comes_first_and_index_advice_is_deferred(plan):
    findings = explain_mod.scan_plan(plan)
    assert findings[0].kind == "cross_join_suspect"
    rest = findings[1:]
    assert rest, "原来的全表扫描等提示仍保留,只是降级"
    for f in rest:
        assert f.severity == "info", f
        assert "先排除缺关联条件" in f.advice, f
        assert not any(w in f.advice.lower() for w in INDEX_WORDS), f


def test_detail_names_the_join_line_and_both_input_estimates():
    f = next(f for f in explain_mod.scan_plan(NESTLOOP_CROSS) if f.kind == "cross_join_suspect")
    assert "200000000" in f.detail.replace(",", "")
    assert "20000" in f.detail.replace(",", "") and "30000" in f.detail.replace(",", "")


@pytest.mark.parametrize("plan", [HASH_NORMAL, NESTLOOP_ONE_ROW_SIDE, NESTLOOP_SMALL, NESTLOOP_INDEX],
                         ids=["selective", "one_row_side", "small", "param_index"])
def test_ordinary_joins_are_not_flagged_and_keep_their_advice(plan):
    findings = explain_mod.scan_plan(plan)
    assert "cross_join_suspect" not in _kinds(findings)
    seq = [f for f in findings if f.kind == "seq_scan"]
    assert seq and all(f.severity == "warn" and "index" in f.advice.lower() for f in seq)
    assert not any("先排除缺关联条件" in f.advice for f in findings)


def test_only_the_offending_join_is_flagged_in_a_multi_join_plan():
    cross = [f for f in explain_mod.scan_plan(NESTED_JOINS) if f.kind == "cross_join_suspect"]
    assert len(cross) == 1 and cross[0].detail.startswith("Nested Loop")


def _side_for_thresholds(jr):
    """两侧相等时同时满足乘积下限与「明显多于较大一侧」的边长。"""
    by_product = math.isqrt(int(jr.CROSS_JOIN_MIN_PRODUCT)) + 1
    by_growth = math.ceil(jr.CROSS_JOIN_MIN_GROWTH / jr.CROSS_JOIN_RATIO) + 1
    return max(by_product, by_growth)


def test_ratio_threshold_is_a_named_constant_with_a_sharp_boundary():
    jr = explain_mod.joinrows
    side = _side_for_thresholds(jr)
    product = side * side
    at = math.ceil(product * jr.CROSS_JOIN_RATIO)
    assert "cross_join_suspect" in _kinds(explain_mod.scan_plan(_two_way(at, side, side)))
    assert "cross_join_suspect" not in _kinds(explain_mod.scan_plan(_two_way(at - 2, side, side)))


def test_product_floor_is_a_named_constant():
    jr = explain_mod.joinrows
    side = _side_for_thresholds(jr)
    outer = (int(jr.CROSS_JOIN_MIN_PRODUCT) - 1) // side
    assert outer * side < jr.CROSS_JOIN_MIN_PRODUCT
    small = _two_way(outer * side, outer, side)
    assert "cross_join_suspect" not in _kinds(explain_mod.scan_plan(small))


def test_growth_guard_skips_a_tiny_side():
    """一侧只有寥寥几行时乘积比例天然很高:结果没有明显多于较大一侧,不报。"""
    jr = explain_mod.joinrows
    big = int(jr.CROSS_JOIN_MIN_PRODUCT)
    tiny = int(jr.CROSS_JOIN_MIN_GROWTH) - 1
    assert "cross_join_suspect" not in _kinds(explain_mod.scan_plan(_two_way(big * tiny, big, tiny)))
    enough = int(jr.CROSS_JOIN_MIN_GROWTH)
    assert "cross_join_suspect" in _kinds(explain_mod.scan_plan(_two_way(big * enough, big, enough)))


def test_variants_and_vector_prefix_are_join_nodes():
    for node in ("Hash Left Join", "Nested Loop Left Join", "Merge Full Join", "Vector Hash Join"):
        assert "cross_join_suspect" in _kinds(explain_mod.scan_plan(_two_way(1000000000, 20000, 50000, node))), node


def test_semi_join_is_never_flagged():
    assert "cross_join_suspect" not in _kinds(
        explain_mod.scan_plan(_two_way(20000, 20000, 50000, "Hash Semi Join")))


def test_unparsable_or_flat_plans_do_not_crash():
    for plan in ("", "Result  (cost=0.00..0.01 rows=1 width=4)", "Hash Join\n  ->  Seq Scan on t_a"):
        assert "cross_join_suspect" not in _kinds(explain_mod.scan_plan(plan))


# ---------------------------------------------------------------- 一、--pid 的会话时间

DB_NOW = "2026-01-01 11:02:05"                       # 数据库此刻(to_char(now()) 的写法,无时区)
QS_TZ8 = "2026-01-01 10:00:00.250000+08:00"          # 3724.75 秒前 → 取整 3724


class _KernelRunner:
    """按脚本名分发:probe 行 / 运行态计划 / 会话查询 / 库钟点 / EXPLAIN 模板。"""

    def __init__(self, version, explain_args=None, plan=HASH_NORMAL, query_start="", db_now=DB_NOW, clock_fails=False):
        self.version, self.explain_args, self.plan = version, explain_args, plan
        self.query_start, self.db_now, self.clock_fails = query_start, db_now, clock_fails
        self.calls = []

    def run(self, script, values=None):
        self.calls.append(script)
        if script == kf.PROBE_SCRIPT:
            rows = [{"item": "version", "detail": self.version}]
            if self.explain_args is not None:
                rows.append({"item": "func:gs_get_explain", "detail": self.explain_args})
            return rows
        if script in (kf.RUNTIME_PLAN_SCRIPT, kf.RUNTIME_PLAN_INT4_SCRIPT):
            return [{"plan": ln} for ln in self.plan.split("\n")]
        if script == kf.SESSION_BY_PID_SCRIPT:
            return [{"pid": str(values["pid"]), "unique_sql_id": "1", "query": "SELECT a.c1 FROM s.t_a a, s.t_b b",
                     "query_start": self.query_start, "state": "active"}]
        if script == explain_mod.runsession.CLOCK_SCRIPT:
            if self.clock_fails:
                raise explain_mod.access.QueryError("permission denied")
            return [{"item": "now", "value": self.db_now}, {"item": "postmaster_start", "value": "2025-12-01 00:00:00"}]
        return [{"QUERY PLAN": ln} for ln in self.plan.split("\n")]


def _run(monkeypatch, capsys, runner, *extra):
    monkeypatch.setattr(explain_mod.access, "for_conn", lambda *a, **k: runner)
    assert explain_mod.main(["--pid", str(PID), *extra]) == 0
    return capsys.readouterr().out


def test_runtime_plan_markdown_shows_query_start_and_running_time(monkeypatch, capsys):
    out = _run(monkeypatch, capsys, _KernelRunner(GAUSS_VER, "bigint", query_start=QS_TZ8))
    assert "运行态" in out
    assert QS_TZ8 in out and "query_start" in out
    assert "已运行 1 小时 2 分 4 秒" in out and "数据库此刻时间" in out


def test_runtime_plan_json_has_a_session_block(monkeypatch, capsys):
    data = json.loads(_run(monkeypatch, capsys, _KernelRunner(GAUSS_VER, "bigint", query_start=QS_TZ8),
                           "--format", "json"))
    assert data["session"] == dict(pid=PID, query_start=QS_TZ8, db_now=DB_NOW, running_seconds=3724,
                                   running_text="1 小时 2 分 4 秒",
                                   running_note=explain_mod.runsession.RUNNING_NOTE,
                                   sql_id="1")                 # 当前语句的 unique_sql_id(v1.7.3 rc6,记账对象用)


def test_running_time_uses_the_database_clock_not_the_local_one(monkeypatch, capsys):
    """库钟点与本机时钟差多少都不影响:只拿库里的两个时刻相减。"""
    r = _KernelRunner(GAUSS_VER, "bigint", query_start="2001-02-03 04:05:06+08:00", db_now="2001-02-03 04:15:06")
    data = json.loads(_run(monkeypatch, capsys, r, "--format", "json"))
    assert data["session"]["running_seconds"] == 600


def test_estimate_fallback_path_also_carries_the_session(monkeypatch, capsys):
    data = json.loads(_run(monkeypatch, capsys, _KernelRunner(OG_VER, None, query_start=QS_TZ8), "--format", "json"))
    assert "估算" in data["source"]
    assert data["session"]["query_start"] == QS_TZ8 and data["session"]["running_seconds"] == 3724


def test_missing_query_start_is_said_not_guessed_and_skips_the_clock(monkeypatch, capsys):
    r = _KernelRunner(GAUSS_VER, "bigint", query_start="")
    out = _run(monkeypatch, capsys, r)
    assert "query_start" in out and "已运行" not in out
    assert explain_mod.runsession.CLOCK_SCRIPT not in r.calls
    data = json.loads(_run(monkeypatch, capsys, r, "--format", "json"))
    assert data["session"]["running_seconds"] is None and data["session"]["query_start"] == ""


def test_clock_unavailable_gives_query_start_without_a_number(monkeypatch, capsys):
    r = _KernelRunner(GAUSS_VER, "bigint", query_start=QS_TZ8, clock_fails=True)
    out = _run(monkeypatch, capsys, r)
    assert QS_TZ8 in out and "已运行" not in out and "数据库此刻时间没取到" in out
    assert "Runtime" in out or "Hash Join" in out                      # 计划照常给出


def test_profile_clock_offset_is_used_without_calling_the_database(monkeypatch, capsys):
    """登录建档时测得了库钟点偏移(common/dbclock):按它推算库此刻,不再多调一次 health.live_counters。"""
    import datetime as dt
    from common.env_profile.schema import DbClock
    profile = type("P", (), {"db_clock": DbClock(offset_min=8 * 60, measured_utc="2001-02-02T00:00:00Z")})()
    monkeypatch.setattr(dbclock, "profile_for", lambda instance=None: profile)
    monkeypatch.setattr(dbclock, "utc_now", lambda: dt.datetime(2001, 2, 2, 20, 15, 6))      # 库此刻 = 02-03 04:15:06
    r = _KernelRunner(GAUSS_VER, "bigint", query_start="2001-02-03 04:05:06+08:00", db_now="1999-01-01 00:00:00")
    data = json.loads(_run(monkeypatch, capsys, r, "--format", "json"))
    assert data["session"]["running_seconds"] == 600 and data["session"]["db_now"] == "2001-02-03 04:15:06"
    assert explain_mod.runsession.CLOCK_SCRIPT not in r.calls


def test_no_profile_offset_falls_back_to_the_clock_script(monkeypatch, capsys):
    r = _KernelRunner(GAUSS_VER, "bigint", query_start="2001-02-03 04:05:06+08:00", db_now="2001-02-03 04:15:06")
    data = json.loads(_run(monkeypatch, capsys, r, "--format", "json"))
    assert data["session"]["running_seconds"] == 600 and explain_mod.runsession.CLOCK_SCRIPT in r.calls


def test_non_pid_paths_have_no_session_field(monkeypatch, capsys):
    import io
    r = _KernelRunner(OG_VER)
    monkeypatch.setattr(explain_mod.access, "for_conn", lambda *a, **k: r)
    monkeypatch.setattr(sys, "stdin", io.StringIO("SELECT 1"))
    assert explain_mod.main(["--sql-stdin", "--format", "json"]) == 0
    assert "session" not in json.loads(capsys.readouterr().out)
    assert explain_mod.runsession.CLOCK_SCRIPT not in r.calls


def test_runtime_cross_join_plan_end_to_end_does_not_point_at_indexes(monkeypatch, capsys):
    out = _run(monkeypatch, capsys, _KernelRunner(GAUSS_VER, "bigint", plan=HASH_CROSS, query_start=QS_TZ8))
    findings = out.split("## Findings", 1)[1]
    assert findings.strip().startswith("- **[warn] cross_join_suspect**")
    assert "疑似缺关联条件" in findings and "先排除缺关联条件" in findings
    assert not any(w in findings.lower() for w in INDEX_WORDS)


# ---------------------------------------------------------------- 时长换算(只用库里的两个时刻)

@pytest.mark.parametrize("qs,now,secs", [
    ("2026-01-01 10:00:00+08:00", "2026-01-01 10:30:00", 1800),            # 库钟点无时区:同一会话时区的墙上时间
    ("2026-01-01 10:00:00+08", "2026-01-01 10:30:00", 1800),
    ("2026-01-01 10:00:00.250000+08:00", "2026-01-01 10:30:00", 1799),
    ("2026-01-01 02:00:00+00:00", "2026-01-01 02:30:00", 1800),
    ("2026-01-01 10:00:00+08:00", "2026-01-01 02:30:00+00:00", 1800),      # 两边都带时区:按绝对时刻
    ("2026-01-01 23:50:00+08:00", "2026-01-02 00:10:00", 1200),            # 跨日
])
def test_elapsed_seconds(qs, now, secs):
    assert explain_mod.runsession.elapsed_seconds(qs, now) == secs


@pytest.mark.parametrize("qs,now", [
    ("", "2026-01-01 10:30:00"), ("2026-01-01 10:00:00+08:00", ""),
    ("not a time", "2026-01-01 10:30:00"), ("2026-01-01 11:00:00+08:00", "2026-01-01 10:30:00")])
def test_elapsed_seconds_unknown_or_negative_is_none(qs, now):
    assert explain_mod.runsession.elapsed_seconds(qs, now) is None


@pytest.mark.parametrize("secs,text", [
    (0, "0 秒"), (59, "59 秒"), (125, "2 分 5 秒"), (3600, "1 小时"),
    (3725, "1 小时 2 分 5 秒"), (90061, "1 天 1 小时 1 分 1 秒")])
def test_span_text(secs, text):
    assert explain_mod.runsession.span_text(secs) == text
