"""写作素材里「对象=」后面的「列=值」写成中文说法(v1.7.3,common/evidence/degraded.py plain_object、renderer.py)。

rc10:白名单读数的对象是行键原文「datname=coredb」,素材写「对象=datname=coredb」,回答照抄成
「这颗计数的对象 datname=coredb 对应的库级恢复冲突」。钉住:
  1. 整串都是「列=值」时认得的列写成中文(「coredb 库」「用户 u1」),认不得的列不写;一列也认不得、
     带会话号(素材别处都写 pid=…)、或不是这种写法(语句、自由文字)时原样;
  2. 证据行尾的「对象=」、根因下的「对象=」、没有处置的那一行用的都是这个说法,读数本身(整行原文)不动。
"""
from common.evidence import degraded, renderer
from common.evidence.ledger import EvidenceItem
from common.evidence.schema import RootCause

ROW = "datname=coredb，encoding=UTF8，datcollate=C"


def test_pairs_become_plain_words_and_everything_else_stays_as_is():
    for raw, want in (("datname=coredb", "coredb 库"), (ROW, "coredb 库"), ("datname = sales", "sales 库"),
                      ("usename=u1, application_name=app-a", "用户 u1、应用 app-a"), ("pid=731", "pid=731"),
                      ("usename=u1，pid=5", "usename=u1，pid=5"),
                      ("slot=x", "slot=x"), ("dbname=sales", "dbname=sales"), ("settle_user / settle-svc", "settle_user / settle-svc"),
                      ("UPDATE t SET a = 1 WHERE pid = 3", "UPDATE t SET a = 1 WHERE pid = 3"), ("实例", "实例"), ("", "")):
        assert degraded.plain_object(raw) == want, raw


def test_evidence_line_names_the_row_key_in_plain_words_and_keeps_the_reading():
    summary = "条目 #21：datname=coredb 的 confl_snapshot = 412（整行：confl_snapshot=412，datname=coredb）"
    item = EvidenceItem("E31", "whitelist", summary, category="白名单条目 #21", metric="confl_snapshot", value=412,
                        objects=(ROW,), ts="2026-12-18 15:24:54")
    line, = renderer._format_evidence_detail(["E31"], {"E31": item})
    assert "对象=coredb 库）" in line and "对象=datname" not in line and "encoding=UTF8" not in line
    assert summary in line and "实测值=412" in line


def test_root_cause_object_line_uses_the_plain_words():
    root = RootCause(title="备库快照冲突", app_view="", db_mechanism="", primary_object="datname=coredb")
    lines = renderer._root_brief(root, {})
    assert "  对象=coredb 库" in lines and not any("datname" in ln for ln in lines)
    named = RootCause(title="连接上限", app_view="", db_mechanism="", primary_object="settle_user / settle-svc")
    assert "  对象=settle_user / settle-svc" in renderer._root_brief(named, {})
