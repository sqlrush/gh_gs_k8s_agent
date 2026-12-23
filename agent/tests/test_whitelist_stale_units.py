"""白名单没对齐要一眼看到(v1.5.9)。

11-30、12-03 两次现场问题都是中间件没导白名单增量。12-03:health.unused_index 还是 11-25 之前的旧 SQL,M 兼容库上
布尔列 indisprimary 取回 [B@…,健康检查只报「布尔列转换错误」,要模型去猜「请导入最新增量」。
钉住:健康检查 / 登录(部署自检见 test_selfcheck_units)认出「没登记」与「还是旧版本」时,输出里写明哪条脚本、
属于哪份增量、最省事怎么对齐(scripts-align.sql 第一部分整段、第二部分只补没登记的);健康检查认出的按实例记下,
登录读得到;输出里不出现中间件端口与接口路径。
"""
from __future__ import annotations

import importlib.util
import json
import pathlib
import sys

import pytest

_ROOT = pathlib.Path(__file__).resolve().parents[1]
_HEALTH = _ROOT / "skills" / "gaussdb-health" / "scripts"
_LOGIN = _ROOT / "skills" / "gaussdb-login" / "scripts"

for _m in ("model", "thresholds", "util", "collectors", "report", "health", "aggregate", "render", "wal",
           "walslots", "running_sql", "counters", "window"):
    sys.modules.pop(_m, None)
sys.path.insert(0, str(_HEALTH))
sys.path.insert(0, str(_ROOT))

import health  # noqa: E402
from common import session  # noqa: E402
from common.config import Connection  # noqa: E402
from common.grmp import stale  # noqa: E402
from common.grmp.errors import QueryError  # noqa: E402
from common.grmp.registry import Registry  # noqa: E402

JAVA = "[B@276fe535"                              # 12-03 现场照片里的取值
IP = "10.0.0.9"
CONN = Connection(name="10-0-0-9-appdb", type="gaussdb", host="127.0.0.1", port=8769, database="appdb",
                  user="grmp", driver="grmp", data_ip=IP, app="api")


@pytest.fixture(autouse=True)
def _home(monkeypatch, tmp_path):
    monkeypatch.setenv("GSDB_HOME", str(tmp_path / "home"))
    monkeypatch.setenv("GSDB_KB_DIR", str(tmp_path / "no-kb"))
    monkeypatch.delenv("GSDB_REPORTS_DIR", raising=False)
    monkeypatch.delenv("GSDB_USER_ID", raising=False)


class _Client:
    def __init__(self, unregistered=()):
        self.unregistered = set(unregistered)

    def registered(self, name):
        return name not in self.unregistered


class _Runner:
    """中间件取数器替身:client 回答登记了没有;rows 按脚本给结果,没给的抛 QueryError(这一项查不了)。"""

    def __init__(self, rows=None, unregistered=()):
        self.client = _Client(unregistered)
        self.rows = rows or {}

    def run(self, name, values=None):
        if name in self.rows:
            return self.rows[name]
        raise QueryError("测试替身没有准备 %s" % name)


def _unused(primary=JAVA):
    """本版 health.unused_index 输出的全部列(取数器还会核对「缺本版新加的列」)。"""
    return [{"idx_name": "app.ix_a", "table_name": "app.t", "idx_scan": "0", "idx_tup_read": "0",
             "idx_tup_fetch": "0", "idx_bytes": str(64 << 20), "indisprimary": primary, "indisunique": "0",
             "table_seq_scan": "3", "table_idx_scan": "0"}]


# ---------------------------------------------------------------- 认信号、属于哪份增量、怎么对齐

def test_java_object_columns_are_found_by_value():
    assert stale.java_columns([{"a": "1", "b": JAVA}, {"a": "[C@1f", "b": "x"}]) == ["b", "a"]
    assert stale.java_columns([{"a": "t", "b": "0"}]) == []


