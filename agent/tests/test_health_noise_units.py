"""health 降噪回归(2026-12-01 v1.5.5,现场《六技能噪音分析报告》N1 N2 N3 N4 N10)。

现场一个经中间件全部失败的库:同一段约 500 字的提示逐维打两遍(维度小节 + Collection Notes),
10 维 = 20 段、17KB;一维取回 `[B@…` 布尔抛 ValueError,整份报告只剩一行 error;没配知识库的环境每份
报告都多一节「知识库未接入」;子 skill 每次都被拼上 --timeout,经中间件时每次打「--timeout 不会生效」;
单机、归档 off 这些环境事实每次都整张表输出。本文件逐条钉住改后的口径。

DB-free:假 runner、假子 skill 结果,不连库、不起真的子进程。
"""
from __future__ import annotations

import json
import pathlib
import re
import sys

import pytest

_ROOT = pathlib.Path(__file__).resolve().parents[1]
_SCRIPTS = _ROOT / "skills" / "gaussdb-health" / "scripts"

# health / wdr / memanalyze 都有同名模块:清掉缓存再按真实模块名导入(同 test_health_handover_units)
for _m in ("model", "thresholds", "util", "collectors", "report", "health", "aggregate", "render", "wal",
           "running_sql", "counters", "window"):
    sys.modules.pop(_m, None)
sys.path.insert(0, str(_SCRIPTS))
sys.path.insert(0, str(_ROOT))

import aggregate  # noqa: E402
import collectors  # noqa: E402
import health  # noqa: E402
import model  # noqa: E402
import report  # noqa: E402
import wal  # noqa: E402
from common import access  # noqa: E402
from common.grmp import hints  # noqa: E402
from common.grmp.client import GrmpError, user_error  # noqa: E402
from thresholds import default_thresholds  # noqa: E402

# 中间件执行失败的原样(client.py 给用户看的那句);子 skill 失败时 aggregate 只取到 stderr 首行
OPAQUE = "调用中间件失败：HTTP 400 Bad Request；中间件返回：agent诊断脚本执行失败"
BOOL_JAVA = "[B@1a2b3c"


@pytest.fixture(autouse=True)
def _quiet_env(monkeypatch, tmp_path):
    """详情编号要真的写进本机诊断日志(GSDB_HOME 指到临时目录);知识库未接入;WAL 采样不真等。"""
    monkeypatch.setenv("GSDB_HOME", str(tmp_path / "home"))
    monkeypatch.setenv("GSDB_KB_DIR", str(tmp_path / "no-kb"))
    monkeypatch.delenv("GSDB_USER_ID", raising=False)
    monkeypatch.delenv("GSDB_REPORTS_DIR", raising=False)                # 不存档、不留计数基线
    monkeypatch.setattr(wal, "_sleep", lambda _s: None)


class _AllFail:
    """每条脚本都经中间件失败,报错带详情编号(与现场同一条代码路径:client.user_error)。"""

    def run(self, name, params=None):
        raise GrmpError(user_error(OPAQUE, "请求 /x 失败：HTTP 400 " + name))


class _Tables:
    """只回答登记过的脚本;值可以是行列表,也可以是要抛的异常。没登记的抛 QueryError。"""

    def __init__(self, tables):
        self._t = tables

    def run(self, name, params=None):
        got = self._t.get(name)
        if isinstance(got, Exception):
            raise got
        if got is None:
            raise access.QueryError("脚本 %s 未登记" % name)
        return got


def _kv(**kw):
    return [{"item": k, "value": str(v)} for k, v in kw.items()]


def _subs_failed():
    return [aggregate.SubSkillResult(skill=s, ok=False, findings=[], error="error: " + OPAQUE)
            for s in aggregate.SUB_SKILLS]


def _subs_ok():
    return [aggregate.SubSkillResult(skill=s, ok=True, findings=[], error="") for s in aggregate.SUB_SKILLS]


def _standalone(**over):
    """一个单机、归档 off、checkpoint 全是定时触发、没有复制槽的库(og5 的样子)。"""
    t = {
        "health.overview": [{"cache_hit_pct": "99.5", "numbackends": "10", "max_conn": "1000",
                             "in_recovery": "0", "oldest_xact_s": "0"}],
        "health.conn_states": [{"state": "active", "cnt": "3"}, {"state": "idle", "cnt": "5"}],
        "env.app_connections": [],          # 按应用汇总的连接(v1.6.1 r2,connapps.py)
        "health.bgwriter": [{"checkpoints_timed": "100", "checkpoints_req": "0"}],
        "health.archive_mode": [{"setting": "off"}],
        "health.wal_slots": [],
        "health.replication": [],
        "health.sync_commit": _kv(peers_configured=0, in_recovery="false", sync_commit="on", standby_names="*"),
        "health.db_concurrency": [{"deadlocks": "0", "xact_commit": "100", "xact_rollback": "0"}],
        "health.prepared_xacts": [{"cnt": "0"}],
    }
    t.update(over)
    return _Tables(t)


