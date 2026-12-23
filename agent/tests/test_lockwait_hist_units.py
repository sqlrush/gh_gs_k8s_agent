"""时段锁回溯(lockwait --from/--to,histchain.py / histrender.py):只读落表的 gs_asp(2026-12-01 v1.5.5)。

生产环境禁止查询 ASP 的内存对象(厂商说明:概率触发死循环、内存耗尽、主备倒换),原先两处一起读的
lockwait.asp_* 与 aspchain.py 已删;按说明里的建议改用落表的 gs_asp,脚本用新名字 lockwait.hist_*。
钉住:回溯结果(链、根、估算时长、判定)照旧;gs_asp 覆盖不到的段如实说(最近还没落表 / 过了保留期 / 刷文件 /
没开),碰到还没落表那段时附限制说明 asp_recent_gap;白名单里任何一条 SQL 都不查那 4 个内存对象。

阻塞对样本取自 og5 10-21 18:32–18:52(faultlab 第一轮)的真实 gs_asp 聚合结果,只保留链上的几对。
"""
import json
import pathlib
import sys

import pytest

_ROOT = pathlib.Path(__file__).resolve().parents[1]
_SCRIPTS = _ROOT / "skills" / "gaussdb-lockwait" / "scripts"
sys.path.insert(0, str(_ROOT))
sys.path.insert(0, str(_SCRIPTS))

import histchain as hc  # noqa: E402
import histrender as hr  # noqa: E402
import lockwait  # noqa: E402
from common import limits  # noqa: E402
from common.finding import Severity  # noqa: E402
from common.grmp.script import load_script  # noqa: E402

BEGIN, END = "2026-10-21 18:32:00", "2026-10-21 18:52:00"
MEMORY_OBJECTS = ("local_active_session", "get_local_active_session", "get_datanode_active_session",
                  "global_active_session")


def _status(samples=4680, first="2026-10-20 09:00:00", last="2026-10-22 08:30:00", now="2026-10-22 08:48:59",
            enable="on", flush_mode="table"):
    return [{"item": "asp_flush_rate", "value": "10"}, {"item": "asp_retention_days", "value": "2"},
            {"item": "asp_sample_interval", "value": "1"}, {"item": "enable_asp", "value": enable},
            {"item": "asp_flush_mode", "value": flush_mode}, {"item": "asp_sample_num", "value": "100000"},
            {"item": "samples_in_window", "value": str(samples)},
            {"item": "table_first", "value": first}, {"item": "table_last", "value": last},
            {"item": "now", "value": now}]


def _pair(w, h, ev, mode, obj, samples, first, last="2026-10-21 18:51:53", sql="3167133288",
          q="UPDATE fl.acct SET bal = bal + ? WHERE id = ?"):
    return {"waiter_sessionid": str(w), "holder_sessionid": str(h), "wait_event": ev, "waiter_mode": mode,
            "locktag": "", "lock_decoded": "", "lock_object": obj, "waiter_sql_id": sql, "waiter_query": q,
            "samples": str(samples), "first_seen": first, "last_seen": last}


T0 = "2026-10-21 18:32:34"
PAIRS = [
    _pair(5142, 5141, "transactionid", "ShareLock", "", 115, T0),
    _pair(5143, 5142, "transactionid", "ShareLock", "", 115, T0),
    _pair(5144, 5145, "tuple", "ExclusiveLock", "fl.acct", 115, T0),
    _pair(5145, 5143, "transactionid", "ShareLock", "", 115, T0),
    _pair(5146, 5144, "tuple", "ExclusiveLock", "fl.acct", 115, T0),
    _pair(5167, 5142, "tuple", "AccessExclusiveLock", "fl.acct", 105, "2026-10-21 18:34:15",
          sql="4168886180", q="SELECT id FROM fl.acct WHERE id BETWEEN ? AND ? ORDER BY id FOR UPDATE"),
    # 与上面不重叠的一对:时间上不相交,不该连进 5142 的链
    _pair(5141, 5300, "advisory", "ExclusiveLock", "", 2, "2026-10-21 18:10:00", last="2026-10-21 18:10:10"),
]
SESSIONS = [
    {"sessionid": "5141", "state": "idle in transaction", "last_event": "wait cmd", "sql_id": "",
     "query": "", "application_name": "fl:K1/root", "client_addr": "192.0.2.10",
     "xact_start": "2026-10-21 18:32:26", "samples": "115"},
    {"sessionid": "5142", "state": "active", "last_event": "transactionid", "sql_id": "3167133288",
     "query": "UPDATE fl.acct SET bal = bal + ? WHERE id = ?", "application_name": "fl:K1/mid1",
     "client_addr": "192.0.2.10", "xact_start": "2026-10-21 18:32:27", "samples": "115"},
]


