"""propose 回包:remedy 留空时提示按判读分支写条件式处置(v1.7.3 rc9)。

曾经:列清单的申请提交时还不知道结果落在哪一支,remedy 留空;回答又写成「给不出要补的语句」,处置一句没有。
现在:remedy 为空、预检没失败时,回包在「回答末尾照抄」上面多一行,叫回答按「拿到后怎么判断」的分支写
「若核对显示……，由 DBA 经审批后人工执行：`语句`」。这一行只在回包里:不进区块、不进申请清单;不列类别名。
remedy 非空、预检失败时没有这一行。名称都是编的。
"""
import json
import pathlib
import re
import sys

import pytest

AGENT = pathlib.Path(__file__).resolve().parents[1]
sys.path.insert(0, str(AGENT))

from common.grmp.client import Operation, OperationParam  # noqa: E402
from common.wl import catalog as cat  # noqa: E402
from common.wl import propose, render, settings  # noqa: E402
from common.wl.localdefs import LocalDef  # noqa: E402
from common.wl.propose_check import ProposedParam  # noqa: E402

S = settings.load({"GSDB_WL_USER_ID": "999999999"})
EXPLAIN_OP = Operation("3", "explain.plan_text", "SQL", "EXPLAIN (ANALYZE false, FORMAT TEXT) {{sql}}",
                       params=(OperationParam("dbName", "String", False, ""), OperationParam("sql", "String", True, "")))
LIMIT = ProposedParam("limit", "Integer", "返回行数上限", "100")
SQL = ("SELECT c.relname, c.relacl::text AS acl_text FROM pg_class c JOIN pg_namespace n ON n.oid = c.relnamespace "
       "WHERE n.nspname = 'app_x' LIMIT {{limit}}")
FIX = "GRANT USAGE ON SCHEMA app_x TO role_x"
HEAD = "回答末尾照抄下面这一节（不要改写编号）："


@pytest.fixture(autouse=True)
def _dirs(tmp_path, monkeypatch):
    monkeypatch.setenv("GSDB_HOME", str(tmp_path / "home"))
    monkeypatch.setenv("GSDB_REPORTS_DIR", str(tmp_path / "reports"))


def _catalog():
    return cat.build([EXPLAIN_OP], S, local={"explain.plan_text": LocalDef("explain.plan_text", EXPLAIN_OP.cmd,
                                                                            "explain")}, owners={})


class _Client:
    def invoke_id(self, op_id, values=None):
        return [{"QUERY PLAN": "Seq Scan"}]


def _inp(remedy=""):
    return propose.ProposalInput(
        sql=SQL, params=(LIMIT,), instance="10.0.0.1", session="s1",
        purpose="app_x 模式下各对象名（relname）与访问控制列表（acl_text）",
        gap="账号 role_x 访问 app_x 下的对象报没有权限，不知道缺的是模式一级还是对象一级",
        decides="acl_text 里没有 role_x 的对象就是缺对象一级权限；都有时缺的是模式一级",
        impact="确定缺哪一级后补授范围随之确定", remedy=remedy)


def _out(status="passed", remedy=""):
    out = {"proposal_id": "P-20300102-abc123", "status": "new", "ledger_file": "/tmp/x.json",
           "precheck": {"status": status}, "answer_block": "### 建议加入白名单的 SQL（申请编号 P-20300102-abc123）"}
    return {**out, "remedy": remedy} if remedy else out


# ---------------------------------------------------------------- 有提示
@pytest.mark.parametrize("status", ["passed", "skipped"])
def test_empty_remedy_with_precheck_not_failed_gets_the_hint(status):
    text = render.propose(_out(status))
    assert render.REMEDY_EMPTY_HINT in text
    assert text.index(render.REMEDY_EMPTY_HINT) < text.index(HEAD), "在「回答末尾照抄」上面,不在区块里"


def test_hint_reaches_the_cli_output_but_not_the_block_or_the_proposal_file():
    out = propose.submit(_inp(), S, _catalog(), _Client())
    assert "remedy" not in out
    text = render.propose(out)
    assert render.REMEDY_EMPTY_HINT in text
    assert render.REMEDY_EMPTY_HINT not in out["answer_block"]
    saved = json.loads(pathlib.Path(out["ledger_file"]).read_text(encoding="utf-8"))
    assert render.REMEDY_EMPTY_HINT not in json.dumps(saved, ensure_ascii=False)


# ---------------------------------------------------------------- 没有提示
def test_filled_remedy_gets_no_hint():
    out = propose.submit(_inp(FIX), S, _catalog(), _Client())
    assert out["remedy"] == FIX
    assert render.REMEDY_EMPTY_HINT not in render.propose(out)


def test_failed_precheck_gets_no_hint():
    text = render.propose(_out("failed"))
    assert text.startswith(render.PRECHECK_FAILED_HEAD)
    assert render.REMEDY_EMPTY_HINT not in text


def test_filled_remedy_with_failed_precheck_gets_no_hint():
    assert render.REMEDY_EMPTY_HINT not in render.propose(_out("failed", FIX))


# ---------------------------------------------------------------- 提示的写法
def test_hint_names_no_statement_kinds():
    kinds = re.compile(r"grant|revoke|setval|sequence|reindex|rebuild|trigger|index|授权|序列|触发器|索引|重建",
                       re.I)
    assert not kinds.search(render.REMEDY_EMPTY_HINT)


def test_hint_asks_for_conditional_statements_per_branch():
    hint = render.REMEDY_EMPTY_HINT
    assert "「拿到后怎么判断」" in hint and "若核对显示" in hint and "由 DBA 经审批后人工执行" in hint
    assert "不为没有对应语句的分支编语句" in hint


@pytest.mark.parametrize("sql,expected", [
    ("SELECT relpersistence FROM pg_class", "补数"),
    ("SELECT confrelid, conkey FROM pg_constraint WHERE contype = 'f'", "索引"),
    ("SELECT indisusable FROM pg_index", "重建"),
])
def test_proposal_with_no_approved_change_only_gives_conditional_steps(sql, expected):
    from common.wl.answer import answer_block
    p = dict(proposal_id="p", sql=sql, purpose="核对", gap="空", impact="继续", decides="待核",
             params=[], exec_db="business", precheck={"status": "passed"}, dml="")
    block = answer_block(p, S)
    assert expected in block and "人工执行" in block and "若" in block
    p["precheck"] = {"status": "failed"}
    assert "人工执行" not in answer_block(p, S)
