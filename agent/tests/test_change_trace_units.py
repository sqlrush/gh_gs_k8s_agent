"""gaussdb-changes 的统计明细(common/stats_trace.py)与解读提示(common/change_hints.py)。

起因:
  - 统计 / 回收更新的清单只有活 / 死元组和一个最近时间,看不出「统计被记成 0 行」(装载没提交时收了统计,
    计划按空表估算),也分不清是 ANALYZE 命令(手工或作业)收的还是自动清理收的;
  - DDL 对象目录只记现存对象,上线脚本删掉的索引在清单里看不到,模型据此认定「这张表没人动过」;
    上线新建的索引把某条语句的计划带偏时,又容易把「删新索引」当首选处置,不顾别的业务在用它。
"""
import importlib.util
import pathlib
import sys

_ROOT = pathlib.Path(__file__).resolve().parents[1]
sys.path.insert(0, str(_ROOT))

from common import change_hints as ch  # noqa: E402
from common import stats_trace as stt  # noqa: E402
from common.grmp.errors import QueryError  # noqa: E402

STATS = [
    {"schema_name": "app", "table_name": "t_snap", "n_live_tup": "2000000", "n_dead_tup": "0",
     "last_analyze": "2026-12-04 02:10:00", "last_autoanalyze": "", "last_vacuum": "", "last_autovacuum": ""},
    {"schema_name": "app", "table_name": "t_order", "n_live_tup": "50000", "n_dead_tup": "10",
     "last_analyze": "", "last_autoanalyze": "2026-12-04 05:00:00", "last_vacuum": "",
     "last_autovacuum": "2026-12-04 05:00:01"},
    {"schema_name": "app", "table_name": "bad name'", "n_live_tup": "1"},
]
TABLES = [
    {"nspname": "app", "relname": "t_snap", "relpages": "1000", "reltuples": "0", "curpages": "4000"},
    {"nspname": "app", "relname": "t_order", "relpages": "500", "reltuples": "49000", "curpages": "510"},
    {"nspname": "other", "relname": "t_snap", "relpages": "9", "reltuples": "9", "curpages": "9"},
]


class Runner:
    def __init__(self, data):
        self.data = data
        self.calls = []

    def run(self, script, params=None):
        self.calls.append((script, dict(params or {})))
        rows = self.data.get(script, [])
        if isinstance(rows, Exception):
            raise rows
        return rows


def test_enrich_adds_planner_row_count_and_pages_by_schema_and_table():
    runner = Runner({stt.TABLES_SCRIPT: TABLES})
    rows, reason = stt.enrich(runner, STATS)
    assert reason == "" and runner.calls == [(stt.TABLES_SCRIPT, {"names": "'t_snap','t_order'"})]   # 非法名字不进列表
    assert (rows[0]["reltuples"], rows[0]["relpages"], rows[0]["curpages"]) == ("0", "1000", "4000")  # 不串到 other.t_snap
    assert rows[1]["reltuples"] == "49000" and "reltuples" not in rows[2]
    assert "reltuples" not in STATS[0], "原行不改"


def test_enrich_failure_keeps_rows_and_reports_why():
    rows, reason = stt.enrich(Runner({stt.TABLES_SCRIPT: QueryError("无权限")}), STATS)
    assert reason and [dict(r) for r in rows] == STATS


def test_flags_catch_zero_rows_underestimate_and_growth_after_analyze():
    rows, _ = stt.enrich(Runner({stt.TABLES_SCRIPT: TABLES}), STATS)
    snap = stt.flags(rows[0])
    assert any("统计记为 0 行、实时活元组 2000000 行" in f for f in snap)
    assert any("统计时 1000 页、现在 4000 页" in f for f in snap)
    assert stt.flags(rows[1]) == []
    under = {**rows[1], "reltuples": "1000", "n_live_tup": "50000"}
    assert any("少一个数量级以上" in f for f in stt.flags(under))
    assert stt.flags(STATS[0]) == [], "没补上统计行数时不下结论"


