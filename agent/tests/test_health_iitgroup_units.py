"""体检:事务中空闲的会话按语句归并(v1.7.2,skills/gaussdb-health/scripts/iitgroup.py)。

  · 语句形状:字符串与数字常量换成 ?、空白压成一个;常量不进报告,同一形状不按取值拆散;
  · 归并:只看事务中空闲的行,会话数多的在前,前几类之外并成「其余 N 类语句」一行;
  · 个数:标题、表内计数、截断说明说同一件事。取满了行数上限、取到的仍少于总数才是截断(带 cut);没取满时取到的
    与连接状态数出的差额(多或少)是两次取数之间状态变了,标题如实写两个数,不当截断;
  · 体检默认路径:只在长事务维度带 cut(事务中空闲明细不全)时再取一次大上限的明细,新维度紧跟在长事务维度后面;
    取数报错照旧不出;
  · 截断说明与归并一致:归并没有截断时,长事务维度的截断说明指向归并那一维,不再指去白名单取全量(报告与 record 同一句);
    真截断时两维各带截断说明,说法照旧;
  · record:新维度的概况一条写着前几类语句与会话数,合计行只作说明;
  · 开始时刻:每类给最早 / 最近一条事务多久前开始和近 10 分钟新开几个,标题每类写「近 10 分钟还新开 N 个」或
    「近 10 分钟没有新开」,不说「在增长」;取不到开始时刻时三列写「取不到」、标题不带时间。
"""
import pathlib
import sys

_ROOT = pathlib.Path(__file__).resolve().parents[1]
_SCRIPTS = _ROOT / "skills" / "gaussdb-health" / "scripts"
# health 与别的技能有同名模块:按 health 的文件名全部清掉再载入
for _m in [p.stem for p in _SCRIPTS.glob("*.py")]:
    sys.modules.pop(_m, None)
sys.path.insert(0, str(_SCRIPTS))
sys.path.insert(0, str(_ROOT))

import health  # noqa: E402
import iitgroup  # noqa: E402
import report  # noqa: E402
from model import DIM_CONN, DIM_IIT_SQL, DIM_XACT, DimResult  # noqa: E402
from thresholds import default_thresholds  # noqa: E402

from common import skillrecord  # noqa: E402
from common.skillrecord.base import CUT_METRIC  # noqa: E402
from common.wl import cuthint  # noqa: E402

ACCESS = health.collectors.access          # 采集器载入时拿到的那个模块(异常类要对得上)
UPDATE = "UPDATE t_a SET status = 'x' WHERE id = 42"
SELECT = "select * from t_b where k = 7  for update"


def _iit(i, query, idle=100.0, user="u1"):
    return {"pid": str(i), "usename": user, "state": "idle in transaction", "waiting": "f",
            "xact_age_s": str(idle + 10), "state_age_s": str(idle), "query": query}


def _active(i):
    return {"pid": str(500 + i), "usename": "u9", "state": "active", "waiting": "f",
            "xact_age_s": "5", "state_age_s": "5", "query": "select 1"}


def test_shapes_hide_constants_and_merge_the_same_statement():
    assert iitgroup.shape(UPDATE) == "UPDATE t_a SET status = ? WHERE id = ?"
    assert iitgroup.shape("UPDATE t_a SET status = 'it''s' WHERE id = -3") == iitgroup.shape(UPDATE)
    assert iitgroup.shape(SELECT) == "select * from t_b where k = ? for update"
    assert iitgroup.shape("select c1, t2.c3 from t2") == "select c1, t2.c3 from t2", "列名里的数字不动"
    assert iitgroup.shape("  ") == "（无语句文本）"


