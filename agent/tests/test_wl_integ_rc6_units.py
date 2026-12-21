"""1.7.2 第一轮(rc6)按 rc5 归因的通用补改(wl-integrate 名下)。

  · 不予执行的现成条目:检索带 --ledger 时记进台账(wl_blocked);写作素材单列一节并要求如实说明,
    直接成文与截止兜底同样带上;台账里没有时素材、兜底与 1.7.1 逐字一致;
  · 写作要求:处置写成「谁 + 做什么」,取证不能顶替处置;一问多件事每件都正面回答;
  · 提示词:实测已足以下结论就停(rc7 改名);连接超限逐级排除、实例级用首诊后 record 的体检读数;
  · 首诊没解释所报现象时,首诊输出里给一句白名单检索提示(提交块仍在最后、逐字不变;1.7.2 rc7 起是不带整条命令的
    短话,不计入首诊输出的字节上限)。
"""
import json
import pathlib
from dataclasses import replace

import pytest

from common.evidence import load_ledger, save_ledger, wl_proposals
from common.evidence import renderer
from common.evidence.ledger import EvidenceItem, EvidenceLedger
from common.evidence.public_answer import render_public_answer
from common.evidence.renderer import render_degraded_inconclusive, render_writing_views
from common.evidence.schema import StructuredJudgment
from common.evidence.submission import prepare_submission
from test_wl_cli_units import env  # noqa: F401  (pytest 夹具:白名单命令行的连接与中间件替身)

_ROOT = pathlib.Path(__file__).resolve().parents[1]
AGENTS = (_ROOT / "AGENTS.md").read_text(encoding="utf-8")
REASON = "清单不返回这条的正文，内容未知，不执行"
CANDS = [
    {"id": "9101", "name": "示例分项视图", "verdict": "not_runnable", "covered": True, "reason": REASON},
    {"id": "9102", "name": "相近但不覆盖", "verdict": "not_runnable", "covered": False, "reason": "属于禁止的类别"},
    {"id": "9103", "name": "可执行条目", "verdict": "direct", "covered": True, "reason": ""},
    {"id": "9101", "name": "示例分项视图", "verdict": "not_runnable", "covered": True, "reason": "重复的一条"},
    "不是对象",
]


def _ledger(**kw):
    item = EvidenceItem(id="E1", source="triage.replication", summary="回放延迟 14:05 起升高到 35 秒",
                        category="replication", metric="replay_lag_s", value=35, objects=("实例",))
    return EvidenceLedger(ledger_id="20261217-140500-abcdefabcdef", instance_key="inst__db", env_summary="测试实例",
                          items=(item,), **kw)


# ---------------------------------------------------------------- 不予执行的现成条目

def test_only_covered_not_runnable_candidates_are_kept_once():
    assert wl_proposals.blocked_of(CANDS) == [{"id": "9101", "name": "示例分项视图", "reason": REASON}]
    assert wl_proposals.blocked_of([]) == [] and wl_proposals.blocked_of(None) == []


def test_attach_blocked_writes_only_when_something_is_found(tmp_path, monkeypatch):
    monkeypatch.setenv("GSDB_HOME", str(tmp_path))
    path = str(save_ledger(_ledger()))
    before = pathlib.Path(path).read_bytes()
    assert wl_proposals.attach_blocked(path, CANDS[1:3]) == 0
    assert pathlib.Path(path).read_bytes() == before, "没有这类条目时不写台账"
    assert wl_proposals.attach_blocked(path, CANDS) == 1
    assert wl_proposals.attach_blocked(path, CANDS[:1]) == 1, "同一编号再记一次不重复"
    assert load_ledger(path).wl_blocked == ({"id": "9101", "name": "示例分项视图", "reason": REASON},)
    assert load_ledger(path).items == _ledger().items, "不进证据条目"
    with pytest.raises((OSError, ValueError)):
        wl_proposals.attach_blocked(str(tmp_path / "nope.json"), CANDS)


def test_ledger_round_trip_and_no_key_without_blocked():
    plain = _ledger()
    assert "wl_blocked" not in plain.to_dict()
    with_one = replace(plain, wl_blocked=tuple(wl_proposals.blocked_of(CANDS)))
    assert EvidenceLedger.from_dict(json.loads(json.dumps(with_one.to_dict()))).wl_blocked == with_one.wl_blocked
    many = [dict(CANDS[0], id=str(9200 + i)) for i in range(wl_proposals.MAX_BLOCKED + 3)]
    assert len(wl_proposals.merged_blocked((), wl_proposals.blocked_of(many))) == wl_proposals.MAX_BLOCKED


