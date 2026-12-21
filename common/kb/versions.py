"""适用性:条目声明的产品系列 / 版本范围 / 系统,与本实例的环境画像比对。

结果只有三种:适用 / 不适用 / 未知。**拿不准一律「未知」**——版本写法千奇百怪,解析不了的不猜;
不适用的条目只降权、写明理由,不丢弃(模型要能说出「这条是 openGauss 的行为,不适用本环境」)。

版本范围写法(逗号分隔,任一子句命中即算):
    505.2        精确到给出的位数(505 匹配 505.x.x)
    505.*        同上
    >= 503 / ≥503 / < 505.2 / <= 505.1 / > 2.0
    505.1–505.2  闭区间(– — - ~ 至 到 均可)
    * / 全部 / 所有
补丁号写在三段发布号之后(GaussDB 写法 505.2.1.SPC0800),可带一个字母后缀(503.1.0.SPC2000c);SPC 字样与字母后缀
都不分大小写(SPC2000c = spc2000C)。505.2.1 < 505.2.1.SPC0100 < 505.2.1.SPC0800 < 505.2.1.SPC0800a < 505.2.1.SPC0800b
< 505.2.1.SPC0900 < 505.2.2;前缀 505.2.1 匹配它的各个 SPC,505.2.1.SPC0800 也匹配它的各个字母后缀。
"""
from __future__ import annotations

import re
from dataclasses import dataclass
from typing import Any, Dict, Optional, Sequence, Tuple

APPLICABLE, NOT_APPLICABLE, UNKNOWN = "适用", "不适用", "未知"
_ANY = {"*", "全部", "所有", "all", "any"}
_VER = r"[vV]?\d+(?:\.\d+)*(?:\.[sS][pP][cC]\d+[A-Za-z]?)?"      # 一个版本号,可带补丁号 .SPCnnnn[字母]
# 实例 version() 原文里的发布号(环境画像、证据门共用,v1.7.3):SPC 不分大小写,字母后缀(SPC2000b)保留;
# 字母后面紧跟字母或数字的不算后缀(「SPC0800build」这类粘连写法只取到补丁号)
RELEASE = r"\d+(?:\.\d+)*(?:-[A-Za-z0-9]+)?(?:\.[sS][pP][cC]\d+(?:[A-Za-z](?![A-Za-z0-9]))?)?"
_KERNEL_RE = re.compile(r"(?:GaussDB\s+Kernel|GaussDB|openGauss-lite|openGauss|MogDB)\s+(%s)" % RELEASE, re.I)
# 写着「待核实」「推定」这类的修复版本不当确定版本用(修复版本句改说「需向厂商核实」)
_UNSURE_FIX = re.compile(r"待核实|待确认|未确认|推定|推断|不详|未知|\?|？")
_RANGE_RE = re.compile(r"^\s*(%s)\s*(?:–|—|-|~|至|到)\s*(%s)\s*$" % (_VER, _VER))
_CMP_RE = re.compile(r"^\s*(>=|≥|<=|≤|>|<|=)?\s*(%s)(\.\*)?\s*$" % _VER)
_VERSION_RE = re.compile(r"(\d+(?:\.\d+)*)(?:-[A-Za-z0-9]+)?(?:\.SPC(\d+)(?:([A-Z])(?![A-Z]))?)?", re.I)
_SPC_BASE = 3                       # 补丁号接在三段发布号之后:505.2.1.SPC0800 → (505, 2, 1, 800)
_FAMILY_ALIASES = (
    ("GaussDB 分布式", ("gaussdb分布式", "分布式", "gaussdb(dws)", "dws", "distributed")),
    ("GaussDB 集中式", ("gaussdb集中式", "集中式", "主备版", "centralized")),
    ("openGauss", ("opengauss",)),
    ("PostgreSQL", ("postgresql", "postgres", "pg")),
    ("通用", ("通用", "全部", "*")),
)


@dataclass(frozen=True)
class Verdict:
    state: str          # 适用 / 不适用 / 未知
    reason: str = ""

    @property
    def label(self) -> str:
        if self.state == APPLICABLE:
            return ""
        return f"{self.state}本环境:{self.reason}" if self.reason else f"{self.state}本环境"


