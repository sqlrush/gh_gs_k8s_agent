"""取值格式:投影器给 Python 值(数、datetime、timedelta、布尔、dict),这里按列类型渲染成真库经中间件取回的字符串。

列类型来自基线录像(baseline/<脚本名>.json 的 columns 与 sample_rows):
  - 整数类(int2/4/8、oid、xid):整数;
  - numeric:小数位按录像样例(round(x, 2) 的列就是两位;avg 之类不定位数的按样例的位数);
  - float4/8:Python 浮点的最短表示,先收到 15 位有效数字(真库 float8 文本输出 15 位,不会有 2404.6900000000023
    这种 Python 浮点运算的尾巴);numeric 没有录像小数位时同样先收尾巴;
  - timestamp(tz) 原生列:YYYY-MM-DD HH:MM:SS[.ffffff],不带时区(现场中间件的写法);
    SQL 里 ::text 过的时间列(录像样例带 +08):照真库文本写法带 +08;
  - interval:PostgreSQL 文本写法(1 day 02:03:04.5);bool:t / f(按 Settings);json:JSON 文本。
没有录像的列按 Python 值的类型兜底。
"""
from __future__ import annotations

import datetime as _dt
import decimal
import json
import math
import re
from dataclasses import dataclass
from typing import Any, Dict, Mapping, Optional, Sequence

_INT_TYPES = frozenset({"int2", "int4", "int8", "oid", "xid", "xid32", "cid", "regclass", "smallint", "integer", "bigint"})
_FLOAT_TYPES = frozenset({"float4", "float8"})
_TS_TYPES = frozenset({"timestamptz", "timestamp"})
_TZ8 = _dt.timezone(_dt.timedelta(hours=8))
_TEXT_TS_RE = re.compile(r"^\d{4}-\d\d-\d\d \d\d:\d\d:\d\d(\.\d+)?([+-]\d\d(:?\d\d)?)$")
_TEXT_TS_NAIVE_RE = re.compile(r"^\d{4}-\d\d-\d\d \d\d:\d\d:\d\d(\.\d+)?$")
FLOAT_DIGITS = 15          # float8 文本输出的有效位数(extra_float_digits = 0)
MICRO_DIGITS = 6           # 时间差的精度(微秒)
SNAP_TOLERANCE = 1e-9      # 相对误差在这以内算浮点尾巴


@dataclass(frozen=True)
class ColumnFormat:
    name: str
    kind: str              # int / numeric / float / ts / ts_tz / text_ts / text_ts_naive / interval / bool / json / date / text
    scale: Optional[int] = None


def _scale_of(samples: Sequence[str]) -> Optional[int]:
    scales = set()
    for s in samples:
        s = str(s).strip()
        if not s or not re.match(r"^-?\d+(\.\d+)?$", s):
            continue
        scales.add(len(s.split(".", 1)[1]) if "." in s else 0)
    if not scales:
        return None
    return max(scales) if len(scales) > 1 else scales.pop()


def column_format(col: Mapping[str, Any], samples: Sequence[str]) -> ColumnFormat:
    name = str(col.get("name"))
    typ = str(col.get("type_name") or "").lower()
    if typ in _INT_TYPES:
        return ColumnFormat(name, "int")
    if typ == "numeric":
        return ColumnFormat(name, "numeric", _scale_of(samples))
    if typ in _FLOAT_TYPES:
        return ColumnFormat(name, "float")
    if typ in _TS_TYPES:
        return ColumnFormat(name, "ts_tz" if typ == "timestamptz" else "ts")
    if typ == "date":
        return ColumnFormat(name, "date")
    if typ == "interval":
        return ColumnFormat(name, "interval")
    if typ == "bool":
        return ColumnFormat(name, "bool")
    if typ in ("json", "jsonb"):
        return ColumnFormat(name, "json")
    filled = [s for s in samples if s]
    if filled and all(_TEXT_TS_RE.match(s) for s in filled):
        return ColumnFormat(name, "text_ts")
    if filled and all(_TEXT_TS_NAIVE_RE.match(s) for s in filled):
        return ColumnFormat(name, "text_ts_naive")
    return ColumnFormat(name, "text")


def formats_from_baseline(baseline: Mapping[str, Any]) -> Dict[str, ColumnFormat]:
    rows = baseline.get("sample_rows") or []
    out = {}
    for col in baseline.get("columns") or []:
        name = str(col.get("name"))
        out[name] = column_format(col, [str(r.get(name, "")) for r in rows if isinstance(r, dict)])
    return out