def test_material_fallback_and_direct_answer_state_the_blocked_entry(tmp_path):
    from test_writing_relayed_facts_units import _ledger as triage_ledger
    ledger, _ = triage_ledger(tmp_path)
    plain = prepare_submission(ledger, {"status": "inconclusive"})
    md_plain, sections_plain = render_writing_views(ledger, plain)
    blocked = replace(ledger, wl_blocked=tuple(wl_proposals.blocked_of(CANDS)))
    checked = prepare_submission(blocked, {"status": "inconclusive"})
    assert checked.result.ok, checked.result.violations
    md, (facts, instructions, section) = render_writing_views(blocked, checked)
    assert len(sections_plain) == 2 and facts == sections_plain[0], "没有这类条目时素材与 1.7.1 相同"
    assert section.startswith(wl_proposals.BLOCKED_TITLE) and "#9101（示例分项视图）" in section and REASON in section
    assert instructions == sections_plain[1] + "\n" + wl_proposals.BLOCKED_RULE
    assert wl_proposals.BLOCKED_FALLBACK in render_public_answer(checked)
    assert wl_proposals.BLOCKED_FALLBACK not in render_public_answer(plain)
    with_both = replace(blocked, wl_proposals=())
    assert wl_proposals.BLOCKED_FALLBACK in render_degraded_inconclusive(with_both, reason="采集时间已到")
    assert render_degraded_inconclusive(_ledger(), reason="采集时间已到") == \
        render_degraded_inconclusive(replace(_ledger(), wl_blocked=()), reason="采集时间已到")


def test_fallback_lines_put_blocked_entries_before_the_proposals():
    entry = {"type": wl_proposals.KIND, "proposal_id": "P-20261217-00aa11", "purpose": "取分项", "answer_block": ""}
    lines = wl_proposals.fallback_lines(replace(_ledger(), wl_blocked=tuple(wl_proposals.blocked_of(CANDS)),
                                                wl_proposals=(entry,)))
    text = "\n".join(lines)
    assert text.index(wl_proposals.BLOCKED_FALLBACK) < text.index(wl_proposals.FALLBACK_NOTE)
    assert wl_proposals.fallback_lines(_ledger()) == []


# ---------------------------------------------------------------- 写作要求

def test_disposal_is_actor_plus_action_and_every_ask_is_answered(tmp_path):
    potential = "\n".join(renderer._potential_instructions(StructuredJudgment(status="potential")))
    confirmed = "\n".join(renderer._confirmed_instructions(StructuredJudgment(status="confirmed")))
    for text in (potential, confirmed):
        assert renderer.DISPOSAL_RULE in text and renderer.ALL_ASKED_RULE in text
    assert "「核对 / 确认 / 排查」这类取证不是处置" in renderer.DISPOSAL_RULE and "执行方" in renderer.DISPOSAL_RULE
    from test_writing_relayed_facts_units import _ledger as triage_ledger
    ledger, _ = triage_ledger(tmp_path)
    _, (_facts, instructions) = render_writing_views(ledger, prepare_submission(ledger, {"status": "inconclusive"}))
    assert not ledger.wl_proposals
    assert renderer.ALL_ASKED_RULE in instructions and renderer.DISPOSAL_RULE not in instructions, \
        "还不能确定、又没有申请时不写处置(有申请时见 test_writing_inconclusive_proposal_units.py)"


# ---------------------------------------------------------------- 提示词

def test_root_prompt_stops_once_confirmed_and_walks_connection_limits_level_by_level():
    # rc7:「确证」一词留给证据门的 status=confirmed;读数到顶只是停止取数的理由,不是交确证的理由
    for must in ("**实测已足以下结论就停**", "不再检索、不再申请，直接提交判断（status 仍按证据门的确证四条件交）",
                 "实例级用首诊后 record 的体检（gaussdb-health）概览 / 连接维度里的总连接数和上限判断，不为它申请",
                 "某一级的读数已表明到顶（当前数 = 上限）就不再为下一级取数或申请",
                 "判断的 status 按证据门的确证四条件交",
                 "四条件齐了就交 confirmed，只有某一时刻「当前数 = 上限」、对不上报错时段时四条件不齐，交 potential",
                 "被退回时也改交 potential"):
        assert must in AGENTS, must
    for stale in ("**已确证就停**", "实例级直接用体检", "已由实测确证达到上限", "数据库侧没有拒绝记录时交 potential"):
        assert stale not in AGENTS, stale


# ---------------------------------------------------------------- 首诊里的白名单检索提示

@pytest.fixture(scope="module")
def diagnose():
    from test_wp5_memory_diagnose_cli_units import _load_diagnose_module
    return _load_diagnose_module()


QUERY = "查询报错被取消了，帮我诊断"
FULL = {"GSDB_WL_MODE": "full"}