def test_groups_and_dimension_with_rollup_and_cut():
    rows = ([_iit(i, UPDATE.replace("42", str(i)), idle=100 + i) for i in range(6)]
            + [_iit(10 + i, SELECT, idle=50, user="u2") for i in range(3)]
            + [_iit(20 + i, "select %d from t_c%d" % (i, i)) for i in range(6)] + [_active(1)])
    gs = iitgroup.groups(rows)
    assert [g["count"] for g in gs[:2]] == [6, 3] and gs[0]["max_idle"] == 105 and gs[1]["users"] == ["u2"]
    d = iitgroup.build(rows, 40, limit=len(rows))          # 取满了行数上限:真截断
    assert d.dimension == DIM_IIT_SQL and d.headers == iitgroup.HEADERS
    assert d.rows[0][:3] == ["UPDATE t_a SET status = ? WHERE id = ?", "6", "105"]
    assert d.rows[-1][0] == "其余 3 类语句" and d.rows[-1][1] == "3" and len(d.rows) == iitgroup.SHOWN + 1
    assert d.headline.startswith("事务中空闲会话共 40 个，取到 15 个，按语句归并 8 类：`UPDATE t_a SET status = ? WHERE id = ?` 这类会话有 6 个")
    assert d.cut == {"shown": 15, "total": 40, "what": iitgroup.WHAT}
    assert iitgroup.build(rows, 15).cut == {} and "取到" not in iitgroup.build(rows, 15).headline
    assert iitgroup.build([_active(1)], 3) is None


def _counted(d):
    """表内各类的会话数之和(含「其余 N 类语句」那一行)。"""
    return sum(int(row[1]) for row in d.rows)


def _shape_rows(n_update, n_select):
    return [_iit(i, UPDATE) for i in range(n_update)] + [_iit(500 + i, SELECT) for i in range(n_select)]


def test_more_fetched_than_counted_is_said_as_is_not_as_a_total():
    """归并时取到 95 个、连接状态数出 91 个:标题写取到的 95 与表内合计一致,如实写出差额的来由,不当截断。"""
    d = iitgroup.build(_shape_rows(63, 32), 91)
    assert _counted(d) == 95 and "共 91 个" not in d.headline
    assert d.headline.startswith("事务中空闲会话归并时取到 95 个（连接状态里数出的是 91 个：两次不是同一时刻取的，"
                                 "其间会话状态有变化），按语句归并 2 类")
    assert d.cut == {} and cuthint.note_of(d.cut, env={"GSDB_WL_MODE": "full"}) == ""


def test_fewer_fetched_without_hitting_the_limit_is_not_a_cut(monkeypatch):
    """只取到 60 个、没取满上限:差额是两次取数之间状态变了,不说「明细只列前 60 条」、不指白名单取全量。"""
    monkeypatch.setenv("GSDB_WL_MODE", "full")
    d = iitgroup.build(_shape_rows(40, 20), 91)
    assert _counted(d) == 60 and d.cut == {}
    assert "归并时取到 60 个（连接状态里数出的是 91 个" in d.headline and "共 91 个" not in d.headline
    text = report._dim_text(d)
    assert "明细只列前" not in text and "白名单" not in text
    capped = iitgroup.build(_shape_rows(40, 20), 91, limit=60)
    assert _counted(capped) == 60 and capped.headline.startswith("事务中空闲会话共 91 个，取到 60 个")
    assert capped.cut == {"shown": 60, "total": 91, "what": iitgroup.WHAT}, "取满了上限才是截断"


def test_scope_says_one_thing_in_every_case():
    assert iitgroup.scope(37, 37, False) == ("共 37 个", {}) and iitgroup.scope(37, 37, True) == ("共 37 个", {})
    assert iitgroup.scope(95, 91, True)[1] == {}, "取满了上限、取到的却更多:也是状态变了,不是截断"
    assert iitgroup.scope(5, 0, False) == ("共 5 个", {}), "总数不明时只说取到的"


def test_a_drifted_grouping_still_points_the_xact_note_at_it(monkeypatch):
    """体检路径:连接状态数出 50 个,归并时(没取满上限)只取到 37 个 —— 不当截断,长事务的截断说明指向归并那一维。"""
    monkeypatch.setenv("GSDB_WL_MODE", "full")
    tables = _tables()
    tables["health.conn_states"] = [{"state": "idle in transaction", "cnt": "50"}]
    ev = health.collect_local(_Runner(tables), ["xact", "conn"], [], 10, default_thresholds())
    xact, grouped = (next(d for d in ev.dims if d.dimension == n) for n in (DIM_XACT, DIM_IIT_SQL))
    assert grouped.cut == {} and _counted(grouped) == 37 and "归并时取到 37 个（连接状态里数出的是 50 个" in grouped.headline
    assert xact.cut.get("see") == DIM_IIT_SQL
    assert "明细只列前 7 条（共 50 条）；全量分布见" in report._dim_text(xact) and "白名单" not in report._dim_text(xact)


