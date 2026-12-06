"""把回答和回包中的数量还原为可比较的值，保留日期、版本和标识原意。"""
from __future__ import annotations

import re
import unicodedata
from decimal import Decimal
from fractions import Fraction
from typing import NamedTuple


class Number(NamedTuple):
    kind: str
    value: object
    place: Fraction
    text: str


_DIGITS = dict(zip("零〇○一二两三四五六七八九", (0, 0, 0, 1, 2, 2, 3, 4, 5, 6, 7, 8, 9)))
_MAG = {"十": 10, "百": 100, "千": 1000, "万": 10000, "亿": 100000000}
_ZH = r"[零〇○一二两三四五六七八九十百千万亿]+(?:点[零〇○一二三四五六七八九]+)?"
_NUM = r"(?:[0-9]{1,3}(?:,[0-9]{3})+|[0-9]+)(?:\.[0-9]+)?(?:[eE][+-]?\d+)?"
_CALL_COUNT = r"(?P<count>(?:[0-9]+|[零〇○一二两三四五六七八九十百千万亿]+)\s*次)"
_FUNCTION_NAME = r"(?P<fn>[a-zA-Z_][a-zA-Z0-9_]*(?:\.[a-zA-Z_][a-zA-Z0-9_]*)?)"
_SQL_CALL_CLAIMS = (
    re.compile(rf"(?:做|调用|执行|计算)(?:了)?\s*{_CALL_COUNT}\s*(?:函数\s*)?{_FUNCTION_NAME}"),
    re.compile(rf"{_FUNCTION_NAME}\s*(?:函数)?\s*(?:被)?(?:调用|执行|计算)(?:了)?\s*{_CALL_COUNT}"),
    re.compile(rf"(?:调用|执行|计算)(?:了)?\s*{_FUNCTION_NAME}\s*(?:函数)?\s*{_CALL_COUNT}"),
)
_SQL_REPEAT_DETAIL = re.compile(
    rf"\s*\(\s*先\s*(?:(?:调用|计算|执行)\s*)?{_FUNCTION_NAME}\s*\([^()\n。；;]*\)"
    rf"\s*,\s*(?:再|然后)\s*(?:对[^,()\n。；;]{{1,40}}?)?(?:再|重新)?(?:计算|调用|执行|算|做)\s*"
    rf"{_CALL_COUNT}(?=\s*\))", re.I)
_SPOKEN_DURATION = re.compile(r"(?<![A-Za-z0-9_.点])([0-9]+|[零〇○一二两三四五六七八九十百千万亿]+)"
                              r"\s*(?:分(多)钟|(多|来(?=\s*(?:分钟|小时|秒钟|秒)))\s*(分钟|小时|秒钟|秒|页))")
_TIME = {"ns": "1e-9", "纳秒": "1e-9", "μs": "1e-6", "us": "1e-6", "微秒": "1e-6",
         "ms": ".001", "毫秒": ".001", "s": 1, "sec": 1, "secs": 1, "second": 1, "seconds": 1, "秒": 1, "秒钟": 1,
         "min": 60, "mins": 60, "minute": 60, "minutes": 60, "分钟": 60, "h": 3600, "hr": 3600, "hour": 3600,
         "hours": 3600, "小时": 3600, "钟头": 3600, "天": 86400, "日": 86400, "days": 86400,
         "day": 86400, "周": 604800, "星期": 604800, "week": 604800, "weeks": 604800}
_SIZE = {"b": 1, "byte": 1, "bytes": 1, "字节": 1}
for _i, _p in enumerate("kmgtpe", 1):
    _SIZE.update({_p + u: 1024 ** _i for u in ("b", "ib")})