def ts_text(dt: _dt.datetime, with_tz: bool = False) -> str:
    base = dt.strftime("%Y-%m-%d %H:%M:%S")
    if dt.microsecond:
        base += (".%06d" % dt.microsecond).rstrip("0")
    return base + ("+08" if with_tz else "")


def driver_ts_text(dt: _dt.datetime, with_tz: bool) -> str:
    """原生时间戳列:真后端经驱动拿到 datetime 再 str(),微秒非零时固定 6 位,timestamptz 带 +08:00
    (基线:2026-12-08 11:29:58.526730+08:00),与库里文本输出(…58.52673+08)不同。"""
    naive = dt.replace(tzinfo=None)
    return str(naive.replace(tzinfo=_TZ8)) if with_tz else str(naive)


def interval_text(seconds: float) -> str:
    neg = seconds < 0
    seconds = abs(seconds)
    days, rest = divmod(seconds, 86400)
    h, rest = divmod(rest, 3600)
    m, s = divmod(rest, 60)
    whole = int(s)
    frac = round(s - whole, 6)
    text = "%02d:%02d:%02d" % (h, m, whole)
    if frac >= 1e-6:
        text += ("%.6f" % frac)[1:].rstrip("0")
    if days:
        text = "%d day%s %s" % (days, "" if days == 1 else "s", text)
    return ("-" if neg else "") + text


def _numeric(value: Any, scale: Optional[int]) -> str:
    if isinstance(value, bool):
        value = int(value)
    if isinstance(value, decimal.Decimal):
        return str(value)        # 投影器已按真库规则算好小数位(如 numeric 除法的 select_div_scale),原样输出,同真后端 str(Decimal)
    d = decimal.Decimal(repr(_clean(value)))
    if scale is None:
        return format(d.normalize(), "f") if d != d.to_integral() else str(int(d))
    q = decimal.Decimal(1).scaleb(-scale)
    return str(d.quantize(q, rounding=decimal.ROUND_HALF_UP))


def _clean(value: Any) -> float:
    """收掉 Python 浮点运算的尾巴:离微秒整数位只差浮点误差的吸到微秒(时长、年龄这类值真库是微秒精度,
    88.0000199999995 → 88.00002),其余保留 15 位有效数字(2404.6900000000023 → 2404.69)。"""
    v = float(value)
    if math.isnan(v) or math.isinf(v):
        return v
    snapped = round(v, MICRO_DIGITS)
    if abs(v - snapped) <= SNAP_TOLERANCE * max(1.0, abs(v)):
        return snapped
    return float("%.*g" % (FLOAT_DIGITS, v))


def _float(value: Any) -> str:
    """float4 / float8 列:与真后端(serialize.render_cell 对 Python float 取 str)一致,整数值也带 .0(基线:"45.0"、"-1.0")。"""
    return str(_clean(value))


def render(value: Any, fmt: Optional[ColumnFormat], bool_pair=("t", "f"), null_text: str = "") -> str:
    """一个值 → 字符串。None 一律是空串(null_text)。"""
    if value is None:
        return null_text
    kind = fmt.kind if fmt else ""
    if isinstance(value, bool) and kind not in ("int", "numeric"):
        return bool_pair[0] if value else bool_pair[1]
    if isinstance(value, _dt.datetime):
        if kind in ("ts", "ts_tz"):
            return driver_ts_text(value, kind == "ts_tz")
        return ts_text(value, with_tz=kind == "text_ts")
    if isinstance(value, _dt.date):
        return value.strftime("%Y-%m-%d")
    if isinstance(value, _dt.timedelta):
        return interval_text(value.total_seconds())
    if isinstance(value, (dict, list)):
        return json.dumps(value, ensure_ascii=False)
    if isinstance(value, str):
        return value
    return _render_number(value, kind, fmt)


def _render_number(value: Any, kind: str, fmt: Optional[ColumnFormat]) -> str:
    if kind == "int":
        return str(int(round(float(value))))
    if kind == "numeric":
        return _numeric(value, fmt.scale if fmt else None)
    if kind == "float":
        return _float(value)
    if kind == "interval":
        return interval_text(float(value))
    if kind == "bool":
        return "t" if value else "f"
    if isinstance(value, int):
        return str(value)
    if isinstance(value, float):
        return _float(value)
    return str(value)
