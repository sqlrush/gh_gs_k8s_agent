"""证据门退回提示:还差一条才能确证时点名下一步(v1.7.2 rc9,proof_combo.proof_gap,diagnose.py _return_judgment)。

守这几条:
  · 有分项悬殊的读数、台账里却没有统计重置时刻那条:点名 `record … -- gaussdb-changes`;有那条时不提;
  · 有库级 / 账号级上限读数、没有同一对象的合计:台账里有同一对象按更细维度拆开的那次白名单取数时,写明用哪个条目、
    按哪列过滤分组、对哪列求和(条目号、列名、对象名都取自台账,本地再加工里 sum(列) AS 别名 的列、count(*) 数行数);
    认不出时改用通用说法;都写明拿到合计后「用量 ≥ 上限」本身就是因果闭环,不需要拒绝连接的日志;
  · 同一对象已有合计(哪怕小于上限)、口径不同的拆分行,都不提这一步;
  · 缺口说明(grounding._chain_missing,也进写作素材)只写缺哪类读数,不写命令与条目号;
  · 退回提示里出现这一步,摘录先列缺口用到的记录;有现成组合时给组合,不给缺口。
样例是手工构造的,对象名、条目号与取值与任何回放场景无关。
"""
import importlib.util
import io
import json
import pathlib
import time
from dataclasses import replace

from common.evidence import grounding, proof_combo, readings, saturation, save_ledger
from common.evidence.ledger import EvidenceItem, EvidenceLedger
from common.evidence.schema import StructuredJudgment

_SCRIPT = pathlib.Path(__file__).resolve().parents[1] / "skills/gaussdb-diagnose/scripts/diagnose.py"
WL = "record:gaussdb-whitelist run"
AT = "2026-12-16 14:05:00"
NOW = {"begin": "now", "end": "now", "mode": "now"}
QUERY = "应用连库一直报连接数超限，新连接建不上，帮我看看卡在哪"
CHAIN = "confirm_check.chain_closed_ids"
LOCAL = "SELECT datname, usename, app_name, sum(conn_cnt) AS conns FROM t WHERE datname = 'ledgerdb' GROUP BY 1, 2, 3"


def _item(eid, category, obj, metric, value, summary=None):
    text = summary or "此刻（检查于 %s），%s：%s 的 %s = %s（整行：%s=%s，%s）" % (AT, category, obj, metric, value, metric, value, obj)
    return EvidenceItem(eid, WL, text, category=category, metric=metric, value=value, objects=(obj,), ts=AT)


def _limit(eid="E3", obj="datname=ledgerdb，encoding=UTF8", metric="datconnlimit", value=40):
    return _item(eid, "白名单条目 #6101 库", obj, metric, value)


def _overview(eid="E10", entry="6345", local=LOCAL, truncated=False):
    sql = (local[:40] + "…") if truncated else local      # 截在别名之前
    summary = "此刻（检查于 %s），白名单条目 #%s 连接：来源 宽口径条目；参数 无；原始 52 行；本地再加工 %s；结果 3 行" % (AT, entry, sql)
    return EvidenceItem(eid, WL, summary, category="白名单条目 #%s 连接" % entry, metric=readings.WL_OVERVIEW, value=3,
                        objects=("实例",), ts=AT)


def _parts(entry="6345", metric="conns", first=11, key="datname", target="ledgerdb"):
    rows = (("svc-a", 18), ("svc-b", 12), ("svc-c", 9))
    return [_item("E%d" % (first + n), "白名单条目 #%s 连接" % entry, "%s=%s，usename=u%d，app_name=%s" % (key, target, n, app),
                  metric, value) for n, (app, value) in enumerate(rows)]


def _ledger(*items, retry_count=0):
    ledger = EvidenceLedger("20261216-140500-abcdefabcdef", "inst__db", "openGauss 主备", items=tuple(items),
                            query_text=QUERY, eval_window=dict(NOW))
    return replace(ledger, started_at=time.time(), retry_count=retry_count)


def _lines(*items):
    gap = proof_combo.proof_gap(_ledger(*items))
    return list(gap.lines) if gap else []


# ── 上限读数缺同一对象的合计 ──────────────────────────────────────

def test_the_step_names_the_entry_the_group_column_and_the_summed_column():
    (line,) = _lines(_limit(), _overview(), *_parts())
    assert "[E3]" in line and "用条目 #6345，本地再加工按该对象求合计" in line and "--id 6345" in line
    assert "SELECT datname, sum(conn_cnt) AS conns FROM t WHERE datname = 'ledgerdb' GROUP BY datname" in line
    assert "按 datname 过滤并分组、对 conn_cnt 求和" in line and "参数照 [E10] 那次" in line
    assert "[E11]、[E12]、[E13] 按更细维度拆开" in line
    assert "不需要再找拒绝连接的日志" in line and "chain_closed_ids" in line


def test_the_entry_number_comes_from_the_ledger():
    (line,) = _lines(_limit(), _overview(entry="51"), *_parts(entry="51"))
    assert "用条目 #51" in line and "--id 51" in line and "6345" not in line


def test_a_count_star_alias_counts_rows_and_raw_rows_sum_the_column_itself():
    counted = LOCAL.replace("sum(conn_cnt)", "count(*)")
    (line,) = _lines(_limit(), _overview(local=counted), *_parts())
    assert "count(*) AS conns" in line and "数行数" in line
    (line,) = _lines(_limit(), _overview(local=""), *_parts(metric="conn_cnt"))
    assert "sum(conn_cnt) AS conn_cnt" in line and "对 conn_cnt 求和" in line


