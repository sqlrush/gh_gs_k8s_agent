"""申请的可选字段 remedy(common/wl/remedy.py,v1.7.3 rc8):判读确认后由 DBA 经审批人工执行的一条处置语句。

只收授权、推进序列、启停触发器、重建或新建索引;DROP、TRUNCATE、DML、REVOKE、结束会话、调参拒收(不登记、不占次数);
对象要在本次申请的 SQL、参数、说明或台账读数里出现过;区块里单独成一行、不超过 200 字节(rc9 由 130 放宽),不进 sql 代码块、
不进「拿到后怎么判断」那一条。对象名、SQL 都是合成输入。
"""
import json
import pathlib
import sys
from types import SimpleNamespace

import pytest

AGENT = pathlib.Path(__file__).resolve().parents[1]
sys.path.insert(0, str(AGENT))

from common.evidence import save_ledger  # noqa: E402
from common.evidence.ledger import EvidenceItem, EvidenceLedger  # noqa: E402
from common.wl import cmds, proposals, propose, remedy, render, settings  # noqa: E402
from common.wl.propose_check import ProposedParam, parse_json_input  # noqa: E402

S = settings.load({"GSDB_WL_USER_ID": "999999999"})
TEXTS = ("SELECT c.relname, c.relkind FROM pg_class c JOIN pg_namespace n ON n.oid = c.relnamespace "
         "WHERE n.nspname = 's1' LIMIT {{limit}}",
         "报表账号 role_a 读 s1.t_a 报错；序列 s1.seq_a 与 col_a；触发器 trg_a；索引 s1.idx_a")
SQL = ("SELECT c.relname, c.relkind FROM pg_class c JOIN pg_namespace n ON n.oid = c.relnamespace "
       "WHERE n.nspname = '{{schema}}' LIMIT {{limit}}")


@pytest.fixture(autouse=True)
def _dirs(tmp_path, monkeypatch):
    monkeypatch.setenv("GSDB_HOME", str(tmp_path / "home"))
    monkeypatch.setenv("GSDB_REPORTS_DIR", str(tmp_path / "reports"))


def _inp(remedy_text="", sql=SQL, ledger="", **kw):
    base = dict(purpose="s1 模式下各对象的名字与种类（relname、relkind）",
                gap="报表账号 role_a 读 s1 模式下的表报错，还不知道这个模式下有哪些表",
                decides="relname 是对象名；relkind 为 r 的是普通表，没有行说明这个模式下没有表",
                impact="能确认报错涉及的表是否在 s1 模式下")
    base.update(kw)
    params = (ProposedParam("schema", "String", "模式名", "s1"), ProposedParam("limit", "Integer", "返回行数上限", "50"))
    return propose.ProposalInput(sql=sql, params=params, instance="10.0.0.1", session="s1", ledger=ledger,
                                 remedy=remedy_text, **base)


# ---------------------------------------------------------------- 收哪几类

@pytest.mark.parametrize("statement,kind", [
    ("GRANT SELECT ON s1.t_a TO role_a;", "授权"),
    ("grant usage on schema s1 to role_a", "授权"),
    ("SELECT setval('s1.seq_a', max(col_a)) FROM s1.t_a", "推进序列"),
    ("ALTER SEQUENCE s1.seq_a RESTART WITH 5001", "推进序列"),
    ("ALTER TABLE s1.t_a ENABLE TRIGGER trg_a", "启停触发器"),
    ("ALTER TABLE s1.t_a DISABLE TRIGGER ALL", "启停触发器"),
    ("REINDEX INDEX s1.idx_a", "重建或新建索引"),
    ("ALTER INDEX s1.idx_a REBUILD", "重建或新建索引"),
    ("CREATE INDEX CONCURRENTLY idx_new_a ON s1.t_a (col_a)", "重建或新建索引"),
])
def test_accepted_kinds(statement, kind):
    assert remedy.problems(statement, TEXTS) == []
    stmt = remedy.statement_of(statement)
    assert remedy.kind_of(stmt) == kind and not stmt.endswith(";")
    assert len(remedy.line(stmt).encode("utf-8")) <= remedy.LINE_MAX_BYTES


@pytest.mark.parametrize("statement,why", [
    ("DROP INDEX s1.idx_a", "DROP"),
    ("TRUNCATE s1.t_a", "TRUNCATE"),
    ("DELETE FROM s1.t_a WHERE col_a < 10", "DML"),
    ("UPDATE s1.t_a SET col_a = 1", "DML"),
    ("REVOKE SELECT ON s1.t_a FROM role_a", "REVOKE"),
    ("SELECT pg_terminate_backend(4242)", "结束会话"),
    ("ALTER SYSTEM SET work_mem = '64MB'", "调参"),
    ("SET work_mem = '64MB'", "调参"),
    ("ALTER ROLE role_a SET search_path = s1", "调参"),
])
def test_forbidden_kinds_say_why(statement, why):
    found = remedy.problems(statement, TEXTS)
    assert len(found) == 1 and why in found[0] and "不收" in found[0] and "授权（GRANT）" in found[0]


