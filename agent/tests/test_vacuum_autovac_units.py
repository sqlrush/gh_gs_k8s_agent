"""gaussdb-vacuum 1.6.1 r2:限速参数、worker 触发原因、R4 只标够格的表、持有者自己在等锁时注明被挡方。

机制:
  · 关键 GUC 表补 autovacuum_vacuum_cost_delay / cost_limit(-1 写明沿用哪个);有 worker 在跑且限速间隔实际为 0 时
    点出「清理不限速、全速读写」;
  · worker 表每行写触发原因:防回卷(语句带 to prevent wraparound,或表年龄到了强制冻结阈值,带表年龄占比与表大小,
    死元组没过触发线时写明「不是死元组触发的」)/ 死元组触发(带死元组与触发线)/ 只做 ANALYZE / 看不出;
  · R4 只标在死元组过触发线或比例到 R3 门槛的表上;没有表够格时,合并的那条 R4 发现照出;
  · 持有 xmin 的会话自己排在锁队列里(lockwait.chain 有它,挡它的会话事务不比它新)时,它是被挡方:不算阻塞源、
    不标「持有当前最老的 xmin」、不因它打 R4,报告单列一行写明被谁挡住;真正挡回收的会话照旧标;
  · 超了触发线、正被 autovacuum 清理、别的规则没命中的表留在风险表里,不归进「未超触发线观察表」。
表名、会话号、数值都是虚构的,不连库。
"""
import pathlib
import sys

_ROOT = pathlib.Path(__file__).resolve().parents[1]
_SCRIPTS = _ROOT / "skills" / "gaussdb-vacuum" / "scripts"
for _m in ("rules", "thresholds", "inflight", "render", "vacuum", "bloat", "freeze", "table_freeze", "autovac",
           "holdwait"):
    sys.modules.pop(_m, None)
sys.path.insert(0, str(_SCRIPTS))
sys.path.insert(0, str(_ROOT))

import autovac  # noqa: E402
import holdwait  # noqa: E402
import inflight  # noqa: E402
import rules  # noqa: E402
import vacuum  # noqa: E402

TH = rules.default_thresholds()
SETTINGS = {"autovacuum_vacuum_threshold": "50", "autovacuum_vacuum_scale_factor": "0.2",
            "autovacuum_vacuum_cost_delay": "-1", "vacuum_cost_delay": "0",
            "autovacuum_vacuum_cost_limit": "-1", "vacuum_cost_limit": "200"}
WRAP = {"pid": 31, "sessionid": 31, "xact_age_s": 900.0, "query": "autovacuum: VACUUM s9.t_big (to prevent wraparound)"}
DEAD = {"pid": 32, "sessionid": 32, "xact_age_s": 300.0, "query": "autovacuum: VACUUM s9.t_hot"}
GB = 1024 ** 3


def _tbl(name, dead, live=1000000, trigger=None, size=GB):
    row = dict(schema="s9", table=name, n_live_tup=live, n_dead_tup=dead, reltuples=live, table_bytes=size,
               last_autovacuum_age_s=60.0, autovac_enabled=True, reloptions="")
    return row if trigger is None else dict(row, trigger_line=trigger)


def _freeze_row(name, age, cap="1000", size=2 * GB):
    return {"schema_name": "s9", "table_name": name, "freeze_age": str(age), "max_age": cap, "table_bytes": str(size)}


def test_cost_rows_spell_out_fallback_and_unthrottled_workers_are_called_out():
    rows = dict(autovac.cost_rows(SETTINGS))
    assert rows["cost_delay（限速间隔，ms）"] == "-1（沿用 vacuum_cost_delay = 0）"
    assert rows["cost_limit（每轮读写额度）"] == "-1（沿用 vacuum_cost_limit = 200）"
    assert "不限速" in autovac.throttle_note(SETTINGS, [WRAP])
    assert autovac.throttle_note(SETTINGS, []) == ""                                         # 没有 worker 在跑
    assert autovac.throttle_note(dict(SETTINGS, autovacuum_vacuum_cost_delay="20"), [WRAP]) == ""
    assert "未取到" in dict(autovac.cost_rows({}))["cost_delay（限速间隔，ms）"]


