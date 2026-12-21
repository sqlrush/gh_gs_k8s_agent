"""证据门:连接上限用满作因果闭环(v1.7.2 rc9,common/evidence/saturation.py、grounding._saturated_link、proof_combo)。

守这几条:
  · 同一对象、同一口径的上限读数(大于 0)与此刻合计用量都在因果闭环里、合计时间吻合、合计 ≥ 上限,才算连上现象;
  · 口径严格对齐:库级上限 ↔ 这个库的合计,账号级上限 ↔ 这个账号的合计,max_connections ↔ 实例客户端连接合计;
    跨口径(库上限配账号合计、实例上限配库合计)、跨对象、合计小于上限、上限不大于 0 都不算;
  · 按应用这类更细维度拆开的行不是合计,按时段汇总的行不是此刻,累计计数列不是此刻的连接数;
  · 只引上限或只引合计一条不算;所问的是过去的时段、此刻的合计不在时段内时不算;
  · 现成组合(proof_combo.ready_proof)按证据门核对过,照抄能过;提示里不写具体场景。
样例是手工构造的,对象名与取值与任何回放场景无关。
"""
from common.evidence import grounding, proof_combo, saturation
from common.evidence.ledger import EvidenceItem, EvidenceLedger
from common.evidence.schema import StructuredJudgment

WL = "record:gaussdb-whitelist run"
AT = "2026-12-16 14:05:00"
NOW = {"begin": "now", "end": "now", "mode": "now"}
PAST = {"mode": "window", "begin": "2026-12-16 09:00:00", "end": "2026-12-16 09:30:00"}
QUERY = "应用连库一直报连接数超限，新连接建不上，帮我看看卡在哪"
CHAIN = "confirm_check.chain_closed_ids"


def _wl(eid, entry, obj, metric, value, ts=AT, scope=None):
    label = scope or "此刻（检查于 %s）" % ts
    return EvidenceItem(eid, WL, "%s，条目 #%s：%s 的 %s = %s（整行：%s=%s，%s）" % (label, entry, obj, metric, value, metric,
                                                                                value, obj),
                        category="白名单条目 #%s 取数" % entry, metric=metric, value=value, objects=(obj,), ts=ts)


def _db_limit(eid="E3", name="ledgerdb", value=40, metric="datconnlimit"):
    return _wl(eid, "7001", "datname=%s，encoding=UTF8，datcollate=C" % name, metric, value)


def _db_total(eid="E4", name="ledgerdb", value=40, metric="conns", **kw):
    return _wl(eid, "7002", "datname=%s" % name, metric, value, **kw)


def _role_limit(eid="E5", name="batch_user", value=8):
    return _wl(eid, "7003", "rolname=%s" % name, "rolconnlimit", value)


def _role_total(eid="E6", name="batch_user", value=8):
    return _wl(eid, "7004", "usename=%s" % name, "conn_cnt", value)


def _ledger(*items, window=NOW):
    return EvidenceLedger("20261216-140500-abcdefabcdef", "inst__db", "openGauss 主备", items=tuple(items),
                          query_text=QUERY, eval_window=dict(window))


def _root(obj, usage, limit, chain=None):
    chain = [usage, limit] if chain is None else chain
    return StructuredJudgment.from_dict({"status": "confirmed", "root_causes": [{
        "primary_object": obj, "title": "连接数到了上限", "evidence_ids": [usage, limit],
        "confirm_check": {"exists_ids": [usage], "time_match_ids": [usage], "magnitude_ids": [usage],
                          "chain_closed_ids": chain}}]}).confirmed_root_causes()[0]


def _fields(root, ledger):
    return [field for field, _ in grounding.proof_errors(root, ledger)]


# ── 能确证的 ──────────────────────────────────────────────────────

def test_a_database_total_at_its_limit_closes_the_chain_and_the_combination_passes():
    ledger = _ledger(_db_limit(), _db_total())
    assert saturation.pairs(ledger.items) == ((ledger.items[1], ledger.items[0]),)
    assert _fields(_root("datname=ledgerdb", "E4", "E3"), ledger) == []
    combo = proof_combo.ready_proof(ledger)
    assert combo.kind == proof_combo.KIND_SATURATION and combo.primary_object == "datname=ledgerdb"
    assert combo.evidence_ids == ("E4", "E3") and combo.check.chain_closed_ids == ("E4", "E3")
    root = _root(combo.primary_object, "E4", "E3")
    assert list(grounding.proof_errors(root, ledger)) == [], "照抄组合能过证据门"


def test_a_total_above_the_limit_also_closes():
    ledger = _ledger(_db_limit(value=40), _db_total(value=43))
    assert _fields(_root("datname=ledgerdb", "E4", "E3"), ledger) == []


def test_an_account_total_at_the_account_limit_closes():
    ledger = _ledger(_role_limit(), _role_total())
    assert _fields(_root("batch_user", "E6", "E5"), ledger) == []
    assert proof_combo.ready_proof(ledger).evidence_ids == ("E6", "E5")


def test_the_instance_limit_pairs_only_with_the_instance_client_total():
    limit = EvidenceItem("E7", "record:gaussdb-config", "此刻（检查于 %s），参数现值：max_connections 的 现值 = 200" % AT,
                         category="参数现值", metric="现值", value="200", objects=("max_connections",), ts=AT)
    total = EvidenceItem("E8", "triage.conn_mix", "此刻客户端连接共 200 个（不含内核后台线程），连接使用率 100.0%"
                         "（200 / max_connections = 200）", category="connection", metric="connections_total", value=200, ts=AT)
    ledger = _ledger(limit, total)
    assert saturation.pairs(ledger.items) == ((total, limit),)
    assert proof_combo.ready_proof(ledger).primary_object == "max_connections"


