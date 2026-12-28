"""权限类问题的首诊必查(v1.7.7 第 15 轮,common/triage/must_check.py 的 privilege):只说「报 permission denied」也要查。

现场(第 14 轮 H-WLC-04-loop RPNLXbM / DVEq9Qe):题面只写「一部分查询报 permission denied」,没跟 for schema / relation,
原正则只认 `permission denied for (schema|relation|table)`,首诊不当场检索角色权限;模型另花一轮加载白名单技能、
再检索、核对、执行,到截止线还没提交。现在单独的 permission denied 也算权限类;操作系统层面的
「文件 / 目录 / ssh 报 Permission denied」不算(反例)。题面夹具:fixtures/v177/r15_wl/wlc04_question.json。
"""
import io
import json
import pathlib

from common import session
from common.config import Connection
from common.triage import must_check
from common.triage import must_check_run as tmc_run
from test_triage_autologin_cli_units import _env

FIXTURES = pathlib.Path(__file__).resolve().parent / "fixtures" / "v177" / "r15_wl"
WLC04 = json.loads((FIXTURES / "wlc04_question.json").read_text(encoding="utf-8"))["question"]


def _kinds(text):
    return [c.kind for c in must_check.plan(text)]


def test_bare_permission_denied_in_the_wlc04_question_looks_up_role_privileges():
    checks = must_check.plan(WLC04)
    assert [c.kind for c in checks] == ["privilege"], checks
    assert checks[0].lookup and "schema_usage" in checks[0].need and "can_read" in checks[0].need


def test_database_privilege_wordings_still_count():
    for text in ("报表账号查 acct.t_account 报 permission denied for relation t_account",
                 "WDR 报告报 permission denied for schema snapshot",
                 "报错：permission denied，帮我看缺什么权限",
                 "应用日志里是 ERROR: permission denied",
                 "rpt_user 查这张表提示权限不足"):
        assert _kinds(text) == ["privilege"], text


def test_operating_system_permission_denied_is_not_a_database_privilege_question():
    for text in ('数据库起不来，日志里 FATAL:  could not open file "global/pg_filenode.map": Permission denied',
                 "bash: ./gs_om: Permission denied，帮我看下怎么回事",
                 "跳板机 ssh 到数据库主机报 Permission denied (publickey,password)",
                 "归档写不进 /data/archive/wal/ 目录，报 Permission denied",
                 "cp: cannot create regular file '/data/backup/x.tar': Permission denied"):
        assert "privilege" not in _kinds(text), text


def test_triage_session_with_the_wlc04_question_runs_the_privilege_lookup_on_that_handle(tmp_path, monkeypatch, capsys):
    """SKILL.md 原样写法:diagnose.py triage --session <句柄> --query-stdin <<'QUESTION'(api 会话)。"""
    cli, logins = _env(tmp_path, monkeypatch)
    monkeypatch.delenv("GSDB_MUST_CHECK", raising=False)
    monkeypatch.setattr(cli, "_lookup_allowed", lambda: True)
    ran = []

    def fake_run(checks, _ledger, ledger_path, handle):
        ran.append(([(c.kind, c.argv, c.need) for c in checks], ledger_path, handle))
        return tmc_run.Outcome(tmc_run.HEAD + "\n白名单检索「实际角色的模式 USAGE 和表 SELECT 权限」：执行 #8021。\n",
                               ("privilege",), executed=(("gaussdb-whitelist",),))

    monkeypatch.setattr(cli, "_run_must_checks", fake_run)
    handle = session.save(Connection(name="api", type="gaussdb", host="grmp", port=5432, database="postgres", user="u",
                                     driver="grmp", data_ip="10.0.0.9"))
    monkeypatch.setattr("sys.stdin", io.StringIO(WLC04))
    code = cli.main(["triage", "--session", handle, "--query-stdin"])
    out = capsys.readouterr().out
    body, _, clock = out.rpartition("GSDB_TRIAGE_CLOCK ")
    assert code == 0 and logins == [], out[-600:]
    assert len(ran) == 1 and ran[0][2] == handle and ran[0][1] == json.loads(clock)["ledger_file"], ran
    (kind, argv, need), = ran[0][0]
    assert kind == "privilege" and argv == ("gaussdb-whitelist",) and "schema_usage" in need, ran
    assert tmc_run.HEAD in body
