"""L0 · 申请(common/wl/propose*.py、regdml.py、proposals.py、answer.py)。

只读检查、占位与参数一一对应、必须有界、说明的空话检查、判读规则引用列名、去重、登记语句转义、parameter_config 生成、
回答区块的几种显示方式;登记语句与交付的 scripts.sql、grmp_register 导出逐字比对。
"""
import json
import pathlib
import re
import sys

import pytest

AGENT = pathlib.Path(__file__).resolve().parents[1]
sys.path.insert(0, str(AGENT))

from common.grmp.client import Operation, OperationParam  # noqa: E402
from common.grmp.script import load_script  # noqa: E402
from common.wl import catalog as cat  # noqa: E402
from common.wl import proposals, propose, regdml, settings  # noqa: E402
from common.wl.propose_check import ProposedParam, empty_talk, parse_param  # noqa: E402
from common.wl.localdefs import LocalDef  # noqa: E402

REG = AGENT / "scripts" / "registry"
DELIVERY = AGENT.parent / "docs" / "delivery" / "scripts.sql"
SQL = "SELECT rolname, rolconnlimit, rolvaliduntil FROM pg_roles WHERE rolname = '{{role}}'"
ROLE = ProposedParam("role", "String", "账号名", "app_user")


def _inp(sql=SQL, params=(ROLE,), **kw):
    base = dict(purpose="账号级连接上限与有效期（rolconnlimit、rolvaliduntil）",
                gap="已排除库级连接上限，还不知道报错账号自己的连接上限",
                decides="rolconnlimit 等于该账号当前连接数时就是账号级上限触发；-1 表示不限，排除；rolvaliduntil 早于现在说明账号已过期",
                impact="根因可从可能是账号级上限确认或排除，处置随之确定")
    base.update(kw)
    return propose.ProposalInput(sql=sql, params=tuple(params), instance="10.0.0.1", session="s1", **base)


@pytest.fixture(autouse=True)
def _dirs(tmp_path, monkeypatch):
    monkeypatch.setenv("GSDB_HOME", str(tmp_path / "home"))
    monkeypatch.setenv("GSDB_REPORTS_DIR", str(tmp_path / "reports"))


S = settings.load({"GSDB_WL_USER_ID": "999999999"})


def _problems(inp, s=S):
    with pytest.raises(propose.ProposalRejected) as exc:
        propose.submit(inp, s)
    return "\n".join(exc.value.problems)


# ---------------------------------------------------------------- 检查

def test_good_proposal():
    out = propose.submit(_inp(), S)
    assert out["status"] == "new" and re.match(r"^P-\d{8}-[0-9a-f]{6}$", out["proposal_id"])
    assert out["script_name"] == "ext.pg_roles_%s" % out["proposal_id"][-6:]
    assert out["precheck"] == {"status": "skipped", "detail": "直连环境不经白名单"}
    assert out["exec_db"] == "postgres" and out["sql"].endswith(";")
    assert set(out) == {"proposal_id", "status", "redirect", "script_name", "sql", "params", "purpose", "gap",
                        "decides", "impact", "exec_db", "precheck", "dml", "ledger_file", "answer_block", "import_hint"}
    saved = json.loads(pathlib.Path(out["ledger_file"]).read_text(encoding="utf-8"))
    assert saved["proposal_id"] == out["proposal_id"] and saved["dml"] == out["dml"]
    assert "/sql-proposals/" in out["ledger_file"]


@pytest.mark.parametrize("sql,word", [
    ("DELETE FROM pg_roles WHERE rolname = '{{role}}'", "只读检查不过"),
    ("SELECT pg_terminate_backend(1), rolname FROM pg_roles WHERE rolname = '{{role}}'", "只读检查不过"),
    ("SELECT app.f(rolname) AS x, rolname FROM pg_roles WHERE rolname = '{{role}}'", "只读检查不过"),
    ("SELECT 1 AS a FROM pg_roles WHERE rolname = '{{role}}'; SELECT 2", "只读检查不过"),
    ("EXPLAIN SELECT rolname FROM pg_roles WHERE rolname = '{{role}}'", "执行计划"),
    ("SHOW max_connections", "只能是 SELECT / WITH"),
])
def test_readonly_and_kind(sql, word):
    assert word in _problems(_inp(sql=sql))


