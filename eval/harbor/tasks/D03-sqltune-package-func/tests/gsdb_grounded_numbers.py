"""回答数字的字面出处。量纲换算、显示精度与标识分别核对。"""
from __future__ import annotations

from collections import defaultdict
from fractions import Fraction
from importlib.util import module_from_spec, spec_from_file_location
from pathlib import Path
import re


def _local_token_functions():
    # RewardKit 先逐文件发现共享模块，此时题内目录未加入 sys.path。
    path = Path(__file__).with_name("gsdb_numeric_tokens.py")
    spec = spec_from_file_location(f"{__name__}.gsdb_numeric_tokens", path)
    if spec is None or spec.loader is None:
        raise ImportError(f"无法从本题目录加载数字提取规则：{path}")
    tokens = module_from_spec(spec)
    spec.loader.exec_module(tokens)
    return tokens.plain, tokens.scan, tokens.lock_age_pairs, tokens.actual_wait_durations


plain, scan, lock_age_pairs, actual_wait_durations = _local_token_functions()


def _rounds_to(claim, observed):
    # 同样的显示位数采用十进制四舍五入；各类计数、标识均须精确吻合。
    if observed == claim.value:
        return True
    if claim.kind in ("数值", "计数") and claim.place <= 1:
        if claim.kind == "计数" or observed.denominator == 1 or abs(observed) >= 100000000:
            return False
    if not claim.place:
        return False
    diff = (observed - claim.value) * (1 if observed >= 0 else -1)
    return -claim.place / 2 <= diff < claim.place / 2


def _catalog(outputs):
    values = defaultdict(set)
    for body in outputs:
        for name, aliases, level, operator, literal in getattr(body, "thresholds", ()):
            values["健康指标名称"].update((alias, name) for alias in aliases)
            if level:
                for fact in scan(literal, claims=False):
                    values["健康规范阈值"].add((name, level, operator, fact.kind, fact.value))
        if getattr(body, "live_lock", False):
            values["同次阻塞年龄对"].update(lock_age_pairs(body))
            values["实测等锁用时"].update(actual_wait_durations(body))
        values["实测表页数"].update(getattr(body, "table_pages", ()))
        for m in re.finditer(r"(?:比例|比值|比率|倍率|\bratio\b|(?:相当于|是|为)(?:基线|基准|原值)的)"
                             r"\s*(?:为|是|[:：=])?\s*([+-]?\d+(?:\.\d+)?)\s*[%％]", body, re.I):
            values["倍数"].add(Fraction(m[1]) / 100)
        for m in re.finditer(r"CPU\s*(?:时间|time)?\s*[/／]\s*(?:实际)?(?:耗时|elapsed(?: time)?)"
                             r"\s*[:：=]?\s*(\d+(?:\.\d+)?)\s*%", body, re.I):
            ratio = Fraction(m[1]) / 100
            values["CPU耗时倍数"].add(ratio)
            values["倍数"].add(ratio)
        for sql_id, counts, outer in getattr(body, "function_counts", ()):
            values["SQL完整函数集"].add((sql_id, frozenset(name for name, _ in counts)))
            for name, amount in counts:
                values["SQL函数次数"].update(((sql_id, name, amount), (None, name, amount)))
            for name, amount in outer:
                values["SQL嵌套外层次数"].update(((sql_id, name, amount), (None, name, amount)))
        for fact in scan(body, claims=False):
            values[fact.kind].add(fact.value)
            if fact.kind in ("倍数", "CPU耗时倍数"):
                values["百分比"].add(fact.value * 100)
            if fact.kind == "时刻":
                values["时刻"].add(fact.value[:2])
            if fact.kind == "日期时刻":
                values["日期时刻"].add(fact.value[:5])
                values["日期"].add(fact.value[:3])
                values["时刻"].update((fact.value[3:], fact.value[3:5]))
            if fact.kind == "版本":
                pieces = re.sub(r"(?:rc|alpha|beta)\d+$", "", fact.value).split(".")
                if len(pieces) <= 3:
                    values["版本"].update(".".join(pieces[:n]) for n in range(1, len(pieces) + 1))
            if fact.kind == "标识":
                # 知识条目标识允许引用分隔符之前的编号，保留前导零。
                parts = fact.value.split("-")
                for n in range(2, len(parts)):
                    values["标识"].add("-".join(parts[:n]))
    return values


