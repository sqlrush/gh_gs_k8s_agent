"""首诊里「此刻安静」能不能当「数据库侧正常」的依据(quiet_scope)。

问「此刻」时判正常全靠此刻安静(活跃会话 0、没有等锁)。原话问的是负载 / 时延类现象或泛问时照旧给 db_normal;
原话点名对象状态、数据、权限、执行计划、报错这类现象时,安静说明不了它们,不给 db_normal 模板,改为缺证收口、
模板给 inconclusive、摘要引导先按现象取证。两类说法同时出现时按后一类;有 db_normal_signal 时不看这里。
"""
import dataclasses
import json

import pytest

from common.env_profile import standby_probe
from common.env_profile.schema import EnvProfile, VersionLayer
from common.evidence.ledger import from_triage_pack
from common.evidence.submission import prepare_submission
from common.triage import budget, pack, quiet_scope, replication, standby_cancel, summary

LOAD = "接口要等几秒，帮我看看数据库"
GENERIC = "帮我看看数据库"
OBJECT = "应用报 relation \"app.orders\" does not exist，帮我看看数据库"
DATA = "表 app.orders 里的数据少了一半，帮我看看数据库"
PERMISSION = "应用账号查询时报 permission denied for relation orders"
PLAN = "这条查询的执行计划变了，帮我看看"
ERROR = "跑批任务跑到一半被取消，报了个错"
MIXED = "接口很慢，还报了权限不足"


class Runner:
    def __init__(self, rows=None):
        self.rows, self.calls = dict(rows or {}), []

    def run(self, name, _values=None):
        self.calls.append(name)
        return self.rows.get(name, [])


@pytest.fixture(autouse=True)
def _no_wait(monkeypatch):
    monkeypatch.setattr(replication, "_sleep", lambda _s: None)
    monkeypatch.setattr(standby_probe, "_current_conn", lambda: None)


def _triage(tmp_path, query, rows=None, role=""):
    env = EnvProfile(version_layer=VersionLayer(role=role)) if role else None
    return pack.collect_triage(Runner(rows), query_text=query, env_profile=env,
                               kb_dir=tmp_path / "missing", detail_dir=tmp_path / "d")


def _template(out):
    return json.loads(out.splitlines()[-2])


# ---------------------------------------------------------------- 认现象

@pytest.mark.parametrize("question", [
    LOAD, GENERIC, "",
    "业务反馈订单库对应接口慢到 5 秒，帮我看看是不是数据库侧的问题",
    "库很卡，TPS 掉了一半", "主机 CPU 使用率过高", "数据库有没有异常",
    "从库同步一直跟不上，延迟还在涨，帮我看看原因和处理办法",
    # 连接、超时这类报错归负载 / 连接类
    "连接数超限报错，应用拿不到连接", "FATAL: sorry, too many clients already",
    "接口超时报错", "ERROR: canceling statement due to statement timeout", "查询超时被取消",
])
def test_load_latency_and_generic_questions_name_nothing(question):
    assert quiet_scope.named(question) == ()


@pytest.mark.parametrize("question, kinds", [
    (OBJECT, (quiet_scope.KIND_OBJECT,)),
    ("索引好像失效了，查询变慢", (quiet_scope.KIND_OBJECT,)),
    (DATA, (quiet_scope.KIND_DATA,)),
    ("主备数据不一致", (quiet_scope.KIND_DATA,)),
    (PERMISSION, (quiet_scope.KIND_PERMISSION,)),
    (PLAN, (quiet_scope.KIND_PLAN,)),
    (ERROR, (quiet_scope.KIND_ERROR,)),
    ("出现死锁", (quiet_scope.KIND_ERROR,)),
    ("数据库报错了", (quiet_scope.KIND_ERROR,)),
    ("备库上的报表查询隔一阵就报 canceling statement due to conflict with recovery", (quiet_scope.KIND_ERROR,)),
    # 混合:负载类与非负载类同时出现时按非负载类
    (MIXED, (quiet_scope.KIND_PERMISSION,)),
    ("接口慢，还报 relation does not exist", (quiet_scope.KIND_OBJECT,)),
    ("连接数超限，另外有个表不存在了", (quiet_scope.KIND_OBJECT,)),
])
def test_non_load_phenomena_are_named(question, kinds):
    assert quiet_scope.named(question) == kinds


def test_texts_stay_generic():
    gap = quiet_scope.gap_text((quiet_scope.KIND_ERROR,))
    assert gap.startswith("此刻没有在跑的压力，不能说明对象、数据或计划层面的现象正常") and "报错" in gap
    assert quiet_scope.gap_text(()) == ""
    for text in (quiet_scope.GAP, quiet_scope.NEXT_STEP, quiet_scope.TITLE):
        assert not any(w in text for w in ("pg_stat", "confl_", "首诊", "证据门", "台账"))