_UNITS = {**{u: ("时间", Fraction(s)) for u, s in _TIME.items()},
          **{u: ("字节", Fraction(s)) for u, s in _SIZE.items()},
          "%": ("百分比", 1), "‰": ("百分比", Fraction(1, 10)), "个百分点": ("百分点", 1),
          "倍": ("倍数", 1), "bps": ("比特率", 1), "kbps": ("比特率", 1000),
          "mbps": ("比特率", 1000000), "gbps": ("比特率", 1000000000)}
_COUNTS = ("个 条 行 页 次 项 台 笔 份 张 名 户 颗 只 块 对 把 核 组 路 轮 件 位 层 种 套 级 字 部 "
           "批 笔数 个数 会话 连接 节点 实例 分片 分区 副本 表 索引 事务 记录 订单 请求 用户 "
           "包 线程 进程 文件 样本 交易 元 角 分钱 万元 字符 年 月 周期 公斤 千克 吨 米 公里 笼 株 单 "
           "人 本 张 封 副 排 帧 道 桶 包 瓶 磁盘 核心 页块 分钟数 "
           "requests rows pages blocks calls nodes users records connections sessions cores workers").split()
for _u in _COUNTS:
    _UNITS.setdefault(_u, ("计数", 1))
for _u in ("qps", "tps", "rps", "iops"):
    _UNITS[_u] = ("计数/秒", 1)
_UNITS.update({"元": ("人民币", 1), "万元": ("人民币", 10000), "角": ("人民币", Fraction(1, 10)),
               "分钱": ("人民币", Fraction(1, 100)), "美元": ("美元", 1), "公斤": ("质量", 1),
               "千克": ("质量", 1), "克": ("质量", Fraction(1, 1000)), "吨": ("质量", 1000),
               "米": ("距离", 1), "公里": ("距离", 1000), "mhz": ("频率", 1000000), "ghz": ("频率", 1000000000)})


def _alternatives(choices):
    return "|".join(re.escape(w) + (r"(?![a-zA-Z])" if w[-1].isascii() and w[-1].isalpha() else "")
                    for w in sorted(choices, key=len, reverse=True))


_UNIT = _alternatives(_UNITS)
_DEN = _alternatives(_TIME)
_DURATION_EXPR = rf"{_NUM}\s*(?:{_DEN})"
_DURATION_VALUE = re.compile(rf"({_NUM})\s*({_DEN})", re.I)
_HALF_MINUTE = re.compile(r"(?<![A-Za-z0-9_.:点])([0-9]+|[零〇○一二两三四五六七八九十百千万亿]+)\s*分(?:钟)?\s*半")
_DURATION_ALIAS = re.compile(rf"(?P<base>{_DURATION_EXPR})\s*\(\s*(?:(?:大约|约|大概|近似)(?:为)?\s*)?$", re.I)
_TABLE_NAME = re.compile(r"(?<![A-Za-z_0-9])([a-z_][a-z_0-9$]*\.[a-z_][a-z_0-9$]*)(?![A-Za-z_0-9])", re.I)
_WAITER_STATEMENT = re.compile(r"(?:等待(?:方|会话)|被阻塞(?:方|会话))(?:的)?(?:语句|请求|更新)")
_MEASURED_WAITER = re.compile(_WAITER_STATEMENT.pattern + rf"[^,。；;\n\d]{{0,16}}(?P<value>{_DURATION_EXPR})", re.I)
_ACTUAL_WAIT = re.compile(r"(?:实际(?:等锁|锁等待)|等锁|锁等待)(?:时长|用时|时间)")
_LOCK_AGE_LINE = re.compile(rf"(?m)^\s*(?:[-*]\s*)?(?:\[E\d+\]\s*)?阻塞根会话\s+\d+\s*\([^()\n]*?"
                            rf"事务已持续\s*(?P<held>{_DURATION_EXPR})[^()\n]*\)\s*挡住\s*\d+\s*个等待会话\s*"
                            rf"\(等待方语句最长已运行\s*(?P<waiting>{_DURATION_EXPR})\)", re.I)
