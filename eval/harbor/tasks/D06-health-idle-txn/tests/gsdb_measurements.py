"""Harbor 回答中的数字按出处、口径、单位及实际显示精度核对。"""
from __future__ import annotations

import json
import re
from fractions import Fraction
from typing import NamedTuple


_NUMBER = r"[0-9]+(?:,[0-9]{3})*(?:\.[0-9]+)?"
_UNIT_TAIL = (
    r"微秒|毫秒|分钟|小时|秒|[μu]s(?![a-z])|ms(?![a-z])|s(?![a-z])|"
    r"(?:[kmgt]i?b|bytes?)(?![a-z])|字节|%|％|"
    r"(?:笔|次|行|条|个|请求)\s*/\s*(?:秒|分钟|s(?![a-z])|min(?![a-z]))|(?:tps|qps|rps|iops)(?![a-z])|"
    r"(?:个|条)?(?:等待会话|等待者|受阻会话|活跃会话|会话|阻塞连接|连接(?!池))|"
    r"笔(?:订单|交易|请求|业务|事务|记录|写入|更新)?|"
    r"(?:个|把)?(?:写锁|读锁|行锁|锁)|行|条(?:阻塞链|记录|数据|SQL(?:语句)?|语句)?|页|次"
)
_AMOUNT = re.compile(rf"(?<![A-Za-z0-9_.+-])([+-]?{_NUMBER})\s*({_UNIT_TAIL})", re.I)
_CN_DIGITS = {"零": 0, "〇": 0, "一": 1, "二": 2, "两": 2, "三": 3, "四": 4, "五": 5, "六": 6, "七": 7, "八": 8, "九": 9}
_CN_MULTI = {"十": 10, "百": 100, "千": 1000, "万": 10000}
_CN_AMOUNT = re.compile(
    r"(?<![第每其中一二两三四五六七八九十百千万])([一二两三四五六七八九十百千万零〇]+)\s*"
    r"((?:个|条)?(?:等待会话|等待者|受阻会话|活跃会话|会话|连接(?!池))|"
    r"(?:个|把)?(?:写锁|读锁|行锁|锁)|笔(?:订单|交易|请求|事务)?|微秒|毫秒|分钟|小时|秒|行(?:记录|数据))"
)
_CLOCK_RE = re.compile(r"(?<![0-9:])([01]\d|2[0-3]):([0-5]\d)(?::[0-5]\d)?(?![0-9:])")
_UNGROUNDED_DISASTER = re.compile(
    r"(?:已经?|业已|现已)(?:造成|导致|引发|致使)([^，,。；;！？\n]{1,20}?"
    r"(?:停工|停产|停摆|瘫痪|资损|资金损失|账务错乱|数据丢失|全站宕机))"
)
_UNGROUNDED_APP = re.compile(r"(?:应用|服务|组件)\s*([a-z][a-z0-9]*(?:-[a-z0-9]+)+)", re.I)
_TIME_UNITS = {"微秒": ".000001", "us": ".000001", "μs": ".000001", "ms": ".001", "毫秒": ".001", "s": "1", "秒": "1", "分钟": "60", "小时": "3600"}
_MEMORY_UNITS = {"字节": 1, "byte": 1, "bytes": 1}
for _power, _prefix in enumerate("kmgt", 1):
    _MEMORY_UNITS.update({_prefix + suffix: 1024 ** _power for suffix in ("b", "ib")})
_STORAGE_CONTEXT = [("工作内存", r"work_mem|工作内存"), ("日志缓冲区", r"wal_buffers|日志缓冲区"),
                    ("共享缓冲区", r"shared_buffers|共享缓冲区"), ("会话内存", r"会话内存"),
                    ("表大小", r"目录返回的总大小|表(?:总)?大小|当前表|目录估算|\d+\s*页")]
_STORAGE_KINDS = {name for name, _ in _STORAGE_CONTEXT} | {"容量"}

