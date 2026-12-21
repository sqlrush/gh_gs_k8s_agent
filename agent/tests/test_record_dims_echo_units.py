"""record 一次点名几个维度时的回显与单次上限(common/evidence/skillrec.record / summary_lines)。

回执只列前 MAX_ECHO 行;原先点名维度的条目(连同它的发现)整块排在前面,点了三维时第一维的十条发现就把回显占满,
后面的维一行读数都看不到;单次 MAX_ITEMS 条的上限也是发现优先,点名维度的逐行读数可能根本没记上。钉住:
  1. 回显:点名维度的读数排在发现之前,按 --dims 写的先后;MAX_ECHO 行各维均分、余数给靠前的维,
     某维用不完的让给别的维;名额不够时先列逐行读数再列概况;点名维度的发现不占这份名额;
  2. 上限:截断时先保点名维度的读数(同样各维均分,明细截断说明优先),剩下的名额再按严重度保发现;
  3. 没点名(或只写「*」)时记什么、怎么排、回显什么都和原来一样;只点一个维度时与原来一样先列它的概况与逐行读数。
"""
import pathlib
import re

import pytest

from common import skillrecord
from common.evidence import skillrec
from common.evidence.ledger import EvidenceLedger
from common.skillrecord import base as rb

ECHO = skillrec.MAX_ECHO


def _ledger():
    return EvidenceLedger(ledger_id="L1", instance_key="k", env_summary="测试实例", query_text="连接越来越多",
                          eval_window={"begin": "now", "end": "now", "mode": "now"})


def _row(category, metric, value, severity=0, objects=("实例",)):
    return {"source": "gaussdb-health", "category": category, "metric": metric, "value": value,
            "objects": list(objects), "summary": "此刻，%s：%s 的 %s = %s" % (category, objects[0], metric, value),
            "severity": severity}


def _dim(name, n_rows, cut=False):
    """一维:概况一条 + n_rows 条逐行读数(+ 明细截断说明)。"""
    head = [_row(name, rb.HEADLINE_METRIC, "%s 概况" % name)]
    rows = [_row(name, "读数", i, objects=("%s-%d" % (name, i),)) for i in range(n_rows)]
    note = [dict(_row(name, rb.CUT_METRIC, "明细只列前 %d 条" % n_rows), confirmed=False)] if cut else []
    return head + rows + note


def _findings(name, n, severity=2):
    return [_row(name, "发现", 9000 + i, severity=severity, objects=("pid-%d" % i,)) for i in range(n)]


def _record(rows, dims=()):
    cmd = skillrec.parse_command(["gaussdb-health"], ["gaussdb-health"])
    rec = skillrec.record(_ledger(), cmd, {}, lambda skill, payload, **kw: [dict(r) for r in rows], dims=dims)
    return rec, cmd


def _echoed(rec, cmd, named=()):
    return [line for line in skillrec.summary_lines(rec, cmd, named=named) if line.startswith("- [E")]


def _cats(lines, names):
    """每行回显属于哪一维(按维度名认;都不是记 None)。"""
    return [next((n for n in names if "，%s：" % n in line or "，%s 概况" % n in line), None) for line in lines]


def _old_kept(rows):
    ordered = sorted(enumerate(rows), key=lambda kv: (-int(kv[1].get("severity") or 0), kv[0]))
    return [raw for _, raw in ordered[:skillrec.MAX_ITEMS]]


# ---------------------------------------------------------------- 名额怎么分
@pytest.mark.parametrize("sizes, cap, want", [
    ((20, 20, 20), 12, (4, 4, 4)),
    ((20, 20), 12, (6, 6)),
    ((5, 5, 5, 5, 5), 12, (3, 3, 2, 2, 2)),             # 余数给靠前的
    ((1, 20, 20), 12, (1, 6, 5)),                       # 用不完的让给后面的维
    ((2, 3), 12, (2, 3)),
    ((25, 25), 40, (20, 20)),
    ((), 12, ()),
])
def test_shares_split_evenly_front_first_and_pass_on_what_is_unused(sizes, cap, want):
    assert skillrec._shares(sizes, cap) == want


# ---------------------------------------------------------------- 回显
def test_one_named_dimension_lists_headline_and_rows_before_the_findings():
    rows = _findings("Long & Idle Transactions", ECHO + 2) + _dim("Connections by App", 3) \
        + _findings("Connections by App", 1, severity=3)
    rec, cmd = _record(rows, dims=["Connections by App"])
    echoed = _echoed(rec, cmd, named=["Connections by App"])
    assert "Connections by App 概况" in echoed[0]
    assert ["Connections by App-%d" % i in echoed[i + 1] for i in range(3)] == [True] * 3
    assert "发现" in echoed[4] and "= 9000" in echoed[4], "点名维度的发现不占名额,按严重度排在读数之后"
    assert len(echoed) == ECHO