_AGE_DIFFERENCE = re.compile(rf"(?:两者|二者|两个(?:开始(?:时刻|时间)|起点|年龄)|两项年龄)\s*"
                             rf"(?:(?:的)?(?:起点|起始时刻|开始时间|年龄))?\s*(?:只|仅)?(?:相差|差了?|差值为)"
                             rf"\s*(?:约为?|大约|大概)?\s*(?P<delta>{_DURATION_EXPR})", re.I)
_HOLDER = re.compile(r"(?:持锁方|锁主|阻塞方|持锁)(?:的)?事务|事务(?:已持续|开始|年龄)")
_WAITER = re.compile(r"(?:等待方|被阻塞方|等待)(?:的)?语句|语句(?:最长已运行|开始|年龄)")
_AMOUNT = re.compile(rf"(?P<n>[+-]?{_NUM}|负?{_ZH}|半)(?P<mag>\s*(?:百万|千万|[万亿]))?"
                     rf"(?:[ \t]*(?P<u>{_UNIT})(?:[ \t]*/[ \t]*(?P<den>{_DEN}))?)?", re.I)
_RANGE = re.compile(rf"([+-]?{_NUM})\s*(?:[–—~～至到]|(?<=\d)-(?=\d))\s*(?=[+-]?{_NUM}\s*(?:{_UNIT}))", re.I)
_STAMP = re.compile(r"(?<!\d)(?:(?P<year>\d{4})[-/.年](?P<month>\d{1,2})[-/.月](?P<day>\d{1,2})日?"
                    r"|(?P<hr>[01]?\d|2[0-3]):(?P<min>[0-5]\d)(?::(?P<sec>[0-5]\d)(?:\.\d+)?)?)(?!\d)")
_DATE_CLOCK = re.compile(r"(?<!\d)(\d{4})[-/.年](\d{1,2})[-/.月](\d{1,2})日?[ T]+"
                         r"([01]?\d|2[0-3]):([0-5]\d)(?::([0-5]\d)(?:\.\d+)?)?(?!\d)")
_VERSION = re.compile(r"(?<![\w.])v?(?:[0-9]+\.){2,}[0-9]+(?:\s*(?:-|\()?\s*(?:rc|beta|alpha)\s*[0-9]+\)?)?", re.I | re.ASCII)
_NAMED_VERSION = re.compile(r"(?:(?:版本|version|openGauss(?:-lite)?)\s*[为是:=]?\s*|(?<![a-zA-Z0-9_])v)"
                            r"(\d+(?:\.\d+)?)(?![a-zA-Z0-9_.])", re.I)
_ID = re.compile(r"(?<![a-zA-Z0-9_])[a-zA-Z0-9_]+(?:[-_.][a-zA-Z0-9_]+)*(?![a-zA-Z0-9_])")
_ID_COMPACT = re.compile(r"[a-zA-Z]|_")
_IDEOGRAPH = re.compile(r"[\u3400-\u9fff]")
_HOUR_NUM = r"(?:\d{1,2}|[零〇一二两三四五六七八九十]{1,3})"
_CHINESE_CLOCK = re.compile(rf"(凌晨|上午|中午|下午|傍晚|晚上)?\s*({_HOUR_NUM})\s*[点时]\s*"
                            rf"({_HOUR_NUM})\s*分(?:\s*({_HOUR_NUM})\s*秒)?")
_HOUR_CLOCK = re.compile(rf"(凌晨|上午|中午|下午|傍晚|晚上|午夜)?\s*({_HOUR_NUM})[点时]"
                         r"(半|一刻|三刻|整|钟|(?=开始|起|左右|之前|之后|突然))?")
_CN_DATE = re.compile(rf"([二〇零一三四五六七八九]{{4}})年({_HOUR_NUM})月({_HOUR_NUM})[日号]")