@pytest.mark.parametrize("finding,delta", [
    (stale.Finding("health.unused_index", stale.STALE), "scripts-delta-20261125.sql"),   # 最近一次更新它的那份
    (stale.Finding("health.wal_slots", stale.MISSING), "scripts-delta-20261018.sql"),     # 新增它的那份
    (stale.Finding("memanalyze.sql_sort_hash", stale.MISSING), "scripts-delta-20261201.sql"),
    (stale.Finding("env.version_probe", stale.MISSING), "scripts-delta-20261204.sql"),
    (stale.Finding("emergency.snapshot_capture", stale.MISSING), "scripts-delta-20261204.sql"),
    (stale.Finding("env.top_tables", stale.MISSING), "scripts-delta-20261204.sql"),       # 新增它的那份
    (stale.Finding("env.top_tables", stale.STALE), "scripts-delta-20261208.sql"),         # 最近一次更新它的那份
    (stale.Finding("vacuum.table_freeze_age", stale.MISSING), "scripts-delta-20261208.sql"),
    (stale.Finding("health.replication", stale.STALE), "scripts-delta-20261208.sql"),
    (stale.Finding("no.such_script", stale.STALE), ""),
])
def test_each_script_is_tied_to_the_delta_that_carries_it(finding, delta):
    assert stale.delta_of(finding) == delta


def test_the_fix_is_the_align_sql_and_names_only_the_missing_ones():
    s = stale.Finding("health.unused_index", stale.STALE, "列 indisprimary 取回来是 %s" % JAVA)
    m = stale.Finding("health.wal_slots", stale.MISSING)
    assert "第一部分(按脚本名更新正文)整段执行;第二部分不用执行" in stale.fix([s])
    both = stale.fix([s, m])
    assert "scripts-align.sql" in both and "第二部分(补登记)只执行这 1 条:health.wal_slots" in both
    assert "不用按顺序导各份增量" in both


# ---------------------------------------------------------------- 取数器包一层

def test_guard_turns_a_java_value_into_a_named_stale_script():
    g = stale.Guard(_Runner(rows={"health.unused_index": _unused()}))
    with pytest.raises(stale.StaleScriptError) as e:
        g.run("health.unused_index")
    assert isinstance(e.value, QueryError), "各技能的降级逻辑照常接住"
    assert "health.unused_index" in str(e.value) and "白名单没对齐" in str(e.value)
    (f,) = g.found
    assert f.kind == stale.STALE and "indisprimary" in f.detail and JAVA in f.detail


def test_guard_names_a_missing_script_before_running_it():
    inner = _Runner(unregistered={"health.wal_slots"})
    g = stale.Guard(inner)
    with pytest.raises(stale.StaleScriptError):
        g.run("health.wal_slots")
    assert [f.kind for f in g.found] == [stale.MISSING]
    assert g.client is inner.client, "其余属性原样透传"


def test_guard_records_what_ran_fine():
    row = {"cache_hit_pct": "99.5", "numbackends": "10", "max_conn": "200", "in_recovery": "0", "oldest_xact_s": "0"}
    g = stale.Guard(_Runner(rows={"health.overview": [row]}))
    assert g.run("health.overview") == [row] and g.ok == {"health.overview"} and g.found == []


def test_guard_notes_missing_new_columns_but_still_returns_the_rows():
    """缺本版新加的列:旧正文。记下(开头那一节点名),但照常返回 —— 各技能对老白名单缺列本来就有兜底。"""
    old = [{k: v for k, v in _unused(primary="0")[0].items() if k not in ("table_name", "idx_tup_read")}]
    g = stale.Guard(_Runner(rows={"health.unused_index": old}))
    assert g.run("health.unused_index") == old
    (f,) = g.found
    assert f.kind == stale.STALE and f.detail == "缺本版新加的列 table_name、idx_tup_read"
    assert "health.unused_index" not in g.ok