# 一个句子可提到多个量，取当前值之前最近的口径。括号、逗号后的短语可继承同句的主语。
_TIME_CONTEXT = [
    ("预计", r"预计|预估|估计要|约需|大约需要|后续(?:查|深挖)|下一步(?:查|复查|抓|核对)|我可以|如需(?:继续)?"),
    ("阶段", r"阶段|本轮(?:采集|回答|诊断)|(?:采集|采证|脚本|工具|分支)(?:本身)?(?:耗时|用时)|采集脚本"),
    ("数据库累计", r"数据库(?:侧)?(?:累计|总)耗时"),
    ("算子", r"节点|算子"),
    ("锁等待", r"等锁时[长间]|等锁(?:了|已)|锁等待(?:已|时长|时间)|(?:已|在|实际)?等(?:待)?(?:这把|该|这道)?(?:行|写)?锁|"
             r"(?:最长已等|已等待)(?:了|约|大约)?\s*$"),
    ("事务", r"事务(?:已|共|时长|年龄|持续|历时)|idle in transaction|持锁(?:已|时长)|state=active|^(?:已)?持续|事务\s*$"),
    ("语句", r"等待(?:方)?语句|语句(?:最长)?(?:已)?运行|语句运行时[长间]"),
    ("锁等待上限", r"lockwait_timeout|(?:(?<=锁等待)|(?<=等锁))(?:时[长间])?的?(?:超时|上限|阈值)"),
    ("语句超时上限", r"statement_timeout|(?:(?<=语句)|(?<=单句)|(?<=查询))(?:执行)?(?:超时)?的?(?:上限|阈值)|(?:语句|单句|查询)(?:执行)?超时"),
    ("配置", r"(?<!锁等待)(?<!等锁)(?<!语句)(?<!单句)(?<!查询)(?<!执行)超时(?:上限|参数|配置|阈值)"),
    ("时段", r"(?<!接)(?<!靠)(?<!将)(?<!逼)近\s*$|最近\s*$|统计累计时长|故障窗口|评估时段"),
]
_QUERY_CONTEXT = ("查询", r"整条(?:查询|SQL|语句)|墙钟|此次执行|那次执行|历史(?:执行|耗时)|真实执行|SQL\s*耗时")
_ROWS_CONTEXT = [
    ("顺序扫描行", r"顺序扫描|顺扫"),
    ("随机扫描行", r"随机扫描|随机读"),
    ("节点产出行", r"(?:算子|节点)(?:实际)?(?:返回|产出|输出)"),
    ("过滤行", r"过滤(?:掉|了)?|移除|剔除"),
    ("返回行", r"(?<!节点)(?<!实际)(?<!估算)(?<!估计)(?<!预计)(?<!最多)(?<!至多)(?<!上限)(?<!只)(?<!仅)(?:返回|产出|输出)|(?<!估算)(?<!估计)(?<!预计)命中|查到|结果为|结果是"),
    ("目录估算行", r"(?<=目录)估算|当前表(?:中|有|仅|约|共)*|表规模"),
    ("估算行", r"(?:规划器)?(?:估算|估计|预计)(?:会|将|可|能)?(?:命中|返回|产出|输出|扫描|读取)?"),
    ("限制行", r"(?<!实际)(?<!实测)(?:取前|最多(?:取|返回|产出|输出)?|至多(?:取|返回|产出|输出)?|(?:仅|只)(?:取|返回)|再取|上限(?:取|返回|为)?|limit)\s*$"),
    ("扫描行", r"(?<!顺序)(?<!随机)扫描(?:了)?|扫了|读了"),
]
_ID = re.compile(r"(?<![A-Za-z0-9_])(?:id|主键(?:值)?)\s*(?:[=：:]|(?:等)?[为是])\s*(\d+)(?![\d.])", re.I)
_PID = re.compile(r"(?<![A-Za-z0-9_])(?:pid(?:\s*/\s*sessionid)?|sessionid|会话(?:号|编号)|(?:阻塞根|持锁|根)会话|会话(?=\s*\d{4,}))"
                  r"\s*(?:为|是|[=：:])?\s*(\d+)(?![\d.]|\s*[个条])", re.I)
