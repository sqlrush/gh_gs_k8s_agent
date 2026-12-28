"""确证根因按潜在根因收口时的对象、标题与引用(1.7.2 rc7,submission.potential_fallback)与降级输出的读数。

  · 所引的全部编号(直接引用与确证条件)都保留为直接引用;
  · 标题用提交里的 title:先去掉其中核对不了的数字,不让写作素材拿台账摘要原文当标题;
  · 对象核对没过时,用所引实测里被 primary_object 包含的那个标识归一后再试一次
    (白名单取数的对象是「列=值」串,判断里常写成「<库名> 库」);
  · 仍收不了口、按「还不能确定根因」降级时,结论里用中文说法带上最后一次提交所引的前几条读数(不带台账编号,
    v1.7.3 起不再逐行照抄摘要)。
"""
from dataclasses import replace

from common.evidence import degraded, renderer
from common.evidence.ledger import EvidenceItem, EvidenceLedger
from common.evidence.submission import potential_fallback, prepare_submission

WL = "record:gaussdb-whitelist run"


def _wl_item(eid, metric, value, obj, entry, extra=""):
    summary = "此刻（检查于 2026-12-17 14:15:04），条目 #%s：%s 的 %s = %s（整行：%s=%s，%s%s）" % (
        entry, obj, metric, value, metric, value, obj, extra)
    return EvidenceItem(id=eid, source=WL, category="条目 #%s" % entry, metric=metric, value=value, summary=summary,
                        objects=(obj,), ts="2026-12-17 14:15:04")


def _ledger(*items):
    return EvidenceLedger(ledger_id="20261217-141453-000000000000", instance_key="i__salesdb", env_summary="测试实例",
                          items=tuple(items), query_text="新起的服务连不上库，报连接数超限")


def _limit_ledger():
    # 合计差几个才到上限(v1.7.2 rc9:同一对象的合计到了上限时已能确证,不再走潜在根因收口,见 test_gate_saturation_units)
    return _ledger(_wl_item("E12", "datconnlimit", 300, "datname=salesdb", 56),
                   _wl_item("E20", "conns", 297, "datname=salesdb", 158))


def _confirmed(primary_object="salesdb 库", title="salesdb 库级连接数已达 datconnlimit 上限 300，新连接被库级配额拒绝",
               evidence_ids=("E12",)):
    return {"status": "confirmed", "actions": [], "root_causes": [{
        "title": title, "primary_object": primary_object, "evidence_ids": list(evidence_ids),
        "db_mechanism": "salesdb 的库级连接上限 datconnlimit=300，此刻库内连接数已达 300，新连接被库级连接上限拒绝。",
        "confirm_check": {"exists_ids": ["E12"], "time_match_ids": ["E12", "E20"], "magnitude_ids": ["E20"],
                          "chain_closed_ids": ["E12", "E20"]}}]}


def _fallback(ledger, raw):
    sub = prepare_submission(ledger, raw)
    return sub, potential_fallback(ledger, sub)


def test_all_cited_ids_are_kept_as_direct_references():
    ledger = _limit_ledger()
    _sub, got = _fallback(ledger, _confirmed(primary_object="salesdb"))
    assert got is not None and got.result.ok, got and got.result.violations
    root = got.judgment.confirmed_root_causes()[0]
    assert got.judgment.status == "potential"
    assert list(root.evidence_ids) == ["E12", "E20"], "确证条件里引的 E20 也留作直接引用"


def test_an_object_written_with_a_qualifier_is_normalized_to_the_measured_name():
    ledger = _limit_ledger()
    _sub, got = _fallback(ledger, _confirmed())
    assert got is not None and got.result.ok, got and got.result.violations
    root = got.judgment.confirmed_root_causes()[0]
    assert root.primary_object == "salesdb", "不落空:归一成所引实测里的库名"
    notes = [c for c in got.corrections if c.field == "root_causes[0].primary_object"]
    assert notes and notes[-1].reason == "按所引实测里的对象标识归一" and notes[-1].original == "salesdb 库"
    assert "300" in root.title and "salesdb" in root.title