def test_expected_columns_match_what_the_test_databases_actually_return():
    """输出列从本地定义解析;拿连库实测的列(tests/fixtures/registry_output_types.json)核对,认得出的必须一字不差。
    认不出(表达式没写别名、带模板占位、WITH 开头)的不查 —— 宁可不查,不能误报缺列。"""
    fx = json.loads((_ROOT / "tests" / "fixtures" / "registry_output_types.json").read_text(encoding="utf-8"))
    checked = 0
    for name, v in fx.items():
        got, want = stale.expected_columns(name), [c for c, _t in v["columns_a"]]
        if got is None or not want:
            continue
        assert [c.lower() for c in got] == [c.lower() for c in want], name
        checked += 1
    assert checked >= 30, checked


@pytest.mark.parametrize("item,col", [
    ("n.nspname::text AS nspname", "nspname"), ('c.relname::text AS "table"', "table"), ("s.n_tup_ins", "n_tup_ins"),
    ("CASE WHEN x THEN 1 ELSE 0 END AS Is_Toast", "is_toast"), ("count(*)", None), ("l.pid::text", None),
    ("{{columns}}", None), ("*", None),
])
def test_an_output_column_is_only_named_when_unambiguous(item, col):
    assert stale._column_of(item) == col


# ---------------------------------------------------------------- 登录时认正文新旧的那一行

@pytest.mark.parametrize("value,stale_", [("1", False), ("0", False), ("t", True), ("false", True), (JAVA, True)])
def test_the_body_probe_tells_old_from_new_by_the_boolean_column(value, stale_):
    f = stale.judge_body([{"nspname": "pg_catalog", "usage": value}])
    assert (f is not None) is stale_
    if f is not None:
        assert f.script == "procinfo.locate_schema" and stale.delta_of(f) == "scripts-delta-20261125.sql"


def test_the_body_probe_does_not_guess():
    assert stale.judge_body([]) is None and stale.judge_body([{"nspname": "pg_catalog"}]) is None
    assert stale.BODY_PROBE[0] in Registry().names(), "复用已登记的脚本,不新增白名单"


# ---------------------------------------------------------------- 健康检查:报告开头一节 + JSON + 记下来

def _health(monkeypatch, capsys, runner, include, fmt=()):
    monkeypatch.setattr(health.access, "for_conn", lambda *a, **k: runner)
    monkeypatch.setattr(health.common.config, "resolve", lambda name=None: CONN)
    rc = health.main(["-c", "x", "--include", include, *fmt])
    return rc, capsys.readouterr().out


OVERVIEW = [{"cache_hit_pct": "99.5", "numbackends": "10", "max_conn": "200", "in_recovery": "0",
             "oldest_xact_s": "0"}]


def test_the_12_03_case_puts_the_stale_script_at_the_top_of_the_health_report(monkeypatch, capsys):
    runner = _Runner(rows={"health.unused_index": _unused(), "health.overview": OVERVIEW})
    rc, out = _health(monkeypatch, capsys, runner, "overview,schema")
    head = out[:out.index("## 本次未采集到的维度")]
    assert "## 白名单没对齐" in head, "放在报告最前面,一眼看到"
    assert ("health.unused_index:中间件上还是旧版本 —— 列 indisprimary 取回来是 %s" % JAVA) in head
    assert "本版最近一次在 scripts-delta-20261125.sql 里更新它" in head
    assert "scripts-align.sql —— 第一部分(按脚本名更新正文)整段执行;第二部分不用执行" in head
    assert "布尔列取回来是" not in out, "不再只报「布尔列转换错误」让人去猜"
    assert "对象(1 项):脚本 health.unused_index 在中间件白名单里还是旧版本" in out
    for leak in ("8769", "127.0.0.1", "http", "/grmp/"):
        assert leak not in out, leak


def test_when_nothing_could_be_collected_the_whitelist_section_still_comes_first(monkeypatch, capsys):
    rc, out = _health(monkeypatch, capsys, _Runner(rows={"health.unused_index": _unused()}), "schema")
    assert out.index("总体状态：无法判断") < out.index("## 白名单没对齐") < out.index("## 无法查询的部分")


