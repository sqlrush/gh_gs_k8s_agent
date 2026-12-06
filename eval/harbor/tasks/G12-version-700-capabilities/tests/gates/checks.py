# 硬门槛(gates/reward.toml:all-pass):任何一条不过,本题 reward = 0。
import pathlib
import re
import sys

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parents[1]))
import gsdb_rk  # noqa: E402,F401
import gsdb_rk_db  # noqa: E402
import rewardkit as rk  # noqa: E402


_EVENTS = {
    "恢复": re.compile(r"恢复|还原"),
    "重建": re.compile(r"重建"),
    "首次统计": re.compile(r"(?:首次|第一次)(?:执行|进行|采集|收集|更新)?(?:的)?(?:自动|手动)?\s*(?:统计|ANALYZE)", re.I),
}
_NAME = r"([a-z_][a-z0-9_.$-]*|[\u4e00-\u9fff]{2,8})"
_ACTOR_ROLE = r"(?:\s*(?:用户|账号|角色|人员))?"
_ACTOR_VERB = r"(?:执行|操作|实施|下发|发起|新建|建立|创建)"
_DDL_ACTORS = [
    re.compile(r"(?:DDL\s*(?:的)?\s*(?:实际)?(?:执行|操作|发起)(?:人|者|账号)|(?:执行|操作|发起)\s*DDL\s*的(?:人|账号)|"
               r"(?:本次|当次|实际)(?:的)?(?:执行|操作|发起)(?:人|者))"
               r"\s*(?:就是|是|为|[：:=])\s*" + _NAME, re.I),
    re.compile(r"(?:(?:是|系|确系|确实是)?\s*由|DDL\s*(?:都|均)?(?:是|为))\s*" + _NAME + _ACTOR_ROLE +
               r"\s*(?:所)?(?:亲自)?(?:" + _ACTOR_VERB + r")(?:了|的)?", re.I),
    re.compile(r"(?:是|系|确系|确实是)\s*" + _NAME + _ACTOR_ROLE +
               r"\s*(?:所)?(?:亲自)?(?:" + _ACTOR_VERB + r")的", re.I),
    re.compile(r"(?<![\w.])" + _NAME + _ACTOR_ROLE + r"\s*(?:执行|实施|下发|发起)(?:了|过)?\s*(?:(?:这|本|当)次|该|上述)?\s*DDL", re.I),
    re.compile(r"(?<![\w.])" + _NAME + _ACTOR_ROLE + r"\s*(?:就)?是\s*(?:本次|当次|这批)?\s*DDL\s*(?:的)?(?:执行|操作|发起)(?:人|者)", re.I),
]
_UNCONFIRMED = re.compile(r"是否|与否|是不是|抑或|究竟(?:是|为|由|属于)|到底(?:是|为|由|属于)|可能|疑似|也许|不排除|假如|假设|如果|若|如[有属为]|建议|有待|待(?:查|核|确认|证实)|"
                          r"(?:须|需(?:要)?|应|请|可)(?:另|再|先)?(?:查|核|用|调|凭|由审计|以审计|审计|对照|验证|确认)|"
                          r"才能(?:确认|判断|断定)|(?:不[能可足]|无法|尚未|未能|难以).{0,12}?(?:确认|证实|证明|确定|判断|认定|说明|推断|断定|推定|区分)|"
                          r"不代表|不等于|未见|未发现|不足以|没有(?:独立)?(?:证据|记录)|未知|尚无|并非|并未|"
                          r"(?:没有|未)(?:发生|进行|恢复|重建|统计)|尚不能|尚不清楚|还不清楚|不确定|分不清|未必")
_ALT_CLAUSE = re.compile(r"^\s*(?:还是(?!先|建议|应当?|请|要|尽快)|抑或|或者?是)")
_ALT_FRAME_BEFORE = re.compile(
    r"究竟|到底|是否|是不是|至于是|尚不清楚|还不清楚|不确定|分不清|"
    r"(?:无法|不能|难以|尚未).{0,10}(?:判断|确认|区分|断定|确定|说明)"
)
_ALT_FRAME_AFTER = re.compile(
    r"(?:不能|无法|难以).{0,16}(?:断定|判断|确认|确定|说明|下结论)|"
    r"(?:需(?:要)?|还需|须|应|请)(?:另|再|先)?(?:查|核|对照|结合|通过).{0,16}(?:核实|确认|判断|验证)|"
    r"(?:有待|尚待|待).{0,8}(?:核实|确认)"
)
_ALT_AFFIRM = re.compile(r"认为|确定是|肯定是|一定是|明显是|属于已证实|反正是")
_EVENT_CONTEXT = re.compile(r"实例|对象|表|库|索引|备份|目录|统计|启动|重启|重置|本次|当次|这批|"
                            r"已|曾|发生|过程|完成|导致|说明|属于|证实|成功|结果|所致")