_LOCAL = ["overview", "conn", "logs", "repl", "concurrency"]


def _run(runner, include=(), subs=()):
    ev = health.run_health(runner, list(include), [], 10, default_thresholds(), sub_results=list(subs))
    ev.conn = "og"
    return ev


# ================================================================ N1 全部经中间件失败

def test_all_dimensions_failing_through_the_middleware_collapse_to_one_sentence():
    subs = _subs_failed()
    ev = _run(_AllFail(), subs=subs)
    assert ev.dims and all(not d.available for d in ev.dims)
    assert all("详情编号 E-" in d.note for d in ev.dims), "每维的说明照旧带详情编号(JSON 里留着)"
    out = report.render_health(ev, sub_results=subs)
    # 2026-12-01 v1.5.5:全部查不了时用公共的人话(hints.MIDDLEWARE_REASON),不再带中间件原文 —— Harbor 试跑里
    # 模型照抄原文复述「执行失败」
    for raw in ("HTTP 400", "Bad Request", "agent诊断脚本执行失败", "执行失败"):
        assert raw not in out, raw
    assert out.count(hints.MIDDLEWARE_REASON) == 1, out
    assert len(out) < 1500, len(out)
    n = len(ev.dims) + len(subs)
    assert ("这次全部 %d 项都查不了,原因相同" % n) in out
    assert "详情编号 E-" in out and "中间件团队" in out and "中间件日志" in out
    assert "总体状态：无法判断" in out and "🟢健康" not in out, "一项都没查到不能说健康"
    assert "## Overview" not in out and "## Deterministic Findings" not in out, "不出空的维度小节与发现表"
    assert hints.ITEM_SCOPE not in out, "合并后不再说「这一项…不影响其余部分」"


def test_all_failing_json_keeps_every_field_and_adds_the_unavailable_summary():
    """JSON 契约只增不减:大盘读 latest.json。"""
    subs = _subs_failed()
    ev = _run(_AllFail(), subs=subs)
    d = report.health_dict(ev, sub_results=subs)
    assert {"conn", "target", "dims", "findings", "overall", "sub_skills",
            "uncovered_capabilities", "kb_refs"} <= set(d)
    assert all(x["available"] is False and "详情编号" in x["note"] for x in d["dims"]), "每维原因照旧在 JSON 里"
    un = d["unavailable"]
    assert un["nothing_collected"] is True and un["count"] == un["total"] == len(ev.dims) + len(subs)
    assert {i["kind"] for i in un["items"]} == {"dimension", "sub_skill"}


def test_the_bytes_shrink_by_an_order_of_magnitude():
    """现场同一场景原先约 17KB(本仓库 1.5.4 代码实测 18569 字节);合并后 1KB 以内。"""
    subs = _subs_failed()
    out = report.render_health(_run(_AllFail(), subs=subs), sub_results=subs)
    assert len(out.encode("utf-8")) < 1024


def test_all_failing_says_it_in_plain_words_and_keeps_the_detail_ids():
    """2026-12-01 v1.5.5(上移到 common 的人话):全部查不了时的那一句不带中间件原文,详情编号照带、不带日志路径。"""
    subs = _subs_failed()
    ev = _run(_AllFail(), subs=subs)
    out = report.render_health(ev, sub_results=subs)
    body = out[out.index("## 无法查询的部分"):]
    assert body.count("\n- ") == 0, "全部查不了只说一句,不逐项列"
    assert re.search(r"\(详情编号 E-[0-9A-F]{6}、E-[0-9A-F]{6}、E-[0-9A-F]{6} 等 %d 个,原文在本机诊断日志\)" % len(ev.dims), body)
    for raw in ("HTTP 400", "Bad Request", "执行失败", "grmp-errors.log", hints.ITEM_SCOPE):
        assert raw not in out, raw
    assert "中间件团队" in out and "中间件日志" in out and "白名单未导入" in out
    assert len(out.encode("utf-8")) < 1024


