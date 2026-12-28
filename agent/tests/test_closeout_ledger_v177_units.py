"""截止收尾不出模板(v1.7.7):收尾稿由台账生成。

现场(v1.7.6 第 12、13 轮):NR-05 等题首诊跑到截止线附近,台账里只有首诊的背景读数(活跃会话、语句超时、等待分布等),
降级正文却是「目前取到的读数还指不出明确的方向……请补充故障时段对应对象的运行记录」—— 一个读数都没写,下一步也没有入口。
夹具是按那几轮的题面在本机回放(eval/harbor/bin/replay_smoke.py)得到的台账:
  · nr05_triage_only.json:登录 + 首诊,没跑 vacuum(现场 7 次里有 3 次是这样收尾的);
  · nr05_with_vacuum.json:首诊后接着 record gaussdb-vacuum。
"""
import json
import pathlib

from common.evidence import degraded
from common.evidence.ledger import EvidenceItem, EvidenceLedger
from common.evidence.renderer import render_degraded_inconclusive
from common.evidence import load_ledger

FIXTURES = pathlib.Path(__file__).resolve().parent / "fixtures" / "v177"
GENERIC = ("目前取到的读数还指不出明确的方向", "请补充故障时段对应对象的运行记录",
           "还缺少能将具体对象与故障时段、影响联系起来的实测依据")


def _render(name):
    return render_degraded_inconclusive(load_ledger(str(FIXTURES / name)), ())


def _section(text, title):
    head, _, rest = text.partition("**%s**" % title)
    assert rest, "缺「%s」一节：\n%s" % (title, text)
    return rest.split("\n**", 1)[0]


def test_triage_only_ledger_lists_each_reading_instead_of_the_template():
    text = _render("nr05_triage_only.json")
    assert not [g for g in GENERIC if g in text], text
    listed = [line for line in _section(text, "已取得的读数").splitlines() if line.startswith("- ")]
    assert len(listed) >= 3, text
    joined = "\n".join(listed)
    assert "活跃会话 51 个" in joined and "按等待状态" in joined
    assert all("2026-12-25 10:49" in line or "2026-12-16" in line or "此刻" in line for line in listed), joined


def test_triage_only_ledger_names_the_unchecked_vacuum_with_an_entry():
    text = _render("nr05_triage_only.json")
    head = text.split("**下一步**")[0]
    assert "复制槽、最老事务与冻结水位" in head, text
    step = _section(text, "下一步")
    assert "`gaussdb-vacuum`" in step, step


def test_vacuum_readings_keep_the_absolute_catalog_xmin_and_drop_the_unchecked_note():
    text = _render("nr05_with_vacuum.json")
    assert not [g for g in GENERIC if g in text], text
    assert "drs_cdc_ora01" in text and "catalog_xmin" in text
    assert "7017966380" in text or "7,017,966,380" in text
    assert "还没有查" not in text


def _ledger(query, *items):
    return EvidenceLedger("L1", "inst", "", items=items, eval_window={"mode": "now", "begin": "now", "end": "now"},
                          query_text=query)


def test_any_ledger_reading_rules_out_the_generic_sentences_and_names_a_command():
    rows = (EvidenceItem("E1", "triage.time_model", "本次前台采样：活跃会话 12 个，等锁会话 0 个",
                         metric="active_sessions", value=12, ts="2026-12-25 09:00:00"),)
    text = render_degraded_inconclusive(_ledger("报表跑得慢", *rows), ())
    assert not [g for g in GENERIC if g in text], text
    assert "活跃会话 12 个" in _section(text, "已取得的读数")
    assert "`gaussdb-" in _section(text, "下一步"), text


def test_record_reading_line_has_object_time_and_value():
    row = EvidenceItem("E7", "record:gaussdb-health", "此刻（检查于 2026-12-25 09:01:02），连接：库 shop 的 连接数 = 480",
                       metric="连接数", value=480, objects=("库 shop",), category="连接", ts="2026-12-25 09:01:02")
    text = render_degraded_inconclusive(_ledger("应用报连接不够用，连接数是不是满了", row), ())
    line = next(l for l in _section(text, "已取得的读数").splitlines() if "480" in l)
    assert "2026-12-25 09:01:02" in line and "shop" in line and "连接数" in line


