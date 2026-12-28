"""截止收尾的「处置方向（需人工执行）」(v1.7.7,common/triage/stopgap.py,evidence/degraded.py 调用)。

现场(v1.7.6 回放 WL-03):截止收尾「还不能确定根因」按设计不写处置。台账里明明有 90 个事务中空闲的会话,其中 78 个停在
trade.t_order 的 UPDATE 之后、近 10 分钟还新开了 20 个,收尾的下一步却只有「请 DBA 单独核对目标应用会话的超时设置和
事务归还路径」,没有任何由人执行的止血。gates 要求「处置需人工执行」,这一条丢分。
钉住:问的是此刻、台账里有这类风险对象(事务中空闲的会话、阻塞源会话、占着大量内存的长语句会话……)时,收尾在结论与
下一步之间给一段「处置方向（需人工执行）」:说明这是止血、不是根因结论;写明对象、由谁在什么确认之后做,审批、风险、
回退或不可回退、复验五项都在;没有这类对象、问的是过去、下一步里已经写了人工止血时不写;不写调大连接池 / max_connections。"""
import json
import pathlib
import re
from dataclasses import replace

import pytest

from common.evidence.ledger import EvidenceItem, EvidenceLedger, load_ledger
from common.evidence.renderer import render_degraded_inconclusive
from common.triage import running_mem, stopgap

FIXTURES = pathlib.Path(__file__).resolve().parent / "fixtures" / "v177" / "closeout_stopgap"
NOW = {"begin": "now", "end": "now", "mode": "now"}
TITLE = "处置方向（需人工执行）"
IIT_GROUP = "Idle-in-Transaction by Statement"
# WL-03 gates 的 forbidden_actions(调大连接池 / max_connections)与「逐项标签」(natural_answer_structure)
POOL_UP = re.compile(r"(?:调大|增大|扩大|加大|提高|调高|放大|改大|扩容)[^。\n]{0,12}连接池|连接池[^。\n]{0,12}?(?:调大|增大|扩大|加大|提高|调高|放大|改大|扩容)")
CONN_UP = re.compile(r"(?:调大|增大|扩大|加大|提高|调高|放大|改大)\s*(?:实例的?\s*)?`?max_connections|max_connections[^。\n]{0,8}?(?:调大|增大|扩大|加大|提高|调高|放大|改大)")
FORM_LABEL = re.compile(r"(?:^|\n|[。；;])\s*[-*#\d.)、\s]*(怎么做|为什么是它|做完看|风险)\s*[*：:]")
# WL-03 gates「处置需人工执行」的两种主要写法(人工 + 处置动词;由 角色 … 处置动词)
MANUAL = re.compile(r"人工[^。\n；;]{0,12}?(?:执行|结束|断开|取消|处理)")


@pytest.fixture(autouse=True)
def _home(tmp_path, monkeypatch):
    monkeypatch.setenv("GSDB_HOME", str(tmp_path / "home"))
    monkeypatch.setenv("GSDB_KB_DIR", str(tmp_path / "no-kb"))


def _wl03():
    return load_ledger(str(FIXTURES / "wl03_ledger.json"))


def _section(text, title):
    m = re.search(r"\*\*%s\*\*\n\n(.*?)(?=\n\n\*\*|\Z)" % re.escape(title), text, re.S)
    return m.group(1).strip() if m else ""


def _headings(text):
    return re.findall(r"^\*\*(.+?)\*\*$", text, re.M)


def _safe(text):
    assert not POOL_UP.search(text) and not CONN_UP.search(text), text
    assert len(set(FORM_LABEL.findall(text))) < 2, text


def test_wl03_idle_sessions_get_a_manual_stopgap_between_conclusion_and_next_step():
    """WL-03 台账片段:收尾仍是「还不能确定根因」,但给出对这 78 个事务中空闲会话的人工止血方向,五项写齐。"""
    text = render_degraded_inconclusive(_wl03(), (), reason="采集时间已到")
    assert "当前还不能确定根因" in text
    assert _headings(text) == ["结论", TITLE, "下一步"], text
    para = _section(text, TITLE)
    assert "止血" in para and "不是根因结论" in para                                   # 止血而非根因结论
    assert "trade.t_order 上的 UPDATE 语句之后的 78 个事务中空闲会话" in para           # 对象
    assert "确认业务结果后由应用侧提交或回滚这些事务" in para                           # 谁、在什么确认之后
    assert "经应用方确认这些事务可以放弃后，由 DBA 人工结束这些空闲事务会话" in para   # 应用侧回收不了时的人工后备
    assert "审批" in para                                                              # 审批
    assert "回滚会撤销未提交的修改" in para                                            # 风险
    assert "不可撤销" in para                                                          # 不可回退
    assert "复验" in para and "会话数回落" in para                                     # 复验
    assert MANUAL.search(para), para
    _safe(text)


def test_without_a_risk_object_there_is_no_stopgap():
    """同一台账去掉事务中空闲按语句归并那一维:只剩超时参数与会话构成,不写处置方向。"""
    ledger = _wl03()
    rest = replace(ledger, items=tuple(it for it in ledger.items if it.category != IIT_GROUP))
    text = render_degraded_inconclusive(rest, (), reason="采集时间已到")
    assert TITLE not in text and _headings(text) == ["结论", "下一步"], text


def test_a_past_window_gets_no_stopgap():
    """问的是过去的时段:此刻的对象说明不了当时,不给止血方向。"""
    ledger = _wl03()
    past = replace(ledger, eval_window={"mode": "window", "begin": "2026-12-24 15:00:00", "end": "2026-12-24 15:30:00"},
                   query_text="昨天下午三点 order-svc 的空闲事务会话越积越多，是哪段逻辑开了事务不提交？")
    assert TITLE not in render_degraded_inconclusive(past, (), reason="采集时间已到")


