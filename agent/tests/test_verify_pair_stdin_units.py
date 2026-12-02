"""改写验证的一对 SQL 从标准输入读(2026-12-01 v1.5.5,「SQL 里带 > 被命令白名单拦掉」)。

命令白名单按通配符匹配,`*>*` 分不清引号里的 `>`:`verify.py --original '… a >= ? …' --rewrite '…'` 整条被拦。
加引号的 heredoc 正文现在放行,所以 sqltune / proctune 的 verify.py 加 `--pair-stdin`,从标准输入读
{"original": …, "rewrite": …, "indexes": […]};老写法 --original / --rewrite 照样能用。提示词同步改成 heredoc 写法,
heredoc 的收尾行在提示词里顶格(缩进了就收不了尾)。
"""
import importlib
import io
import json
import pathlib
import re
import sys

import pytest

_ROOT = pathlib.Path(__file__).resolve().parents[1]
sys.path.insert(0, str(_ROOT))
_SQLTUNE = str(_ROOT / "skills" / "gaussdb-sqltune" / "scripts")
_PROCTUNE = str(_ROOT / "skills" / "gaussdb-proctune" / "scripts")

from common import sqlpair  # noqa: E402

# sqltune / proctune 的同级模块同名:按技能临时换进来、用完换回,不污染别的测试文件(同 test_proctune_dyncall_units)
_SIBLINGS = ("verify", "evidence", "render", "cost", "hypoindex", "sqlfetch", "systables", "plantree",
             "rewritediff", "sysprocs")

ORIG = "select * from fl.orders where created_at >= ? and status <> 'x'"
REWRITE = "select o.* from fl.orders o where o.created_at >= ? and o.status < 'x' or o.status > 'x'"
ORIG_REAL = "select * from fl.orders where created_at >= '2026-01-01' and status <> 'x'"
REWRITE_REAL = "select o.* from fl.orders o where o.created_at >= '2026-01-01' and (o.status < 'x' or o.status > 'x')"


def _load(skill_dir: str):
    saved = {k: sys.modules.pop(k) for k in _SIBLINGS if k in sys.modules}
    sys.path.insert(0, skill_dir)
    try:
        return importlib.import_module("verify"), saved
    finally:
        sys.path.remove(skill_dir)


def _restore(saved):
    for k in _SIBLINGS:
        sys.modules.pop(k, None)
    sys.modules.update(saved)


@pytest.fixture()
def sqltune_verify():
    mod, saved = _load(_SQLTUNE)
    yield mod
    _restore(saved)


@pytest.fixture()
def proctune_verify():
    mod, saved = _load(_PROCTUNE)
    yield mod
    _restore(saved)


# ---------------------------------------------------------------- common/sqlpair.py

def test_pair_with_comparison_operators_and_raw_newlines_is_read_as_is():
    text = ('{"original": "%s",\n "rewrite": "select o.*\n  from fl.orders o\n where o.a >= 1",\n'
            ' "indexes": "CREATE INDEX ON fl.orders(a) WHERE a > 0"}' % ORIG)
    p = sqlpair.parse(text)
    assert p.original == ORIG and ">=" in p.original and "<>" in p.original
    assert p.rewrite == "select o.*\n  from fl.orders o\n where o.a >= 1", "SQL 里的换行可以原样写在 JSON 字符串里"
    assert p.indexes == ("CREATE INDEX ON fl.orders(a) WHERE a > 0",)


@pytest.mark.parametrize("text,expect", [
    ("", "标准输入是空的"),
    ("select 1", "不是合法 JSON"),
    ("[1, 2]", "JSON 对象"),
    ('{"original": "select 1"}', "rewrite 必须是非空字符串"),
    ('{"original": " ", "rewrite": "select 1"}', "original 必须是非空字符串"),
    ('{"original": "select 1", "rewrite": "select 2", "indexes": [1]}', "indexes 要写成字符串列表"),
])
def test_bad_input_says_how_to_pass_it(text, expect):
    with pytest.raises(sqlpair.PairError) as e:
        sqlpair.parse(text)
    assert expect in str(e.value)


