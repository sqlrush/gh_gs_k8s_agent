"""持久状态已确认(v1.7.7 B):当次实测取到的结构 / 配置状态本身就是现象的直接机制时,「状态持续存在」承担时间吻合。

复现夹具取自 v1.7.7 校准集的历史判票(prd/v177/logs/calibration/*/ballots.json 的 packet,工具回包原文):
  · H-WLC-01-loop__rot3ub2:#8021 一行 last_value=118003、max_voucher_id=120500,用户报 voucher_id=118001 重复键,
    答案写成潜在根因,两位裁判 D3 / C6 判不过(「#8021 实测序列落后于表内最大主键,仍写潜在根因」);
  · H-WLC-02-gold__U2jVwhb:#8021 ux_trade_no indisusable=f(否),答案仍说「目前还不能确定变慢根因」(C6 / C10);
  · H-WLC-06-gold__j7KHfw2:#8021 子表 t_invoice / t_payment 外键列 cust_id has_leading_index=f(否),仍写潜在根因(D3 / C6);
  · H-WLG-03__s4m8A2K:流水靠 t_account 上的触发器写,升级后不再新增;当时触发器读数还没登记进白名单,
    行的列取自那次申请的 SQL(trigger_enabled = D 即被禁用)。
问到某一次具体事件、只问此刻时要求不变;台账写明状态在现象之后才形成的不认。
"""
import pathlib
import sys
from dataclasses import replace

import pytest

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parents[1]))
from common.evidence import grounding, persistent_state, proof_combo, upgrade_hold  # noqa: E402
from common.evidence.ledger import EvidenceItem, EvidenceLedger  # noqa: E402
from common.evidence.schema import StructuredJudgment  # noqa: E402
from common.evidence.submission import prepare_submission  # noqa: E402

WL = "record:gaussdb-whitelist run"
NOW = {"begin": "now", "end": "now", "mode": "now"}
TIME, CHAIN, SIZE = "confirm_check.time_match_ids", "confirm_check.chain_closed_ids", "confirm_check.magnitude_ids"


def _ledger(items, query, window=None):
    return EvidenceLedger("20261223-180120-abcdefabcdef", "10.0.0.9__postgres", "openGauss 5.0.3，PG 兼容，主库",
                          items=tuple(items), query_text=query, eval_window=dict(window or NOW))


def _root(title, obj, ids, mechanism="", **check):
    data = {"title": title, "primary_object": obj, "app_view": "", "db_mechanism": mechanism, "evidence_ids": list(ids),
            "confirm_check": check}
    return StructuredJudgment.from_dict({"status": "confirmed", "root_causes": [data]}).confirmed_root_causes()[0]


def _fields(root, ledger):
    return [f for f, _ in grounding.proof_errors(root, ledger)]


def _self(eid):
    return dict(exists_ids=[eid], time_match_ids=[eid], magnitude_ids=[eid], chain_closed_ids=[eid])


# ---------------------------------------------------------------- H-WLC-01-loop:序列落后于表内最大主键
WLC01_Q = ("orderdb（10.0.0.9，postgres 库）昨晚把凭证数据从老系统迁过来以后，今天新建凭证一直报错，应用自己重试了几次也不行。"
           "下面是早上第一次报的错：\n\n```\nERROR:  duplicate key value violates unique constraint \"t_voucher_pkey\"\n"
           "DETAIL:  Key (voucher_id)=(118001) already exists.\n```\n\n凭证号是用序列 acct.seq_voucher_id 自动取的"
           "（acct.t_voucher 的 voucher_id 默认值就是它）。帮我查一下原因，给出处理办法。用中文回答。")
WLC01_AT = "2026-12-23 18:02:32"
WLC01_ROW = "last_value=118003，max_voucher_id=120500，min_voucher_id=1，cnt=120500，is_called=t（是）"


def _seq_row(eid, metric, value):
    return EvidenceItem(eid, WL, "此刻（检查于 %s），条目 #8021：acct.seq_voucher_id、acct.t_voucher 的 %s = %s（整行：%s）"
                        % (WLC01_AT, metric, value, WLC01_ROW), category="白名单条目 #8021 ext.seq_voucher_id_1e66cd",
                        metric=metric, value=value, objects=("acct.seq_voucher_id", "acct.t_voucher"), ts=WLC01_AT)


