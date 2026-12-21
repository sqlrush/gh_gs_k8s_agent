"""写作素材与后备正文里的已知缺陷结论(v1.7.3)。

只在判断归因了已知缺陷、且过了证据门(defect_claim)时出现;首诊命中缺陷而判断没有归因的,素材和正文都不出缺陷的话。
写法按产品口径(common/red_lines.md「已知缺陷」):先规避措施,再点名缺陷(「确认是已知缺陷 KD-xxx（名称）」或
「疑似 KD-xxx」带下一步),再写修复版本与「升级需厂商评估、走变更审批」;修复版本没写定的改说需向厂商核实。
三句本身是给用户的事实(来自 defect_claim.conclusion / kb.defect_path),这里只有小标题与写给写作者的要求。
"""
from __future__ import annotations

from typing import Any, List

from . import defect_claim
from .schema import StructuredJudgment

CONFIRMED_HEAD = "- 已知缺陷结论（知识库已登记、本次检索命中、实例版本在受影响范围、鉴别条件逐条有本次实测）："
SUSPECTED_HEAD = "- 已知缺陷结论（只到疑似，版本或鉴别读数还没对上）："
READINGS = "  鉴别读数：%s"
ORDER_RULE = ("- 已知缺陷单写一段，按素材里规避、点名、修复版本三句的先后写，点名缺陷和修复版本照素材原句；"
              "不提热补丁、源码和内部实现")
SUSPECT_RULE = "- 点名缺陷那句只到疑似，连同它的下一步写在潜在根因或下一步里，别处不写成已确认"
PUBLIC_AVOID = "先按规避措施处理：%s"
ENV_NAME = "实例版本"


def brief_lines(judgment: StructuredJudgment, ledger: Any, catalog: Any = None) -> List[str]:
    """写作素材「知识库依据」里的缺陷结论:小标题 + 三句(规避 → 点名 → 修复版本)+ 鉴别读数对应的实测编号。"""
    claim = defect_claim.claimed(judgment)
    said = defect_claim.conclusion(judgment, ledger, catalog)
    if claim is None or not said:
        return []
    lines = [SUSPECTED_HEAD if claim.suspected else CONFIRMED_HEAD, *("  " + s for s in said)]
    pairs = judgment.kb_adoption.defect_evidence
    if pairs and not claim.suspected:
        lines.append(READINGS % "；".join("第 %s 条←%s" % (k, "、".join(ENV_NAME if e.upper() == defect_claim.ENV_REF else e
                                                                      for e in ids)) for k, ids in pairs))
    return lines


def writing_rules(judgment: StructuredJudgment) -> List[str]:
    claim = defect_claim.claimed(judgment)
    if claim is None:
        return []
    return [ORDER_RULE, *([SUSPECT_RULE] if claim.suspected else [])]


def public_lines(judgment: StructuredJudgment, ledger: Any, catalog: Any = None) -> List[str]:
    """后备正文的缺陷一段:规避措施 → 点名缺陷 → 修复版本(三句照素材)。"""
    said = defect_claim.conclusion(judgment, ledger, catalog)
    if not said:
        return []
    avoid, naming, fix = said
    ways = avoid.removeprefix("规避：")
    first = ways if ways.startswith("知识库未登记") else PUBLIC_AVOID % ways
    return ["".join(s.rstrip("。") + "。" for s in (first, naming, fix))]


def material_bytes(judgment: StructuredJudgment, ledger: Any, catalog: Any = None) -> int:
    """缺陷结论在一次 render 输出里要占的字节(素材与回执各一份,后备正文一份);没有归因为 0。
    等待方逐条说明据此少列几条(lock_scope.lock_sample_material 的 room),整份输出不因缺陷结论超出预算。"""
    parts = (*brief_lines(judgment, ledger, catalog), *writing_rules(judgment), *public_lines(judgment, ledger, catalog))
    return sum(len(p.encode("utf-8")) + 1 for p in parts)
