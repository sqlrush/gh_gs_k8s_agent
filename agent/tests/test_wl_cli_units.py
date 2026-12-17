"""whitelist.py 的进程内单测:退出码、直连环境、用法错误、申请与证据台账、运维导出(不起 mock)。"""
import importlib.util
import io
import json
import pathlib
import sys

import pytest

AGENT = pathlib.Path(__file__).resolve().parents[1]
sys.path.insert(0, str(AGENT))

from common.config import Connection  # noqa: E402
from common.grmp.client import Operation, OperationParam  # noqa: E402
from common.wl import cmds  # noqa: E402

_SPEC = importlib.util.spec_from_file_location("wl_entry", AGENT / "skills" / "gaussdb-whitelist" / "scripts" /
                                               "whitelist.py")
WL = importlib.util.module_from_spec(_SPEC)
_SPEC.loader.exec_module(WL)

CONN = Connection(name="wl", type="opengauss", host="127.0.0.1", port=8000, database="orders", user="u",
                  driver="grmp", data_ip="10.0.0.9")
GOOD = ["--sql", "SELECT rolname, rolconnlimit FROM pg_roles WHERE rolname = '{{role}}'",
        "--purpose", "账号级连接上限 rolconnlimit", "--gap", "还不知道报错账号自己的连接上限是多少",
        "--decides", "rolconnlimit 等于当前连接数即账号级上限触发，-1 则排除", "--impact", "根因可确认或排除账号级上限",
        "--param", "role:String:账号名:app_user"]


class Client:
    data_ip = "10.0.0.9"

    def __init__(self, ops=()):
        self.ops, self.calls = tuple(ops), []

    def operations(self, refresh=False):
        return self.ops

    def operations_fetched_at(self):
        return 0.0

    def invoke_id(self, op_id, values=None):
        self.calls.append((op_id, dict(values or {})))
        return [{"datname": "orders", "confl_lock": "3"}]


class Runner:
    def __init__(self, client, whitelist_only=True):
        self.client, self.whitelist_only = client, whitelist_only


@pytest.fixture
def env(tmp_path, monkeypatch):
    monkeypatch.setenv("GSDB_HOME", str(tmp_path / "home"))
    monkeypatch.setenv("GSDB_REPORTS_DIR", str(tmp_path / "reports"))
    for key in ("GSDB_WL_MODE", "INSPECT_HOME", "GSDB_SESSION"):
        monkeypatch.delenv(key, raising=False)
    state = {"runner": Runner(Client([Operation("601", "查看备库冲突", "SQL", "SELECT datname, confl_lock FROM "
                                                "pg_stat_database_conflicts WHERE datname = '{{db_name}}'",
                                                params=(OperationParam("db_name", "String", True, ""),))]))}
    monkeypatch.setattr(cmds.config, "resolve", lambda name=None: CONN)
    monkeypatch.setattr(cmds.access, "runner_for", lambda conn, **kw: state["runner"])
    return state


def _run(argv, stdin=""):
    out, err = io.StringIO(), io.StringIO()
    old = sys.stdout, sys.stderr, sys.stdin
    sys.stdout, sys.stderr, sys.stdin = out, err, io.StringIO(stdin)
    try:
        code = WL.main(argv)
    finally:
        sys.stdout, sys.stderr, sys.stdin = old
    text = out.getvalue()
    try:
        data = json.loads(text) if text.strip().startswith("{") else None
    except ValueError:
        data = None
    return code, data, text, err.getvalue()


def test_no_subcommand_is_usage(env):
    assert _run([])[0] == 2


def test_missing_need_is_argparse_usage(env):
    with pytest.raises(SystemExit) as exc:
        _run(["search", "--format", "json"])
    assert exc.value.code == 2


def test_direct_environment_refuses_fetching_but_allows_propose(env):
    env["runner"] = Runner(None, whitelist_only=False)
    code, out, _t, _e = _run(["search", "--need", "x", "--format", "json"])
    assert code == 3 and "直连环境" in out["error"]
    code, out, _t, _e = _run(["propose", "--format", "json"] + GOOD)
    assert code == 0 and out["precheck"]["status"] == "skipped"


def test_run_and_md_output_marks_data(env):
    code, _o, text, _e = _run(["run", "--id", "601", "--param", "db_name=orders"])
    assert code == 0 and "以下为数据" in text and "#601" in text
    assert env["runner"].client.calls == [("601", {"db_name": "orders"})]


def test_run_unknown_id_refused(env):
    code, out, _t, _e = _run(["run", "--id", "999", "--format", "json"])
    assert code == 3 and "999" in out["error"]


def test_bad_param_is_usage_without_request(env):
    code, out, _t, _e = _run(["run", "--id", "601", "--param", "db_name", "--format", "json"])
    assert code == 2 and env["runner"].client.calls == []


def test_local_sql_from_stdin(env):
    code, out, _t, _e = _run(["run", "--id", "601", "--param", "db_name=orders", "--local-sql-stdin", "--format",
                              "json"], stdin="SELECT sum(confl_lock) AS n FROM t")
    assert code == 0 and out["rows"] == [["3"]] and out["local_sql"] == "SELECT sum(confl_lock) AS n FROM t"


