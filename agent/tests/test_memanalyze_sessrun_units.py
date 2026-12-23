"""memanalyze:占内存的活跃会话给出 pid、已运行时长、下一步与处置提示(1.6.1 r2,sessrun.py)。

机制:snapshot 定位到占内存最多的会话、语句和算子后,L3 / L5 原来只有 sessid(时间戳.线程号),
说不出这条语句已经跑了多久,处置也落不到具体动作。现在:
  · L3 / L5 多两列 pid、已运行;按 L3 的内存排序挑最多 LOOKUPS 个 active 会话,按 pid 取 query_start,
    与数据库此刻的钟点相减(不用本机时钟)。取回的语句与这个会话对不上(线程池下 pid 复用)时不给时长;
  · 会话 active 且此刻内存过阈值时,证据里给「下一步:gaussdb-explain --pid」和「由 DBA 人工取消(带 pid、sessionid)、
    只读语句取消不改数据、取消后仍不退出再断开」—— 只写要做的事和参数,不写语句。
pid、会话号、时刻、语句都是虚构的,不连库。
"""
import importlib.util
import pathlib
import sys

_ROOT = pathlib.Path(__file__).resolve().parents[1]
_SCRIPTS = _ROOT / "skills" / "gaussdb-memanalyze" / "scripts"
for _m in ("model", "thresholds", "util", "probe", "capability", "collectors", "sessrun", "opclass", "opsnap",
           "opinfer", "oplayer", "wlm", "trend", "report", "render", "memanalyze"):
    sys.modules.pop(_m, None)
sys.path.insert(0, str(_SCRIPTS))
sys.path.insert(0, str(_ROOT))


def _load(mod: str):
    spec = importlib.util.spec_from_file_location(mod, _SCRIPTS / f"{mod}.py")
    m = importlib.util.module_from_spec(spec)
    sys.modules[mod] = m
    spec.loader.exec_module(m)
    return m


model = _load("model")
thresholds = _load("thresholds")
sessrun = _load("sessrun")
collectors = _load("collectors")
opsnap = _load("opsnap")
memanalyze = _load("memanalyze")
TH = thresholds.default_thresholds()

NOW = "2026-01-02 03:10:05"
READ_SQL = "select a.k, b.v from s1.big_a a join s1.big_b b on a.k = b.k"
WRITE_SQL = "update s1.big_a set v = v + 1 where k > 0"


class _Runner:
    """按脚本名回行;explain.session_by_pid 按 pid 回(没登记的 pid 回空)。"""

    def __init__(self, by_pid=None, fail_pids=()):
        self.by_pid, self.fail_pids, self.calls = by_pid or {}, fail_pids, []

    def run(self, script, values=None):
        from common import access
        self.calls.append((script, dict(values or {})))
        if script == "health.live_counters":
            return [{"item": "now", "value": NOW}]
        if script == "explain.session_by_pid":
            pid = str(values["pid"])
            if pid in self.fail_pids:
                raise access.QueryError("boom")
            row = self.by_pid.get(pid)
            return [dict(row, pid=pid)] if row else []
        return []


def _info(pid, state="active", query=READ_SQL, sid="", app="rpt-app"):
    return {"pid": pid, "sessionid": sid or pid, "state": state, "query": query,
            "usename": "u1", "application_name": app, "unique_sql_id": ""}


def test_pick_pids_takes_active_sessions_in_memory_order_up_to_the_limit():
    infos = [_info("11", state="idle"), _info("12"), _info("13"), _info("12"), {}, _info("14"), _info("15")]
    assert sessrun.pick_pids(infos, limit=3) == ("12", "13", "14")


def test_lookup_uses_the_database_clock_and_skips_mismatched_or_failed_pids():
    runner = _Runner({"21": {"query": READ_SQL, "query_start": "2026-01-02 02:05:00.123456+08:00"},
                      "22": {"query": "select 1", "query_start": "2026-01-02 03:00:00+08:00"}}, fail_pids=("23",))
    runs = sessrun.lookup(runner, ("21", "22", "23", "24"), {"21": READ_SQL, "22": READ_SQL})
    assert set(runs) == {"21"}                                         # 22 语句对不上、23 失败、24 没有行
    assert runs["21"].running_s == 3905                                # 03:10:05 − 02:05:00(数据库钟点)
    assert sessrun.lookup(_Runner(), (), {}) == {}
    assert sessrun.elapsed("2026-01-02 04:00:00", sessrun.windata.parse_ts(NOW)) is None   # 负数不给


def test_attach_returns_a_new_map_and_cells_read_naturally():
    activity = {"31": _info("31"), "9031": _info("31", sid="9031")}
    out = sessrun.attach(activity, {"31": sessrun.Run("2026-01-02 02:05:00+08:00", 3905)})
    assert "running_s" not in activity["31"] and out["31"]["running_s"] == 3905 and out["9031"]["running_s"] == 3905
    assert sessrun.running_cell(out["31"]) == "1 小时 5 分 5 秒（自 2026-01-02 02:05:00）"
    assert sessrun.running_cell(activity["31"]) == "—"