def parse_version(text: Any) -> Optional[Tuple[int, ...]]:
    """'505.2.1' → (505, 2, 1);'505.2.1.SPC0800' → (505, 2, 1, 800);'503.1.0.SPC2000c' / 'SPC2000C' → (503, 1, 0, 2000, 3)
    (发布号不足三段补 0;补丁号排在最后,字母后缀不分大小写,a=1、b=2…再排在补丁号之后)。"""
    m = _VERSION_RE.search(str(text or ""))
    if not m:
        return None
    nums = tuple(int(x) for x in m.group(1).split("."))
    if m.group(2) is None:
        return nums
    letter = (ord(m.group(3).lower()) - ord("a") + 1,) if m.group(3) else ()
    return nums + (0,) * max(0, _SPC_BASE - len(nums)) + (int(m.group(2)),) + letter


def kernel_release(text: Any) -> str:
    """version() 原文 / 环境摘要里产品名后面的发布号:'GaussDB Kernel 505.2.1.spc0800 build …' → '505.2.1.SPC0800',
    '503.1.0.SPC2000b' 的字母后缀保留(SPC 字样统一写大写)。认不出返回空串。"""
    m = _KERNEL_RE.search(" ".join(str(text or "").split()))
    return re.sub(r"\.spc", ".SPC", m.group(1), flags=re.I) if m else ""


def exact_releases(value: Any) -> Tuple[str, ...]:
    """修复版本字段里写定的版本号:逗号分隔的每一项都是合法版本号(可带 >=)才返回它们;
    有一项解析不了、或写着「待核实」「推定」这类没定下来的说法,返回空元组。"""
    raw = ", ".join(str(v) for v in value) if isinstance(value, (list, tuple, set)) else str(value or "")
    if not raw.strip() or _UNSURE_FIX.search(raw):
        return ()
    out = []
    for item in re.split(r"[,，;；、]", raw):
        if not item.strip():
            continue
        m = re.fullmatch(r"\s*(?:>=|≥)?\s*(%s)\s*" % _VER, item)
        if not m or parse_version(m.group(1)) is None:
            return ()
        out.append(m.group(1))
    return tuple(out)


def _prefix_eq(v: Tuple[int, ...], spec: Tuple[int, ...]) -> bool:
    return v[:len(spec)] == spec


def _cmp(v: Tuple[int, ...], spec: Tuple[int, ...]) -> int:
    n = max(len(v), len(spec))
    a = v + (0,) * (n - len(v))
    b = spec + (0,) * (n - len(spec))
    return (a > b) - (a < b)


def version_matches(spec: Any, version: Any) -> Optional[bool]:
    """True / False / None(写法解析不了,或本环境版本未知)。支持字符串与 YAML list/tuple。"""
    v = parse_version(version)
    if isinstance(spec, (list, tuple, set)):
        raw_spec = ",".join(str(x).strip() for x in spec if x is not None and str(x).strip())
    else:
        raw_spec = str(spec or "")
    clauses = [c for c in re.split(r"[,，;；、]", raw_spec) if c.strip()]
    if not clauses:
        return None
    if any(c.strip().lower() in _ANY for c in clauses):
        return True
    if v is None:
        return None
    understood = False
    for c in clauses:
        m = _RANGE_RE.match(c)
        if m:
            lo, hi = parse_version(m.group(1)), parse_version(m.group(2))
            understood = True
            if lo and hi and _cmp(v, lo) >= 0 and (_cmp(v, hi) <= 0 or _prefix_eq(v, hi)):
                return True
            continue
        m = _CMP_RE.match(c)
        if not m:
            continue
        understood = True
        op, ref = m.group(1) or "=", parse_version(m.group(2))
        if ref is None:
            continue
        c_ = _cmp(v, ref)
        hit = {"=": _prefix_eq(v, ref), ">=": c_ >= 0, "≥": c_ >= 0, "<=": c_ <= 0 or _prefix_eq(v, ref),
               "≤": c_ <= 0 or _prefix_eq(v, ref), ">": c_ > 0 and not _prefix_eq(v, ref), "<": c_ < 0}[op]
        if hit:
            return True
    return False if understood else None


def _line(v: Tuple[int, ...]) -> Tuple[int, ...]:
    return (v + (0,) * _SPC_BASE)[:_SPC_BASE]


