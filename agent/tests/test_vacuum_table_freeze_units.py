"""冻结水位下钻到表(vacuum.table_freeze_age,1.6.1)。不连库。

钉住:脚本本身(只读、业务库、到分区、贵的函数只对截断后的行调)、解析与排序、分区展示、写进发现证据、
三种降级(取不到 / 白名单没登记 / 没切到业务库)。

模块名冲突的处理同 tests/test_vacuum_entry_units.py:先把同名模块踢出 sys.modules 再插路径。
"""
import pathlib
import re
import sys

import pytest

_ROOT = pathlib.Path(__file__).resolve().parents[1]
_SCRIPTS = _ROOT / "skills" / "gaussdb-vacuum" / "scripts"

for _m in ("rules", "thresholds", "render", "vacuum", "freeze", "table_freeze", "bloat"):
    sys.modules.pop(_m, None)
sys.path.insert(0, str(_SCRIPTS))
sys.path.insert(0, str(_ROOT))

import freeze as F  # noqa: E402
import table_freeze as T  # noqa: E402
import vacuum  # noqa: E402
from common.finding import Finding, Severity  # noqa: E402
from common.grmp import routing, stale  # noqa: E402
from common.grmp.errors import QueryError  # noqa: E402
from common.grmp.registry import Registry  # noqa: E402

GB = 1024 ** 3
SCRIPT = "vacuum.table_freeze_age"


def _t(table="orders", part="", level="0", is_part="0", age="3400000000", max_age="4000000000",
       size=str(20 * GB), vac="", autovac="", relopts="", schema="app", db="appdb"):
    return {"db": db, "schema_name": schema, "table_name": table, "partition_name": part, "part_level": level,
            "is_partitioned": is_part, "freeze_age": age, "max_age": max_age, "table_bytes": size,
            "last_vacuum_age_s": vac, "last_autovacuum_age_s": autovac, "reloptions": relopts}


def _db(datname="appdb", age="3418800000", cap="4000000000"):
    return {"datname": datname, "freeze_age": age, "max_age": cap, "freeze_table_age": "4000000000"}


# ---------------------------------------------------------------- 脚本本身

def _sql():
    return Registry().find(SCRIPT).script_content


def test_script_is_readonly_business_db_with_a_limit():
    rec = Registry().find(SCRIPT)
    assert rec.readonly is True
    assert rec.database_type == routing.APPBUSINESS and routing.is_business(SCRIPT)
    assert "{{limit}}" in rec.script_content


def test_script_goes_down_to_partitions_and_folds_toast_in():
    sql = _sql()
    for must in ("pg_partition", "relfrozenxid64", "p.parttype = 'p'", "s.parttype = 's'", "c.parttype = 's'",
                 "reltoastrelid", "relpersistence <> 'g'", "relkind IN ('r', 'm')"):
        assert must in sql, must
    # 二级分区表的一级分区没有存储:只能取 parttype='s' 的那一层
    assert "AND c.parttype = 'p'" in sql


def test_script_uses_the_same_age_arithmetic_as_the_database_level_one():
    sql = _sql()
    assert "txid_snapshot_xmin(txid_current_snapshot())" in sql
    assert not re.search(r"\btxid_current\s*\(\s*\)", sql), "txid_current() 会分配事务号、备库报错"
    assert "relfrozenxid64::text::numeric" in sql and "autovacuum_freeze_max_age" in sql
    assert "u.frozen >= 3" in sql, "非普通事务号 / 空值不能参与排序(会排成天文数字)"
    assert "NULLS LAST" not in sql.upper() and "LEAST(" not in sql.upper()


def test_expensive_calls_happen_only_after_the_rows_are_cut_to_limit():
    """表很多时别对每张表都调取大小的函数:pg_relation_size / pg_partition_size / 统计视图都在截断之后。"""
    sql = _sql()
    cut = sql.index("LIMIT {{limit}}")
    for expensive in ("pg_relation_size(", "pg_partition_size(", "pg_stat_all_tables", "clock_timestamp()"):
        assert sql.index(expensive) > cut, expensive
    assert "pg_total_relation_size" not in sql


