"""现象画像(v1.7.0 巡检,common/inspect/profile.py)与首诊的画像入口(common/triage/switches.py、pack.collect_triage)。

钉住:
  1. L0/L1 全开,主题是全部开关;L2/L3 由告警、线索、原话与第 1 轮「需处理」的健康发现推主题,只开相关几路;
     推不出来时退回全开并写明原因 —— 画像空不能少采;
  2. 主题与 pack 的开关一一对应(switches.from_topics),未登记的主题直接报错;
  3. 没有画像(profile=None)时开关照旧读原话,TriagePack 的 JSON 不多出 topics;
  4. 有画像、没有原话时知识库检索走特征词(画像特征词 + 首诊实测特征词),不落到默认词;
  5. 第 1 轮健康发现先过 finding_triage 四桶:环境事实 / 观察项不推主题,需处理的推主题与复核方向;
  6. 复核方向进 dispatch:有画像时 B_HEALTH_* 照方向出,没有画像时仍是「健康问题 ≥ 2 且没有别的分支」才出。
"""

import pytest

from common.env_profile import standby_probe
from common.inspect import levels
from common.inspect.profile import MAX_KB_TERMS, Profile, build_profile
from common.triage import dispatch, kb_terms, pack, replication
from common.triage import switches as tsw

ALERT_ACTIVE = {"name": "数据库活跃会话数过高", "metric": "active_sessions", "value": "168", "threshold": "100"}
ALERT_HOST_CPU = {"name": "主机 CPU 使用率过高", "metric": "host_cpu_usage", "value": "96", "threshold": "90"}
LOCK_FINDING = {"code": "LOCK_WAIT_LONG", "severity": 2, "metric": "等锁时长", "evidence": "会话 1 等锁 120 秒"}
ENV_FINDING = {"code": "WAL_SLOT_INACTIVE", "severity": 2, "metric": "复制槽", "evidence": "保留位置无效,不保留 WAL"}
VAC_FINDING = {"code": "VACUUM_DEAD_RATIO", "severity": 2, "metric": "死元组占比", "evidence": "表大小 2048 MB"}


class Runner:
    def __init__(self):
        self.calls = []

    def run(self, name, _values=None):
        self.calls.append(name)
        return []


@pytest.fixture(autouse=True)
def _no_wait(monkeypatch):
    monkeypatch.setattr(replication, "_sleep", lambda _s: None)
    monkeypatch.setattr(standby_probe, "_current_conn", lambda: None)


# ---------------------------------------------------------------- 级别与主题

@pytest.mark.parametrize("level", [levels.L0, levels.L1])
def test_sparse_levels_open_every_switch(level):
    p = build_profile(level, "", None, {})
    assert p.all_on and p.topics == tsw.ALL_TOPICS
    assert tsw.from_topics(p.topics) == tsw.Switches(*([True] * 8))
    assert levels.LABELS[level] in p.reason and "全开" in p.reason


def test_l1_keeps_health_focus_and_kb_terms_from_first_findings():
    p = build_profile(levels.L1, "看看昨晚", None, {}, [LOCK_FINDING])
    assert p.all_on and p.health_focus == {dispatch.HEALTH_FOCUS_WAIT}
    assert "锁等待" in p.kb_terms


def test_l2_alert_opens_only_its_topics():
    p = build_profile(levels.L2, "", ALERT_ACTIVE, {})
    assert not p.all_on
    assert p.topics == {tsw.TOPIC_LOCK, tsw.TOPIC_CONN, tsw.TOPIC_IO, tsw.TOPIC_CPU}
    assert "数据库活跃会话数过高" in p.reason
    assert p.kb_terms[:2] == ("活跃会话数", "数据库活跃会话数过高")


def test_l2_host_cpu_alert_maps_to_cpu_and_io():
    p = build_profile(levels.L2, "", ALERT_HOST_CPU, {})
    assert p.topics == {tsw.TOPIC_CPU, tsw.TOPIC_IO}


def test_l3_hints_text_and_findings_are_unioned():
    p = build_profile(levels.L3, "怀疑 t_account 锁等待", {"name": "内存使用率过高"}, {"table": "acct.t_account"},
                      [LOCK_FINDING])
    assert {tsw.TOPIC_MEMORY, tsw.TOPIC_LOCK, tsw.TOPIC_STATS, tsw.TOPIC_IO} <= p.topics
    assert not p.all_on
    assert "acct.t_account" in p.kb_terms
    for source in ("告警「内存使用率过高」", "线索", "原话", "第 1 轮健康发现"):
        assert source in p.reason


