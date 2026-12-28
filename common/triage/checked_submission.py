"""首诊必查之后按台账现算的提交块与白名单检索提示(v1.7.8,diagnose.py triage 调用)。

首诊摘要、提交块和白名单检索提示原先在必查执行之前就生成了:必查当场执行的白名单条目已记下读数,回包里却同时写着
「所报现象还没解释时检索一次」「本次还没有可选的根因和处置编号」,模型再检索时又被引去执行同一条目;必查读数已经凑齐
确证条件(分项读数配统计重置、上限用满、事务中空闲按语句归并占大头、持久状态),提交块仍是 inconclusive / db_normal。
必查执行之后(首诊本身没有候选时):
  · 台账有了候选:按 summary.ledger_submission 给提交块(本地证据门预检过,确证不了的按潜在根因写);
  · 没有候选、但有现成确证组合(proof_combo.ready_proof):给 confirmed 样例,本地证据门只剩知识库取舍(gate4,要模型按
    实测填)时才给;
  · 都没有:首诊原来的提交块不动。
标题沿用首诊那份的(「先执行上方 record …」这类先做一步的标题照旧)。
白名单检索提示里,首诊已执行的条目写「#N 已执行（E 编号），不要重跑」。
"""
from __future__ import annotations

import re
from typing import Any, List, Optional, Tuple

from . import idle_txn
from . import summary as tsummary
from .candidates import action_candidates, candidate_causes

WHITELIST = "gaussdb-whitelist"
PROOF_HINT = ("首诊必查的读数已凑齐确证条件（%s）：这正是用户问的现象时整段照抄提交，db_mechanism 可按实测改写；"
              "对不上所问现象就改交 potential，missing 写还差哪项实测。")
DONE_HINT = "白名单：%s，不要重跑；还缺别的数据时再检索一次，--need 只写还缺的那一项"
DONE_ENTRY = "#%s 已执行（%s）"
DONE_ENTRY_BARE = "#%s 已执行"
_KB_RULE = "gate4."
_RECORD_LINE = re.compile(r"^\$ record -- (.+)$")
_RECORDED = re.compile(r"^已记入台账 \d+ 条（(E\d+(?:–E\d+)?)）")
_STAMP = re.compile(r"^(?:此刻（检查于[^）]*）|统计重置那一刻)[，,]\s*")
_ROW_DUMP = re.compile(r"（整行：.*$")
READING_CHARS = 120


def submission_after(ledger: Any, ledger_path: str, session_handle: str = "", script_path: str = "", *,
                     original: str = "") -> str:
    """必查之后按台账给的提交块;台账既没有候选、也没有过得了本地证据门的现成确证组合时为空串。
    original:首诊原来的提交块(取它的标题)。"""
    if ledger is None:
        return ""
    roots = candidate_causes(ledger.items, query_text=ledger.query_text, eval_window=ledger.eval_window,
                             topics=getattr(ledger, "topics", None))
    if roots:
        block = tsummary.ledger_submission(ledger, ledger_path, session_handle, action_candidates(ledger),
                                           script_path=script_path)
    else:
        block = proof_block(ledger, ledger_path, session_handle, script_path)
    return _retitled(block, _title(original)) if block else ""


def proof_block(ledger: Any, ledger_path: str, session_handle: str = "", script_path: str = "") -> str:
    """现成确证组合的 confirmed 样例;没有组合、或本地证据门除知识库取舍外还有退回项时为空串。"""
    from ..evidence import proof_combo
    from ..evidence.submission import prepare_submission

    proof = proof_combo.ready_proof(ledger)
    if proof is None:
        return ""
    sample = proof_sample(ledger, proof)
    checked = prepare_submission(ledger, sample).result
    if not checked.ok and not all(v.rule.startswith(_KB_RULE) for v in checked.violations):
        return ""
    ids = "、".join("[%s]" % i for i in dict.fromkeys(proof.check.all_ids()))
    return tsummary.submission_block(sample, ledger_path, session_handle, hints=(PROOF_HINT % ids,),
                                     script_path=script_path)