def plain(text):
    text = unicodedata.normalize("NFKC", (text or "").replace("，", ", ")).replace("−", "-").replace("µ", "μ")
    text = re.sub(r"</?(?:font|span|strong|em)\b[^>]*>|\*\*|`", "", text, flags=re.I)
    text = re.sub(r"(\d+/\d+),(?=\d{3}%)", r"\1, ", text)
    text = re.sub(r"(\d+(?:\.\d+)?)M(?=\s*级?(?:配对|行|条|个|次|请求))", r"\1 百万", text)
    text = re.sub(r"(\d+(?:\.\d+)?)([KMGTPE])(?![a-zA-Z])", r"\1 \2B", text)
    text = re.sub(r"(?<![a-zA-Z\d])(\d+)m(\d+)s\b", lambda m: str(60 * int(m[1]) + int(m[2])) + " 秒", text)
    return text


def _chinese(n):
    if n == "半":
        return Fraction(1, 2)
    if n.startswith("负"):
        return -_chinese(n[1:])
    i, _, dec = n.partition("点")
    if not any(ch in _MAG for ch in i):
        whole = int("".join(str(_DIGITS[c]) for c in i))
    else:
        total = group = val = 0
        for c in i:
            if c in _DIGITS:
                val = _DIGITS[c]
            elif c in "万亿":
                total += (group + val or 1) * _MAG[c]
                group = val = 0
            else:
                group += (val or 1) * _MAG[c]
                val = 0
        whole = total + group + val
    decimal = "".join(str(_DIGITS[c]) for c in dec)
    return Fraction(f"{whole}.{decimal}" if decimal else whole)


def _decimal(n):
    val = Decimal(n.replace(",", ""))
    # 极端指数或巨大整数无法成为数据库的实测值，按原字面量核对。
    if abs(val.as_tuple().exponent) > 300 or val.adjusted() > 300:
        raise ValueError("超出可换算范围")
    return Fraction(val), Fraction(10) ** val.as_tuple().exponent


def _identifier(s):
    return Number("标识", s.casefold(), 0, s)


def _int_word(n):
    return int(n) if n.isascii() else int(_chinese(n))


def _duration_value(text):
    m = _DURATION_VALUE.fullmatch(text)
    value, place = _decimal(m[1])
    scale = Fraction(_TIME[m[2].lower()])
    return value * scale, place * scale


def lock_age_pairs(body):
    """只从同一条阻塞观测的两个明确角色提取年龄。"""
    for m in _LOCK_AGE_LINE.finditer(plain(body)):
        yield _duration_value(m["held"])[0], _duration_value(m["waiting"])[0]


def actual_wait_durations(text):
    for match in re.finditer(_ACTUAL_WAIT.pattern + rf"\s*(?:为|是|[:：])?\s*({_DURATION_EXPR})", plain(text), re.I):
        yield _duration_value(match[1])[0]


def _spoken_interval(text, m):
    n = _int_word(m[1])
    unit = m[4] or "分钟"
    step = 10 ** (len(str(n)) - len(str(n).rstrip("0"))) if m[3] and n else 1
    before = text[max(0, m.start() - 400):m.start()].split("\n\n")[-1]
    if unit == "页":
        direct = re.search(_TABLE_NAME.pattern + r"\s*(?:表)?\s*(?:当前|约|共有|有)?\s*$", before, re.I)
        tables = {direct[1].casefold()} if direct else {table.casefold() for table in _TABLE_NAME.findall(before)}
        return Number("表页数范围", (tuple(sorted(tables)), n, n + step), 0, m[0])
    scale = _TIME[unit]
    lower, upper = n * scale, (n + step) * scale
    if m[3] == "来":
        return Number("时长范围", (lower, upper, scale), 0, m[0])
    clause = re.split(r"[。,；;\n]", before)[-1]
    if _ACTUAL_WAIT.search(clause):
        return Number("等锁实耗范围", (lower, upper), 0, m[0])
    prior = list(_MEASURED_WAITER.finditer(before))
    restates = re.search(r"(?:现在|目前)(?:已)?(?:被压到|拖到|延长至|耗时)", clause)
    if _WAITER_STATEMENT.search(clause) or (restates and prior):
        reference = _duration_value(prior[-1]["value"]) if restates and prior else ()
        return Number("等待方语句时长范围", (lower, upper, reference), 0, m[0])
    return Number("时长范围", (lower, upper, 0), 0, m[0])


