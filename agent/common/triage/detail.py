"""主诊的 detail 子命令，按本次台账展示一个首诊明细区块，或本轮台账的全部条目。

区块 ledger(1.7.2 rc7):首诊明细包只有首诊那几条,record 追加的条目看不到 —— record 回执写着「其余 N 条也已记入台账」,
模型却查不到,只好去 cat / grep 台账(被权限拦下)。这一区块直接读本轮台账(同样核对会话与台账归属,只读),
按页列出全部条目,可用 --ids 看某几条的完整摘要、--source 只看一类来源(列法与巡检同一份 common/inspect/ledger_view.py);
输出不超过 LEDGER_MAX_BYTES 字节,超出的整行不列并说明怎么缩小范围。

区块 action_candidates / candidate_causes(v1.7.7):首诊内置必查(plan-branch、record)在首诊
同一条命令里往台账追加条目,首诊明细是追加之前的快照,读快照看不到必查新增的 E9 与处置 A-E9-*。这两个区块改按本轮台账
现算(与 plan-branch 回包、提交模板同一份算法);没有追加时与快照一致。其余区块照旧读首诊明细。
"""
import json
import sys

from .. import cli, config, session
from ..env_profile.store import instance_key_for
from ..evidence.ledger import load_session_ledger, load_triage_detail
from ..inspect import ledger_view
from . import waiter_digest
from .candidates import action_candidates, candidate_causes

LEDGER_SECTION = ledger_view.LEDGER
LEDGER_MAX_BYTES = 12000
CAPPED_NOTE = "（输出超过 %d 字节，后面 %d 行没有列出；缩小 --ids 范围或翻页再看）"
# 按本轮台账现算的区块(必查追加的条目也算进去)
LIVE_SECTIONS = {
    "action_candidates": action_candidates,
    "candidate_causes": lambda ledger: candidate_causes(ledger.items, query_text=ledger.query_text,
                                                        eval_window=ledger.eval_window,
                                                        topics=getattr(ledger, "topics", None)),
}


def add_parser(sub):
    parser = sub.add_parser("detail", help="读取本次会话的首诊明细，或本轮台账的全部条目（--section ledger）")
    cli.add_session_arg(parser)
    parser.add_argument("--ledger", required=True, help="本次首诊返回的台账路径")
    parser.add_argument("--section", default="evidence", choices=(
        "evidence", "action_candidates", "candidate_causes", "lock_summary", "time_model", "sql_deltas",
        "changes", "kb_hits", "timeline", "reliability", "skipped_items", "stale_findings", "eval_window",
        "stop_decision", "dispatch_plan", LEDGER_SECTION),
        help="明细区块，默认读取首诊证据；ledger 列出本轮台账全部条目（含 record 追加的）")
    parser.add_argument("--ids", default="", help="只用于 --section ledger：只看这几条，如 E20,E25-E30")
    parser.add_argument("--page", default="", help="只用于 --section ledger：页码")
    parser.add_argument("--source", default="", help="只用于 --section ledger：只看一类来源（%s）"
                        % "、".join(ledger_view.GROUPS))


def capped(text: str, limit: int = LEDGER_MAX_BYTES) -> str:
    """超过 limit 字节时按整行截断,末尾说明没列出几行;不超时原样返回。"""
    if len(text.encode("utf-8")) <= limit:
        return text
    lines = text.splitlines()
    kept, used = [], 0
    for line in lines:
        size = len(line.encode("utf-8")) + 1
        if used + size > limit:
            break
        kept.append(line)
        used += size
    return "\n".join(kept + [CAPPED_NOTE % (limit, len(lines) - len(kept))]) + "\n"


def _show_ledger(args, instance_key: str, handle: str) -> int:
    """台账归属不对、参数写错(ViewError 是 ValueError)时抛出,由 show 统一报错。"""
    ledger = load_session_ledger(args.ledger, instance_key=instance_key, session_handle=handle)
    print(capped(ledger_view.from_argv(ledger, args.page, args.ids, args.source)), end="")
    return 0


def show(args) -> int:
    try:
        conn = config.resolve()
        key, handle = instance_key_for(conn), session.current_handle() or ""
        if args.section == LEDGER_SECTION:
            return _show_ledger(args, key, handle)
        if args.section in LIVE_SECTIONS:
            ledger = load_session_ledger(args.ledger, instance_key=key, session_handle=handle)
            detail = {args.section: LIVE_SECTIONS[args.section](ledger)}
        else:
            detail = load_triage_detail(args.ledger, instance_key=key, session_handle=handle)
        if args.section not in detail:
            raise ValueError("本次首诊未记录所选明细区块")
    except (config.ConfigError, OSError, ValueError) as exc:
        print("error: %s" % exc, file=sys.stderr)
        return 2
    shown = waiter_digest.compact_section(args.section, detail[args.section])
    print(json.dumps({args.section: shown}, ensure_ascii=False, indent=2))
    return 0
