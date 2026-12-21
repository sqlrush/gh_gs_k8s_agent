"""技能实测转台账条目的公共部件:时间口径、表格行、发现、维度概况。

每条转出来的条目是一个 dict,字段对齐 common/evidence/ledger.EvidenceItem(id 由追加台账时分配):
source / kind / category / metric / value / objects / ts / summary,另加 scope(时间口径的文字)。

规矩:
- **数字只取技能 JSON 里的原值**:不换算单位、不求和、不推断;value 就是 JSON 里那一格(字符串或数字原样)。
- 每条都有对象(objects)、指标(metric)、数值(value)、时间口径(ts + scope),摘要里四样都写出来。
- 不出现内网地址:客户端地址这类列一律不进台账(安全红线);实例级指标的对象写「实例」,不写连接名(连接名里带地址)。
- 通用:按列名和维度名取值,不写任何场景里的表名、应用名、会话号。
"""
from __future__ import annotations

import re
from dataclasses import dataclass
from datetime import datetime, timedelta
from typing import Any, Callable, Dict, Iterable, List, Mapping, Optional, Sequence, Tuple

INSTANCE = "实例"
KIND = "measured"
INFERRED_MARK = "推断"            # 技能在列名里标明「推断」的列:不是实测,记成 kind=inferred
TEXT_MAX = 80                     # 摘要里语句等文字列的截断长度
DETAIL_KEY = "detail"              # 内部标记:表格逐行明细(不带 --dims 时不记),对外输出前去掉
DETAIL_ROW_LIMIT = 10             # 点了 --dims 时每个维度最多记几行
EXCLUDED_METRIC = "未列入的系统 SQL 合计耗时(s)"
FOOTER_METRIC = "附注"
HEADLINE_METRIC = "概况"           # 维度的一句话概况(headline_item)
# 明细截断(v1.7.1 rc6):技能 JSON 的维度带 cut(明细只列前 N 条、共 M 条)时记一条说明,措辞见 common/wl/cuthint.py
CUT_METRIC = "明细截断"
# 说明类条目:技能交代取不到什么、做不到什么(不可用、限制说明、验证说明),不是读数。只作背景(confirmed=False),
# 不能当确证或潜在根因依据。表格脚注(附注)常带实测数字,不在此列;计划附注在 explain.note_items 里单独标。
NOTE_METRICS = frozenset({"不可用", "限制说明", "说明", CUT_METRIC})
NOTE_CATEGORIES = frozenset({"限制说明"})
# 不进台账的列:客户端地址(报告与回答里不出现内网地址)
SENSITIVE_COLUMNS = frozenset({"client", "client_addr", "client_ip", "客户端", "客户端地址", "ip", "host"})
# 表尾合计行:技能把没逐个列出的对象并成一行(对象列写「其余 N 个…」),行里是这些对象的合计,不是一个对象。
# 只记成一条说明(对象「实例」、只作背景),不当对象、不进发现的候选对象。
ROLLUP_KEY = re.compile(r"^\s*(?:其余|其他)\s*\d+\s*(?:个|条|张|项|类)")
ROLLUP_METRIC = "说明"


class RecordError(ValueError):
    """转换不了:技能不认识,或输出形状不是该技能 --format json 的样子。"""


@dataclass(frozen=True)
class Scope:
    """时间口径。ts 是一个可比较的时刻('YYYY-MM-DD HH:MM:SS',取不到为空),label 是写进摘要的说法。"""
    label: str
    ts: str = ""
    begin: str = ""
    end: str = ""

    def to_dict(self) -> Dict[str, str]:
        return {"label": self.label, "ts": self.ts, "begin": self.begin, "end": self.end}


_TS_RE = re.compile(r"^\d{4}-\d{2}-\d{2} \d{2}:\d{2}(:\d{2})?$")
_ADDRESS_RE = re.compile(r"\d{1,3}[.-]\d{1,3}[.-]\d{1,3}[.-]\d{1,3}")


