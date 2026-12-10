"""指定查询计划的建索引处置与 CPU 头号语句在上线问法下的处置(common/triage/plan_actions.py,1.6.1-r2)。

机制:
  · 索引扫描的 Index Cond 里等值列排在范围列之后(B-tree 只能用等值前缀加第一个范围列缩小扫描),目录里又没有以该
    等值列打头的索引时,给 (等值列, 范围列) 的建索引处置:线上 CREATE INDEX CONCURRENTLY、需审批、DBA 人工执行;
    计划证据带「突然变慢」时 P0 止血,否则 P1 根治;
  · 同一语句同时是此刻 CPU 集中的那条时,建索引排到 P0,话术是测试库验证后走变更在线建(不是只在测试库建);
  · 问题带上线 / 变更时,CPU 头号语句的「降低调用频率」不排 P0,首选改为核对上线前后该语句的计划与索引。
所有处置都过 action_policy.field_errors。
"""
import json

import pytest

from common.evidence import EvidenceItem, EvidenceLedger
from common.evidence import action_policy
from common.evidence.ledger import from_triage_pack
from common.evidence.schema import ActionItem
from common.evidence.submission import prepare_submission
from common.triage import cpu_rank, pack, plan_actions, running_sql, summary
from common.triage.candidates import action_candidates, candidate_causes
from test_triage_running_sql_units import _row  # noqa: E402

SQL = ("select id, amt from s1.t_flow where day_no >= 100 and day_no < 107 "
       "and cust_no = '42'")
SCAN = ("Index Scan using idx_flow_day_cust on t_flow  (cost=0.56..912345.10 rows=12 width=40)\n"
        "  Index Cond: ((day_no >= 100) AND (day_no < 107) "
        "AND ((cust_no)::text = '42'::text))")
CATALOG = ("CREATE INDEX idx_flow_day_cust ON s1.t_flow USING btree (day_no, cust_no) TABLESPACE pg_default；"
           "CREATE UNIQUE INDEX pk_flow ON s1.t_flow USING btree (id) TABLESPACE pg_default")
SIZES = "s1.t_flow 当前 90000 页，目录估算 9000000 行，目录返回的总大小 703.1 MB"
QUESTION = "查询变慢：" + SQL


def _plan(catalog=CATALOG, scan=SCAN, extra=""):
    return "本次语句 %s。估算执行计划：%s。已核对索引目录：%s。%s%s" % (SQL, scan, catalog, SIZES, extra)


def _item(summary, eid="E1"):
    return EvidenceItem(eid, "sqltune.plan", summary, category="sql", metric="observed_plan", objects=("s1.t_flow",))


def _ledger(*items, query=QUESTION):
    return EvidenceLedger("t", "demo", "openGauss 主库", items=tuple(items), query_text=query)


def _choices(ledger, cid):
    found = [c for c in action_candidates(ledger) if c["cause_candidate_id"] == cid]
    for choice in found:
        assert list(action_policy.field_errors(ActionItem.from_dict(choice["action"]))) == [], choice
    return found


# ---------------------------------------------------------------- 解析

def test_an_equality_after_the_range_column_is_found_with_the_proposed_order():
    found = plan_actions.reorder(_plan(), "s1.t_flow")
    assert (found.index, found.equal, found.range_column, found.proposal, found.covered) == (
        "idx_flow_day_cust", ("cust_no",), "day_no", ("cust_no", "day_no"), False)


def test_an_index_led_by_the_equality_column_counts_as_covered():
    catalog = CATALOG + "；CREATE INDEX idx_flow_cust ON s1.t_flow USING btree (cust_no)"
    assert plan_actions.reorder(_plan(catalog), "s1.t_flow").covered is True


@pytest.mark.parametrize("scan, catalog", [
    # 等值列本来就打头:边界条件已含两列
    ("Index Scan using idx_c on t_flow\n  Index Cond: (((cust_no)::text = '42'::text) AND (day_no >= 100))",
     "CREATE INDEX idx_c ON s1.t_flow USING btree (cust_no, day_no)"),
    # 只有范围条件
    ("Index Scan using idx_flow_day_cust on t_flow\n  Index Cond: (day_no >= 100)", CATALOG),
    # 目录里查不到这个索引的列序:不猜
    (SCAN, "CREATE UNIQUE INDEX pk_flow ON s1.t_flow USING btree (id)"),
])
def test_no_reorder_when_the_bounds_already_narrow_the_scan(scan, catalog):
    assert plan_actions.reorder(_plan(catalog, scan), "s1.t_flow") is None