def test_other_shapes_are_refused():
    assert "不在可收的几类里" in remedy.problems("VACUUM s1.t_a", TEXTS)[0]
    assert "只写一条语句" in remedy.problems("GRANT SELECT ON s1.t_a TO role_a; DROP TABLE s1.t_a", TEXTS)[0]
    assert "不用 {{参数}}" in remedy.problems("GRANT SELECT ON s1.t_a TO {{role}}", TEXTS)[0]
    assert "注释" in remedy.problems("GRANT SELECT ON s1.t_a TO role_a -- 先授权", TEXTS)[0]
    assert remedy.problems("  ", TEXTS) == [] and remedy.statement_of(None) == ""


# ---------------------------------------------------------------- 对象要有出处、一行要短

def test_objects_must_come_from_the_proposal_or_the_ledger():
    found = remedy.problems("GRANT SELECT ON s1.t_b TO role_a", TEXTS)
    assert len(found) == 1 and "s1.t_b" in found[0] and "role_a" not in found[0]
    item = EvidenceItem(id="E1", source="triage.locks", summary="取数结果里有 s1.t_b 一行", metric="rows", value=3)
    ledger = SimpleNamespace(items=(item,))
    assert remedy.problems("GRANT SELECT ON s1.t_b TO role_a", TEXTS, remedy.ledger_readings(ledger)) == []
    assert remedy.objects("CREATE UNIQUE INDEX idx_new_b ON s1.t_a (col_a)") == ["s1.t_a", "col_a"]
    assert remedy.objects("SELECT pg_catalog.setval('s1.seq_a', 9)") == ["s1.seq_a"]


def test_line_stays_within_the_byte_cap():
    long_name = "s1.t_a_" + "x" * 120
    found = remedy.problems("GRANT SELECT ON %s TO role_a" % long_name, TEXTS + (long_name,))
    assert len(found) == 1 and "太长" in found[0] and "200" in found[0]
    assert remedy.problems("GRANT SELECT ON %s TO role_a" % long_name[:60], TEXTS + (long_name[:60],)) == []


# ---------------------------------------------------------------- setval 的取值:只收 (SELECT max(列) FROM 模式.表) 这一种子查询(rc9)
SEQ_TEXTS = ("SELECT last_value FROM s1.seq_a", "SELECT max(col_a) AS max_a FROM s1.t_a", "max_a 与 last_value 比大小")


@pytest.mark.parametrize("statement", [
    "SELECT setval('s1.seq_a', (SELECT max(col_a) FROM s1.t_a), true)",
    "SELECT setval('s1.seq_a', (SELECT max(col_a) FROM s1.t_a))",
    "select pg_catalog.setval('s1.seq_a', ( select MAX( col_a ) from s1.t_a ), true);",
    "SELECT setval('s1.seq_a', 9, true)",
    "SELECT setval('s1.seq_a', max(col_a)) FROM s1.t_a",
])
def test_setval_with_the_scalar_max_subquery_is_accepted(statement):
    assert remedy.problems(statement, SEQ_TEXTS) == []
    assert len(remedy.line(remedy.statement_of(statement)).encode("utf-8")) <= remedy.LINE_MAX_BYTES


@pytest.mark.parametrize("statement", [
    "SELECT setval('s1.seq_a', (SELECT max(col_a) FROM s1.t_a WHERE col_a > 0), true)",
    "SELECT setval('s1.seq_a', (SELECT max(col_a) + 1 FROM s1.t_a), true)",
    "SELECT setval('s1.seq_a', (SELECT count(col_a) FROM s1.t_a), true)",
    "SELECT setval('s1.seq_a', (SELECT max(col_a) FROM t_a), true)",
    "SELECT setval('s1.seq_a', (WITH d AS (DELETE FROM s1.t_a RETURNING col_a) SELECT max(col_a) FROM d), true)",
    "SELECT setval('s1.seq_a', (SELECT max(col_a) FROM (SELECT col_a FROM s1.t_a) x), true)",
])
def test_other_subqueries_in_setval_are_refused(statement):
    found = remedy.problems(statement, SEQ_TEXTS)
    assert len(found) == 1 and remedy.SETVAL_SUBQUERY in found[0]


def test_setval_subquery_table_must_have_been_seen_and_stay_one_statement():
    found = remedy.problems("SELECT setval('s1.seq_a', (SELECT max(col_a) FROM s1.t_b), true)", SEQ_TEXTS)
    assert len(found) == 1 and "s1.t_b" in found[0]
    found = remedy.problems("SELECT setval('s1.seq_a', (SELECT max(col_a) FROM s1.t_a)); DELETE FROM s1.t_a", SEQ_TEXTS)
    assert found == ["只写一条语句（去掉中间的分号）"]


# ---------------------------------------------------------------- 接进 propose:拒收不登记,收下写进区块一行

def test_refused_remedy_is_not_registered():
    with pytest.raises(propose.ProposalRejected) as caught:
        propose.submit(_inp("DROP TABLE s1.t_a"), S)
    assert caught.value.error == remedy.ERROR and caught.value.problems[-1] == remedy.RETRY
    assert proposals.select([]) == []
    assert propose.submit(_inp(), S)["status"] == "new"           # 去掉 remedy 照常登记