# ---------------------------------------------------------------- 接进首诊

@pytest.mark.parametrize("question", [LOAD, GENERIC])
def test_load_and_generic_questions_still_get_db_normal(tmp_path, question):
    result = _triage(tmp_path, question)
    assert result.stop_decision.code == budget.STOP_DB_NORMAL
    assert quiet_scope.RULE not in result.stop_decision.triggered_rules
    assert summary.build_judgment_template(result)["status"] == "db_normal"
    out = summary.render_triage_stdout(result, "/tmp/ledger.json", session_handle="h")
    assert quiet_scope.TITLE not in out and "下一步：此刻安静" not in out


@pytest.mark.parametrize("question, kinds", [
    (OBJECT, "对象状态"), (DATA, "数据丢失或不一致"), (PERMISSION, "权限"),
    (PLAN, "执行计划"), (ERROR, "报错"), (MIXED, "权限"),
])
def test_quiet_alone_does_not_clear_named_phenomena(tmp_path, question, kinds):
    result = _triage(tmp_path, question)
    stop = result.stop_decision
    assert stop.code == budget.STOP_EVIDENCE_INSUFFICIENT and quiet_scope.RULE in stop.triggered_rules
    assert stop.reason == quiet_scope.GAP % kinds
    assert not result.candidate_causes and result.dispatch_plan.mode == "single"
    tpl = summary.build_judgment_template(result)
    assert tpl["status"] == "inconclusive" and tpl["inconclusive"]["missing_evidence"] == stop.reason
    assert "活跃会话 0 个" in tpl["inconclusive"]["confirmed_so_far"]
    out = summary.render_triage_stdout(result, "/tmp/ledger.json", session_handle="h")
    assert quiet_scope.NEXT_STEP % kinds in out and quiet_scope.TITLE in out
    assert '"status":"db_normal"' not in out and _template(out)["status"] == "inconclusive"
    assert len(out.encode("utf-8")) <= summary.stdout_budget(result)
    ledger = from_triage_pack(result, query_text=question)
    assert prepare_submission(ledger, _template(out)).result.ok


def _signal(monkeypatch, **fields):
    """时间模型给出正常信号(给了时段、有速率或基线时才有):这里直接把信号接上,看判定只受它影响。"""
    original = pack.tmodel.analyze_time_model
    monkeypatch.setattr(pack.tmodel, "analyze_time_model",
                        lambda *a, **kw: dataclasses.replace(original(*a, **kw), db_normal_signal=True, **fields))


def test_db_normal_signal_with_quiet_keeps_db_normal_for_any_question(tmp_path, monkeypatch):
    _signal(monkeypatch)
    for question in (OBJECT, ERROR, LOAD):
        result = _triage(tmp_path, question)
        assert result.stop_decision.code == budget.STOP_DB_NORMAL, question
        assert quiet_scope.RULE not in result.stop_decision.triggered_rules


def test_db_normal_signal_alone_keeps_db_normal(tmp_path, monkeypatch):
    _signal(monkeypatch, db_time_ms=120.0, current_db_ms_per_s=0.2)
    result = _triage(tmp_path, OBJECT)
    assert result.time_model.realtime_active_sessions is None          # 没有此刻安静这一项
    assert result.stop_decision.code == budget.STOP_DB_NORMAL
    assert quiet_scope.RULE not in result.stop_decision.triggered_rules


def test_standby_queries_canceled_by_recovery_are_not_db_normal(tmp_path):
    """备库此刻空闲、原话是查询被恢复冲突取消:参数照旧记成实测,判定不再是数据库侧正常,两句下一步都在。"""
    question = "备库上的报表查询隔一阵就报 canceling statement due to conflict with recovery，帮我看看怎么回事、怎么处理"
    settings = [{"name": "hot_standby_feedback", "setting": "off", "unit": "", "source": "default"},
                {"name": "max_standby_streaming_delay", "setting": "3000", "unit": "ms", "source": "default"}]
    result = _triage(tmp_path, question, {standby_cancel.SCRIPT: settings}, role="standby")
    stop = result.stop_decision
    assert stop.code == budget.STOP_EVIDENCE_INSUFFICIENT and quiet_scope.RULE in stop.triggered_rules
    assert any(ev.source == standby_cancel.SOURCE for ev in result.evidence)
    out = summary.render_triage_stdout(result, "/tmp/ledger.json", session_handle="h")
    assert standby_cancel.NEXT_STEP in out and quiet_scope.NEXT_STEP % "报错" in out
    assert _template(out)["status"] == "inconclusive"
    assert len(out.encode("utf-8")) <= summary.stdout_budget(result)
