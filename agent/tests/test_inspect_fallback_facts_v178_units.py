"""兜底正文「已查实」不贴台账原文、关键读数排在前面(v1.7.8 fallback_text.fact_lines)。

现场(1.7.7):到点交兜底时,「已查实」把体检摘要原样贴出 ——「此刻（检查于 …），Storage Usage：…（阈值 …；
pg_tablespace_size —— 只采集占用量，**本次取不到文件系统剩余空间**，所以这不是「盘快满了」的判定…）」,
平台已经取到存储使用率也照写「取不到剩余空间」;推断起点带着写给模型的提示「先出现变化的那一侧更可能是起因,
两个时刻都写上」;单条按 400 字硬截,停在句中。排序不看触发对象和定级引用的编号,只取前 10 条:
  · 日检核对某张表索引占用的那次:连接 410/1000、trade.t_order 的占用、平台存储使用率都没进前 10 条;
  · 复制槽长期不活跃的那次:写满估算排在一串体检原文之后。
钉住:体检摘要去掉检查时刻前缀、英文小节名、采集说明括注和视图名;按句截;已取到平台存储使用率时不写
「取不到剩余空间」;所定级问题项引用的编号、触发里点名的对象、平台存储使用率与写满估算、关键健康数字排在前面,
按字数限额挑。夹具:fixtures/v177/inspect_autorender/v17418_Ab4KG9B、fixtures/v177/inspect_closeout/ins02_L88ybRD。"""
import json
import pathlib
import re

import pytest

from common.evidence import inspect_writing
from common.evidence.ledger import EvidenceLedger
from common.inspect import fallback_text, onset

FIXTURES = pathlib.Path(__file__).resolve().parent / "fixtures" / "v177"
DAILY_INDEX = FIXTURES / "inspect_autorender" / "v17418_Ab4KG9B"
SLOT = FIXTURES / "inspect_closeout" / "ins02_L88ybRD"
RAW = ("Storage Usage", "此刻（检查于", "两个时刻都写上", "本次取不到文件系统剩余空间", "剩余空间不可知",
       "pg_tablespace_size", "pg_database_size", "pg_stat_activity", "pg_replication_slots", "dbe_perf.statement",
       "Long & Idle Transactions", "Checkpoint / WAL / Archiving", "处置[需人工执行]")
OPEN_CLOSE = (("（", "）"), ("(", ")"), ("「", "」"))


def _load(fixture):
    ledger = EvidenceLedger.from_dict(json.loads((fixture / "ledger.json").read_text(encoding="utf-8")))
    state = json.loads((fixture / "state.json").read_text(encoding="utf-8"))
    return ledger, {**state, "graded": []}


def _balanced(line):
    return all(line.count(a) == line.count(b) for a, b in OPEN_CLOSE)


@pytest.mark.parametrize("fixture", (DAILY_INDEX, SLOT))
def test_fact_lines_do_not_paste_raw_health_wording(fixture):
    ledger, state = _load(fixture)
    joined = "\n".join(fallback_text.fact_lines(ledger, state))
    assert [word for word in RAW if word in joined] == []


@pytest.mark.parametrize("fixture", (DAILY_INDEX, SLOT))
def test_fact_lines_are_cut_at_sentence_ends(fixture, monkeypatch):
    """单条超长时按句(再不行按分句)截,括号配对、不停在逗号冒号上。"""
    monkeypatch.setattr(fallback_text, "FACT_CHARS", 80)
    ledger, state = _load(fixture)
    for line in fallback_text.fact_lines(ledger, state):
        body = line[2:]
        assert _balanced(body), line
        assert not re.search(r"[，、：:,（(]$", body), line
        assert len(body) <= 80 or body.startswith("推断起点"), line


def test_daily_index_check_lists_the_key_readings():
    """触发点名 trade.t_order:它的占用、总览里的连接 410/1000、平台存储使用率都在已查实里。"""
    ledger, state = _load(DAILY_INDEX)
    joined = "\n".join(fallback_text.fact_lines(ledger, state))
    assert "trade.t_order 12000000000 字节" in joined
    assert "连接 410/1000" in joined
    assert "使用率 38.23%" in joined


def test_slot_case_lists_the_fill_estimate_and_graded_readings():
    """所定级问题项引用的编号一定出现;写满估算(平台存储与日志增速算出来的)排在体检原文前面。"""
    ledger, state = _load(SLOT)
    graded = [{"title": "", "level": "P1", "evidence_ids": ["E27", "E45"], "code": "WAL_SLOT_INACTIVE"},
              {"title": "", "level": "P1", "evidence_ids": ["E26"], "code": "XACT_IDLE"}]
    lines = fallback_text.fact_lines(ledger, {**state, "graded": graded})
    joined = "\n".join(lines)
    assert "约 6.1 天写满" in joined
    assert "复制槽 cdc_slot = 未活跃，落后 376.1G" in joined
    assert "idle in transaction = 11563s" in joined
    first = [i for i, line in enumerate(lines) if "6.1 天写满" in line][0]
    storage = [i for i, line in enumerate(lines) if "表空间 pg_default" in line]
    assert not storage or first < storage[0]


def test_storage_note_is_kept_when_the_platform_usage_is_missing():
    """平台存储使用率没取到时,「剩余空间不可知」是事实,照留。"""
    text = "此刻（检查于 2026-12-26 08:37:12），Storage Usage 概况：3 个库、2 个表空间，最大 1498.1G（仅采集占用量，剩余空间不可知）"
    assert "剩余空间不可知" in fallback_text.fact_text(text, storage_known=False)
    assert "剩余空间不可知" not in fallback_text.fact_text(text, storage_known=True)
    assert fallback_text.fact_text(text, storage_known=True).startswith("占用量概况：3 个库")


def test_health_explanation_is_dropped_but_the_threshold_is_kept():
    text = ("此刻（检查于 2026-12-26 09:54:58），Slow SQL：实例 的 慢 SQL = Top1 avg 2514944ms ×9（发现 SLOWSQL_TOP，"
            "阈值 >500ms；dbe_perf.statement（/gaussdb-sqltune 深调））")
    assert fallback_text.fact_text(text) == "慢 SQL：实例的慢 SQL = Top1 avg 2514944ms ×9（阈值 >500ms）"


def test_onset_basis_keeps_only_the_two_times(monkeypatch):
    """起点对不上:依据只写两个起点的事实,写给模型的提示移到写作要求。"""
    hit = type("Hit", (), {})
    monkeypatch.setattr(onset, "_describe", lambda h: "读数")
    db, plat = hit(), hit()
    db.at, plat.at = "2026-12-26 07:50:00", "2026-12-26 07:07:00"
    text = onset._basis(db, plat, False, "", ())
    assert "07:50:00" in text and "07:07:00" in text and "对不上" in text
    assert "两个时刻都写上" not in text and "更可能是起因" not in text


def test_writing_asks_for_both_times_when_the_sides_disagree():
    ledger, _state = _load(SLOT)
    mark = {**ledger.inspect, "onset": "库内约从 2026-12-26 07:50:00 开始，平台监控约从 2026-12-26 07:07:00 开始，"
                                       "突增，库内和平台的起点对不上:库内 …,平台 …"}
    from dataclasses import replace
    lines = inspect_writing.instructions(replace(ledger, inspect=mark), None)
    assert any("两个时刻都写上" in line for line in lines)