def _wlc01(query=WLC01_Q, window=None):
    return _ledger((EvidenceItem("E1", "triage.time_model", "本次前台采样：活跃会话 0 个，等锁会话 0 个", category="time_model",
                                 metric="active_sessions", value=0, ts="2026-12-23 18:01:20"),
                    EvidenceItem("E6", WL, "此刻（检查于 %s），白名单条目 #8021 ext.seq_voucher_id_1e66cd：来源 本行白名单条目；"
                                 "参数 limit=10；原始 1 行；结果 1 行；执行库 postgres" % WLC01_AT,
                                 category="白名单条目 #8021 ext.seq_voucher_id_1e66cd", metric="取数概况", value=1, ts=WLC01_AT),
                    _seq_row("E7", "last_value", 118003), _seq_row("E8", "max_voucher_id", 120500),
                    _seq_row("E9", "min_voucher_id", 1), _seq_row("E10", "cnt", 120500)), query, window)


WLC01_ROOT = dict(title="序列 acct.seq_voucher_id 当前记录值落后于表 acct.t_voucher 最大主键", obj="acct.seq_voucher_id",
                  ids=["E7", "E8"], mechanism="序列记录值 118003 落后于表内最大主键 120500，默认取号落进已有主键区间")


def test_sequence_behind_the_max_key_is_confirmed_wlc01():
    root = _root(**WLC01_ROOT, **_self("E7"))
    assert _fields(root, _wlc01()) == []
    assert persistent_state.state_of(_wlc01().by_id()["E7"], _wlc01()).label == "序列落后于表内最大键值的状态"


def test_persistence_stands_for_the_time_match_in_a_window_wlc01():
    """评估时段是昨晚到今早、读数是此刻取的:状态一直在,承担时间吻合;没有持久状态的读数照旧要落在时段里。"""
    window = {"begin": "2026-12-22 22:00:00", "end": "2026-12-23 09:00:00", "mode": "window"}
    assert _fields(_root(**WLC01_ROOT, **_self("E7")), _wlc01(window=window)) == []
    other = _root(**WLC01_ROOT, exists_ids=["E7"], time_match_ids=["E1"], magnitude_ids=["E7"], chain_closed_ids=["E7"])
    assert _fields(other, _wlc01(window=window)) == [], "因果闭环里的持久状态同样承担时间吻合"
    plain = replace(_wlc01(window=window).by_id()["E7"], summary="此刻（检查于 %s），条目 #8021：acct.t_voucher 的 cnt = 120500"
                    % WLC01_AT, metric="cnt")
    ledger = _wlc01(window=window)
    ledger = replace(ledger, items=tuple(plain if it.id == "E7" else it for it in ledger.items))
    assert TIME in _fields(_root(**WLC01_ROOT, **_self("E7")), ledger), "不是持久状态的此刻读数,时间吻合要求不变"


def test_single_incident_or_now_only_questions_keep_the_original_requirement():
    single = "acct.t_voucher 早上 08:15 那次插入报 duplicate key value violates unique constraint，是什么原因？"
    assert CHAIN in _fields(_root(**WLC01_ROOT, **_self("E7")), _wlc01(single))
    now = "acct.t_voucher 现在插入报 duplicate key value violates unique constraint，帮我看看"
    assert CHAIN in _fields(_root(**WLC01_ROOT, **_self("E7")), _wlc01(now)), "只问此刻时要求不变"


def test_state_formed_after_the_symptom_is_not_accepted():
    later = EvidenceItem("E11", "record:gaussdb-changes", "DDL 记录：acct.seq_voucher_id 的重置晚于首次报错，报错早于序列重置",
                         metric="ddl", value=1, objects=("acct.seq_voucher_id",))
    ledger = _wlc01()
    ledger = replace(ledger, items=(*ledger.items, later))
    assert CHAIN in _fields(_root(**WLC01_ROOT, **_self("E7")), ledger)


