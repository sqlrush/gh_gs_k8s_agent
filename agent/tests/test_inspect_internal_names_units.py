"""巡检写作素材里的内部名(v1.7.8,inspect_writing._source_label、renderer._measured_value)。

现场(INS-05 一类,1.7.6 起就有):「告警核实依据」一节写成「[E19] 库内脚本 env.os_runtime：…」,引用读数的明细写成
「实测值={'metric': 'host_db_cpu_gap_pct', 'gap_pct': 63.6, …}」,env.os_runtime、health.live_counters、
inspect.external_load、gap_pct 被照抄进巡检正文。现在出处按来源写中文名,查不到的只写来源类别;字典类的值只写它的
value 字段,没有就不写。样例是通用假名字。
"""
from dataclasses import replace

import pytest

from common.evidence import inspect_writing, renderer
from common.evidence.gate import GateResult
from common.evidence.submission import Submission
from test_evidence_inspect_alert_material_units import ROLE, _item, _judgment, _ledger, _render, _sections

HOST = "主机 CPU 两次采样间忙时间占比 81.2%"
LIVE = "库内 CPU 时间占全部核的 17.6%"
GAP = "主机 CPU 比库内 CPU 高 63.6 个百分点，多出来的负载不在库内"


def _probe_ledger():
    base = _ledger()
    extra = (
        _item("E6", "sql:env.os_runtime", HOST, {"probe": "host_cpu", "value": 81.2, "unit": "%", "role": ROLE}),
        _item("E7", "sql:health.live_counters", LIVE, {"probe": "db_cpu", "value": 17.6, "unit": "%", "role": ROLE}),
        _item("E8", "api:inspect.external_load", GAP,
              {"metric": "host_db_cpu_gap_pct", "gap_pct": 63.6, "host": 81.2, "role": ROLE}),
        _item("E9", "sql:health.other_probe", "库内此刻等锁会话 3 个", {"probe": "waits", "value": 3, "unit": "个", "role": ROLE}),
    )
    return replace(base, items=base.items + extra)


@pytest.mark.parametrize("source,label", [
    ("sql:env.os_runtime", "主机运行信息"), ("sql:health.live_counters", "库内实时计数"),
    ("api:inspect.external_load", "库外负载对齐"), ("sql:health.other_probe", inspect_writing.SQL_SOURCE),
    # 平台接口写「中文名（接口名）」(写作要求注明出自哪个平台接口),没有中文名的只写一次接口名
    ("api:api.not.registered", "api.not.registered"),
    ("api:api.tpops.monitor.metrics", "TPOPS 查询监控指标（api.tpops.monitor.metrics）"),
])
def test_source_labels_are_user_facing(source, label):
    assert inspect_writing._source_label(source) == label


def test_the_alert_basis_names_sources_in_chinese():
    head, _excluded = _sections(_render(_probe_ledger()))
    basis = head.split("### 告警核实依据", 1)[1].split("\n### ", 1)[0]
    assert "[E6] 主机运行信息：" + HOST in basis and "[E7] 库内实时计数：" + LIVE in basis
    assert "[E8] 库外负载对齐：" + GAP in basis and "[E9] 库内实测：" in basis
    for name in ("env.os_runtime", "health.live_counters", "inspect.external_load", "health.other_probe", "库内脚本"):
        assert name not in basis, name


@pytest.mark.parametrize("value,expected", [
    ({"metric": "host_db_cpu_gap_pct", "gap_pct": 63.6, "role": ROLE}, ""),
    ({"probe": "host_cpu", "value": 81.2, "unit": "%", "role": ROLE}, "实测值=81.2%"),
    ({"probe": "x", "value": {"nested": 1}}, ""),
    (12000, "实测值=12000"),
])
def test_dict_values_write_only_their_value_field(value, expected):
    assert renderer._measured_value(value) == expected


def test_cited_dict_readings_do_not_leak_their_keys():
    ledger, judgment = _probe_ledger(), _judgment()
    cited = replace(judgment.root_causes[0], evidence_ids=("E1", "E3", "E6", "E8"))
    judgment = replace(judgment, root_causes=(cited,))
    text = renderer.render_writing_brief(ledger, Submission(judgment, GateResult(True), (), ledger, None))
    head = text.split("### 正文禁提", 1)[0]
    assert "gap_pct" not in head and "host_db_cpu_gap_pct" not in head and "{'" not in head
    assert "实测值=81.2%" in head