class FakeRunner:
    def __init__(self, status=None, pairs=PAIRS, sessions=SESSIONS):
        self.data = {hc.STATUS_SCRIPT: status if status is not None else _status(),
                     hc.PAIRS_SCRIPT: pairs, hc.SESSIONS_SCRIPT: sessions}
        self.calls = []

    def run(self, script, values):
        self.calls.append((script, dict(values)))
        return self.data[script]


@pytest.fixture()
def cli(monkeypatch):
    """把 lockwait.main 接到假 runner 上;返回那个 runner 供断言。"""
    def use(runner):
        monkeypatch.setattr(lockwait.access, "for_conn", lambda *a, **k: runner)
        monkeypatch.setattr(lockwait.cli, "apply_session_arg", lambda args: None)
        monkeypatch.setattr(lockwait.common.config, "resolved_name", lambda c: "og")
        return runner
    return use


# ---------------------------------------------------------------- 回溯结果

def test_chain_is_rebuilt_from_waiter_to_root():
    rep = hc.collect(FakeRunner(), BEGIN, END)
    assert rep.chains[0].path == (5146, 5144, 5145, 5143, 5142, 5141)
    assert rep.chains[0].lock_object == "fl.acct"
    assert rep.roots[0] == 5141
    assert (5167, 5142, 5141) in [c.path for c in rep.chains], "5142 那段被长链包含,5167 那条单列"
    assert all(5300 not in c.path for c in rep.chains), "时间上不重叠的一对不连进链"


def test_history_names_only_the_waiter_sampled_on_the_same_chain():
    pair = PAIRS[:1]
    rep = hc.collect(FakeRunner(pairs=pair), BEGIN, END)
    assert "等待应用：fl:K1/mid1（会话 5142）" in hr.render_chains(rep)
    assert hr.to_dict(rep)["chains"][0]["waiter_app"] == "fl:K1/mid1"
    missing = hc.collect(FakeRunner(pairs=pair, sessions=SESSIONS[:1]), BEGIN, END)
    assert "等待应用" not in hr.render_chains(missing)
    assert hr.to_dict(missing)["chains"][0]["waiter_app"] == ""
    assert "fl:K1/root" in hr.render_roots(missing)


def test_wait_is_samples_times_flush_step():
    rep = hc.collect(FakeRunner(), BEGIN, END)
    assert rep.status.step_s == 10.0 and rep.chains[0].wait_s == 1150.0
    short = next(c for c in rep.chains if c.path[0] == 5167)
    assert short.wait_s == 1050.0 and short.first == "2026-10-21 18:34:15", "链的时长按链头算"


def test_unsampled_root_says_why():
    """ASP 不采纯空闲会话:拿着会话级 advisory 锁的根一次也采不到,要说明,不能只写「未采到」。"""
    pairs = [_pair(5190, 5185, "advisory", "ExclusiveLock", "", 93, "2026-10-21 18:36:16",
                   sql="648622204", q="SELECT pg_advisory_lock(?)")]
    rep = hc.collect(FakeRunner(pairs=pairs, sessions=[]), BEGIN, END)
    assert "采样不记空闲会话" in hr.render_markdown(rep, hc.judge(rep, "Locks", 5, 60), "og")