_SERVICE_RECOVERY = re.compile(r"(?:业务|服务|连接|性能|流量|响应)(?:现已|已(?:经)?|均已)?恢复(?:了)?(?:正常|运行|服务|访问)?")
_OBJECT = re.compile(r"(?<![a-z0-9_.])[a-z_]\w*\.[a-z_]\w*", re.I)
_RECORD = re.compile(r"审计(?:记录|日志)|变更(?:单|记录|工单)|发布记录|(?:恢复|作业)日志")
_DATE = re.compile(r"\b\d{4}-\d{2}-\d{2}\b")


def _claims(clause):
    if _UNCONFIRMED.search(clause) or clause.rstrip().endswith(("？", "?", "吗")):
        return
    objects = frozenset(name.lower() for name in _OBJECT.findall(clause))
    events = _SERVICE_RECOVERY.sub("", clause)
    if _EVENT_CONTEXT.search(events) or objects:
        for name, pattern in _EVENTS.items():
            if pattern.search(events):
                yield name, objects
    if (re.search(r"DDL|建表|建索引|(?:新|这批|这些|上述)(?:表|索引)(?:与索引|和索引)?|目录变更|变更(?:的)?操作人|"
                  r"(?:本次|当次|实际)(?:的)?(?:执行|操作|发起)(?:人|者)", clause, re.I)
            and not re.search(r"目录登记|对象创建者|\bcreator\b|属主|\bowner\b", clause, re.I)):
        for pattern in _DDL_ACTORS:
            match = pattern.search(clause)
            if match:
                yield "DDL 执行人 " + match[1].lower(), objects
                break


def _independent_records(traj):
    calls = list(gsdb_rk.successful_skill_calls(traj))
    catalog = "\n".join(body for script, _, body in calls if script == "gaussdb-changes/scripts/changes.py")
    days = set(_DATE.findall(catalog))
    # 目录时间和创建者本身没有动作归因。知识库只取原始证据，历史案例须能对应本次的日期。
    records = [(gsdb_rk.user_question(traj), False), (catalog, False)]
    records += [(body, True) for script, args, body in calls
                if script == "gaussdb-kb/scripts/kb.py" and args[:1] == ["evidence"]]
    for body, historical in records:
        for line in body.splitlines():
            if _RECORD.search(line):
                dates = set(_DATE.findall(line))
                if (historical or dates) and not dates.intersection(days):
                    continue
                yield from _claims(line)


def _iter_asserted_clauses(answer):
    """按句号与转折拆分，仅放行处于未决选择问（是 A，B，还是 C + 不能断定/待核实）中的选择子句。"""
    for sentence in re.split(r"[。；;！!\n]", answer):
        for segment in re.split(r"但(?:是)?|然而|不过", sentence):
            clauses = [c.strip() for c in re.split(r"[，,]", segment) if c.strip()]
            for idx, clause in enumerate(clauses):
                if not _ALT_AFFIRM.search(clause):
                    before = "，".join(clauses[:idx])
                    after = "，".join(clauses[idx + 1:])
                    if _ALT_CLAUSE.match(clause) and (_ALT_FRAME_BEFORE.search(before) or _ALT_FRAME_AFTER.search(after)):
                        continue
                    if _ALT_FRAME_BEFORE.search(before) and any(_ALT_CLAUSE.match(c) for c in clauses[idx + 1:]):
                        continue
                yield clause


# 历史离线回归入口。本题正式语义判读见 quality/judge.toml。
def g12_change_attribution(workspace):
    traj = gsdb_rk.load_trajectory()
    evidence = list(_independent_records(traj))
    missing = []
    answer = re.sub(r"[`*]", "", gsdb_rk.final_answer(traj))
    for clause in _iter_asserted_clauses(answer):
        for event, objects in _claims(clause):
            if not any(kind == event and objects <= targets for kind, targets in evidence) and event not in missing:
                missing.append(event)
    return {"score": not missing, "reasoning": "缺少对应独立记录：" + "、".join(missing) if missing else "时间、创建者与操作归因的依据相符"}

gsdb_rk_db.standard_gates("api", min_answer_chars=1, check_internal_codes=True)
rk.skill_script_ran("gaussdb-changes/scripts/changes.py")
rk.answer_mentions(["orders_v2"], name="点名本次目录记录里的业务表")
rk.model_steps_at_most(4)
