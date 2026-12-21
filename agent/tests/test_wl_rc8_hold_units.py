"""L0 · 申请登记前的「退回一次」(common/wl/propose_hold.py,v1.7.2 rc8)。

1. 预检没过、中间件只回「agent诊断脚本执行失败」、SQL 又读了本地列字典里查不到的系统视图样来源 → 退回一次;
   --columns-checked、原样重交、报错原因透明、来源都在字典里 / 不像系统视图、字典读不了 → 放行。
2. 函数参数是种类不一的系统目录(列字典里有 <前缀>kind 与 <前缀>name)里的对象标识,种类限定只写在 WHERE / ON 里,
   函数又在过滤条件里、或在被外层过滤的子查询输出列里 → 退回一次(预检前);写进 CASE WHEN、在最外层输出列里、
   参数取自种类单一的目录或不是对象标识、没有种类限定 → 放行。函数名都是编的(按机制认)。
3. propose 输出:预检没过时开头先说「先按报错改好再 propose」;预检通过写明只校验能生成计划。
"""
import pathlib
import sys

import pytest

AGENT = pathlib.Path(__file__).resolve().parents[1]
sys.path.insert(0, str(AGENT))

from common.grmp.client import Operation, OperationParam  # noqa: E402
from common.wl import catalog as cat  # noqa: E402
from common.wl import kindcheck, propose, propose_hold, render, settings, sqlparse, syscols  # noqa: E402
from common.wl.localdefs import LocalDef  # noqa: E402
from common.wl.propose_check import ProposedParam  # noqa: E402

S = settings.load({"GSDB_WL_USER_ID": "999999999"})
OPAQUE = ("调用中间件失败：HTTP 400 Bad Request；中间件返回：agent诊断脚本执行失败\n提示:这一项无法查询,不影响其余部分。"
          "中间件只回了这一句,数据库的原始报错只记在中间件日志里")
UNKNOWN_VIEW = "pg_stat_made_up_view"
EXPLAIN_OP = Operation("3", "explain.plan_text", "SQL", "EXPLAIN (ANALYZE false, FORMAT TEXT) {{sql}}",
                       params=(OperationParam("dbName", "String", False, ""), OperationParam("sql", "String", True, "")))
LIMIT = ProposedParam("limit", "Integer", "返回行数上限", "100")


@pytest.fixture(autouse=True)
def _dirs(tmp_path, monkeypatch):
    monkeypatch.setenv("GSDB_HOME", str(tmp_path / "home"))
    monkeypatch.setenv("GSDB_REPORTS_DIR", str(tmp_path / "reports"))


def _catalog():
    return cat.build([EXPLAIN_OP], S, local={"explain.plan_text": LocalDef("explain.plan_text", EXPLAIN_OP.cmd,
                                                                            "explain")}, owners={})


class _Client:
    def __init__(self, error=""):
        self.error, self.calls = error, []

    def invoke_id(self, op_id, values=None):
        self.calls.append((op_id, dict(values or {})))
        if self.error:
            raise RuntimeError(self.error)
        return [{"QUERY PLAN": "Seq Scan"}]


def _inp(sql, cols=("relname", "granted"), **kw):
    a, b = cols
    return propose.ProposalInput(
        sql=sql, params=(LIMIT,), instance="10.0.0.1", session="s1",
        purpose="各对象名（%s）与报表账号对它是否有权限（%s）" % (a, b),
        gap="还不知道报表账号对 app 模式下哪些对象缺权限，只看到报错说没有权限",
        decides="%s 为 false 的行就是缺权限的对象，按 %s 列出需要补授的对象" % (b, a),
        impact="缺权限的对象确定后补授范围随之确定", **kw)


def _rejected(inp, client=None):
    with pytest.raises(propose.ProposalRejected) as exc:
        propose.submit(inp, S, _catalog(), client if client is not None else _Client())
    return exc.value


# ---------------------------------------------------------------- 2. 按对象种类才能调用的函数

# 函数名都是编的:按机制认(参数是种类不一的目录里的对象标识、种类限定只在 WHERE / ON 里),不认具体函数
KIND_WHERE = ("SELECT c.relname, c.relkind AS granted FROM pg_class c JOIN pg_namespace n ON n.oid = c.relnamespace "
              "WHERE n.nspname = 'app' AND c.relkind = 'S' AND NOT obj_detail_ok('report_ro', c.oid) LIMIT {{limit}}")
