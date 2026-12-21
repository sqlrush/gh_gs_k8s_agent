"""写作素材 · 根因涉及事务内空闲或长事务时,列出首诊记下的空闲事务超时、会话超时现值(v1.7.2 rc9)。

处置要写「评估设空闲事务超时」,写作要求让调参数的写当前值。这两条读数没被根因引用(比如没有现成候选、
根因由后来补的实测撑着)时,原先落进「正文禁提」,正文只好写「当前值本次未核对」。现在根因的标题、对象、机制、
所引读数涉及事务内空闲或长事务时单列出来,编号交给调用方算作已引用;根因不涉及时照旧。认法与领域要点
(playbook.disposal_rules 里长事务那条)同一套。
"""
from typing import List, Set, Tuple

from ..triage.time_model import session_timeout_items
from . import playbook
from .ledger import EvidenceLedger

HEAD = "### 相关参数现值（处置里提到空闲事务超时或会话超时时，照这里写当前值）"


def timeout_lines(ledger: EvidenceLedger, judgment, cited: Set[str]) -> Tuple[List[str], Set[str]]:
    """(素材行, 编号);根因不涉及事务内空闲 / 长事务、台账里没有这两条、或已被引用时都为空。"""
    if not playbook._LONG_TXN.search(playbook._root_text(ledger, judgment)):
        return [], set()
    items = [it for it in session_timeout_items(ledger.items) if it.id not in cited]
    if not items:
        return [], set()
    return ["", HEAD, *("- [%s] %s" % (it.id, it.summary) for it in items)], {it.id for it in items}
