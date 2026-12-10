"""占位符代入的顺序、真实参数的来源与报告写法。

真实值优先:--bind(用户原话)> 语句历史记下的绑定参数(track_stmt_parameter)> 正在执行的会话原文还原的常量
> 列统计 > 列类型 > 文本规则。报告写明「计划基于合成参数,代价量级不代表真实执行」和每个值的取值依据;
全部是真实值时不加这句免责。取值规则本身见 test_sqltune_samplevals_units.py。
"""
import pathlib
import sys
import types
from datetime import date

_ROOT = pathlib.Path(__file__).resolve().parents[1]
sys.path.insert(0, str(_ROOT / "skills" / "gaussdb-sqltune" / "scripts"))

import placeholder  # noqa: E402
import samplevals  # noqa: E402

TODAY = date(2026, 12, 9)
SQL_ID = "1000000001"
# 语句历史里的文本(常量归一化成 ?)与正在执行的会话里的原文(常量原样,绑定参数仍是 $n)
HISTORY = ("SELECT count(*), nvl(sum(qty), ?) FROM shop.t_order "
           "WHERE shop_id = $1 AND status = ? AND created >= $2 AND note <> ?")
ORIGINAL = ("SELECT count(*), nvl(sum(qty), -1) FROM shop.t_order "
            "WHERE shop_id = $1 AND status = 'PAID' AND created >= $2 AND note <> 'it''s'")
RECORDED = ORIGINAL + "; parameters: $1 = '42', $2 = '2026-12-02 00:00:00'"
TYPES = {"shop_id": "integer", "status": "character varying", "created": "timestamp without time zone",
         "note": "text"}


def _types_for(sql):
    cols = [placeholder.comparison_column(c) for c in placeholder.placeholder_contexts(sql)]
    return [TYPES.get(c) if c else None for c in cols]


def _stub_tune_by_id(monkeypatch, history_text, session):
    import sqltune
    seen = {}
    fetched = types.SimpleNamespace(sql_id=SQL_ID, sql=history_text, schema="shop", source="statement_history",
                                    truncated=False, truncated_reason="", schema_source="statement_history")
    monkeypatch.setattr(sqltune, "sql_fetch", lambda runner, raw_id: fetched)
    monkeypatch.setattr(sqltune, "resolve_schema", lambda runner, sql, schema, source: (schema, source))
    monkeypatch.setattr(sqltune.kf, "active_session_for_sql", lambda runner, sql_id: session)

    def fake_tune(runner, db, **kw):
        seen.update(kw)
        return sqltune.TuneResult(original_sql=kw["original_sql"],
                                  substitution=placeholder.SubstituteResult(sql=kw["original_sql"]),
                                  evidence=types.SimpleNamespace())
    monkeypatch.setattr(sqltune, "_tune", fake_tune)
    monkeypatch.setattr(sqltune, "_runtime_plan_for", lambda runner, sql_id: ("", 0, ""))
    monkeypatch.setattr(sqltune.sqltrend, "collect", lambda runner, sql_id, **_kw: None)
    sqltune.tune_by_id(object(), None, SQL_ID, [], False)
    return seen


# --- 代入顺序 -----------------------------------------------------------------------

def test_bind_beats_stats_and_stats_beat_column_type():
    sql = "SELECT 1 FROM t WHERE a = ? AND b = ?"
    hints = [samplevals.Hint("'x'", "h1"), samplevals.Hint("5", "h2")]
    r = placeholder.substitute(sql, ["7"], ["integer", "integer"], hints=hints)
    assert [(s.value, s.source) for s in r.substitutions] == [("7", "bind"), ("5", "stats")]
    assert r.substitutions[1].how == "h2"


# --- 正在执行的会话原文还原归一化的常量 -----------------------------------------------

def test_literals_are_restored_from_the_running_session_text():
    assert samplevals.restore_literals(HISTORY, ORIGINAL) == ORIGINAL
    assert samplevals.restore_literals(HISTORY, ORIGINAL.replace("shop_id", "user_id")) is None
    assert samplevals.restore_literals(ORIGINAL, ORIGINAL) is None      # 本来就没有被归一化的常量
    assert samplevals.restore_literals(HISTORY, "") is None