def fixed_by(fixed: Any, version: Any) -> Optional[bool]:
    """本环境是否已含修复。fixed_in 写一个或几个修复版本(各发布线各自的,如 `505.2.1.SPC0800, 503.2.0.SPC1500`):
    与其中某个同一发布线(前三段相同)且不低于它,或不低于其中最高的那个 → True;
    本环境版本未知、或修复版本一个都解析不了 → None(拿不准,不当已修复)。"""
    raw = fixed if isinstance(fixed, (list, tuple, set)) else re.split(r"[,，;；、]", str(fixed or ""))
    refs = []
    for item in raw:
        m = re.fullmatch(r"\s*(?:>=|≥)?\s*(%s)\s*" % _VER, str(item or ""))
        ref = parse_version(m.group(1)) if m else None
        if ref:
            refs.append(ref)
    v = parse_version(version)
    if v is None or not refs:
        return None
    if any(_line(v) == _line(r) and _cmp(v, r) >= 0 for r in refs):
        return True
    top = refs[0]
    for r in refs[1:]:
        top = r if _cmp(r, top) > 0 else top
    return _cmp(v, top) >= 0


def family(text: Any) -> str:
    """产品系列归一;认不出返回空串。"""
    t = re.sub(r"\s+", "", str(text or "")).lower()
    if not t:
        return ""
    for name, keys in _FAMILY_ALIASES:
        if any(k in t for k in keys):
            return name
    if "gaussdb" in t:
        return "GaussDB 集中式"
    return ""


def _families(value: Any) -> Tuple[str, ...]:
    vals = value if isinstance(value, (list, tuple)) else [value]
    return tuple(f for f in (family(v) for v in vals) if f)


def judge(item_meta: Dict[str, Any], profile_meta: Optional[Dict[str, Any]], *,
          versions_key: str = "versions") -> Verdict:
    """条目(frontmatter)对本实例画像(frontmatter)的适用性。

    条目的声明取 applies.{product,versions,systems},产品文档 / 缺陷的顶层 product / versions /
    affected_versions 也认(versions_key 指定看哪个版本字段)。"""
    applies = item_meta.get("applies") if isinstance(item_meta.get("applies"), dict) else {}
    prod = applies.get("product") or item_meta.get("product")
    vers = applies.get("versions") or item_meta.get(versions_key)
    systems = applies.get("systems")
    if not (prod or vers or systems):
        return Verdict(APPLICABLE)                 # 没声明边界的条目不打标签,免得满屏「未知」
    if not profile_meta:
        return Verdict(UNKNOWN, "未登记本实例的环境画像")
    if systems and not (isinstance(systems, str) and systems.strip() in _ANY):
        wanted = systems if isinstance(systems, (list, tuple)) else [systems]
        wanted = [str(s).strip() for s in wanted if str(s).strip()]
        if wanted and "*" not in wanted and str(profile_meta.get("system") or "") not in wanted:
            return Verdict(NOT_APPLICABLE, f"只适用于系统 {'/'.join(wanted)}")
    fams = [f for f in _families(prod) if f != "通用"] if prod else []
    here = family(profile_meta.get("product"))
    if fams:
        if not here:
            return Verdict(UNKNOWN, "画像没写产品系列")
        if here not in fams:
            return Verdict(NOT_APPLICABLE, f"条目是 {'/'.join(fams)},本环境是 {here}")
    if vers:
        ok = version_matches(vers, profile_meta.get("version"))
        if ok is None:
            why = "画像没写版本" if not profile_meta.get("version") else f"版本范围「{vers}」解析不了"
            return Verdict(UNKNOWN, why)
        if not ok:
            return Verdict(NOT_APPLICABLE, f"条目版本 {vers},本环境 {profile_meta.get('version')}")
    return Verdict(APPLICABLE)


def defect_verdict(item_meta: Dict[str, Any], profile_meta: Optional[Dict[str, Any]]) -> str:
    """已知缺陷:本环境版本受不受影响(一句话,直接写进引用行)。"""
    if not profile_meta or not profile_meta.get("version"):
        return "本环境是否受影响未知(没有画像版本)"
    v = profile_meta.get("version")
    fixed = item_meta.get("fixed_in")
    if fixed and fixed_by(fixed, v):
        return f"本环境 {v} 已含修复({fixed})"
    hit = version_matches(item_meta.get("affected_versions"), v)
    if hit is None:
        return f"本环境 {v} 是否受影响未知(受影响版本写法解析不了)"
    return f"本环境 {v} {'受影响' if hit else '不受影响'}"


def first_match(profiles: Sequence[Dict[str, Any]], alias: str) -> Optional[Dict[str, Any]]:
    """连接别名 → 画像(画像的 aliases 列表里有它)。"""
    a = (alias or "").strip().lower()
    if not a:
        return None
    for p in profiles:
        names = p.get("aliases") or []
        names = names if isinstance(names, (list, tuple)) else re.split(r"[,，、\s]+", str(names))
        if any(str(n).strip().lower() == a for n in names):
            return p
    return None
