"""巡检触发解析(第 0 轮)、分级与按触发填槽:JSON / 纯文本 / 缺实例 / 时限超限 / 非法字段。"""
import json

import pytest

from common.inspect import levels, slots
from common.inspect.trigger import FORM_JSON, FORM_TEXT, TriggerError, find_instance, parse


def test_json_trigger_keeps_every_field():
    raw = json.dumps({"instance": "10.20.30.41", "db": "corebank", "text": "九点半以后转账变慢",
                      "alert": {"name": "CPU 使用率高", "metric": "cpu_usage", "value": 92, "threshold": "80"},
                      "window": {"from": "2026-12-11 09:30:00", "to": "2026-12-11 10:00:00"},
                      "hints": {"sql_id": "123"}, "source": "运维门户", "ref": "ALM-1", "deadline_s": 420},
                     ensure_ascii=False)
    t = parse(raw)
    assert (t.instance, t.db, t.form, t.deadline_s) == ("10.20.30.41", "corebank", FORM_JSON, 420)
    assert t.alert["value"] == "92" and t.window["from"].startswith("2026-12-11")
    assert t.raw == raw


def test_json_in_code_fence_and_bom_is_accepted():
    t = parse("﻿```json\n{\"instance\": \"db01\"}\n```")
    assert t.instance == "db01" and t.form == FORM_JSON


def test_plain_text_must_name_an_instance():
    t = parse("帮我看看 10.1.2.3 上午的慢查询")
    assert t.form == FORM_TEXT and t.instance == "10.1.2.3" and "慢查询" in t.text
    with pytest.raises(TriggerError, match="写明实例"):
        parse("数据库最近有点慢，帮忙巡检一下")


def test_plain_text_recognises_configured_names_case_insensitively():
    assert parse("巡检一下 CoreBank 的情况", known_names=("corebank", "core")).instance.lower() == "corebank"
    assert find_instance("10.0.0.1 和 db01", ("db01",)) == "10.0.0.1"


@pytest.mark.parametrize("raw,needle", [
    ("{}", "instance"),
    ('{"db": "x"}', "instance"),
    ('{"instance": ""}', "instance"),
    ('{"instance": "a/b"}', "instance"),
    ('{"instance": "x", "instacne": "y"}', "不认识的字段"),
    ('{"instance": "x", "alert": "cpu"}', "alert"),
    ('{"instance": "x", "window": {"start": "1"}}', "window"),
    ('{"instance": "x", "deadline_s": "fast"}', "deadline_s"),
    ('{"instance": "x", "deadline_s": -5}', "deadline_s"),
    ('{"instance": "x", "deadline_s": true}', "deadline_s"),
    ('{"instance": 1', "JSON"),
    ('["x"]', "实例"),                       # 只有以 { 开头才按 JSON 解析,其余按纯文本找实例
])
def test_bad_json_is_rejected_with_a_reason(raw, needle):
    with pytest.raises(TriggerError) as exc:
        parse(raw)
    assert needle in str(exc.value)


def test_deadline_over_limit_is_clamped_with_a_note():
    t = parse('{"instance": "x", "deadline_s": 900}')
    assert t.deadline_s == 600 and any("600" in n for n in t.notes)
    assert parse('{"instance": "x"}').deadline_s == 300
    assert parse('{"instance": "x", "deadline_s": 1%s}' % ("0" * 400)).deadline_s == 600     # 超大整数不溢出
    assert parse('{"instance": "x", "deadline_s": Infinity}').deadline_s == 600
    with pytest.raises(TriggerError):
        parse('{"instance": "x", "deadline_s": NaN}')


def test_empty_and_oversized_triggers_are_rejected():
    with pytest.raises(TriggerError):
        parse("   ")
    with pytest.raises(TriggerError):
        parse('{"instance": "x", "text": "%s"}' % ("长" * 70000))


@pytest.mark.parametrize("raw,level", [
    ('{"instance": "x"}', levels.L0),
    ('{"instance": "x", "window": {"from": "2026-12-11 09:00:00"}}', levels.L1),
    ('{"instance": "x", "text": "有点慢"}', levels.L1),
    ('{"instance": "x", "alert": {"name": "CPU 高"}}', levels.L2),
    ('{"instance": "x", "alert": {"name": "CPU 高"}, "hints": {"pid": "123"}}', levels.L3),
    ('{"instance": "x", "text": "表 app.orders 很慢"}', levels.L3),
])
def test_levels(raw, level):
    got = levels.classify(parse(raw))
    assert got.code == level
    assert got.sparse is (level in (levels.L0, levels.L1))


def test_slots_from_trigger_are_claims_not_measurements():
    t = parse(json.dumps({"instance": "x", "text": "昨天改了参数后变慢", "alert": {"starts_at": "2026-12-11 09:31:00"},
                          "hints": {"table": "app.t"}}, ensure_ascii=False))
    board = slots.from_trigger(t)
    states = board.states()
    assert states["object"] == states["time"] == states["phenomenon"] == states["scope"] == states["change"] \
        == slots.CLAIMED
    assert states["cause"] == states["exclusion"] == slots.EMPTY
    assert set(board.missing()) == set(states)          # 待核实的说法不算实测
    measured = slots.absorb_login(board, "主库", "GaussDB 505.2.0")
    assert measured.get("object").state == slots.MEASURED
    assert measured is not board and board.get("object").state == slots.CLAIMED   # 不可变


def test_trigger_sent_as_a_json_string_literal_is_unwrapped():
    """发题链路把报文多编码了一层(整段成了 JSON 字符串字面量)时,先拆开再解析:否则会按一句话认实例,
    级别错成 L1、ref 丢失。"""
    inner = {"instance": "10.0.0.9", "source": "调度平台", "ref": "DAILY-20261212"}
    raw = json.dumps(json.dumps(inner, ensure_ascii=False), ensure_ascii=False)
    t = parse(raw)
    assert (t.form, t.instance, t.ref, t.source, t.text) == ("json", "10.0.0.9", "DAILY-20261212", "调度平台", "")
    assert parse(json.dumps("10.0.0.9 CPU 高")).instance == "10.0.0.9"
    with pytest.raises(TriggerError):
        parse(json.dumps(""))