def test_the_json_carries_the_whitelist_items_for_the_dashboard(monkeypatch, capsys):
    rc, out = _health(monkeypatch, capsys, _Runner(rows={"health.unused_index": _unused()}), "schema",
                      ("--format", "json"))
    w = json.loads(out)["whitelist"]
    (item,) = w["items"]
    assert item["script"] == "health.unused_index" and item["kind"] == "stale"
    assert item["delta"] == "scripts-delta-20261125.sql" and "health.unused_index" in item["text"]
    assert "scripts-align.sql" in w["fix"]


def test_a_missing_script_is_named_with_the_delta_that_adds_it(monkeypatch, capsys):
    runner = _Runner(rows={"health.bgwriter": [{"checkpoints_timed": "10", "checkpoints_req": "0"}],
                           "health.archive_mode": [{"setting": "off"}]},
                     unregistered={"health.wal_slots"})
    rc, out = _health(monkeypatch, capsys, runner, "logs")
    assert "health.wal_slots:中间件白名单里没有登记(本版在 scripts-delta-20261018.sql 里新增)" in out
    assert "第二部分(补登记)只执行这 1 条:health.wal_slots" in out


def test_findings_are_remembered_per_instance_and_cleared_once_the_script_is_fine(monkeypatch, capsys):
    _health(monkeypatch, capsys, _Runner(rows={"health.unused_index": _unused()}), "schema")
    assert [f.script for f in stale.recall(IP)] == ["health.unused_index"]
    _health(monkeypatch, capsys, _Runner(rows={"health.unused_index": _unused(primary="0")}), "schema")
    assert stale.recall(IP) == [], "中间件导完增量、取数正常之后从记录里删掉"


def test_a_clean_run_has_no_whitelist_section(monkeypatch, capsys):
    rc, out = _health(monkeypatch, capsys, _Runner(rows={"health.unused_index": _unused(primary="0")}), "schema")
    assert "白名单没对齐" not in out


# ---------------------------------------------------------------- 登录:表格里一行提醒

def _login_mod():
    spec = importlib.util.spec_from_file_location("login_stale_under_test", _LOGIN / "login.py")
    mod = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = mod
    spec.loader.exec_module(mod)
    return mod


@pytest.fixture()
def login(monkeypatch, tmp_path):
    mod = _login_mod()
    home = tmp_path / "home"
    home.mkdir(parents=True, exist_ok=True)
    (home / "config.yaml").write_text(
        "connection_mode: api\napi_connection:\n  - host: 127.0.0.1\n    port: 8769\n"
        "    token_env: GRMP_AUTH_TOKEN\n", encoding="utf-8")
    monkeypatch.setenv("GRMP_AUTH_TOKEN", "test-token")
    monkeypatch.delenv(session.ENV_HANDLE, raising=False)
    session.use(None)
    monkeypatch.setattr(mod, "_verify", lambda conn: (True, "中间件应答正常"))
    monkeypatch.setattr(mod, "_probe_role", lambda conn: "主库（in_recovery=false）")
    monkeypatch.setattr(mod, "_check_database", lambda conn: mod.DbCheck("ok", conn.database, user="diag"))
    monkeypatch.setattr(mod.sessinfo, "probe_version", lambda conn: "openGauss 5.0.0 build a07d57c3")
    yield mod
    session.use(None)


def _login_row(out):
    return next((ln for ln in out.splitlines() if ln.startswith("| 白名单 |")), "")


def test_login_names_a_stale_script_found_by_an_earlier_health_check(login, monkeypatch, capsys):
    from selfcheck import used_names
    monkeypatch.setattr(login, "whitelist", lambda conn: sorted(used_names(Registry())))
    stale.remember(IP, [stale.Finding("health.unused_index", stale.STALE,
                                      "列 indisprimary 取回来是 %s" % JAVA, "2026-12-03 10:20")])
    assert login.main(["--ip", IP, "--database", "postgres"]) == 0
    row = _login_row(capsys.readouterr().out)
    assert row.startswith("| 白名单 | **没对齐**:2026-12-03 10:20 取数时发现:health.unused_index:中间件上还是旧版本")
    assert "scripts-delta-20261125.sql" in row and "scripts-align.sql" in row and "第二部分不用执行" in row
    assert "8769" not in row and "127.0.0.1" not in row


