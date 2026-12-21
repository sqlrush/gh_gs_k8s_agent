"""证据门:潜在根因里点名本问题申请要读的对象算待取证对象;交了潜在根因、因对象没依据被退回时不再提示改交潜在根因(v1.7.2 rc8)。

守这几条:
  · 交潜在根因时,说法里点名的对象是本问题白名单申请要读的对象就放行,不报 gate2.unsupported_object。
    要读的对象按 SQL 结构认:数据来源,加上和名称列(列名以 name 结尾,来源在列字典里时还要是它的列)用 = 或 IN
    比较的字符串常量、转成 reg* 类型的常量;{{占位}} 按申请参数的示例值代入;
    只在 LIKE 模式、注释里出现的不算,模式名常量对不上的不算;没有申请、或对象不在申请里时照旧退回;
  · 只放宽对象核对:已确证根因不放宽;申请 SQL 里的数字不算依据;门 1「至少引一条实测」不放宽;
  · 交潜在根因被 gate2.unsupported_object 退回时,说明写「照这条改写或补引实测即可，不用换状态」,
    末尾的对象名照旧(提交时按它判断软硬);diagnose 的退回提示不再出「可改交 status=potential」;
    交潜在根因因别的 gate2 规则(如 causal_support)退回、或交已确证根因被退回时照旧提示。
"""
import importlib.util
import io
import json
import pathlib
import time
import types
from dataclasses import replace

from common.evidence import grounding_claims, save_ledger, submission, wl_proposals
from common.evidence.gate import GateViolation
from common.evidence.ledger import EvidenceItem, EvidenceLedger
from common.evidence.schema import StructuredJudgment
from common.evidence.submission import prepare_submission

_SCRIPT = pathlib.Path(__file__).resolve().parents[1] / "skills/gaussdb-diagnose/scripts/diagnose.py"
AT = "2026-12-18 09:00:00"
SQL = "SELECT relname, n_dead_tup, last_autovacuum FROM pg_stat_user_tables WHERE relname IN ('t_main', 't_side')"
CATALOG_SQL = ("SELECT c.relname, c.reloptions FROM pg_class c JOIN pg_namespace n ON n.oid = c.relnamespace "
               "WHERE n.nspname = 'public' AND c.relname = 't_side'")
SOURCE_SQL = "SELECT count(*) AS cnt FROM public.t_side"
PATTERN_SQL = "SELECT xact_start, state FROM pg_stat_activity WHERE query LIKE '%public.t_side%' -- relname = 't_side'"
OTHER_SCHEMA_SQL = CATALOG_SQL.replace("'public'", "'app'")
TITLE = "public.t_main 的清理被 public.t_side 上的长事务拖住"
UNSUPPORTED = "gate2.unsupported_object"


def _cli():
    spec = importlib.util.spec_from_file_location("diagnose_pending", _SCRIPT)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def _dead():
    return EvidenceItem("E1", "triage.vacuum", "此刻表 public.t_main 死元组 120000 行，上次自动清理在 3 天前",
                        category="vacuum", metric="n_dead_tup", value=120000, objects=("public.t_main",), ts=AT)


def _proposal(sql=SQL, pid="P-20261218-3f9a2c"):
    return wl_proposals.entry_of({"proposal_id": pid, "sql": sql, "answer_block": "", "purpose": "看两张表的清理情况"})


def _ledger(*proposals, retry_count=0):
    ledger = EvidenceLedger("20261218-090000-abcdefabcdef", "inst__db", "openGauss 单机", items=(_dead(),),
                            query_text="public.t_main 越来越大，清理好像不动了", wl_proposals=tuple(proposals))
    return replace(ledger, started_at=time.time(), retry_count=retry_count)


def _judgment(status="potential", title=TITLE, evidence=("E1",), interpretation=""):
    root = {"primary_object": "public.t_main", "title": title, "evidence_ids": list(evidence),
            "missing": "还差 public.t_side 上长事务的开始时刻"}
    if status == "confirmed":
        root["confirm_check"] = {"exists_ids": ["E1"], "time_match_ids": ["E1"], "magnitude_ids": ["E1"],
                                 "chain_closed_ids": ["E1"]}
    return {"status": status, "root_causes": [root], "data_interpretation": interpretation}


def _object_errors(ledger, raw):
    judgment = StructuredJudgment.from_dict(raw)
    return [(field, msg) for field, rule, msg in grounding_claims.claim_errors(judgment, ledger, None)
            if rule == UNSUPPORTED]


# ── 待取证对象 ────────────────────────────────────────────────────

