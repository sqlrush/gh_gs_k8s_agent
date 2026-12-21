"""写作服务没出正文时的交付段落:高频短事务排队的根因(v1.7.3,common/triage/lock_hot)。

根因标题是排队的两种说法(或标题写着排队、锁链读数符合轮换判据)时:
  · 结论句用排队的说法,会话号不当对象写进结论句;
  · 锁链只作读数写出(排在最前的会话、后面排着几个),交代持锁者在轮换,不写「这次阻塞来自……」;
  · 根会话持锁的标题照旧用锁链观察作结论句。
读数是手工构造的,会话号、表名、语句都是编的。
"""
from common.evidence import public_answer
from common.evidence.ledger import EvidenceItem, EvidenceLedger
from common.evidence.schema import RootCause
from common.triage import lock_hot

SQL = "SELECT v FROM s.counter WHERE k = $1 FOR UPDATE"


def _chain(app="svc-a"):
    summary = ("阻塞根会话 101(%s, state=active，事务已持续 0.4s，语句涉及 s.counter) 挡住 30 个等待会话"
               "（等待方语句最长已运行 2.0s），等待方 %s，持锁方语句 %s" % (app, app, SQL))
    samples = tuple({"sessionid": str(500 + i), "holder_sessionid": "101", "app": app, "query": SQL} for i in range(6))
    return EvidenceItem("E2", "triage.lock_chain", summary, category="lock", metric="root_waiters", value=30,
                        objects=("101", app, "s.counter"), waiter_statements=samples)


def _ledger(item):
    return EvidenceLedger(ledger_id="L-1", instance_key="demo", env_summary="", eval_window={}, started_at=0.0,
                          items=(item,), query_text="业务卡住了")


def _root(title, obj="pid=101"):
    return RootCause(id="RC1", title=title, app_view="", db_mechanism="", primary_object=obj, evidence_ids=("E2",))


def test_hot_queue_title_keeps_the_queue_wording_and_chain_is_only_a_reading():
    item = _chain()
    assert lock_hot.rotating(item)
    text = public_answer._root_paragraph(_root(lock_hot.TITLE), _ledger(item))
    assert text.startswith(lock_hot.TITLE + "。")
    assert "（pid=101）" not in text, "会话号不当对象写进结论句"
    assert "这次阻塞来自" not in text and "阻塞根会话" not in text
    assert "锁链最前面的是 svc-a 的会话 pid=101" in text and "后面排着 30 个会话" in text
    assert public_answer._QUEUE_READING in text


def test_autonomous_title_and_reworded_queue_title_take_the_same_path():
    item = _chain(app="autonomoustransaction")
    auto = public_answer._root_paragraph(_root(lock_hot.TITLE_AUTONOMOUS, "s.counter"), _ledger(item))
    assert auto.startswith(lock_hot.TITLE_AUTONOMOUS + "（s.counter）。") and "这次阻塞来自" not in auto
    reworded = public_answer._root_paragraph(_root("计数行上的短事务排队"), _ledger(_chain()))
    assert "这次阻塞来自" not in reworded and public_answer._QUEUE_READING in reworded


def test_holder_title_still_uses_the_chain_observation():
    text = public_answer._root_paragraph(_root("根会话持锁阻塞后续请求"), _ledger(_chain()))
    assert text.startswith("这次阻塞来自 svc-a 的会话 pid=101")
    assert public_answer._QUEUE_READING not in text