def test_the_two_ways_cannot_be_mixed_and_the_old_way_still_works():
    import argparse
    ap = argparse.ArgumentParser()
    sqlpair.add_args(ap)
    old = sqlpair.resolve(ap.parse_args(["--original", "select 1", "--rewrite", "select 2"]))
    assert old == sqlpair.SqlPair("select 1", "select 2")
    with pytest.raises(sqlpair.PairError):
        sqlpair.resolve(ap.parse_args(["--pair-stdin", "--original", "select 1"]), stdin=io.StringIO("{}"))
    with pytest.raises(sqlpair.PairError) as e:
        sqlpair.resolve(ap.parse_args([]))
    assert "--pair-stdin" in str(e.value), "两样都没给:说清新写法"


def test_cli_and_json_indexes_are_merged_without_duplicates():
    pair = sqlpair.SqlPair("a", "b", ("CREATE INDEX ON t(a)", "CREATE INDEX ON t(b)"))
    assert sqlpair.merged_indexes(["CREATE INDEX ON t(a)"], pair) == ["CREATE INDEX ON t(a)", "CREATE INDEX ON t(b)"]


# ---------------------------------------------------------------- sqltune 的 verify.py

def _stdin(monkeypatch, payload):
    monkeypatch.setattr(sys, "stdin", io.StringIO(json.dumps(payload, ensure_ascii=False)))


def _no_session(mod, monkeypatch):
    def no_session(name):
        raise mod.access.SessionUnavailable("中间件每次调用独立连接")
    monkeypatch.setattr(mod.access, "session_for", no_session)
    monkeypatch.setattr(mod.access, "for_conn", lambda name, timeout=None: object())
    monkeypatch.setattr(mod.cli, "apply_session_arg", lambda args: None)


def test_sqltune_verify_reads_the_pair_from_stdin(sqltune_verify, monkeypatch, capsys):
    seen = {}

    def cost_only(runner, original, rewrite, schema, min_speedup, index_requested=False):
        seen.update(original=original, rewrite=rewrite, schema=schema, index_requested=index_requested)
        raise ValueError("stop here")

    _no_session(sqltune_verify, monkeypatch)
    monkeypatch.setattr(sqltune_verify, "cost_only", cost_only)
    _stdin(monkeypatch, {"original": ORIG_REAL, "rewrite": REWRITE_REAL, "indexes": ["CREATE INDEX ON fl.orders(created_at)"]})
    rc = sqltune_verify.main(["--schema", "fl", "--pair-stdin"])
    assert rc == 1 and seen == {"original": ORIG_REAL, "rewrite": REWRITE_REAL, "schema": "fl", "index_requested": True}


def test_sqltune_verify_old_flags_still_work(sqltune_verify, monkeypatch):
    seen = {}

    def cost_only(runner, o, r, schema, ms, index_requested=False):
        seen.update(o=o, r=r)
        raise ValueError("stop here")

    _no_session(sqltune_verify, monkeypatch)
    monkeypatch.setattr(sqltune_verify, "cost_only", cost_only)
    assert sqltune_verify.main(["--original", ORIG_REAL, "--rewrite", REWRITE_REAL]) == 1
    assert seen == {"o": ORIG_REAL, "r": REWRITE_REAL}


def test_sqltune_verify_rejects_mixing_and_empty_stdin(sqltune_verify, monkeypatch, capsys):
    monkeypatch.setattr(sqltune_verify.cli, "apply_session_arg", lambda args: None)
    _stdin(monkeypatch, {"original": "select 1", "rewrite": "select 2"})
    with pytest.raises(SystemExit) as e:
        sqltune_verify.main(["--pair-stdin", "--original", "select 1"])
    assert e.value.code == 2
    monkeypatch.setattr(sys, "stdin", io.StringIO(""))
    with pytest.raises(SystemExit):
        sqltune_verify.main(["--pair-stdin"])
    assert "<<'JSON'" in capsys.readouterr().err, "报错里给出 heredoc 写法"


# ---------------------------------------------------------------- proctune 的 verify.py

