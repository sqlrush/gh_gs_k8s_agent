"""环境感知知识库检索上下文与加权打分 —— 纯函数模块,无外部 I/O。

职责:
  1. EnvQueryContext:描述当前实例的环境档案摘要与首诊信号(通过 duck-typing 支持从 EnvProfile 构造,
     不反向 import common.env_profile,保持 COMMON["shared"] 依赖单向干净);
  2. score_hit():在词法/向量原始融合分之上施加可解释的层级权重与环境匹配加权:
       · 本地导入层(errata ×1.50 / rule,norm,runbook ×1.40 / 其余本地条目 ×1.35) > 官方文档集(×1.00);
       · 案例叠加同系统 ×1.30、同版本 ×1.20(冲突 ×0.75)、兼容模式 ×1.08(冲突 ×0.85)、
         结论强度(已确认 ×1.25 / 推测 ×0.90 / 待验证 ×0.75)、被取代 ×0.50、过期 ×0.65;
       · 主等待类与信号/对象交集加分(+0.10/项,上限 +0.25);
  3. docset_applies() / should_query_docsets():按环境版本过滤官方文档集,避免无关官方页挤占本地先例。
"""
from __future__ import annotations

import datetime
import re
from dataclasses import dataclass
from typing import Any, Dict, Mapping, Optional, Sequence, Tuple

from . import supersede as kbsup
from . import text as kbtext
from . import versions as kbversions

# 层级倍率:本地导入层显著高于官方文档集
DOCSET_LAYER_WEIGHT = 1.00
LOCAL_DEFAULT_WEIGHT = 1.35
LOCAL_LAYER_WEIGHTS: Dict[str, float] = {
    "errata": 1.50,
    "rule": 1.40,
    "norm": 1.40,
    "runbook": 1.40,
}

# 案例环境与确证倍率
CASE_SAME_SYSTEM = 1.30
CASE_SAME_VERSION = 1.20
CASE_DIFF_VERSION = 0.75
CASE_SAME_COMPAT = 1.08
CASE_DIFF_COMPAT = 0.85
CASE_CONCLUSION_WEIGHT: Dict[str, float] = {
    "已确认": 1.25,
    "推测": 0.90,
    "待验证": 0.75,
}
CASE_SUPERSEDED_WEIGHT = 0.50
CASE_EXPIRED_WEIGHT = 0.65
SIGNAL_BONUS_STEP = 0.10
ONSET_BONUS_STEP = 0.05
SIGNAL_BONUS_CAP = 0.25

# 明确涉及版本行为/参数说明/错误码查询时才按需触发官方文档集
_DOCSET_INTENT_RE = re.compile(
    r"(?:GAUSS-\d{4,6}|默认值|参数说明|版本差异|版本行为|官方文档|语法说明|支持版本|默认行为)",
    re.I,
)


def _str_tuple(raw: Any) -> Tuple[str, ...]:
    if not raw:
        return ()
    if isinstance(raw, str):
        return tuple(x.strip() for x in re.split(r"[,，;；、]", raw) if x.strip())
    return tuple(str(x).strip() for x in raw if str(x).strip())


def _versions_spec(raw: Any) -> str:
    if isinstance(raw, (list, tuple)):
        return ", ".join(str(x).strip() for x in raw if str(x).strip())
    return str(raw or "").strip()


