"""写作素材「变更归因核对」里参数变更的结论要点(v1.7.0),由 asked.change_attribution 调用。

参数变更的对象是参数名,根因对象是受害语句 / 表,按对象名比对永远不相交,原来会写成「变更清单里没看到直接涉及根因对象的项」,
等于引导写成「与变更无关」。这里按参数的作用机理认关联:
  · 根因已按参数变更作根因、证据门核对过(config_cause.link 成立):结论要点写「这次参数变更就是根因」,
    撤销变更(回到记录里的原值)能消除这一原因,回退的执行途径与影响面照写;
  · 根因没引用变更记录,但所引实测里有变更参数的作用机理:写「相关、但本次结论没把它当依据」,
    正文如实写变更与时刻,不断言因果,也不写「与变更无关」;
  · 都不是:返回空,调用方照原规则按对象比对。DDL 对象相交、被删的索引等原有结论优先于第二种(只替换最后的兜底句)。
纯函数,不读写文件。
"""
from __future__ import annotations

import re
from typing import Iterable, Optional, Tuple

from . import config_cause, paramchange
from .grounding import entries, root_ids
from .ledger import EvidenceLedger
from .paramchange import ParamChange

LINKED = ("这次参数变更就是根因：%s；变更之后 %s 出现「%s」的读数，变更之前同一机理正常，时间对得上（证据门已核对）。"
          "正面回应问题与这次变更有关，不写「与变更无关」；撤销这次变更（回到记录里的原值 %s）能消除这一原因，"
          "回退须人工在管控平台或按变更流程执行并写明影响面；正文只写实际通过的处置")
RELATED = ("变更清单里的参数变更 %s 与根因实测里的「%s」机理相关，但本次结论没有把这条变更记录作为根因依据："
           "正文如实写出这次参数变更及其时刻，不断言它就是原因，也不写「与变更无关」")


def _related(roots: Iterable, ledger: EvidenceLedger) -> Optional[Tuple[ParamChange, str]]:
    rows = [it for rc in roots for it in entries(root_ids(rc), ledger)]
    facts = " ".join(" ".join((it.category, it.metric, it.summary)) for it in rows)
    for change in paramchange.param_changes(ledger.items):
        found = config_cause.mechanism_of(change.param)
        if found and re.search(found[0], facts, re.I):
            return change, found[1]
    return None


def linked_verdict(roots, ledger: EvidenceLedger) -> str:
    """根因已按参数变更作根因核实时的结论要点;不是返回空(调用方照原规则比对象)。"""
    linked = config_cause.linked_changes(roots, ledger)
    if not linked:
        return ""
    root, found = linked[0]
    change = found.change or found.changes[0]
    return LINKED % (change.describe(), root.primary_object or "受害对象", found.mechanism, change.old_text)


def related_verdict(roots, ledger: EvidenceLedger) -> str:
    """按对象比对什么也没对上时的兜底:变更参数的机理出现在根因实测里,就不写「没看到直接涉及根因对象的项」。"""
    related = _related(roots, ledger)
    return RELATED % (related[0].describe(), related[1]) if related else ""


def all_linked(roots, ledger: EvidenceLedger) -> bool:
    """每个根因都是已核实的参数变更因果(此时 DDL 类的变更解读要点与本次无关)。"""
    roots = list(roots)
    return bool(roots) and len(config_cause.linked_changes(roots, ledger)) == len(roots)
