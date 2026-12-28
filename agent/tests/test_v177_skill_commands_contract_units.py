"""1.7.7 改到的命令按 SKILL.md 的原样写法补的契约单测(api 模式:会话带 --session,或首诊自带登录)。

发布规范要求改到的命令按 SKILL.md 的原样写法补单测。已有用例覆盖的这里不重复:
  · triage --alias / --ip --database / 不带目标 / --session 复用与换实例:test_triage_autologin_cli_units.py;
  · render --session … 的【能查先查】与持久状态升级:test_evidence_probe_first_units.py、test_gate_persistent_state_units.py;
  · kb.py query --q "<问题>" [--alias <别名>]:test_kb_query_needs_q_units.py。
这里补上缺的几条:
  · diagnose.py triage --alias <别名> --database <库名> --query-stdin(SKILL.md「说了业务库再加 --database」):
    按给的库登录,回包里后面的 detail / render 命令都带新句柄,首诊必查也在新句柄、本次台账上跑;
  · diagnose.py triage --session <句柄> --query-stdin <<'QUESTION'(多行原话):复用会话不登录,必查按标准输入里的原话挑;
  · whitelist.py search --session <句柄> --ledger <本轮台账> --need … --sql-stdin <<'SQL':命中的可执行条目记进台账,
    接着 render --session <句柄> --ledger <台账> --judgment=- 据此先拦一次(退出码 3、输出以【能查先查】开头、
    不出素材、不占修正次数),原样重交放行,缺口写「可用 … 补查」;
  · whitelist.py propose --session <句柄> --ledger <本轮台账> --json-stdin <<'JSON':SQL 里按 relkind = 'p' 筛分区表、
    remedy 写 SET LOGGED 都退回(退出码 3),不登记、不占申请次数;
  · diagnose.py plan-branch --session <句柄> --ledger <台账路径> --pid <pid>:运行态计划的采集时刻按库钟写。
"""
import datetime
import io
import json
import pathlib
import re
import time

from common import session
from common.config import Connection
from common.env_profile import store
from common.env_profile.schema import DbClock, EnvProfile
from common.evidence import load_ledger, probe_first, save_ledger
from common.evidence.ledger import EvidenceItem, EvidenceLedger
from common.evidence.schema import StructuredJudgment
from common.grmp.client import Operation, OperationParam
from common.triage import must_check_run as tmc_run
from common.triage import runtime_plan
from common.wl import budget, cmds, proposals
from common.wl import settings as wl_settings
from test_kb_version_facts_units import FIXED_DECIDES, FIXED_SQL, THC_SQL, _input
from test_triage_autologin_cli_units import _env
from test_triage_detail_units import diagnose_cli
from test_wl_cli_units import WL, Client, Runner

XID_QUESTION = ("核心库的跑批都报错退出了，报错原文：\n"
                "ERROR:  Can't fit xid into page. relation \"pg_attribute\"\n"
                "帮我查一下原因")
API_CONN = Connection(name="api", type="gaussdb", host="grmp", port=5432, database="postgres", user="u", driver="grmp",
                      data_ip="10.0.0.9")
INSTANCE = "10.0.0.9__postgres"


# ---------------------------------------------------------------- diagnose.py triage(首诊自带登录、必查)

def _triage_stdin(cli, monkeypatch, capsys, question, *argv):
    """SKILL.md 的写法:diagnose.py triage <目标> --query-stdin <<'QUESTION' … QUESTION。"""
    monkeypatch.setattr("sys.stdin", io.StringIO(question + "\n"))
    code = cli.main(["triage", *argv, "--query-stdin"])
    out = capsys.readouterr()
    body, _, clock = out.out.rpartition("GSDB_TRIAGE_CLOCK ")
    return code, body, json.loads(clock) if clock else {}