def full_ts(text: Any) -> str:
    """'YYYY-MM-DD HH:MM[:SS]' → 'YYYY-MM-DD HH:MM:SS'(台账比对评估窗口用);别的格式返回空,不猜。"""
    t = str(text or "").strip()
    if not _TS_RE.match(t):
        return ""
    return t if len(t) == 19 else t + ":00"


def looks_like_address(text: Any) -> bool:
    """像 IP 的写法(点分或横线分,连接名里常见):不进台账。"""
    return bool(_ADDRESS_RE.search(str(text or "")))


def now_scope(checked_at: str) -> Scope:
    at = str(checked_at or "").strip()
    return Scope("此刻（检查于 %s）" % at if at else "此刻（检查时刻未给出）", ts=at)


def window_scope(begin: str, end: str, what: str = "时段") -> Scope:
    """时段口径:ts 取时段终点(台账按时刻比对评估窗口),起止写进摘要。"""
    b, e = str(begin or "").strip(), str(end or "").strip()
    return Scope("%s %s – %s" % (what, b, e), ts=full_ts(e), begin=full_ts(b), end=full_ts(e))


def at_scope(ts: str, label: str = "") -> Optional[Scope]:
    """行里自带的完整时刻('YYYY-MM-DD HH:MM[:SS]')→ 时间口径;格式不对返回 None(退回表的口径),不猜。"""
    t = str(ts or "").strip()
    full = full_ts(t)
    if not full:
        return None
    return Scope(label or "%s 那一刻" % t, ts=full)


def complete_minute(text: str, anchor: str) -> str:
    """只有「MM-DD HH:MM」或「HH:MM」的时刻,按同一份输出里的时段起点(anchor,'YYYY-MM-DD HH:MM:SS')补全年 / 日期:
    MM-DD 比起点早记下一年;HH:MM 比起点早记下一天(时段跨零点)。格式不对返回空,不猜。"""
    t, a = str(text or "").strip(), str(anchor or "").strip()
    if not re.match(r"^\d{4}-\d{2}-\d{2} \d{2}:\d{2}", a):
        return ""
    m = re.match(r"^(\d{2})-(\d{2}) (\d{2}):(\d{2})$", t)
    if m:
        year = int(a[:4]) + (1 if (m.group(1), m.group(2)) < (a[5:7], a[8:10]) else 0)
        return "%04d-%s-%s %s:%s:00" % (year, m.group(1), m.group(2), m.group(3), m.group(4))
    m = re.match(r"^(\d{2}):(\d{2})$", t)
    if m:
        day = datetime.strptime(a[:10], "%Y-%m-%d") + (timedelta(days=1) if t < a[11:16] else timedelta())
        return "%s %s:00" % (day.strftime("%Y-%m-%d"), t)
    return ""


@dataclass(frozen=True)
class TableSpec:
    """一张维度表怎么转。

    keys:对象列(值作为对象);qualifiers:限定列(值写进指标名,如会话状态);metrics:指标列(空 = 其余全部);
    texts:只进摘要的文字列(语句等;也可以列指标列,同一行别的读数的摘要里就带上它,本条自己那一列不重复写);
    kv:「指标 / 值」两列表(第一列是指标名);kv_object:kv 表里的对象列;
    inferred:技能自己标明是推断(不是实测)的列,记成 kind=inferred;limit:最多取前几行(0 或超过
    DETAIL_ROW_LIMIT 都按 DETAIL_ROW_LIMIT);rank_by:按时间排的序列(逐分钟活跃会话)行数超限时,
    取这一列数值最大的 limit 行(仍按原来的先后),免得只剩开头几分钟、漏掉峰值。"""
    keys: Tuple[str, ...] = ()
    qualifiers: Tuple[str, ...] = ()
    metrics: Tuple[str, ...] = ()
    texts: Tuple[str, ...] = ()
    kv: bool = False
    kv_object: str = ""
    inferred: Tuple[str, ...] = ()
    limit: int = 0
    rank_by: str = ""


RowScope = Callable[[Mapping[str, Any]], Optional[Scope]]     # 行自带时刻时:按行给时间口径(None = 用表的)