def test_judge_long_wait_and_idle_root():
    rep = hc.collect(FakeRunner(), BEGIN, END)
    codes = {f.code: f for f in hc.judge(rep, lockwait.DIM, lockwait.WAIT_WARN_S, lockwait.WAIT_CRIT_S)}
    assert codes["LOCK_WAIT_LONG"].severity == Severity.CRITICAL and codes["LOCK_WAIT_LONG"].value == "约 1150s"
    assert "gs_asp" in codes["LOCK_WAIT_LONG"].evidence
    idle = codes["LOCK_ROOT_IDLE_XACT"]
    assert idle.value == "会话 5141" and "挡住 6 个会话" in idle.evidence and "fl:K1/root" in idle.evidence
    assert "不要据此 kill" in idle.evidence, "2026-10-22 实测:模型对过去时段的根会话建议过 kill"


def test_markdown_has_chain_roots_estimate_and_no_kill():
    rep = hc.collect(FakeRunner(), BEGIN, END)
    md = hr.render_markdown(rep, hc.judge(rep, "Locks", 5, 60), "og")
    assert "5146 → 5144 → 5145 → 5143 → 5142 → **5141（根，idle in transaction）**" in md
    assert "pg_terminate_session(" not in md and "pg_cancel_session(" not in md
    assert "估算" in md and "落表的 gs_asp 覆盖 2026-10-20 09:00:00 – 2026-10-22 08:30:00" in md
    assert "## 限制说明" not in md and hc.limit_items(rep) == (), "整段都落表了,不附限制说明"


def test_no_waits_in_samples_is_explicit():
    rep = hc.collect(FakeRunner(pairs=[]), BEGIN, END)
    md = hr.render_markdown(rep, [], "og")
    assert "没有采到锁等待" in md and "4680" in md


# ---------------------------------------------------------------- gs_asp 覆盖不到的段

def test_window_not_yet_flushed_says_so_and_attaches_the_limit():
    """最新落表记录早于窗口起点。窗口内没有落表样本，内存现状未知。"""
    r = FakeRunner(status=_status(samples=0, last="2026-10-21 18:10:00", now="2026-10-21 18:53:00"))
    rep = hc.collect(r, BEGIN, END)
    assert "gs_asp 中没有这段时间的落表样本" in rep.unavailable and "没开" not in rep.unavailable
    assert "gs_asp 最新的样本到 2026-10-21 18:10:00" in rep.unavailable
    assert [c[0] for c in r.calls] == [hc.STATUS_SCRIPT]
    assert hc.limit_items(rep) == ((hc.GAP_LIMIT, {"gap": "10-21 18:32 – 18:52"}),)
    md = hr.render_markdown(rep, [], "og")
    assert "样本还在数据库内存里" not in md and "内存中是否有样本" in md
    assert "> **回看不了：**" in md and limits.section(hc.limit_items(rep)) in md
    assert "回看 10-21 18:32 – 18:52 这一段的锁阻塞" in md and "主备倒换" in md


def test_partial_recent_gap_is_named_and_the_rest_is_shown():
    rep = hc.collect(FakeRunner(status=_status(last="2026-10-21 18:45:00", now="2026-10-21 18:53:00")), BEGIN, END)
    assert rep.unavailable == "" and rep.chains
    assert rep.gaps == (hc.Gap("2026-10-21 18:45:00", END, "recent"),)
    note = hr.basis_note(rep)
    assert "2026-10-21 18:45:00 – 2026-10-21 18:52:00 这一段没有落表样本" in note
    assert "样本还在数据库内存里" not in note
    md = hr.render_markdown(rep, hc.judge(rep, "Locks", 5, 60), "og")
    assert md.rstrip().endswith(limits.section(hc.limit_items(rep)).rstrip()), "限制说明放在报告末尾"
    assert "其中 10-21 18:45 – 18:52 这一段没有落表样本" in hr.summary(rep)


@pytest.mark.parametrize("field,bad", [("asp_sample_interval", ""), ("asp_flush_rate", "不可用"),
                                         ("asp_sample_interval", "0"), ("asp_flush_rate", "nan")])
def test_absent_sampling_interval_preserves_edges_without_inventing_duration(field, bad):
    rows = [dict(r, value=bad) if r["item"] == field else r for r in _status()]
    rep = hc.collect(FakeRunner(status=rows), BEGIN, END)
    data = hr.to_dict(rep)
    findings = hc.judge(rep, "Locks", 5, 60)
    assert data["step_s"] is None and data["pairs"] and data["chains"]
    assert all(c["wait_s"] is None for c in data["chains"] + data["pairs"])
    assert "LOCK_ROOT_IDLE_XACT" in {f.code for f in findings}
    assert not {"LOCK_WAIT", "LOCK_WAIT_LONG"} & {f.code for f in findings}
    assert "无法估算等待时长" in hr.render_markdown(rep, findings, "og")
    assert "最长约" not in hr.summary(rep)


