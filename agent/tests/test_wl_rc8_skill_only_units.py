"""L0 · 检索不再叫人 run 白名单传不了参数的我方技能条目(common/wl/match.py list_params / skill_only,v1.7.2 rc8)。

我方技能在用的条目里,整个 IN (…) 列表就是一个取值原样替换的参数的,取值要带好引号拼成 'a','b',
白名单 run 的参数校验不放行单引号,永远传不了:「怎么用」与「下一步」只叫人用技能取,不提 run。
从 SQL 与参数定义自动认,不列编号;其余条目措辞不变。
"""
import pathlib
import sys

AGENT = pathlib.Path(__file__).resolve().parents[1]
sys.path.insert(0, str(AGENT))

from common.wl import match, sqlparse  # noqa: E402
from common.wl.catalog import WlEntry  # noqa: E402
from common.wl.localdefs import local_defs  # noqa: E402
from common.wl.params import ParamSpec  # noqa: E402

LIST_SQL = "SELECT relname, reltuples FROM pg_class WHERE relname IN ({{names}}) LIMIT 50"
PLAIN_SQL = "SELECT relname, reltuples FROM pg_class WHERE relname = '{{name}}' LIMIT 50"
OLD_HOW = "先用 %s；技能输出里确实没有所需列时可直接执行（run --id %s）"
OLD_STEP = "首选是我方技能在用、且覆盖所需数据的条目：先用 %s；技能输出里确实没有所需列再直接执行它"


def _entry(sql, params, owner="gaussdb-made-up-skill", eid="41"):
    return WlEntry(id=eid, name="made_up.tables", type="SQL", origin="ours", params=tuple(params), sql=sql,
                   owner_skill=owner, runnable=True, parsed=sqlparse.parse(sql))


def _covered(e):
    return match.judge_entry(e, "表的行数", sqlparse.parse(e.sql), sqlparse.fingerprint(e.sql))


def test_exactly_ten_registered_entries_take_a_quoted_list_param():
    defs = local_defs()
    hits = [n for n, d in defs.items() if match.list_params(d.sql, d.params)]
    assert len(defs) == 196 and len(hits) == 10


def test_list_params_reads_sql_and_param_types():
    s = ParamSpec("names", "String")
    assert match.list_params(LIST_SQL, [s]) == ("names",)
    assert match.list_params("SELECT 1 FROM t WHERE c in ( {{names}} )", [s]) == ("names",)
    assert match.list_params("SELECT 1 FROM t WHERE at IN ({{ts}})", [ParamSpec("ts", "DateTime")]) == ("ts",)
    assert match.list_params(PLAIN_SQL, [ParamSpec("name", "String")]) == ()            # 带引号的单个取值
    assert match.list_params("SELECT 1 FROM t WHERE c IN ('{{names}}')", [s]) == ()      # 占位在引号里
    assert match.list_params("SELECT 1 FROM t WHERE n IN ({{n}})", [ParamSpec("n", "Integer")]) == ()
    assert match.list_params("SELECT 1 FROM t WHERE c IN ({{names}}, 'x')", [s]) == ()   # 列表里还有别的项
    assert match.list_params("SELECT 1 FROM t WHERE c IN ({{other}})", [s]) == ()        # 不是登记的参数
    assert match.list_params("-- IN ({{names}})\nSELECT 1", [s]) == () and match.list_params(None, [s]) == ()


def test_skill_entry_with_a_list_param_points_to_the_skill_only():
    e = _entry(LIST_SQL, [ParamSpec("names", "String")])
    cand = _covered(e)
    assert cand.verdict == match.USE_SKILL and cand.covered
    assert cand.how == match.SKILL_ONLY_HOW % ("gaussdb-made-up-skill", "names") and "run --id" not in cand.how
    step = match.next_step([cand], [], True)
    assert step == match.SKILL_ONLY_STEP % "gaussdb-made-up-skill" and "run --id" not in step


def test_other_skill_entries_keep_their_wording():
    e = _entry(PLAIN_SQL, [ParamSpec("name", "String")])
    cand = _covered(e)
    assert cand.verdict == match.USE_SKILL and cand.how == OLD_HOW % ("gaussdb-made-up-skill", "41")
    assert match.next_step([cand], [], True) == OLD_STEP % "gaussdb-made-up-skill"


def test_entries_that_are_not_skill_first_are_untouched():
    site = _entry(LIST_SQL, [ParamSpec("names", "String")], owner=None)                  # 现场条目:照旧
    assert not match.skill_only(site) and match.list_params(site.sql, site.user_params) == ("names",)
    assert _covered(site).verdict == match.DIRECT
    login = _entry(LIST_SQL, [ParamSpec("names", "String")], owner="gaussdb-login")       # 登录类:不算「先用技能」
    assert not match.skill_only(login)