def item(source: str, category: str, metric: str, value: Any, objects: Sequence[str],
         scope: Scope, summary: str, kind: str = KIND, severity: int = 0) -> Dict[str, Any]:
    """severity:技能判定的严重度,只有发现才有;概况、表格行一律 0(record 按它挑潜在根因落点)。"""
    return {"source": source, "kind": kind, "severity": severity, "category": category, "metric": metric, "value": value,
            "objects": [str(o) for o in objects if str(o).strip()], "ts": scope.ts, "scope": scope.label,
            "summary": summary}


def truncate(text: Any, n: int = TEXT_MAX) -> str:
    s = " ".join(str(text if text is not None else "").split())
    return s if len(s) <= n else s[:n] + "…"


def is_blank(v: Any) -> bool:
    return v is None or (isinstance(v, str) and not v.strip())


def rows_of(dim: Mapping[str, Any]) -> List[Dict[str, Any]]:
    """维度表的每一行转成 {列名: 值};列数对不上的行按已有的列取,不补不猜。"""
    headers = [str(h) for h in dim.get("headers") or []]
    out = []
    for row in dim.get("rows") or []:
        if isinstance(row, Mapping):
            out.append({str(k): v for k, v in row.items()})
        elif isinstance(row, (list, tuple)):
            out.append(dict(zip(headers, row)))
    return out


def _object_label(objects: Sequence[str]) -> str:
    return "、".join(objects) if objects else INSTANCE


def object_metric(objects: Sequence[str], metric: str) -> str:
    """摘要里的「对象 的 指标」。指标本身已经以对象开头(如「库 X 的冻结水位」)时不再重复对象。"""
    label, text = _object_label(objects), str(metric)
    leads = text.startswith(label) and text[len(label):len(label) + 1] in ("", " ", "的", "（", "(")
    return text if leads else "%s 的 %s" % (label, text)


def is_note(item: Mapping[str, Any]) -> bool:
    return str(item.get("metric") or "") in NOTE_METRICS or str(item.get("category") or "") in NOTE_CATEGORIES


def as_background(item: Dict[str, Any]) -> Dict[str, Any]:
    """说明类条目只作背景(confirmed=False);其余原样。"""
    return dict(item, confirmed=False) if is_note(item) else item


def limit_lines(text: Any) -> List[str]:
    """技能的限制说明(Markdown)→ 逐条正文:去掉标题行与「以下是……(请原样转告用户……)」这句引导语,去掉列表符号。"""
    lines = [ln.strip() for ln in str(text or "").splitlines()]
    return [ln.lstrip("-").strip() for ln in lines if ln and not ln.startswith("#") and not ln.startswith("以下是")]


def _extra_text(row: Mapping[str, Any], cols: Iterable[str]) -> str:
    bits = ["%s=%s" % (c, truncate(row.get(c))) for c in cols if c in row and not is_blank(row.get(c))]
    return "（%s）" % "，".join(bits) if bits else ""


def _summary(scope: Scope, category: str, objects: Sequence[str], metric: str, value: Any, extra: str = "") -> str:
    return "%s，%s：%s = %s%s" % (scope.label, category, object_metric(objects, metric), value, extra)


def _kv_items(dim, spec: TableSpec, scope: Scope, source: str) -> List[Dict[str, Any]]:
    headers = [str(h) for h in dim.get("headers") or []]
    name_col = headers[0] if headers else ""
    value_col = headers[-1] if headers else ""
    out = []
    for row in _limited(rows_of(dim), spec):
        metric, value = str(row.get(name_col, "")).strip(), row.get(value_col)
        if not metric or is_blank(value) or metric in SENSITIVE_COLUMNS:
            continue
        objects = [str(row[spec.kv_object])] if spec.kv_object and not is_blank(row.get(spec.kv_object)) else [INSTANCE]
        cat = str(dim.get("dimension") or "")
        out.append(item(source, cat, metric, value, objects, scope, _summary(scope, cat, objects, metric, value)))
    return out


def row_limit(limit: int) -> int:
    return limit if 0 < limit <= DETAIL_ROW_LIMIT else DETAIL_ROW_LIMIT