def test_partial_failure_says_each_reason_once_and_names_the_dims():
    runner = _standalone(**{"health.overview": GrmpError(user_error(OPAQUE, "raw overview")),
                            "health.db_concurrency": GrmpError(user_error(OPAQUE, "raw conc"))})
    subs = _subs_ok()
    ev = _run(runner, include=_LOCAL, subs=subs)
    out = report.render_health(ev, sub_results=subs)
    # 部分查不了:合并那一行同样用人话,说清找谁(中间件团队);原文与单项提示照旧留在各维度的 note(JSON)里
    assert "执行失败" not in out and "HTTP 400" not in out
    assert "- 概览、事务与并发(2 项):" + hints.MIDDLEWARE_REASON in out and "中间件团队" in out
    assert all(hints.MIDDLEWARE_ONLY in d.note and "中间件团队" in d.note for d in ev.dims if not d.available)
    assert "## Overview\n\n> 不可用（原因见「无法查询的部分」）" in out
    notes = out[out.index("## Collection Notes"):]
    assert "Overview、Transactions / Concurrency" in notes and "执行失败" not in notes, "Collection Notes 只点名"
    assert "## Connections" in out and "共 8" in out, "取到的维度照常展开"


def test_the_opaque_failure_hint_is_short_and_keeps_who_to_ask():
    h = hints.explain(OPAQUE)
    assert len(h) <= 150, len(h)
    assert h.startswith(hints.ITEM_SCOPE)
    assert "中间件只回了这一句" in h and "中间件日志" in h and "中间件团队" in h
    assert "执行失败" not in h, "原文里已经有这四个字,合并成一句时不出现两遍"


def test_slowsql_both_halves_failing_for_the_same_reason_say_it_once():
    d = collectors.collect_slowsql(_AllFail(), default_thresholds(), 10)
    assert d.available is False
    assert d.note.count("执行失败") == 1 and "执行中的 SQL 取不到" not in d.note


def test_slowsql_running_half_still_attached_when_it_has_its_own_answer():
    runner = _Tables({"health.slow_sql": access.QueryError("permission denied for schema dbe_perf"),
                      "health.long_xact": []})
    d = collectors.collect_slowsql(runner, default_thresholds(), 10)
    assert d.available is False and "执行中超过" in d.note, "执行中那一半取到了,照旧并进说明"


# ================================================================ N2 一维解析出错

def test_a_value_error_in_one_collector_only_takes_down_that_dimension():
    runner = _standalone(**{"health.overview": [{"cache_hit_pct": "99.5", "numbackends": "10",
                                                 "max_conn": "1000", "in_recovery": BOOL_JAVA,
                                                 "oldest_xact_s": "0"}]})
    ev = _run(runner, include=_LOCAL)
    by = {d.dimension: d for d in ev.dims}
    bad = by[model.DIM_OVERVIEW]
    assert bad.available is False and "ValueError" in bad.note
    assert re.search(r"详情编号 E-[0-9A-F]+", bad.note), "原文进本机诊断日志,报告里给详情编号"
    assert "白名单已导入最新增量" in bad.note, "values.py 给的动作那一句留着"
    assert all(d.available for name, d in by.items() if name != model.DIM_OVERVIEW)
    out = report.render_health(ev)
    assert out.count("ValueError") == 1 and "## Connections" in out


def test_the_crash_text_goes_to_the_local_diagnostic_log(tmp_path):
    runner = _Tables({"health.overview": [{"cache_hit_pct": "1", "numbackends": "1", "max_conn": "1",
                                           "in_recovery": BOOL_JAVA, "oldest_xact_s": "0"}]})
    d = _run(runner, include=["overview"]).dims[0]
    eid = re.search(r"详情编号 (E-[0-9A-F]+)", d.note).group(1)
    log = (tmp_path / "home" / "logs" / "grmp-errors.log").read_text(encoding="utf-8")
    line = next(ln for ln in log.splitlines() if eid in ln)
    assert "Traceback" in line and BOOL_JAVA in line, "原文与堆栈在日志里"


def test_a_collector_raising_anything_does_not_abort_main(monkeypatch, capsys):
    def boom(_runner, _th, _top):
        raise KeyError("rows[0]")

    reg = collectors.registry()
    monkeypatch.setattr(collectors, "registry", lambda: [(k, boom if k == "schema" else f) for k, f in reg])
    monkeypatch.setattr(health.access, "for_conn", lambda *a, **k: _standalone())
    monkeypatch.setattr(health.aggregate, "collect_all", lambda conn, timeout: _subs_ok())
    rc = health.main(["-c", "fake", "--include", "overview,schema"])
    out = capsys.readouterr().out
    assert rc == 0 and "# Health Evidence" in out and "## Overview" in out
    assert "对象(1 项):这一维的数据处理出错，已跳过（KeyError" in out


