"""素材与固定句里不看事实就写的说法(v1.7.8:stopgap、persistent_state、relayed_facts、wl_proposals、running_sql、
index_order)。只改给用户看的措辞,不动证据门判定。

现场(1.7.7 回答原文):
  · 止血段在没有任何变更的「等阻塞源事务正常收尾」后面也写「一般无需回退」;取消排队 DDL、推迟维护也补这半句;
  · 持久状态已确认的写作要求让正文「另起一句写明『形成时刻待核』」,用户没问起始时间也照写;
  · 素材小标题「本轮其他技能查到的关键事实（提交者转述，没有逐条核对）」被抄进正文;
  · 白名单兜底「已按规定提交白名单申请；导入白名单后再问同一问题即可补上这项证据」;
  · 长语句取消的复验写「语句结束后它的临时文件随即释放」、风险写「改成分批后在低峰重跑」,台账里没有落盘读数也照写;
  · 外键列序核对在索引定义已给出子表模式(与父表同一模式)时仍写「（按同名表比较，子表模式待核实）」。
照旧:真有不可撤销的步骤照写不可撤销;落盘读数在时照写临时文件与分批;子表模式确实不明、有歧义时照写待核实。"""
from types import SimpleNamespace

from common.evidence import persistent_state, relayed_facts, wl_proposals
from common.evidence.ledger import EvidenceItem
from common.skillrecord import whitelist
from common.triage import running_sql, stopgap

NO_UNDO = "一般无需回退"


# ---------------------------------------------------------------- 止血段的回退句

def _paragraph(kind, text, fallback=None):
    row = {"action": {"text": text, "approval": "需要且待审批", "verify": "复查等锁会话数回落", "risk_reason": ""}}
    if fallback:
        row["manual_fallback"] = fallback
    ledger = SimpleNamespace(items=())
    return stopgap.paragraph((row, SimpleNamespace(), kind), ledger, lambda x: str(x))


END = {"condition": "联系不上应用方", "executor": "DBA", "operation": "人工结束该会话", "consequence": "未提交的改动会回滚",
       "approval": "须取得针对该会话的审批"}


def test_waiting_for_a_transaction_has_no_rollback_sentence():
    para = _paragraph("blocker_active", "请应用负责人等阻塞源会话 812 的事务正常收尾")
    assert NO_UNDO not in para and "回退" not in para
    ended = _paragraph("blocker_active", "请应用负责人等阻塞源会话 812 的事务正常收尾", END)
    assert NO_UNDO not in ended and "结束会话一经执行不可撤销" in ended, "照旧:有结束会话的后备时照写不可撤销"


def test_cancelling_a_queued_ddl_or_postponing_maintenance_drops_the_boilerplate():
    for kind in ("vacuum", stopgap.QUEUED_DDL):
        para = _paragraph(kind, "由 DBA 取消排在持锁会话后面的 ALTER TABLE")
        assert NO_UNDO not in para and "重做即可" in para, kind


def test_irreversible_steps_still_say_so():
    assert "不可撤销" in _paragraph("blocker", "请应用负责人提交或回滚会话 812 的事务")
    assert "不可撤销" in _paragraph("memory", "请应用负责人确认可中断后取消会话 812 的语句")
    assert not [k for k in stopgap.KINDS.values() if NO_UNDO in k.undo + k.undo_ended]


# ---------------------------------------------------------------- 持久状态的写作要求

def test_persistent_state_rule_does_not_ask_for_a_pending_onset_sentence():
    rule = persistent_state.WRITING_RULE
    assert "形成时刻待核" not in rule and "另起一句" not in rule
    assert "不因此把结论写成未确证" in rule and "用户问到" in rule, "照旧:不因形成时刻没取到把结论写成未确证"


# ---------------------------------------------------------------- 素材小标题与白名单兜底

def test_relayed_facts_heading_has_no_unchecked_note():
    assert "没有逐条核对" not in relayed_facts.HEADING and relayed_facts.HEADING.startswith("### 本轮其他技能查到的关键事实")
    assert "不能单凭它们下根因结论" in relayed_facts.FACTS_RULE, "照旧:写作要求仍不许单凭转述下结论"


def test_whitelist_fallback_note_is_one_plain_sentence():
    note = wl_proposals.FALLBACK_NOTE
    assert "按规定" not in note and note.count("。") == 1
    assert "已提交白名单申请" in note and "导入后" in note


# ---------------------------------------------------------------- 长语句取消的复验与风险

def _running(query, waits="DataFileRead 3 次"):
    summary = "会话 pid=9（app-r）的语句已执行 900 秒，等待 %s，语句 %s" % (waits, query)
    return EvidenceItem("E1", running_sql.SOURCE, summary, objects=("9", "5"))


def test_temp_files_and_batching_only_with_a_spill_reading():
    plain = _running("SELECT * FROM s3.t_h WHERE k > 1")
    assert "临时文件" not in running_sql.cancel_verify(plain)
    assert "分批" not in running_sql.cancel_risk(plain) and "只读" in running_sql.cancel_risk(plain)
    spill = _running("SELECT * FROM s3.t_h ORDER BY k", "BufFileWrite 3 次；BufFileWrite 是读写临时文件（排序 / 哈希落盘）")
    assert "临时文件随即释放" in running_sql.cancel_verify(spill), "照旧:有落盘读数时写临时文件随语句结束释放"
    assert "改成分批后在低峰重跑" in running_sql.cancel_risk(spill)
    assert running_sql.cancel_verify(_running("UPDATE s3.t_h SET v = 1", "BufFileWrite 3 次")) == running_sql.CANCEL_VERIFY


# ---------------------------------------------------------------- 外键列序核对的子表模式

COLUMNS = ["obj_type", "object_name", "table_name", "definition"]
FK = ["fk", "fk_ord_c01", "t_order", "FOREIGN KEY (cust_id) REFERENCES acct.t_customer(cust_id)"]
IX = ["index", "ix_ord_cust_time", "t_order", "CREATE INDEX ix_ord_cust_time ON acct.t_order USING btree (cust_id, created_at)"]


def _order(rows):
    found = whitelist.convert(dict(entry={"id": 8021, "name": "fk"}, columns=COLUMNS, rows=rows, row_count=len(rows)))
    return [it["summary"] for it in found if it["metric"] == "外键列序对照"]


def test_child_schema_given_by_the_index_definition_is_not_pending():
    text, = _order([FK, IX])
    assert "子表模式待核实" not in text and "acct.t_order.fk_ord_c01" in text and "前导匹配" in text


def test_child_schema_still_pending_when_unknown_or_different():
    """照旧:没有索引定义、索引在别的模式、同名表在两个模式时照写待核实或歧义。"""
    alone, = _order([FK, ["index", "ix_other", "t_other", "CREATE INDEX ix_other ON acct.t_other (a)"]])
    assert "子表模式待核实" in alone
    other, = _order([FK, [*IX[:3], IX[3].replace("acct.", "hist.")]])
    assert "子表模式待核实" in other
    both, = _order([FK, IX, ["index", "ix_hist", "t_order", "CREATE INDEX ix_hist ON hist.t_order (cust_id)"]])
    assert "模式歧义" in both
