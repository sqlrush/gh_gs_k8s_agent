"""巡检落盘命名与 report.json(common/inspect/naming.py):落盘守护进程与巡检编排共用,两边算出的文件夹名必须一字不差。"""
from __future__ import annotations

import datetime as dt
import json

import pytest

from common.inspect import naming

SID = "ses_d976b97f9ffelgtO2gJRplU5c7"


def _ms(text: str) -> int:
    """东八区的墙钟时间 → 毫秒时间戳。"""
    return int(dt.datetime.fromisoformat(text).replace(tzinfo=naming.TZ).timestamp() * 1000)


# ---------------------------------------------------------------- 命名

def test_folder_name_has_instance_title_time_and_session_tail():
    created = _ms("2026-12-11T09:45:12")
    assert naming.folder_name("10.20.30.41", "ALM-88231", created, SID) == "巡检_10.20.30.41_ALM-88231_094512_plU5c7"
    assert naming.folder_path("10.20.30.41", "ALM-88231", created, SID) == "2026-12-11/巡检_10.20.30.41_ALM-88231_094512_plU5c7"


@pytest.mark.parametrize("title, want", [
    ("ALM 88231/主库", "ALM_88231_主库"),          # 空格与斜杠换成 _,中文保留
    ("a:b*c?d|e", "a_b_c_d_e"),
    ("v1.7.0-巡检_日常", "v1.7.0-巡检_日常"),      # ._- 保留
    ("ｆｕｌｌ１", "_____"),                        # 全角字母数字不算「字母、数字」
    ("x\ny\tz", "x_y_z"),
])
def test_illegal_characters_become_underscores(title, want):
    assert naming.sanitize(title) == want
    name = naming.folder_name("10.0.0.9", title, _ms("2026-12-11T06:00:03"), SID)
    assert name == "巡检_10.0.0.9_%s_060003_plU5c7" % want
    assert "/" not in name


@pytest.mark.parametrize("title", ["", "   ", None, "New session - 2026-12-12T04:48:06.151Z",
                                   "Child session - 2026-12-12T04:48:06Z"])
def test_without_a_caller_title_the_segment_is_dropped(title):
    """没传 title 时 opencode 填默认标题「New session - <时间>」:按没传处理,整段省掉。"""
    assert naming.folder_name("10.0.0.9", title, _ms("2026-12-11T06:00:03"), SID) == "巡检_10.0.0.9_060003_plU5c7"


def test_a_real_title_that_looks_similar_is_kept():
    assert naming.caller_title("New session for 10.0.0.9") == "New session for 10.0.0.9"


def test_missing_instance_still_yields_one_folder():
    """被拒(缺实例)也要有且只有一个文件夹。"""
    assert naming.folder_name("", "", _ms("2026-12-11T06:00:03"), SID) == "巡检_无实例_060003_plU5c7"


def test_title_is_cut_to_40_characters():
    name = naming.folder_name("10.0.0.9", "长" * 60, _ms("2026-12-11T06:00:03"), SID)
    assert "_" + "长" * 40 + "_060003_" in name


def test_whole_name_stays_within_120_characters_and_240_bytes():
    created = _ms("2026-12-11T06:00:03")
    name = naming.folder_name("a" * 200, "b" * 40, created, SID)
    assert len(name) <= naming.NAME_MAX and name.endswith("_060003_plU5c7"), "时刻与会话号不截"
    wide = naming.folder_name("实" * 100, "题" * 40, created, SID)
    assert len(wide.encode("utf-8")) <= naming.NAME_MAX_BYTES and wide.endswith("_060003_plU5c7")
    assert wide.startswith("巡检_实"), "先截标题,再截实例名;实例名至少留一个字"


def test_same_second_same_title_differs_by_session_tail():
    created = _ms("2026-12-11T06:00:03")
    a = naming.folder_name("10.0.0.9", "DAILY", created, "ses_aaaaaa111111")
    b = naming.folder_name("10.0.0.9", "DAILY", created, "ses_aaaaaa222222")
    assert a != b