def test_unrecognised_alert_falls_back_to_all_on_with_reason():
    p = build_profile(levels.L2, "", {"name": "ALM-88231 实例异常"}, {})
    assert p.all_on and p.topics == tsw.ALL_TOPICS
    assert "指标认不出" in p.reason and "全开" in p.reason


def test_vague_text_does_not_count_as_io_for_the_profile():
    """runtime 把「没点名别的资源」当成要看磁盘读写;画像只认点名的说法,否则一句认不出的话也会挡住全开回退。"""
    assert tsw.topics_from_text("帮忙看看 orders.t1") == frozenset()
    assert tsw.topics_from_text("磁盘读写很高") >= {tsw.TOPIC_IO}
    assert tsw.from_text("帮忙看看 orders.t1").io is True              # runtime 照旧
    p = build_profile(levels.L3, "帮忙看看 orders.t1", None, {})
    assert p.all_on


def test_env_facts_and_observations_do_not_feed_the_profile():
    p = build_profile(levels.L2, "", None, {}, [ENV_FINDING])
    assert p.all_on and p.health_focus == frozenset()


def test_vacuum_findings_point_to_the_vacuum_review():
    p = build_profile(levels.L2, "", ALERT_ACTIVE, {}, [VAC_FINDING, LOCK_FINDING])
    assert p.health_focus == dispatch.HEALTH_FOCUS_ALL
    assert "膨胀" in p.kb_terms


def test_kb_terms_are_deduped_and_capped():
    hints = {"table": "x" * 80, "app": "order-svc", "schema": "acct", "event": "LockMgrLock"}
    findings = [{"code": c, "severity": 2} for c in ("LOCK_WAIT", "XACT_LONG", "SLOWSQL_TOP", "STALE_STATS",
                                                    "HOST_CPU_HIGH", "CONN_HIGH", "REPL_LAG", "MEM_DYNAMIC_HIGH")]
    p = build_profile(levels.L3, "", ALERT_ACTIVE, hints, findings)
    assert len(p.kb_terms) == MAX_KB_TERMS and len(set(p.kb_terms)) == len(p.kb_terms)
    assert all(len(t) <= 40 for t in p.kb_terms)


@pytest.mark.parametrize("kwargs, exc", [
    ({"level": "L9"}, ValueError),
    ({"alert": ["not", "a", "map"]}, TypeError),
    ({"hints": "pid=1"}, TypeError),
    ({"text": 42}, TypeError),
    ({"first_findings": {"code": "LOCK_WAIT"}}, TypeError),
])
def test_bad_inputs_fail_fast(kwargs, exc):
    args = {"level": levels.L2, "text": "", "alert": None, "hints": {}, "first_findings": ()}
    args.update(kwargs)
    with pytest.raises(exc):
        build_profile(**args)


def test_profile_rejects_unregistered_topics_and_is_frozen():
    with pytest.raises(ValueError):
        Profile(levels.L2, False, frozenset({"disk"}), (), "x")
    p = Profile(levels.L2, False, {tsw.TOPIC_CPU}, ["CPU"], "x")
    assert isinstance(p.topics, frozenset) and p.kb_terms == ("CPU",)
    with pytest.raises(Exception):
        p.level = levels.L0                                          # noqa: B010 —— 不可变


def test_from_topics_opens_exactly_the_given_switches():
    for topic in tsw.ALL_TOPICS:
        sw = tsw.from_topics({topic})
        assert [t for t, on in tsw._pairs(sw) if on] == [topic]     # noqa: SLF001
    with pytest.raises(ValueError):
        tsw.from_topics({"cpu", "nope"})


@pytest.mark.parametrize("text", ["", "CPU 很高", "连接数暴涨", "从库延迟", "上线后变慢", "锁等待很久", "内存高", "磁盘读写慢"])
def test_runtime_path_reads_the_question_as_before(text):
    assert tsw.resolve(text, None) == tsw.from_text(text)


# ---------------------------------------------------------------- 知识库特征词