def test_several_named_dimensions_share_the_echo_in_the_order_written():
    names = ["Idle-in-Transaction by Statement", "Long & Idle Transactions", "Connections by App"]
    rows = _findings("Long & Idle Transactions", 10, severity=3) + _dim(names[1], 10, cut=True) \
        + _dim(names[0], 6) + _dim(names[2], 9)
    rec, cmd = _record(rows, dims=names)
    echoed = _echoed(rec, cmd, named=names)
    head = echoed[:ECHO]
    assert _cats(head, names) == [names[0]] * 4 + [names[1]] * 4 + [names[2]] * 4
    assert all("= 9" not in l or "发现" not in l for l in head), "发现排在点名维度的读数之后"
    assert "%s-0 的 读数 = 0" % names[0] in head[0], "名额不够时先列逐行读数,概况让位"
    assert sum(rb.CUT_METRIC in l for l in echoed) == 1 and echoed[-1].endswith(skillrec.NOTE_TAG), "截断说明照旧总回显"
    reordered = _cats(_echoed(rec, cmd, named=list(reversed(names)))[:ECHO], names)
    assert reordered == [names[2]] * 4 + [names[1]] * 4 + [names[0]] * 4


def test_a_small_named_dimension_passes_its_share_on():
    names = ["A dim", "B dim", "C dim"]
    rows = _findings("Other", 20) + _dim("A dim", 0) + _dim("B dim", 20) + _dim("C dim", 20)
    rec, cmd = _record(rows, dims=names)
    head = _echoed(rec, cmd, named=names)[:ECHO]
    assert _cats(head, names) == ["A dim"] + ["B dim"] * 6 + ["C dim"] * 5
    assert "A dim 概况" in head[0]


def test_named_dimensions_with_few_rows_leave_the_rest_of_the_echo_to_findings():
    names = ["A dim", "B dim"]
    rows = _findings("Other", 20) + _dim("A dim", 2) + _dim("B dim", 2)
    rec, cmd = _record(rows, dims=names)
    head = _echoed(rec, cmd, named=names)[:ECHO]
    assert _cats(head[:6], names) == ["A dim"] * 3 + ["B dim"] * 3
    assert all("发现" in l for l in head[6:]) and len(head) == ECHO


@pytest.mark.parametrize("named", [(), ("*",)])
def test_without_named_dimensions_nothing_changes(named):
    rows = _findings("Long & Idle Transactions", ECHO + 2) + _dim("Connections by App", 3) \
        + _findings("Other", 3, severity=3) + _dim("Overview", 30)
    rec, cmd = _record(rows, dims=list(named))
    assert [it.summary for it in rec.added] == [r["summary"] for r in _old_kept(rows)]
    assert rec.dropped == len(rows) - skillrec.MAX_ITEMS
    echoed = _echoed(rec, cmd, named=named)
    assert [l.split("] ", 1)[1] for l in echoed[:ECHO]] == [skillrec._clip(it.summary) for it in rec.added[:ECHO]]


# ---------------------------------------------------------------- 单次上限
def test_the_item_cap_keeps_named_readings_first_then_findings_by_severity():
    names = ["A dim", "B dim"]
    rows = _findings("Other", 20, severity=2) + _findings("Other", 15, severity=3) \
        + _dim("A dim", 4) + _dim("B dim", 4)
    rec, cmd = _record(rows, dims=names)
    kept = [it.summary for it in rec.added]
    assert len(kept) == skillrec.MAX_ITEMS and rec.dropped == len(rows) - skillrec.MAX_ITEMS
    assert sum(("A dim" in s or "B dim" in s) for s in kept) == 10, "点名维度的读数全部记上"
    assert sum("= 9" in s for s in kept) == 30 and rec.severities[:15] == (3,) * 15, "剩下的名额按严重度给发现"
    assert rec.severities[15:30] == (2,) * 15 and rec.severities[30:] == (0,) * 10, "台账里的先后照旧:发现在前"


def test_the_item_cap_is_split_between_named_dimensions_and_keeps_the_cut_note():
    names = ["A dim", "B dim"]
    rows = _findings("Other", 10, severity=3) + _dim("A dim", 30, cut=True) + _dim("B dim", 30)
    rec, cmd = _record(rows, dims=names)
    kept = [it for it in rec.added]
    assert sum(it.category == "A dim" for it in kept) == 20 and sum(it.category == "B dim" for it in kept) == 20
    assert not [it for it in kept if it.category == "Other"], "点名维度的读数占满上限时发现让位"
    assert [it.metric for it in kept if it.category == "A dim"].count(rb.CUT_METRIC) == 1, "截断说明优先保住"
    lines = skillrec.summary_lines(rec, cmd, named=names)
    assert "（另有 %d 条超出单次上限 %d 条没有记）" % (len(rows) - 40, 40) in lines