def _must_checks_on(cli, monkeypatch):
    """打开首诊必查;执行换成记下调用(哪几项、哪份台账、哪个句柄)的假函数,真实执行见 test_must_check_run_units.py。"""
    monkeypatch.delenv("GSDB_MUST_CHECK", raising=False)
    ran = []

    def fake_run(checks, _ledger, ledger_path, handle):
        ran.append(([c.argv for c in checks], ledger_path, handle))
        return tmc_run.Outcome(tmc_run.HEAD + "\n$ record -- gaussdb-vacuum\n- [E9] catalog_xmin = 7017966380\n",
                               ("xid",), executed=(("gaussdb-vacuum",),))
    monkeypatch.setattr(cli, "_run_must_checks", fake_run)
    return ran


def test_triage_alias_with_database_logs_in_there_and_later_commands_carry_the_new_handle(tmp_path, monkeypatch, capsys):
    cli, logins = _env(tmp_path, monkeypatch)
    ran = _must_checks_on(cli, monkeypatch)
    code, body, clock = _triage_stdin(cli, monkeypatch, capsys, XID_QUESTION,
                                      "--alias", "db-standby1", "--database", "appdb")
    handle, ledger = clock["session"], clock["ledger_file"]
    assert code == 0 and logins == [["--alias", "db-standby1", "--database", "appdb"]]
    assert body.startswith("# 已登录\n\n**会话句柄：`%s`**（10.0.0.10 / appdb）" % handle), body[:200]
    assert "/10.0.0.10__appdb/" in ledger, "首诊在新会话的实例与库上取数、建台账"
    commands = [ln for ln in body.splitlines() if "diagnose.py " in ln and " --session " in ln]
    assert {"detail", "render"} <= {ln.split("diagnose.py ", 1)[1].split()[0] for ln in commands}, commands
    assert all(" --session %s --ledger %s " % (handle, ledger) in ln for ln in commands), commands
    assert ran == [([("gaussdb-vacuum",)], ledger, handle)], "首诊必查在新句柄、本次台账上跑"
    assert body.endswith(clock["submission"]) and " render --session %s " % handle in clock["submission"]


def test_triage_session_with_a_multiline_question_on_stdin_reuses_it_and_picks_checks_from_the_text(
        tmp_path, monkeypatch, capsys):
    cli, logins = _env(tmp_path, monkeypatch)
    ran = _must_checks_on(cli, monkeypatch)
    handle = session.save(Connection(name="api", type="gaussdb", host="grmp", port=5432, database="coredb", user="u",
                                     driver="grmp", data_ip="10.0.0.9"))
    code, body, clock = _triage_stdin(cli, monkeypatch, capsys, XID_QUESTION, "--session", handle)
    assert code == 0 and logins == [] and clock["session"] == handle and not body.startswith("# 已登录")
    assert load_ledger(clock["ledger_file"]).query_text == XID_QUESTION, "heredoc 里的多行原话原样进台账"
    assert [argv for argv, _path, _h in ran] == [[("gaussdb-vacuum",)]] and ran[0][2] == handle, \
        "报错原文在第二行:必查按标准输入里的整段原话挑"
    submission = clock["submission"]
    assert body.endswith(submission) and tmc_run.HEAD in body[:len(body) - len(submission)]


# ---------------------------------------------------------------- whitelist.py search / propose(api 会话)

def _api_session(tmp_path, monkeypatch, ops=()):
    """真写一条 api 会话(GRMP 中间件),只把中间件客户端换成假的;返回句柄与 runner_for 收到的连接。"""
    monkeypatch.setenv("GSDB_HOME", str(tmp_path / "home"))
    monkeypatch.setenv("GSDB_REPORTS_DIR", str(tmp_path / "reports"))
    monkeypatch.setenv("GSDB_KB_DIR", str(tmp_path / "no-kb"))
    for key in ("GSDB_WL_MODE", "GSDB_WL_BUDGET", "INSPECT_HOME", "GSDB_RENDER_UNTIL_MS", "GSDB_RENDER_CALL"):
        monkeypatch.delenv(key, raising=False)
    monkeypatch.setenv(session.ENV_HANDLE, "")
    monkeypatch.delenv(session.ENV_HANDLE)            # apply_session_arg 会写这个变量:登记好,用例结束时还原
    monkeypatch.setattr(session, "_selected", None)
    handle = session.save(API_CONN)
    seen = []
    runner = Runner(Client(ops))
    monkeypatch.setattr(cmds.access, "runner_for", lambda conn, **_kw: seen.append(conn) or runner)
    return handle, seen