def _number(v: Any) -> Optional[float]:
    try:
        return float(str(v).strip())
    except (TypeError, ValueError):
        return None


def _limited(rows: List[Dict[str, Any]], spec: TableSpec) -> List[Dict[str, Any]]:
    limit = row_limit(spec.limit)
    if len(rows) <= limit or not spec.rank_by:
        return rows[:limit]
    ranked = [(n, i) for i, r in enumerate(rows) if (n := _number(r.get(spec.rank_by))) is not None]
    keep = {i for _, i in sorted(ranked, key=lambda t: -t[0])[:limit]}
    return [r for i, r in enumerate(rows) if i in keep]


def _metric_cols(headers: Sequence[str], spec: TableSpec) -> List[str]:
    if spec.metrics:
        return [c for c in spec.metrics if c in headers]
    skip = set(spec.keys) | set(spec.qualifiers) | set(spec.texts) | SENSITIVE_COLUMNS
    return [c for c in headers if c not in skip]


def _row_items(row, cat: str, cols: Sequence[str], spec: TableSpec, scope: Scope, source: str) -> List[Dict[str, Any]]:
    objects = [str(row[k]) for k in spec.keys if not is_blank(row.get(k))] or [INSTANCE]
    qual = "、".join(str(row[q]) for q in spec.qualifiers if not is_blank(row.get(q)))
    out = []
    for col in cols:
        value = row.get(col)
        if is_blank(value):
            continue
        metric = "%s（%s）" % (col, qual) if qual else col
        kind = "inferred" if col in spec.inferred or INFERRED_MARK in col else KIND
        extra = _extra_text(row, [c for c in spec.texts if c != col])
        out.append(item(source, cat, metric, value, objects, scope,
                        _summary(scope, cat, objects, metric, value, extra), kind=kind))
    return out


def is_rollup(row: Mapping[str, Any], keys: Sequence[str]) -> bool:
    """表尾合计行:对象列写的是「其余 N 个…」这类并起来的说法(见 ROLLUP_KEY)。"""
    return any(ROLLUP_KEY.match(str(row.get(k) or "")) for k in keys)


def _rollup_item(row, cat: str, cols: Sequence[str], spec: TableSpec, scope: Scope, source: str) -> Dict[str, Any]:
    """合计行 → 一条说明:各列原值照抄,写明是表尾合计、不是单个对象;对象记「实例」。"""
    label = "、".join(str(row[k]) for k in spec.keys if not is_blank(row.get(k)))
    bits = "，".join("%s %s" % (c, row[c]) for c in cols if not is_blank(row.get(c)))
    value = "%s合计：%s（表尾合计行，不是单个对象）" % (label, bits)
    summary = "%s，%s %s：%s" % (scope.label, cat, ROLLUP_METRIC, value)
    return item(source, cat, ROLLUP_METRIC, value, [INSTANCE], scope, summary)


def _keyed_items(dim, spec: TableSpec, scope: Scope, source: str, row_scope: Optional[RowScope]) -> List[Dict[str, Any]]:
    headers = [str(h) for h in dim.get("headers") or []]
    cat, cols = str(dim.get("dimension") or ""), _metric_cols(headers, spec)
    rows = rows_of(dim)
    out: List[Dict[str, Any]] = []
    for row in _limited([r for r in rows if not is_rollup(r, spec.keys)], spec):
        out += _row_items(row, cat, cols, spec, (row_scope(row) if row_scope else None) or scope, source)
    for row in (r for r in rows if is_rollup(r, spec.keys)):
        out.append(_rollup_item(row, cat, cols, spec, (row_scope(row) if row_scope else None) or scope, source))
    return out


def as_detail(items: Iterable[Dict[str, Any]]) -> List[Dict[str, Any]]:
    """标成逐行明细(不带 --dims 时不记)。"""
    return [dict(i, **{DETAIL_KEY: True}) for i in items]


