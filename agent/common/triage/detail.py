"""主诊的 detail 子命令，按本次台账展示一个首诊明细区块。"""
import json
import sys

from .. import cli, config, session
from ..env_profile.store import instance_key_for
from ..evidence.ledger import load_triage_detail
from . import waiter_digest


def add_parser(sub):
    parser = sub.add_parser("detail", help="读取本次会话的首诊明细")
    cli.add_session_arg(parser)
    parser.add_argument("--ledger", required=True, help="本次首诊返回的台账路径")
    parser.add_argument("--section", default="evidence", choices=(
        "evidence", "action_candidates", "candidate_causes", "lock_summary", "time_model", "sql_deltas",
        "changes", "kb_hits", "timeline", "reliability", "skipped_items", "stale_findings", "eval_window",
        "stop_decision", "dispatch_plan"), help="明细区块，默认读取证据")


def show(args) -> int:
    try:
        conn = config.resolve()
        detail = load_triage_detail(args.ledger, instance_key=instance_key_for(conn),
                                    session_handle=session.current_handle() or "")
        if args.section not in detail:
            raise ValueError("本次首诊未记录所选明细区块")
    except (config.ConfigError, OSError, ValueError) as exc:
        print("error: %s" % exc, file=sys.stderr)
        return 2
    shown = waiter_digest.compact_section(args.section, detail[args.section])
    print(json.dumps({args.section: shown}, ensure_ascii=False, indent=2))
    return 0