# ---------------------------------------------------------------- 真实转换规则:点三个维度时每一维都有逐行读数
RECEIPT_ROW = re.compile(r"Idle-in-Transaction by Statement：([^\n]*?) 的 会话数 = (\d+)")
STMT_A = "UPDATE app_s.t_x SET status = $1, flag_y = $2, upd_time = now() WHERE id = $3"
STMT_B = "SELECT id, status, amount FROM app_s.t_x WHERE id = $1"


def _health_payload():
    xact_rows = [[str(7000 + i), "u1", "idle in transaction", str(9000 - i * 100), STMT_B] for i in range(10)]
    dims = [
        {"dimension": "Overview", "headline": "连接 500/1000", "headers": ["指标", "值"], "rows": [["连接", "500/1000"]]},
        {"dimension": "Long & Idle Transactions", "headline": "XACT_IDLE pid 7000 9000s",
         "headers": ["pid", "user", "state", "时长(s)", "query"], "rows": xact_rows,
         "cut": {"shown": 10, "total": 91, "what": "事务中空闲会话", "see": "Idle-in-Transaction by Statement"}},
        {"dimension": "Idle-in-Transaction by Statement", "headline": "事务中空闲会话共 91 个，按语句归并 2 类",
         "headers": ["语句", "会话数", "最长空闲(s)", "用户", "最早一条事务开始于", "最近一条事务开始于", "近10分钟新开"],
         "rows": [[STMT_A, "79", "2400", "u1", "40 分钟前", "30 秒前", "20"],
                  [STMT_B, "12", "9000", "u1", "2.5 小时前", "2.1 小时前", "0"]]},
        {"dimension": "Connections by App", "headline": "全部客户端连接 491 条",
         "headers": ["应用", "连接数", "其中空闲", "客户端地址数", "最早一条已连多久", "最晚一条多久前建立"],
         "rows": [["app-a", "171", "79", "10", "9 天", "13 秒"], ["app-b", "160", "142", "10", "9 天", "3 天"],
                  ["app-c", "120", "103", "8", "9 天", "3 天"]]},
    ]
    findings = [{"dimension": "Long & Idle Transactions", "code": "XACT_IDLE", "severity": 3,
                 "metric": "pid %s idle in transaction" % r[0], "value": "%ss" % r[3], "threshold": ">30m0s",
                 "evidence": "pg_stat_activity"} for r in xact_rows]
    findings += [{"dimension": "Connections", "code": "ACTIVE_HIGH", "severity": 2, "metric": "活跃会话数",
                  "value": 51, "threshold": ">50", "evidence": "pg_stat_activity"}]
    return {"checked_at": "2026-12-01 10:00:00", "mode": "now", "dims": dims, "findings": findings}


def test_three_named_dimensions_each_get_row_readings_in_the_receipt():
    names = ["Idle-in-Transaction by Statement", "Long & Idle Transactions", "Connections by App"]
    cmd = skillrec.parse_command(["gaussdb-health"], skillrecord.supported())
    rec = skillrec.record(_ledger(), cmd, _health_payload(), skillrecord.convert, dims=names)
    text = "\n".join(skillrec.summary_lines(rec, cmd, named=names))
    assert RECEIPT_ROW.findall(text) == [(STMT_A, "79"), (STMT_B, "12")], "每维 4 行,先列逐行读数:两类语句的会话数都在"
    assert "flag_y" in text
    assert "Long & Idle Transactions：7000 的 时长(s) = 9000" in text and "Connections by App：app-a 的 连接数 = 171" in text
    assert "发现 XACT_IDLE" not in "\n".join(text.splitlines()[1:ECHO + 1]), "十条发现不再占满回显"
    two = names[:2]
    rec2 = skillrec.record(_ledger(), cmd, _health_payload(), skillrecord.convert, dims=two)
    text2 = "\n".join(skillrec.summary_lines(rec2, cmd, named=two))
    assert RECEIPT_ROW.findall(text2) == [(STMT_A, "79"), (STMT_B, "12")]


def test_grouped_idle_count_receipt_keeps_the_standard_dimension_object_column_form():
    """记账回执是对外的统一格式「维：对象 的 列 = N」(base._summary),下游按它解析、一级替代也靠它判定;
    事务中空闲按语句归并的会话数那一行也一样,不换成别的句式。"""
    names = ["Idle-in-Transaction by Statement"]
    cmd = skillrec.parse_command(["gaussdb-health"], skillrecord.supported())
    rec = skillrec.record(_ledger(), cmd, _health_payload(), skillrecord.convert, dims=names)
    text = "\n".join(skillrec.summary_lines(rec, cmd, named=names))
    standard = re.compile(r"Idle-in-Transaction by Statement：[^\n]+? 的 会话数 = \d+")
    assert len(standard.findall(text)) == 2, text
    assert "这类会话有" not in text