def table_items(dim: Mapping[str, Any], spec: TableSpec, scope: Scope, source: str,
                row_scope: Optional[RowScope] = None) -> List[Dict[str, Any]]:
    """一张维度表 → 条目(都是逐行明细)。维度不可用(available=false)时不出实测条目(查不了不是 0)。
    row_scope:行里自带时刻时(执行历史的开始时间、按分钟的活跃会话),按行给时间口径。"""
    if dim.get("available") is False:
        return []
    if spec.kv:
        return as_detail(_kv_items(dim, spec, scope, source))
    return as_detail(_keyed_items(dim, spec, scope, source, row_scope))


def excluded_sql_item(info: Any, category: str, scope: Scope, source: str) -> Optional[Dict[str, Any]]:
    """技能写明「排除了几条系统 SQL、合计多少秒」时记一条(对象是被排除的 sql_id),免得把总量全算到榜上。"""
    if not isinstance(info, Mapping) or not info.get("excluded") or is_blank(info.get("excluded_seconds")):
        return None
    objects = [str(s) for s in info["excluded"]]
    value = info["excluded_seconds"]
    extra = "（%s）" % truncate(info["note"], 120) if not is_blank(info.get("note")) else ""
    return item(source, category, EXCLUDED_METRIC, value, objects, scope,
                _summary(scope, category, objects, EXCLUDED_METRIC, value, extra))


def footer_item(dim: Mapping[str, Any], scope: Scope, source: str) -> Optional[Dict[str, Any]]:
    """表格之后那行说明(如「另有 N 条系统 SQL 未列入(合计 X 秒)」),原样记一条。"""
    cat, text = str(dim.get("dimension") or ""), str(dim.get("footer") or "").strip()
    if not cat or not text:
        return None
    return item(source, cat, FOOTER_METRIC, text, [INSTANCE], scope, "%s，%s %s：%s" % (scope.label, cat, FOOTER_METRIC, text))


def cut_item(dim: Mapping[str, Any], scope: Scope, source: str) -> Optional[Dict[str, Any]]:
    """维度明细只列了前 N 条、汇总数更大(dim 带 cut)时记一条说明:只作背景,告诉模型明细不全、全量怎么取。"""
    from ..wl import cuthint
    cat, text = str(dim.get("dimension") or ""), cuthint.note_of(dim.get("cut"))
    if not cat or not text:
        return None
    return item(source, cat, CUT_METRIC, text, [INSTANCE], scope, "%s，%s %s：%s" % (scope.label, cat, CUT_METRIC, text))


def headline_item(dim: Mapping[str, Any], scope: Scope, source: str) -> Optional[Dict[str, Any]]:
    """维度的一句话概况(技能自己写的,原样记下);不可用的维度记「不可用」及原因,不当成没问题。"""
    cat = str(dim.get("dimension") or "")
    text = str(dim.get("headline") or "").strip()
    if not cat or not text:
        return None
    metric = HEADLINE_METRIC if dim.get("available", True) is not False else "不可用"
    return item(source, cat, metric, text, [INSTANCE], scope, "%s，%s %s：%s" % (scope.label, cat, metric, text))


def _word_in(word: str, text: str) -> bool:
    """整词出现:前后不能紧挨字母数字下划线(「40」不算出现在「4001」里,「1」不算出现在「1.5s」里)。"""
    pattern = r"(?<![0-9A-Za-z_])(?<!\d\.)%s(?![0-9A-Za-z_])(?!\.\d)" % re.escape(word)
    return re.search(pattern, text) is not None


def mentioned(text: str, candidates: Iterable[str]) -> List[str]:
    """发现的文字里点到的对象(取自同一维度表的对象列),按候选的先后,整词匹配。"""
    seen: List[str] = []
    for c in candidates:
        c = str(c).strip()
        if c and c not in seen and _word_in(c, text):
            seen.append(c)
    return seen


