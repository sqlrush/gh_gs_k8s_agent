"""v1.7.3 rc5:通用计划遇上倾斜列(sqltune genericskew)、计划节点估算与实际的偏差(skillrecord explain)、
sqltune 认 --sql-id。名称、数字都是合成输入。

预编译语句的缓存计划不看绑定值,`列 = $n` 按 1/n_distinct 估;应用绑定高频值时实际行数是估算的十几倍。
原先这两个数从没同时出现过:列统计没人去取,执行历史里的计划风险提示又截在 actual 之前。
"""
import pathlib
import sys
from types import SimpleNamespace

import pytest

_ROOT = pathlib.Path(__file__).resolve().parents[1]
sys.path.insert(0, str(_ROOT))
sys.path.insert(0, str(_ROOT / "skills" / "gaussdb-sqltune" / "scripts"))

import evidence as tune_ev  # noqa: E402
import genericskew  # noqa: E402
from common.skillrecord import explain as ex  # noqa: E402
from common.skillrecord.base import Scope  # noqa: E402

SQL = ("SELECT r.task_id, count(*) FROM bat.t_task_run r JOIN bat.t_task_def d ON d.task_id = r.task_id "
       "WHERE d.batch_grp = $1 AND r.run_date >= $2 GROUP BY r.task_id")


def _ev(n_distinct=18.0, mcv="{G0,G1,G2}", freqs="{0.712,0.05,0.04}", rows=38640):
    col = tune_ev.ColumnStat(table="bat.t_task_def", column="batch_grp", n_distinct=n_distinct, null_frac=0.0,
                             avg_width=3, correlation=None, most_common_vals=mcv, most_common_freqs=freqs)
    table = tune_ev.TableInfo(schema="bat", name="t_task_def", pages=100, tuples=rows, cur_pages=100, kind="r",
                              size_mb=1.0)
    return SimpleNamespace(columns=[col], tables=[table], plan="")


def test_skewed_column_under_generic_plan_is_reported():
    (f,) = genericskew.findings(_ev(), SQL)
    assert f.kind == "generic_plan_skew" and f.severity == "warn"
    assert "t_task_def.batch_grp = $1" in f.detail
    assert "约 2147 行" in f.detail and "'G0' 占 71.2%" in f.detail and "约 27512 行" in f.detail
    assert "12.8 倍" in f.detail
    assert "use_cplan" in f.advice and "force_custom_plan" in f.advice


@pytest.mark.parametrize("sql,ev", [
    (SQL.replace("$1", "?"), _ev()),                       # 归一化掉的常量不是绑定参数
    (SQL.replace("$1", "'G0'"), _ev()),                    # 常量:定制计划
    (SQL, _ev(freqs="{0.08,0.07,0.06}")),                  # 不倾斜:最高频 8%,通用估算 5.6%
    (SQL, _ev(mcv="", freqs="")),                          # 没有高频值
    (SQL, _ev(rows=0)),                                    # 表行数不知道
])
def test_not_reported(sql, ev):
    assert genericskew.findings(ev, sql) == []


PLAN = """Nested Loop  (cost=0.43..61234.10 rows=2147 width=28) (actual time=0.05..300090.1 rows=27512 loops=1)
  ->  Seq Scan on t_task_def d  (cost=0.00..49819.22 rows=2147 width=20) (actual time=0.01..120.5 rows=27512 loops=1)
        Filter: ((batch_grp)::text = 'G0'::text)
  ->  Index Scan using idx_run_task on t_task_run r  (cost=0.43..5.30 rows=1 width=12) (actual time=0.2..10.9 rows=4 loops=27512)"""


def test_misestimate_pairs_estimate_and_actual():
    items = ex.plan_block(PLAN, "那次执行的实际计划", "", ["2918406613"], Scope("SQL 历史里那次执行"), ex.CATEGORY_HISTORY)
    dev = [it for it in items if it["metric"] == ex.MISESTIMATE_METRIC]
    assert [it["objects"][0] for it in dev] == ["2918406613", "t_task_def"]      # 没有表的节点记在语句上;内层 4 行不记
    text = next(it["summary"] for it in dev if it["objects"][0] == "t_task_def")
    assert "估算 2147 行、实际 27512 行，低估 12.8 倍" in text and "2918406613" in dev[-1]["objects"]


def test_small_or_close_estimates_are_not_recorded():
    close = PLAN.replace("rows=27512 loops=1)\n        Filter", "rows=3000 loops=1)\n        Filter")
    small = "Seq Scan on t  (cost=0.00..1.00 rows=1 width=4) (actual time=0.01..0.02 rows=40 loops=1)"
    assert not [n for n in ex.misestimate_items(small, [], Scope("x"))]
    names = [it["objects"][0] for it in ex.misestimate_items(close, [], Scope("x"))]
    assert "t_task_def" not in names
    assert ex.misestimate_items(PLAN.replace("(actual", "(nope"), [], Scope("x")) == []   # 没有实际值:估算计划


def test_sqltune_accepts_sql_id_flag(monkeypatch):
    import sqltune
    seen = {}

    def stop(*a, **kw):
        seen["called"] = True
        raise SystemExit(0)

    monkeypatch.setattr(sqltune.access, "for_conn", stop)
    with pytest.raises(SystemExit):
        sqltune.main(["--sql-id", "2918406613"])
    assert seen == {"called": True}
    with pytest.raises(SystemExit) as err:
        sqltune.main(["123", "--sql-id", "456"])
    assert err.value.code == 2