def test_date_directory_is_the_start_day_in_utc8_even_across_midnight():
    """东八区 23:59:50 开始的巡检归当天;UTC 时间那时已是前一天 15 点,不能按 UTC 算。"""
    created = _ms("2026-12-11T23:59:50")
    assert naming.date_dir(created) == "2026-12-11"
    assert naming.folder_path("10.0.0.9", "", created, SID).startswith("2026-12-11/巡检_10.0.0.9_235950_")
    assert naming.date_dir(_ms("2026-12-12T00:00:01")) == "2026-12-12"
    assert naming.date_dir(_ms("2026-12-11T07:59:59")) == "2026-12-11", "UTC 前一天 23:59 也按东八区算"


def test_bad_inputs_fail_loudly():
    with pytest.raises(naming.NamingError):
        naming.folder_name("10.0.0.9", "", 0, "")
    with pytest.raises(naming.NamingError):
        naming.folder_name("10.0.0.9", "", -1, SID)
    with pytest.raises(naming.NamingError):
        naming.iso_local(1.5)


def test_iso_local_has_the_offset():
    assert naming.iso_local(_ms("2026-12-11T09:45:12") + 789) == "2026-12-11T09:45:12+08:00"


# ---------------------------------------------------------------- 状态注释

def test_status_comment_round_trip():
    status = {"folder": "2026-12-11/巡检_x_094512_abcdef", "status": "issues", "top_severity": "P1",
              "alert_verdict": "confirmed", "needs_human": 1, "unchecked": ["api.tpops.alarm.records"],
              "elapsed_s": 186, "fallback": False}
    line = naming.render_status_comment(status)
    assert line.startswith("<!-- inspect-status {") and line.endswith("} -->") and "\n" not in line
    body, got = naming.split_status_comment("# 结论\n\n正文。\n" + line + "\n")
    assert got == status and body == "# 结论\n\n正文。"


@pytest.mark.parametrize("text", [
    "正文,没有注释",
    "正文\n<!-- inspect-status {不是 JSON} -->",
    "<!-- inspect-status [1, 2] -->",
    "<!-- inspect-status {\"status\":\"ok\"} -->\n后面还有正文",   # 只认最后一个非空行
])
def test_status_comment_absent_or_broken_returns_the_text_unchanged(text):
    assert naming.split_status_comment(text) == (text, None)


# ---------------------------------------------------------------- report.json

def _report(**over):
    created = _ms("2026-12-11T09:45:12")
    kw = dict(folder="2026-12-11/巡检_10.20.30.41_ALM-88231_094512_plU5c7", session_id=SID, session_title="ALM-88231",
              trigger={"instance": "10.20.30.41", "db": "corebank", "source": "现场监控平台", "ref": "ALM-88231"},
              status={"status": "issues", "top_severity": "P1", "alert_verdict": "confirmed", "needs_human": 1,
                      "unchecked": ["api.tpops.alarm.records:本环境未开通"], "fallback": False},
              started_ms=created, finished_ms=created + 186_400,
              files={"report.md": naming.file_digest(b"x"), "trigger.json": naming.file_digest(b"{}"), "ledger/": 12},
              image="gaussdb-agent-inspect:agent-v1.7.0-oc1.18.27", model="model-service/m",
              details={"role": "primary", "level": "L2",
                       "findings": [{"severity": "P1", "title": "锁等待堆积", "confidence": "confirmed"}]})
    kw.update(over)
    return naming.build_report(**kw)