def _matches_threshold(requested, candidates):
    name, level, operator, unit, amount = requested
    return any((name, level, unit, amount) == (n, lev, u, v) and (not operator or operator == op)
               for n, lev, op, u, v in candidates)


def _found(claim, values):
    candidates = values[claim.kind]
    if claim.kind == "健康规范阈值":
        return _matches_threshold(claim.value, candidates)
    if claim.kind == "同值时长换算":
        original, original_place, stated, stated_place = claim.value
        first = claim._replace(kind="时间", value=original, place=original_place)
        second = claim._replace(kind="时间", value=stated, place=stated_place)
        return any(_rounds_to(first, seen) and _rounds_to(second, seen) for seen in values["时间"])
    if claim.kind == "同次阻塞年龄差":
        hv, hp, wv, wp, dv, dp = claim.value
        held, waiting, difference = (claim._replace(kind="时间", value=v, place=p) for v,p in
                                     ((hv,hp), (wv,wp), (dv,dp)))
        return any(_rounds_to(held, h) and _rounds_to(waiting, w) and _rounds_to(difference, abs(h-w))
                   for h,w in values["同次阻塞年龄对"])
    if claim.kind == "SQL函数次数":
        sql_id, name, count = claim.value
        if count:
            return claim.value in candidates
        texts = [names for key, names in values["SQL完整函数集"] if sql_id is None or key == sql_id]
        return bool(texts) and all(name not in names for names in texts)
    if claim.kind == "表页数范围":
        requested, lower, upper = claim.value
        pages = values["实测表页数"]
        target = set(requested) or {name for name, _ in pages}
        return len(target) == 1 and any(name in target and lower < n < upper for name, n in pages)
    if claim.kind == "等锁实耗范围":
        lower, upper = claim.value
        return any(lower < n < upper for n in values["实测等锁用时"])
    if claim.kind == "等待方语句时长范围":
        lower, upper, ref = claim.value
        return any(lower < n < upper and
                   (not ref or _rounds_to(claim._replace(kind="时间", value=ref[0], place=ref[1]), n))
                   for _, n in values["同次阻塞年龄对"])
    if claim.kind == "时长范围":
        lower, upper, about = claim.value
        return claim.value in candidates or any(
            (lower - Fraction(about, 2) <= value if about else lower < value) and value < upper
            for value in values["时间"])
    if claim.kind == "数字标识":
        return claim.value in candidates or claim.value in values["数值"]
    if claim.value in candidates:
        return True
    if claim.kind in ("数值", "计数"):
        candidates = candidates | values["数值"] | values["计数"]
        if claim.value in values["数字标识"]:
            return True
    if isinstance(claim.value, Fraction):
        return any(_rounds_to(claim, value) for value in candidates)
    return False


def _written_comparisons(answer, values):
    derived = set()
    text = plain(answer)
    for m in re.finditer(r"(?:约|大约|接近)\s*([01]?\d|2[0-3]):([0-5]\d)(?![:\d])", text):
        wanted = (int(m[1]), int(m[2]))
        for clock in values["时刻"]:
            if len(clock) == 3:
                minute = (clock[0] * 60 + clock[1] + (clock[2] >= 30)) % 1440
                if divmod(minute, 60) == wanted:
                    derived.add(("时刻", wanted, m.start(1), m.end(2)))
                    break
    # 前缀连续区间的排他上界可以由同次计划实证的下界按字节顺序复算。
    pair = r"['\[]?([A-Za-z_][A-Za-z_0-9]*\d)[' ]*(?:到|至|,\s*|且\s*<\s*|\s+AND\s+[A-Za-z_.]+\s*<\s*)[' ]*([A-Za-z_][A-Za-z_0-9]*\d)"
    for m in re.finditer(pair, text, re.I):
        low, high = m[1], m[2]
        if low.casefold() in values["标识"] and high == low[:-1] + chr(ord(low[-1]) + 1):
            derived.add(("标识", high.casefold(), m.start(2), m.end(2)))
    return text, derived