def test_script_is_referenced_by_the_skill_so_it_ships():
    sys.path.insert(0, str(_ROOT / "skills" / "gaussdb-login" / "scripts"))
    from selfcheck import used_names
    assert SCRIPT in used_names(Registry())
    assert vacuum.TABLE_FREEZE_SCRIPT == SCRIPT


# ---------------------------------------------------------------- 解析、排序、分区展示

def test_pct_prefers_the_tables_own_freeze_max_age():
    assert T.pct(_t(age="1000000000", max_age="4000000000")) == pytest.approx(25.0)
    own = _t(age="1000000000", max_age="4000000000", relopts="fillfactor=90,autovacuum_freeze_max_age=1200000000")
    assert T.pct(own) == pytest.approx(1e9 / 1.2e9 * 100)


@pytest.mark.parametrize("row", [_t(age=""), _t(max_age="0"), _t(max_age=""), _t(age="abc")])
def test_an_uncomputable_pct_is_minus_one_not_zero(row):
    assert T.pct(row) == -1.0


def test_ranked_sorts_oldest_first_and_puts_unknown_last():
    rows = [_t("a", age="100"), _t("b", age=""), _t("c", age="3000000000"), _t("d", age="2000000000")]
    assert [r["table_name"] for r in T.ranked(rows)] == ["c", "d", "a", "b"]


def test_partitioned_parent_row_is_dropped_only_when_its_partitions_are_listed():
    parent = _t("orders", is_part="1", age="3400000000")
    part = _t("orders", part="p1", level="1", age="3400000000")
    other_parent = _t("events", is_part="1", age="3300000000")     # 分区都不在清单里:本体行就是拖水位的那个
    got = [T.label(r) for r in T.ranked([parent, other_parent, part])]
    assert got == ["app.orders（分区 p1）", "app.events（整张分区表）"]


def test_labels_for_plain_partitioned_partition_and_subpartition():
    assert T.label(_t()) == "app.orders"
    assert T.label(_t(is_part="1")) == "app.orders（整张分区表）"
    assert T.label(_t(part="p2023", level="1")) == "app.orders（分区 p2023）"
    assert T.label(_t(part="p2023/sp01", level="2")) == "app.orders（二级分区 p2023/sp01）"


def test_notes_call_out_temp_system_and_disabled_autovacuum():
    assert any("autovacuum 清不了" in n for n in T.notes(_t(schema="pg_temp_dn_6001_1")))
    assert T.notes(_t(schema="pg_catalog")) == ["系统表"]
    got = T.notes(_t(relopts="autovacuum_enabled=false,autovacuum_freeze_max_age=1000000000"))
    assert "表上关了 autovacuum" in got and "表级 autovacuum_freeze_max_age=1000000000" in got
    assert T.notes(_t()) == []


# ---------------------------------------------------------------- 展示

def _rows():
    return [_t("orders", part="p2023", level="1", age="3418800000", vac="", autovac=str(40 * 86400)),
            _t("orders", is_part="1", age="3418800000", size=str(80 * GB)),
            _t("audit_log", age="3100000000", size=str(512 * 1024 * 1024), relopts="autovacuum_enabled=false"),
            _t("pg_class", schema="pg_catalog", age="900000000", size=str(8 * 1024 * 1024))]