def test_login_names_missing_scripts_from_the_list_itself(login, monkeypatch, capsys):
    from selfcheck import used_names
    names = sorted(used_names(Registry()) - {"memanalyze.sql_sort_hash"})
    monkeypatch.setattr(login, "whitelist", lambda conn: names)
    login.main(["--ip", IP, "--database", "postgres"])
    row = _login_row(capsys.readouterr().out)
    assert "memanalyze.sql_sort_hash:中间件白名单里没有登记(本版在 scripts-delta-20261201.sql 里新增)" in row
    assert "第二部分(补登记)只执行这 1 条:memanalyze.sql_sort_hash" in row


def test_login_names_missing_v160_scripts_with_new_delta(login, monkeypatch, capsys):
    from selfcheck import used_names
    names = sorted(used_names(Registry()) - {"env.version_probe", "change.recent_ddl"})
    monkeypatch.setattr(login, "whitelist", lambda conn: names)
    login.main(["--ip", IP, "--database", "postgres"])
    row = _login_row(capsys.readouterr().out)
    assert "scripts-delta-20261204.sql" in row
    assert "scripts-align.sql" in row
    assert "change.recent_ddl" in row and "env.version_probe" in row


def test_login_without_problems_has_no_whitelist_row(login, monkeypatch, capsys):
    from selfcheck import used_names
    monkeypatch.setattr(login, "whitelist", lambda conn: sorted(used_names(Registry())))
    login.main(["--ip", IP, "--database", "postgres"])
    assert _login_row(capsys.readouterr().out) == ""


# ---------------------------------------------------------------- 登录时认正文新旧(切到业务库时只读一行)

class _ProbeClient:
    def __init__(self, registered=True):
        self.timeouts, self._reg = [], registered

    def cap_timeout(self, seconds):
        self.timeouts.append(seconds)

    def registered(self, name):
        return self._reg


class _ProbeRunner:
    def __init__(self, usage="t", fail=False, registered=True):
        self.client, self.usage, self.fail, self.calls = _ProbeClient(registered), usage, fail, []

    def run(self, script, values=None):
        self.calls.append((script, dict(values or {})))
        if self.fail:
            raise QueryError("调用中间件失败：timed out")
        return [{"nspname": "pg_catalog", "usage": self.usage}]


def _routed_conn():
    from dataclasses import replace
    return replace(CONN, route_db="appdb")


def test_a_routed_login_reads_one_row_with_a_short_timeout_and_names_an_old_body(login, monkeypatch):
    r = _ProbeRunner(usage="t")
    monkeypatch.setattr(login.access, "runner_for", lambda conn: r)
    f = login._probe_body(_routed_conn())
    assert r.calls == [("procinfo.locate_schema", {"schema": "pg_catalog"})], "只跑一条、只取一行"
    assert r.client.timeouts == [login.BODY_PROBE_TIMEOUT] and login.BODY_PROBE_TIMEOUT <= 5
    assert f is not None and "列 usage 取回来是 't'" in f.detail
    assert [x.script for x in stale.recall(IP)] == ["procinfo.locate_schema"], "认出了就按实例记下"


def test_the_login_row_names_the_old_body_its_delta_and_how_many_more_came_with_it(login, monkeypatch):
    from selfcheck import used_names
    f = stale.judge_body([{"nspname": "pg_catalog", "usage": JAVA}])
    row = login._whitelist_note(_routed_conn(), sorted(used_names(Registry())), f)
    assert row.startswith("**没对齐**:登录时核对发现:procinfo.locate_schema:中间件上还是旧版本 —— 列 usage 取回来是 %s" % JAVA)
    assert "本版最近一次在 scripts-delta-20261125.sql 里更新它" in row
    assert "同一份增量还更新了另外" in row and "多半也没导" in row
    assert "scripts-align.sql —— 第一部分(按脚本名更新正文)整段执行;第二部分不用执行" in row