def test_missing_collection_status_cannot_be_reported_as_zero_or_sampling_off():
    rep = hc.collect(FakeRunner(status=[]), BEGIN, END)
    assert rep.unavailable and hr.to_dict(rep)["samples"] is None
    assert "enable_asp=off" not in hr.render_markdown(rep, [], "og")


def test_early_gap_is_named_without_the_memory_limit():
    rep = hc.collect(FakeRunner(status=_status(first="2026-10-21 18:40:00")), BEGIN, END)
    assert rep.gaps == (hc.Gap(BEGIN, "2026-10-21 18:40:00", "early"),)
    assert "早于落表样本里最早的一个" in hr.basis_note(rep)
    assert hc.limit_items(rep) == (), "过了保留期不是「禁查内存视图」造成的"


def test_asp_off_is_not_reported_as_no_waits():
    r = FakeRunner(status=_status(samples=0, enable="off", first="", last=""))
    rep = hc.collect(r, BEGIN, END)
    assert "enable_asp=off" in rep.unavailable and hc.judge(rep, "Locks", 5, 60) == []
    assert [c[0] for c in r.calls] == [hc.STATUS_SCRIPT] and hc.limit_items(rep) == ()


def test_expired_window_says_retention():
    rep = hc.collect(FakeRunner(status=_status(samples=0, first="2026-10-23 08:00:00",
                                               last="2026-10-25 07:50:00", now="2026-10-25 08:00:00")), BEGIN, END)
    assert "保留期" in rep.unavailable and hc.limit_items(rep) == ()


def test_window_before_the_earliest_flushed_sample_says_so():
    rep = hc.collect(FakeRunner(status=_status(samples=0, first="2026-10-21 20:00:00")), BEGIN, END)
    assert "早于落表样本里最早的一个" in rep.unavailable and "2026-10-21 20:00:00" in rep.unavailable


def test_flush_to_file_is_named_from_the_parameter():
    rep = hc.collect(FakeRunner(status=_status(samples=0, flush_mode="file", first="", last="")), BEGIN, END)
    assert "asp_flush_mode=file" in rep.unavailable and hc.limit_items(rep) == ()


def test_covered_but_empty_window_does_not_guess():
    rep = hc.collect(FakeRunner(status=_status(samples=0)), BEGIN, END)
    assert "分不清是哪一种" in rep.unavailable and "没开" not in rep.unavailable


# ---------------------------------------------------------------- 命令行

def test_cli_span_json(cli, capsys):
    cli(FakeRunner())
    assert lockwait.main(["--from", "2026-10-21 18:32", "--to", "2026-10-21 18:52", "--format", "json"]) == 0
    d = json.loads(capsys.readouterr().out)
    assert d["skill"] == "gaussdb-lockwait" and d["limits"] == ""
    asp = d["asp"]
    assert asp["available"] is True and asp["chains"][0]["path"] == [5146, 5144, 5145, 5143, 5142, 5141]
    for key in ("begin", "end", "unavailable", "basis", "step_s", "samples", "sources", "gaps", "truncated",
                "chains", "roots", "pairs"):
        assert key in asp, key
    assert asp["sources"] == {"table": 4680, "table_first": "2026-10-20 09:00:00", "table_last": "2026-10-22 08:30:00"}
    assert {f["code"] for f in d["findings"]} >= {"LOCK_WAIT_LONG", "LOCK_ROOT_IDLE_XACT"}
    assert "回看" in d["summary"] and "会话 5141" in d["summary"]


def test_cli_span_json_with_gap_carries_the_limit(cli, capsys):
    cli(FakeRunner(status=_status(samples=0, last="2026-10-21 18:10:00", now="2026-10-21 18:53:00")))
    assert lockwait.main(["--from", "2026-10-21 18:32", "--to", "2026-10-21 18:52", "--format", "json"]) == 0
    d = json.loads(capsys.readouterr().out)
    assert d["asp"]["available"] is False and d["asp"]["gaps"][0]["kind"] == "recent"
    assert d["limits"].startswith("\n## 限制说明") and "回看不了" in d["summary"]