class _Runner:
    def __init__(self, tables, fail=()):
        self.tables, self.fail, self.calls = tables, set(fail), []

    def run(self, name, params=None):
        self.calls.append((name, dict(params or {})))
        if name in self.fail or name not in self.tables:
            raise ACCESS.QueryError("脚本 %s 未登记" % name)
        got = self.tables[name]
        return [dict(r) for r in (got(params or {}) if callable(got) else got)]


def _tables():
    oldest = [_iit(i, SELECT, idle=900 - i) for i in range(7)] + [_active(i) for i in range(3)]
    many = oldest + [_iit(100 + i, UPDATE.replace("42", str(i))) for i in range(30)]
    return {"health.conn_states": [{"state": "idle in transaction", "cnt": "37"}, {"state": "active", "cnt": "4"}],
            "health.long_xact": lambda p: many[:int(p.get("limit") or 10)]}


def test_collect_local_adds_the_grouping_right_after_the_xact_dimension():
    runner = _Runner(_tables())
    ev = health.collect_local(runner, ["xact", "conn"], [], 10, default_thresholds())
    names = [d.dimension for d in ev.dims]
    assert names.index(DIM_IIT_SQL) == names.index(DIM_XACT) + 1
    grouped = ev.dims[names.index(DIM_IIT_SQL)]
    assert grouped.rows[0][:2] == ["UPDATE t_a SET status = ? WHERE id = ?", "30"] and grouped.rows[1][1] == "7"
    assert ("health.long_xact", {"limit": iitgroup.FETCH_LIMIT}) in runner.calls
    assert grouped.cut == {}, "取全了:不再标截断"


SEE_NOTE = "事务中空闲会话：明细只列前 7 条（共 37 条）；全量分布见「%s」" % DIM_IIT_SQL


def test_a_complete_grouping_turns_the_cut_note_to_point_at_it(monkeypatch):
    """归并取全了(37 个都取到):长事务维度的截断说明指向归并那一维;白名单能执行时也不再指去取全量。报告与 record 同一句。"""
    monkeypatch.setenv("GSDB_WL_MODE", "full")
    ev = health.collect_local(_Runner(_tables()), ["xact", "conn"], [], 10, default_thresholds())
    xact = next(d for d in ev.dims if d.dimension == DIM_XACT)
    assert xact.cut == {"shown": 7, "total": 37, "what": health.listcut.XACT_WHAT, "see": DIM_IIT_SQL}
    text = report._dim_text(xact)
    assert SEE_NOTE in text and "白名单" not in text
    payload = {"checked_at": "2026-12-17 10:00:00", "dims": [d.to_dict() for d in ev.dims], "findings": []}
    notes = [i["value"] for i in skillrecord.convert("gaussdb-health", payload) if i["metric"] == CUT_METRIC]
    assert notes == [SEE_NOTE]


def test_a_capped_grouping_keeps_both_notes_pointing_the_same_way(monkeypatch):
    """归并取满了行数上限也没取全(连接维度数出 50 个,上限 40 行里取到 37 个):两维各带截断说明,都指白名单取全量。"""
    monkeypatch.setenv("GSDB_WL_MODE", "full")
    monkeypatch.setattr(iitgroup, "FETCH_LIMIT", 40)
    tables = _tables()
    tables["health.conn_states"] = [{"state": "idle in transaction", "cnt": "50"}]
    ev = health.collect_local(_Runner(tables), ["xact", "conn"], [], 10, default_thresholds())
    xact, grouped = (next(d for d in ev.dims if d.dimension == n) for n in (DIM_XACT, DIM_IIT_SQL))
    assert "see" not in xact.cut and grouped.cut == {"shown": 37, "total": 50, "what": iitgroup.WHAT}
    assert _counted(grouped) == 37 and grouped.headline.startswith("事务中空闲会话共 50 个，取到 37 个")
    for d in (xact, grouped):
        assert cuthint.TAIL in report._dim_text(d) and "全量分布见" not in report._dim_text(d)