def test_doubtful_allowed_by_switch():
    out = propose.submit(_inp(sql="SELECT app.f(rolname) AS rolconnlimit FROM pg_roles WHERE rolname = '{{role}}'",
                              decides="rolconnlimit 大于 0 即账号级上限生效，否则排除这一方向"),
                         settings.load({"GSDB_WL_DOUBTFUL": "allow"}))
    assert out["status"] == "new"


@pytest.mark.parametrize("sql,params,word", [
    (SQL, (), "没有用 --param 说明"),
    ("SELECT rolname, rolconnlimit FROM pg_roles", (ROLE,), "在 SQL 里没有用到"),
    ("SELECT rolname, rolconnlimit FROM pg_roles WHERE rolname = {{role}}", (ROLE,), "带单引号"),
    ("SELECT rolname, rolconnlimit FROM pg_roles WHERE rolname = $1", (), "{{参数名}}"),
    ("SELECT rolname, rolconnlimit FROM pg_roles WHERE rolname = :role", (), "{{参数名}}"),
    ("SELECT rolname, rolconnlimit FROM pg_roles WHERE rolname = '{{dbName}}'",
     (ProposedParam("dbName", "String", "库", "x"),), "自动带"),
    (SQL, (ProposedParam("role", "String", "账号名", "a'b"),), "示例"),
    (SQL, (ProposedParam("role", "String", "", "app_user"),), "缺少说明"),
    ("SELECT * FROM pg_roles WHERE rolname = '{{role}}'", (ROLE,), "SELECT *"),
    ("SELECT relname, n_live_tup FROM pg_stat_user_tables", (), "有界"),
    ("SELECT relname, n_live_tup FROM pg_stat_user_tables LIMIT 5000", (), "超过上限"),
    ("SELECT " + ", ".join("c%d" % i for i in range(900)) + " FROM pg_roles LIMIT 1", (), "4000"),
])
def test_structure(sql, params, word):
    assert word in _problems(_inp(sql=sql, params=params, decides="c1 rolconnlimit rolname relname 大于 0 时成立，否则排除"))


@pytest.mark.parametrize("sql", [
    "SELECT relname, n_live_tup FROM pg_stat_user_tables LIMIT {{limit}}",
    "SELECT count(*) AS n_tables FROM pg_stat_user_tables",
    "SELECT datname, confl_lock FROM pg_stat_database_conflicts",
])
def test_bounded_forms(sql):
    params = (ProposedParam("limit", "Integer", "行数上限", "100"),) if "{{limit}}" in sql else ()
    out = propose.submit(_inp(sql=sql, params=params,
                              decides="n_tables（表的个数）、n_live_tup、confl_lock 超过阈值即成立，否则排除"),
                         S)
    assert out["status"] == "new"


def test_history_needs_postgres_and_business_inferred():
    p = _problems(_inp(sql="SELECT start_time, db_time FROM dbe_perf.statement_history LIMIT 10", params=(),
                       exec_db="business", decides="db_time 超过 1 秒的语句即慢语句，否则排除这一方向"))
    assert "postgres" in p
    out = propose.submit(_inp(sql="SELECT relname, n_dead_tup FROM pg_stat_user_tables LIMIT 10", params=(),
                              decides="n_dead_tup 超过 n_live_tup 的两成就要回收，否则排除这一方向"), S)
    assert out["exec_db"] == "business" and "'appbusiness'" in out["dml"]
    assert '[{"key":"dbName","value":"","type":"String","autoAcquire":false}]' in out["dml"]


@pytest.mark.parametrize("field,value", [
    ("purpose", ""), ("purpose", "查看"), ("gap", "无"), ("gap", "需要进一步排查问题原因"), ("decides", "根据结果分析判断"),
    ("decides", "看结果是否异常，再确认原因"), ("impact", "提高准确率"), ("impact", "TODO"), ("impact", "有助于诊断"),
    ("gap", "同上"),
])
def test_empty_talk_rejected(field, value):
    assert "--%s" % field in _problems(_inp(**{field: value}))


def test_decides_must_cite_output_columns():
    found = _problems(_inp(decides="账号上限等于当前连接数时就是上限触发；不限则排除这一方向"))
    assert "逐列写到" in found and "还缺：rolconnlimit、rolvaliduntil" in found   # rolname 是筛选的键,不要求