INDEX_NEED = "核实 acct.t_trade 上各索引（含全局索引）的 indisusable 和 indisvalid 有效性状态"
INDEX_DRAFT = ("SELECT indexrelid::regclass AS index_name, indisusable, indisvalid FROM pg_index "
               "WHERE indrelid = 'acct.t_trade'::regclass")
INDEX_OPS = [Operation("8030", "索引有效性", "SQL",
                       "SELECT indexrelid, indrelid, indisusable, indisvalid FROM pg_index LIMIT {{limit}}",
                       params=(OperationParam("limit", "Integer", False, "100"),))]
SLOW = EvidenceItem("E41", "triage.top_sql", "此刻（检查于 2026-12-25 00:36:45），acct.t_trade 上按 trade_no 的查询平均耗时 1830 ms",
                    category="sql", metric="mean_time_ms", value=1830, objects=("acct.t_trade",), ts="2026-12-25 00:36:45")
POTENTIAL = {"status": "potential", "root_causes": [{
    "title": "分区维护后 acct.t_trade 的索引可能失效，按 trade_no 查询变慢", "primary_object": "acct.t_trade",
    "evidence_ids": ["E41"], "missing": "ux_trade_no 与 ix_trade_date 的 indisvalid 有效性无法确认"}], "actions": []}


def _render(cli, monkeypatch, capsys, handle, path):
    """SKILL.md 的写法:diagnose.py render --session <句柄> --ledger <台账路径> --judgment=- <<'JSON'。"""
    judgment = StructuredJudgment.from_dict(POTENTIAL).to_dict()
    monkeypatch.setattr("sys.stdin", io.StringIO(json.dumps(judgment, ensure_ascii=False)))
    code = cli.main(["render", "--session", handle, "--ledger", path, "--judgment=-"])
    return code, capsys.readouterr().out


def test_search_with_session_and_ledger_records_hits_that_render_then_asks_to_probe_first(tmp_path, monkeypatch, capsys):
    handle, seen = _api_session(tmp_path, monkeypatch, INDEX_OPS)
    path = str(save_ledger(EvidenceLedger("20261225-003533-a5f8cd7897dd", INSTANCE, "openGauss 5.0.3", items=(SLOW,),
                                          query_text="按 trade_no 查 acct.t_trade 的接口上午分区维护后变慢",
                                          started_at=time.time() - 5)))
    monkeypatch.setattr("sys.stdin", io.StringIO(INDEX_DRAFT + "\n"))
    assert WL.main(["search", "--session", handle, "--ledger", path, "--need", INDEX_NEED, "--sql-stdin"]) == 0
    assert "下一步" in capsys.readouterr().out
    assert [(c.data_ip, c.database) for c in seen] == [("10.0.0.9", "postgres")], "按 --session 指名的会话取数"
    found = load_ledger(path).wl_found
    assert [(f["id"], f["need"]) for f in found] == [("8030", INDEX_NEED)], "命中的可执行条目记进本轮台账"

    cli = diagnose_cli()
    code, out = _render(cli, monkeypatch, capsys, handle, path)
    assert code == 3 and out.startswith(probe_first.HOLD_TITLE), out[:300]
    assert "record --session %s --ledger %s -- gaussdb-whitelist run --id 8030" % (handle, path) in out
    assert "证据门校验通过" not in out and "### 写作要求" not in out, "这一步不出写作素材"
    held = load_ledger(path)
    assert held.probe_held is True and held.retry_count == 0, "只拦一次,不占证据门的修正次数"

    code, out = _render(cli, monkeypatch, capsys, handle, path)
    assert code == 0 and probe_first.HOLD_TITLE not in out, "原样重交一次就不再拦"
    assert "可用 #8030 补查" in out, out[-1500:]