@dataclass(frozen=True)
class EnvQueryContext:
    """环境感知检索上下文(不可变)。"""
    product: str = ""
    version: str = ""
    compat_mode: str = ""
    system: str = ""
    alias: str = ""
    dominant_wait_class: str = ""
    onset_shape: str = ""
    signals: Tuple[str, ...] = ()
    wait_events: Tuple[str, ...] = ()
    error_codes: Tuple[str, ...] = ()
    objects: Tuple[str, ...] = ()
    include_docsets: bool = False

    def profile_meta(self) -> Dict[str, Any]:
        """转为 versions.judge() / defect_verdict() 识别的画像字典。"""
        out: Dict[str, Any] = {}
        if self.product:
            out["product"] = self.product
        if self.version:
            out["version"] = self.version
        if self.system:
            out["system"] = self.system
        if self.compat_mode:
            out["compat_mode"] = self.compat_mode
        return out

    def query_objects(self) -> Tuple[str, ...]:
        """合并供词法检索扩展的对象、等待事件与错误码。"""
        items = list(self.objects) + list(self.wait_events) + list(self.error_codes)
        return tuple(dict.fromkeys(x for x in items if x))

    @classmethod
    def from_env_profile(cls, profile: Any, **overrides: Any) -> "EnvQueryContext":
        """从 WP2 EnvProfile 实例或兼容字典构造(纯属性读取,不 import common.env_profile)。"""
        if isinstance(profile, Mapping):
            vlayer = profile.get("version_layer") or {}
            kb_ctx = profile.get("kb_context") or {}
            fp = profile.get("fingerprint") or {}
            product = vlayer.get("product") or profile.get("product") or ""
            version = vlayer.get("patch") or vlayer.get("major") or profile.get("version") or fp.get("version_raw") or ""
            compat = vlayer.get("compat_mode") or profile.get("compat_mode") or ""
            system = kb_ctx.get("system") or profile.get("system") or ""
            alias = profile.get("alias") or profile.get("instance_key") or ""
        else:
            vlayer = getattr(profile, "version_layer", None)
            kb_ctx = getattr(profile, "kb_context", None)
            fp = getattr(profile, "fingerprint", None)
            product = getattr(vlayer, "product", "") or getattr(profile, "product", "")
            version = (getattr(vlayer, "patch", "") or getattr(vlayer, "major", "")
                       or getattr(profile, "version", "") or getattr(fp, "version_raw", ""))
            compat = getattr(vlayer, "compat_mode", "") or getattr(profile, "compat_mode", "")
            system = getattr(kb_ctx, "system", "") or getattr(profile, "system", "")
            alias = getattr(profile, "alias", "") or getattr(profile, "instance_key", "")

        base: Dict[str, Any] = {
            "product": str(product or "").strip(),
            "version": str(version or "").strip(),
            "compat_mode": str(compat or "").strip().upper(),
            "system": str(system or "").strip(),
            "alias": str(alias or "").strip(),
        }
        for key, val in overrides.items():
            if key in ("signals", "wait_events", "error_codes", "objects"):
                base[key] = _str_tuple(val)
            elif key == "include_docsets":
                base[key] = bool(val)
            else:
                base[key] = str(val or "").strip() if val is not None else ""
        return cls(**base)


def layer_multiplier(kind: str, meta: Mapping[str, Any], *, is_docset: bool = False) -> float:
    """来源层倍率:本地导入层 > 官方文档集。"""
    if is_docset or bool(meta.get("docset")):
        return DOCSET_LAYER_WEIGHT
    return LOCAL_LAYER_WEIGHTS.get(str(kind or "").lower(), LOCAL_DEFAULT_WEIGHT)


def _signal_bonus(meta: Mapping[str, Any], ctx: EnvQueryContext) -> float:
    bonus = 0.0
    dom_case = str(meta.get("dominant_wait_class") or "").strip().upper()
    dom_ctx = ctx.dominant_wait_class.strip().upper()
    if dom_case and dom_ctx and dom_case == dom_ctx:
        bonus += SIGNAL_BONUS_STEP

    onset_case = str(meta.get("onset_shape") or "").strip().lower()
    onset_ctx = ctx.onset_shape.strip().lower()
    if onset_case and onset_ctx and onset_case == onset_ctx:
        bonus += ONSET_BONUS_STEP

    case_terms = _str_tuple(meta.get("signals")) + _str_tuple(meta.get("objects"))
    ctx_terms = ctx.signals + ctx.wait_events + ctx.error_codes + ctx.objects
    if case_terms and ctx_terms:
        case_low = " ".join(case_terms).lower()
        case_toks = set(kbtext.tokenize(case_low))
        hits = 0
        for term in dict.fromkeys(t.lower() for t in ctx_terms if t):
            if term in case_low:
                hits += 1
                continue
            toks = kbtext.query_tokens(term)
            if toks and all(tok in case_toks for tok in toks):
                hits += 1
        bonus += hits * SIGNAL_BONUS_STEP

    return min(SIGNAL_BONUS_CAP, round(bonus, 4))