@pytest.mark.parametrize("text,ok", [("rolconnlimit 等于当前连接数即触发", True), ("为了更好地分析问题", False),
                                     ("进一步确认原因", False), ("短", False), ("datconnlimit 为 -1 已排除", True)])
def test_empty_talk_helper(text, ok):
    assert (empty_talk(text, 6) is None) == ok


@pytest.mark.parametrize("text,want", [
    ("role:String:账号名:app_user", ("role", "String", "账号名", "app_user")),
    ("n:integer:行数:100", ("n", "Integer", "行数", "100")),
    ("t:DateTime:起点:2026-12-16 10:00:00", ("t", "DateTime", "起点", "2026-12-16 10:00:00")),
    ("t:DateTime:起点，格式 HH:MM:2026-12-16 10:00", ("t", "DateTime", "起点，格式 HH:MM", "2026-12-16 10:00")),
    ("d:Boolean:开关:true", ("d", "Boolean", "开关", "true")),
])
def test_parse_param(text, want):
    p, problem = parse_param(text)
    assert problem is None and (p.name, p.type, p.description, p.example) == want


@pytest.mark.parametrize("text", ["role", "role:String", "role:Text:x:y", "1x:String:x:y", "role:String:说明"])
def test_parse_param_bad(text):
    assert parse_param(text)[1]


# ---------------------------------------------------------------- 去重与改道

def test_same_fingerprint_reuses_id_and_records_use():
    a = propose.submit(_inp(), S)
    b = propose.submit(_inp(sql=SQL.lower().replace("'{{role}}'", "'{{role}}'  "), gap="另一个问题里也缺账号级连接上限这项数据"),
                       S)
    assert b["status"] == "duplicate" and b["proposal_id"] == a["proposal_id"]
    assert "另一个问题" in b["answer_block"]
    saved = json.loads(pathlib.Path(b["ledger_file"]).read_text(encoding="utf-8"))
    assert len(saved["uses"]) == 2 and len(proposals.load_all()) == 1


def _catalog_with_601():
    ops = [Operation("601", "查看备库冲突", "SQL", "SELECT datname, confl_lock, confl_snapshot FROM "
                     "pg_stat_database_conflicts WHERE datname = '{{db_name}}'",
                     params=(OperationParam("db_name", "String", True, "库名"),)),
           Operation("3", "explain.plan_text", "SQL", "EXPLAIN (ANALYZE false, FORMAT TEXT) {{sql}}",
                     params=(OperationParam("dbName", "String", False, ""), OperationParam("sql", "String", True, "")))]
    return cat.build(ops, S, local={"explain.plan_text": LocalDef("explain.plan_text", ops[1].cmd, "explain")},
                     owners={})


def test_redirect_when_whitelist_covers():
    inp = _inp(sql="SELECT datname, confl_snapshot FROM pg_stat_database_conflicts WHERE datname = '{{db}}'",
               params=(ProposedParam("db", "String", "库名", "orders"),),
               decides="confl_snapshot 明显增加即快照冲突，否则排除这一方向")
    with pytest.raises(propose.ProposalRejected) as exc:
        propose.submit(inp, S, _catalog_with_601())
    assert exc.value.redirect["id"] == "601"


class _Client:
    def __init__(self, fail=None):
        self.calls, self.fail = [], fail

    def invoke_id(self, op_id, values):
        self.calls.append((op_id, dict(values)))
        if self.fail:
            raise RuntimeError(self.fail)
        return [{"QUERY PLAN": "Seq Scan on pg_authid"}]


def test_precheck_passed_with_examples_substituted():
    client = _Client()
    out = propose.submit(_inp(), S, _catalog_with_601(), client)
    assert out["precheck"]["status"] == "passed"
    op_id, values = client.calls[0]
    assert op_id == "3" and values == {"dbName": "postgres", "sql": SQL.replace("{{role}}", "app_user")}


def test_precheck_failed_is_recorded_not_blocking():
    out = propose.submit(_inp(), S, _catalog_with_601(), _Client(fail='relation "pg_rolez" does not exist'))
    assert out["status"] == "new" and out["precheck"]["status"] == "failed"
    assert "执行计划校验未通过（relation" in out["answer_block"]


def test_precheck_skipped_without_explain_entry():
    out = propose.submit(_inp(), S, cat.build([], S, local={}, owners={}), _Client())
    assert out["precheck"] == {"status": "skipped", "detail": "白名单里没有执行计划条目"}
    assert "未预检（白名单里没有执行计划条目）" in out["answer_block"]