def test_an_object_the_proposal_will_read_is_allowed_in_a_potential_root():
    assert _object_errors(_ledger(), _judgment()) != [], "没有申请时照旧退回"
    assert _object_errors(_ledger(_proposal()), _judgment()) == [], "申请 SQL 按表名读到它"
    assert _object_errors(_ledger(_proposal(CATALOG_SQL)), _judgment()) == [], "模式名、表名都按名称列常量对上"
    assert _object_errors(_ledger(_proposal(SOURCE_SQL)), _judgment()) == [], "申请直接从这张表取数"
    sub = prepare_submission(_ledger(_proposal()), _judgment())
    assert sub.result.ok, sub.result.violations


def test_an_object_outside_the_proposals_is_still_rejected():
    title = "public.t_main 的清理被 public.t_other 上的长事务拖住"
    ((_field, message),) = _object_errors(_ledger(_proposal()), _judgment(title=title))
    assert message.endswith("涉及对象 public.t_other")
    interpretation = "另外 public.t_other 也在膨胀"
    assert any("public.t_other" in msg for _f, msg in _object_errors(_ledger(_proposal()),
                                                                    _judgment(interpretation=interpretation)))
    both = "public.t_main 的清理被 public.t_side 和 public.t_other 上的长事务拖住"
    ((_field, message),) = _object_errors(_ledger(_proposal()), _judgment(title=both))
    assert message.endswith("涉及对象 public.t_other"), "放行一个之后接着查后面的"


def test_a_name_that_only_appears_in_the_sql_text_is_not_a_pending_object():
    for sql, why in ((PATTERN_SQL, "只在 LIKE 模式和注释里出现"), (OTHER_SCHEMA_SQL, "模式名常量对不上")):
        ((_field, message),) = _object_errors(_ledger(_proposal(sql)), _judgment())
        assert message.endswith("涉及对象 public.t_side"), why


REG_SQL = "SELECT c.relname, c.reloptions FROM pg_class c WHERE c.oid = 'public.t_side'::regclass"
PLACEHOLDER_SQL = ("SELECT c.relname, c.reloptions FROM pg_class c JOIN pg_namespace n ON n.oid = c.relnamespace "
                   "WHERE n.nspname = '{{schema_name}}' AND c.relname = '{{table_name}}'")
UNKNOWN_VIEW_SQL = "SELECT last_value FROM pg_sequences WHERE schemaname = 'public' AND sequencename = 't_side'"
NOT_A_NAME_SQL = "SELECT c.relname FROM pg_class c WHERE c.relkind = 't_side' OR c.no_such_name = 't_side'"


def _params(**examples):
    return [{"name": k, "type": "String", "description": "对象名", "example": v} for k, v in examples.items()]


def test_reg_casts_placeholders_and_dictionary_name_columns_are_read():
    assert _object_errors(_ledger(_proposal(REG_SQL)), _judgment()) == [], "转成 regclass 的常量按模式名、表名认"
    filled = dict(_proposal(PLACEHOLDER_SQL), params=_params(schema_name="public", table_name="t_side"))
    assert _object_errors(_ledger(filled), _judgment()) == [], "占位按申请参数的示例值代入后再认"
    assert _object_errors(_ledger(_proposal(UNKNOWN_VIEW_SQL)), _judgment()) == [], "列字典里没有的视图,按列名以 name 结尾认"


def test_constants_that_do_not_name_an_object_are_still_rejected():
    other_schema = REG_SQL.replace("'public.t_side'", "'app.t_side'")
    unfilled = dict(_proposal(PLACEHOLDER_SQL), params=_params(schema_name="", table_name=""))
    for proposal, why in ((_proposal(other_schema), "regclass 常量的模式名对不上"),
                          (unfilled, "占位没有示例值时不认"),
                          (_proposal(NOT_A_NAME_SQL), "不是名称列,或来源在列字典里却没有这一列")):
        ((_field, message),) = _object_errors(_ledger(proposal), _judgment())
        assert message.endswith("涉及对象 public.t_side"), why


def test_only_potential_roots_get_the_pending_objects():
    errors = _object_errors(_ledger(_proposal()), _judgment(status="confirmed"))
    assert errors and not errors[0][1].startswith(grounding_claims.POTENTIAL_OBJECT_NOTE), "已确证根因不放宽、不加那句"