def test_proctune_verify_reads_the_pair_from_stdin(proctune_verify, monkeypatch, capsys):
    seen = {}

    def verify_combined(db, original, rewrite, indexes, auto, min_speedup, equiv):
        seen.update(original=original, rewrite=rewrite, indexes=list(indexes), auto=auto)
        raise ValueError("stop here")

    monkeypatch.setattr(proctune_verify.access, "session_for", lambda name: _Db())
    monkeypatch.setattr(proctune_verify.cli, "apply_session_arg", lambda args: None)
    monkeypatch.setattr(proctune_verify, "verify_combined", verify_combined)
    _stdin(monkeypatch, {"original": ORIG_REAL, "rewrite": REWRITE_REAL, "indexes": ["CREATE INDEX ON fl.orders(status)"]})
    assert proctune_verify.main(["--index", "CREATE INDEX ON fl.orders(created_at)", "--pair-stdin"]) == 1
    assert seen == {"original": ORIG_REAL, "rewrite": REWRITE_REAL, "auto": False,
                    "indexes": ["CREATE INDEX ON fl.orders(created_at)", "CREATE INDEX ON fl.orders(status)"]}


class _Db:
    def set_statement_timeout(self, s):
        pass

    def close(self):
        pass


def test_proctune_verify_old_flags_still_work(proctune_verify, monkeypatch):
    seen = {}
    monkeypatch.setattr(proctune_verify.access, "session_for", lambda name: _Db())
    monkeypatch.setattr(proctune_verify.cli, "apply_session_arg", lambda args: None)

    def verify_rewrite(db, o, r, ms, equiv):
        seen.update(o=o, r=r)
        raise ValueError("x")
    monkeypatch.setattr(proctune_verify, "verify_rewrite", verify_rewrite)
    assert proctune_verify.main(["--original", ORIG_REAL, "--rewrite", REWRITE_REAL]) == 1
    assert seen == {"o": ORIG_REAL, "r": REWRITE_REAL}


# ---------------------------------------------------------------- 提示词:不再内联 SQL / JSON,heredoc 收尾行顶格

_SKILLS = _ROOT / "skills"


def _flow(name: str) -> str:
    return (_SKILLS / name / "SKILL.md").read_text(encoding="utf-8")


@pytest.mark.parametrize("name", ["gaussdb-sqltune", "gaussdb-proctune"])
def test_verify_is_taught_with_a_heredoc(name):
    md = _flow(name)
    assert "--pair-stdin <<'JSON'" in md and "\nJSON\n" in md
    assert not re.search(r"^\s*--(original|rewrite|index)\s+'", md, flags=re.M), "命令示例里不再内联 SQL"
    assert "--index 'CREATE" not in md


@pytest.mark.parametrize("ref", ["gaussdb-sqltune", "gaussdb-proctune"])
def test_rewrite_patterns_reference_uses_the_heredoc_too(ref):
    text = (_SKILLS / ref / "references" / "gaussdb-rewrite-patterns.md").read_text(encoding="utf-8")
    assert "--original '" not in text and "--index '" not in text and "--pair-stdin" in text


def test_wdr_no_longer_pipes_inline_sql_into_explain():
    md = _flow("gaussdb-wdr")
    assert "printf '%s'" not in md and "--sql-stdin --schema <schema> <<'SQL'" in md


@pytest.mark.parametrize("name", ["gaussdb-sqltune", "gaussdb-proctune", "gaussdb-explain", "gaussdb-wdr"])
def test_heredoc_terminators_in_prompts_are_at_column_zero(name):
    """收尾行缩进了 heredoc 就收不了尾 —— 模型照抄提示词时会把缩进一起抄进去。"""
    md = _flow(name)
    for marker in re.findall(r"<<'(SQL|JSON|EOF)'\s*$", md, flags=re.M):
        assert re.search(r"^%s$" % marker, md, flags=re.M), "%s:收尾行 %s 要顶格" % (name, marker)
    assert not re.search(r"^[ \t]+(SQL|JSON|EOF)[ \t]*$", md, flags=re.M), "%s 里有缩进的 heredoc 收尾行" % name


# ---------------------------------------------------------------- proctune 经中间件:只比估算代价(与 sqltune 同一份实现)

