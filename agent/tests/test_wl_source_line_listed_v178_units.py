"""出处说明只点素材里真列出了读数的白名单条目(v1.7.8,readings.source_line 与写作素材「读数与出处的口径」一节)。

现场:事务中空闲会话堆积,首诊体检 16:17:42 取到按语句归并的 91 个(79 + 12),随后白名单条目 #8001 在 16:18:32
全量复采得到 81 + 12;判断只引了体检那几条,#8001 的读数一条也没进写作素材,素材却写「本轮执行过的白名单条目只有：
白名单条目 #8001 adhoc.activity。正文写「白名单条目 #编号 取到」只能用这几个编号」,回答于是写成「16:17:42 的采样中,
白名单条目 #8001 取到事务中空闲会话共 91 个」,把体检的读数安到了白名单条目头上(时刻和计数都对不上)。
钉住:
  · 白名单条目执行过、但素材里没有它的读数(判断的 facts 也没点到它的编号)时,不写「只有：#N」,改说所引读数都不出自
    白名单条目、正文不要把读数写成出自白名单条目;
  · 素材里列了它的读数(根因所引,或之后各节列出的),或 facts 点到了它的编号,照旧写「只有：#N」;
  · 几个条目只列出了其中一部分时,「只有」里只写列出的那几个;编号按整号比对(#8001 不认 #80011);
  · 不传素材列表时(旧调用)与之前逐字一致;
  · SKILL.md 原样写法(render 带 --session)出的素材同样如此。"""
import io
import json

from common.evidence import readings
from common.evidence.ledger import EvidenceItem, EvidenceLedger, save_ledger
from common.evidence.renderer import render_writing_brief
from common.evidence.submission import prepare_submission

WL = "record:gaussdb-whitelist run"
ENTRY = "白名单条目 #8001 adhoc.activity"
OTHER = "白名单条目 #8002 adhoc.locks"
HEALTH_AT = "2026-12-27 16:17:42"
WL_AT = "2026-12-27 16:18:32"
STMT = "UPDATE trade.t_order SET status = $1, refund_flag = $2 WHERE o…"
GROUP = "coredb/order-svc/ord_user UPDATE trade.t_order SET status,refund_flag"
QUERY = "事务中空闲的会话越来越多，帮我看看原因"
ONLY = "本轮执行过的白名单条目只有"


def _health(eid="E24", value=79):
    return EvidenceItem(eid, "record:gaussdb-health",
                        "此刻（检查于 %s），事务中空闲（按语句）：%s 的 会话数 = %d" % (HEALTH_AT, STMT, value),
                        category="Idle-in-Transaction by Statement", metric="会话数", value=value, objects=(STMT,),
                        ts=HEALTH_AT)


def _overview(eid, category=ENTRY):
    return EvidenceItem(eid, WL, "此刻（检查于 %s），%s：参数 limit=1000；原始 502 行" % (WL_AT, category),
                        category=category, metric=readings.WL_OVERVIEW, value=502, objects=("实例",), ts=WL_AT)


def _row(eid, value=81, category=ENTRY):
    number = category.split()[1]
    return EvidenceItem(eid, WL, "此刻（检查于 %s），条目 %s：%s sessions = %d" % (WL_AT, number, GROUP, value),
                        category=category, metric="sessions", value=value, objects=(GROUP,), ts=WL_AT)


def _items():
    return [_health(), _overview("E32"), _row("E33")]


def _ledger(items):
    return EvidenceLedger("20261227-161739-ef205a9c6c0a", "10.0.0.9__coredb", "GaussDB 主库", items=tuple(items),
                          query_text=QUERY)


def _judgment(eid="E24", obj=STMT):
    return {"status": "potential", "root_causes": [{
        "primary_object": obj, "title": "事务中空闲的会话大多停在同一类更新语句之后", "evidence_ids": [eid],
        "missing": "还差两次同口径采样确认净增长"}]}


def test_entry_without_listed_readings_is_not_offered_as_the_source():
    items = _items()
    (line,) = readings.source_line(items, True, listed=[items[0]])
    assert ONLY not in line and "#8001" in line, line
    assert line == readings.UNLISTED_SOURCE % ENTRY
    assert "正文不要把任何读数写成出自某个白名单条目" in line


def test_entry_with_a_listed_reading_or_named_in_facts_is_kept():
    items = _items()
    old = readings.source_line(items, True)
    assert old == ["- %s：%s。正文写「白名单条目 #编号 取到」只能用这几个编号，其余读数按出自哪项检查（体检、锁等待、参数核对等）写。"
                   % (ONLY, ENTRY)], "不传素材列表时与之前逐字一致"
    assert readings.source_line(items, True, listed=[items[0], items[2]]) == old
    assert readings.source_line(items, True, listed=[items[0]], facts=["gaussdb-whitelist #8001：复采 81 个"]) == old


def test_only_the_listed_entries_are_named_and_numbers_match_whole():
    items = [_overview("E10", OTHER), _row("E11", 5, OTHER), *_items()]
    (line,) = readings.source_line(items, True, listed=[items[4]])
    assert line.startswith("- %s：%s。" % (ONLY, ENTRY)) and "#8002" not in line, line
    (line,) = readings.source_line(_items(), True, listed=[], facts=["条目 #80011：复采 3 个"])
    assert ONLY not in line, "#80011 不是 #8001"
    assert readings.source_line([], True, listed=[]) == ["- 本轮没有执行过白名单条目：正文不要把任何读数写成出自某个白名单条目。"]
    assert readings.source_line([], False, listed=[]) == []


def test_material_does_not_offer_an_unlisted_entry_as_the_source():
    ledger = _ledger(_items())
    sub = prepare_submission(ledger, _judgment())
    assert sub.result.ok, sub.result.violations
    brief = render_writing_brief(ledger, sub)
    assert ONLY not in brief and readings.UNLISTED_SOURCE % ENTRY in brief, brief
    sub = prepare_submission(ledger, _judgment("E33", GROUP))
    assert sub.result.ok, sub.result.violations
    brief = render_writing_brief(ledger, sub)
    assert "- %s：%s。" % (ONLY, ENTRY) in brief and readings.UNLISTED_SOURCE % ENTRY not in brief, brief


def test_render_with_session_names_no_unlisted_entry(tmp_path, monkeypatch, capsys):
    """SKILL.md 原样写法(带 --session):判断只引体检读数,素材不把 #8001 当出处。"""
    from test_evidence_probe_first_units import _diagnose

    mod = _diagnose(tmp_path, monkeypatch, "10.0.0.9__coredb")
    path = save_ledger(_ledger(_items()))
    monkeypatch.setattr("sys.stdin", io.StringIO(json.dumps(_judgment(), ensure_ascii=False)))
    code = mod.main(["render", "--session", "sn2uzwkrv64p", "--ledger", str(path), "--judgment=-"])
    out = capsys.readouterr().out
    if code == 3:            # 能查先查:原样重交一次就出素材
        monkeypatch.setattr("sys.stdin", io.StringIO(json.dumps(_judgment(), ensure_ascii=False)))
        code = mod.main(["render", "--session", "sn2uzwkrv64p", "--ledger", str(path), "--judgment=-"])
        out = capsys.readouterr().out
    assert code == 0 and readings.SECTION_TITLE in out, out[-1500:]
    assert ONLY not in out and readings.UNLISTED_SOURCE % ENTRY in out, out[-1500:]