# ================================================================ N4 超时

def test_default_run_does_not_forward_a_timeout_to_sub_skills(monkeypatch, capsys):
    seen = {}

    def fake_for_conn(conn, timeout=None):
        seen["runner"] = timeout
        return _AllFail()

    def fake_collect_all(conn, timeout):
        seen["subs"] = timeout
        return _subs_ok()

    monkeypatch.setattr(health.access, "for_conn", fake_for_conn)
    monkeypatch.setattr(health.aggregate, "collect_all", fake_collect_all)
    health.main(["-c", "fake"])
    assert seen == {"runner": None, "subs": None}
    health.main(["-c", "fake", "--timeout", "5"])
    assert seen == {"runner": 5, "subs": 5}, "用户给了才往下传"
    capsys.readouterr()


def test_sub_skill_argv_has_no_timeout_unless_the_user_gave_one(monkeypatch):
    calls = []

    class _Done:
        returncode, stdout, stderr = 0, json.dumps({"findings": []}), ""

    def fake_run(argv, **kw):
        calls.append((argv, kw))
        return _Done()

    # runner 在调用时才取 subprocess.run:换掉它就能看到默认路径真正拼出来的命令行
    monkeypatch.setattr(aggregate.subprocess, "run", fake_run)
    aggregate.collect_all("og")
    assert len(calls) == len(aggregate.SUB_SKILLS)
    for argv, kw in calls:
        assert "--timeout" not in argv
        assert kw["timeout"] == access.DEFAULT_SKILL_TIMEOUT_SECONDS + aggregate.PROCESS_GRACE_SECONDS
    calls.clear()
    aggregate.run_sub_skill("gaussdb-vacuum", "og", 45)
    argv, kw = calls[0]
    assert argv[argv.index("--timeout") + 1] == "45" and kw["timeout"] == 60


@pytest.mark.parametrize("skill", aggregate.SUB_SKILLS)
def test_sub_skills_treat_a_missing_timeout_as_not_asked_for(skill):
    """不传 --timeout 时子 skill 的 args.timeout 是 None —— access 只在显式指定时才提示
    (test_grmp_access_units 的 test_whitelist_path_stays_quiet_when_timeout_was_not_asked_for)。"""
    src = aggregate.script_path(skill).read_text(encoding="utf-8")
    assert re.search(r'add_argument\("--timeout",\s*type=int,\s*default=None\)', src), skill


def test_health_default_run_on_the_middleware_path_prints_no_timeout_notice(monkeypatch, capsys):
    """health 默认跑、经中间件:真的走一遍 access.for_conn,不打「--timeout 不会生效」;用户显式给了照旧提示。
    (子 skill 那一侧:命令行不带 --timeout → args.timeout 是 None → 同一条 access 路径,也不打。)"""
    from common.config import Connection
    conn = Connection(name="c", type="opengauss", host="127.0.0.1", port=5433, database="d", user="u",
                      driver="grmp", data_ip="127.0.0.1")
    monkeypatch.setenv(access.TOKEN_ENV, "x" * 32)
    monkeypatch.setattr(access, "resolve", lambda _name: conn)
    monkeypatch.setattr(collectors, "registry", lambda: [])          # 不取数,只看建取数器那一步
    monkeypatch.setattr(health.aggregate, "collect_all", lambda _c, _t: _subs_ok())
    health.main(["-c", "c"])
    assert "不会生效" not in capsys.readouterr().err
    health.main(["-c", "c", "--timeout", "5"])
    assert "不会生效" in capsys.readouterr().err, "用户显式给了 --timeout 照旧提示"


# ================================================================ N3 知识库未接入

def test_unattached_kb_adds_no_section_to_any_health_report():
    subs = _subs_ok()
    out = report.render_health(_run(_standalone(), include=_LOCAL, subs=subs), sub_results=subs)
    assert "知识库" not in out
    subs = _subs_failed()
    assert "知识库" not in report.render_health(_run(_AllFail(), subs=subs), sub_results=subs)


# ================================================================ N10 环境维度