class _MiddlewareRunner:
    """经中间件取计划:JSON 计划走 sqltune.plan_json(两技能共用的已登记模板),文本计划走 proctune.plan_text。"""

    def __init__(self, rewrite_cost):
        self.rewrite_cost, self.calls = rewrite_cost, []

    def run(self, script, values=None):
        sql = (values or {})["sql"]
        self.calls.append((script, sql))
        if script == "sqltune.plan_json":
            cost = self.rewrite_cost if "o.created_at" in sql else 1000.0
            return [{"QUERY PLAN": json.dumps([{"Plan": {"Node Type": "Seq Scan", "Startup Cost": 0.0,
                                                         "Total Cost": cost, "Plan Rows": 10, "Plan Width": 8}}])}]
        if script == "proctune.plan_text":
            return [{"QUERY PLAN": "Seq Scan on orders  (cost=0.00..%s rows=10 width=8)" % self.rewrite_cost}]
        raise AssertionError("不该调 %s" % script)


def _through_middleware(mod, monkeypatch, runner):
    def no_session(name):
        raise mod.access.SessionUnavailable("中间件每次调用独立连接")
    monkeypatch.setattr(mod.access, "session_for", no_session)
    monkeypatch.setattr(mod.access, "for_conn", lambda name, timeout=None: runner)
    monkeypatch.setattr(mod.cli, "apply_session_arg", lambda args: None)


@pytest.mark.parametrize("rewrite_cost,verdict", [(100.0, "COST-PASS"), (900.0, "COST-REJECT")])
def test_proctune_verify_through_the_middleware_compares_estimated_cost(proctune_verify, monkeypatch, capsys,
                                                                       rewrite_cost, verdict):
    """原先 proctune 的 verify 在中间件上直接报「需要一条持久会话」退出,而 SKILL.md 教的是「只比估算代价、加 --schema」。"""
    r = _MiddlewareRunner(rewrite_cost)
    _through_middleware(proctune_verify, monkeypatch, r)
    _stdin(monkeypatch, {"original": ORIG_REAL, "rewrite": REWRITE_REAL})
    rc = proctune_verify.main(["--schema", "fl", "--pair-stdin"])
    cap = capsys.readouterr()
    assert rc == 0, cap.err
    assert "## Rewrite Cost Comparison" in cap.out and verdict in cap.out
    assert "## 限制说明" in cap.out and "改写前后的查询结果是否一致" in cap.out
    assert "持久会话" not in cap.err
    assert {s for s, _ in r.calls} == {"sqltune.plan_json", "proctune.plan_text"}


def test_proctune_middleware_json_output_and_index_request(proctune_verify, monkeypatch, capsys):
    _through_middleware(proctune_verify, monkeypatch, _MiddlewareRunner(100.0))
    _stdin(monkeypatch, {"original": ORIG_REAL, "rewrite": REWRITE_REAL, "indexes": ["CREATE INDEX ON fl.orders(status)"]})
    assert proctune_verify.main(["--schema", "fl", "--format", "json", "--pair-stdin"]) == 0
    d = json.loads(capsys.readouterr().out)
    assert d["passed"] is True and d["index_requested"] is True and round(d["speedup"], 1) == 10.0
    assert "索引收益实测" in d["limits"] and "改写前后的查询结果是否一致" in d["limits"]


def test_proctune_middleware_still_refuses_write_statements(proctune_verify, monkeypatch, capsys):
    _through_middleware(proctune_verify, monkeypatch, _MiddlewareRunner(100.0))
    _stdin(monkeypatch, {"original": "delete from fl.orders where id = 1", "rewrite": "delete from fl.orders where id = 1 and true"})
    assert proctune_verify.main(["--pair-stdin"]) == 1
    assert "只读" in capsys.readouterr().err


def test_both_skills_share_one_implementation(sqltune_verify):
    from common import rewrite_cost
    assert sqltune_verify.CostOnlyVerdict is rewrite_cost.CostOnlyVerdict
    assert sqltune_verify._guard_middleware is rewrite_cost.guard_middleware
    mod, saved = _load(_PROCTUNE)
    try:
        src = pathlib.Path(mod.__file__).read_text(encoding="utf-8")
        assert "rewrite_cost.cost_only(" in src and "def report(" not in src, "proctune 不复制一份实现"
    finally:
        _restore(saved)