def test_a_bitmap_index_scan_is_read_the_same_way():
    scan = ("Bitmap Heap Scan on t_flow\n  Recheck Cond: (day_no >= 100)\n"
            "  ->  Bitmap Index Scan on idx_flow_day_cust\n"
            "        Index Cond: ((day_no >= 100) AND ((cust_no)::text = '42'::text))")
    assert plan_actions.reorder(_plan(scan=scan), "s1.t_flow").proposal == ("cust_no", "day_no")


@pytest.mark.parametrize("text, hit", [
    ("近 7 天在 10:00 突然变慢", True), ("近 7 天没有突然变慢的小时", False), ("判不了突然变慢", False), ("持续变慢", False),
])
def test_sudden_slowdown_ignores_negations(text, hit):
    assert plan_actions.sudden(text) is hit


# ---------------------------------------------------------------- 建索引处置

def test_the_plan_gets_a_title_and_a_p1_online_index_action():
    ledger = _ledger(_item(_plan()))
    (cause,) = candidate_causes(ledger.items, query_text=QUESTION)
    assert cause["title"] == plan_actions.TITLE
    (choice,) = _choices(ledger, "E1")
    act = ActionItem.from_dict(choice["action"])
    assert choice["candidate_id"] == "A-E1-IDX"
    assert (act.kind, act.priority, act.role, act.approval, act.executor, act.target) == (
        "建索引", "P1", "根治", "需要且待审批", "DBA", "s1.t_flow")
    assert act.text.startswith("为 s1.t_flow 建立 (cust_no, day_no) 索引：先在测试库")
    assert "CREATE INDEX CONCURRENTLY 在线建索引（需人工执行）" in act.text
    for part in ("耗时长", "磁盘读写、CPU 和空间", "INVALID 索引，要先删掉再重建"):
        assert part in act.risk_reason
    assert not any(ch.isdigit() for ch in act.risk_reason)          # 风险里的数字都要出自实测,这里一个都不写


def test_a_sudden_slowdown_makes_it_p0():
    (choice,) = _choices(_ledger(_item(_plan(extra="。近 7 天在 10:00 突然变慢"))), "E1")
    act = ActionItem.from_dict(choice["action"])
    assert (act.priority, act.role) == ("P0", "止血")
    assert "先在测试库验证，再由 DBA 走变更、用在线方式" in act.text


def test_an_existing_index_on_the_equality_column_only_gets_a_review():
    catalog = CATALOG + "；CREATE INDEX idx_flow_cust ON s1.t_flow USING btree (cust_no, day_no)"
    (choice,) = _choices(_ledger(_item(_plan(catalog))), "E1")
    assert ActionItem.from_dict(choice["action"]).kind == "复查观察"


def test_the_index_action_passes_the_gate(tmp_path):
    ledger = _ledger(_item(_plan()))
    out = summary.ledger_submission(ledger, str(tmp_path / "l.json"), "h", action_candidates(ledger))
    sample = json.loads(out.rstrip("\n").split("\n")[-2])
    assert sample["actions"] == [{"root_cause_id": "RC1", "candidate_id": "A-E1-IDX"}]
    checked = prepare_submission(ledger, sample)
    assert checked.result.ok, checked.result.violations


# ---------------------------------------------------------------- 同一语句此刻吃 CPU

def _cpu_item(statement=SQL, eid="E2"):
    text = ("此刻 3 次会话采样里，在 CPU 上运行（没有等待事件）的前台会话共 12 个次，其中 9 个次（75.0%）在执行语句 501"
            "（app-q / q_user），CPU 耗时集中在这条语句；语句 " + statement[:120])
    return EvidenceItem(eid, cpu_rank.SESSION_SOURCE, text, category="sql", metric=cpu_rank.SESSION_METRIC, value=75.0,
                        contribution_pct=75.0, objects=("501", "app-q", "q_user", "s1.t_flow"))