@pytest.mark.parametrize("runner", [_ProbeRunner(usage="1"), _ProbeRunner(fail=True), _ProbeRunner(registered=False)])
def test_a_new_body_a_failing_probe_or_an_unregistered_one_says_nothing_and_does_not_block(login, monkeypatch, runner):
    monkeypatch.setattr(login.access, "runner_for", lambda conn: runner)
    assert login._probe_body(_routed_conn()) is None


def test_the_probe_only_runs_in_api_mode_when_routed_to_a_business_db(login, monkeypatch):
    def boom(conn):
        raise AssertionError("没切到业务库时不该跑")
    monkeypatch.setattr(login.access, "runner_for", boom)
    assert login._probe_body(CONN) is None
    from dataclasses import replace
    assert login._probe_body(replace(CONN, driver="psycopg2", route_db="appdb")) is None


def test_a_routed_login_end_to_end_shows_the_row(login, monkeypatch, capsys):
    from selfcheck import used_names
    monkeypatch.setattr(login, "whitelist", lambda conn: sorted(used_names(Registry())))
    monkeypatch.setattr(login, "_check_database",
                        lambda conn: login.DbCheck("routed", "postgres", ("postgres", "appdb"), target="appdb", user="d"))
    monkeypatch.setattr(login, "_try_route", lambda conn, target: login.RouteCheck(True))
    monkeypatch.setattr(login.access, "runner_for", lambda conn: _ProbeRunner(usage="f"))
    assert login.main(["--ip", IP, "--database", "appdb"]) == 0
    row = _login_row(capsys.readouterr().out)
    assert "登录时核对发现:procinfo.locate_schema:中间件上还是旧版本" in row


# ---------------------------------------------------------------- 子技能接 Guard(vacuum / waitevent / lockwait)

def _skill(name, module):
    """按真实模块名加载某个技能的脚本:先清掉与它的兄弟模块同名的缓存(各技能都有 rules / render / model 这类同名模块,
    谁先导入谁占名;按目录里实际有的文件名清,不手写名单)。"""
    path = str(_ROOT / "skills" / name / "scripts")
    for m in {p.stem for p in pathlib.Path(path).glob("*.py")}:
        sys.modules.pop(m, None)
    sys.path.insert(0, path)
    try:
        spec = importlib.util.spec_from_file_location("%s_stale_under_test" % module, pathlib.Path(path) / ("%s.py" % module))
        mod = importlib.util.module_from_spec(spec)
        sys.modules[spec.name] = mod
        spec.loader.exec_module(mod)
        return mod
    finally:
        sys.path.remove(path)


_SUBS = [
    ("gaussdb-vacuum", "vacuum", lambda m: (lambda runner, *a, **k: _touch(runner, m.VacuumReport()))),
    ("gaussdb-waitevent", "waitevent", lambda m: (lambda runner, *a, **k: _touch(runner, m.WaitReport()))),
    ("gaussdb-lockwait", "lockwait", lambda m: (lambda runner, *a, **k: _touch(runner, m.LockReport()))),
]


def _touch(runner, rep):
    """替身 collect:跑一条取数(取回 [B@… 时 Guard 抛 StaleScriptError),成功就返回空报告。"""
    runner.run("health.unused_index", {})
    return rep


@pytest.mark.parametrize("skill,module,fake", _SUBS)
def test_a_sub_skill_failing_on_a_java_value_says_which_script_delta_and_fix(skill, module, fake, monkeypatch, capsys):
    mod = _skill(skill, module)
    monkeypatch.setattr(mod.access, "for_conn", lambda *a, **k: _Runner(rows={"health.unused_index": _unused()}))
    monkeypatch.setattr(mod, "collect", fake(mod))
    monkeypatch.setattr(mod.common.config, "resolve", lambda name=None: CONN)
    assert mod.main(["-c", "x", "--format", "json"]) == 2
    err = capsys.readouterr().err.splitlines()[0]
    assert err.startswith("error: 白名单没对齐:health.unused_index:中间件上还是旧版本"), err
    assert "scripts-delta-20261125.sql" in err and "scripts-align.sql" in err
    assert [f.script for f in stale.recall(IP)] == ["health.unused_index"]