def _comparison_supports(claim, text, derived):
    spans = [(start, end) for kind, value, start, end in derived if (kind, value) == (claim.kind, claim.value)]
    if not spans:
        return False
    hits = list(re.finditer(re.escape(claim.text), text, re.I))
    return bool(hits) and all(any(start <= m.start() and end >= m.end() for start, end in spans) for m in hits)


_LEVEL = r"(NOTICE|WARN(?:ING)?|CRITICAL|关注|告警|严重)"
_LEVELS = {"关注": "NOTICE", "告警": "WARN", "严重": "CRITICAL", "WARNING": "WARN"}
_RULE_AFTER = re.compile(r"^\s*(?:的\s*)?" + _LEVEL + r"\s*(?:阈值|警戒线|门槛|线|档)", re.I)
_RULE_BEFORE = re.compile(_LEVEL + r"\s*(?:阈值|警戒线|门槛|线|档)\s*(?:为|是|[:=])?\s*"
                          r"(?:[<>]=?|[≤≥])?\s*$", re.I)


def _threshold_metric(before, aliases):
    matches = []
    for alias, name in aliases:
        for match in re.finditer(re.escape(alias), before, re.I):
            matches.append((match.end(), len(alias), name))
    if not matches:
        return None
    end, size = max((end, size) for end, size, _ in matches)
    closest = {name for e, s, name in matches if (e, s) == (end, size)}
    # 分句后的比较副词可承接同一指标，出现另一主语则不沿用上一指标名。
    by_clause = re.split(r"[,、]", before[end:])
    if len(by_clause) > 1 and not re.match(r"\s*(?:略|仍|但|而|其|刚|已|尚|未|低于|高于|超过|不到|离|距|关注|告警|严重|NOTICE|WARN|CRITICAL)", by_clause[-1], re.I):
        return None
    return closest.pop() if len(closest) == 1 else None


def _scoped_thresholds(claim, text, aliases):
    if not aliases or claim.kind not in ("时间", "百分比", "数值", "计数", "字节"):
        yield claim
        return
    matches = list(re.finditer(r"(?<![0-9.])" + re.escape(claim.text) + r"(?![0-9])", text, re.I))
    if not matches:
        yield claim
    for match in matches:
        prefix = re.split(r"[。！？;；\n]", text[:match.start()])[-1]
        role = _RULE_AFTER.match(text[match.end():]) or _RULE_BEFORE.search(prefix)
        name = _threshold_metric(prefix, aliases) if role else None
        if name:
            raw_level = role[1].upper()
            level = _LEVELS.get(raw_level, raw_level)
            sign = re.search(r"([<>]=?|[≤≥])\s*$", prefix)
            operator = {"<=":"≤", ">=":"≥"}.get(sign[1], sign[1]) if sign else ""
            yield claim._replace(kind="健康规范阈值", value=(name, level, operator, claim.kind, claim.value), place=0)
        else:
            yield claim


def audit(answer, outputs):
    """逐个返回数字与严格的同轮出处；可单独核验结构化证据抽取。"""
    return audit_claims(answer, _catalog(outputs))


def audit_claims(answer, values, select=None):
    """在同一份工具观察中核对所选声明，保留阈值名称、量纲与适用对象。"""
    text, derived = _written_comparisons(answer, values)
    claims = (item for raw in dict.fromkeys(scan(answer, claims=True, select=select))
              for item in _scoped_thresholds(raw, text, values["健康指标名称"]))
    return [(claim, _found(claim, values) or _comparison_supports(claim, text, derived))
            for claim in dict.fromkeys(claims)]
