"""必查回包超长时先截逐会话明细,各维度概况与聚合行留下(v1.7.8,common/triage/must_check_run.py)。

1.7.7 的事务中空闲必查(record -- gaussdb-health --include overview,conn,xact)记下 23 条(E9–E31):
回显先列按语句归并的 7 行,再列逐 pid 的事务中空闲明细;连接构成的两条概况(E30「order-svc 171 条…最晚一条
17 秒前建立」、E31 按应用合计)因回显条数上限没列出,只在「其余 10 条也已记入台账」里带过,而这一行又被 2400 字的
整行截断截掉了,模型拿到的必查回包里没有连接构成,正文漏了 171 条连接与新建连接还在涨。
夹具是现场台账 E9–E31 原样(tests/fixtures/v177/r15_wl/wl03l0_health_record_items.json),回显用 skillrec.summary_lines
按现场参数重建(wl03l0_health_record_echo.txt,与现场首诊回包里截断前的部分逐字相同)。
"""
import json
import pathlib
import re

from common.evidence.ledger import EvidenceItem, EvidenceLedger
from common.triage import must_check
from common.triage import must_check_run as run

FIX = pathlib.Path(__file__).resolve().parent / "fixtures" / "v177" / "r15_wl"
ECHO = (FIX / "wl03l0_health_record_echo.txt").read_text(encoding="utf-8")
ITEMS = tuple(EvidenceItem.from_dict(d) for d in
              json.loads((FIX / "wl03l0_health_record_items.json").read_text(encoding="utf-8"))["items"])
CHECK = must_check.Check("idle_txn", "事务中空闲会话按语句的分组", must_check.IDLE_ARGV)


class Fake:
    def __init__(self, out=ECHO, items=ITEMS):
        self.out, self.items = out, items

    def collect(self, argv, budget_s, cap):
        print(self.out, end="")
        return 0

    def runner(self, **extra):
        return run.Runner(collect=self.collect, search=lambda need, cap, draft="": {}, plan_branch=lambda sid, cap: (0, ""),
                          render_left=lambda: 150.0, env={}, **extra)


def _ids(text):
    return [line.split("]", 1)[0][3:] for line in text.split("\n") if line.startswith("- [E")]


def _hidden(text):
    """「其余 N 条」那一行的条数与查看命令的编号范围里没有列出的编号。"""
    m = re.search(r"（其余 (\d+) 条也已记入台账.*--ids E(\d+)-E(\d+) 查）", text)
    listed = {int(e[1:]) for e in _ids(text)}
    return int(m.group(1)), [n for n in range(int(m.group(2)), int(m.group(3)) + 1) if n not in listed]


def test_connection_overviews_reach_the_reply_and_per_session_rows_are_cut_first():
    text = Fake().runner(ledger_items=lambda: ITEMS).run([CHECK]).text
    assert "[E30]" in text and "order-svc 171 条" in text and "最晚一条 17 秒前建立" in text, text
    assert "[E31]" in text and "全部客户端连接 491 条" in text, text
    ids = _ids(text)
    assert all(e in ids for e in ("E23", "E24", "E27", "E22")), "按语句归并的行与明细截断说明照旧留下"
    kept_pid = [e for e in ("E9", "E10", "E11", "E12", "E13") if e in ids]
    assert kept_pid != ["E9", "E10", "E11", "E12", "E13"], "超长时先截逐会话明细"
    assert kept_pid == ["E9", "E10", "E11", "E12", "E13"][:len(kept_pid)], "截掉的是靠后的那几条"
    count, hidden = _hidden(text)
    assert count == len(hidden) and 9 in hidden, "去掉的逐会话明细并进「其余 N 条」,查看命令的编号范围覆盖它们"
    assert len(text) <= len(run.HEAD) + run.MAX_OUTPUT_CHARS + 2, len(text)


def test_aggregate_lines_already_in_the_echo_survive_a_cut_that_falls_after_the_session_rows():
    """回显本身已列出概况行、排在逐会话明细之后:超长时同样先截明细,概况行不丢(不需要台账)。"""
    overview = "\n".join("- [%s] %s" % (it.id, it.summary[:160]) for it in ITEMS if it.id in ("E30", "E31"))
    body = ECHO.replace("（其余 10 条", overview + "\n（其余 8 条", 1)
    out = run.clip(body)
    assert "[E30]" in out and "[E31]" in out and "order-svc 171 条" in out, out
    assert len(out) <= run.MAX_OUTPUT_CHARS, len(out)
    assert "[E23]" in out and "[E13]" not in out, out
    assert _hidden(out)[0] == len(_hidden(out)[1]), out


def test_overviews_from_the_ledger_are_only_added_once_and_the_hidden_count_follows():
    text = Fake().runner(ledger_items=lambda: ITEMS).run([CHECK]).text
    assert text.count("[E30]") == 1 and text.count("[E20]") == 1, text
    count, hidden = _hidden(text)
    assert count == len(hidden), "补列了概况行、去掉了明细后,其余条数按实际没列出的算"


def test_rows_without_a_more_line_leave_a_note_in_place():
    rows = "".join("- [E%d] 此刻，Long & Idle Transactions：%d 的 pid %d idle in transaction = %ds\n"
                   % (i, 139000000 + i, 139000000 + i, 9000 - i) for i in range(1, 40))
    body = "- [E40] 此刻，Connections 概况：共 500，order-svc 171 条\n" + rows
    out = run.clip(body.rstrip("\n"))
    assert out.startswith("- [E40]") and len(out) <= run.MAX_OUTPUT_CHARS, out
    note = [line for line in out.split("\n") if line.startswith("（另有")]
    assert len(note) == 1 and "diagnose.py detail" in note[0] and "E39" in note[0], out
    assert out.split("\n")[-1] == note[0] and "[E1]" in out


def test_plain_reading_rows_without_overviews_are_cut_exactly_as_before():
    body = "".join("- [E%d] 某对象的读数 = %d\n" % (i, i) for i in range(400)).rstrip("\n")
    assert run.clip(body).endswith(run.CUT_NOTE)


def test_short_record_output_is_left_alone():
    short = "已记入台账 1 条（E13），来源 gaussdb-health：\n- [E13] x = 1\n"
    text = Fake(out=short).runner(ledger_items=lambda: ITEMS).run([CHECK]).text
    assert text == run.HEAD + "\n$ record -- gaussdb-health --include overview,conn,xact\n" + short.rstrip("\n") + "\n"


def test_triage_hands_the_current_ledger_items_to_the_must_check_runner(tmp_path, monkeypatch):
    """diagnose.py 的必查接线把当前台账的条目交给 Runner(record 之后台账已更新,补列概况读的是更新后的)。"""
    from test_triage_detail_units import diagnose_cli

    monkeypatch.setenv("GSDB_HOME", str(tmp_path))
    monkeypatch.setenv("GSDB_KB_DIR", str(tmp_path / "no-kb"))
    cli, seen = diagnose_cli(), {}

    class Spy:
        def __init__(self, **kw):
            seen.update(kw)

        def run(self, checks):
            return run.Outcome("")

    monkeypatch.setattr(cli.tmc_run, "Runner", Spy)
    ledger = EvidenceLedger.from_dict(json.loads((FIX / "wl03l0_health_record_items.json").read_text(encoding="utf-8")))
    cli._run_must_checks([], ledger, str(tmp_path / "L.json"), "h1")
    assert tuple(seen["ledger_items"]()) == ledger.items
