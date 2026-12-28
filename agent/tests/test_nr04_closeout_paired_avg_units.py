"""截止收尾稿把同一语句前后两次时段平均耗时并成一句(v1.7.7 第 14 轮 NR-04)。

现场:h-v177-quality14-legacy/H-NR-04__tvH8XZQ。到截止线由插件调 deferred.py --ledger 出收尾稿,closing_facts.select_facts
对同一语句 2650917384 的两次 Top SQL 时段增量各出一句:「截至 2026-12-25 10:21:11 的时段平均耗时 6.65 ms」排第一、
「截至 2026-12-24 11:04:18 的时段平均耗时 2.42 ms」排第四,中间隔着函数易变性和参数变化两句,读的人对不上今天和昨天同一时间,
回答也没写成对比。1.7.6 六次全挂同一条。

改法(通用机制,只改截止收尾):同一对象的同一个时段平均耗时有不同时间的两份以上实测时,最早一份和最新一份并成一句
「从 A ms（截至 T1）升到 / 降到 B ms（截至 T2）」,两份的证据编号都留着(审计照记)。正常写作素材仍逐条带各自编号,不并。

夹具(tests/fixtures/v177/nr04/tvH8XZQ_ledger_closeout.json):现场 131 条读数只留收尾稿用到的 E10、E44、E75、E104,
另留语句 2240718853 的两份同值读数 E22、E110(不是所问函数所在的语句,不进收尾稿);去掉时间线、先例、白名单发现。
"""
import json
import os
import pathlib
import re
import shutil
import subprocess
import sys

from common.evidence import closing_facts
from common.evidence.ledger import load_ledger
from common.evidence.renderer import render_degraded_inconclusive

FIX = pathlib.Path(__file__).resolve().parent / "fixtures" / "v177" / "nr04" / "tvH8XZQ_ledger_closeout.json"
DEFERRED = pathlib.Path(__file__).resolve().parents[1] / "common" / "evidence" / "deferred.py"
NEAR = re.compile(r"2\.42\s*ms[^。\n]{0,40}?6\.65|6\.65\s*ms[^。\n]{0,40}?2\.42")


def _conclusion(text):
    return text.split("**下一步**", 1)[0]


def test_closeout_puts_yesterday_and_today_of_the_same_statement_in_one_sentence():
    text = render_degraded_inconclusive(load_ledger(str(FIX)))
    assert NEAR.search(text), _conclusion(text)
    sentence = next(s for s in _conclusion(text).split("。") if "6.65" in s)
    assert "2650917384" in sentence and "升到" in sentence and "2026-12-24 11:04:18" in sentence \
        and "2026-12-25 10:21:11" in sentence, sentence
    assert _conclusion(text).count("时段平均耗时") == 1, "两份读数不再各占一句(缺口里点名该语句不算)"
    for kept in ("mch.f_split_part_n", "instr_unique_sql_track_type 从 top 变为 all"):
        assert kept in text, "其余读数照旧"


def test_closeout_audit_still_lists_both_readings(monkeypatch):
    seen = []
    monkeypatch.setattr(sys, "audit", lambda event, *args: seen.append((event, args)))
    render_degraded_inconclusive(load_ledger(str(FIX)))
    ids = next(args[1] for event, args in seen if event == "gsdb.answer.facts" and args[0] == "degraded")
    assert {"E10", "E104"} <= set(ids), ids


def test_runtime_closeout_command_on_the_site_ledger_pairs_the_readings(tmp_path):
    ledger = tmp_path / "evidence" / "10.0.0.9__coredb" / FIX.name
    ledger.parent.mkdir(parents=True)
    shutil.copy(FIX, ledger)
    done = subprocess.run([sys.executable, "-I", str(DEFERRED), "--ledger", str(ledger), "--reason", "采集时间已到"],
                          env=dict(os.environ, GSDB_HOME=str(tmp_path)), text=True, capture_output=True, timeout=60)
    assert done.returncode == 0, done.stderr
    assert NEAR.search(json.loads(done.stdout)["markdown"]), done.stdout


def test_writing_material_keeps_each_reading_with_its_own_id():
    facts = closing_facts.select_facts(load_ledger(str(FIX)))
    texts = {f.id: f.text for f in facts}
    assert "6.65 ms" in texts["E10"] and "2.42 ms" in texts["E104"] and "2.42" not in texts["E10"]
    assert all(not f.also for f in facts)


def test_pairing_reads_the_direction_from_the_ledger_values():
    ledger = load_ledger(str(FIX))
    items = [it if it.id != "E104" else type(it)(**{**it.__dict__, "value": 9.1}) for it in ledger.items]
    text = render_degraded_inconclusive(type(ledger)(**{**ledger.__dict__, "items": items}))
    assert "从 9.1 ms（截至 2026-12-24 11:04:18）降到 6.65 ms" in text, _conclusion(text)