def _case_multiplier(meta: Mapping[str, Any], ctx: EnvQueryContext, today: str) -> float:
    mult = 1.0
    case_sys = str(meta.get("system") or "").strip().lower()
    if case_sys and ctx.system and case_sys == ctx.system.strip().lower():
        mult *= CASE_SAME_SYSTEM

    ver_spec = _versions_spec(meta.get("versions"))
    if ver_spec and ctx.version:
        matched = kbversions.version_matches(ver_spec, ctx.version)
        if matched is True:
            mult *= CASE_SAME_VERSION
        elif matched is False:
            mult *= CASE_DIFF_VERSION

    case_compat = str(meta.get("compat_mode") or "").strip().upper()
    ctx_compat = ctx.compat_mode.strip().upper()
    if case_compat and ctx_compat and case_compat != "ANY" and ctx_compat != "ANY":
        mult *= CASE_SAME_COMPAT if case_compat == ctx_compat else CASE_DIFF_COMPAT

    conclusion = str(meta.get("conclusion") or "").strip()
    if conclusion in CASE_CONCLUSION_WEIGHT:
        mult *= CASE_CONCLUSION_WEIGHT[conclusion]

    if kbsup.fully_superseded(dict(meta)):
        mult *= CASE_SUPERSEDED_WEIGHT

    expires = str(meta.get("expires_at") or "").strip()
    if expires and today and expires < today:
        mult *= CASE_EXPIRED_WEIGHT

    return mult


def score_hit(base_score: float, kind: str, meta: Mapping[str, Any], ctx: EnvQueryContext,
              *, is_docset: bool = False, today: str = "", include_signal_bonus: bool = True) -> float:
    """计算环境感知加权分:在原始相关度分基础上叠加层级、环境、确证强度与信号交集加权。"""
    cur_day = today or datetime.date.today().isoformat()
    layer = layer_multiplier(kind, meta, is_docset=is_docset)
    bonus = 0.0
    extra = 1.0
    if not is_docset and not meta.get("docset"):
        if kind == "case":
            bonus = _signal_bonus(meta, ctx) if include_signal_bonus else 0.0
            extra = _case_multiplier(meta, ctx, cur_day)
        elif kind in ("runbook", "defect", "rule", "errata", "baseline"):
            pmeta = ctx.profile_meta()
            if pmeta:
                v = kbversions.judge(dict(meta), pmeta,
                                     versions_key="affected_versions" if kind == "defect" else "versions")
                if v.state == kbversions.NOT_APPLICABLE:
                    extra *= 0.60
    return round(max(0.0, (float(base_score) + bonus) * layer * extra), 4)


def docset_applies(manifest: Mapping[str, Any], ctx: EnvQueryContext) -> bool:
    """官方文档集是否适用于当前环境:明确不适用(不同产品/版本)时过滤掉。"""
    pmeta = ctx.profile_meta()
    if not pmeta or (not pmeta.get("product") and not pmeta.get("version")):
        return True
    ds_meta = {
        "product": manifest.get("product", ""),
        "versions": manifest.get("versions", ""),
    }
    verdict = kbversions.judge(ds_meta, pmeta)
    return verdict.state != kbversions.NOT_APPLICABLE


def should_query_docsets(ctx: EnvQueryContext, q_text: str,
                         *, include_docsets: Optional[bool] = None) -> bool:
    """是否触发官方文档集检索:显式开关优先,否则仅在明确查询版本行为/参数/错误码时按需触发。"""
    if include_docsets is not None:
        return bool(include_docsets)
    if ctx.include_docsets:
        return True
    if ctx.error_codes:
        return True
    return bool(_DOCSET_INTENT_RE.search(q_text or ""))