def _lock_difference_claims(text):
    for delta in _AGE_DIFFERENCE.finditer(text):
        context = text[max(0, delta.start()-320):delta.start()].split("\n\n")[-1]
        before = re.split(r"[,，。；;\n]", context)[-1]
        wait_time = r"(?:实际(?:已)?(?:等锁|锁等待|等待)(?:用时|时长|时间)?|(?:等锁|锁等待)(?:用时|时长|时间))"
        if (re.search(wait_time + r"\s*(?:等于|就是|为|是|=)\s*(?:这)?$", before)
                or re.match(r"\s*[,，]?\s*(?:即为?|就是|也就是|等于|正是)\s*" + wait_time, text[delta.end():])):
            continue
        roles = {}
        for clause in re.split(r"[,，。；;\n]|(?:与|和|而)", context):
            held, waiting = bool(_HOLDER.search(clause)), bool(_WAITER.search(clause))
            numbers = list(_DURATION_VALUE.finditer(clause))
            if held != waiting and len(numbers) == 1:
                roles["held" if held else "waiting"] = _duration_value(numbers[0][0])
        if len(roles) == 2:
            details = (*roles["held"], *roles["waiting"], *_duration_value(delta["delta"]))
            yield delta.span("delta"), Number("同次阻塞年龄差", details, 0, delta["delta"])


def _hour(m):
    hour = _int_word(m[2])
    if m[1] in ("下午", "傍晚", "晚上", "中午") and 1 <= hour < 12:
        hour += 12
    if m[1] in ("凌晨", "午夜") and hour == 12:
        hour = 0
    return hour


def _sql_call_claims(text):
    # “每行都做两次 MD5”中的两次确指表达式内的调用；运行次数和一般操作建议沿用计数规则。
    for pattern in _SQL_CALL_CLAIMS:
        for m in pattern.finditer(text):
            context = re.split(r"[。；;\n]", text[max(0, m.start() - 75):m.start()])[-1] + m[0]
            name = m["fn"].casefold()
            if name in {"sql", "ddl", "dml", "select", "insert", "update", "delete", "query", "io", "cpu"}:
                continue
            if not re.search(r"每行|逐行|表达式|函数|SQL|语句中", context, re.I):
                continue
            before = text[max(0, m.start() - 1000):m.start()]
            named = re.search(r"(?:sql[_ -]*id|语句编号)\s*[:：=]?\s*(\d{3,})[^\n。；]{0,100}$", before, re.I)
            # 报告常在上方用独立一行点名 sql_id，紧接完整 SQL，再解释这段表达式。
            if not named:
                named = re.search(r"(?:^|\n)[^\n。；]{0,90}(?:——|sql[_ -]*id\s*[:：=]?)\s*(\d{3,})"
                                  r"[^\n。；]*\n+\s*sql\n(?:(?!\n\s*sql\n|\n#{1,6} ).){1,800}$", before, re.I | re.S)
            n = _int_word(m["count"].replace("次", "").strip())
            clause = re.split(r"[。；;\n]", before)[-1]
            repeat = clause.rstrip().endswith("再") and re.search(
                r"(?<![A-Za-z0-9_])" + re.escape(name) + r"\s*\(", clause, re.I)
            kind = "SQL嵌套外层次数" if repeat else "SQL函数次数"
            sql_id = named[1] if named else None
            yield m.span("count"), Number(kind, (sql_id, name, n), 0, m["count"])
            # 紧随总数的括号可先点名内层函数，再省略外层函数名。
            detail = _SQL_REPEAT_DETAIL.match(text, m.end())
            if detail and detail["fn"].casefold() == name:
                count = _int_word(detail["count"].replace("次", "").strip())
                yield detail.span("count"), Number("SQL嵌套外层次数", (sql_id, name, count), 0, detail["count"])


