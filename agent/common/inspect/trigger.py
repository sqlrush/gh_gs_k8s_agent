"""巡检触发报文的解析与校验(设计 §2.1,第 0 轮)。

人、监控、调度用同一个接口、同一种格式触发;唯一必填是实例。也接受含实例的一句话。
**不反问**:缺实例或格式不对时抛 TriggerError,原因写清缺什么,由编排层直接按 rejected 收口。

为什么字段名严格校验、字段值宽松:字段名写错(如 instacne)多半是对接方的笔误,悄悄忽略会让一次告警巡检
退化成 L0 却没人发现;告警对象里的键各监控系统各不相同,只要求是对象、值是标量。
"""
from __future__ import annotations

import dataclasses
import json
import math
import re
from typing import Any, Iterable, Mapping, Tuple

from ..triage.budget import INSPECT_DEFAULT_LIMIT_S, INSPECT_MAX_LIMIT_S
from . import target_db

DB_KEYS = ("db", "database", "dbname")      # 库名字段的几种叫法,意思相同(v1.7.9)
TOP_KEYS = ("instance", "db", "text", "alert", "window", "hints", "source", "ref", "deadline_s")
WINDOW_KEYS = ("from", "to")
MAX_RAW_BYTES = 64 * 1024
MAX_NUM_CHARS = 12            # 提示里回显触发方给的数字时最多留几位
MAX_TEXT_CHARS = 4000
MAX_SHORT_CHARS = 200
MAX_MAP_KEYS = 32
FORM_JSON = "json"
FORM_TEXT = "text"

# 实例标识只收这几类字符:它会拼进落盘子文件夹名和登录参数,斜杠、空白一律不收
_INSTANCE_RE = re.compile(r"^[\w.:\-]{1,128}$", re.U)
_IPV4_RE = re.compile(r"(?<![\d.])((?:\d{1,3}\.){3}\d{1,3})(?![\d.])")
_FENCE_RE = re.compile(r"^`{3}(?:json)?\s*\n(.*)\n`{3}$", re.S | re.I)


class TriggerError(ValueError):
    """触发报文不合法。message 是给现场看的一句中文,说清缺什么或哪里不对(不反问)。"""


@dataclasses.dataclass(frozen=True)
class Trigger:
    instance: str
    raw: str
    form: str
    db: str = ""
    text: str = ""
    alert: Mapping[str, str] = dataclasses.field(default_factory=dict)
    window: Mapping[str, str] = dataclasses.field(default_factory=dict)
    hints: Mapping[str, str] = dataclasses.field(default_factory=dict)
    source: str = ""
    ref: str = ""
    deadline_s: float = INSPECT_DEFAULT_LIMIT_S
    notes: Tuple[str, ...] = ()        # 解析时的提示(如时限超上限按上限执行),写进状态与回执
    db_guess: bool = False             # db 是按「紧跟在实例后面的词」猜的:登录后库清单里没有就改按默认库
    db_conflict: Tuple[str, ...] = ()  # 文字里写明了几个不同的库:不猜,db 留空

    def __post_init__(self) -> None:
        for name in ("alert", "window", "hints"):
            object.__setattr__(self, name, dict(getattr(self, name)))

    def to_dict(self) -> dict:
        return {"instance": self.instance, "db": self.db, "text": self.text, "alert": dict(self.alert),
                "window": dict(self.window), "hints": dict(self.hints), "source": self.source, "ref": self.ref,
                "deadline_s": self.deadline_s, "form": self.form, "notes": list(self.notes)}

    def said_text(self) -> str:
        """触发方的原话:一句话触发是整句,JSON 触发是 text 字段。"""
        return self.raw if self.form == FORM_TEXT else self.text