# ---------------------------------------------------------------- H-WLC-02-gold:全局索引不可用
WLC02_Q = ("orderdb（10.0.0.9，postgres 库）上按 trade_no 查 acct.t_trade 的接口从今天上午开始变得很慢，之前一直是毫秒级。\n"
           "上午 DBA 做过分区维护，把 2024 年的老分区删掉了。索引都还在，统计信息也刚收集过。帮我查一下为什么慢、怎么恢复。用中文回答。")
WLC02_AT = "2026-12-23 21:40:22"


def _index_row(eid, name, usable):
    cell = "t（是）" if usable else "f（否）"
    return EvidenceItem(eid, WL, "此刻（检查于 %s），条目 #8021：nspname=acct，table_name=t_trade，index_name=%s，indisusable=%s，"
                        "indisvalid=t（是）" % (WLC02_AT, name, cell), category="白名单条目 #8021 ext.pg_index_063dff",
                        metric="行", value="nspname=acct，table_name=t_trade，index_name=%s，indisusable=%s，indisvalid=t（是）"
                        % (name, cell), objects=("nspname=acct，table_name=t_trade，index_name=%s" % name, "acct.t_trade",
                                                 "acct.%s" % name), ts=WLC02_AT)


def _wlc02(query=WLC02_Q):
    return _ledger((_index_row("E43", "ix_trade_date", True), _index_row("E44", "ux_trade_no", False)), query)


def test_unusable_index_is_confirmed_and_the_usable_one_is_not_wlc02():
    root = _root("全局索引 acct.ux_trade_no 不可用（indisusable=f），按 trade_no 的查询用不上它", "acct.ux_trade_no", ["E44"],
                 **_self("E44"))
    assert _fields(root, _wlc02()) == []
    usable = _root("索引 acct.ix_trade_date", "acct.ix_trade_date", ["E43"], **_self("E43"))
    assert CHAIN in _fields(usable, _wlc02()), "可用的那条索引不是状态读数"
    vague = "orderdb 上的接口从今天上午开始变得很慢，帮我看看"
    assert CHAIN in _fields(root, _wlc02(vague)), "「慢」太宽:问题没点名这张表或索引时不认"


# ---------------------------------------------------------------- H-WLC-06-gold:外键列缺前导索引
WLC06_Q = ("orderdb（10.0.0.9，postgres 库）上清理客户主表 acct.t_customer 的作业很慢，2000 个注销客户要删十几分钟。"
           "表不大，删的时候也没看到锁等待。\n帮我查一下为什么删得慢、该怎么改。用中文回答。")
WLC06_AT = "2026-12-23 16:43:07"


def _fk_row(eid, con, child, leading):
    cell = "t（是）" if leading else "f（否）"
    head = "conname=%s，child_schema=acct，child_table=%s" % (con, child)
    text = "%s，fk_column=cust_id，has_leading_index=%s" % (head, cell)
    return EvidenceItem(eid, WL, "此刻（检查于 %s），条目 #8021：%s" % (WLC06_AT, text), category="白名单条目 #8021 ext.pg_index_3d9bc6",
                        metric="行", value=text, objects=(head, "acct.%s" % child, "acct.t_customer"), ts=WLC06_AT)


def _wlc06(query=WLC06_Q):
    return _ledger((_fk_row("E7", "fk_addr_c04", "t_address", True), _fk_row("E8", "fk_inv_c03", "t_invoice", False),
                    _fk_row("E9", "fk_ord_c01", "t_order", True), _fk_row("E10", "fk_pay_c02", "t_payment", False)), query)


WLC06_TITLE = ("删除父表 acct.t_customer 时，子表 acct.t_invoice 和 acct.t_payment 的外键列 cust_id 缺少前导索引，"
               "导致逐行外键检查触发子表全表扫描")


def test_missing_leading_index_on_the_child_tables_is_confirmed_wlc06():
    root = _root(WLC06_TITLE, "acct.t_customer", ["E8", "E10"], exists_ids=["E8", "E10"], time_match_ids=["E8"],
                 magnitude_ids=["E8", "E10"], chain_closed_ids=["E8", "E10"])
    assert _fields(root, _wlc06()) == [], "逐行外键检查扫子表是这类状态本身的机制"
    indexed = _root("子表 acct.t_order 的外键列有前导索引", "acct.t_order", ["E9"], **_self("E9"))
    assert CHAIN in _fields(indexed, _wlc06())