def test_a_standalone_database_puts_the_environment_dims_on_one_line_each():
    ev = _run(_standalone(), include=_LOCAL)
    out = report.render_health(ev)
    env = out[out.index("## 环境说明"):]
    env = env[:env.index("\n## ")]
    assert "- 复制：单机部署，同步提交不适用" in env
    assert "- Checkpoint/WAL/归档：checkpoint req 占比 0%、归档 off" in env
    assert len([ln for ln in env.splitlines() if ln.startswith("- ")]) == 2
    assert "## Replication / Standby" not in out and "## Checkpoint / WAL / Archiving" not in out
    assert "| standby |" not in out and "| checkpoint timed/req |" not in out, "不出整张表"
    logs = next(d for d in report.health_dict(ev)["dims"] if d["dimension"] == model.DIM_LOGS)
    assert ["archive_mode", "off"] in logs["rows"], "JSON 的 rows 不变"


def test_an_environment_dim_with_a_finding_is_expanded():
    slot = {"slot_name": "logical_s1", "slot_type": "logical", "database": "", "active": "f", "lag_bytes": "1024"}
    out = report.render_health(_run(_standalone(**{"health.wal_slots": [slot]}), include=_LOCAL))
    assert "## Checkpoint / WAL / Archiving" in out and "| checkpoint timed/req |" in out
    assert "- 复制：单机部署，同步提交不适用" in out, "复制维还是一行"


def test_a_roach_slot_is_named_as_the_backup_softwares_without_downgrading():
    th = default_thresholds()
    rows = [{"slot_name": "gs_roach_full_1", "active": "f", "lag_bytes": str(648 << 30)},
            {"slot_name": "gs_roach_inc", "active": "t", "lag_bytes": str(th.slot_lag_warn + 1)},
            {"slot_name": "dn_6002", "active": "f", "lag_bytes": "0"}]
    d = model.DimResult(dimension=model.DIM_LOGS)
    collectors._wal_slots(_Tables({"health.wal_slots": rows}), th, d)
    by = {f.metric: f for f in d.findings}
    roach_inactive, roach_lag = by["复制槽 gs_roach_full_1"], by["复制槽 gs_roach_inc 落后"]
    for f in (roach_inactive, roach_lag):
        assert "这是备份软件(Roach)的复制槽" in f.evidence
        assert f.severity == model.Severity.WARN, "判级不变"
    assert roach_inactive.code == "WAL_SLOT_INACTIVE" and roach_lag.code == "WAL_SLOT_LAG"
    assert "Roach" not in by["复制槽 dn_6002"].evidence


def test_a_cluster_line_says_how_many_standbys_and_how_commit_waits():
    rows = [{"application_name": "dn_6002", "client_addr": "x", "state": "Streaming", "sync_state": "Sync",
             "lag_bytes": "0"}]
    runner = _Tables({"health.replication": rows,
                      "health.sync_commit": _kv(peers_configured=1, in_recovery="false",
                                                sync_commit="on", standby_names="*")})
    d = collectors.collect_repl(runner, default_thresholds(), 10)
    assert d.findings == [] and d.brief == "1 个备库均在流复制、延迟在阈值内；1 个同步备在线"
    assert "synchronous_commit=on" in d.headline, "取值照旧在抬头(进 JSON)"


def test_current_value_mark_survives_the_one_line_form():
    d = model.DimResult(dimension=model.DIM_REPL, headline="h", brief="单机部署，同步提交不适用")
    marked = health._as_current_value(d)
    assert marked.brief.startswith(health.CURRENT_VALUE_MARK) and marked.headline.startswith(health.CURRENT_VALUE_MARK)
    assert d.brief == "单机部署，同步提交不适用", "原对象不改"


# ================================================================ 检查时间(2026-12-01 v1.5.5,Harbor D05)

def test_the_report_says_when_it_was_checked(monkeypatch):
    """健康的库简短作答时要说「什么时候查的」:抬头一行,JSON 只加字段。全挂的那一句话报告里也有。"""
    monkeypatch.setattr(health, "_clock", lambda: "2026-12-01 14:32:05")
    ev = _run(_standalone(), include=_LOCAL)
    out = report.render_health(ev)
    # 这个假库没有 health.live_counters(取不到库的钟点):退回本机时间并注明(v1.6.1 r2)
    assert out.startswith("# Health Evidence — og\n检查时间：2026-12-01 14:32:05（本机时间）\n")
    assert report.health_dict(ev)["checked_at"] == "2026-12-01 14:32:05"
    subs = _subs_failed()
    assert "检查时间：2026-12-01 14:32:05" in report.render_health(_run(_AllFail(), subs=subs), sub_results=subs)
    assert "checked_at" not in model.HealthEvidence().to_dict(), "时段体检等不填的,JSON 形状不变"