# 键值表维度(检查点 / WAL / 归档、复制 / 备库)里的发现没有对象列可对,按发现代码从发现文字里取它点名的对象(v1.7.0):
# (发现代码, 取自哪个字段, 正则)。取到的是槽名、备库名、归档节点,取不到照旧写「实例」
_FINDING_OBJECTS = (
    (("WAL_SLOT_INACTIVE", "WAL_SLOT_LAG"), "metric", re.compile(r"^复制槽\s+(\S+?)(?:\s+落后)?$")),
    (("SYNC_COMMIT_NO_STANDBY",), "value", re.compile(r"standby_names=([^，、;；]+)")),
    (("ARCHIVE_LAG", "ARCHIVE_FORCE_RECYCLE"), "evidence", re.compile(r"归档节点\s*([^\s()（）,，:：]+)")),
    # gaussdb-vacuum 事务号跨度(经 health 汇总记账时):依据里点名的复制槽(槽自己那条,或最老 xmin 与之相同的节点那条)
    (("xid_span",), "evidence", re.compile(r"复制槽\s+([A-Za-z_][\w$.-]*)")),
)
_NOT_NAMES = {"ANY", "FIRST", "未知", "未命名"}


EVIDENCE_MAX = 120                # 发现依据的截断长度(处置段另算)
DISPOSAL_MAX = 300                # 处置段的上限:技能写的处置原文一般百来字,完整保留
_DISPOSAL = re.compile(r"处置(?:\[[^\]]*\])?\s*[:：]")


def evidence_text(evidence: Any) -> str:
    """发现依据进摘要:处置段(「处置[需人工执行]:…」「处置：…」)完整保留,其余截到 EVIDENCE_MAX(v1.7.0)。
    健康检查给的处置要能被引用,原来整段截 120 字时长依据会把处置截掉。没有处置段时与原来一样。"""
    text = " ".join(str(evidence if evidence is not None else "").split())
    hit = _DISPOSAL.search(text)
    if not hit:
        return truncate(text, EVIDENCE_MAX)
    head = text[:hit.start()].rstrip()
    return (truncate(head, EVIDENCE_MAX) if head else "") + truncate(text[hit.start():], DISPOSAL_MAX)


def finding_objects(f: Mapping[str, Any]) -> List[str]:
    """按发现代码从发现文字里取它点名的对象;没登记的代码、取不到时为空。"""
    code = str(f.get("code") or "")
    for codes, field, pattern in _FINDING_OBJECTS:
        hit = pattern.search(str(f.get(field) or "")) if code in codes else None
        if hit:
            names = re.findall(r"[A-Za-z_][\w.-]*", hit[1]) if field == "value" else [hit[1]]
            return [n for n in names if n not in _NOT_NAMES]
    return []


def finding_item(f: Mapping[str, Any], scope: Scope, source: str, candidates: Iterable[str] = (),
                 named: Sequence[str] = ()) -> Dict[str, Any]:
    """技能的一条发现 → 条目:指标、数值、阈值照抄;对象取 sql_id 与指标 / 数值里点到的对象,
    都没有再看依据(evidence)里点到的,仍没有写「实例」。named:调用方已从发现文字里认出的对象(优先);
    调用方没给时用 finding_objects 按发现代码取(复制槽名、备库名、归档节点)。"""
    metric, value = str(f.get("metric") or f.get("code") or ""), f.get("value")
    cat = str(f.get("dimension") or "")
    candidates = list(candidates)
    objects = [str(f["sql_id"])] if not is_blank(f.get("sql_id")) else []
    objects += [o for o in (named or finding_objects(f)) if o not in objects]
    objects += [o for o in mentioned("%s %s" % (metric, value), candidates) if o not in objects]
    objects = objects or mentioned(str(f.get("evidence") or ""), candidates) or [INSTANCE]
    extra = "（发现 %s，阈值 %s；%s）" % (f.get("code") or "", f.get("threshold") or "", evidence_text(f.get("evidence")))
    return item(source, cat, metric, value, objects, scope, _summary(scope, cat, objects, metric, value, extra),
                severity=_severity(f.get("severity")))


def _severity(raw: Any) -> int:
    """技能给的严重度(common.finding.Severity:0 正常 / 1 提示 / 2 告警 / 3 严重),原样;取不成整数记 0,不改级。"""
    if isinstance(raw, bool):
        return 0
    try:
        return int(raw or 0)
    except (TypeError, ValueError):
        return 0
