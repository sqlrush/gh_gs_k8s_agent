"""登录环境档案:定时作业与业务库大表进登录摘要。

建档时采了 env.scheduled_jobs(pg_job 定时作业)与 env.top_tables(业务库按总大小排的大表),原先只进档案文件、
任何输出都看不到:问「是哪个作业」「最大的几张表」时没有出处。现在钉住:
  1. 定时作业一行:作业名、作业号、所在库与属主、调度周期、上次开始 / 结束、下次运行;停用、正在运行、上次失败、
     失败次数如实写;正在运行的排最前,其余按上次开始时间从近到远;超出展示上限时写明还有几个;
  2. 作业查询成功但一个都没有时写「没有定时作业」;查询失败时不出这一行(原因在跳过项里);
  3. 大表一行:按总大小(含索引与大字段)从大到小,写本体与「索引和大字段」各占多少;旧档案没有本体大小时只写总大小;
     取数没切到业务库(登录方传入的库名为空或是 postgres)时不出这一行;
  4. 复用缓存时标明是建档时的记录;
  5. 纯函数,不改入参。
"""
from __future__ import annotations

import pathlib
import sys

_ROOT = pathlib.Path(__file__).resolve().parents[1]
sys.path.insert(0, str(_ROOT))

from common.env_profile import jobs, parsers, schema, tables  # noqa: E402
from common.grmp.safe_call import SafeResult  # noqa: E402

GB = 1 << 30


def _job(job_id, name, last_start, *, status="s", enabled="1", failures="0", next_run="2026-12-02 02:00:00"):
    return {"job_id": str(job_id), "job_name": name, "dbname": "appdb", "log_user": "ops", "job_status": status,
            "is_enabled": enabled, "interval_expr": "trunc(sysdate) + 1 + 2/24", "last_start": last_start,
            "last_end": last_start[:-2] + "59" if last_start else "", "next_run": next_run, "failure_count": failures}


def _profile(*, jobs_rows=(), table_rows=(), key="192.0.2.1__appdb", skipped=(), built_at=""):
    layer = schema.ConfigLayer(scheduled_jobs=tuple(jobs_rows), top_tables=tuple(table_rows))
    return schema.EnvProfile(instance_key=key, config_layer=layer, built_at=built_at,
                             monitor_layer=schema.MonitorLayer(skipped_items=tuple(skipped)))


def _line(text, head):
    return next(ln for ln in text.splitlines() if head in ln)


# ---------------------------------------------------------------- 定时作业

def test_job_line_names_each_job_with_schedule_and_run_times():
    text = parsers.format_login_summary(_profile(jobs_rows=[_job(11, "stats_refresh_job", "2026-12-01 02:00:00")]))
    line = _line(text, jobs.HEAD)
    assert "stats_refresh_job（作业 11，appdb 库，属主 ops）" in line
    assert "周期 trunc(sysdate) + 1 + 2/24" in line
    assert "上次 2026-12-01 02:00:00 开始、2026-12-01 02:00:59 结束" in line and "下次 2026-12-02 02:00:00" in line


def test_running_first_then_most_recent_and_states_are_spelled_out():
    rows = [_job(1, "old_job", "2026-11-20 01:00:00"),
            _job(2, "failing_job", "2026-12-01 03:00:00", status="f", failures="3"),
            _job(3, "running_job", "2026-11-01 00:00:00", status="r"),
            _job(4, "off_job", "", enabled="0", status="d", next_run="")]
    line = jobs.summary_line(rows)
    order = [line.index(n) for n in ("running_job", "failing_job", "old_job", "off_job")]
    assert order == sorted(order)
    assert "正在运行" in line and "上次失败，累计失败 3 次" in line and "已停用" in line
    assert "从未运行" in line


def test_more_jobs_than_shown_are_counted():
    rows = [_job(i, "job_%02d" % i, "2026-12-01 %02d:00:00" % i) for i in range(jobs.TOP_JOBS + 3)]
    line = jobs.summary_line(rows)
    assert line.count("（作业 ") == jobs.TOP_JOBS and "另有 3 个作业未列出" in line