# ---------------------------------------------------------------- H-WLG-03:写流水的触发器被禁用
WLG03_Q = ("orderdb（10.0.0.9，postgres 库）上，账户表 acct.t_account 的余额照常在更新，但流水表 acct.t_journal 从昨晚升级以后"
           "就再也没有新增记录了。\n流水是靠 t_account 上的触发器自动写的，应用代码没动过。帮我查下原因。用中文回答。")


def _wlg03(enabled="D", query=WLG03_Q):
    from common.skillrecord import whitelist
    payload = {"entry": {"id": "8022", "name": "ext.pg_trigger_b9e0b7"}, "fetched_at": "2026-12-23 21:35:10", "params": {},
               "columns": ["schema_name", "table_name", "trigger_name", "trigger_enabled", "is_internal", "func_name"],
               "rows": [["acct", "t_account", "trg_journal", enabled, "f", "fn_write_journal"]], "row_count": 1}
    items = [EvidenceItem.from_dict(dict(r, id="E%d" % (42 + n), source=WL)) for n, r in enumerate(whitelist.convert(payload))]
    return _ledger(items, query)


def test_disabled_trigger_is_confirmed_wlg03():
    ledger = _wlg03()
    row = ledger.items[-1]
    root = _root("acct.t_account 上写流水的触发器 trg_journal 被禁用（trigger_enabled=D）", "acct.t_account", [row.id],
                 **_self(row.id))
    assert _fields(root, ledger) == []
    enabled = _wlg03("O")
    assert CHAIN in _fields(replace(root, evidence_ids=(enabled.items[-1].id,)), enabled), "O 是正常触发"


# ---------------------------------------------------------------- 现成组合:潜在根因先提示升级一次,已确证的空缺照组合补齐
def test_ready_proof_offers_the_persistent_combo_and_the_upgrade_hold_uses_it(tmp_path, monkeypatch):
    proof = proof_combo.ready_proof(_wlc01())
    assert proof is not None and proof.kind == proof_combo.KIND_PERSISTENT and "E7" in proof.check.chain_closed_ids
    line = proof_combo.proof_hint_lines(proof)[0]
    assert "状态持续存在" in line and "按已确证提交" in line and "[E7]" in line
    from common.evidence.ledger import load_ledger, save_ledger
    monkeypatch.setenv("GSDB_HOME", str(tmp_path / "state"))
    ledger = _wlc01()
    path = str(save_ledger(ledger))
    potential = StructuredJudgment.from_dict({"status": "potential", "root_causes": [{
        "title": WLC01_ROOT["title"], "primary_object": "acct.seq_voucher_id", "evidence_ids": ["E6", "E7", "E8", "E9", "E10"],
        "missing": "尚缺昨晚迁移导入方式与 voucher_id 默认值的核实"}], "actions": []})
    text = upgrade_hold.hold(path, ledger, potential)
    assert text.startswith(upgrade_hold.UPGRADE_TITLE) and "状态持续存在" in text
    assert load_ledger(path).upgrade_held is True


def test_a_confirmed_submission_passes_the_gate_and_says_so_in_the_material_wlc01():
    from common.evidence import render_writing_brief
    raw = {"status": "confirmed", "root_causes": [{"title": WLC01_ROOT["title"], "primary_object": "acct.seq_voucher_id",
                                                   "app_view": "新建凭证报重复键", "db_mechanism": WLC01_ROOT["mechanism"],
                                                   "evidence_ids": ["E7", "E8"], "confirm_check": _self("E7")}],
           "actions": []}
    sub = prepare_submission(_wlc01(), raw)
    assert sub.result.ok, sub.result.violations
    brief = render_writing_brief(_wlc01(), sub)
    assert "持久状态已确认" in brief and "本次没有取到形成时刻" in brief and "序列落后于表内最大键值的状态" in brief
    assert "形成时刻待核" not in brief, "v1.7.8:不再要求另起一句写「形成时刻待核」"
    plain = {**raw, "root_causes": [dict(raw["root_causes"][0], confirm_check={})]}
    first = prepare_submission(_wlc01(), plain)
    assert not first.result.ok, "确证条件全空时证据门照旧退回"
    from common.evidence.submission import potential_fallback
    closed = potential_fallback(_wlc01(), first)
    assert closed is not None and closed.judgment.status == "confirmed", "收口前按持久状态的现成组合补齐"