def _propose(monkeypatch, capsys, handle, path, body):
    """SKILL.md 的写法:whitelist.py propose --session <句柄> --ledger <本轮台账> --json-stdin <<'JSON'。"""
    monkeypatch.setattr("sys.stdin", io.StringIO(json.dumps(body, ensure_ascii=False)))
    code = WL.main(["propose", "--session", handle, "--ledger", path, "--json-stdin", "--format", "json"])
    return code, json.loads(capsys.readouterr().out)


def _proposes_left(handle, path):
    return budget.load(handle, path, wl_settings.load().budget, instance_key=INSTANCE).remaining("propose")


def test_propose_refuses_relkind_p_and_a_set_logged_remedy_without_registering(tmp_path, monkeypatch, capsys):
    handle, _seen = _api_session(tmp_path, monkeypatch)
    path = str(save_ledger(EvidenceLedger("20261225-012000-a5da480cd649", INSTANCE, "openGauss 5.0.3，PG 兼容，主库",
                                          query_text="重启以后报表中间表 rpt.t_summary_mid 里的数据全没了")))
    base = _input(FIXED_SQL, FIXED_DECIDES)
    good = {"sql": FIXED_SQL, "purpose": base.purpose, "gap": base.gap, "decides": FIXED_DECIDES, "impact": base.impact,
            "params": ["limit:Integer:返回行数上限:100"]}
    before, ledger_bytes = _proposes_left(handle, path), pathlib.Path(path).read_bytes()

    code, out = _propose(monkeypatch, capsys, handle, path, {**good, "sql": THC_SQL})
    assert code == 3 and out["error"] == "申请检查不过", out
    assert any("parttype" in p and "relkind = 'r'" in p for p in out["problems"]), out["problems"]

    code, out = _propose(monkeypatch, capsys, handle, path, {**good, "remedy": "ALTER TABLE rpt.t_summary_mid SET LOGGED"})
    problems = "\n".join(out["problems"])
    assert code == 3 and "SET LOGGED" in problems and "新建普通表" in problems and "不占申请次数" in problems, out

    assert _proposes_left(handle, path) == before and proposals.select([]) == [], "退回的不登记、不占申请次数"
    assert pathlib.Path(path).read_bytes() == ledger_bytes, "退回的申请不记进台账"
    code, out = _propose(monkeypatch, capsys, handle, path, good)
    assert code == 0 and out["status"] == "new" and _proposes_left(handle, path) == before - 1, "对照:改好的申请照常登记"


# ---------------------------------------------------------------- diagnose.py plan-branch --pid(采集时刻按库钟)

DB_TS = re.compile(r"^\d{4}-\d{2}-\d{2} \d{2}:\d{2}:\d{2}$")


def test_plan_branch_pid_with_session_stamps_the_runtime_plan_on_the_db_clock(tmp_path, monkeypatch, capsys):
    from test_triage_running_cancel_units import _plan_branch_pid

    key, offset = "10.0.0.9__coredb", 22 * 60 + 15        # 库钟比容器 UTC 快 22 小时 15 分(与 db_clock 单测同一偏移)
    profile = EnvProfile(instance_key=key, built_at="2026-12-25T01:08:13+08:00",
                         db_clock=DbClock(offset_min=offset, measured_utc="2026-12-24T17:08:13Z"))
    monkeypatch.setattr(store, "load_profile", lambda k: profile if k == key else None)
    _result, ledger, out = _plan_branch_pid(tmp_path, monkeypatch, capsys)      # plan-branch --session h9 --ledger … --pid …
    plan = ledger.items[-1]
    assert plan.source == runtime_plan.PLAN_SOURCE and out.startswith("已记入台账 %s：" % plan.id)
    assert DB_TS.match(plan.ts), "带时区的容器钟点没换成库钟点: " + plan.ts
    want = datetime.datetime.now(datetime.timezone.utc).replace(tzinfo=None) + datetime.timedelta(minutes=offset)
    assert abs((want - datetime.datetime.strptime(plan.ts, "%Y-%m-%d %H:%M:%S")).total_seconds()) < 60, plan.ts