def test_worker_reason_says_wraparound_and_not_dead_tuples():
    tables = [_tbl("t_big", 500, trigger=200050.0), _tbl("t_hot", 300000, trigger=200050.0)]
    freeze = [_freeze_row("t_big", 1000)]
    wrap = autovac.reason(WRAP, tables, freeze)
    assert wrap.startswith("防回卷（语句带 to prevent wraparound")
    assert "表年龄占强制冻结阈值 100.0%" in wrap and "表大小 2.0 GB" in wrap and "不是死元组触发的" in wrap
    assert autovac.reason(DEAD, tables, freeze) == "死元组触发（死元组 300000、触发线 200050）"
    by_age = dict(WRAP, query="autovacuum: VACUUM s9.t_big")                                # 语句没标,但年龄到了阈值
    assert autovac.reason(by_age, tables, freeze).startswith("防回卷（表年龄占强制冻结阈值")


def test_worker_reason_for_analyze_and_unknown_tables():
    assert "ANALYZE" in autovac.reason({"query": "autovacuum: ANALYZE s9.t_x"}, [], [])
    assert "不在本次死元组取数" in autovac.reason(DEAD, [], [])
    low = [_tbl("t_hot", 10, trigger=200050.0)]
    assert autovac.reason(DEAD, low, []).startswith("看不出（死元组 10、触发线 200050，没过触发线")


def test_r4_only_marks_tables_with_something_worth_reclaiming():
    blocker = [{"source": "xmin_holder", "identifier": "会话 41 的事务", "xmin_age_s": 600.0}]
    tiny, over = _tbl("t_tiny", 500), _tbl("t_over", 300000)
    assert "R4" not in rules.evaluate(tiny, SETTINGS, blocker, TH)
    assert "R4" in rules.evaluate(over, SETTINGS, blocker, TH)
    found = rules.judge_tables([tiny], SETTINGS, blocker, TH)                                # 没有表够格
    assert [f.code for f in found] == [rules._CODES["R4"]] and "受影响的表" not in found[0].evidence
    assert rules.judge_tables([tiny], SETTINGS, [], TH) == []


def _holder(sid, age, query, app="ops-x", state="active", oldest="f"):
    return {"sessionid": str(sid), "application_name": app, "usename": "u", "state": state,
            "xact_age_s": age, "query": query, "background": False, "is_oldest": oldest}


DDL = _holder(51, 610.0, "CREATE INDEX i1 ON s9.t_big (c1)", oldest="t")
WRAP_HOLDER = _holder(31, 900.0, WRAP["query"], app="AutoVacWorker")


def test_ddl_queued_behind_a_lazy_vacuum_is_not_a_blocker_and_causes_no_r4():
    holders = [DDL, WRAP_HOLDER]
    xmin = rules.blockers(holders, [], TH)
    kept, waiting = holdwait.split(xmin, {"51": "31"}, [WRAP], holders)
    assert kept == [] and len(xmin) == 1                                                     # 不改原列表
    assert len(waiting) == 1 and "会话 51" in waiting[0] and "已持续 610 秒" in waiting[0]
    assert "被 autovacuum worker（会话 31" in waiting[0]
    over = _tbl("t_over", 300000)
    assert "R4" not in rules.evaluate(over, SETTINGS, kept, TH)
    assert all(f.code != rules._CODES["R4"] for f in rules.judge_tables([over], SETTINGS, kept, TH))
    unknown, _ = holdwait.split(xmin, {"51": "77"}, [], [DDL])                               # 挡它的查不到年龄
    assert unknown == []
    assert holdwait.split(xmin, {}, [WRAP], holders) == (xmin, [])                           # 取不到阻塞边:不拿掉


def test_real_blockers_stay_marked_even_with_sessions_queued_behind_them():
    idle = _holder(61, 7200.0, "SELECT 1", app="mon-x", state="idle in transaction", oldest="t")
    queued = _holder(62, 120.0, "ALTER TABLE s9.t_big ADD COLUMN c9 int")
    old_waiter = _holder(63, 5000.0, "UPDATE s9.t_big SET c1 = 1", app="batch-x")
    young = _holder(64, 90.0, "UPDATE s9.t_big SET c1 = 2")
    holders = [idle, old_waiter, queued, young]
    xmin = rules.blockers(holders, [], TH)
    kept, waiting = holdwait.split(xmin, {"62": "61", "63": "64"}, [], holders)
    assert [x["sessionid"] for x in kept] == ["61", "63", "64"]                              # 长事务后来撞上锁:照旧算
    assert len(waiting) == 1 and "会话 62" in waiting[0] and "被会话 61（应用 mon-x" in waiting[0]
    over = _tbl("t_over", 300000)
    assert "R4" in rules.evaluate(over, SETTINGS, kept, TH)
    r4_ev = next(f.evidence for f in rules.judge_tables([over], SETTINGS, kept, TH) if f.code == rules._CODES["R4"])
    assert "会话 61" in r4_ev and "会话 62" not in r4_ev and "由 DBA 断开该会话" in r4_ev