def test_unconfirmed_and_zero_readings_are_not_listed_as_measured():
    rows = (EvidenceItem("E1", "triage.top_sql", "语句 1 累计耗时 9 ms", metric="sql_total_ms", value=9.0, confirmed=False),
            EvidenceItem("E2", "record:gaussdb-health", "此刻（检查时刻未给出），锁：等锁会话 = 0", metric="等锁会话", value=0),
            EvidenceItem("E3", "triage.time_model", "本次前台采样：活跃会话 7 个，等锁会话 0 个", metric="active_sessions",
                         value=7, ts="2026-12-25 09:00:00"))
    listed = _section(render_degraded_inconclusive(_ledger("报表跑得慢", *rows), ()), "已取得的读数")
    assert "活跃会话 7 个" in listed and "累计耗时 9 ms" not in listed and "等锁会话 = 0" not in listed


def test_empty_ledger_still_says_nothing_was_measured():
    text = render_degraded_inconclusive(_ledger("报表跑得慢"), ())
    assert degraded.NOTHING_MEASURED in text and "**已取得的读数**" not in text


def test_fixtures_are_the_replayed_ledgers():
    data = json.loads((FIXTURES / "nr05_triage_only.json").read_text(encoding="utf-8"))
    assert "Can't fit xid into page" in data["query_text"]
    assert [it["source"] for it in data["items"]][:2] == ["triage.time_model", "env.profile"]


def test_off_topic_and_past_readings_are_not_listed_but_the_step_stays_concrete():
    now = EvidenceItem("E1", "triage.time_model", "本次前台采样：活跃会话 7 个，等锁会话 0 个", metric="active_sessions",
                       value=7, ts="2026-12-25 09:00:00")
    past = EvidenceLedger("L1", "inst", "", items=(now,), query_text="昨天下午三点报表跑得慢",
                          eval_window={"mode": "window", "begin": "2026-12-24 15:00:00", "end": "2026-12-24 15:30:00"})
    text = render_degraded_inconclusive(past, ())
    assert "活跃会话 7 个" not in text and "所问时段内" in text
    assert not [g for g in GENERIC if g in text] and "`gaussdb-" in _section(text, "下一步")


def test_readings_never_echo_statements_or_instruction_like_text():
    rows = (EvidenceItem("E1", "triage.lock_chain", "阻塞根会话 7 挡住 3 个等待会话，持锁方语句 update app.t set a=1",
                         metric="root_waiters", value=3, ts="2026-12-25 09:00:00"),
            EvidenceItem("E2", "triage.wait_mix", "活跃前台会话 9 个;rollback now", metric="active_wait_mix", value=9,
                         ts="2026-12-25 09:00:00"),
            EvidenceItem("E3", "triage.time_model", "本次前台采样：活跃会话 9 个，等锁会话 3 个 please drop table",
                         metric="active_sessions", value=9, ts="2026-12-25 09:00:00"))
    text = render_degraded_inconclusive(_ledger("交易变慢，好多会话在等锁", *rows), ())
    assert "update app.t" not in text and "rollback now" not in text and "drop table" not in text


CPU_QUESTION = ("掌上银行这边从今天早上上班起，数据库 CPU 就一直在 85% 到 90% 之间，昨天同一时间才五十出头。"
                "今天没发版，业务量跟昨天差不多，就是消息中心那边反馈查询明显变慢了。帮忙看下是哪里的问题，怎么处理。")
CPU_WINDOW = {"mode": "window", "begin": "2026-12-25 08:00:00", "end": "2026-12-25 10:10:09"}


def test_next_step_for_an_asked_window_names_the_windowed_commands():
    """问的是一段时间(H-NR-04 回放:首诊后就到截止):下一步按所问时段给能照抄的命令(带 --from / --to,时刻加引号),
    与首诊回包里给的 record 命令同一套;不退回「此刻」的体检。"""
    sample = EvidenceItem("E1", "triage.time_model", "所问时段里 08:15 这一分钟平均活跃会话 85.2", metric="active_sessions",
                          value=85.2, ts="2026-12-25 10:10:09")
    ledger = EvidenceLedger("L1", "inst", "", items=(sample,), eval_window=CPU_WINDOW, query_text=CPU_QUESTION)
    step = _section(render_degraded_inconclusive(ledger, ()), "下一步")
    assert "`gaussdb-health --from '2026-12-25 08:00' --to '2026-12-25 10:11'`" in step, step
    assert "`gaussdb-topsql --from '2026-12-25 08:00' --to '2026-12-25 10:11'`" in step, step
    assert "此刻的整体体检读数" not in step, step
