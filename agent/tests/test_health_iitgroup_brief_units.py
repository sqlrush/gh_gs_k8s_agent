"""体检:事务中空闲按语句归并,标题里的语句截断(skills/gaussdb-health/scripts/iitgroup.brief)。

标题原先把每类语句截到 40 字,UPDATE 的 SET 后面只剩第一列,改了哪几列从标题里看不出来。钉住:
  · 标题里的语句与表里的语句同长(TEXT_CHARS);不超长时原样;
  · 超长时先截 WHERE 后面的条件:表名、SET 后面的列名在前面保住,句末的 FOR UPDATE / FOR SHARE 也留着;
  · 条件之前就放不下时从尾部截(与表里的截法一样);表里的语句列不变。
"""
import pathlib
import sys

_ROOT = pathlib.Path(__file__).resolve().parents[1]
_SCRIPTS = _ROOT / "skills" / "gaussdb-health" / "scripts"
# health 与别的技能有同名模块:按 health 的文件名全部清掉再载入
for _m in [p.stem for p in _SCRIPTS.glob("*.py")]:
    sys.modules.pop(_m, None)
sys.path.insert(0, str(_SCRIPTS))
sys.path.insert(0, str(_ROOT))

import iitgroup  # noqa: E402
from util import trunc  # noqa: E402

N = iitgroup.TEXT_CHARS
LONG_SET = "UPDATE app_s.t_x SET status = 'a', flag_y = 'b', upd_time = now() WHERE id = 1 AND region = 'r' AND k = 2"
LOCKING = ("select id, status, amount, owner from app_s.t_long_name "
           "where id = 1 and status = 'x' and owner = 'y' for update")


def _iit(i, query, idle=100.0):
    return {"pid": str(i), "usename": "u1", "state": "idle in transaction", "xact_age_s": str(idle + 10),
            "state_age_s": str(idle), "query": query}


def _lead(d):
    """标题里「按语句归并 N 类：`」之后、第一个「` 这类会话有」之前的语句。"""
    return d.headline.split("类：`", 1)[1].split("` 这类会话有", 1)[0]


def test_headline_keeps_the_set_columns_past_the_old_forty_characters():
    shape = iitgroup.shape(LONG_SET)
    assert len(shape) > N and shape.index("upd_time") > 40
    d = iitgroup.build([_iit(i, LONG_SET) for i in range(3)], 3)
    lead = _lead(d)
    assert "flag_y = ?" in lead and "upd_time = now()" in lead and lead.endswith("…")
    assert lead.startswith(shape.split(" WHERE ")[0] + " WHERE "), "截在条件里"
    assert d.rows[0][0] == trunc(shape, N) and len(lead) <= N + 1, "与表里的语句同长,表里的语句列照旧"


def test_short_statements_are_unchanged_in_headline_and_table():
    d = iitgroup.build([_iit(i, "UPDATE t_a SET status = 'x' WHERE id = 42") for i in range(2)], 2)
    assert _lead(d) == "UPDATE t_a SET status = ? WHERE id = ?" == d.rows[0][0]
    assert iitgroup.brief("select ?") == "select ?"


def test_the_condition_is_cut_before_a_trailing_lock_clause():
    shape = iitgroup.shape(LOCKING)
    out = iitgroup.brief(shape)
    assert len(shape) > N and len(out) <= N + 1
    assert out.startswith("select id, status, amount, owner from app_s.t_long_name where id = ?")
    assert out.endswith("… for update"), "锁定子句留着"
    assert trunc(shape, N).endswith("…") and "for update" not in trunc(shape, N), "原先从尾部截会丢掉它"


def test_without_room_before_the_condition_it_falls_back_to_cutting_the_tail():
    wide = "UPDATE s.t SET " + ", ".join("col_%d = ?" % i for i in range(12)) + " WHERE id = ?"
    no_where = "SELECT " + ", ".join("col_%d" % i for i in range(20)) + " FROM s.t"
    for text in (wide, no_where):
        assert len(text) > N and iitgroup.brief(text) == trunc(text, N)
