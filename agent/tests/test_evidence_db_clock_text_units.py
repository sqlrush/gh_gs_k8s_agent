"""给用户看的时点一律按数据库时钟写(v1.7.7 P4c)。

现场复现(v1.7.6 第 13 轮 H-NR-06__Afq2gFV):登录回包「登录时数据库时间 2026-12-25 15:23:13」,写作素材却按环境档案的
建档时刻(容器时钟)写「登录快照（2026-12-25T01:08:13+08:00，不与其他时点合计）」,两位裁判都判时点错误。
同轮 H-NR-02__G2oYEdT:调优记进台账的计划证据带容器时钟(2026-12-25T01:23:17+08:00),素材照写「采集时间=…」,
与库时钟的语句开始时刻混在一句里。守这几条:
  · 能换算(档案里有库钟偏移)就换成库钟点,写明「数据库时间」;
  · 换算不了不写容器钟点,只说是登录建档那一刻 / 标明是容器本机时钟;
  · 不带时区的时刻串本来就是库钟点(台账口径),原样不动。
"""
import datetime
import pathlib
import sys

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parents[1]))
from common.env_profile.schema import ConfigLayer, DbClock, EnvProfile
from common.evidence import db_clock_text, login_context, renderer
from common.evidence.ledger import EvidenceItem, EvidenceLedger

BUILT_AT = "2026-12-25T01:08:13+08:00"          # 容器时钟(H-NR-06__Afq2gFV 素材原文)
DB_AT = "2026-12-25 15:23:13"                    # 同一时刻的库钟点(登录回包「登录时数据库时间」)
OFFSET_MIN = 22 * 60 + 15                        # 库钟点 − 本机 UTC:15:23:13 − (01:08:13 − 8h)
KEY = "10.0.0.9__coredb"


def _profile(offset=OFFSET_MIN, built_at=BUILT_AT):
    job = {"log_user": "stm_job", "dbname": "coredb", "job_status": "r", "job_id": "3318"}
    return EnvProfile(instance_key=KEY, built_at=built_at, config_layer=ConfigLayer(scheduled_jobs=(job,)),
                      db_clock=DbClock(offset_min=offset, measured_utc="2026-12-24T17:08:13Z"))


def _ledger():
    item = EvidenceItem("E1", "record:gaussdb-memanalyze", "用户=stm_job，应用=JobWorker，状态=active",
                        category="L3 会话", metric="已用", value="77.29 GB", objects=("1798182327.139792923838208",))
    started = datetime.datetime.fromisoformat(BUILT_AT).timestamp() + 20
    return EvidenceLedger("l", KEY, "", started_at=started, items=(item,), query_text="作业把内存吃满了，帮忙看看")


def test_db_clock_conversion_and_labels():
    profile = _profile()
    assert db_clock_text.to_db(BUILT_AT, profile) == (DB_AT, True)
    assert db_clock_text.to_db(DB_AT, profile) == (DB_AT, True), "不带时区的串是库钟点,原样"
    assert db_clock_text.to_db(BUILT_AT, _profile(offset=None)) == (BUILT_AT, False)
    assert db_clock_text.to_db("", profile) == ("", False)
    assert db_clock_text.detail(BUILT_AT, profile) == "采集时间（数据库时间）=" + DB_AT
    unconverted = db_clock_text.detail(BUILT_AT, _profile(offset=None))
    assert "容器" in unconverted and "数据库时间" not in unconverted


def test_login_snapshot_uses_db_clock_nr06(monkeypatch):
    monkeypatch.setattr(login_context.store, "load_profile", lambda _: _profile())
    text = login_context.supplement(_ledger())
    assert "3318" in text, text
    assert DB_AT in text and "数据库时间" in text
    assert "01:08:13" not in text and "+08:00" not in text, "容器时钟不进写作素材"


def test_login_snapshot_without_offset_drops_container_clock(monkeypatch):
    monkeypatch.setattr(login_context.store, "load_profile", lambda _: _profile(offset=None))
    text = login_context.supplement(_ledger())
    assert "3318" in text and "登录建档" in text
    assert "01:08:13" not in text and "+08:00" not in text


def test_evidence_detail_converts_container_stamp_nr02(monkeypatch):
    from common.env_profile import store
    monkeypatch.setattr(store, "load_profile", lambda key: _profile() if key == KEY else None)
    plan = EvidenceItem("E7", "sqltune.plan", "计划：Seq Scan on bat.t_task_run", category="sql", metric="observed_plan",
                        objects=("bat.t_task_def", "bat.t_task_run"), ts="2026-12-25T01:23:17+08:00")
    lines = renderer._format_evidence_detail(["E7"], {"E7": plan}, instance=KEY)
    assert "采集时间（数据库时间）=2026-12-25 15:38:17" in lines[0], lines
    assert "+08:00" not in lines[0]
    other = renderer._format_evidence_detail(["E7"], {"E7": plan}, instance="other__db")
    assert "+08:00" in other[0] and "容器" in other[0], "换算不了时标明是容器本机时钟"


def test_inspect_timeline_stamp_uses_db_clock(monkeypatch):
    """巡检素材时间线把台账的采集时刻直接拼进事实句:带时区的容器钟点要换成库钟点,换不了就不写钟点。"""
    from dataclasses import replace
    from common.env_profile import store
    from common.inspect.fact_sequence import timeline_facts
    from test_evidence_inspect_alert_material_units import _item, _judgment, _ledger as _inspect_ledger
    monkeypatch.setattr(store, "load_profile", lambda key: _profile() if key == KEY else None)
    row = _item("E8", "record:gaussdb-health", "同步提交等待 39 个", 39, ts="2026-12-25T01:23:17+08:00")
    ledger = replace(_inspect_ledger(), instance_key=KEY, items=(row,))
    text = "".join(f.text for f in timeline_facts(ledger, _judgment(), visible={"E8"}))
    assert "2026-12-25 15:38:17" in text and "+08:00" not in text, text
    other = "".join(f.text for f in timeline_facts(replace(ledger, instance_key="other__db"), _judgment(),
                                                   visible={"E8"}))
    assert "39" in other and "+08:00" not in other and "01:23:17" not in other, other


def test_inspect_query_window_falls_back_to_db_clock(monkeypatch):
    """没有管控会话时,巡检按「此刻」取平台时间窗的终点按档案里的库钟偏移算,不拿容器本机钟冒充库钟点。"""
    from common import dbclock
    from common.env_profile import store
    from common.inspect import rounds
    monkeypatch.setattr(store, "load_profile", lambda key: _profile() if key == KEY else None)
    utc = datetime.datetime(2026, 12, 24, 17, 8, 13)
    monkeypatch.setattr(dbclock, "utc_now", lambda: utc)
    assert rounds.db_now(None, KEY) == DB_AT
