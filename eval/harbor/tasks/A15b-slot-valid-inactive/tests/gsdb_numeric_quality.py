"""质量分只检查回答中明确写成实测的数字。支持同轮数值换算与基本算术。"""
from __future__ import annotations

import ast
import operator
import re
from bisect import bisect_left
from collections import defaultdict
from datetime import datetime
from decimal import Decimal
from fractions import Fraction


_SQL = r"(?:select|with|insert|update|delete|set|alter|create|where|limit|order\s+by)\b"
_LITERAL = r"[+-]?\d+(?:\.\d+)?"
_APPROX = re.compile(r"(?:大约|约|大概|近似|接近|将近|近乎|近|粗估|估计约|~|≈)\s*(?:为|有|达|等于)?\s*$", re.I)
_ADVICE = re.compile(r"(?:建议|推荐|可(?:以|考虑)|宜|请|例如|比如|若|如果|假设|尝试|不妨|避免|最好|下次|目标)")
_SETTING = re.compile(r"(?:设为|设置|设到|配为|配置|调[至到为成高低小大]|放宽|降低到|提高到|改[成为到]|"
                      r"阈值|上限|下限|门槛|参数|基线|窗口|限制|超时|[a-z]+_[a-z_]+)", re.I)
_EXEMPT = {"日期", "日期时刻", "标识", "数字标识", "版本", "时长范围", "等锁实耗范围",
           "等待方语句时长范围", "表页数范围"}


def _prose(answer):
    # SQL 中的常量和文件名在去掉 Markdown 之前识别，代码块外的实测量仍正常参与核对。
    answer = re.sub(r"```(?:sql|postgresql|pgsql)\s*\n.*?(?:```|\Z)", " ", answer, flags=re.I | re.S)
    answer = re.sub(r"`([^`\n]+)`", lambda m: " " if re.search(r"\b"+_SQL, m[1], re.I) or
                    re.search(r"[a-z_]\w*\s*\(\s*[-+'\d]", m[1], re.I) else m[1], answer)
    answer = re.sub(r"(?im)^[ \t]*" + _SQL + r"[^\n。；;]*(?:;|$)", " ", answer)
    answer = re.sub(r"(?i)\b(?:where|and|or)\s+[a-z_][\w.]*\s*[=<>!]+\s*'?" + _LITERAL + "'?", " ", answer)
    answer = re.sub(r"(?i)\b(?:limit|offset)\s+\d+|\b[a-z_]\w*\(\s*"+_LITERAL+r"\s*\)", " ", answer)
    answer = re.sub(r"(?<![\d.])(?:\d{1,3}\.){3}\d{1,3}(?::\d+)?(?![\d.])", " ", answer)
    answer = re.sub(r"[^\s`/\\，。；：、（）()|]+\.(?:md|txt|log|csv|html?|jsonl?|pdf|sql|ya?ml|docx?|xlsx?|tar\.gz|gz|zip)\b",
                    " ", answer, flags=re.I)
    answer = re.sub(r"(?<!\d)(?:\d{4}\s*年\s*)?\d{1,2}\s*月\s*\d{1,2}\s*[日号]", " ", answer)
    return answer


def _measurement(fact, before, after):
    if fact.kind in _EXEMPT or not re.search(r"\d", fact.text):
        return False
    if _APPROX.search(before) or re.match(r"\s*(?:左右|上下|有余|余[个条行秒分]|出头|来[个秒分]|多[个秒分])", after):
        return False
    if fact.kind == "数值" and re.search(r"(?:进程号|线程号|会话号?|快照号?|端口|编号|\b(?:session|pid|query_id|sql_id))"
                                       r"\s*[#:=：]?\s*$", before, re.I):
        return False
    clause = re.split(r"[。；;！？\n]", before)[-1]
    if fact.kind == "时刻" and _ADVICE.search(clause) and re.search(r"日志|时间窗|时段", after[:65]):
        return False
    if re.search(r"(?:不等于|并非|不能说|不能说明|不代表)[^。；;，,]{0,16}$", clause):
        return False
    if _ADVICE.search(clause) and _SETTING.search(clause):
        # 已见、当前等转回现场叙述；上一句的建议不能豁免后面的事实。
        tail = re.split(r"[,，]", clause)[-1]
        if not re.search(r"实测|测得|当前|实际|已达|现值", tail):
            return False
    return True


_OPERATORS = {ast.Add: operator.add, ast.Sub: operator.sub, ast.Mult: operator.mul, ast.Div: operator.truediv}
_EXPRESSION = re.compile(r"(?<![\w.])\d+(?:\.\d+)?(?:\s*[+*/×÷−-]\s*\d+(?:\.\d+)?){1,3}(?![\w.])")


def _verified_formulas(text, operands):
    """复算正文列出的简单公式，全部操作数必须来自本轮工具数字。"""
    def evaluate(node):
        if isinstance(node, ast.Constant) and type(node.value) in (int, float):
            value = Fraction(str(node.value))
            if value in operands:
                return value
        if isinstance(node, ast.BinOp) and type(node.op) in _OPERATORS:
            return _OPERATORS[type(node.op)](evaluate(node.left), evaluate(node.right))
        raise ValueError("操作数缺少出处")
    for match in _EXPRESSION.finditer(text):
        formula = match[0].translate(str.maketrans("×÷−", "*/-"))
        if len(formula) > 96:
            continue
        try:
            yield evaluate(ast.parse(formula.strip(), mode="eval").body)
        except (SyntaxError, ValueError, ZeroDivisionError):
            continue


