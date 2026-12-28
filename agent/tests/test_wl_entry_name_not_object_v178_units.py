"""证据门：根因说法里写出所引白名单取数的条目名（「白名单条目 #8021（ext.seq_order_id_a1b2c3）」）不算没依据的对象（v1.7.8）。

现场：序列落后于表内最大键值，判断引了白名单条目的实测，机理里顺带写了条目名；对象核对把条目名当成「模式.对象」，
报 gate2.unsupported_object，截止前的收口挽救不了这一类，整份降级成「当前还不能确定根因」。
条目名记在白名单取数实测的 category 里（「白名单条目 #<编号> <条目名>」，common/skillrecord/whitelist.py）。

守这几条：
  · 所引实测自己的条目名不算外来对象；
  · 没被引用的条目的名字照旧算外来对象（只认所引那几条）；
  · 真没依据的库对象照旧退回，大小写不同也认同一个条目名。
"""
from common.evidence import grounding
from common.evidence.ledger import EvidenceItem

AT = "2026-12-27 09:20:29"
ENTRY = "ext.seq_order_id_a1b2c3"


def _seq(eid: str = "E2", name: str = ENTRY) -> EvidenceItem:
    return EvidenceItem(eid, "record:gaussdb-whitelist run",
                        "此刻，条目 #8021：app.seq_order_id、app.t_order 的 last_value = 118003"
                        "（整行：last_value=118003，increment_by=1，max_id=120500）",
                        category="白名单条目 #8021 " + name, metric="last_value", value=118003,
                        objects=("app.seq_order_id", "app.t_order"), ts=AT)


def test_cited_entry_name_is_not_a_foreign_object():
    text = "白名单条目 #8021（%s）实测显示序列 app.seq_order_id 当前 last_value 为 118003" % ENTRY
    assert grounding._named_facts(text, [_seq()]) == ""


def test_entry_name_matches_case_insensitively():
    text = "条目 #8021（%s）取到 app.seq_order_id 的 last_value 为 118003" % ENTRY.upper()
    assert grounding._named_facts(text, [_seq()]) == ""


def test_entry_name_of_an_uncited_row_is_still_foreign():
    text = "白名单条目 #8022（ext.other_entry_d4e5f6）实测显示 app.seq_order_id 当前 last_value 为 118003"
    assert grounding._named_facts(text, [_seq()]).lower() == "ext.other_entry_d4e5f6"


def test_unsupported_table_is_still_flagged():
    text = "白名单条目 #8021（%s）实测显示 app.t_invoice 的序列也落后" % ENTRY
    assert grounding._named_facts(text, [_seq()]).lower() == "app.t_invoice"