def test_an_object_the_gate_rejects_is_normalized_and_retried(monkeypatch):
    """证据门的对象核对报错(不只是投影清空)时同样按实测标识归一,再过一次证据门。"""
    from common.evidence import submission
    from common.evidence.gate import GateViolation

    ledger = _limit_ledger()
    real = submission.prepare_submission

    def strict(led, raw, **kw):        # 只认实测里的原名:模拟对象核对较严的证据门
        sub = real(led, raw, **kw)
        j = sub.judgment
        bad = [i for i, rc in enumerate(getattr(j, "root_causes", ()) or ()) if rc.primary_object == "salesdb 库"]
        if not bad or j.status != "potential":
            return sub
        extra = tuple(GateViolation("root_causes[%d].primary_object" % i, "gate2.causal_support", "对象对不上")
                      for i in bad)
        return replace(sub, result=replace(sub.result, ok=False, violations=(*sub.result.violations, *extra)))
    monkeypatch.setattr(submission, "prepare_submission", strict)
    got = submission.potential_fallback(ledger, real(ledger, _confirmed()))
    assert got is not None and got.result.ok
    assert got.judgment.confirmed_root_causes()[0].primary_object == "salesdb"


def test_several_different_identifiers_are_not_guessed():
    obj = "usename=shop_user，application_name=shop-api"
    ledger = _ledger(_wl_item("E12", "conns", 300, obj, 56), _wl_item("E20", "datconnlimit", 300, obj, 158))
    from common.evidence.schema import RootCause
    from common.evidence.submission import _object_in
    rc = RootCause(title="t", app_view="", db_mechanism="", primary_object="shop-api 的 shop_user 会话",
                   evidence_ids=("E12", "E20"))
    assert _object_in(rc, ledger) == "", "包含两个不同的标识:说不准指哪个,不归一"
    assert _object_in(replace(rc, primary_object="shop-api 的事务会话"), ledger) == "shop-api"


def test_an_object_that_already_settles_is_left_as_written():
    ledger = _limit_ledger()
    _sub, got = _fallback(ledger, _confirmed(primary_object="salesdb"))
    assert got is not None and got.result.ok
    assert not [c for c in got.corrections if c.reason == "按所引实测里的对象标识归一"]


def test_an_object_not_in_the_cited_rows_is_not_invented():
    ledger = _limit_ledger()
    _sub, got = _fallback(ledger, _confirmed(primary_object="reportdb 库",
                                             title="reportdb 库级连接数已达上限 300，新连接被拒绝"))
    assert got is None or got.judgment.confirmed_root_causes()[0].primary_object != "salesdb", \
        "所引实测里没有的对象不拿别的对象顶替"


def _iit_ledger():
    overview = EvidenceItem(
        id="E8", source="record:gaussdb-health", category="Connections", metric="概况",
        value="共 499：active 43、idle 366、IIT 90；连接最多的应用：shop-api 170 条",
        summary="此刻（检查于 2026-12-17 16:16:39），Connections 概况：共 499：active 43、idle 366、IIT 90；"
                "连接最多的应用：shop-api 170 条", objects=("实例",), ts="2026-12-17 16:16:39")
    obj = "usename=shop_user，application_name=shop-api，state=idle in transaction"
    rows = EvidenceItem(
        id="E75", source=WL, category="条目 #8001", metric="cnt", value=91,
        summary="此刻（检查于 2026-12-17 16:17:41），条目 #8001：%s 的 cnt = 91（整行：cnt=91，%s，"
                "sample_query=UPDATE shop.t_cart SET qty = $1）" % (obj, obj), objects=(obj,), ts="2026-12-17 16:17:41")
    return _ledger(overview, rows)


def _iit_confirmed(title):
    return {"status": "confirmed", "actions": [], "root_causes": [{
        "title": title, "primary_object": "shop-api", "evidence_ids": ["E8", "E75"],
        "db_mechanism": "shop-api 的事务开启后没有及时提交或回滚，会话停在 idle in transaction 并占着连接。",
        "confirm_check": {"exists_ids": ["E75"], "time_match_ids": ["E75"], "magnitude_ids": ["E8"],
                          "chain_closed_ids": []}}]}


def test_the_fallback_title_is_the_submitted_one_not_a_ledger_summary():
    ledger = _iit_ledger()
    title = "shop-api 应用事务未及时提交/回滚，会话长期停在 idle in transaction，连接持续累积"
    _sub, got = _fallback(ledger, _iit_confirmed(title))
    assert got is not None and got.result.ok, got and got.result.violations
    shown = got.judgment.confirmed_root_causes()[0].title
    assert shown == title
    brief = renderer.render_writing_brief(ledger, got)
    assert "1. " + title in brief and "1. 此刻（检查于" not in brief


