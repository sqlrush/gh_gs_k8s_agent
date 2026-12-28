"""能查先查(v1.7.7 P2):缺口点到的数据有可执行的只读入口、剩余时间够时先退回补查,不够时缺口写「可用 … 补查」。

现场复现(v1.7.6 第 12、13 轮):
  · H-WLC-02:检索「核实 acct.t_trade 上各索引（含全局索引）的 indisusable 和 indisvalid 有效性状态」命中
    #110 proctune.indexes、#114、#118(先用技能)和 #8021;执行了 #8021 后交潜在根因,missing 写「缺少删除 2024 年
    老分区的原始 DDL、ux_trade_no 与 ix_trade_date 的全局/局部类型及唯一性定义列……」——#110 与 gaussdb-changes 都能查;
  · H-WL-03-L0__VhzEFy4:执行了 #8001(参数 limit=1000)后写「缺少故障前后的多时刻连接与会话变化记录」,可以 --fresh 重采。
"""
import pathlib
import sys
from dataclasses import replace

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parents[1]))
from common.evidence import probe_first
from common.evidence.ledger import EvidenceItem, EvidenceLedger, load_ledger, save_ledger
from common.evidence.schema import StructuredJudgment

NEED = "核实 acct.t_trade 上各索引（含全局索引）的 indisusable 和 indisvalid 有效性状态"
HITS = [{"id": "8021", "name": "ext.pg_index_063dff", "verdict": "partial", "owner_skill": "",
         "how": "覆盖不全（缺 列 indisready）；其余列能取到：要用这些列就先执行（run --id 8021 --param dbName=<text>）"},
        {"id": "110", "name": "proctune.indexes", "verdict": "use_skill", "owner_skill": "gaussdb-proctune",
         "how": "先用 gaussdb-proctune；技能输出里确实没有所需列时可直接执行（run --id 110）"},
        {"id": "9", "name": "health.invalid_index", "verdict": "not_runnable", "owner_skill": "", "how": "不予执行：权限"}]
WLC02_MISSING = ("缺少删除 2024 年老分区的原始 DDL、ux_trade_no 与 ix_trade_date 的全局/局部类型及唯一性定义列，"
                 "以及按 trade_no 查询 acct.t_trade 的故障前后执行计划（以确认查询是否确实退化为扫描）。")
WRITES = ("propose", "ALTER", "DROP", "UPDATE ", "DELETE", "TRUNCATE", "VACUUM", "ANALYZE")


def _wlc02(tmp_path=None):
    ran = EvidenceItem("E40", "record:gaussdb-whitelist run", "此刻（检查于 2026-12-25 00:36:45），白名单条目 #8021 "
                       "ext.pg_index_063dff：来源 本行白名单条目；参数 dbName=postgres；原始 2 行；结果 2 行",
                       category="白名单条目 #8021 ext.pg_index_063dff", metric="取数概况", value=2, ts="2026-12-25 00:36:45")
    usable = EvidenceItem("E42", "record:gaussdb-whitelist run", "此刻（检查于 2026-12-25 00:36:45），条目 #8021：acct.t_trade "
                          "的索引 ux_trade_no indisusable=f（不可用）", category="白名单条目 #8021 ext.pg_index_063dff",
                          metric="indisusable", value="f", objects=("acct.t_trade", "ux_trade_no"), ts="2026-12-25 00:36:45")
    ledger = EvidenceLedger("20261225-003533-a5f8cd7897dd", "10.0.0.9__postgres", "openGauss 5.0.3", items=(ran, usable),
                            query_text="按 trade_no 查 acct.t_trade 的接口上午分区维护后变慢",
                            wl_found=tuple(probe_first.found_rows(HITS, NEED)))
    return ledger


def _potential(missing=WLC02_MISSING):
    return StructuredJudgment.from_dict({"status": "potential", "root_causes": [{
        "title": "acct.t_trade 全局索引 ux_trade_no 不可用", "primary_object": "acct.t_trade", "evidence_ids": ["E42"],
        "missing": missing}], "actions": []})


def test_found_rows_keep_only_runnable_hits():
    rows = probe_first.found_rows(HITS, NEED)
    assert [r["id"] for r in rows] == ["8021", "110"] and rows[1]["need"] == NEED


def test_hold_gives_copyable_read_only_commands_wlc02(tmp_path, monkeypatch):
    monkeypatch.setenv("GSDB_HOME", str(tmp_path / "state"))
    ledger = _wlc02()
    path = str(save_ledger(ledger))
    text = probe_first.hold(path, ledger, _potential(), seconds_left=80, handle="sn2uzwkrv64p")
    assert text.startswith(probe_first.HOLD_TITLE), text
    assert "record --session sn2uzwkrv64p --ledger %s -- gaussdb-whitelist run --id 110\n" % path in text, \
        "gaussdb-proctune 的输出不能记进台账:执行条目本身"
    assert "-- gaussdb-changes" in text, "缺口点到 DDL,台账里还没有变更读数"
    assert "run --id 8021" not in text, "执行过的条目不再提"
    assert not any(w in text for w in WRITES), "只给只读取数"
    assert load_ledger(path).probe_held is True
    again = load_ledger(path)
    assert probe_first.hold(path, again, _potential(), seconds_left=80, handle="h") == "", "每份台账只拦一次"