def test_build_report_has_every_field_and_passes_validation():
    rep = _report()
    assert list(rep) == list(naming.REPORT_KEYS)
    assert naming.validate_report(rep) == []
    assert rep["trigger"] == {"source": "现场监控平台", "ref": "ALM-88231", "level": "L2"}
    assert rep["started_at"] == "2026-12-11T09:45:12+08:00" and rep["finished_at"] == "2026-12-11T09:48:18+08:00"
    assert rep["elapsed_s"] == 186 and rep["db"] == "corebank" and rep["role"] == "primary"
    assert rep["needs_human"] == ["正文「待人工确认」一节共 1 项"], "状态注释只有条数时不丢掉条数"
    data = naming.dumps_report(rep)
    assert not data.startswith(b"\xef\xbb\xbf") and data.endswith(b"\n") and b"\r" not in data
    assert json.loads(data.decode("utf-8")) == rep


def test_build_report_does_not_touch_its_inputs():
    trigger = {"instance": "10.0.0.9"}
    status = {"status": "ok", "unchecked": ["a"]}
    _report(trigger=trigger, status=status)
    assert trigger == {"instance": "10.0.0.9"} and status == {"status": "ok", "unchecked": ["a"]}


def test_needs_human_items_from_details_win():
    rep = _report(details={"needs_human": ["确认 9:30 的批量任务是否计划内"]})
    assert rep["needs_human"] == ["确认 9:30 的批量任务是否计划内"]


@pytest.mark.parametrize("status, severity, verdict", [
    ("healthy", "none", "n/a"), ("issues", "P2", "confirmed"), ("busy", "none", "n/a"), ("failed", "", "")])
def test_contract_values_pass_validation(status, severity, verdict):
    """对接约定 3:status ∈ healthy/issues/rejected/busy/failed,top_severity ∈ P0/P1/P2/none(空串留给兜底)。"""
    rep = _report(status={"status": status, "top_severity": severity, "alert_verdict": verdict, "needs_human": 0,
                          "unchecked": [], "fallback": False})
    assert (rep["status"], rep["top_severity"], rep["alert_verdict"]) == (status, severity, verdict)
    assert naming.validate_report(rep) == []


def test_the_documented_status_values_follow_the_contract():
    assert naming.KNOWN_STATUSES == ("healthy", "issues", "rejected", "busy", "failed")
    assert "none" in naming.SEVERITIES


def test_rejected_trigger_without_status_is_failed_and_still_valid():
    rep = _report(trigger={}, status={}, session_title="", details=None, fallback=True)
    assert rep["status"] == "failed" and rep["fallback"] is True and rep["instance"] == ""
    assert naming.validate_report(rep) == []


@pytest.mark.parametrize("mutate, word", [
    (lambda r: r.pop("files"), "缺字段 files"),
    (lambda r: r.update(extra=1), "多出不认识的字段 extra"),
    (lambda r: r.update(schema="inspect-report/v2"), "schema"),
    (lambda r: r.update(folder="巡检_x"), "folder"),
    (lambda r: r.update(started_at="2026-12-11 09:45:12"), "started_at"),
    (lambda r: r.update(elapsed_s=-1), "elapsed_s"),
    (lambda r: r.update(status="Issues!"), "status"),
    (lambda r: r.update(top_severity="P9"), "top_severity"),
    (lambda r: r.update(fallback="false"), "fallback"),
    (lambda r: r.update(findings=[{"severity": "P1"}]), "findings[0].title"),
    (lambda r: r.update(unchecked="a"), "unchecked"),
    (lambda r: r["files"].update({"report.md": "md5:1"}), "files[report.md]"),
    (lambda r: r["files"].update({"ledger/": True}), "files[ledger/]"),
    (lambda r: r.update(agent={"image": "", "model": ""}), "agent.image"),
    (lambda r: r.update(trigger=[]), "trigger"),
])
def test_validate_report_names_each_problem(mutate, word):
    rep = json.loads(json.dumps(_report()))
    mutate(rep)
    problems = naming.validate_report(rep)
    assert problems and any(word in p for p in problems), problems


def test_validate_report_rejects_non_objects():
    assert naming.validate_report([]) == ["report.json 要是 JSON 对象"]