# ── 不能确证的 ────────────────────────────────────────────────────

def test_a_total_below_the_limit_does_not_close():
    ledger = _ledger(_db_limit(value=40), _db_total(value=39))
    assert saturation.pairs(ledger.items) == () and proof_combo.ready_proof(ledger) is None
    assert CHAIN in _fields(_root("datname=ledgerdb", "E4", "E3"), ledger)


def test_an_unlimited_or_zero_limit_is_not_a_limit():
    for value in (-1, 0):
        ledger = _ledger(_db_limit(value=value), _db_total(value=5))
        assert saturation.limit_readings(ledger.items) == [] and saturation.pairs(ledger.items) == ()


def test_scopes_must_match_exactly():
    same_name = "ledgerdb"
    db_limit_role_total = _ledger(_db_limit(name=same_name), _role_total(name=same_name, value=99))
    role_limit_db_total = _ledger(_role_limit(name=same_name, value=5), _db_total(name=same_name, value=99))
    instance_limit = EvidenceItem("E7", "record:gaussdb-config", "此刻，参数现值：max_connections 的 现值 = 30",
                                  category="参数现值", metric="现值", value="30", objects=("max_connections",), ts=AT)
    instance_limit_db_total = _ledger(instance_limit, _db_total(value=99))
    mix = EvidenceItem("E8", "triage.conn_mix", "此刻客户端连接共 99 个", category="connection",
                       metric="connections_total", value=99, ts=AT)
    db_limit_instance_total = _ledger(_db_limit(value=40), mix)
    for ledger in (db_limit_role_total, role_limit_db_total, instance_limit_db_total, db_limit_instance_total):
        assert saturation.pairs(ledger.items) == (), ledger.items
        assert proof_combo.ready_proof(ledger) is None


def test_another_objects_total_does_not_close():
    ledger = _ledger(_db_limit(name="ledgerdb"), _db_total(name="archivedb", value=90))
    assert saturation.pairs(ledger.items) == ()
    fields = _fields(_root("datname=ledgerdb", "E4", "E3"), ledger)
    assert CHAIN in fields or "primary_object" in fields


def test_rows_split_by_a_finer_dimension_are_not_a_total():
    parts = [_wl("E%d" % n, "7005", "datname=ledgerdb，app_name=svc%d" % n, "conns", 30) for n in (10, 11)]
    ledger = _ledger(_db_limit(value=40), *parts)
    assert saturation.pairs(ledger.items) == (), "各 30 加起来超过上限,但拆开的行不是合计"
    root = _root("datname=ledgerdb", "E10", "E3", chain=["E10", "E11", "E3"])
    assert CHAIN in _fields(root, ledger)


def test_a_period_summary_or_a_cumulative_column_is_not_the_current_total():
    period = _db_total(value=900, scope="时段 2026-12-16 13:00 – 2026-12-16 14:00")
    counter = _db_total(value=9000, metric="xact_commit")
    sessions = _db_total(value=9000, metric="sessions")
    for usage in (period, counter, sessions):
        assert saturation.usage_reading(usage) is None, usage.metric
        assert saturation.pairs(_ledger(_db_limit(), usage).items) == ()


def test_citing_only_one_side_does_not_close():
    ledger = _ledger(_db_limit(), _db_total())
    assert CHAIN in _fields(_root("datname=ledgerdb", "E4", "E3", chain=["E4"]), ledger), "只引合计"
    assert CHAIN in _fields(_root("datname=ledgerdb", "E4", "E3", chain=["E3"]), ledger), "只引上限"


def test_a_current_total_does_not_close_a_past_period():
    ledger = _ledger(_db_limit(), _db_total(), window=PAST)
    fields = _fields(_root("datname=ledgerdb", "E4", "E3"), ledger)
    assert CHAIN in fields and "confirm_check.time_match_ids" in fields
    assert proof_combo.ready_proof(ledger) is None


def test_switching_it_off_disables_this_path(monkeypatch):
    monkeypatch.setattr(grounding, "SATURATION_CLOSES_CHAIN", False)
    ledger = _ledger(_db_limit(), _db_total())
    assert CHAIN in _fields(_root("datname=ledgerdb", "E4", "E3"), ledger)
    assert proof_combo.ready_proof(ledger) is None


# ── 退回提示 ──────────────────────────────────────────────────────

def test_the_hint_gives_the_checked_combination_and_says_no_rejection_log_is_needed():
    ledger = _ledger(_db_limit(), _db_total())
    (hint,) = proof_combo.proof_hint_lines(proof_combo.ready_proof(ledger))
    assert "[E4]" in hint and "[E3]" in hint and 'primary_object 写 "datname=ledgerdb"' in hint
    assert '"chain_closed_ids": ["E4", "E3"]' in hint and 'evidence_ids 含 ["E4", "E3"]' in hint
    assert "不需要再找拒绝连接的日志" in hint and "用量 ≥ 上限" in hint


def test_the_hints_carry_no_scene_words():
    texts = (proof_combo.SATURATION_HINT, proof_combo.RESET_GAP_HINT, proof_combo.LIMIT_GAP_HEAD, proof_combo.LIMIT_GAP_STEP,
             proof_combo.LIMIT_GAP_GENERIC, proof_combo.LIMIT_CLOSES, saturation.LIMIT_MISSING)
    for text in texts:
        assert not any(word in text for word in ("评测", "mock", "题号", "备库", "冲突")), text
        assert not any(ch.isdigit() for ch in text.replace("%s", "")), "不写具体数值、条目号"