def test_l3_shows_pid_and_running_time_and_gives_next_step_and_disposal():
    gb = str(3 * 1024)
    rows = [{"sessid": "1700000000.41", "init_mem": "0", "used_mem": gb, "peak_mem": gb},
            {"sessid": "1700000000.42", "init_mem": "0", "used_mem": "10", "peak_mem": gb}]
    activity = {"41": dict(_info("41", sid="9041"), query_start="2026-01-02 02:05:00+08:00", running_s=3905),
                "42": _info("42", state="idle", sid="9042")}
    d = collectors.collect_session(_Runner(), _catalog(), TH, 20, activity=activity, fetched=(rows, None))
    assert d.headers[:2] == ["会话", "pid"] and "已运行" in d.headers
    first = d.rows[0]
    assert first[1] == "41" and first[d.headers.index("已运行")].startswith("1 小时 5 分 5 秒")
    hog = {f.evidence.split("（")[0]: f.evidence for f in d.findings if f.code == "MEM_SESSION_HOG"}
    busy, idle = hog["会话 1700000000.41"], hog["会话 1700000000.42"]
    assert "pid 41、sessionid 9041" in busy and "已运行 1 小时 5 分 5 秒" in busy
    assert "gaussdb-explain 的 --pid 41" in busy and "由 DBA 人工取消" in busy and "只读，取消不改数据" in busy
    assert "人工断开" in busy and "pg_cancel" not in busy and "pg_terminate" not in busy      # 不写语句
    assert "人工取消" not in idle and "--pid" not in idle                                   # 不是 active 不给处置


def test_disposal_for_a_writing_statement_warns_about_rollback():
    text = sessrun.disposal(_info("51", query=WRITE_SQL, sid="9051"))
    assert "撤销" in text and "该语句只读" not in text and "1 分钟内" in text and "pid 51、sessionid 9051" in text
    assert sessrun.disposal(_info("52", state="idle in transaction")) == ""
    assert "线程池" in text and "线程池" not in sessrun.disposal(_info("53"))     # 两个号相同(没开线程池)不提复用
    assert "请 rpt-app 的负责人确认" in text


def test_l5_operator_finding_names_pid_running_time_and_next_step():
    info = dict(_info("61", sid="9061"), query_start="2026-01-02 03:00:00+08:00", running_s=605)
    rows = [{"sessid": "1700000000.61", "sesstype": "postgres", "contextname": "HashBatchContext",
             "parent": "HashTableContext", "totalsize": str(2048 * 1024 * 1024), "usedsize": "0",
             "sess_total": str(2100 * 1024 * 1024)}]
    sessions = opsnap.group_sessions(rows)
    f = opsnap._finding(sessions[0], info, TH)
    assert "pid 61、sessionid 9061" in f.evidence and "已运行 10 分 5 秒" in f.evidence and "--pid 61" in f.evidence
    row = opsnap._row(sessions[0], info)
    assert row[1] == "61" and row[4].startswith("10 分 5 秒")


def test_snapshot_looks_up_at_most_a_few_active_sessions_in_memory_order():
    rows = [{"sessid": "1700000000.%d" % p} for p in (71, 72, 73, 74, 75, 76, 77)]
    activity = {str(p): _info(str(p), state="idle" if p == 72 else "active") for p in (71, 72, 73, 74, 75, 76, 77)}
    runner = _Runner({str(p): {"query": READ_SQL, "query_start": "2026-01-02 03:00:00+08:00"} for p in activity})
    out = memanalyze._with_runs(runner, activity, rows)
    asked = [c[1]["pid"] for c in runner.calls if c[0] == "explain.session_by_pid"]
    assert asked == [71, 73, 74, 75, 76] and len(asked) == sessrun.LOOKUPS
    assert out["71"]["running_s"] == 605 and "running_s" not in out["72"] and "running_s" not in out["77"]


def _catalog():
    vi = model.ViewInfo(name="dbe_perf.session_memory", columns=("x",), available=True)
    return model.Catalog(views={"session_mem": vi})


class _MissingMemoryScript(_Runner):
    def __init__(self, missing):
        super().__init__()
        self.missing = missing

    def run(self, script, values=None):
        if script == self.missing:
            raise memanalyze.access.QueryError("未登记 " + script)
        if script.startswith("memanalyze.cols_"):
            return [{"attname": "sessionid"}]
        return super().run(script, values)


def test_missing_memory_catalog_does_not_lose_other_probe():
    for key, lost, kept in (("bare", "activity", "stmt_summary"), ("qualified", "stmt_summary", "activity")):
        cat = memanalyze.probe.probe_views(_MissingMemoryScript("memanalyze.cols_" + key))
        assert cat.has(kept) and not cat.has(lost)
        assert "未登记" in cat.get(lost).reason


def test_memory_instance_query_error_does_not_stop_snapshot():
    runner = _MissingMemoryScript("memanalyze.instance")
    ev = memanalyze.run_snapshot(runner, "test", 3)
    assert len(ev.dims) == 6 and not ev.dims[0].available


def test_activity_failure_cannot_prove_session_ended():
    runner = _MissingMemoryScript("memanalyze.activity")
    cat = memanalyze.probe.probe_views(runner)
    result = collectors.correlate_sessions([{"sessid": "42", "peak_mem": "20", "init_mem": "10", "used_mem": "15"}],
                                           collectors.activity_map(runner, cat))
    assert "未关联" in result[0].query and "已结束" not in result[0].query
    assert "已结束" not in opsnap._UNMATCHED