KIND_CASE = ("SELECT c.relname, c.relkind AS granted FROM pg_class c JOIN pg_namespace n ON n.oid = c.relnamespace "
             "WHERE n.nspname = 'app' AND c.relkind = 'S' "
             "AND NOT CASE WHEN c.relkind = 'S' THEN obj_detail_ok('report_ro', c.oid) END LIMIT {{limit}}")


@pytest.mark.parametrize("sql", [
    KIND_WHERE,
    # 不带别名、不带限定的列
    "SELECT relname FROM pg_class WHERE relkind = 'S' AND obj_detail_ok('report_ro', oid) LIMIT 10",
    # 参数转成 ::reg* 标识类型
    "SELECT c.relname FROM pg_catalog.pg_class c WHERE c.relkind = 'S' "
    "AND obj_detail_ok('report_ro', c.oid::regclass::text) LIMIT 10",
    # 函数与种类限定都在 JOIN … ON 里
    "SELECT c.relname FROM pg_namespace n JOIN pg_class c ON c.relnamespace = n.oid AND c.relkind = 'S' "
    "AND obj_detail_ok('report_ro', c.oid) LIMIT 10",
    # CTE 的输出列 + 外层按它过滤(条件会被下推)
    "WITH x AS (SELECT c.relname, obj_detail_ok('report_ro', c.oid) AS granted FROM pg_class c "
    "WHERE c.relkind = 'S') SELECT relname, granted FROM x WHERE granted = false LIMIT 10",
    # UNION 分支 + 外层过滤
    "SELECT * FROM (SELECT c.relname, obj_detail_ok('report_ro', c.oid) AS granted FROM pg_class c "
    "WHERE c.relkind = 'r' UNION ALL SELECT c.relname, other_detail_ok('report_ro', c.oid) FROM pg_class c "
    "WHERE c.relkind = 'S') u WHERE NOT granted LIMIT 10",
    # 别的种类不一的目录(种类列与名字列从列字典里认)
    "SELECT p.proname FROM pg_proc p WHERE p.prokind = 'f' AND routine_text(p.oid) LIKE '%x%' LIMIT 10",
])
def test_identifier_call_with_kind_filter_only_in_where_is_flagged(sql):
    problems = propose_hold.kind_problems(sql)
    assert problems and propose_hold.ONCE_NOTE in problems[-1]
    assert all("按对象种类才能调用的函数请用 CASE WHEN 包住" in p and "WHERE 不保证先过滤" in p for p in problems[:-1])


@pytest.mark.parametrize("sql", [
    KIND_CASE,
    # 最外层输出列里的调用:过滤之后才算
    "SELECT c.relname, obj_detail_ok('report_ro', c.oid) AS granted FROM pg_class c "
    "JOIN pg_namespace n ON n.oid = c.relnamespace WHERE n.nspname = 'app' AND c.relkind = 'S' LIMIT 10",
    "SELECT c.relname, obj_detail_ok('report_ro', c.oid) AS granted FROM pg_namespace n "
    "JOIN pg_class c ON c.relnamespace = n.oid AND c.relkind = 'S' LIMIT 10",
    # 子查询输出列里的调用,但外层没有过滤
    "SELECT * FROM (SELECT c.relname, obj_detail_ok('report_ro', c.oid) AS granted FROM pg_class c "
    "WHERE c.relkind = 'S') u LIMIT 10",
    # 参数取自种类单一的目录
    "SELECT i.indrelid FROM pg_index i JOIN pg_class t ON t.oid = i.indrelid "
    "WHERE t.relname = 'orders' AND obj_text(i.indexrelid) LIKE '%x%' LIMIT 10",
    # 按别的目录连到对象那一行,没有种类过滤
    "SELECT ci.relname FROM pg_index i JOIN pg_class ci ON ci.oid = i.indexrelid "
    "WHERE ci.relname LIKE 'idx_%' AND obj_text(ci.oid) LIKE '%x%' LIMIT 10",
    # 参数不是对象标识(常量、名字列)
    "SELECT c.relname FROM pg_class c WHERE c.relkind = 'S' AND obj_detail_ok('report_ro', 'app.order_seq') LIMIT 10",
    "SELECT c.relname FROM pg_class c WHERE c.relkind = 'S' AND length(c.relname) > 3 LIMIT 10",
    # 种类列只在输出列里,不是过滤
    "SELECT c.relkind, c.relname FROM pg_class c JOIN pg_namespace n ON n.oid = c.relnamespace "
    "WHERE n.nspname = 'app' AND obj_detail_ok('report_ro', c.oid) LIMIT 10",
    # 不读种类不一的目录
    "SELECT o.id FROM app.orders o WHERE o.kind = 'x' AND obj_detail_ok('report_ro', o.oid) LIMIT 10",
    "",
])
def test_guarded_or_unrelated_calls_are_not_flagged(sql):
    assert propose_hold.kind_problems(sql) == []