def parse(raw: str, known_names: Iterable[str] = ()) -> Trigger:
    """原文 → Trigger。known_names:已配置的实例名(别名、连接名),纯文本里按它们认实例。"""
    if not isinstance(raw, str):
        raise TriggerError("触发内容须为文本")
    if len(raw.encode("utf-8")) > MAX_RAW_BYTES:
        raise TriggerError("触发内容超过 %d KB 上限" % (MAX_RAW_BYTES // 1024))
    body = _unwrap(_unfence(raw.strip().lstrip("﻿")))
    if not body:
        raise TriggerError("触发内容为空：须写明实例（实例名或 IP）")
    if body.startswith("{"):
        return _from_json(raw, body)
    return _from_text(raw, body, known_names)


def normalized(raw: str) -> str:
    """落盘用的原文:去掉代码围栏、拆开多编码的一层 JSON 字符串(trigger.json 与 ref 回填都按它)。"""
    return _unwrap(_unfence(str(raw or "").strip().lstrip("﻿")))


def _unwrap(text: str) -> str:
    """整段是一个 JSON 字符串字面量(发题链路多编码了一层,如 "{\\"instance\\": …}")时拆开;拆不开原样返回。
    不拆的话报文会按「一句话」认实例:级别错成 L1、ref 与 source 丢失。"""
    if len(text) < 2 or not (text.startswith('"') and text.endswith('"')):
        return text
    try:
        inner = json.loads(text)
    except json.JSONDecodeError:
        return text
    return _unfence(inner.strip().lstrip("﻿")) if isinstance(inner, str) else text


def _unfence(text: str) -> str:
    m = _FENCE_RE.match(text)
    return m.group(1).strip() if m else text


def _from_json(raw: str, body: str) -> Trigger:
    try:
        data = json.loads(body)
    except json.JSONDecodeError as exc:
        raise TriggerError("触发报文不是合法的 JSON（第 %d 行第 %d 列附近）" % (exc.lineno, exc.colno)) from exc
    if not isinstance(data, dict):
        raise TriggerError("触发报文须为 JSON 对象")
    unknown = [k for k in data if k not in TOP_KEYS and k not in DB_KEYS]
    if unknown:
        raise TriggerError("触发报文里有不认识的字段：%s（可用字段：%s）" % ("、".join(map(str, unknown)), "、".join(TOP_KEYS)))
    instance = _short(data.get("instance"), "instance", required=True)
    if not _INSTANCE_RE.match(instance):
        raise TriggerError("instance 只能是实例名或 IP（字母、数字、中文与 . _ - :，不超过 128 个字符）")
    deadline, notes = _deadline(data.get("deadline_s"))
    text = _text(data.get("text"))
    db = _database(data)
    named = target_db.Named(db) if db else target_db.named_in(text, instance)
    return Trigger(
        instance=instance, raw=raw, form=FORM_JSON,
        db=named.name, db_guess=named.guess, db_conflict=named.conflict, text=text,
        alert=_scalar_map(data.get("alert"), "alert"), window=_window(data.get("window")),
        hints=_scalar_map(data.get("hints"), "hints"),
        source=_short(data.get("source"), "source"), ref=_short(data.get("ref"), "ref"),
        deadline_s=deadline, notes=notes,
    )


def _from_text(raw: str, body: str, known_names: Iterable[str]) -> Trigger:
    if len(body) > MAX_TEXT_CHARS:
        raise TriggerError("纯文本触发超过 %d 个字符" % MAX_TEXT_CHARS)
    instance = find_instance(body, known_names)
    if not instance:
        raise TriggerError("纯文本触发须写明实例（IP 或已配置的实例名）；也可以按 JSON 报文传 instance 字段")
    rest = body.replace(instance, " ", 1).strip(" \t\r\n，,。:：")
    named = target_db.named_in(body, instance)
    return Trigger(instance=instance, raw=raw, form=FORM_TEXT, text=rest, db=named.name, db_guess=named.guess,
                   db_conflict=named.conflict)


def _database(data: Mapping[str, Any]) -> str:
    """库名字段:db / database / dbname 任写一个;写了几个又不一致时拒绝,不替触发方挑。"""
    given = {key: _short(data.get(key), key) for key in DB_KEYS}
    names = {value.lower(): value for value in given.values() if value}
    if len(names) > 1:
        raise TriggerError("触发报文里的库名不一致：%s，只写一个 db 字段即可"
                           % "、".join("%s=%s" % (k, v) for k, v in given.items() if v))
    return next(iter(names.values()), "")


def find_instance(text: str, known_names: Iterable[str] = ()) -> str:
    """一句话里的实例:先认 IPv4,再按已配置的实例名整词匹配(不分大小写,取最长的那个)。认不出返回空串。"""
    for m in _IPV4_RE.finditer(text or ""):
        if all(0 <= int(part) <= 255 for part in m.group(1).split(".")):
            return m.group(1)
    hits = []
    for name in sorted({str(n).strip() for n in known_names if str(n).strip()}, key=len, reverse=True):
        pattern = r"(?<![\w.\-])" + re.escape(name) + r"(?![\w\-])"
        m = re.search(pattern, text or "", re.I)
        if m:
            hits.append(m.group(0))
    return hits[0] if hits else ""


def _short(value: Any, name: str, *, required: bool = False) -> str:
    if value is None or value == "":
        if required:
            raise TriggerError("触发报文缺少必填字段 %s（实例名或 IP）" % name)
        return ""
    if not isinstance(value, str):
        raise TriggerError("%s 须为字符串" % name)
    text = value.strip()
    if required and not text:
        raise TriggerError("触发报文缺少必填字段 %s（实例名或 IP）" % name)
    if len(text) > MAX_SHORT_CHARS:
        raise TriggerError("%s 超过 %d 个字符" % (name, MAX_SHORT_CHARS))
    return text


def _text(value: Any) -> str:
    if value is None:
        return ""
    if not isinstance(value, str):
        raise TriggerError("text 须为字符串")
    if len(value) > MAX_TEXT_CHARS:
        raise TriggerError("text 超过 %d 个字符" % MAX_TEXT_CHARS)
    return value.strip()


def _scalar(value: Any, where: str) -> str:
    if isinstance(value, bool) or value is None:
        return "" if value is None else ("true" if value else "false")
    if isinstance(value, (int, float, str)):
        text = str(value).strip()
        if len(text) > MAX_SHORT_CHARS * 2:
            raise TriggerError("%s 的取值过长" % where)
        return text
    raise TriggerError("%s 的取值须为字符串或数字" % where)


def _scalar_map(value: Any, name: str) -> dict:
    if value is None:
        return {}
    if not isinstance(value, dict):
        raise TriggerError("%s 须为 JSON 对象" % name)
    if len(value) > MAX_MAP_KEYS:
        raise TriggerError("%s 的字段超过 %d 个" % (name, MAX_MAP_KEYS))
    out = {}
    for key, val in value.items():
        text = _scalar(val, "%s.%s" % (name, key))
        if text:
            out[str(key).strip()] = text
    return out


def _window(value: Any) -> dict:
    if value is None:
        return {}
    if not isinstance(value, dict):
        raise TriggerError("window 须为 JSON 对象（from / to）")
    unknown = [k for k in value if k not in WINDOW_KEYS]
    if unknown:
        raise TriggerError("window 里有不认识的字段：%s（只收 from、to）" % "、".join(map(str, unknown)))
    out = {}
    for key in WINDOW_KEYS:
        if value.get(key) not in (None, ""):
            if not isinstance(value[key], str):
                raise TriggerError("window.%s 须为时间字符串" % key)
            out[key] = value[key].strip()
    return out


def _deadline(value: Any) -> Tuple[float, Tuple[str, ...]]:
    """时限:没给按默认;须为正数;超过上限按上限执行并留一句提示(不为此拒绝整次巡检)。"""
    if value is None:
        return INSPECT_DEFAULT_LIMIT_S, ()
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise TriggerError("deadline_s 须为数字（秒），最长 %d" % int(INSPECT_MAX_LIMIT_S))
    if (isinstance(value, float) and math.isnan(value)) or value <= 0:
        raise TriggerError("deadline_s 须为正数（秒），最长 %d" % int(INSPECT_MAX_LIMIT_S))
    if value > INSPECT_MAX_LIMIT_S:
        note = "deadline_s=%s 超过上限，按 %d 秒执行" % (_num(value), int(INSPECT_MAX_LIMIT_S))
        return INSPECT_MAX_LIMIT_S, (note,)
    return float(value), ()


def _num(value: Any) -> str:
    """时限数值在提示里的写法:整数不带小数点;特别长的只留前几位(int 转 float 会溢出,不走 float)。"""
    if isinstance(value, int):
        text = str(value)
    elif math.isfinite(value) and float(value).is_integer():
        text = str(int(value))
    else:
        text = str(value)
    return text if len(text) <= MAX_NUM_CHARS else text[:MAX_NUM_CHARS] + "…"


def claimed_summary(trigger: Trigger) -> Tuple[str, ...]:
    """触发方声称、待核实的内容(告警原文、人给的线索),一句一条,写进回执与状态。"""
    out = []
    if trigger.alert:
        parts = ["%s=%s" % (k, v) for k, v in trigger.alert.items()]
        out.append("告警：" + "，".join(parts))
    if trigger.text:
        out.append("描述：" + trigger.text[:300])
    if trigger.hints:
        out.append("线索：" + "，".join("%s=%s" % (k, v) for k, v in trigger.hints.items()))
    if trigger.window:
        out.append("时间窗：%s ~ %s" % (trigger.window.get("from", "未给"), trigger.window.get("to", "未给")))
    return tuple(out)