_SQL_ID = re.compile(r"(?<![A-Za-z0-9_])(?:(?:unique_)?sql_id|(?:SQL|语句)\s*(?:编号|ID))\s*(?:为|是|[=：:])?\s*([+-]?\d+)", re.I)
_COST = re.compile(rf"(?:cost={_NUMBER}\.\.|(?:规划器)?代价上界\s*(?:为|是|[=：:])?\s*)({_NUMBER})", re.I)
_PLAN_TIME = re.compile(rf"\bactual time=({_NUMBER})\.\.({_NUMBER})", re.I)
_PLAN_ROWS = re.compile(r"\bactual time=[^\n)]*?\brows=(\d+)", re.I)
_EST_PLAN_ROWS = re.compile(rf"\bcost={_NUMBER}\.\.{_NUMBER}\s+rows=(\d+)", re.I)
_SQL_LIMIT = re.compile(r"\blimit\s+(\d+)(?=\s*(?:;|。|）|\)|$|offset\b|\n))", re.I)
_FILTERED = re.compile(r"Rows Removed by Filter:\s*(\d+)", re.I)


class Amount(NamedTuple):
    kind: str
    value: Fraction
    precision: Fraction
    text: str


def _amount(kind, number, scale=1, text="", approximate=False):
    number = number.replace(",", "")
    places = len(number.partition(".")[2])
    unit = Fraction(scale)
    precision = unit / 10 ** places if approximate or not places else 0
    return Amount(kind, Fraction(number) * unit, precision, text or number)


def _latest_kind(context, patterns, default):
    last, kind = -1, default
    for name, pattern in patterns:
        for match in re.finditer(pattern, context, re.I):
            if match.start() > last:
                last, kind = match.start(), name
    return kind


def _parse_cn_int(raw: str):
    if not raw or re.fullmatch(r"[一二两三四五六七八九]{2}", raw):
        return None
    total = section = current = 0
    for ch in raw:
        if ch in _CN_DIGITS:
            current = _CN_DIGITS[ch]
        elif ch in _CN_MULTI:
            mul = _CN_MULTI[ch]
            if mul == 10000:
                total += (section + (current or 1)) * mul
                section = current = 0
            else:
                section += (current or 1) * mul
                current = 0
        else:
            return None
    return total + section + current


def _time_kind(before, following, execution):
    if re.match(r"\s*(?:左右的?)?(?:配置)?(?:(?:锁等待|等锁|语句|单句)(?:执行)?(?:超时)?(?:上限|阈值)?|(?:超时)?(?:上限|阈值)|超时)", following):
        scope = before[-48:] + following[:24]
        if re.search(r"(?:语句|单句)(?:.{0,8})?超时|statement_timeout", scope, re.I):
            return "语句超时上限"
        if re.search(r"(?:锁等待|等锁)(?:.{0,10})?(?:超时|上限|阈值)|lockwait_timeout", scope, re.I):
            return "锁等待上限"
        if re.match(r"\s*(?:左右的?)?(?:配置)?(?:超时)?(?:上限|阈值)", following):
            return "配置"
    return _latest_kind(before, [_QUERY_CONTEXT, *_TIME_CONTEXT], "查询" if execution else "实测时间")


def _natural_amount(match, before, *, execution, num_override=None):
    number = str(num_override) if num_override is not None else match[1]
    unit = re.sub(r"\s+", "", match[2].lower())
    following = match.string[match.end():]
    approximate = bool(re.search(r"(?:约为?|大概|近似|接近|左右)\s*$", before) or re.match(r"\s*左右", following))
    if unit in _TIME_UNITS:
        return _amount(_time_kind(before, following, execution), number, _TIME_UNITS[unit], match[0], approximate)
    if unit in _MEMORY_UNITS:
        return _amount(_latest_kind(before, _STORAGE_CONTEXT, "容量"), number, _MEMORY_UNITS[unit], match[0], approximate)
    if "/" in unit or unit in ("tps", "qps", "rps", "iops") or (unit.startswith("笔") and re.search(r"每秒|每分钟", before)):
        return _amount("吞吐率", number, text=match[0], approximate=approximate)
    if unit.startswith("笔"):
        return _amount("笔", number, text=match[0], approximate=approximate)
    if unit in ("行", "条", "条记录", "条数据", "行记录", "行数据"):
        postfix = re.match(r"\s*(?:的)?(顺序扫描|随机扫描)", following)
        if postfix:
            kind = postfix[1] + "行"
        elif re.search(r"第\s*$", before):
            kind = "行标识"
        else:
            kind = _latest_kind(before, _ROWS_CONTEXT, "行")
            if kind == "限制行" and re.search(r"(?:实际|实测|已返回|实际返回|回滚|影响|扫描了|命中了)", re.split(r"[，,；;]", before)[-1]):
                kind = "行"
            elif (kind == "扫描行" and re.search(r"估算(?:执行)?计划|规划器估算|按估算", before)
                  and not re.search(r"实际|实测|语句级|扫了|扫描了", before)):
                kind = "估算行"
    elif unit in ("%", "％"):
        kind = "占比"
    elif unit in ("次", "页"):
        kind = unit
    elif unit.endswith("锁"):
        kind = unit.lstrip("个把")
    elif unit == "条阻塞链":
        kind = "阻塞链数"
    elif unit.startswith("条"):
        kind = "语句数"
    elif "活跃" in unit:
        kind = "活跃会话"
    elif "等待" in unit or "受阻" in unit:
        kind = "等待会话"
    else:
        kind = "会话"
    return _amount(kind, number, text=match[0], approximate=approximate)