# ---------------------------------------------------------------- 回答区块

def test_answer_block_full():
    out = propose.submit(_inp(), S)
    block = out["answer_block"]
    assert block.startswith("### 建议加入白名单的 SQL（申请编号 %s）\n" % out["proposal_id"])
    for part in ("**为什么需要**", "- 现在缺什么：", "- 这条 SQL 能拿到：", "- 拿到后怎么判断：", "- 对结论的影响：",
                 "**SQL**（只读；`{{ }}` 为参数）", "```sql\n" + out["sql"], "- 参数：`role`，字符串，账号名，例如 `app_user`",
                 "- 执行库：postgres；预检：未预检", "**登记语句**", out["dml"]):
        assert part in block, part


def test_answer_block_dml_in_ledger():
    out = propose.submit(_inp(), settings.load({"GSDB_WL_PROPOSAL_DML": "ledger"}))
    assert "INSERT INTO" not in out["answer_block"] and "已记入申请清单" in out["answer_block"]
    assert out["dml"].startswith("INSERT INTO")


def test_answer_block_display_ledger():
    out = propose.submit(_inp(), settings.load({"GSDB_WL_PROPOSAL_DISPLAY": "ledger"}))
    assert "SELECT" not in out["answer_block"] and out["proposal_id"] in out["answer_block"]
    assert "用途：" in out["answer_block"]


# ---------------------------------------------------------------- 登记语句

def test_dml_escapes_quotes_and_keeps_newlines():
    sql = "SELECT rolname,\n  'it''s' AS note FROM pg_roles WHERE rolname = '{{role}}'"
    out = propose.submit(_inp(sql=sql, decides="rolname 与 note 都有值时说明账号存在，否则排除"), S)
    assert "'SELECT rolname,\n  ''it''''s'' AS note" in out["dml"]
    assert out["dml"].count("\n") == 2          # 正文里一个、正文末尾一个(与我方登记正文同形)


def test_parameter_config_generated():
    out = propose.submit(_inp(sql=SQL + " AND rolconnlimit > {{n}}",
                              params=(ROLE, ProposedParam("n", "Integer", "阈值", "10"))), S)
    assert '\'[{"key":"role","value":"","type":"STRING","autoAcquire":false},' \
           '{"key":"n","value":"","type":"INTEGER","autoAcquire":false}]\'' in out["dml"]


def test_create_user_placeholder_when_unset():
    out = propose.submit(_inp(), settings.load({}))
    assert "'<工号>', now(), '<工号>'" in out["dml"]


def _delivery_rows():
    text = DELIVERY.read_text(encoding="utf-8")
    rows = re.split(r"(?=^INSERT INTO grmp\.script_config )", text, flags=re.M)
    out = {}
    for row in rows:
        m = re.search(r"'SQL', '([a-z_]+\.[a-z_0-9]+)'", row)
        if m:
            out[m.group(1)] = row.rstrip("\n")
    return out


DELIVERED = _delivery_rows() if DELIVERY.is_file() else {}


@pytest.mark.parametrize("name", sorted(DELIVERED))
def test_dml_matches_delivered_scripts_sql(name):
    group, stem = name.split(".")
    rec = load_script(REG / group / (stem + ".yaml"))
    assert regdml.insert_statement(rec, "999999999") == DELIVERED[name]


def test_dml_matches_grmp_register_export_except_id_uuid():
    """同一条我方登记记录:我们生成的登记语句与 grmp_register 导出(grmp_mock.dml.insert_statement)的那一行,
    除 id / uuid(以及导出工具按登记时刻盖的审计列)外逐列一致。"""
    from grmp_middleware.grmp_mock import dml as register_dml
    rec = load_script(REG / "health" / "bgwriter.yaml")
    ours = _values(regdml.insert_statement(rec, "999999999"))
    theirs = _values(register_dml.insert_statement(rec.with_id("1").stamped("999999999", "2026-12-16 10:00:00.000")))
    for col in ("script_type", "script_name", "database_type", "refered_appbusiness", "kernel_version", "region",
                "deployment_form", "execute_node_type", "cluster_deployment_mode", "script_content",
                "parameter_config", "scene", "is_valid", "create_user", "last_modify_user", "last_modify_time",
                "is_asyn", "extend", "compliance_mode"):
        assert ours[col] == theirs[col], col