def test_an_uncheckable_number_is_dropped_from_the_fallback_title():
    from common.evidence.submission import _fallback_title
    from common.evidence.schema import RootCause

    ledger = _iit_ledger()
    rc = RootCause(title="shop-api 事务未提交，4321 个会话长期停在 idle in transaction", app_view="", db_mechanism="",
                   primary_object="shop-api",
                   evidence_ids=("E8", "E75"))
    fixed = _fallback_title(rc, ledger)
    assert "4321" not in fixed and "shop-api" in fixed and "idle in transaction" in fixed
    assert "  " not in fixed and "，，" not in fixed


def test_degraded_answer_names_the_cited_readings_in_plain_words():
    """v1.7.3:所引读数写进结论那一段(中文说法、不带台账编号),不再逐行照抄台账摘要。"""
    ledger = _iit_ledger()
    plain = renderer.render_degraded_inconclusive(ledger, ())
    # v1.7.7:台账非空时不再交「目前取到的读数还指不出明确的方向」,改为逐条列出对题的读数(或说明不对题)和可执行的下一步
    assert "指不出明确的方向" not in plain and "请补充故障时段" not in plain, plain
    assert "`gaussdb-" in plain.split("**下一步**", 1)[1], plain
    md = renderer.render_degraded_inconclusive(ledger, (), cited=("E75", "E8", "E99"))
    head, _, rest = md.partition("**下一步**")
    assert head.startswith("**结论**") and rest.strip()
    assert "白名单条目 #8001 取到用户 shop_user、应用 shop-api 的 cnt 为 91" in head
    assert not [line for line in md.splitlines() if line.startswith("- ")], "不再列读数行"
    assert all(s not in md for s in ("E75", "E8", "整行", "UPDATE", "…", "IIT", "Connections")), md


def test_degraded_readings_are_capped_and_long_texts_left_out():
    items = [_wl_item("E%d" % i, "conns", i, "datname=db%d" % i, 100 + i, extra="，" + "x" * 400)
             for i in range(1, 6)]
    long_item = EvidenceItem(id="E9", source="record:gaussdb-health", category="Connections", metric="概况",
                             value=1, summary="概况：" + "很长的读数" * 80, objects=("实例",))
    ledger = _ledger(*items, long_item)
    md = renderer.render_degraded_inconclusive(ledger, (), cited=("E9", "E1", "E2", "E3", "E4"))
    assert md.count(" 取到 ") == degraded.MAX_READINGS
    assert "白名单条目 #101 取到 db1 库的 conns 为 1；白名单条目 #102 取到 db2 库的 conns 为 2" in md
    assert "db3" not in md and "xxxx" not in md and "很长的读数" not in md and "…" not in md
    assert "对 db1 库、db2 库再取一次同样的读数" in md, "下一步点名线索里的对象"


def test_cited_ids_cover_direct_and_condition_references():
    ledger = _limit_ledger()
    sub = prepare_submission(ledger, _confirmed(primary_object="salesdb"))
    assert renderer.cited_ids(sub.judgment) == ("E12", "E20")
    assert renderer.cited_ids(None) == ()


def test_cli_degrade_after_the_last_retry_shows_the_cited_readings(tmp_path, monkeypatch, capsys):
    """修正机会用完、按潜在根因也收不了口时:降级输出带上最后一次提交所引的读数。"""
    import importlib.util
    import io
    import json
    import pathlib
    import time
    from dataclasses import replace

    from common.evidence import save_ledger

    monkeypatch.setenv("GSDB_HOME", str(tmp_path / "state"))
    monkeypatch.setenv("GSDB_KB_DIR", str(tmp_path / "kb"))
    monkeypatch.delenv("GSDB_RENDER_CALL", raising=False)
    script = pathlib.Path(__file__).resolve().parents[1] / "skills/gaussdb-diagnose/scripts/diagnose.py"
    spec = importlib.util.spec_from_file_location("diagnose_degrade_readings", script)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    ledger = replace(_limit_ledger(), started_at=time.time(), retry_count=2)
    path = save_ledger(ledger)
    raw = _confirmed(primary_object="reportdb 库", title="reportdb 库级连接数已达上限，新连接被拒绝")
    monkeypatch.setattr("sys.stdin", io.StringIO(json.dumps(raw)))
    assert mod.main(["render", "--ledger", str(path), "--judgment", "-"]) == 0
    out = capsys.readouterr().out
    assert "当前还不能确定根因" in out
    assert "salesdb 库的 datconnlimit 为 300" in out and "salesdb 库的 conns 为 297" in out and "E12" not in out
