"""把本次计划与索引目录核对结果记入同一实例的诊断台账。"""

if __name__ == "__main__":  # 内部模块,不单独运行:说明该用哪个入口后退出(见 notentry.py)
    import notentry
    raise SystemExit(notentry.refuse(__file__))

import datetime
import pathlib
import sys

_HERE = str(pathlib.Path(__file__).resolve().parent)
if _HERE not in sys.path:      # 按文件路径单独加载本模块时(单测),同目录的模块也要找得到
    sys.path.insert(0, _HERE)

import ledgerfacts  # noqa: E402
from common import config  # noqa: E402
from common.env_profile.store import instance_key_for  # noqa: E402
from common.evidence import db_clock_text  # noqa: E402
from common.evidence.ledger import EvidenceItem, append_items, load_ledger, update_ledger  # noqa: E402


def stats_prerequisite(tr):
    for item in getattr(tr, "limits", ()):
        if isinstance(item, tuple) and item[0] == "stale_stats":
            return (f"第一步由 DBA 在低峰对 {item[1]['tables']} 执行 ANALYZE（须作为主优化方案的第一条建议，"
                    "任何索引或改写评估都排在 ANALYZE 复查之后）。"
                    "随后用相同条件复查估算行数和计划，依据新统计评估索引或改写。")
    return ""


def plan_summary(ev):
    plans = ev.plan.strip()
    indexes = [i.definition for i in ev.indexes]
    statement = "实际执行计划" if ev.analyzed else "估算执行计划"
    summary = f"本次语句 {ev.sql}。{statement}：{plans}。已核对索引目录：" + ("；".join(indexes) or "未查到索引")
    for t in ev.tables:
        summary += f"。{t.schema}.{t.name} 当前 {t.cur_pages} 页，目录估算 {t.tuples} 行，目录返回的总大小 {t.size_mb:.1f} MB"
    return summary


def _next_step(pending):
    """首诊还派了其他分支(pending)时先收齐它们,否则下一步直接 render。"""
    if not pending:
        return "下一步直接 render。"
    from common.triage.pending import wait_text
    return wait_text(pending) + "。"


def pending_branches(path):
    """首诊调度计划里计划分支以外、台账还没收齐回包的分支编号;读不到首诊明细时当没有。"""
    try:
        from common.triage.pending import other_branches
        return other_branches(load_ledger(path))
    except (ImportError, OSError, ValueError):
        return ()


def diagnostic_brief(tr, evidence_id="", pending=()):
    lines = [line for line in (stats_prerequisite(tr), ledgerfacts.with_facts(plan_summary(tr.evidence), tr)) if line]
    lines.extend("假设索引的估算比较：%s，代价 %g → %g" % (c.ddl, c.orig_cost, c.hypo_cost)
                 for c in tr.verified_indexes)
    if tr.index_verify_note:
        lines.append(tr.index_verify_note.splitlines()[0])
    if evidence_id:
        lines.append(_next_step(pending) + f"查询判断的对象取上方实际表名，直接证据及四项确证均可引用本次计划 [{evidence_id}]；"
                     "按本次扫描方式、过滤条件和索引目录填写能证实的内容。若首诊还发现独立的阻塞，"
                     "保留模板中锁链自己的确证编号，两种现象各挂自己的措施，同一次提交。仅建议在测试库验证索引时可直接用上述资料写判断。")
    lines.append("计划行数和代价属于估算；配置上限只作直接证据。")
    return "\n".join(lines)


def record_plan(path, connection, ev, tr=None):
    """计划证据一条(给了 tr 就在摘要后接上趋势与运行态计划);统计信息陈旧时再单列一条。返回计划证据的编号。"""
    ledger = load_ledger(path)
    if ledger.instance_key != instance_key_for(connection):
        raise ValueError("所选会话与诊断台账属于不同实例")
    tables = tuple(f"{t.schema}.{t.name}" for t in ev.tables)
    if not tables or not ev.plan.strip():
        raise ValueError("没有本次查询的表目录和执行计划，无法追加证据")
    # 采集时刻按库钟写(v1.7.7);档案里没有库钟偏移时照旧写带时区的容器钟点,出素材时标「容器钟，正文不写」
    container = datetime.datetime.now(datetime.timezone.utc).astimezone().isoformat(timespec="seconds")
    ts = db_clock_text.to_db(container, ledger.instance_key)[0]
    summary = plan_summary(ev) if tr is None else ledgerfacts.with_facts(plan_summary(ev), tr)
    item = EvidenceItem(id="", source="sqltune.plan", category="sql", summary=summary,
                        metric="observed_plan", objects=tables, ts=ts)
    extra = ledgerfacts.stale_items(tr, ts) if tr is not None else ()
    updated, _ = update_ledger(path, ledger, lambda current: append_items(current, (item,) + extra))
    return updated.items[-1 - len(extra)].id


def report_plan(args, tr, payload):
    if args.ledger:
        payload["evidence_id"] = record_plan(args.ledger, config.resolve(args.conn), tr.evidence, tr)
        if args.format != "json":
            print("本次计划证据：[%s]" % payload["evidence_id"])
    if args.format == "brief":
        pending = pending_branches(args.ledger) if payload.get("evidence_id") else ()
        print(diagnostic_brief(tr, payload.get("evidence_id", ""), pending))