def _atomic(text, claims):
    if claims:
        yield from _sql_call_claims(text)
        yield from _lock_difference_claims(text)
    for m in _HALF_MINUTE.finditer(text):
        before = text[max(0, m.start() - 80):m.start()]
        value = Fraction(_int_word(m[1]) * 60 + 30)
        place = 30 if re.search(r"(?:大约|约|大概|近似)(?:为)?\s*$", before) else 0
        base = _DURATION_ALIAS.search(before) if claims else None
        if base:
            # 341 秒（约 5 分半）中的两个写法必须落在同一实测时长上。
            parent, parent_place = _duration_value(base["base"])
            yield m.span(), Number("同值时长换算", (parent, parent_place, value, place), 0, m[0])
        else:
            yield m.span(), Number("时间", value, place, m[0])
    for m in _DATE_CLOCK.finditer(text):
        yield m.span(), Number("日期时刻", tuple(int(s) for s in m.groups() if s), 0, m[0])
    for m in _CN_DATE.finditer(text):
        yield m.span(), Number("日期", tuple(_int_word(w) for w in m.groups()), 0, m[0].strip())
    for m in _CHINESE_CLOCK.finditer(text):
        values = (_hour(m), *(_int_word(w) for w in m.groups()[2:] if w))
        yield m.span(), Number("时刻", values, 0, m[0].strip())
    for m in _HOUR_CLOCK.finditer(text):
        if m[1] or m[3] is not None:
            minutes = {"半": 30, "一刻": 15, "三刻": 45}.get(m[3], 0)
            yield m.span(), Number("时刻", (_hour(m), minutes), 0, m[0].strip())
    for m in _STAMP.finditer(text):
        if m["year"]:
            key = tuple(int(m[k]) for k in ("year", "month", "day"))
            yield m.span(), Number("日期", key, 0, m[0])
        else:
            key = tuple(int(n) for n in (m["hr"], m["min"], m["sec"]) if n is not None)
            yield m.span(), Number("时刻", key, 0, m[0])
    for m in _VERSION.finditer(text):
        yield m.span(), Number("版本", re.sub(r"[-()\s]", "", m[0].lower().lstrip("v")), 0, m[0])
    for m in _NAMED_VERSION.finditer(text):
        yield m.span(1), Number("版本", m[1], 0, m[1])
    for m in _ID.finditer(text):
        token = m[0]
        if not _ID_COMPACT.search(token) or not any(c.isdigit() for c in token):
            continue
        if re.fullmatch(rf"[+-]?{_NUM}(?:{_UNIT})?", token, re.I):
            continue
        yield m.span(), _identifier(token) if re.search(r"\d{3}", token) else None


