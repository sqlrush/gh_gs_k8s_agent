"""参数允许清单(common/guc_policy.py)的单测与守卫。

2026-11-05 行方要求诊断站在应用 / 运维 DBA 角度:只有非常典型的场景才建议调内核参数。允许清单只有一份,
这里核对三件事:识别规则本身;安全红线里列的参数与清单一致;全部技能的输出文字与文档里**建议修改**的参数都合规
(清单外的不许建议,清单内的要按本类写法写)—— 以后谁在脚本或文档里加回一句「调大 shared_buffers」,这里就红。
"""
import ast
import pathlib
import sys

import pytest

_ROOT = pathlib.Path(__file__).resolve().parents[1]
sys.path.insert(0, str(_ROOT))

from common import guc_policy as gp  # noqa: E402

# 识别成「建议」但其实是描述状态或引用行方案例的句子:逐条说明为什么不算,新增要写理由
EXEMPT = {
}


def test_categories_do_not_overlap_and_names_are_known():
    cats = [set(gp.TYPICAL), set(gp.SCOPED), set(gp.OBSERVABILITY), set(gp.BASELINE)]
    for i, a in enumerate(cats):
        for b in cats[i + 1:]:
            assert not a & b
    assert not set(gp.CATEGORY) & set(gp.NOT_ADVISED)


@pytest.mark.parametrize("text,expect", [
    ("处置:调大 random_page_cost 到 1.1", [("random_page_cost", "不在")]),
    ("不要调大 query_dop", []),                                   # 禁止句不是建议
    ("生产实例 shared_buffers 等全局参数不因单次指标调整。", []),
    ("不能因为一次采样就调高 shared_buffers", []),
    ("仅凭单次采样调整 shared_buffers", [("shared_buffers", "不在")]),
    ("不因单次指标调整 shared_buffers，但可以调高 wal_buffers", [("wal_buffers", "不在")]),
    ("不因单次告警而停库即可调大 shared_buffers", [("shared_buffers", "不在")]),
    ("SET statement_timeout = 5000", [("statement_timeout", "D 类")]),  # 回答里的命令也是建议
    ("需运维评估后调大 autovacuum_max_workers", []),
    ("调大 autovacuum_max_workers", [("autovacuum_max_workers", "A 类")]),
    ("只对这条 SQL 在会话级 SET work_mem='64MB'", []),
    ("调大 work_mem", [("work_mem", "B 类")]),
    ("需运维开启 enable_stmt_track 后才能取到", []),
    ("max_connections 当前 1000,已用 990", []),                   # 只读:没有修改动词
    ("表 t_order 的表级 autovacuum_vacuum_scale_factor 调小", []),
    ("限速的表在表级调小 autovacuum_vacuum_cost_delay", []),          # autovacuum_* 表级存储参数属 B 类
    ("调小 autovacuum_vacuum_cost_delay", [("autovacuum_vacuum_cost_delay", "不在")]),
])
def test_recognition(text, expect):
    got = [(n, why) for n, _s, why in gp.violations(text)]
    assert len(got) == len(expect)
    for (n, why), (en, ew) in zip(got, expect):
        assert n == en and ew in why


@pytest.mark.parametrize(("text", "parameters"), [
    ("该会话执行 update app.orders set status='LOCKED' 后仍未提交", []),
    ("执行 UPDATE ONLY app.orders AS t SET random_page_cost=1 WHERE id=42 后回滚", []),
    ('原语句 UPDATE "Sales"."Order" o SET "work_mem"=8，复查持锁事务', []),
    ("原语句 INSERT INTO t VALUES (1) ON CONFLICT(id) DO UPDATE SET work_mem=8", []),
    ("UPDATE t SET status='示例 SET random_page_cost = 1' 后观察", []),
    ("UPDATE app.orders SET status='LOCKED' 后执行 SET status=active", ["status"]),
    ("UPDATE app.orders SET random_page_cost=3 后请调大 shared_buffers", ["shared_buffers"]),
    ("SET LOCAL random_page_cost=2 后记录原语句 UPDATE t SET status=1", ["random_page_cost"]),
    ("原语句 UPDATE app.orders\nSET work_mem=1；另行 SET SESSION work_mem TO '4MB'", ["work_mem"]),
    ("UPDATE t SET status=set_config('random_page_cost','2',false)", ["random_page_cost"]),
])
def test_column_assignment_preserves_separate_parameter_advice(text, parameters):
    assert [name for name, _ in gp.recommendations(text)] == parameters