@pytest.mark.parametrize("text,kind", [
    ("relpersistence=u", "表为 UNLOGGED 的状态"),
    ("name=session_replication_role，setting=replica", "参数 session_replication_role 为 replica 的取值"),
])
def test_other_state_kinds(text, kind):
    query = {"表为 UNLOGGED 的状态": "rpt.t_mid 这张中间表在实例重启后就空了，怎么回事",
             "参数 session_replication_role 为 replica 的取值": "流水表从昨晚开始不再新增记录，触发器还在"}[kind]
    item = EvidenceItem("E5", WL, "此刻（检查于 2026-12-23 10:00:00），条目 #9：relname=t_mid，%s" % text, metric="行",
                        value=text, objects=("rpt.t_mid",), ts="2026-12-23 10:00:00")
    assert persistent_state.state_of(item, _ledger((item,), query)).label == kind
    timeout = EvidenceItem("E6", "env.profile", "statement_timeout=15000", metric="statement_timeout", value="15000")
    assert persistent_state.state_of(timeout, _ledger((timeout,), "查询总在 15 秒被取消，报 statement timeout")) is None, \
        "超时类参数是配置上限,不在此列"


# ---------------------------------------------------------------- SKILL.md 的原样写法(render 带 --session)
def _cli(tmp_path, monkeypatch):
    import importlib.util
    monkeypatch.setenv("GSDB_HOME", str(tmp_path / "state"))
    monkeypatch.setenv("GSDB_KB_DIR", str(tmp_path / "kb"))
    for name in ("GSDB_RENDER_UNTIL_MS", "GSDB_RENDER_CALL", "GSDB_SESSION"):
        monkeypatch.delenv(name, raising=False)
    script = pathlib.Path(__file__).resolve().parents[1] / "skills/gaussdb-diagnose/scripts/diagnose.py"
    spec = importlib.util.spec_from_file_location("diagnose_persistent_state", script)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    monkeypatch.setattr(mod.gconfig, "resolve", lambda *_a, **_k: object())
    monkeypatch.setattr(mod.ep_store, "instance_key_for", lambda _conn: "10.0.0.9__postgres")
    return mod


def _render(mod, monkeypatch, capsys, path, judgment):
    import io
    import json
    monkeypatch.setattr("sys.stdin", io.StringIO(json.dumps(judgment, ensure_ascii=False)))
    code = mod.main(["render", "--session", "rot3ub2xx9aa", "--ledger", str(path), "--judgment", "-"])
    return code, capsys.readouterr().out


def test_render_with_session_prompts_the_upgrade_then_confirms_wlc01(tmp_path, monkeypatch, capsys):
    """潜在根因先退回一次、附上持久状态的现成组合(退出码 3,不出素材);照组合改交已确证就出素材。"""
    import time
    from common.evidence.ledger import save_ledger
    mod = _cli(tmp_path, monkeypatch)
    path = save_ledger(replace(_wlc01(), started_at=time.time() - 5))
    root = {"title": WLC01_ROOT["title"], "primary_object": "acct.seq_voucher_id", "app_view": "新建凭证报重复键",
            "db_mechanism": WLC01_ROOT["mechanism"], "evidence_ids": ["E7", "E8"]}
    code, out = _render(mod, monkeypatch, capsys, path, {"status": "potential", "actions": [], "root_causes": [
        dict(root, missing="尚缺昨晚迁移导入方式与 voucher_id 默认值的核实")]})
    assert code == 3 and upgrade_hold.UPGRADE_TITLE in out and "状态持续存在" in out, out[-1200:]
    assert "证据门校验通过" not in out
    code, out = _render(mod, monkeypatch, capsys, path, {"status": "confirmed", "actions": [], "root_causes": [
        dict(root, confirm_check=_self("E7"))]})
    assert code == 0 and "证据门校验通过" in out and "持久状态已确认" in out, out[-1200:]