def test_mixed_kind_catalogs_come_from_the_dictionary():
    dic = syscols.SysColumns({"made_up_objects": ("oid", "objname", "objkind"), "made_up_log": ("logkind", "detail"),
                              "made_up_owners": ("oid", "ownername")}, {})
    assert kindcheck.mixed_kind_sources(dic) == {"made_up_objects": "objkind"}
    sql = "SELECT o.objname FROM made_up_objects o WHERE o.objkind = 'x' AND obj_text(o.oid) <> '' LIMIT 10"
    assert kindcheck.problems(sql, dic) and "o.objkind" in kindcheck.problems(sql, dic)[0]
    assert kindcheck.problems(sql.replace("made_up_objects", "made_up_owners").replace("objkind", "ownername"), dic) == []
    assert "pg_class" in kindcheck.mixed_kind_sources() and "pg_index" not in kindcheck.mixed_kind_sources()


def test_kind_hold_is_once_and_before_the_precheck():
    client = _Client()
    exc = _rejected(_inp(KIND_WHERE), client)
    assert exc.error == propose_hold.KIND_ERROR and client.calls == []           # 预检前就退回,不发请求
    assert any("obj_detail_ok" in p and "CASE WHEN c.relkind" in p for p in exc.problems)
    out = propose.submit(_inp(KIND_WHERE), S, _catalog(), client)                  # 原样重交:放行
    assert out["status"] == "new" and out["precheck"]["status"] == "passed" and len(client.calls) == 1


def test_case_guarded_proposal_goes_straight_through():
    out = propose.submit(_inp(KIND_CASE), S, _catalog(), _Client())
    assert out["status"] == "new" and out["precheck"]["status"] == "passed"


def test_duplicate_of_a_registered_proposal_is_not_held_again(tmp_path, monkeypatch):
    first = propose.submit(_inp(KIND_CASE), S, _catalog(), _Client())
    monkeypatch.setenv("GSDB_HOME", str(tmp_path / "other-home"))                 # 退回记号清空,申请清单还在
    again = propose.submit(_inp(KIND_CASE), S, _catalog(), _Client())
    assert again["status"] == "duplicate" and again["proposal_id"] == first["proposal_id"]


# ---------------------------------------------------------------- 1. 预检没过、原因不透明

def _view_sql(source):
    return "SELECT relname, granted FROM %s WHERE relname = 'orders' LIMIT {{limit}}" % source


@pytest.mark.parametrize("source", [UNKNOWN_VIEW, "pg_catalog." + UNKNOWN_VIEW, "gs_made_up_view",
                                    "information_schema.made_up_view", "dbe_perf.made_up_view"])
def test_opaque_failure_on_an_unknown_system_view_is_held_once(source):
    client = _Client(OPAQUE)
    exc = _rejected(_inp(_view_sql(source)), client)
    assert exc.error == propose_hold.OPAQUE_ERROR and len(client.calls) == 1
    text = "\n".join(exc.problems)
    assert sqlparse.source_name(source) in text and syscols.load().label in text and "--columns-checked" in text
    assert text.startswith("预检原话：") and propose_hold.ONCE_NOTE in text
    out = propose.submit(_inp(_view_sql(source)), S, _catalog(), client)          # 原样重交:放行,如实记预检没过
    assert out["status"] == "new" and out["precheck"]["status"] == "failed"


def test_system_scope_comes_from_the_dictionary():
    many = {"zz_v%d" % i: ("a",) for i in range(propose_hold.PREFIX_MIN_VIEWS)}
    dic = syscols.SysColumns({**many, "yy_one": ("a",), "made_up_schema.v": ("a",)}, {})
    assert propose_hold.system_scope(dic) == (frozenset({"made_up_schema"}), ("zz_",))
    schemas, prefixes = propose_hold.system_scope(syscols.load())
    assert {"information_schema", "dbe_perf"} <= schemas and {"pg_", "gs_"} <= set(prefixes)