def test_triage_hint_when_evidence_is_insufficient_and_no_candidate_is_verified(diagnose):
    hint = diagnose.wl_search_hint("STOP_EVIDENCE_INSUFFICIENT", QUERY, "/s/e/L.json", FULL, verified=False)
    assert hint == diagnose.WL_SEARCH_HINT + "\n"
    assert diagnose.wl_search_hint("STOP_EVIDENCE_INSUFFICIENT", QUERY, "/s/e/L.json", FULL) == hint, "缺省按无核实候选"


def test_no_hint_when_a_verified_candidate_exists(diagnose):
    assert diagnose.wl_search_hint("STOP_EVIDENCE_INSUFFICIENT", QUERY, "/s/e/L.json", FULL, verified=True) == ""


def test_no_hint_while_branches_are_pending(diagnose):
    """CONTINUE:首诊已有核实候选、正在派分支,普通诊断题不引去白名单(rc6 33 次里 13 次是这种)。"""
    for verified in (False, True):
        assert diagnose.wl_search_hint("CONTINUE", QUERY, "/s/e/L.json", FULL, verified=verified) == ""
    assert diagnose.wl_search_hint("", QUERY, "/s/e/L.json", FULL) == "", "停止码缺省按 CONTINUE"


def test_no_hint_when_explained(diagnose):
    for stop in ("STOP_EXPLAINED", "STOP_DB_NORMAL", "STOP_HEALTH_NO_DRILLDOWN"):
        assert diagnose.wl_search_hint(stop, QUERY, "/s/e/L.json", FULL) == ""


def test_no_hint_when_search_is_off_inspecting_or_without_a_ledger(diagnose):
    stop = "STOP_EVIDENCE_INSUFFICIENT"
    assert diagnose.wl_search_hint(stop, QUERY, "/s/e/L.json", {"GSDB_WL_MODE": "off"}) == ""
    assert diagnose.wl_search_hint(stop, QUERY, "/s/e/L.json",
                                   {"GSDB_WL_MODE": "full", "INSPECT_HOME": "/x"}) == "", "巡检不放行检索"
    assert diagnose.wl_search_hint(stop, QUERY, "", FULL) == ""


def test_triage_hint_sits_before_the_submission_block(diagnose):
    submission = "判断模板：\npython3 x/diagnose.py render --ledger /s/e/L.json --judgment=- <<'JSON'\n{}\nJSON\n"
    stdout = "首诊摘要\n台账文件：/s/e/L.json\n" + submission
    out = diagnose.with_wl_hint(stdout, submission, "提示一段\n")
    assert out == "首诊摘要\n台账文件：/s/e/L.json\n提示一段\n" + submission and out.endswith(submission)
    assert diagnose.with_wl_hint(stdout, submission, "") == stdout
    assert diagnose.with_wl_hint("摘要", "", "提示\n") == "摘要\n提示\n"


def test_triage_hint_is_one_short_line_outside_the_byte_budget(diagnose):
    """提示是一句不带整条命令的短话(1.7.2 rc7):不计入首诊输出的字节上限,摘要用满上限时照样给。"""
    hint = diagnose.WL_SEARCH_HINT
    assert "\n" not in hint and len(hint.encode("utf-8")) <= diagnose.WL_HINT_MAX_BYTES
    assert "search --ledger" in hint and "--need" in hint and "$GSDB_SKILLS_DIR" not in hint
    assert not hasattr(diagnose, "fitting_hint"), "不再按字节上限取舍"


# ---------------------------------------------------------------- 与 wl-core 检索钩子的接缝(真实 search + 真实台账)

def test_search_with_ledger_records_the_blocked_entry_end_to_end(env):  # noqa: F811
    import test_wl_cli_units as cli
    from common.grmp.client import Operation
    state = env
    path = str(save_ledger(_ledger()))
    blocked_sql = "SELECT datname, xact_commit, pg_terminate_backend(1) AS t FROM pg_stat_database"
    state["runner"] = cli.Runner(cli.Client([Operation("9301", "示例统计并清理", "SQL", blocked_sql)]))
    draft = "SELECT datname, xact_commit FROM pg_stat_database"
    code, out, _t, _e = cli._run(["search", "--need", "各库提交数", "--sql", draft, "--ledger", path, "--format", "json"])
    assert code == 0 and "ledger_error" not in out
    (entry,) = load_ledger(path).wl_blocked
    assert entry["id"] == "9301" and entry["name"] == "示例统计并清理" and entry["reason"]
    assert wl_proposals.blocked_section(load_ledger(path)).startswith(wl_proposals.BLOCKED_TITLE)
    plain = str(save_ledger(replace(_ledger(), ledger_id="20261217-140600-abcdefabcdef")))
    before = pathlib.Path(plain).read_bytes()
    assert cli._run(["search", "--need", "各库提交数", "--sql", draft, "--format", "json"])[0] == 0
    assert pathlib.Path(plain).read_bytes() == before, "不带 --ledger 不碰台账"