def test_stats_line_tells_manual_from_automatic():
    rows, _ = stt.enrich(Runner({stt.TABLES_SCRIPT: TABLES}), STATS)
    brief, full = stt.stats_line(rows[0]), stt.stats_line(rows[0], detail=True)
    assert brief.startswith("- `app.t_snap` live=2000000 dead=0 @ 2026-12-04 02:10:00(手工 ANALYZE)")
    assert "注意:统计记为 0 行" in brief and "reltuples" not in brief
    assert "reltuples=0(统计时 1000 页、现在 4000 页)" in full and "手工 ANALYZE @ 2026-12-04 02:10:00" in full
    assert stt.stats_line(rows[1]) == "- `app.t_order` live=50000 dead=10 @ 2026-12-04 05:00:01(自动 VACUUM)"
    assert stt.stats_line(rows[1], detail=True).endswith(
        "自动 ANALYZE @ 2026-12-04 05:00:00;自动 VACUUM @ 2026-12-04 05:00:01")
    same = {"table_name": "t", "last_autoanalyze": "2026-12-04 05:00:00", "last_autovacuum": "2026-12-04 05:00:00"}
    assert stt.stats_line(same) == "- `t` live=未知 dead=未知 @ 2026-12-04 05:00:00(自动 ANALYZE、自动 VACUUM)"
    assert stt.stats_line({"table_name": "t"}) == "- `t` live=未知 dead=未知 @ 时间未知"


def test_hints_explain_dropped_objects_and_put_new_index_removal_last():
    ddl = [{"object_type": "r", "schema_name": "app", "object_name": "t_new"},
           {"object_type": "i", "schema_name": "app", "object_name": "pk_t_new", "is_primary": "1"},
           {"object_type": "i", "schema_name": "app", "object_name": "idx_new", "is_primary": "0"}]
    text = ch.markdown(ddl)
    assert ch.DROP_NOTE in text and ch.REBUILD_NOTE in text
    assert "`app.idx_new`" in text and "pk_t_new" not in text and "退路" in text
    assert "CONCURRENTLY" in ch.REBUILD_NOTE and "人工执行" in ch.REBUILD_NOTE and "变更单" in ch.DROP_NOTE
    assert "窗口内新建或改过的索引" not in ch.markdown(ddl[:2])


def test_changes_cli_prints_enriched_stats_and_hints(monkeypatch, capsys):
    script = _ROOT / "skills" / "gaussdb-changes" / "scripts" / "changes.py"
    spec = importlib.util.spec_from_file_location("change_trace_cli", script)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    fake = Runner({"env.fingerprint": [{"start_time": "2026-12-01 00:00:00", "stats_reset": "2026-12-01 00:00:00"}],
                   "change.recent_ddl": [], "change.recent_stats": STATS[:2], stt.TABLES_SCRIPT: TABLES})
    conn = mod.config.Connection(name="demo", type="opengauss", host="demo", port=5432, database="db", user="")
    monkeypatch.setattr(mod.config, "resolve", lambda _c=None: conn)     # 与真函数一样可不带参数
    monkeypatch.setattr(mod.access, "runner_for", lambda _c, **_kw: fake)
    monkeypatch.setattr(mod, "load_profile", lambda key: None)
    assert mod.main(["--detail"]) == 0
    out = capsys.readouterr().out
    assert "reltuples=0" in out and "注意:统计记为 0 行" in out and stt.LEGEND in out
    assert "### 解读提示" in out and ch.DROP_NOTE in out
    assert mod.main(["--format", "json"]) == 0
    import json
    payload = json.loads(capsys.readouterr().out)
    assert payload["stats_items"][0]["reltuples"] == "0"
    assert payload["hints"][:2] == [ch.DROP_NOTE[2:], ch.REBUILD_NOTE[2:]]       # 首诊可直接取处置要点