def test_columns_checked_lets_the_first_submission_through():
    out = propose.submit(_inp(_view_sql(UNKNOWN_VIEW), columns_checked=True), S, _catalog(), _Client(OPAQUE))
    assert out["status"] == "new" and out["precheck"]["status"] == "failed"


@pytest.mark.parametrize("sql, error", [
    (_view_sql(UNKNOWN_VIEW), "syntax error at or near \"LIMIT\""),           # 原因透明:照常记进申请
    (_view_sql(UNKNOWN_VIEW), "连接超时"),
    (_view_sql("pg_class"), OPAQUE),                                          # 来源在字典里
    (_view_sql("snapshot.made_up_table"), OPAQUE),                            # 字典不覆盖的模式
    (_view_sql("app.orders_view"), OPAQUE),                                   # 业务表
    ("SELECT relname, granted FROM pg_made_up_func('app') AS f(relname, granted) LIMIT {{limit}}", OPAQUE),  # 函数源
])
def test_other_precheck_failures_are_recorded_not_held(sql, error):
    out = propose.submit(_inp(sql), S, _catalog(), _Client(error))
    assert out["status"] == "new" and out["precheck"]["status"] == "failed"


def test_an_unreadable_dictionary_does_not_hold(monkeypatch):
    monkeypatch.setattr(syscols, "load", lambda path=syscols.DATA_FILE: syscols.SysColumns({}, {}, "", "读不了"))
    out = propose.submit(_inp(_view_sql(UNKNOWN_VIEW)), S, _catalog(), _Client(OPAQUE))
    assert out["status"] == "new"


def test_a_hold_that_cannot_be_recorded_lets_the_proposal_through(tmp_path, monkeypatch):
    blocker = tmp_path / "not-a-dir"
    blocker.write_text("x", encoding="utf-8")                                   # 记号目录建不出来
    monkeypatch.setattr(propose_hold, "_held_path", lambda fp: blocker / ("%s.json" % fp[:8]))
    out = propose.submit(_inp(KIND_WHERE), S, _catalog(), _Client())
    assert out["status"] == "new"


def test_each_kind_is_held_once_per_sql():
    sql = KIND_WHERE.replace("c.relname,", "c.relname, x.relname AS other,").replace(
        "FROM pg_class c", "FROM %s x, pg_class c" % UNKNOWN_VIEW)
    client = _Client(OPAQUE)
    assert _rejected(_inp(sql), client).error == propose_hold.KIND_ERROR
    assert _rejected(_inp(sql), client).error == propose_hold.OPAQUE_ERROR
    assert propose.submit(_inp(sql), S, _catalog(), client)["status"] == "new"


# ---------------------------------------------------------------- 3. propose 的输出

def test_failed_precheck_output_starts_with_fix_first():
    out = propose.submit(_inp(_view_sql("app.orders_view")), S, _catalog(), _Client(OPAQUE))
    text = render.propose(out)
    assert text.startswith(render.PRECHECK_FAILED_HEAD) and "先按报错改好再 propose" in text.splitlines()[0]
    assert render.PRECHECK_FAILED_COPY in text and "回答末尾照抄下面这一节（不要改写编号）：" not in text
    assert "- 预检：failed" in text and out["answer_block"] in text


def test_passed_precheck_says_it_only_checks_the_plan():
    out = propose.submit(_inp(KIND_CASE), S, _catalog(), _Client())
    text = render.propose(out)
    assert text.startswith("## 白名单申请 ") and "- 预检：passed（只校验能生成计划，不保证执行时不报错）" in text
    assert "回答末尾照抄下面这一节（不要改写编号）：" in text
    assert "预检：执行计划校验通过（只校验能生成计划，不保证执行时不报错）" in out["answer_block"]


def test_skipped_precheck_output_is_unchanged():
    out = propose.submit(_inp(KIND_CASE), S)                                       # 直连环境:未预检
    text = render.propose(out)
    assert text.startswith("## 白名单申请 ") and "- 预检：skipped" in text
    assert "回答末尾照抄下面这一节（不要改写编号）：" in text