def test_no_hold_when_time_is_short_but_gap_names_the_entry(tmp_path):
    ledger = _wlc02()
    assert probe_first.hold(str(tmp_path / "x.json"), ledger, _potential(), seconds_left=35, handle="h") == ""
    j = _potential("ux_trade_no 的唯一性定义无法确认。")
    got = probe_first.annotate(j, ledger, handle="h").root_causes[0].missing
    assert "（可用 #110 补查）" in got and "无法确认" not in got, got


def test_resample_with_fresh_after_a_whitelist_run_wl03():
    ran = EvidenceItem("E15", "record:gaussdb-whitelist run", "此刻（检查于 2026-12-25 16:08:21），白名单条目 #8001 "
                       "adhoc.activity：来源 宽口径条目；参数 limit=1000；原始 503 行", category="白名单条目 #8001 adhoc.activity",
                       metric="取数概况", value=503, ts="2026-12-25 16:08:21")
    ledger = EvidenceLedger("l", "10.0.0.9__coredb", "", items=(ran,), query_text="order-svc 连接越来越多")
    j = StructuredJudgment.from_dict({"status": "inconclusive", "inconclusive": {
        "confirmed_so_far": "order-svc 有大量事务中空闲会话", "missing_evidence": "缺少故障前后的多时刻连接与会话变化记录",
        "next_step": "人工复核"}})
    found = probe_first.probes(ledger, j, runs_left=3, handle="h", ledger_ref="L")
    assert [p.label for p in found] == ["#8001 --fresh"]
    assert found[0].command.endswith("-- gaussdb-whitelist run --id 8001 --param limit=1000 --fresh")
    assert probe_first.probes(ledger, j, runs_left=0, handle="h", ledger_ref="L") == [], "执行额度用完不提白名单条目"


def test_confirmed_or_nothing_found_is_left_alone(tmp_path):
    ledger = _wlc02()
    confirmed = replace(_potential(), status="confirmed")
    assert probe_first.hold(str(tmp_path / "x.json"), ledger, confirmed, seconds_left=99, handle="h") == ""
    plain = replace(ledger, wl_found=())
    j = _potential("应用侧的请求日志")
    assert probe_first.annotate(j, plain, handle="h") is j


def test_ledger_round_trip_keeps_found_and_held():
    ledger = replace(_wlc02(), probe_held=True)
    back = EvidenceLedger.from_dict(ledger.to_dict())
    assert back.wl_found == ledger.wl_found and back.probe_held is True
    assert "wl_found" not in EvidenceLedger("l", "k", "").to_dict(), "为空时不落盘"


def _diagnose(tmp_path, monkeypatch, key):
    import importlib.util
    monkeypatch.setenv("GSDB_HOME", str(tmp_path / "state"))
    monkeypatch.setenv("GSDB_KB_DIR", str(tmp_path / "kb"))
    for name in ("GSDB_RENDER_UNTIL_MS", "GSDB_RENDER_CALL", "GSDB_SESSION"):
        monkeypatch.delenv(name, raising=False)
    script = pathlib.Path(__file__).resolve().parents[1] / "skills/gaussdb-diagnose/scripts/diagnose.py"
    spec = importlib.util.spec_from_file_location("diagnose_probe_first", script)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    monkeypatch.setattr(mod.gconfig, "resolve", lambda *_a, **_k: object())
    monkeypatch.setattr(mod.ep_store, "instance_key_for", lambda _conn: key)
    return mod


def _render(mod, monkeypatch, path, judgment):
    import io
    import json
    monkeypatch.setattr("sys.stdin", io.StringIO(json.dumps(judgment.to_dict(), ensure_ascii=False)))
    return mod.main(["render", "--session", "sn2uzwkrv64p", "--ledger", str(path), "--judgment", "-"])


def test_render_with_session_holds_once_then_annotates_wlc02(tmp_path, monkeypatch, capsys):
    """SKILL.md 的原样写法(带 --session):第一次退回补查(退出码 3,不出素材),原样重交时出素材、缺口写「可用 … 补查」。"""
    import time
    mod = _diagnose(tmp_path, monkeypatch, "10.0.0.9__postgres")
    ledger = replace(_wlc02(), started_at=time.time() - 5)
    path = save_ledger(ledger)
    judgment = _potential("ux_trade_no 的唯一性定义无法确认")
    assert _render(mod, monkeypatch, path, judgment) == 3
    out = capsys.readouterr().out
    assert probe_first.HOLD_TITLE in out and "--session sn2uzwkrv64p" in out and "run --id 110" in out
    assert "证据门校验通过" not in out
    code = _render(mod, monkeypatch, path, judgment)
    captured = capsys.readouterr()
    assert code in (0, 3) and probe_first.HOLD_TITLE not in captured.out, "同一台账只拦一次"
    if code == 3:          # 同行复核清单:按 SKILL.md 带 --peer-reviewed 重交
        import io
        import json
        monkeypatch.setattr("sys.stdin", io.StringIO(json.dumps(judgment.to_dict(), ensure_ascii=False)))
        code = mod.main(["render", "--session", "sn2uzwkrv64p", "--ledger", str(path), "--judgment", "-",
                         "--peer-reviewed"])
        captured = capsys.readouterr()
    assert code == 0 and "可用 #110 补查" in captured.out, captured.out[-800:]