FEATURES = {"signals": ["锁等待", "会话堆积"], "wait_events": ["LockMgrLock"]}


def test_kb_text_runtime_path_is_unchanged():
    assert kb_terms.kb_text("CPU 高", FEATURES) == "CPU 高"
    assert kb_terms.kb_text("", FEATURES) == "锁等待 会话堆积"
    assert kb_terms.kb_text("", {"signals": [], "wait_events": []}) == kb_terms.DEFAULT_TEXT


def test_kb_text_with_profile_uses_feature_words_without_question():
    text = kb_terms.kb_text("", FEATURES, kb_terms=("活跃会话数", "锁等待"))
    assert text == "活跃会话数 锁等待 会话堆积 LockMgrLock"
    assert kb_terms.kb_text("", {"signals": [], "wait_events": []}, kb_terms=()) == kb_terms.DEFAULT_TEXT


# ---------------------------------------------------------------- 首诊入口

def _triage(tmp_path, profile, text=""):
    runner = Runner()
    result = pack.collect_triage(runner, query_text=text, kb_dir=tmp_path / "missing", detail_dir=tmp_path,
                                 profile=profile)
    return runner, result


def test_no_profile_keeps_runtime_switches_and_json(tmp_path):
    runner, result = _triage(tmp_path, None)
    assert result.topics is None and "topics" not in result.to_dict()
    assert result.switches == tsw.from_text("")
    assert "env.app_connections" not in runner.calls and "health.stale_stats" not in runner.calls


def test_all_on_profile_opens_the_text_gated_collectors(tmp_path):
    runner, result = _triage(tmp_path, build_profile(levels.L0, "", None, {}))
    assert result.topics == tsw.ALL_TOPICS and result.to_dict()["topics"] == sorted(tsw.ALL_TOPICS)
    for script in ("env.app_connections", "health.stale_stats", replication.PRIMARY_SCRIPT):
        assert script in runner.calls, script


def test_topic_profile_opens_only_its_collectors(tmp_path):
    runner, _ = _triage(tmp_path, build_profile(levels.L2, "", {"name": "主备复制延迟过大"}, {}))
    assert replication.PRIMARY_SCRIPT in runner.calls
    assert "env.app_connections" not in runner.calls and "health.stale_stats" not in runner.calls


def test_health_focus_from_profile_reaches_the_dispatch_plan(tmp_path):
    _, result = _triage(tmp_path, build_profile(levels.L2, "", ALERT_ACTIVE, {}, [LOCK_FINDING]))
    assert "B_HEALTH_WAIT" in [b.id for b in result.dispatch_plan.branches]
    _, plain = _triage(tmp_path, None)
    assert not any(b.id.startswith("B_HEALTH") for b in plain.dispatch_plan.branches)


# ---------------------------------------------------------------- dispatch 的健康复核分支

def _ids(branches):
    return [b.id for b in branches]


def test_dispatch_without_focus_is_unchanged():
    assert _ids(dispatch.infer_candidate_branches(health_issue_count=2)) == ["B_HEALTH_WAIT", "B_HEALTH_VAC"]
    assert _ids(dispatch.infer_candidate_branches(health_issue_count=1)) == []


def test_dispatch_with_focus_opens_branches_even_with_one_issue_and_other_branches():
    got = _ids(dispatch.infer_candidate_branches(health_focus={dispatch.HEALTH_FOCUS_VACUUM}, top_sql_ids=("77",)))
    assert "B_HEALTH_VAC" in got and "B_HEALTH_WAIT" not in got and len(got) >= 2


def test_dispatch_focus_wait_is_not_repeated_when_the_lock_branch_already_checks_it():
    got = _ids(dispatch.infer_candidate_branches(health_focus={dispatch.HEALTH_FOCUS_WAIT},
                                                 has_blocking_chain=True))
    assert "B_LOCK" in got and "B_HEALTH_WAIT" not in got


def test_health_branches_reject_unknown_focus():
    with pytest.raises(ValueError):
        dispatch.health_branches({"disk"})
    assert _ids(dispatch.health_branches({dispatch.HEALTH_FOCUS_WAIT}, "h1")) == ["B_HEALTH_WAIT"]
    assert dispatch.health_branches({dispatch.HEALTH_FOCUS_WAIT}, "h1")[0].args == ("--session", "h1")