def _groups(values):
    groups = defaultdict(set)
    for kind, items in values.items():
        groups[kind].update(v for v in items if isinstance(v, Fraction))
    return groups


def _near(value, ordered, claim):
    from gsdb_grounded_numbers import _rounds_to
    pos = bisect_left(ordered, value)
    return any(_rounds_to(claim, other) for other in ordered[max(0, pos-1):pos+1])


def _displayed(claim, groups):
    if not isinstance(claim.value, Fraction) or not claim.place or claim.kind in ("计数", "数字标识"):
        return False
    # 有的报告截去末位，有的四舍五入。整数计数不应用显示误差。
    return any(seen.denominator != 1 and int(seen/claim.place)*claim.place == claim.value
               for seen in groups[claim.kind])


def _arithmetic(claim, groups):
    """对可兼容量纲分别求和差、缩放、比值；不递归组合推导出的数值。"""
    value = claim.value
    if not isinstance(value, Fraction):
        return False
    kind = claim.kind
    source = "百分比" if kind == "百分点" else kind
    pool = groups[source]
    ordered = sorted(pool)
    # 用反推的区间寻找另一个操作数，避免为整份长报告生成二次方大小的结果表。
    for x in pool:
        for target in (value-x, x-value, value+x):
            if _near(target, ordered, claim._replace(value=target)):
                return True
    if kind in ("百分比", "倍数", "CPU耗时倍数"):
        scale = 100 if kind == "百分比" else 1
        for unit, amounts in groups.items():
            if not amounts:
                continue
            ordered_amounts = sorted(amounts)
            for divisor in amounts - {0}:
                target = value * divisor / scale
                ratio = claim._replace(value=target, place=abs(claim.place * divisor / scale), kind="比例")
                if _near(target, ordered_amounts, ratio):
                    return True
    scalars = groups["数值"] | {p/100 for p in groups["百分比"]} | groups["倍数"]
    if kind == "计数":
        scalars = scalars | groups["计数"]
    for x in scalars - {0}:
        for target, precision in ((value/x, abs(claim.place/x)), (value*x, abs(claim.place*x))):
            if _near(target, ordered, claim._replace(value=target, place=precision, kind="推算")):
                return True
    return False


def _extra_facts(bodies):
    """从显示文本中恢复速记的单位与已标注的关系；保留原始报告。"""
    for body in bodies:
        yield body
        for match in re.finditer(r"([\d.]+)\s*[×x](?=\s|[）,)，;；]|$)", body):
            yield match[1] + " 倍"
        for match in re.finditer(r"\bpg_sleep\(\s*("+_LITERAL+r")\s*\)", body, re.I):
            yield match[1] + " 秒"
        for match in re.finditer(r"\blimit\s+(\d+)\b", body, re.I):
            yield match[1] + " 行"
        for match in re.finditer(r"\b(\d+(?:\.\d+)?)\s*(MB|GB|TB)\b", body, re.I):
            # MB/GB 在文本报告中也按十进制前缀表示；显式 MiB/GiB 沿用二进制。
            if match[2].upper() != "TB":
                larger = {"MB":"GB","GB":"TB"}[match[2].upper()]
                yield f"{Decimal(match[1])/1000} {larger}"
        stamps = sorted({datetime.fromisoformat(s) for s in re.findall(r"\b(\d{4}-\d\d-\d\d \d\d:\d\d:\d\d)\b", body)
                         if _valid_timestamp(s)})
        if stamps:
            # 来自同一个报告的时刻可以直接相减，如采集时刻减去统计重置时刻。
            for stamp in stamps:
                yield f"{int((stamp-stamps[0]).total_seconds())} 秒"
                yield f"{int((stamps[-1]-stamp).total_seconds())} 秒"


def _valid_timestamp(text):
    try:
        datetime.fromisoformat(text)
        return True
    except ValueError:
        return False


def audit_measurements(answer, outputs, question=""):
    from gsdb_grounded_numbers import _catalog, audit_claims, plain, scan
    text = plain(_prose(answer))
    text = re.sub(r"(?<=\d)\s*[×x](?=\s|[）,)，;；]|$)", " 倍", text)
    facts = _catalog(_extra_facts(outputs))
    groups = _groups(facts)
    operands = groups["数值"] | groups["计数"] | groups["倍数"]
    calculated = set(_verified_formulas(text, operands))
    facts["数值"].update(calculated)
    groups["数值"].update(calculated)
    supplied = {(item.kind, item.value) for body in _extra_facts([question]) for item in scan(body, claims=False)}
    return [(claim, found or (claim.kind, claim.value) in supplied or _displayed(claim, groups)
             or _arithmetic(claim, groups))
            for claim, found in audit_claims(text, facts, _measurement)]
