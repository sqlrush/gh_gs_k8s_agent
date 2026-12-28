"""收尾稿写白名单外键对照行时,主语用这一行自己的子表与约束名(v1.7.7 第 14 轮 WLC-06-gold)。

现场:h-v177-quality14-legacy/H-WLC-06-gold__tudoS4y(删父表 acct.t_customer 慢)。白名单 #8021 逐行读数的对象是
[「conname=…，child_schema=acct，child_table=t_invoice」, 「acct.t_invoice」, 「acct.t_customer」](最后一个是条目参数补的
父表),degraded._row_reading 取最后一个具名对象当主语,收尾稿两条线索都写成「acct.t_customer 的 fk_column 为 cust_id、
has_leading_index 为 f（否）」,缺前导索引的 t_invoice / t_payment 和约束名全丢了。

改法(通用机制):具名对象里优先取这一行自己的对象(表名出现在行的「列=值」里),参数补的对象只在行里认不出时用;
行里有约束名 conname 时接在主语后面(有 child_table 的是外键,否则写约束)。

夹具(tests/fixtures/v177/wlc06/tudoS4y_ledger.json):现场台账 10 条读数原样,去掉时间线、先例与详情文件路径。
复现按现场第 4 步 render 的提交:引用 E1、E6–E10,根因对象 acct.t_invoice、acct.t_payment,证据门卡在知识库(gate4)。
"""
import pathlib
from types import SimpleNamespace

from common.evidence import degraded
from common.evidence.gate import GateViolation
from common.evidence.ledger import load_ledger
from common.evidence.renderer import render_degraded_inconclusive

FIX = pathlib.Path(__file__).resolve().parent / "fixtures" / "v177" / "wlc06" / "tudoS4y_ledger.json"
KB = (GateViolation("kb_adoption", "gate4.precedent_not_adopted", ""),
      GateViolation("kb_adoption", "gate4.rule_not_followed", ""))


def test_closeout_names_the_child_tables_and_constraints_missing_a_leading_index():
    text = render_degraded_inconclusive(load_ledger(str(FIX)), KB, cited=["E1", "E6", "E7", "E8", "E9", "E10"],
                                        primary=("acct.t_invoice", "acct.t_payment"))
    for name in ("fk_inv_c03", "t_invoice", "fk_pay_c02", "t_payment"):
        assert name in text, (name, text)
    assert "acct.t_customer 的 fk_column" not in text, text


def _row(objects, value):
    return SimpleNamespace(objects=objects, value=value)


def test_row_subject_prefers_the_rows_own_object_over_the_parameter_one():
    fk = _row(("conname=fk_inv_c03，child_schema=acct，child_table=t_invoice", "acct.t_invoice", "acct.t_customer"),
              "conname=fk_inv_c03，child_schema=acct，child_table=t_invoice，fk_column=cust_id，has_leading_index=f（否）")
    assert degraded._row_reading(fk) == ("acct.t_invoice 外键 fk_inv_c03", "fk_column 为 cust_id、has_leading_index 为 f（否）")
    check = _row(("conname=ck_amt，schemaname=acct，tablename=t_pay", "acct.t_pay"), "conname=ck_amt，schemaname=acct，"
                 "tablename=t_pay，convalidated=f（否）")
    assert degraded._row_reading(check)[0] == "acct.t_pay 约束 ck_amt"
    plain = _row(("schemaname=acct，relname=t_trade", "acct.t_trade"), "schemaname=acct，relname=t_trade，n_dead_tup=12")
    assert degraded._row_reading(plain) == ("acct.t_trade", "n_dead_tup 为 12")
    other = _row(("datname=coredb", "acct.t_customer"), "datname=coredb，datconnlimit=300")
    assert degraded._row_reading(other)[0] == "acct.t_customer", "行里认不出时照旧用最后一个具名对象"