def _values(stmt):
    cols = [c.strip().strip('"') for c in re.search(r"\((.*?)\) VALUES", stmt, re.S).group(1).split(",")]
    body = stmt[stmt.index("VALUES (") + 8:stmt.rindex(");")]
    vals, buf, quote = [], "", False
    i = 0
    while i < len(body):
        ch = body[i]
        if ch == "'" and quote and body[i + 1:i + 2] == "'":
            buf += "''"
            i += 2
            continue
        if ch == "'":
            quote = not quote
        if ch == "," and not quote:
            vals.append(buf.strip())
            buf = ""
        else:
            buf += ch
        i += 1
    vals.append(buf.strip())
    return dict(zip(cols, vals))


def test_export_dml_dedupes_fingerprints():
    a = propose.submit(_inp(), S)
    propose.submit(_inp(sql=SQL + " AND rolcanlogin", decides="rolconnlimit 大于 0 且 rolcanlogin 为真即上限生效，否则排除；rolvaliduntil 已过则账号失效"),
                   S)
    text = proposals.export_dml(proposals.load_all() + proposals.load_all())
    assert text.count("INSERT INTO grmp.script_config") == 2 and a["proposal_id"] in text


def test_submit_does_not_modify_input():
    inp = _inp()
    before = repr(inp)
    propose.submit(inp, S)
    assert repr(inp) == before


def test_precheck_prefers_our_explain_entry_over_site_one():
    """本行自有的执行计划条目(如 9009)排在我方 explain.* 之后:有我方条目时预检只用我方的。"""
    ops = [Operation("9009", "执行计划条目", "SQL", "EXPLAIN {{sql}}",
                     params=(OperationParam("sql", "String", True, ""),)),
           Operation("3", "explain.plan_text", "SQL", "EXPLAIN (ANALYZE false, FORMAT TEXT) {{sql}}",
                     params=(OperationParam("dbName", "String", False, ""), OperationParam("sql", "String", True, "")))]
    c = cat.build(ops, S, local={"explain.plan_text": LocalDef("explain.plan_text", ops[1].cmd, "explain")}, owners={})
    assert propose.explain_entry(c).id == "3"
    only_site = cat.build(ops[:1], S, local={}, owners={})
    assert propose.explain_entry(only_site).id == "9009"


# ---------------------------------------------------------------- --json-stdin

def test_json_input_parsed_into_fields():
    from common.wl.propose_check import parse_json_input
    fields, problems = parse_json_input(json.dumps({
        "sql": SQL, "purpose": "账号/角色的上限", "gap": "含\"引号\"与/斜杠的说明", "decides": "d", "impact": "i",
        "params": ["role:String:账号名:app_user", {"name": "n", "type": "integer", "description": "阈值", "example": 10}],
        "exec_db": "postgres"}, ensure_ascii=False))
    assert problems == [] and fields["gap"] == "含\"引号\"与/斜杠的说明"
    assert [p.name for p in fields["params"]] == ["role", "n"] and fields["params"][1].type == "Integer"


@pytest.mark.parametrize("text,word", [
    ("{bad", "不是合法的 JSON"), ("[1, 2]", "JSON 对象"), ('{"sql": "x", "extra": 1}', "不认识的键"),
    ('{"sql": 1}', "应是字符串"), ('{"params": "x"}', "应是列表"), ('{"params": [{"name": "1x", "type": "String"}]}', "不合法"),
    ('{"params": [{"name": "n", "type": "Text", "example": "1"}]}', "不认识"), ('{"params": [{"name": "n", "type": "String"}]}', "缺少示例"),
    ('{"exec_db": "other"}', "exec_db"),
])
def test_json_input_problems(text, word):
    from common.wl.propose_check import parse_json_input
    _fields, problems = parse_json_input(text)
    assert any(word in p for p in problems), problems