def test_pending_objects_never_count_as_measurements():
    assert grounding_claims.pending_reads(_ledger(_proposal(), _proposal(CATALOG_SQL, pid="P-20261218-77aa01"))) == (
        grounding_claims.PendingRead(sources=("pg_stat_user_tables",), names=("t_main", "t_side")),
        grounding_claims.PendingRead(sources=("pg_class", "pg_namespace"), names=("t_side",), schemas=("public",)))
    assert grounding_claims.pending_reads(_ledger()) == ()
    numbered = _judgment(title="public.t_main 的清理被 public.t_side 上的长事务拖住，已有 3 个")
    judgment = StructuredJudgment.from_dict(numbered)
    sql_number = _proposal(SQL + " LIMIT 3")
    rules = [rule for _f, rule, _m in grounding_claims.claim_errors(judgment, _ledger(sql_number), None)]
    assert "gate2.unsupported_number" in rules, "申请 SQL 里的数字不算依据"
    sub = prepare_submission(_ledger(_proposal()), _judgment(evidence=()))
    assert any(v.rule == "gate1.potential_evidence" for v in sub.result.violations), "至少引一条实测,不放宽"


# ── 退回说明 ──────────────────────────────────────────────────────

def test_a_potential_rejection_says_to_fix_in_place_and_keeps_the_object_at_the_end():
    title = "public.t_main 的清理被 public.t_other 上的长事务拖住"
    ((_field, message),) = _object_errors(_ledger(), _judgment(title=title))
    assert message == grounding_claims.POTENTIAL_OBJECT_NOTE + "所引实测记录没有涉及对象 public.t_other"
    assert "不用换状态" in message and "potential" not in message
    violation = GateViolation("root_causes", UNSUPPORTED, message)
    assert submission._hard(violation, StructuredJudgment.from_dict(_judgment(title=title))), \
        "提交时照旧按末尾的对象名判断:标题里点名的对象没依据要退回"


def _render(tmp_path, monkeypatch, capsys, raw, ledger):
    monkeypatch.setenv("GSDB_HOME", str(tmp_path / "state"))
    monkeypatch.setenv("GSDB_KB_DIR", str(tmp_path / "kb"))
    monkeypatch.delenv("GSDB_RENDER_CALL", raising=False)
    path = save_ledger(ledger)
    monkeypatch.setattr("sys.stdin", io.StringIO(json.dumps(raw)))
    _cli().main(["render", "--ledger", str(path), "--judgment", "-"])
    return capsys.readouterr().err


def test_a_rejected_potential_submission_is_not_told_to_switch_to_potential(tmp_path, monkeypatch, capsys):
    cli = _cli()
    title = "public.t_main 的清理被 public.t_other 上的长事务拖住"
    err = _render(tmp_path, monkeypatch, capsys, _judgment(title=title), _ledger())
    assert "第 1 次退回" in err and UNSUPPORTED in err and cli.POTENTIAL_HINT not in err
    assert grounding_claims.POTENTIAL_OBJECT_NOTE in err


def test_the_hint_stays_for_other_submissions():
    cli = _cli()
    plain = types.SimpleNamespace(is_inspect=False)
    gate2 = [GateViolation("root_causes", UNSUPPORTED, "所引实测记录没有涉及对象 public.t_other")]
    assert cli._potential_hint(plain, gate2, 2, submitted="potential") == []
    assert cli._potential_hint(plain, gate2, 2, submitted="confirmed") == [cli.POTENTIAL_HINT]
    assert cli._potential_hint(plain, gate2, 2) == [cli.POTENTIAL_HINT]
    assert cli._potential_hint(plain, gate2, 1, submitted="potential") == [cli.LAST_RETRY_NOTE], "最后一次那句照旧"



def test_only_an_object_rejection_of_a_potential_drops_the_hint():
    cli = _cli()
    plain = types.SimpleNamespace(is_inspect=False)
    causal = GateViolation("root_cause.confirm_check.chain_closed_ids", "gate2.causal_support", "需要将该对象和实际症状连起来的实测记录")
    obj = GateViolation("root_causes", UNSUPPORTED, "所引实测记录没有涉及对象 public.t_other")
    assert cli.UNSUPPORTED_OBJECT == UNSUPPORTED
    assert cli._potential_hint(plain, [causal], 2, submitted="potential") == [cli.POTENTIAL_HINT], \
        "交了潜在根因、因别的 gate2 规则退回时照旧带这句(与之前一致)"
    assert cli._potential_hint(plain, [obj], 2, submitted="potential") == [], "点名的对象没依据时不再提示改交"
    assert cli._potential_hint(plain, [causal, obj], 2, submitted="potential") == [], "同一次里有对象类违规就不提示"


def test_new_wording_carries_no_test_words():
    assert not any(word in grounding_claims.POTENTIAL_OBJECT_NOTE for word in ("评测", "mock", "题号"))
