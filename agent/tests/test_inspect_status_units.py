"""状态 JSON:字段校验、注释写法与 naming 一致、status.json 与末行注释同内容;被拒 / 繁忙 / 失败三种结局。"""
import json

import pytest

from common.inspect import ending, naming, status as st, workdir


def _status(**kw):
    base = dict(folder="2026-12-11/巡检_x_094512_abcdef", status="issues", top_severity="P1",
                alert_verdict="confirmed", needs_human=1, unchecked=("api.tpops.alarm.records",), elapsed_s=186)
    return st.InspectStatus(**{**base, **kw})


def test_comment_matches_naming_and_contract_order():
    value = _status()
    line = value.comment()
    assert line == naming.render_status_comment(value.to_dict())
    assert line.startswith("<!-- inspect-status {\"folder\":") and line.endswith("} -->")
    assert list(json.loads(line[len(st.PREFIX):-len(st.SUFFIX)])) == list(st.KEYS)
    assert st.parse_comment(line) == value


@pytest.mark.parametrize("kw", [{"status": "ok"}, {"top_severity": "P3"}, {"alert_verdict": "maybe"},
                                {"status": "healthy", "top_severity": "P1"}])
def test_invalid_status_values_are_refused(kw):
    with pytest.raises(st.StatusError):
        _status(**kw)


def test_healthy_world_never_carries_p0_p1():
    for sev in ("P0", "P1"):
        with pytest.raises(st.StatusError):
            _status(status="healthy", top_severity=sev)
    assert _status(status="healthy", top_severity="none").top_severity == "none"


def test_status_file_equals_trailing_comment(tmp_path):
    value = _status()
    st.write(tmp_path, value)
    assert st.read(tmp_path) == value
    text = st.with_comment("正文第一段。\n\n" + _status(status="failed", top_severity="none").comment() + "\n结尾。", value)
    assert st.matches(text, value)
    assert text.count("inspect-status") == 1                   # 抄错的那份去掉了
    _body, parsed = naming.split_status_comment(text)
    assert parsed == json.loads((tmp_path / workdir.STATUS_FILE).read_text(encoding="utf-8"))


def test_unchecked_is_deduplicated_and_bounded():
    value = _status(unchecked=("a", "a", "", *("x%d" % i for i in range(60))))
    assert value.unchecked[0] == "a" and len(value.unchecked) == st.MAX_UNCHECKED


def _session(sid="ses_unit_abcdef"):
    return workdir.SessionInfo(sid, "ALM-1", 1765417512000)


def _check_ending(tmp_path, code, text, status):
    assert code == 0
    saved = st.read(tmp_path)
    assert saved.status == status and saved.fallback is False
    assert st.last_line(text) == saved.comment()
    assert workdir.load_state(tmp_path)["phase"] == ending.PHASE_CLOSED
    for phrase in ("请提供", "请确认后告诉我", "需要我"):
        assert phrase not in text
    return saved


def test_rejected_output(tmp_path):
    code, text = ending.rejected(tmp_path, _session(), "", "触发报文缺少必填字段 instance")
    saved = _check_ending(tmp_path, code, text, "rejected")
    assert "巡检_无实例_" in saved.folder and "缺少必填字段" in text


def test_busy_output(tmp_path):
    code, text = ending.busy(tmp_path, _session(), "10.0.0.1", "实例 10.0.0.1 已有一次巡检在进行")
    saved = _check_ending(tmp_path, code, text, "busy")
    assert "10.0.0.1" in saved.folder and saved.top_severity == "none"


def test_failed_output(tmp_path):
    code, text = ending.failed(tmp_path, _session(), "10.0.0.1", "登录失败：连不上", unchecked=("login",))
    saved = _check_ending(tmp_path, code, text, "failed")
    assert saved.unchecked == ("login",) and saved.needs_human == 1


def test_folder_uses_naming_rules():
    folder = ending.folder_of("10.0.0.1", _session("ses_1234567890ab"))
    assert folder == naming.folder_path("10.0.0.1", "ALM-1", 1765417512000, "ses_1234567890ab")
    assert folder.endswith("_7890ab")


def test_session_info_from_env_and_local_fallback():
    info = workdir.session_info({workdir.ENV_SESSION_ID: "ses_abc123", workdir.ENV_SESSION_TITLE: "t",
                                 workdir.ENV_SESSION_CREATED_MS: "1000"}, now_ms=5000)
    assert (info.id, info.title, info.created_ms, info.local) == ("ses_abc123", "t", 1000, False)
    local = workdir.session_info({workdir.ENV_SESSION_CREATED_MS: "9999"}, now_ms=5000)
    assert local.local and local.id.startswith(workdir.LOCAL_PREFIX) and local.created_ms == 5000
    bad = workdir.session_info({workdir.ENV_SESSION_ID: "../etc"}, now_ms=1)
    assert bad.local


def test_trigger_file_is_verbatim_and_written_once(tmp_path):
    raw = '{"instance": "10.0.0.1",  "text": "原样"}'
    workdir.save_trigger(tmp_path, raw)
    workdir.save_trigger(tmp_path, '{"instance": "other"}')
    assert (tmp_path / workdir.TRIGGER_FILE).read_text(encoding="utf-8") == raw + "\n"
    other = tmp_path / "t2"
    workdir.save_trigger(other, "巡检 10.0.0.1")
    assert json.loads((other / workdir.TRIGGER_FILE).read_text(encoding="utf-8")) == "巡检 10.0.0.1"