def test_an_account_limit_groups_by_the_account_column():
    limit = _limit(obj="rolname=batch_user", metric="rolconnlimit", value=8)
    parts = [_item("E%d" % n, "白名单条目 #6346 账号连接", "usename=batch_user，app_name=svc%d" % n, "conns", 4)
             for n in (20, 21)]
    (line,) = _lines(limit, *parts)
    assert "WHERE usename = 'batch_user' GROUP BY usename" in line and "用条目 #6346" in line


def test_without_usable_rows_the_hint_falls_back_to_the_generic_wording():
    for items in ((_limit(),), (_limit(), _overview(truncated=True), *_parts())):
        (line,) = _lines(*items)
        assert proof_combo.LIMIT_GAP_GENERIC in line and "用条目" not in line and "--local-sql" not in line
        assert "不需要再找拒绝连接的日志" in line


def test_no_step_when_the_same_object_already_has_a_total_or_the_rows_are_another_scope():
    below = _item("E30", "白名单条目 #6347 库连接", "datname=ledgerdb", "conns", 12)
    assert _lines(_limit(), below) == [], "合计在台账里了(小于上限):不提再取"
    other_scope = _parts(key="usename")         # 账号列的值恰好与库名相同:不是这个库的拆分
    lines = _lines(_limit(), _overview(), *other_scope)
    assert lines and "用条目" not in lines[0]
    unlimited = _limit(value=-1)
    assert _lines(unlimited, _overview(), *_parts()) == []


def test_the_writing_side_gap_names_the_missing_reading_without_commands():
    root = StructuredJudgment.from_dict({"status": "confirmed", "root_causes": [{
        "primary_object": "datname=ledgerdb", "title": "库级连接上限", "evidence_ids": ["E3"],
        "confirm_check": {"exists_ids": ["E3"], "time_match_ids": ["E3"], "magnitude_ids": ["E3"],
                          "chain_closed_ids": ["E3"]}}]}).confirmed_root_causes()[0]
    (message,) = [d for f, d in grounding.proof_errors(root, _ledger(_limit(), _overview(), *_parts())) if f == CHAIN]
    assert message == grounding.CHAIN_MISSING + saturation.LIMIT_MISSING
    assert "record" not in message and "#" not in message and "--" not in message


# ── 分项读数缺统计重置时刻 ────────────────────────────────────────

def _separating(eid="E2"):
    row = "datname=ledgerdb，confl_snapshot=412，confl_lock=3，confl_bufferpin=0，confl_deadlock=0"
    return _item(eid, "白名单条目 #6348 分项", "datname=ledgerdb", "confl_snapshot", 412,
                 summary="此刻（检查于 %s），条目 #6348：datname=ledgerdb 的 confl_snapshot = 412（整行：%s）" % (AT, row))


def _reset(eid="E9", ts="2026-12-07 06:53:00"):
    return EvidenceItem(eid, "triage.stats_reset", "统计重置那一刻，变更概况：实例 的 统计重置时刻 = %s" % ts,
                        category="变更概况", metric=readings.RESET_METRIC, value=ts, objects=("实例",), ts=ts)


def test_a_separating_reading_without_the_reset_record_names_the_changes_record():
    (line,) = _lines(_separating())
    assert "[E2]" in line and "`record … -- gaussdb-changes`" in line and "统计重置时刻" in line
    assert _lines(_separating(), _reset()) == [], "有统计重置那条时不提"
    assert _lines(_reset()) == [], "没有分项悬殊的读数时不提"


# ── 退回提示 ──────────────────────────────────────────────────────

def _cli():
    spec = importlib.util.spec_from_file_location("diagnose_proof_gap", _SCRIPT)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def _render(tmp_path, monkeypatch, capsys, ledger, primary="datname=ledgerdb", eid="E3"):
    monkeypatch.setenv("GSDB_HOME", str(tmp_path / "state"))
    monkeypatch.setenv("GSDB_KB_DIR", str(tmp_path / "kb"))
    monkeypatch.delenv("GSDB_RENDER_CALL", raising=False)
    path = save_ledger(ledger)
    raw = {"status": "confirmed", "actions": [], "root_causes": [{
        "title": "库级连接上限", "primary_object": primary, "evidence_ids": [eid],
        "confirm_check": {"exists_ids": [eid], "time_match_ids": [eid], "magnitude_ids": [eid], "chain_closed_ids": [eid]}}]}
    monkeypatch.setattr("sys.stdin", io.StringIO(json.dumps(raw)))
    _cli().main(["render", "--ledger", str(path), "--judgment", "-"])
    return capsys.readouterr().err


def test_the_rejection_carries_the_step_and_lists_its_records_first(tmp_path, monkeypatch, capsys):
    err = _render(tmp_path, monkeypatch, capsys, _ledger(_limit(), _overview(), *_parts()))
    assert "用条目 #6345，本地再加工按该对象求合计" in err and "confirm_check 照这个组合填" not in err
    excerpt = err.split("台账原文：", 1)[1]
    assert excerpt.index("[E3]") < excerpt.index("[E10]") < excerpt.index("[E11]")


def test_with_a_saturated_total_the_rejection_gives_the_combination(tmp_path, monkeypatch, capsys):
    total = _item("E30", "白名单条目 #6347 库连接", "datname=ledgerdb", "conns", 40)
    cli = _cli()
    err = _render(tmp_path, monkeypatch, capsys, _ledger(_limit(), total, retry_count=1))
    assert '"chain_closed_ids": ["E30", "E3"]' in err and "用条目" not in err
    assert cli.LAST_RETRY_PROOF_NOTE in err and cli.POTENTIAL_HINT not in err