def _number(m, unit, before):
    n = m["n"]
    is_cn = bool(_IDEOGRAPH.search(n)) or n == "〇"
    magnitude = (m["mag"] or "").strip()
    scale = {"百万": 1000000, "千万": 10000000}.get(magnitude, _MAG.get(magnitude, 1))
    if is_cn:
        value = _chinese(n)
        place = Fraction(1, 10 ** len(n.partition("点")[2]))
    else:
        value, place = _decimal(n)
    kind, multiplier = _UNITS.get(unit, ("数值", 1))
    if kind == "倍数" and re.search(r"CPU\s*(?:时间|time)?\s*(?:是|为|/|与)\s*(?:实际)?"
                                  r"(?:耗时|elapsed(?: time)?)\s*(?:的)?\s*(?:约|大约)?\s*$", before, re.I):
        kind = "CPU耗时倍数"
    prefix = re.search(rf"每\s*({_DEN})(?:钟)?[^\s，,。；;\d]{{0,6}}\s*$", before, re.I)
    if m["den"] or prefix:
        denominator = (m["den"] or prefix[1]).lower()
        multiplier /= Fraction(_TIME[denominator])
        kind = kind.split("/")[0] + "/秒"
    if before.endswith("百分之"):
        kind = "百分比"
    if re.search(r"(?:编号|主键|(?:sql_)?id|pid|sessionid)\s*(?:约为?|为|是|[:=])?\s*$", before, re.I):
        if not unit:
            return Number("数字标识", value * scale, 0, m[0].strip())
    approximate = re.search(r"(?:大约|约|大概|近似)(?:为|有)?\s*$", before)
    if unit and approximate and re.fullmatch(r"[+-]?[1-9][\d,]*0", n):
        # “约 1200 万行”按最末非零位表示精度；显式小数位、精确量及编号不扩宽。
        integer = n.replace(",", "")
        place *= 10 ** (len(integer) - len(integer.rstrip("0")))
    if re.search(r"(?:精确|准确|恰好)(?:为|是)?\s*$", before):
        place = 0
    factor = scale * multiplier
    return Number(kind, value * factor, place * factor, m[0].strip())


def _wanted(m, fact, before, after):
    n = m["n"]
    if fact.kind == "数值":
        return abs(fact.value) >= 100 or sum(c.isdigit() for c in n) >= 3
    if n in ("一", "两") and re.search(r"(?:同|每|逐|另|哪|这|那|再|做|进行|执行|下|任|第|单)$", before):
        return False
    if n == "一" and fact.kind == "计数" and not re.search(r"(?:共|仅|只|合计|剩|有|出现|挡住|阻塞)\s*$", before):
        # 一条语句、一笔事务、再查一次等处的“一”也承担不定冠词作用。
        return False
    if before.endswith(("数", "几")) and n.startswith(("十", "百", "千", "万")):
        return False
    return True


def scan(text, *, claims, select=None):
    text = plain(text)
    # 范围两个端点继承同一单位。保留空白和前置符号以免把分隔符误读成负数。
    text = _RANGE.sub(lambda m: m[1] + re.match(rf"[+-]?{_NUM}\s*({_UNIT})", text[m.end():], re.I)[1] + " 到 ", text)
    occupied = bytearray(len(text))
    for (start, end), val in _atomic(text, claims):
        if not any(occupied[start:end]):
            occupied[start:end] = b"\1" * (end - start)
            if val is not None and (select is None or select(val, text[:start], text[end:])):
                yield val
    for m in _SPOKEN_DURATION.finditer(text):
        if not any(occupied[m.start():m.end()]):
            occupied[m.start():m.end()] = b"\1" * (m.end() - m.start())
            val = _spoken_interval(text, m)
            if select is None or select(val, text[:m.start()], text[m.end():]):
                yield val
    for m in _AMOUNT.finditer(text):
        if any(occupied[m.start():m.end()]):
            continue
        before, after = text[max(0, m.start() - 24):m.start()], text[m.end():]
        n = m["n"]
        if any(c in _DIGITS for c in n) and len(n) > 1 and all(c in _DIGITS for c in n) and not ("零" in n or "〇" in n):
            if len(n) < 3:
                continue
        if not m["u"] and n in ("千", "万", "亿", "百") and not m["mag"]:
            continue
        try:
            fact = _number(m, (m["u"] or "").lower(), before)
        except ValueError:
            yield _identifier(m[0])
            continue
        if not claims and n in _DIGITS and not m["u"] and not re.search(r"(?:为|是|有|共|合计|等于|:)\s*$", before):
            continue
        if select is not None and not select(fact, text[:m.start()], after):
            continue
        if not claims or _wanted(m, fact, before, after):
            yield fact