def test_ledger_file_keeps_answer_block_and_clock():
    inp = _inp()
    out = propose.submit(dataclasses_replace(inp, clock_text="2026-12-17 10:00:00"), S)
    saved = json.loads(pathlib.Path(out["ledger_file"]).read_text(encoding="utf-8"))
    assert saved["answer_block"] == out["answer_block"] and saved["uses"][-1]["answer_block"] == out["answer_block"]
    assert saved["created_at"] == "2026-12-17 10:00:00" and saved["uses"][-1]["at"] == "2026-12-17 10:00:00"
    again = propose.submit(dataclasses_replace(inp, gap="另一个问题里也缺账号级连接上限这项数据"), S)
    saved2 = json.loads(pathlib.Path(again["ledger_file"]).read_text(encoding="utf-8"))
    assert saved2["answer_block"] == again["answer_block"] != out["answer_block"] and len(saved2["uses"]) == 2


def test_import_hint_when_registered_entry_not_on_instance():
    """本版登记了、这个实例白名单里还没导入的条目能完整覆盖申请时,申请里提示直接导入那一条。"""
    inp = _inp(sql="SELECT name, setting FROM pg_settings WHERE name = '{{param}}'",
               params=(ProposedParam("param", "String", "参数名", "work_mem"),),
               purpose="某个参数的当前取值（setting）", decides="setting 与基线不一致即参数被改过，一致则排除这一方向")
    out = propose.submit(inp, S, cat.build([], S, local={}, owners={}))
    assert "能覆盖这条申请" in out["import_hint"] and "- 也可以：" in out["answer_block"]
    assert propose.submit(_inp(sql=SQL + " AND rolcanlogin",
                               decides="rolconnlimit 大于 0 即上限生效，否则排除这一方向；rolvaliduntil 已过则账号失效"), S,
                          cat.build([], S, local={}, owners={}))["import_hint"] == ""


def dataclasses_replace(obj, **kw):
    import dataclasses
    return dataclasses.replace(obj, **kw)


def test_proposal_identity_respects_routing_and_parameter_contract():
    first = propose.submit(_inp(exec_db="postgres"), S)
    scoped = propose.submit(_inp(exec_db="business"), S, target_db="coredb")
    assert first["proposal_id"] != scoped["proposal_id"]
    other = propose.submit(_inp(params=(ProposedParam("role", "Integer", "账号编号", "1"),)), S)
    assert other["proposal_id"] not in {first["proposal_id"], scoped["proposal_id"]}
    reused = propose.submit(_inp(exec_db="business"), S, target_db="second_db")
    assert reused["proposal_id"] == scoped["proposal_id"]


def test_legacy_proposal_only_reused_for_matching_contract():
    from common.wl import sqlparse
    item = propose.submit(_inp(), S)
    path = pathlib.Path(item["ledger_file"])
    saved = json.loads(path.read_text(encoding="utf-8"))
    saved["fingerprint"] = sqlparse.fingerprint(SQL)
    path.write_text(json.dumps(saved), encoding="utf-8")
    assert propose.submit(_inp(), S)["status"] == "duplicate"
    assert propose.submit(_inp(exec_db="business"), S)["status"] == "new"


@pytest.mark.parametrize("function", ["pg_indexes_size", "pg_catalog.pg_relation_size",
                                      "pg_table_size", "pg_total_relation_size"])
def test_table_size_function_without_from_uses_business_scope(function):
    from common.wl import sqlparse

    draft = "SELECT %s('billing.entries'::regclass) AS used_bytes" % function
    assert propose.infer_exec_db(sqlparse.parse(draft)) == "business"
    assert propose.infer_exec_db(sqlparse.parse("SELECT 'pg_indexes_size' AS hint")) == "postgres"
    assert propose.infer_exec_db(sqlparse.parse("SELECT pg_relation_size(x) FROM gs_asp")) == "postgres"
    assert propose.infer_exec_db(sqlparse.parse("SELECT pg_database_size('postgres')")) == "postgres"


def test_size_proposal_reuses_business_scope_but_respects_explicit_postgres():
    inp = _inp("SELECT pg_indexes_size('billing.entries'::regclass) AS used_bytes", params=(),
               purpose="核查业务表全部索引占用的字节数", gap="现有读数只覆盖总容量，缺少独立索引容量",
               decides="used_bytes 大于容量复核线时列为待复核，否则排除索引容量超限")
    auto = propose.submit(inp, S, target_db="orders")
    explicit = propose.submit(dataclasses_replace(inp, exec_db="business"), S, target_db="orders")
    system = propose.submit(dataclasses_replace(inp, exec_db="postgres"), S, target_db="orders")
    assert auto["exec_db"] == "business"
    assert explicit["proposal_id"] == auto["proposal_id"] != system["proposal_id"]