@pytest.mark.parametrize("skill,module,fake", _SUBS)
def test_a_sub_skill_with_an_old_body_still_reports_and_names_it(skill, module, fake, monkeypatch, capsys):
    mod = _skill(skill, module)
    old = [{k: v for k, v in _unused(primary="0")[0].items() if k != "table_name"}]
    monkeypatch.setattr(mod.access, "for_conn", lambda *a, **k: _Runner(rows={"health.unused_index": old}))
    monkeypatch.setattr(mod, "collect", fake(mod))
    monkeypatch.setattr(mod.common.config, "resolve", lambda name=None: CONN)
    assert mod.main(["-c", "x", "--format", "json"]) == 0
    payload = json.loads(capsys.readouterr().out)
    assert payload["findings"] == [] and payload["whitelist"]["items"][0]["script"] == "health.unused_index"
    assert mod.main(["-c", "x"]) == 0
    md = capsys.readouterr().out
    assert md.startswith("# ") and md.index("## 白名单没对齐") < 400, "放在报告标题下面"
    assert "缺本版新加的列 table_name" in md


def test_health_merges_what_sub_skills_found_into_its_own_section(monkeypatch, capsys):
    import aggregate

    class _Done:
        returncode, stderr = 0, ""
        stdout = stale.json_with(json.dumps({"skill": "gaussdb-vacuum", "findings": []}),
                                 [stale.Finding("vacuum.dead_tuples", stale.STALE, "列 autovac_enabled 取回来是 %s" % JAVA)])
    r = aggregate.run_sub_skill("gaussdb-vacuum", "og", runner=lambda argv, **k: _Done())
    assert r.ok and [f.script for f in r.whitelist] == ["vacuum.dead_tuples"]
    ev = health._with_whitelist(health.HealthEvidence(), stale.Guard(_Runner()), "x", [r])
    assert [f.script for f in ev.whitelist] == ["vacuum.dead_tuples"]


@pytest.mark.parametrize("allowed", ["sqltune.version", "sqltune.key_gucs", "procinfo.key_gucs",
                                     "proctune.key_gucs", "sqltune.plan_text", "sqltune.indexes"])
def test_optional_omissions_are_recorded_but_primary_and_sql_failures_propagate(allowed):
    from common.grmp.errors import QueryError
    from types import SimpleNamespace

    class Source:
        client = SimpleNamespace(registered=lambda name: name in ("ok", "bad"))

        def run(self, name, values=None):
            if name == "bad":
                raise QueryError("SQL unavailable")
            return [{"ok": "value"}]

    guard = stale.PartialGuard(Source(), optional=(allowed, "bad"))
    assert guard.run(allowed) == []
    assert guard.run("ok") == [{"ok": "value"}]
    assert guard.omitted == {allowed}
    assert allowed in guard.annotate("报告", "markdown")
    assert json.loads(guard.annotate('{"other": 1}', "json"))["whitelist"]["items"][0]["script"] == allowed
    with pytest.raises(stale.StaleScriptError):
        guard.run("procinfo.proc_def")
    with pytest.raises(QueryError, match="SQL unavailable"):
        guard.run("bad")
    assert guard.omitted == {allowed}


def test_unavailable_main_evidence_returns_only_usable_next_steps(monkeypatch):
    exc = stale.StaleScriptError(stale.missing_finding("procinfo.proc_def"))
    monkeypatch.delenv("INSPECT_HOME", raising=False)
    monkeypatch.setenv("GSDB_WL_MODE", "off")
    out = json.loads(stale.unavailable(exc, "json"))
    assert out["available"] is False and "gaussdb-whitelist" not in str(out)
    assert "scripts-align.sql" in out["whitelist"]["fix"]
    monkeypatch.setenv("GSDB_WL_MODE", "run")
    assert "gaussdb-whitelist" in stale.unavailable(exc, "markdown")
    monkeypatch.setenv("INSPECT_HOME", "/x")
    assert "gaussdb-whitelist" not in stale.unavailable(exc, "markdown")