def test_accepted_remedy_is_one_paragraph_outside_sql_and_decides():
    out = propose.submit(_inp("GRANT USAGE ON SCHEMA s1 TO role_a;"), S)
    block = out["answer_block"]
    want = "判读确认后的处置（由 DBA 经审批后人工执行）：`GRANT USAGE ON SCHEMA s1 TO role_a`"
    assert out["remedy"] == "GRANT USAGE ON SCHEMA s1 TO role_a"
    # 第 15 轮 R1:LINE 原样单独成段,后面另起一段写这类语句的风险、回退、复验,再接登记语句
    elements = remedy.elements_line(out["remedy"])
    assert "风险是" in elements and "关于回退" in elements and "复验" in elements
    assert "\n\n%s\n\n%s\n\n**登记语句**" % (want, elements) in block
    assert len(want.encode("utf-8")) <= remedy.LINE_MAX_BYTES
    decides = next(line for line in block.splitlines() if line.startswith("- 拿到后怎么判断"))
    assert "GRANT" not in decides
    fences = block.split("```")
    assert all("GRANT USAGE" not in fences[i] for i in range(1, len(fences), 2))      # 不在任何代码块里
    assert proposals.select([out["proposal_id"]])[0]["uses"][-1]["remedy"] == out["remedy"]


def test_no_remedy_leaves_the_block_as_before():
    block = propose.submit(_inp(), S)["answer_block"]
    assert "判读确认后的处置" not in block and "\n- 执行库：" in block


def test_resubmitting_the_same_sql_uses_this_remedy():
    first = propose.submit(_inp("REINDEX INDEX s1.idx_a", gap=TEXTS[1]), S)
    again = propose.submit(_inp("ALTER INDEX s1.idx_a REBUILD", gap=TEXTS[1]), S)
    assert again["status"] == "duplicate" and again["proposal_id"] == first["proposal_id"]
    assert "`ALTER INDEX s1.idx_a REBUILD`" in again["answer_block"] and "REINDEX" not in again["answer_block"]


def test_ledger_display_mode_keeps_the_line():
    compact = settings.load({"GSDB_WL_USER_ID": "999999999", "GSDB_WL_PROPOSAL_DISPLAY": "ledger"})
    block = propose.submit(_inp("GRANT USAGE ON SCHEMA s1 TO role_a"), compact)["answer_block"]
    tail = "：`GRANT USAGE ON SCHEMA s1 TO role_a`\n\n%s\n" % remedy.elements_line("GRANT USAGE ON SCHEMA s1 TO role_a")
    assert "SELECT" not in block and block.endswith(tail)      # LINE 后接五要素段(第 15 轮 R1)


def test_objects_found_in_the_ledger_readings_pass_through_propose():
    item = EvidenceItem(id="E1", source="triage.locks", summary="取数结果里有 s1.t_b 一行", metric="rows", value=3,
                        category="privilege")
    path = str(save_ledger(EvidenceLedger(ledger_id="20261221-020000-abcdefabcdef", instance_key="inst__db",
                                          env_summary="合成实例", items=(item,))))
    with pytest.raises(propose.ProposalRejected):
        propose.submit(_inp("GRANT SELECT ON s1.t_b TO role_a"), S)
    out = propose.submit(_inp("GRANT SELECT ON s1.t_b TO role_a", ledger=path), S)
    assert "`GRANT SELECT ON s1.t_b TO role_a`" in out["answer_block"]


# ---------------------------------------------------------------- 输入与申请写法:可选,预填空串

def test_json_input_takes_remedy_and_template_leaves_it_empty():
    fields, problems = parse_json_input(json.dumps({"sql": SQL, "remedy": "REINDEX INDEX s1.idx_a"}))
    assert problems == [] and fields["remedy"] == "REINDEX INDEX s1.idx_a"
    body = cmds.propose_template("SELECT relname FROM pg_class").split("<<'JSON'\n", 1)[1].rsplit("\nJSON", 1)[0]
    assert json.loads(body)["remedy"] == ""


def test_search_render_marks_remedy_optional():
    out = {"need": "要什么", "draft": {"sources": [], "columns": [], "filters": []},
           "catalog": {"total": 0, "runnable": 0, "with_body": True, "refreshed_at": "-"},
           "budget": {"search_left": 2, "run_left": 4, "propose_left": 2}, "candidates": [],
           "propose_template": cmds.propose_template("SELECT relname FROM pg_class")}
    text = render.search(out)
    assert render.REMEDY_NOTE in text and "可选" in render.REMEDY_NOTE and "留空" in render.REMEDY_NOTE
    assert render.REMEDY_NOTE not in render.search({**out, "propose_template": ""})
    # v1.7.3 rc9:检索输出里不列能收的类别(只在 SKILL.md 与拒收说明里列),免得为写处置语句去申请
    assert not [w for w in ("授权", "序列", "触发器", "索引", "GRANT", "setval") if w in render.REMEDY_NOTE]
    assert "不为写处置语句申请" in render.REMEDY_NOTE