def test_skill_md_tells_how_to_trace_a_dropped_index_and_read_the_stats():
    text = (_ROOT / "skills" / "gaussdb-changes" / "SKILL.md").read_text(encoding="utf-8")
    for must in ("只记**现存**对象", "执行历史里的计划", "现在索引清单里查不到", "变更单", "CONCURRENTLY",
                 "人工执行", "回滚应用版本带不回", "只能当退路", "只有时间记录", "统计记为 0 行", "「自动」= 自动清理"):
        assert must in text, must


def test_new_index_scans_show_who_may_depend_on_it():
    """新建的索引已经被扫描过,说明已有查询在用它:删之前先查使用方(PRC-1 回放:模型把删新索引当首选)。"""
    ddl = [{"object_type": "i", "schema_name": "app", "object_name": "idx_new", "is_primary": "0"},
           {"object_type": "i", "schema_name": "bad schema'", "object_name": "idx_x", "is_primary": "0"},
           {"object_type": "r", "schema_name": "other", "object_name": "t_new"}]
    runner = Runner({ch.INDEXES_SCRIPT: [{"schema": "app", "table": "t", "name": "idx_new", "scans": "1520"},
                                         {"schema": "app", "table": "t", "name": "idx_old", "scans": "9"}]})
    usage, why = ch.index_usage(runner, ddl)
    assert runner.calls == [(ch.INDEXES_SCRIPT, {"schema": "app"})] and why == ""    # 非法模式名、非索引不查
    text = ch.markdown(ddl, usage)
    assert "`app.idx_new`(扫描 1520 次)" in text and ch.USAGE_NOTE in text
    assert ch.USAGE_NOTE not in ch.markdown(ddl), "没取到次数时不写这句"
    failed = ch.index_usage(Runner({ch.INDEXES_SCRIPT: QueryError("无权限")}), ddl)
    assert failed[0] == {} and failed[1]
    assert "删掉的索引" in ch.SCOPE_NOTE and "变更单" in ch.SCOPE_NOTE


def test_hints_as_json_are_the_same_sentences_without_list_marks():
    ddl = [{"object_type": "i", "schema_name": "app", "object_name": "idx_new", "is_primary": "0"}]
    items = ch.as_json(ddl, {"app.idx_new": "3"})
    assert items[0] == ch.DROP_NOTE[2:] and items[1] == ch.REBUILD_NOTE[2:]
    assert "`app.idx_new`(扫描 3 次)" in items[2] and items[3] == ch.USAGE_NOTE[2:]
    assert all(not i.startswith("- ") and not i.startswith("###") for i in items)


def test_page_and_row_counts_drop_the_float_tail():
    row = {"table_name": "t", "n_live_tup": "5", "reltuples": "0.0", "relpages": "212480.0", "curpages": "409600"}
    assert "reltuples=0(统计时 212480 页、现在 409600 页)" in stt.stats_line(row, detail=True)


def test_new_index_hint_gives_a_checkable_way_to_find_its_users_not_a_guess():
    """新建索引的使用者不能凭推测写成定论:给可核实的查法(topsql 找语句、sqltune 看计划与 Trend),没查到写待核实。"""
    ddl = [{"object_type": "i", "schema_name": "app", "object_name": "idx_new", "is_primary": "0"}]
    text = ch.markdown(ddl, {"app.idx_new": "8"})
    assert "多半" not in text and "别的业务为自己的查询建的" not in text
    for must in ("gaussdb-topsql", "首列", "gaussdb-sqltune <sql_id>", "## Execution Plan", "Index Scan using",
                 "## Trend", "建索引前后", "待核实"):
        assert must in ch.NEW_INDEX_NOTE, must
    assert "已有查询在用它,具体是哪条、删了会退回多少待核实" in ch.USAGE_NOTE and ch.USAGE_NOTE in text


def test_new_index_hint_marks_the_main_fix_as_manual_too():
    # 只给退路标人工执行时,模型把主处置「先改语句」写成像能直接做的事
    note = ch.NEW_INDEX_NOTE
    main, fallback = note[:note.index("退路")], note[note.index("退路"):]
    assert "先改那条语句" in main and "需人工执行(开发 / DBA 走变更)" in main
    assert "人工执行" in fallback