def test_section_lists_tables_and_partitions_oldest_first_with_the_facts_asked_for():
    sec = T.section(_rows(), freeze_rows=[_db()], pct_of=F.freeze_pct)
    assert "年龄最高的表与分区" in sec and "在库「appdb」上查" in sec
    first = sec.index("app.orders（分区 p2023）")
    assert first < sec.index("app.audit_log") < sec.index("pg_catalog.pg_class")
    assert "3,418,800,000" in sec and "85.5%" in sec
    assert "从未" in sec and "40 天前" in sec and "20.0 GB" in sec and "512 MB" in sec
    assert "（整张分区表）" not in sec, "它的分区已经列出来了,本体行是同一件事"
    assert "表上关了 autovacuum" in sec and "系统表" in sec
    assert "VACUUM FREEZE" in sec and "需人工执行" in sec
    assert T.PART_VACUUM_NOTE in sec


def test_section_says_partition_vacuum_times_are_the_whole_tables_only_when_partitions_are_listed():
    """分区行那两列清理时间取的是整张表的统计 —— 列出分区时必须写明,免得读成分区自己的时间。"""
    note = T.PART_VACUUM_NOTE
    assert "整张表的统计" in note and "最近 vacuum" in note and "最近 autovacuum" in note
    assert "不能读成这个分区自己的清理时间" in note
    with_parts = T.section(_rows(), freeze_rows=[_db()], pct_of=F.freeze_pct)
    assert with_parts.count(note) == 1
    assert with_parts.index(note) < with_parts.index("| 表 / 分区 |"), "说明写在表格前面"
    sub = T.section([_t("orders", part="p2023/s1", level="2")])
    assert note in sub, "二级分区同样是整张表的时间"
    plain = [_t("audit_log"), _t("pg_class", schema="pg_catalog", age="900000000")]
    assert note not in T.section(plain), "没有分区行不出这句"
    parent_only = [_t("events", is_part="1")]
    assert note not in T.section(parent_only), "「整张分区表」那一行本来就是表级时间"
    beyond_cap = [_t("t%02d" % i, age=str(3000000000 - i)) for i in range(T.MAX_ROWS)]
    beyond_cap.append(_t("orders", part="p_old", level="1", age="100"))
    assert note not in T.section(beyond_cap), "分区行没摆进表格(超出行数上限)就不出这句"


def test_section_never_predicts_a_write_stop():
    sec = T.section(_rows(), freeze_rows=[_db()], pct_of=F.freeze_pct)
    for never in ("停写", "拒绝写入", "停机抢救", "单用户模式", "2^31"):
        assert never not in sec


def test_section_caps_the_rows():
    rows = [_t("t%02d" % i, age=str(3000000000 - i)) for i in range(T.MAX_ROWS + 5)]
    sec = T.section(rows)
    assert sec.count("| app.t") == T.MAX_ROWS


def test_section_says_when_the_worst_database_is_not_the_one_drilled_into():
    sec = T.section(_rows(), freeze_rows=[_db("appdb", age="2000000000"), _db("billing", age="3600000000")],
                    pct_of=F.freeze_pct)
    assert "库级水位最高的是库「billing」（90.0%）" in sec and "--database billing" in sec
    same = T.section(_rows(), freeze_rows=[_db("appdb")], pct_of=F.freeze_pct)
    assert "--database" not in same


# ---------------------------------------------------------------- 写进发现证据

def test_enrich_appends_the_culprits_to_that_databases_finding_only():
    findings = F.judge([_db("appdb"), _db("other", age="3500000000")])
    out = T.enrich(findings, _rows(), F.metric_of)
    mine = next(f for f in out if f.metric == F.metric_of("appdb"))
    other = next(f for f in out if f.metric == F.metric_of("other"))
    assert "拖住这个库水位的是" in mine.evidence and "app.orders（分区 p2023）" in mine.evidence
    assert mine.evidence.count(" 年龄 ") == T.MAX_IN_EVIDENCE and "整张分区表" not in mine.evidence
    assert "拖住这个库水位的是" not in other.evidence
    # 不改原来的发现(返回新对象)
    assert all("拖住这个库水位的是" not in f.evidence for f in findings)
    assert mine.severity == Severity.WARN and mine.code == F.CODE