def test_the_same_statement_on_cpu_moves_the_index_to_p0():
    ledger = _ledger(_item(_plan()), _cpu_item(), query="CPU 很高，这条查询也慢：" + SQL)
    assert {c["candidate_id"] for c in candidate_causes(ledger.items, query_text=ledger.query_text)} == {"E1", "E2"}
    (choice,) = _choices(ledger, "E1")
    act = ActionItem.from_dict(choice["action"])
    assert (act.priority, act.role, act.kind) == ("P0", "止血", "建索引")
    assert act.text == ("为 s1.t_flow 建立 (cust_no, day_no) 索引：先在测试库验证，再由 DBA 走变更、"
                        "用在线方式（CREATE INDEX CONCURRENTLY）建索引（需人工执行）。")
    assert "只在测试库" not in act.text and act.risk_reason == plan_actions.INDEX_RISK


def test_another_statement_on_cpu_leaves_the_index_at_p1():
    other = _cpu_item("select count(*) from s1.t_flow where amt > 0")
    ledger = _ledger(_item(_plan()), other, query="CPU 很高，这条查询也慢：" + SQL)
    (choice,) = _choices(ledger, "E1")
    assert ActionItem.from_dict(choice["action"]).priority == "P1"


@pytest.mark.parametrize("brief, same", [
    (SQL[:60] + "…", True),                                                      # 采样正文被截断
    (SQL.replace("'42'", "$1").replace("100", "$2"), True),             # 常量与参数互换
    ("select id from s1.t_flow where cust_no = '42'", False),
])
def test_same_statement_compares_the_shape_without_constants(brief, same):
    assert plan_actions.same_statement(_item(_plan()), _cpu_item(brief)) is same


# ---------------------------------------------------------------- 上线 / 变更问法下的 CPU 头号语句

CHANGE_Q = "昨晚上线了一个版本，今天 CPU 一直很高，帮忙看看"
HOT_ID = "9001"
HOT_SQL = "SELECT v FROM s4.t_k WHERE k = $1 ORDER BY ts DESC LIMIT 5"


class CpuRunner:
    """会话采样里 8 个前台会话都在 CPU 上跑同一条语句;其余脚本无数据。"""

    def run(self, name, values=None):
        if name == "emergency.snapshot_capture":
            return [_row(600 + n, secs=0, status="none", event="none", sql_id=HOT_ID, query=HOT_SQL, app="app-k",
                         user="k_user") for n in range(8)]
        return []


@pytest.fixture
def _no_wait(monkeypatch):
    monkeypatch.setattr(running_sql, "SAMPLE_INTERVAL_S", 0.0)


def test_a_change_question_checks_plans_and_indexes_before_throttling(tmp_path, _no_wait):
    result = pack.collect_triage(CpuRunner(), query_text=CHANGE_Q, kb_dir=tmp_path / "missing", detail_dir=tmp_path)
    item = next(ev for ev in result.evidence if ev.source == cpu_rank.SESSION_SOURCE)
    choices = [c for c in action_candidates(result) if c["cause_candidate_id"] == item.id]
    assert [c["candidate_id"] for c in choices] == ["A-%s-CHECK" % item.id, "A-%s-APP" % item.id]
    check, throttle = (ActionItem.from_dict(c["action"]) for c in choices)
    assert check.priority == "P2" and check.kind == "复查观察"
    assert check.text.startswith("核对上线（变更）前后语句 %s 的计划与索引" % HOT_ID)
    assert "同表（s4.t_k）其他语句上线前的历史计划" in check.text and "现在的索引清单" in check.text
    assert throttle.priority == "P1" and "降低语句 %s 的调用频率" % HOT_ID in throttle.text
    for action in (check, throttle):
        assert list(action_policy.field_errors(action)) == [], action.text
    out = summary.render_triage_stdout(result, "/tmp/ledger.json", session_handle="h")
    sample = json.loads(out.rstrip("\n").split("\n")[-2])
    assert {"root_cause_id": "RC1", "candidate_id": "A-%s-CHECK" % item.id} in sample["actions"]
    checked = prepare_submission(from_triage_pack(result, query_text=CHANGE_Q), sample)
    assert checked.result.ok, checked.result.violations


def test_without_a_change_the_throttle_stays_p0(tmp_path, _no_wait):
    query = "CPU 一直很高，帮忙看看"
    result = pack.collect_triage(CpuRunner(), query_text=query, kb_dir=tmp_path / "missing", detail_dir=tmp_path)
    item = next(ev for ev in result.evidence if ev.source == cpu_rank.SESSION_SOURCE)
    first = next(c for c in action_candidates(result) if c["cause_candidate_id"] == item.id)
    assert first["candidate_id"] == "A-%s-APP" % item.id and first["action"]["priority"] == "P0"