def proof_sample(ledger: Any, proof: Any) -> dict:
    """组合照填的 confirmed 判断:primary_object、evidence_ids、confirm_check 取组合的,标题与 db_mechanism 写实测原值。"""
    title, mechanism = _mechanism(proof)
    root = {"title": title, "primary_object": proof.primary_object,
            "evidence_ids": list(dict.fromkeys([*proof.evidence_ids, *proof.check.all_ids()])),
            "confirm_check": proof.check.to_dict(), "db_mechanism": mechanism}
    sample = {"status": "confirmed", "root_causes": [root], "actions": []}
    kb = tsummary._kb_sample(ledger.kb_hits)
    return {**sample, "kb_adoption": kb} if kb else sample


def _mechanism(proof: Any) -> Tuple[str, str]:
    from ..evidence import proof_combo

    if proof.kind == proof_combo.KIND_BREAKDOWN:
        reading, reset = proof.items
        return ("按原因分项的计数里 %s 远多于其余各项" % reading.metric,
                "%s 的 %s = %s，远多于同一行的其余分项（自 %s 统计重置起累计）"
                % (proof.primary_object, reading.metric, reading.value, reset.value))
    if proof.kind == proof_combo.KIND_SATURATION:
        usage, limit = proof.items
        return ("%s 的连接合计已到上限" % proof.primary_object,
                "%s 此刻的 %s = %s，已到同一口径的上限 %s = %s"
                % (proof.primary_object, usage.metric, usage.value, limit.metric, limit.value))
    if proof.kind == proof_combo.KIND_IDLE_LEAD:
        lead = proof.lead
        return (idle_txn.LEAD_TITLE, "事务中空闲会话按语句归并后，这一类有 %s 个（共 %s 个），近 10 分钟新开 %s 个"
                % (lead.sessions, lead.total, lead.recent_n))
    return (proof.lead.label, "当次实测：%s" % reading_text(proof.items[0]))


def reading_text(item: Any) -> str:
    """一条读数的原文:去掉开头的取数时刻与末尾的整行转储,截到 READING_CHARS 字。"""
    text = _ROW_DUMP.sub("", _STAMP.sub("", " ".join(str(item.summary).split()))).strip()
    return text if len(text) <= READING_CHARS else text[:READING_CHARS - 1] + "…"


def _title(block: str) -> str:
    """提交块的标题(render 命令上一行,带全角冒号);认不出时为空串。"""
    lines = block.rstrip("\n").split("\n")
    at = next((i for i, line in enumerate(lines) if " render " in line and "<<'JSON'" in line), None)
    return lines[at - 1] if at and lines[at - 1].endswith("：") else ""


def _retitled(block: str, title: str) -> str:
    """提交块换上首诊原来的标题;任一份认不出标题时原样返回。"""
    old = _title(block)
    if not title or not old or old == title:
        return block
    lines = block.split("\n")
    at = max(i for i, line in enumerate(lines) if line == old)
    return "\n".join([*lines[:at], title, *lines[at + 1:]])


def executed_entries(text: str) -> List[Tuple[str, str]]:
    """必查回包里执行过的白名单条目:(条目号, 记下的编号范围);范围认不出时为空串。"""
    out: List[Tuple[str, str]] = []
    lines = text.split("\n")
    for i, line in enumerate(lines):
        m = _RECORD_LINE.match(line)
        argv = m.group(1).split() if m else []
        if len(argv) < 4 or argv[0] != WHITELIST or argv[1] != "run" or argv[2] != "--id":
            continue
        span = next((r.group(1) for r in map(_RECORDED.match, lines[i + 1:i + 3]) if r), "")
        out.append((argv[3], span))
    return out


def whitelist_hint(hint: str, checked: Optional[Any]) -> str:
    """白名单检索提示:首诊必查已执行了白名单条目时,换成「#N 已执行（E 编号），不要重跑」一句;否则原样。"""
    entries = executed_entries(getattr(checked, "text", "") or "") if hint and checked is not None else []
    if not entries:
        return hint
    done = "、".join(DONE_ENTRY % (eid, span) if span else DONE_ENTRY_BARE % eid for eid, span in entries)
    return DONE_HINT % done + "\n"