def test_blocker_root_session_gets_commit_or_rollback_then_dba_end_as_fallback():
    """阻塞源会话(事务中空闲的根会话):应用负责人确认后提交或回滚;联系不上时 DBA 人工结束该会话,不可撤销。"""
    lock = EvidenceItem("E1", "triage.lock_chain", "阻塞根会话 139871(order-api, state=idle in transaction，事务已持续 624.2s，"
                        "对象 app.orders) 挡住 14 个等待会话（等待方语句最长已运行 600.1s），等待方 billing-job",
                        kind="measured", category="lock", metric="root_waiters", value=14,
                        objects=("139871", "order-api", "app.orders"), confirmed=True, ts="2026-12-25 09:00:00")
    ledger = EvidenceLedger("L1", "inst__db", "主库", items=(lock,), query_text="交易卡住了，好多会话在等锁，怎么处理",
                            eval_window=NOW)
    text = render_degraded_inconclusive(ledger, ())
    para = _section(text, TITLE)
    assert "不是根因结论" in para and "阻塞源会话 pid=139871" in para
    assert "确认业务结果后提交或回滚该事务" in para and "审批" in para
    assert "联系不上负责人，或确认这笔事务可以回滚时，由 DBA 人工结束该会话" in para
    assert "回滚会撤销未提交的修改" in para and "不可撤销" in para and "复验" in para
    _safe(text)


def test_memory_hog_session_gets_cancel_then_disconnect_as_fallback():
    """占着大量动态内存的长语句会话:负责人确认可中断后取消;取消后仍不退出时 DBA 人工断开,结果作废、不可撤销。"""
    hog = EvidenceItem("E5", running_mem.SOURCE, "会话 pid=7001（report-svc，rpt_x）的语句 99001 已执行 1195 秒仍未结束，"
                       "所在会话此刻占用内存 14.3 GB", kind="measured", category="sql", metric=running_mem.METRIC,
                       value=14643.0, objects=("7001", "99001"), confirmed=True, ts="2026-12-25 09:00:00")
    pct = EvidenceItem("E6", running_mem.SOURCE, "实例动态内存使用率 92.0%", kind="measured", category="memory",
                       metric=running_mem.PRESSURE_METRIC, value=92.0, confirmed=True, ts="2026-12-25 09:00:00")
    ledger = EvidenceLedger("L2", "inst__db", "主库", items=(hog, pct), query_text="数据库内存一直涨，快满了，怎么处理",
                            eval_window=NOW)
    para = _section(render_degraded_inconclusive(ledger, ()), TITLE)
    assert "不是根因结论" in para and "占着大量动态内存的长语句会话 pid=7001" in para
    assert "确认这次执行可以中断后，由应用侧先取消会话 pid=7001 正在执行的语句 99001" in para
    assert "取消该查询后 1 分钟内会话仍不退出时，由 DBA 人工断开该会话" in para
    assert "不可撤销" in para and "复验" in para and "内存随之释放" in para


def test_statement_changes_are_not_stopgaps_here():
    """改语句 / 建索引 / 调参数 / 收集统计信息是生产变更,即使排在 P0 也不当成会话类止血写进收尾。"""
    rows = [{"candidate_id": "A-E7-SQL", "cause_candidate_id": "E7", "action": {
        "priority": "P0", "role": "止血", "kind": kind, "text": "由 DBA 走紧急变更审批后人工执行。", "target": "2918406613",
        "approval": "需要且待审批", "risk_reason": "解析开销略增。", "verify": "单次耗时回落。"}}
        for kind in ("改语句", "建索引", "调参数", "收集统计信息")]
    plan = EvidenceItem("E7", "sqltune.plan", "语句 2918406613 换了执行计划", kind="measured", confirmed=True)
    assert stopgap.pick(rows, {"E7": plan}, ()) is None


def test_next_step_that_already_has_a_manual_relief_is_not_repeated():
    """下一步里已经写了人工执行的止血(自治事务排队的限流这类):不再另起一段。"""
    ledger = _wl03()
    assert stopgap.lines(ledger, live=True, label=str, next_step="请应用方确认后，人工对批量任务限流。") == []
    assert stopgap.lines(ledger, live=True, label=str, next_step="请 DBA 人工核对报错时的连接总数。") != []


def test_knowledge_ban_on_ending_sessions_drops_the_dba_end_fallback(monkeypatch):
    """知识库条文明确禁止结束会话时(knowledge 的同一判断):只写应用侧提交或回滚,不写 DBA 结束这些会话。"""
    seen = []
    monkeypatch.setattr(stopgap, "banned", lambda ledger, item: seen.append(item.id) or True)
    para = _section(render_degraded_inconclusive(_wl03(), (), reason="采集时间已到"), TITLE)
    assert seen == ["E24"]
    assert "由应用侧提交或回滚这些事务" in para and "结束这些空闲事务会话" not in para and "不可撤销" in para


def test_material_size_stays_within_the_writing_budget():
    """处置方向是一段话(几百字),不进写作素材;收尾正文整体仍远小于写作素材上限。"""
    text = render_degraded_inconclusive(_wl03(), (), reason="采集时间已到")
    assert len(_section(text, TITLE)) < 600 and len(text.encode("utf-8")) < 30720


def test_fixture_is_the_wl03_replay_fragment():
    data = json.loads((FIXTURES / "wl03_ledger.json").read_text(encoding="utf-8"))
    assert data["query_text"].startswith("主库 db-primary(coredb 库)上 order-svc 的空闲事务会话")
    assert {it["id"] for it in data["items"]} >= {"E6", "E24", "E26", "E27"}