def test_report_lists_queued_holders_apart_and_keeps_cleaning_tables_in_the_risk_table():
    kept, waiting = holdwait.split(rules.blockers([DDL, WRAP_HOLDER], [], TH), {"51": "31"}, [WRAP],
                                   [DDL, WRAP_HOLDER])
    cleaning = dict(_tbl("t_big", 300000, trigger=200050.0), hits=[], **{inflight.RUNNING_KEY: 471.0})
    rep = vacuum.VacuumReport(tables=[cleaning], settings=SETTINGS, workers=[WRAP], oldest_xmin=kept,
                              waiting_holders=waiting, table_freeze=[_freeze_row("t_big", 1000)])
    guc = vacuum._guc_section(rep)
    assert "cost_delay（限速间隔，ms）" in guc and "不限速" in guc
    workers = vacuum._workers_section(rep)
    assert "触发原因" in workers and "防回卷" in workers
    blockers = vacuum._xmin_blockers_section(rep)
    assert "持有当前最老的 xmin" not in blockers and "当前没有发现阻塞死元组回收" in blockers
    assert "排在锁队列里" in blockers and "被挡方" in blockers and "会话 51" in blockers
    assert "正常并发范围内" not in blockers
    risk = vacuum._risk_table_section(rep)
    assert "无（已超触发线，autovacuum 清理中，已运行 471 秒）" in risk and "未超触发线观察表" not in risk


def test_report_still_names_the_real_oldest_holder():
    idle = _holder(61, 7200.0, "SELECT 1", app="mon-x", state="idle in transaction", oldest="t")
    kept, waiting = holdwait.split(rules.blockers([idle], [], TH), {}, [], [idle])
    rep = vacuum.VacuumReport(tables=[], settings=SETTINGS, oldest_xmin=kept, waiting_holders=waiting)
    blockers = vacuum._xmin_blockers_section(rep)
    assert "会话 61" in blockers and "持有当前最老的 xmin" in blockers and "排在锁队列里" not in blockers


def test_edges_are_best_effort():
    class _Fail:
        def run(self, script, values=None):
            from common.grmp.errors import QueryError
            raise QueryError("脚本 lockwait.chain 未登记")

    class _Ok:
        def run(self, script, values=None):
            return [{"sessionid": "51", "block_sessionid": "31"}, {"sessionid": "", "block_sessionid": "9"}]

    assert holdwait.edges(_Fail()) == {}
    assert holdwait.edges(_Ok()) == {"51": "31"}


def _db(pct):
    return {"datname": "db9", "freeze_age": str(pct * 10), "max_age": "1000"}


def test_manual_cleanup_does_not_say_nothing_to_do_when_freeze_is_due():
    quiet = vacuum.VacuumReport(tables=[], settings=SETTINGS, freeze=[_db(10)])
    text = vacuum._manual_cleanup_section(quiet)
    assert "没有表命中死元组规则 —— " in text and "R1" not in text and "当前没有需要手工介入的表" in text
    due = vacuum.VacuumReport(tables=[], settings=SETTINGS, freeze=[_db(100)])
    text = vacuum._manual_cleanup_section(due)
    assert "当前没有需要手工介入的表" not in text and "VACUUM FREEZE" in text and "100.0%" in text
    # 库级没到告警线,但业务库下钻里有表到了强制冻结阈值
    drill = vacuum.VacuumReport(tables=[], settings=SETTINGS, freeze=[_db(50)],
                                table_freeze=[_freeze_row("t_big", 1200)])
    assert "当前没有需要手工介入的表" not in vacuum._manual_cleanup_section(drill)
    unrouted = dict(vars(drill), table_freeze_unrouted="没切到业务库")
    assert "当前没有需要手工介入的表" in vacuum._manual_cleanup_section(vacuum.VacuumReport(**unrouted))


def test_manual_cleanup_points_to_freeze_even_with_risk_tables():
    risky = dict(_tbl("t_hot", 300000, trigger=200050.0), hits=["R1"])
    rep = vacuum.VacuumReport(tables=[risky], settings=SETTINGS, freeze=[_db(90)])
    text = vacuum._manual_cleanup_section(rep)
    assert "t_hot" in text and "VACUUM FREEZE" in text