def test_negative_constants_match_whether_the_sign_was_normalized_or_not():
    """负数常量归一化成 ? 还是 -?,两种写法都认(待核实:openGauss 归一化时负号的去留)。"""
    assert samplevals.restore_literals(HISTORY.replace("nvl(sum(qty), ?)", "nvl(sum(qty), -?)"),
                                       ORIGINAL) == ORIGINAL


def test_tune_by_id_uses_the_running_session_text_to_restore_literals(monkeypatch):
    seen = _stub_tune_by_id(monkeypatch, HISTORY, types.SimpleNamespace(pid=7, query=ORIGINAL))
    assert seen["original_sql"] == ORIGINAL
    assert "正在执行" in seen["literal_note"]


# --- 语句历史记下的绑定参数(track_stmt_parameter = on) ---------------------------------
# openGauss instr_unique_sql.cpp SetParamsFromParams:query 后面接 ";" + " parameters: $1 = '…', $2 = NULL"

def test_recorded_parameters_are_split_off_the_history_text():
    assert samplevals.recorded_params(RECORDED) == (ORIGINAL, ["'42'", "'2026-12-02 00:00:00'"])
    assert samplevals.recorded_params("SELECT 1 FROM t WHERE a = $1 AND b = $2; parameters: $1 = NULL, $2 = 'O''Brien'") \
        == ("SELECT 1 FROM t WHERE a = $1 AND b = $2", ["NULL", "'O''Brien'"])
    assert samplevals.recorded_params(ORIGINAL) == (ORIGINAL, [])
    assert samplevals.recorded_params("SELECT 1 FROM t WHERE a = $1; parameters: $2 = '1'")[1] == []   # 编号不全


def test_history_hints_follow_dollar_numbers_not_positions():
    hints = samplevals.history_hints("SELECT 1 FROM t WHERE b = $2 AND a = $1 AND c = ?", ["'A'", "'B'"])
    assert [h and (h.value, h.source) for h in hints] == [("'B'", "history"), ("'A'", "history"), None]


def test_report_treats_recorded_parameters_as_real_values():
    import sqltune
    sql, recorded = samplevals.recorded_params(RECORDED)
    sub = placeholder.substitute(sql, [], _types_for(sql), hints=samplevals.history_hints(sql, recorded))
    out = sqltune._substitution_section(sub)
    assert "合成参数" not in out and "synthetic" not in out.lower()
    assert "history" in out and "语句历史" in out
    assert "created >= '2026-12-02 00:00:00'" in sub.sql


def test_tune_by_id_uses_recorded_parameters_before_synthesizing(monkeypatch):
    seen = _stub_tune_by_id(monkeypatch, RECORDED, None)
    assert seen["original_sql"] == ORIGINAL
    assert seen["recorded_params"] == ["'42'", "'2026-12-02 00:00:00'"]


# --- 报告 ---------------------------------------------------------------------------

def test_report_says_plan_is_synthetic_and_how_each_value_was_chosen():
    import sqltune
    hints = samplevals.choose(HISTORY, _types_for(HISTORY), {}, today=TODAY)
    sub = placeholder.substitute(HISTORY, [], _types_for(HISTORY), hints=hints)
    out = sqltune._substitution_section(sub)
    assert "计划基于合成参数" in out and "代价量级不代表真实执行" in out
    assert "取值依据" in out and "当前日期往前 7 天" in out and "兜底" in out


def test_report_with_only_real_binds_makes_no_synthetic_claim():
    import sqltune
    sub = placeholder.substitute("SELECT 1 FROM t WHERE a = ?", ["7"], ["integer"])
    out = sqltune._substitution_section(sub)
    assert "合成参数" not in out and "--bind" in out


def test_column_stats_lookup_never_breaks_tuning():
    import coltypes
    assert coltypes.column_stats(object(), HISTORY) == {}