def test_pointed_returns_a_new_dimension_and_leaves_the_input_alone():
    xact = DimResult(dimension=DIM_XACT, rows=[["1"]], cut={"shown": 1, "total": 3, "what": "x"})
    full = iitgroup.build([_iit(i, UPDATE) for i in range(3)], 3)
    part = iitgroup.build([_iit(i, UPDATE) for i in range(2)], 3, limit=2)
    assert iitgroup.pointed(xact, full).cut["see"] == DIM_IIT_SQL and "see" not in xact.cut
    assert iitgroup.pointed(xact, part) is xact
    assert cuthint.note(1, 3, "x", env={"GSDB_WL_MODE": "off"}, see="Y") == "x：明细只列前 1 条（共 3 条）；全量分布见「Y」"
    assert cuthint.note(3, 3, see="Y") == "", "没截断就不说"


def test_no_extra_fetch_without_a_cut_and_errors_leave_the_report_as_before():
    tables = _tables()
    tables["health.conn_states"] = [{"state": "idle in transaction", "cnt": "7"}]
    runner = _Runner(tables)
    ev = health.collect_local(runner, ["xact", "conn"], [], 10, default_thresholds())
    assert DIM_IIT_SQL not in [d.dimension for d in ev.dims]
    assert all(params.get("limit") != iitgroup.FETCH_LIMIT for _n, params in runner.calls)
    xact = DimResult(dimension=DIM_XACT, rows=[["1"]], cut={"shown": 1, "total": 9, "what": "x"})
    conn = DimResult(dimension=DIM_CONN)
    failing = _Runner({}, fail={"health.long_xact"})
    assert iitgroup.with_grouping(failing, [conn, xact]) == [conn, xact]


def test_record_reads_the_grouping_headline():
    rows = [_iit(i, UPDATE) for i in range(4)] + [_iit(9, SELECT)]
    d = iitgroup.build(rows, 5)
    payload = {"checked_at": "2026-12-17 10:00:00", "dims": [d.to_dict()], "findings": []}
    items = skillrecord.convert("gaussdb-health", payload)
    heads = [i for i in items if i["metric"] == "概况"]
    assert heads and "按语句归并 2 类" in heads[0]["value"] and "` 这类会话有 4 个（" in heads[0]["value"]


# ---------------------------------------------------------------- 开始时刻(v1.7.2):老的一拨与还在新开的一拨分得开

def _aged(i, query, age, idle=30.0):
    return {**_iit(i, query, idle=idle), "xact_age_s": str(age)}


def _two_waves():
    old = [_aged(i, SELECT, 7200 - i * 60) for i in range(10)]                  # 两小时前那一拨,早已不再新开
    new = [_aged(100 + i, UPDATE, 30 + i * 40) for i in range(14)]            # 30 秒到 9 分多钟前陆续新开
    return old + new


def test_each_statement_gets_oldest_newest_and_recent_starts():
    d = iitgroup.build(_two_waves(), 24)
    assert d.headers[-3:] == ["最早一条事务开始于", "最近一条事务开始于", "近10分钟新开"]
    by_shape = {r[0]: r for r in d.rows}
    upd, sel = by_shape["UPDATE t_a SET status = ? WHERE id = ?"], by_shape["select * from t_b where k = ? for update"]
    assert upd[1:2] + upd[4:] == ["14", "9 分钟前", "30 秒前", "14"]
    assert sel[1:2] + sel[4:] == ["10", "2.0 小时前", "1.9 小时前", "0"]


def test_headline_says_recent_starts_per_statement_without_claiming_growth():
    d = iitgroup.build(_two_waves(), 24)
    assert ("`UPDATE t_a SET status = ? WHERE id = ?` 这类会话有 14 个（最早一条事务 9 分钟前开始，最长空闲 30 秒，%s）"
            % (iitgroup.RECENT_SOME % 14) in d.headline)
    assert ("for update` 这类会话有 10 个（最早一条事务 2.0 小时前开始，最长空闲 30 秒，%s）" % (iitgroup.RECENT_NONE % "1.9 小时")
            in d.headline)
    assert d.headline.endswith(iitgroup.RECENT_BASIS)
    assert "近 10 分钟还新开 14 个" in d.headline and "增长" not in d.headline and "不是两次计数之差" in d.headline