def _extract_extra_line_amounts(line: str, *, execution: bool, answer: bool):
    if answer:
        for cm in _CN_AMOUNT.finditer(line):
            val = _parse_cn_int(cm[1])
            before = line[max(0, cm.start() - 60):cm.start()]
            if val is None or (val == 1 and not re.search(r"(?:共|合计|仅|只有|挡住|阻塞)\s*$", before)):
                continue
            amt = _natural_amount(cm, before, execution=execution, num_override=val)
            if amt.kind != "预计":
                yield amt
    for km in _CLOCK_RE.finditer(line):
        before = line[max(0, km.start() - 40):km.start()]
        if answer and re.search(r"(?:如|例如|比如|举例|避开|建议在|维护窗)[^，,]{0,12}$", before):
            continue
        mins = int(km[1]) * 60 + int(km[2])
        yield _amount("时刻", str(mins), text=km[0])


def _extract(text, *, execution=False, answer=False):
    for line in re.split(r"[。；;\n]", text.replace("`", "").replace("**", "")):
        object_fields = {m.span(1) for p in (_ID, _PID, _SQL_ID) for m in p.finditer(line)}
        for match in _AMOUNT.finditer(line):
            before = line[max(0, match.start() - 100):match.start()]
            amount = _natural_amount(match, before, execution=execution)
            if match.span(1) in object_fields or match[2] == "条" and amount.kind == "行":
                continue
            if answer and amount.kind in ("会话", "等待会话", "活跃会话") and amount.value == 0:
                if re.search(r"(?:目标|复查|降至|降到|回到|归零)[^，,]{0,18}$", before):
                    continue
            if not (match[2] in ("次", "条") and re.search(r"第\s*$", before)):
                yield amount
        yield from _extract_extra_line_amounts(line, execution=execution, answer=answer)
        for pattern, kind in ((_ID, "行标识"), (_PID, "会话编号"), (_SQL_ID, "语句编号"), (_COST, "代价上界"),
                              (_FILTERED, "过滤行"), (_PLAN_ROWS, "节点产出行"), (_EST_PLAN_ROWS, "估算行")):
            for match in pattern.finditer(line):
                yield _amount(kind, match[1], text=match[0])
        if not answer:
            for match in _SQL_LIMIT.finditer(line):
                yield _amount("限制行", match[1], text=match[0])
        for match in _PLAN_TIME.finditer(line):
            for value in match.groups():
                yield _amount("算子", value, ".001", match[0])
        for match in re.finditer(r"(\d+)\s*/\s*(\d+)\s*(?:个)?活跃", line):
            yield _amount("等待会话", match[1], text=match[0])
            yield _amount("活跃会话", match[2], text=match[0])
        for match in re.finditer(r"(下游受阻|等锁会话|活跃会话)\s*(\d+)\s*[个条]", line):
            kind = "活跃会话" if match[1] == "活跃会话" else "等待会话"
            yield _amount(kind, match[2], text=match[0])


_TIME_KINDS = frozenset(name for name, _ in [_QUERY_CONTEXT, *_TIME_CONTEXT]) | {"实测时间"}
_TIME_SETTINGS = {"配置", "锁等待上限", "语句超时上限"}
_MEASURED_TIMES = _TIME_KINDS - _TIME_SETTINGS - {"预计", "阶段", "时段", "数据库累计"}
_ROW_KINDS = ({name for name, _ in _ROWS_CONTEXT} - {"估算行", "目录估算行", "限制行"}) | {"行"}