def test_enrich_leaves_other_findings_alone_and_handles_no_rows():
    other = Finding("Dead Tuples", "VACUUM_R1", Severity.WARN, "m", "v", "t", "e")
    assert T.enrich([other], _rows(), F.metric_of) == [other]
    findings = F.judge([_db()])
    assert T.enrich(findings, [], F.metric_of) == findings


# ---------------------------------------------------------------- 接进 vacuum 报告(含降级)

sys.path.insert(0, str(_ROOT / "tests"))
from test_vacuum_entry_units import _Runner, _th  # noqa: E402


def test_report_drills_down_after_the_database_watermark():
    rep = vacuum.collect(_Runner(freeze=[_db()], table_freeze=_rows()), limit=20, th=_th())
    md = vacuum.render_markdown(rep)
    assert md.index("### 事务号冻结水位") < md.index("年龄最高的表与分区") < md.index("## 手工清理评估")
    ev = next(f for f in rep.findings if f.code == F.CODE).evidence
    assert "app.orders（分区 p2023）" in ev


def test_report_still_comes_out_when_the_script_fails():
    rep = vacuum.collect(_Runner(freeze=[_db()], table_freeze=QueryError("permission denied for relation pg_partition")),
                         limit=20, th=_th())
    md = vacuum.render_markdown(rep)
    assert "表级冻结年龄取不到：permission denied" in md and "指不出是哪张表拖着" in md
    assert "### 事务号冻结水位（最高 85.5%）" in md, "库级水位照常"
    assert "拖住这个库水位的是" not in next(f for f in rep.findings if f.code == F.CODE).evidence


class _OldWhitelist:
    """中间件白名单还没导 1.6.1 增量:这条脚本没登记,其余照常。"""

    def registered(self, name):
        return name != SCRIPT


def test_old_whitelist_degrades_and_names_the_missing_script_up_front():
    inner = _Runner(freeze=[_db()], table_freeze=AssertionError("没登记的脚本不该真的去跑"))
    inner.client = _OldWhitelist()
    guard = stale.Guard(inner)
    rep = vacuum.collect(guard, limit=20, th=_th())
    assert [f.script for f in guard.found] == [SCRIPT] and guard.found[0].kind == stale.MISSING
    md = stale.prepend(vacuum.render_markdown(rep), guard.found)
    assert md.index(stale.SECTION_TITLE) < md.index("## 风险表")
    sec = md[md.index("年龄最高的表与分区"):]
    assert "表级冻结年龄取不到" in sec and SCRIPT in sec and "白名单没对齐" in sec


def test_rows_from_the_postgres_db_are_flagged_and_not_written_into_the_finding():
    from test_vacuum_entry_units import _RoutedRunner, _Wire
    declared = {vacuum.DEAD_SCRIPT: ["dbName", "limit"], vacuum.BLOAT_SCRIPT: ["dbName", "limit"], SCRIPT: ["limit"]}
    pg_rows = [_t("snap_summary", schema="snapshot", db="postgres", age="3400000000")]
    rep = vacuum.collect(_RoutedRunner(_Wire(declared, target_db="appdb"), freeze=[_db("postgres")],
                                       table_freeze=pg_rows), limit=20, th=_th())
    assert "dbName" in rep.table_freeze_unrouted and rep.table_db == ""
    md = vacuum.render_markdown(rep)
    sec = md[md.index("年龄最高的表与分区"):md.index("### 表膨胀") if "### 表膨胀" in md else None]
    assert vacuum.POSTGRES_NOTE in sec and "不能代表业务库" in sec
    assert sec.index(vacuum.POSTGRES_NOTE) < sec.index("snapshot.snap_summary")
    assert "拖住这个库水位的是" not in next(f for f in rep.findings if f.code == F.CODE).evidence


@pytest.fixture(autouse=True)
def _isolated_state(monkeypatch, tmp_path):
    monkeypatch.setenv("GSDB_HOME", str(tmp_path))