def _mixed_idle():
    """最老的那条会话(空闲 11274 秒)在不再新开的那一类里,还在新开的那一类最长只空闲了 2375 秒。"""
    old = [_aged(i, SELECT, 11300 - i * 60, idle=11274.0 - i * 60) for i in range(12)]
    new = [_aged(100 + i, UPDATE, 30 + i * 40, idle=2375.0 if i == 0 else 20.0) for i in range(14)]
    return old + new


def test_headline_keeps_each_statements_readings_inside_its_own_brackets():
    """v1.7.3:最长空闲写进每一类自己的括号 —— 最老的那条会话属于哪一类一眼可见,不会被算到还在新开的那一类上。"""
    d = iitgroup.build(_mixed_idle(), 26)
    upd = d.headline.split("`UPDATE t_a SET status = ? WHERE id = ?` 这类会话有 14 个")[1].split("）")[0]
    sel = d.headline.split("for update` 这类会话有 12 个")[1].split("）")[0]
    assert "最长空闲 2375 秒" in upd and "11274" not in upd and "近 10 分钟还新开 14 个" in upd
    assert "最长空闲 11274 秒" in sel and "近 10 分钟没有新开" in sel


def test_headline_without_start_ages_still_names_each_statements_longest_idle():
    rows = [{**_iit(i, UPDATE, idle=50.0 + i), "xact_age_s": ""} for i in range(3)]
    assert "` 这类会话有 3 个（最长空闲 52 秒）" in iitgroup.build(rows, 3).headline


def test_record_summary_of_each_reading_carries_the_rest_of_the_same_statement_only():
    """v1.7.3:逐行读数的摘要带同一类的其余几项(会话数、最长空闲、近 10 分钟新开、最早 / 最近一条开始),
    本条自己那一列不重复,也不出现别的类的读数。"""
    d = iitgroup.build(_mixed_idle(), 26)
    payload = {"checked_at": "2026-12-17 10:00:00", "dims": [d.to_dict()], "findings": []}
    items = skillrecord.convert("gaussdb-health", payload, dims=["Idle-in-Transaction by Statement"])
    upd = {i["metric"]: i["summary"] for i in items if i["objects"] == ["UPDATE t_a SET status = ? WHERE id = ?"]}
    assert set(upd) == {"会话数", "最长空闲(s)", "近10分钟新开"}
    assert "（最长空闲(s)=2375，近10分钟新开=14，最早一条事务开始于=9 分钟前" in upd["会话数"]
    assert "（会话数=14，近10分钟新开=14，" in upd["最长空闲(s)"] and "最长空闲(s)=" not in upd["最长空闲(s)"]
    assert all("11274" not in text for text in upd.values())


def test_rollup_row_merges_start_facts_of_the_rest():
    rows = [_aged(i, "select %d from t_r%d" % (i, i), 60 * (i + 1)) for i in range(8)]
    d = iitgroup.build(rows, 8)
    assert d.rows[-1][0] == "其余 3 类语句"
    assert d.rows[-1][4:] == ["8 分钟前", "6 分钟前", "3"]


def test_without_start_ages_the_columns_say_so_and_headline_has_no_time():
    rows = [{**_iit(i, UPDATE), "xact_age_s": ""} for i in range(3)]
    d = iitgroup.build(rows, 3)
    assert d.rows[0][4:] == [iitgroup.NO_TIME] * 3
    assert "开始" not in d.headline and iitgroup.RECENT_BASIS not in d.headline


def test_record_keeps_recent_count_as_reading_and_start_times_in_summary():
    d = iitgroup.build(_two_waves(), 24)
    payload = {"checked_at": "2026-12-17 10:00:00", "dims": [d.to_dict()], "findings": []}
    items = skillrecord.convert("gaussdb-health", payload, dims=["Idle-in-Transaction by Statement"])
    recent = [i for i in items if i["metric"] == "近10分钟新开"]
    assert [(i["objects"], i["value"]) for i in recent] == [
        (["UPDATE t_a SET status = ? WHERE id = ?"], "14"), (["select * from t_b where k = ? for update"], "0")]
    assert "最早一条事务开始于=9 分钟前" in recent[0]["summary"] and "最近一条事务开始于=30 秒前" in recent[0]["summary"]