def test_unnamed_job_uses_its_number():
    row = dict(_job(7, "", "2026-12-01 02:00:00"))
    assert "作业 7（appdb 库，属主 ops）" in jobs.summary_line([row])


def test_no_jobs_is_said_when_the_query_worked_and_silent_when_it_failed():
    assert "没有定时作业" in _line(parsers.format_login_summary(_profile()), jobs.HEAD)
    failed = _profile(skipped=("env.scheduled_jobs:调用中间件失败",))
    assert jobs.HEAD not in parsers.format_login_summary(failed)


def test_cached_jobs_are_labelled_as_recorded_at_build_time():
    profile = _profile(jobs_rows=[_job(11, "stats_refresh_job", "2026-12-01 02:00:00")],
                       built_at="2026-12-07T10:31:00+08:00")
    line = _line(parsers.format_login_summary(profile, from_cache=True), jobs.HEAD)
    assert "建档时 12-07 10:31 的记录" in line


# ---------------------------------------------------------------- 大表

def _table(schema_name, name, total, table=None):
    row = {"schema_name": schema_name, "table_name": name, "total_bytes": str(total), "n_live_tup": "1",
           "n_dead_tup": "0", "reloptions": ""}
    if table is not None:
        row["table_bytes"] = str(table)
    return row


def _parsed(rows):
    return parsers.parse_top_tables(SafeResult(script="env.top_tables", ok=True, rows=tuple(rows)))


def test_parser_keeps_the_heap_size():
    (entry,) = _parsed([_table("s1", "t1", 10 * GB, 2 * GB)])
    assert entry["table_bytes"] == 2 * GB and entry["total_bytes"] == 10 * GB


def test_tables_line_orders_by_total_size_and_splits_heap_from_index_and_toast():
    rows = _parsed([_table("s1", "small_heap_big_toast", 200 * GB, 3 * GB), _table("s2", "big_heap", 300 * GB, 250 * GB),
                    _table("s3", "tiny", 5 * GB, 5 * GB)])
    line = _line(parsers.format_login_summary(_profile(table_rows=rows), database="appdb"), tables.HEAD)
    assert "appdb 库" in line and "含索引与大字段" in line
    assert line.index("s2.big_heap") < line.index("s1.small_heap_big_toast") < line.index("s3.tiny")
    assert "s1.small_heap_big_toast 200.0G（本体 3.0G，索引与大字段 197.0G）" in line


def test_old_profiles_without_heap_size_show_the_total_only():
    rows = _parsed([_table("s1", "t1", 10 * GB)])
    assert "s1.t1 10.0G" in tables.summary_line(rows, database="appdb") and "本体" not in tables.summary_line(
        rows, database="appdb")


def test_more_tables_than_shown_are_counted():
    rows = _parsed([_table("s", "t%02d" % i, (40 - i) * GB, GB) for i in range(tables.TOP_TABLES + 4)])
    line = tables.summary_line(rows, database="appdb")
    assert line.count("s.t") == tables.TOP_TABLES and "另有 4 张未列出" in line


def test_no_tables_line_unless_the_fetch_ran_on_a_business_database():
    rows = _parsed([_table("s1", "t1", 10 * GB, GB)])
    for database in ("", "postgres", "POSTGRES"):
        assert tables.HEAD not in parsers.format_login_summary(_profile(table_rows=rows), database=database)
    assert tables.HEAD not in parsers.format_login_summary(_profile(), database="appdb")


def test_summaries_do_not_mutate_inputs():
    job_rows = [_job(1, "a", "2026-12-01 01:00:00"), _job(2, "b", "2026-12-01 02:00:00")]
    table_rows = _parsed([_table("s1", "t1", 10 * GB, GB)])
    before = ([dict(r) for r in job_rows], [dict(r) for r in table_rows])
    jobs.summary_line(job_rows)
    tables.summary_line(table_rows, database="appdb")
    assert ([dict(r) for r in job_rows], [dict(r) for r in table_rows]) == before
