"""旧事务 / 旧快照挡住回收时 gaussdb-vacuum 报告的几句(v1.7.2 rc9)。

钉住:
  · 手工清理评估:有表命中 R4 时紧跟一段 —— 不用 VACUUM FULL 代替、挡住回收的事务结束后正在跑的这一轮也清不掉、
    要等下一轮清理,根治成套写;没有 R4 时不出;
  · 膨胀一节:有回收阻塞源时补「先处理阻塞源、这时不要做 VACUUM FULL」(否定词紧挨动作),没有阻塞源时与之前一致;
  · 正在清理的表被更老的阻塞源挡住时,提示写明阻塞源结束后这一轮也清不掉、要等下一轮。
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
import vacuum  # noqa: E402

MB = 1024 * 1024
HOLDER = {"source": "xmin_holder", "identifier": "会话 61（应用 app-x，用户 u）", "xmin_age_s": 900.0}


def _tbl(name, hits):
    return dict(schema="app", table=name, n_live_tup=1000, n_dead_tup=600, reltuples=1000, table_bytes=200 * MB,
                last_autovacuum_age_s=None, autovac_enabled=True, reloptions="", trigger_line=250.0, hits=hits)


def _bloat_row():
    return {"schema": "app", "table": "t_big", "relpages": 40000, "real_pages": 40000, "reltuples": 500000,
            "real_bytes": 40000 * 8192, "avg_row_width": 50}


def test_r4_hit_is_followed_by_no_vacuum_full_and_next_round():
    text = vacuum._manual_cleanup_section(vacuum.VacuumReport(tables=[_tbl("t_busy", ["R4", "R3"])],
                                                              oldest_xmin=[HOLDER]))
    assert vacuum.R4_FOLLOWUP in text
    assert text.index("现在跑 VACUUM 不会有效果") < text.index("不要用 `VACUUM FULL` 代替") < text.index("**app.t_busy**")
    assert "正在跑的这一轮清理也清不掉" in text and "要等下一轮清理" in text
    assert "及时提交或开自动提交" in text and "空闲事务超时" in text and "最老事务时长的告警" in text


def test_no_r4_no_followup():
    text = vacuum._manual_cleanup_section(vacuum.VacuumReport(tables=[_tbl("t_busy", ["R3"])]))
    assert vacuum.R4_FOLLOWUP not in text and "VACUUM FULL" not in text


def test_bloat_section_warns_off_vacuum_full_only_while_a_blocker_exists():
    blocked = vacuum._bloat_section(vacuum.VacuumReport(bloat=[_bloat_row()], oldest_xmin=[HOLDER]))
    assert vacuum.BLOAT_BLOCKED in blocked and "这时不要做 `VACUUM FULL`" in blocked and "不建议" not in vacuum.BLOAT_BLOCKED
    plain = vacuum._bloat_section(vacuum.VacuumReport(bloat=[_bloat_row()]))
    assert vacuum.BLOAT_BLOCKED not in plain
    assert plain == blocked.replace(vacuum.BLOAT_BLOCKED, "")               # 没有阻塞源时与之前一致


def test_running_round_cannot_catch_up_after_the_blocker_ends():
    table = {inflight.RUNNING_KEY: 1199.0, "last_autovacuum_age_s": 600.0}
    note = inflight.running_note(table, blocked=True, blocker_age_s=None)
    assert "它结束后这一轮也清不掉" in note and "要等下一轮清理才见效" in note
    assert "另起手工 VACUUM 同样回收不了" in note