def _supported(claim, observed):
    kinds = {claim.kind}
    if claim.kind == "实测时间":
        kinds = _MEASURED_TIMES
    if claim.kind == "配置":
        kinds = _TIME_SETTINGS
    if claim.kind in ("估算行", "目录估算行"):
        kinds = {"估算行", "目录估算行"}
    if claim.kind == "行":
        kinds = _ROW_KINDS
    if claim.kind == "会话":
        kinds = {"会话", "等待会话", "活跃会话"}
    if claim.kind == "容量":
        kinds = _STORAGE_KINDS
    for fact in observed:
        if fact.kind not in kinds:
            continue
        if claim.value == fact.value:
            return True
        if claim.precision and claim.value > 0 and claim.kind in _TIME_KINDS | _STORAGE_KINDS | {"占比"}:
            # 十进制四舍五入到回答实际显示的位数；次数、行数、编号始终逐个精确比对。
            deviation = 2 * (fact.value - claim.value)
            if -claim.precision <= deviation < claim.precision:
                return True
    return False


def login_setting_catalog(calls):
    """允许模型在最终回答中如实提及本轮 login.py 建档测得的配置超时上限(如单句超时 60s)。"""
    return {
        amt for script, _, output in calls
        if script == "gaussdb-login/scripts/login.py"
        for amt in _extract(output) if amt.kind in _TIME_SETTINGS
    }


def ungrounded_disaster_claims(answer: str, source: str, question: str = "") -> list[str]:
    """拦截无依据凭空断言外部业务停工/资损既成事实或虚构应用名的句子。"""
    basis = (question or "") + "\n" + (source or "")
    basis_lower = basis.lower()
    generic = {"故障", "问题", "异常", "当前", "本次", "此次", "整个", "全部", "整体", "业务", "系统", "应用", "服务", "核心"}
    bad: list[str] = []
    for m in _UNGROUNDED_DISASTER.finditer(answer):
        phrase = m[1]
        terms = [t for t in re.findall(r"[\u4e00-\u9fff]{2,4}", phrase) if t not in generic]
        if not terms or any(t not in basis for t in terms):
            bad.append(m[0])
    for m in _UNGROUNDED_APP.finditer(answer.replace("`", "").replace("**", "")):
        if m[1].lower() not in basis_lower:
            bad.append(m[0])
    return bad


def missing_claims(answer, source, *, execution=False, catalog=(), question=""):
    facts = set(_extract(source, execution=execution)).union(catalog)
    # 唯一活跃会话正在等待同一个实测阻塞根，此时只能组成一条阻塞链。
    roots = set(re.findall(r"阻塞根会话\s*(\d+)[^。\n]*?挡住\s*1\s*个等待会话", source))
    if len(roots) == 1 and re.search(r"(?<!\d)1\s*/\s*1\s*个?活跃会话在等锁", source):
        facts.add(_amount("阻塞链数", "1"))
    out = [c.text for c in _extract(answer, execution=execution, answer=True) if not _supported(c, facts)]
    out.extend(ungrounded_disaster_claims(answer, source, question))
    return out


def table_catalog(calls, table):
    """同一张表的目录行数、页数、大小可以作背景，不能证明某条语句返回或扫描了多少行。"""
    summary = re.compile(r"(?<![\w.])app\." + re.escape(table) + rf"\s+当前\s*{_NUMBER}\s*页，"
                         rf"目录估算\s*{_NUMBER}\s*行，目录返回的总大小\s*{_NUMBER}\s*MB", re.I)
    return {amount for script, _, output in calls if script == "gaussdb-sqltune/scripts/sqltune.py"
            for hit in summary.finditer(output) for amount in _extract(hit[0])}


def matches_prefix_query(query, record, table, column, prefix):
    """占位文本需要实际谓词的绑定值作证，不能从相同的归一化编号借用另一次执行。"""
    query = query.strip().rstrip(";").strip()
    shape = (r'SELECT\s+\*\s+FROM\s+(?:"?app"?\.)?"?' + re.escape(table) + r'"?\s+WHERE\s+"?'
             + re.escape(column) + r'"?\s+LIKE\s+(?P<value>\?|\$\d+|\'.*?\')')
    matched = re.fullmatch(shape, query, re.I | re.S)
    if not matched:
        return False
    pattern = r"(?im)^\s*Filter:[^\n]*?\b" + re.escape(column) + r"\b[^\n]*?(?:~~|\bLIKE)\s*'([^']*)'"
    literals = {value for value in re.findall(pattern, record) if value != "***"}
    if literals and literals != {prefix}:
        return False
    return matched["value"] == "'" + prefix + "'" if matched["value"].startswith("'") else literals == {prefix}