def test_cli_span_passes_seconds_to_the_hist_scripts(cli, capsys):
    r = cli(FakeRunner())
    lockwait.main(["--from", "2026-10-21 18:32", "--to", "2026-10-21 18:52", "--format", "json"])
    assert r.calls[0] == (hc.STATUS_SCRIPT, {"begin_time": BEGIN, "end_time": END})
    assert [s for s, _ in r.calls] == ["lockwait.hist_status", "lockwait.hist_pairs", "lockwait.hist_sessions"]


def test_cli_span_without_end_runs_to_the_database_clock(cli, capsys):
    r = cli(FakeRunner(status=_status(now="2026-10-21 18:52:00")))
    assert lockwait.main(["--from", "2026-10-21 18:32", "--format", "json"]) == 0
    assert r.calls[0][1] == {"begin_time": BEGIN, "end_time": BEGIN}, "先取一次数据库时钟"
    assert r.calls[1][1] == {"begin_time": BEGIN, "end_time": END}


@pytest.mark.parametrize("bad", ["10-21 18:32", "2026/10/21 18:32", "昨晚"])
def test_cli_span_rejects_bad_time(cli, capsys, bad):
    cli(FakeRunner())
    assert lockwait.main(["--from", bad]) == 2
    assert "格式不对" in capsys.readouterr().err


def test_cli_span_missing_whitelist_scripts_names_them(cli, capsys):
    from common.grmp.errors import QueryError

    class _Missing:
        def run(self, *a, **k):
            raise QueryError("脚本不存在")

    cli(_Missing())
    assert lockwait.main(["--from", "2026-10-21 18:32", "--to", "2026-10-21 18:52"]) == 2
    err = capsys.readouterr().err
    assert "lockwait.hist_status / lockwait.hist_pairs / lockwait.hist_sessions" in err and "Traceback" not in err


def test_pairs_are_fetched_in_full_not_by_display_limit(cli, capsys):
    """只取前 20 对会把链从中间截断,断点被当成根(2026-10-22 第二轮实测)。"""
    r = cli(FakeRunner())
    lockwait.main(["--from", "2026-10-21 18:32", "--to", "2026-10-21 18:52", "--limit", "2"])
    assert next(v for s, v in r.calls if s == hc.PAIRS_SCRIPT)["limit"] == hc.FETCH_LIMIT
    out = capsys.readouterr().out
    assert "共 7 对，按采到次数列了前 2 对" in out
    assert "5146 → 5144 → 5145 → 5143 → 5142 → **5141" in out, "展示截断不影响连链"


# ---------------------------------------------------------------- 白名单脚本:只读 gs_asp,不查内存对象

def _registry():
    return {load_script(p).script_name: load_script(p) for p in sorted((_ROOT / "scripts" / "registry").glob("*/*.yaml"))}


def test_no_registry_sql_queries_the_asp_memory_objects():
    """生产环境禁止查询的 4 个 ASP 内存对象:白名单里任何一条 SQL 正文都不许出现(只查 SQL,注释可以提)。"""
    hits = [(name, obj) for name, rec in _registry().items() for obj in MEMORY_OBJECTS
            if obj in rec.script_content.lower()]
    assert hits == []
    assert not [n for n in _registry() if n.startswith("lockwait.asp_")], "旧名字不复用"
    assert not (_SCRIPTS / "aspchain.py").exists()


@pytest.mark.parametrize("name", hc.SCRIPTS)
def test_hist_scripts_read_only_gs_asp_in_the_postgres_database(name):
    rec = _registry()[name]
    sql = rec.script_content.lower()
    assert rec.readonly is True and "gs_asp" in sql and "need_flush_sample" not in sql
    assert rec.database_type == "postgres", "gs_asp 在 postgres 库(common/grmp/routing.py)"
    assert [p.key for p in rec.params][:2] == ["begin_time", "end_time"]