def test_red_lines_name_exactly_the_typical_parameters():
    text = (_ROOT / "common" / "red_lines.md").read_text(encoding="utf-8")
    clause = text[text.index("站在应用 DBA / 运维 DBA 的角度"):]
    for name in gp.TYPICAL:
        assert "`%s`" % name in clause, "安全红线没列出 A 类参数 %s" % name
    for name in ("work_mem", "lockwait_timeout"):
        assert "`%s`" % name in clause
    named = {n for n in gp.KNOWN if "`%s`" % n in clause}
    assert named <= set(gp.TYPICAL) | set(gp.SCOPED), "红线里点名了清单外的参数:%s" % (named - set(gp.TYPICAL) - set(gp.SCOPED))


def _texts(path: pathlib.Path):
    """一个文件里会给到人(或模型)看的文字:.py 取字符串常量,.md 逐行。"""
    raw = path.read_text(encoding="utf-8")
    if path.suffix == ".md":
        return list(enumerate(raw.splitlines(), 1))
    tree = ast.parse(raw)
    internal = {id(n.value) for n in ast.walk(tree) if isinstance(n, ast.Expr) and isinstance(n.value, ast.Constant)}
    for n in ast.walk(tree):
        if (isinstance(n, ast.Call) and isinstance(n.func, ast.Attribute) and n.args
                and (n.func.attr == "execute" or (path.name == "store_graph.py" and n.func.attr == "run"))):
            internal.update(id(part) for part in ast.walk(n.args[0]))  # 驱动接收的 SQL、图查询
        if path.name == "gsql_backend.py" and isinstance(n, ast.FunctionDef) and n.name == "_prefix":
            internal.update(id(part) for part in ast.walk(n))  # 交给 gsql 的会话初始化语句
    out = []
    for node in ast.walk(tree):            # 文档字符串是写给开发者的,不进输出,不扫
        if isinstance(node, ast.Constant) and isinstance(node.value, str) and id(node) not in internal:
            out.append((node.lineno, node.value))
    return out


def test_internal_sql_and_visible_sql_are_distinguished_by_their_caller(tmp_path):
    path = tmp_path / "report.py"
    sql = "SET statement_timeout = 5000"
    path.write_text(f'db.execute("{sql}")\nprint("{sql}")\n', encoding="utf-8")
    assert _texts(path) == [(2, sql)]
    assert gp.violations(_texts(path)[0][1])


def _sources():
    skip = {"tests", "testdata", "grmp_middleware", "tools", "__pycache__"}
    for p in sorted(_ROOT.rglob("*")):
        if p.is_file() and p.suffix in (".py", ".md") and not skip & set(p.relative_to(_ROOT).parts) \
                and p.name != "guc_policy.py":
            yield p


def test_no_skill_text_recommends_parameters_outside_the_policy():
    bad, used = [], set()
    for p in _sources():
        rel = p.relative_to(_ROOT).as_posix()
        for line, text in _texts(p):
            for name, sentence, why in gp.violations(text):
                if (rel, name) in EXEMPT:
                    used.add((rel, name))
                    continue
                bad.append("%s:%d %s —— %s:%s" % (rel, line, name, why, sentence[:60]))
    assert not bad, "这些地方建议了允许清单外的参数,或没按本类写法写(common/guc_policy.py):\n" + "\n".join(bad)
    assert used == set(EXEMPT), "豁免里有已经不存在的条目:%s" % (set(EXEMPT) - used)