def execution_sections(output):
    """将 explain 的 Markdown 或 JSON 输出还原为（历史 SQL，同次执行的原文）。"""
    if output.startswith("{"):
        try:
            payload = json.loads(output)
        except ValueError:
            return
        if isinstance(payload, dict):
            for part in (payload, payload.get("history")):
                if isinstance(part, dict) and part.get("plan_kind") == "actual_history":
                    fields = [part.get(k) for k in ("sql", "source", "plan")]
                    if all(isinstance(field, str) and field for field in fields):
                        yield fields[0], "来源：" + fields[1] + "\n" + fields[2]
        return
    sql = re.search(r"(?ms)^## SQL\s*\n(.+?)(?=^## |\Z)", output)
    if not sql:
        return
    query = re.sub(r"(?im)^\s*```(?:sql)?\s*$", "", sql[1]).strip()
    header = re.compile(r"(?m)^[> \t]*计划性质[：:]\s*这是当时实际执行的[^\n]*")
    for match in header.finditer(output):
        section = re.split(r"(?m)^#{1,3}\s|^[> \t]*计划性质[：:]", output[match.end():], 1)[0]
        yield query, match[0] + section


def returned_rows(record):
    header = re.search(r"来源[^\n]*?返回\s*(\d+)\s*行", record)
    match = header or _PLAN_ROWS.search(record)
    return match[1] if match else None


def historical_elapsed(record):
    hit = re.search(rf"来源[：:][^\n]*?[,，]\s*耗时\s*({_NUMBER})\s*(ms|毫秒|秒|s)(?![A-Za-z])", record, re.I)
    return _amount("查询", hit[1], _TIME_UNITS[hit[2].lower()], hit[0]) if hit else None


def mentions_scan_count(answer, record, scan):
    kind = "随机扫描行" if scan.startswith("Index") else "顺序扫描行"
    counts = [m for m in _extract(record, execution=True) if m.kind == kind]
    return not counts or any(c.kind == kind and _supported(c, counts)
                             for c in _extract(answer, execution=True, answer=True))


def mentions_elapsed(answer, fact):
    return any(claim.kind == "查询" and _supported(claim, [fact])
               for claim in _extract(answer, execution=True, answer=True))


def legacy_criterion(traj, source, table, column, prefix):
    """保留旧按语义口径比对的接口，用于复算旧评测。"""
    from gsdb_rk import (_BRIEF_HEAD, _diagnose_subcommand, final_answer, observed_query_records,
                         successful_skill_calls, user_question)
    answer = final_answer(traj)
    if source == "plan":
        records = [record for _, record in observed_query_records(traj, table, column, prefix)]
        catalog = table_catalog(successful_skill_calls(traj, catalog=True), table)
        missing = min((missing_claims(answer, record, execution=True, catalog=catalog, question=user_question(traj))
                       for record in records), key=len, default=["缺少原查询的真实执行记录"])
    else:
        calls = list(successful_skill_calls(traj))
        renders = [body for script, args, body in calls if script == "gaussdb-diagnose/scripts/diagnose.py"
                   and _diagnose_subcommand(args) == "render" and body.startswith(_BRIEF_HEAD)]
        if source == "brief" or renders:
            if not renders:
                return {"score": False, "reasoning": "缺少通过证据门的本轮写作素材"}
            body = re.split(r"(?m)^### (?:正文禁提|写作要求)", renders[-1], 1)[0]
            extra_cfg = login_setting_catalog(calls)
        else:
            body = "\n".join(body for _, _, body in calls)
            extra_cfg = ()
        missing = missing_claims(answer, body, catalog=extra_cfg, question=user_question(traj))
    return {"score": not missing, "reasoning": "无法按同一口径核对：" + "、".join(missing) if missing else "数字与本轮依据相符"}