def test_blocked_count_uses_every_pair_not_only_the_capped_chains():
    """v1.6.1 #2:LCK-3 回看根阻塞者「挡住 51」,同一份输出里却是「161 个会话被挡」—— 链只连 MAX_CHAINS 条,
    原先挡住会话数在截断后的链上数。现在在全部阻塞对上数;链条数照旧受上限控制,并说明。"""
    ddl = _pair(5200, 5141, "relation", "AccessExclusiveLock", "fl.acct", 115, T0, sql="1", q="ALTER TABLE fl.acct ADD c int")
    queue = [_pair(6000 + i, 5200, "relation", "RowExclusiveLock", "fl.acct", 100, "2026-10-21 18:35:00")
             for i in range(160)]
    rep = hc.collect(FakeRunner(pairs=[ddl] + queue), BEGIN, END)
    assert len(rep.chains) == hc.MAX_CHAINS and rep.roots == (5141,)          # 链条数仍受上限控制
    assert hc.blocked_by_root(rep.chains) == {5141: 51}                        # 旧口径(只给链)不变
    assert rep.blocked() == {5141: 161}
    idle = next(f for f in hc.judge(rep, "Locks", 5, 60) if f.code == "LOCK_ROOT_IDLE_XACT")
    assert "挡住 161 个会话" in idle.evidence
    assert "| 5141 | idle in transaction |" in hr.render_roots(rep) and hr.render_roots(rep).rstrip().endswith("| 161 |")
    assert hr.to_dict(rep)["roots"][0]["blocked"] == 161
    chains_md = hr.render_chains(rep)
    assert "阻塞链只连了前 50 条（链条数上限 50，链头共 160 个会话），这里列了前 10 条，另有 40 条链未列出" in chains_md
    assert "较短" not in chains_md                                             # 被上限截断的链不一定更短
    assert "161 个会话被挡" in hr.summary(rep)


def test_full_graph_count_follows_the_same_time_overlap_rule():
    """不重叠的一对不算进根挡住的会话(与连链同一规则);环不会死循环。"""
    late = _pair(7000, 5146, "tuple", "ExclusiveLock", "fl.acct", 3, "2026-10-21 18:52:30", last="2026-10-21 18:52:50")
    ring = [_pair(8001, 8002, "advisory", "ExclusiveLock", "", 5, T0), _pair(8002, 8001, "advisory", "ExclusiveLock", "", 5, T0)]
    rep = hc.collect(FakeRunner(pairs=PAIRS + [late] + ring), BEGIN, END)
    assert rep.blocked()[5141] == 6
    by_holder = {}
    for p in hc.parse_pairs(ring):
        by_holder.setdefault(p.holder, []).append(p)
    from common import histchain as core                                       # 包装模块只转出公开名字
    assert core._downstream(8001, by_holder) == {8002}                        # noqa: SLF001  环:不算自己,不死循环


def test_chains_beyond_the_shown_ten_are_still_called_shorter_when_not_capped():
    """链条数没到上限时,链按长度排,没列出的确实不更长:保持原话「另有 N 条较短的链」。"""
    pairs = [_pair(6000 + i, 5141, "relation", "RowExclusiveLock", "fl.acct", 10, T0) for i in range(12)]
    rep = hc.collect(FakeRunner(pairs=pairs), BEGIN, END)
    md = hr.render_chains(rep)
    assert len(rep.chains) == 12 and "另有 2 条较短的链" in md and "链条数上限" not in md


@pytest.mark.parametrize("missing, kept", [(hc.STATUS_SCRIPT, "5142"), (hc.PAIRS_SCRIPT, "4680"),
                                           (hc.SESSIONS_SCRIPT, "5142")])
def test_missing_historical_section_preserves_available_evidence(cli, capsys, missing, kept):
    from types import SimpleNamespace
    r = cli(FakeRunner())
    r.client = SimpleNamespace(registered=lambda script: script != missing)
    for fmt in ("markdown", "json"):
        rc = lockwait.main(["--from", BEGIN, "--to", END, "--format", fmt])
        out = capsys.readouterr().out
        assert rc == 0 and missing in out and kept in out
        assert "没有采到锁等待" not in out and "Traceback" not in out
        if missing == hc.STATUS_SCRIPT:
            assert "采样覆盖未核实" in out