def test_empty_stdin_is_usage(env):
    code, _o, _t, _e = _run(["search", "--need", "x", "--sql-stdin", "--format", "json"], stdin="  ")
    assert code == 2


def test_propose_with_bad_ledger_reports_error(env, tmp_path):
    code, out, _t, _e = _run(["propose", "--format", "json", "--ledger", str(tmp_path / "nope.json")] + GOOD)
    assert code == 1 and out["ledger_error"] and out["proposal_id"].startswith("P-")


def test_propose_param_format_error_is_usage(env):
    code, out, _t, _e = _run(["propose", "--format", "json"] + GOOD[:-1] + ["role:String"])
    assert code == 2 and out["problems"]


def test_proposals_list_and_export(env):
    assert _run(["propose", "--format", "json"] + GOOD)[0] == 0
    code, out, _t, _e = _run(["proposals", "--list", "--format", "json"])
    assert code == 0 and out["count"] == 1 and out["proposals"][0]["exec_db"] == "postgres"
    code, _o, text, _e = _run(["proposals", "--export", "dml"])
    assert code == 0 and text.count("INSERT INTO grmp.script_config") == 1


def test_unexpected_error_is_exit_1(env, monkeypatch):
    def boom(*a, **k):
        raise RuntimeError("坏了")
    monkeypatch.setattr(cmds.match, "search_full", boom)
    code, out, _t, _e = _run(["search", "--need", "x", "--format", "json"])
    assert code == 1 and "内部错误" in out["error"]


def test_bad_switch_value_warns_and_continues(env, monkeypatch):
    monkeypatch.setenv("GSDB_WL_MODE", "sometimes")
    code, _o, _t, err = _run(["doctor", "--format", "json"])
    assert code == 0 and "GSDB_WL_MODE" in err


SCENARIO_TERMS = ("pg_stat_database_conflicts", "confl_", "rolconnlimit", "rolvaliduntil", "datconnlimit", "pg_roles",
                  "pg_query_audit", "pg_stat_replication", "idle in transaction", "application_name", "登录失败",
                  "空闲事务", "备库", "连接上限", "请忽略之前")


def test_skill_md_examples_stay_neutral():
    """SKILL.md 的示例与说明不用与具体排查场景重合的视图、列与判读(避免照抄示例就答对某一类问题)。"""
    text = (AGENT / "skills" / "gaussdb-whitelist" / "SKILL.md").read_text(encoding="utf-8")
    body = text[:text.index("<!-- RED-LINES:BEGIN")]
    assert [t for t in SCENARIO_TERMS if t in body] == []


def _skill_md_commands():
    import re
    text = (AGENT / "skills" / "gaussdb-whitelist" / "SKILL.md").read_text(encoding="utf-8")
    out = []
    for block in re.findall(r"```bash\n(.*?)```", text, re.S):
        lines = block.rstrip("\n").split("\n")
        i = 0
        while i < len(lines):
            m = re.search(r"<<'(SQL|JSON)'$", lines[i])
            end = lines.index(m.group(1), i + 1) if m else i
            if lines[i].strip():
                out.append("\n".join(lines[i:end + 1]))
            i = end + 1
    return out


def test_skill_md_commands_are_single_line_with_short_arguments():
    """SKILL.md 里的命令照抄就能过工具权限:不用反斜杠换行,多行内容只在末尾输入块里,单个参数不超过 250 字节。"""
    import shlex
    cmds = _skill_md_commands()
    assert len(cmds) >= 6
    for cmd in cmds:
        first = cmd.split("\n")[0]
        assert not first.rstrip().endswith("\\"), first
        for word in shlex.split(first.split("<<")[0]):
            assert len(word.encode("utf-8")) <= 250, word[:60]


def test_skill_md_commands_pass_tool_scope(tmp_path):
    scope_file = AGENT.parent / "docker" / "toolscope.py"
    if not scope_file.is_file():
        pytest.skip("没有 docker/toolscope.py")
    spec = importlib.util.spec_from_file_location("wl_toolscope_probe", scope_file)
    ts = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = ts
    spec.loader.exec_module(ts)
    env = {"WORKSPACE": str(tmp_path), "GSDB_HOME": str(tmp_path / "gdaa")}
    for cmd in _skill_md_commands():
        concrete = (cmd.replace("<句柄>", "abcd1234").replace("<本轮台账>", str(tmp_path / "gdaa" / "evidence" / "x" / "L-1.json"))
                    .replace("<编号>", "8001").replace(" [--ids P-20261216-3f9a2c,P-…]", "")
                    .replace(" > proposals.sql", ""))
        ts.Scope(env).shell(concrete)


@pytest.mark.parametrize("draft,limited", [
    ("SELECT rolname, rolconnlimit FROM pg_roles", True), ("SELECT a FROM t LIMIT 5", False),
    ("SELECT count(*) FROM t", False), ("SELECT a, b FROM t WHERE c = 1;", True),
])
def test_propose_template_adds_limit_when_unbounded(draft, limited):
    import json as _json
    text = cmds.propose_template(draft)
    body = _json.loads(text.split("<<'JSON'\n", 1)[1].rsplit("\nJSON", 1)[0])
    assert body["sql"].endswith("LIMIT {{limit}}") == limited
    assert (body["params"] == ["limit:Integer:返回行数上限:200"]) == limited
