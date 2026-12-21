"""正在进行的 VACUUM 不当成问题(1.6.1 r2,gaussdb-vacuum 的 inflight.py)。

机制:
  · 表正被 autovacuum worker 清理时,R1「autovacuum 没追上」不成立 —— 它正在追;风险表写明清理中、已运行多久,
    其余规则的证据里提示先等它跑完、不要另起手工 VACUUM。
  · lazy VACUUM(含 autovacuum worker 做的清理)持有的事务号不挡别的 VACUUM 回收死元组:不算「回收阻塞源」,
    R4 也就不会因为它每张表都命中;报告另起一句交代它们没算进去。VACUUM FULL、带 ANALYZE 的照旧算。
表名、会话号、秒数都是虚构的,不连库。
"""
import pathlib
import sys

_ROOT = pathlib.Path(__file__).resolve().parents[1]
_SCRIPTS = _ROOT / "skills" / "gaussdb-vacuum" / "scripts"
for _m in ("rules", "thresholds", "inflight", "render", "vacuum", "bloat", "freeze", "table_freeze"):
    sys.modules.pop(_m, None)
sys.path.insert(0, str(_SCRIPTS))
sys.path.insert(0, str(_ROOT))

import inflight  # noqa: E402
import rules  # noqa: E402
import vacuum  # noqa: E402

TH = rules.default_thresholds()
SETTINGS = {"autovacuum_vacuum_threshold": "50", "autovacuum_vacuum_scale_factor": "0.2"}
MB = 1024 * 1024
WORKERS = [{"pid": 11, "sessionid": 11, "xact_age_s": 480.4, "query": "autovacuum: VACUUM app.t_busy"},
           {"pid": 12, "sessionid": 12, "xact_age_s": 1800.0,
            "query": "autovacuum: VACUUM app.t_old (to prevent wraparound)"},
           {"pid": 13, "sessionid": 13, "xact_age_s": 30.0, "query": "autovacuum: ANALYZE app.t_stats"}]


def _tbl(name, **kw):
    base = dict(schema="app", table=name, n_live_tup=1000, n_dead_tup=600, reltuples=1000, table_bytes=200 * MB,
                last_autovacuum_age_s=None, autovac_enabled=True, reloptions="")
    return dict(base, **kw)


def _holder(sid, query, age=900.0, app="app-x"):
    return {"sessionid": str(sid), "application_name": app, "usename": "u", "state": "active",
            "xact_age_s": age, "query": query, "background": False}


def test_workers_map_tables_being_vacuumed_and_ignore_analyze_only():
    running = inflight.vacuuming(WORKERS)
    assert running == {"app.t_busy": 480.4, "app.t_old": 1800.0}
    assert inflight.running_on(_tbl("t_busy"), running) == 480.4
    assert inflight.running_on(_tbl("t_stats"), running) is None
    assert inflight.running_on({"schema": "x", "table": "T_BARE"}, {"t_bare": 5.0}) == 5.0   # 语句里没写 schema


def test_a_table_being_vacuumed_is_not_reported_as_autovacuum_falling_behind():
    running = inflight.vacuuming(WORKERS)
    busy, idle = inflight.mark(_tbl("t_busy"), running), inflight.mark(_tbl("t_idle"), running)
    assert "R1" not in rules.evaluate(busy, SETTINGS, [], TH)
    assert "R1" in rules.evaluate(idle, SETTINGS, [], TH)                     # 没在清的照旧
    raw = _tbl("t_busy")
    assert inflight.RUNNING_KEY not in raw and inflight.mark(raw, running) is not raw   # 不改原行


def test_other_rules_on_a_table_being_vacuumed_say_wait_for_it():
    busy = inflight.mark(_tbl("t_busy", n_dead_tup=600, n_live_tup=400), inflight.vacuuming(WORKERS))
    found = rules.judge_tables([busy], SETTINGS, [], TH)
    assert found and all("正被 autovacuum 清理" in f.evidence and "不要另起手工 VACUUM" in f.evidence for f in found)


def test_with_a_real_blocker_the_note_does_not_say_waiting_will_help():
    busy = inflight.mark(_tbl("t_busy", n_dead_tup=600, n_live_tup=400), inflight.vacuuming(WORKERS))
    blockers = rules.blockers([_holder(31, "SELECT 1", age=90000.0, app="mon-x")], [], TH)
    found = [f for f in rules.judge_tables([busy], SETTINGS, blockers, TH) if f.code != rules._CODES["R4"]]
    assert found and all("比它上次清理还老" in f.evidence and "降不下来" in f.evidence for f in found)
    assert not any("先等它跑完" in f.evidence for f in found)


def test_a_blocker_younger_than_the_last_cleanup_only_holds_back_its_own_span():
    busy = inflight.mark(_tbl("t_busy", n_dead_tup=600, n_live_tup=400, last_autovacuum_age_s=86400.0),
                         inflight.vacuuming(WORKERS))
    blockers = rules.blockers([_holder(32, "SELECT 1", age=600.0, app="ddl-x")], [], TH)
    found = [f for f in rules.judge_tables([busy], SETTINGS, blockers, TH) if f.code != rules._CODES["R4"]]
    assert found and all("才持续约 600 秒" in f.evidence and "回落一部分" in f.evidence for f in found)
    assert not any("空跑" in f.evidence for f in found)


def test_lazy_vacuum_holders_are_not_reclamation_blockers():
    holders = [_holder(21, "autovacuum: VACUUM app.t_old (to prevent wraparound)", app="AutoVacWorker"),
               _holder(22, "VACUUM app.t_busy"),
               _holder(23, "CREATE INDEX idx_x ON app.t_old (c1)"),
               _holder(24, "VACUUM FULL app.t_small"),
               _holder(25, "autovacuum: VACUUM ANALYZE app.t_stats")]
    got = rules.blockers(holders, [], TH)
    assert [b["identifier"].split("（")[0] for b in got] == ["会话 23", "会话 24", "会话 25"]
    assert [x.split("（")[0] for x in rules.lazy_vacuum_holders(holders, TH)] == ["会话 21", "会话 22"]
    only_workers = rules.blockers(holders[:2], [], TH)
    assert only_workers == [] and "R4" not in rules.evaluate(_tbl("t_idle"), SETTINGS, only_workers, TH)


def test_report_marks_running_tables_and_explains_skipped_lazy_vacuums():
    running = inflight.vacuuming(WORKERS)
    table = dict(inflight.mark(_tbl("t_busy", n_live_tup=400), running), trigger_line=250.0, hits=["R3"])
    rep = vacuum.VacuumReport(tables=[table], workers=WORKERS, lazy_vacuum=["会话 21（应用 AutoVacWorker）的事务"])
    risk = vacuum._risk_table_section(rep)
    assert "死元组比例高（autovacuum 清理中，已运行 480 秒）" in risk
    blockers = vacuum._xmin_blockers_section(rep)
    assert "当前没有发现阻塞死元组回收" in blockers and "只是在做 lazy VACUUM" in blockers and "会话 21" in blockers
