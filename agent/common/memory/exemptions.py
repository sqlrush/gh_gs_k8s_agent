"""巡检/告警双层豁免存储(D8):本地按实例临时存放 + 共享随知识库下发,冲突以共享为准。

两层来源:
  1. 共享层(shared): <kb>/exemptions/*.yaml,由管理员随知识库统一维护下发;
     支持 action='exempt'(共享豁免) 与 action='enforce'(共享强制收回,否决本地豁免)。
  2. 本地层(local): <state_dir>/memory/exemptions/<instance_key>.json(0600 原子写),
     供单实例临时静默(带过期日期 expires_at)。

合并裁决规则(D8):
  - 所有已过期条目(expires_at < today)自动失效;
  - 同 (code, object) 冲突时一律以共享层为准;
  - 若共享层声明 action='enforce'(对象匹配或通配 '*'),本地对同项的豁免立即失效。
"""
from __future__ import annotations

import datetime as _dt
import json
import os
import pathlib
import re
import threading
from dataclasses import dataclass
from typing import Any, Dict, List, Mapping, Optional, Sequence, Tuple

import yaml

from .. import config as gconfig

EXEMPTIONS_SUBDIR = "exemptions"
SOURCE_SHARED = "shared"
SOURCE_LOCAL = "local"
ACTION_EXEMPT = "exempt"
ACTION_ENFORCE = "enforce"
_SAFE_RE = re.compile(r"[^A-Za-z0-9_.-]+")


def _slug(raw: str) -> str:
    cleaned = _SAFE_RE.sub("-", str(raw or "").strip()).strip("-.")
    return cleaned or "default"


def _today_str(today: str = "") -> str:
    return today.strip() or _dt.date.today().isoformat()


@dataclass(frozen=True)
class Exemption:
    code: str
    object: str
    reason: str
    approved_by: str = ""
    expires_at: str = ""            # YYYY-MM-DD,空表示不过期
    source: str = SOURCE_LOCAL      # shared / local
    action: str = ACTION_EXEMPT     # exempt / enforce(共享层否决本地)
    instance: str = ""              # 共享层可选实例限定;空或 '*' 表示全实例

    def key(self) -> Tuple[str, str]:
        return (self.code.strip().lower(), (self.object.strip() or "*").lower())

    def to_dict(self) -> Dict[str, Any]:
        return {
            "code": self.code,
            "object": self.object,
            "reason": self.reason,
            "approved_by": self.approved_by,
            "expires_at": self.expires_at,
            "source": self.source,
            "action": self.action,
            "instance": self.instance,
        }

    @classmethod
    def from_dict(cls, data: Mapping[str, Any], *, default_source: str = SOURCE_LOCAL) -> Optional["Exemption"]:
        code = str(data.get("code") or "").strip()
        if not code:
            return None
        act = str(data.get("action") or ACTION_EXEMPT).strip().lower()
        if act not in (ACTION_EXEMPT, ACTION_ENFORCE):
            act = ACTION_EXEMPT
        src = str(data.get("source") or default_source).strip().lower()
        if src not in (SOURCE_SHARED, SOURCE_LOCAL):
            src = default_source
        return cls(
            code=code,
            object=str(data.get("object") or "*").strip() or "*",
            reason=str(data.get("reason") or "").strip(),
            approved_by=str(data.get("approved_by") or "").strip(),
            expires_at=str(data.get("expires_at") or "").strip(),
            source=src,
            action=act,
            instance=str(data.get("instance") or "").strip(),
        )


def is_expired(ex: Exemption, *, today: str = "") -> bool:
    if not ex.expires_at:
        return False
    return ex.expires_at < _today_str(today)


def _matches_instance(ex_instance: str, instance_key: str) -> bool:
    inst = ex_instance.strip()
    if not inst or inst == "*":
        return True
    if not instance_key:
        return True
    return inst.lower() == instance_key.strip().lower() or inst.lower() in instance_key.strip().lower()


def load_shared_exemptions(
    kb_dir: Optional[pathlib.Path],
    *,
    instance_key: str = "",
) -> Tuple[Exemption, ...]:
    """从知识库目录 <kb>/exemptions/*.yaml 加载共享豁免条目。"""
    if kb_dir is None:
        return ()
    root = pathlib.Path(kb_dir) / EXEMPTIONS_SUBDIR
    if not root.is_dir():
        return ()
    out: List[Exemption] = []
    for path in sorted(root.glob("*.y*ml")):
        try:
            raw = yaml.safe_load(path.read_text(encoding="utf-8"))
        except (OSError, UnicodeDecodeError, yaml.YAMLError) as exc:
            import sys as _sys
            print("warn: 共享豁免文件 %s 解析失败，已跳过(%s)" % (path.name, exc), file=_sys.stderr)
            continue
        if raw is None:
            continue
        rows = raw.get("exemptions") if isinstance(raw, Mapping) else raw
        if not isinstance(rows, list):
            import sys as _sys
            print("warn: 共享豁免文件 %s 结构无效(期望列表或含 exemptions 列表的映射)，已跳过" % path.name, file=_sys.stderr)
            continue
        for idx, item in enumerate(rows):
            if not isinstance(item, Mapping):
                import sys as _sys
                print("warn: 共享豁免文件 %s 第 %d 条不是键值映射，已跳过" % (path.name, idx + 1), file=_sys.stderr)
                continue
            ex = Exemption.from_dict(item, default_source=SOURCE_SHARED)
            if ex is None:
                import sys as _sys
                print("warn: 共享豁免文件 %s 第 %d 条缺少必填字段 code，已跳过" % (path.name, idx + 1), file=_sys.stderr)
                continue
            ex = Exemption(
                code=ex.code, object=ex.object, reason=ex.reason,
                approved_by=ex.approved_by, expires_at=ex.expires_at,
                source=SOURCE_SHARED, action=ex.action, instance=ex.instance,
            )
            if _matches_instance(ex.instance, instance_key):
                out.append(ex)
    return tuple(out)


def local_exemptions_path(instance_key: str) -> pathlib.Path:
    return gconfig.state_dir() / "memory" / EXEMPTIONS_SUBDIR / ("%s.json" % _slug(instance_key))


def load_local_exemptions(instance_key: str) -> Tuple[Exemption, ...]:
    """加载本实例的本地临时豁免列表。"""
    path = local_exemptions_path(instance_key)
    try:
        raw = json.loads(path.read_text(encoding="utf-8"))
    except (FileNotFoundError, OSError, UnicodeDecodeError, ValueError):
        return ()
    rows = raw.get("exemptions") if isinstance(raw, Mapping) else raw
    if not isinstance(rows, list):
        return ()
    out: List[Exemption] = []
    for item in rows:
        if isinstance(item, Mapping):
            ex = Exemption.from_dict(item, default_source=SOURCE_LOCAL)
            if ex is not None:
                out.append(Exemption(
                    code=ex.code, object=ex.object, reason=ex.reason,
                    approved_by=ex.approved_by, expires_at=ex.expires_at,
                    source=SOURCE_LOCAL, action=ACTION_EXEMPT, instance=instance_key,
                ))
    return tuple(out)


def save_local_exemptions(instance_key: str, items: Sequence[Exemption]) -> pathlib.Path:
    from .. import io_util
    path = local_exemptions_path(instance_key)
    payload = {"instance_key": instance_key, "exemptions": [e.to_dict() for e in items]}
    return io_util.atomic_write_0600(path, json.dumps(payload, ensure_ascii=False, indent=2) + "\n")


def add_local_exemption(
    instance_key: str,
    *,
    code: str,
    obj: str,
    reason: str,
    approved_by: str = "",
    expires_at: str = "",
) -> Tuple[Exemption, ...]:
    """新增或覆盖一条本地实例豁免(同 code+object 去重替换)。"""
    cur = list(load_local_exemptions(instance_key))
    new_item = Exemption(
        code=code.strip(),
        object=obj.strip() or "*",
        reason=reason.strip(),
        approved_by=approved_by.strip(),
        expires_at=expires_at.strip(),
        source=SOURCE_LOCAL,
        action=ACTION_EXEMPT,
        instance=instance_key,
    )
    kept = [x for x in cur if x.key() != new_item.key()]
    kept.append(new_item)
    save_local_exemptions(instance_key, kept)
    return tuple(kept)


def remove_local_exemption(instance_key: str, *, code: str, obj: str) -> Tuple[Exemption, ...]:
    target = (code.strip().lower(), (obj.strip() or "*").lower())
    cur = load_local_exemptions(instance_key)
    kept = tuple(x for x in cur if x.key() != target)
    save_local_exemptions(instance_key, kept)
    return kept


def merge_exemptions(
    shared: Sequence[Exemption],
    local: Sequence[Exemption],
    *,
    today: str = "",
) -> Tuple[Exemption, ...]:
    """D8 双层豁免合并:跳过过期项,冲突时一律以共享为准,共享 enforce 否决本地豁免。"""
    day = _today_str(today)
    live_shared = [e for e in shared if not is_expired(e, today=day)]
    live_local = [e for e in local if not is_expired(e, today=day)]

    shared_by_key: Dict[Tuple[str, str], Exemption] = {}
    enforced_codes: set = set()
    for ex in live_shared:
        k = ex.key()
        shared_by_key[k] = ex
        if ex.action == ACTION_ENFORCE and k[1] == "*":
            enforced_codes.add(k[0])

    merged: Dict[Tuple[str, str], Exemption] = {}
    # 先放本地有效豁免(被共享同键或共享通配 enforce 覆盖/否决的跳过)
    for ex in live_local:
        if ex.action != ACTION_EXEMPT:
            continue
        k = ex.key()
        if k in shared_by_key or k[0] in enforced_codes:
            continue
        merged[k] = ex

    # 再放共享层豁免(仅 action == exempt 生效;action == enforce 仅作否决不加入豁免清单)
    for k, ex in shared_by_key.items():
        if ex.action == ACTION_EXEMPT:
            merged[k] = ex

    return tuple(sorted(merged.values(), key=lambda e: (0 if e.source == SOURCE_SHARED else 1, e.code, e.object)))


def effective_exemptions(
    instance_key: str,
    *,
    kb_dir: Optional[pathlib.Path] = None,
    today: str = "",
) -> Tuple[Exemption, ...]:
    """读取并合并共享与本地两层有效豁免。"""
    shared = load_shared_exemptions(kb_dir, instance_key=instance_key)
    local = load_local_exemptions(instance_key)
    return merge_exemptions(shared, local, today=today)


_EVIDENCE_OBJ_PREFIX_RE = re.compile(r"^\s*([a-zA-Z_][\w$]*\.[a-zA-Z_][\w$]*)\s*[：:]")


def _finding_code_obj(item: Any) -> Tuple[str, str, str]:
    if isinstance(item, Mapping):
        code = str(item.get("code") or item.get("exemption_code") or "").strip().lower()
        obj = str(item.get("object") or item.get("target") or item.get("table") or "").strip().lower()
        ev = str(item.get("evidence") or item.get("summary") or "").strip()
    else:
        code = str(getattr(item, "code", "") or getattr(item, "exemption_code", "") or "").strip().lower()
        obj = str(getattr(item, "object", "") or getattr(item, "target", "") or "").strip().lower()
        ev = str(getattr(item, "evidence", "") or getattr(item, "summary", "") or "").strip()
    if not obj and ev:
        m = _EVIDENCE_OBJ_PREFIX_RE.match(ev)
        if m:
            obj = m.group(1).strip().lower()
    return code, obj, ev.lower()


def _match_exemption(
    code: str,
    obj: str,
    exemptions: Sequence[Exemption],
    evidence_lower: str = "",
) -> Optional[Exemption]:
    if not code:
        return None
    for ex in exemptions:
        ek_code, ek_obj = ex.key()
        if ek_code != code:
            continue
        if ek_obj == "*" or (obj and ek_obj == obj):
            return ex
        if not obj and evidence_lower and re.search(r"(?<![a-z0-9_.])" + re.escape(ek_obj) + r"(?![a-z0-9_.])", evidence_lower):
            return ex
    return None


def filter_exempted(
    findings: Sequence[Any],
    exemptions: Sequence[Exemption],
) -> Tuple[List[Any], List[Tuple[Any, Exemption]]]:
    """将 findings 拆分为 (未豁免的活跃问题, 已豁免的 (finding, Exemption) 列表)。"""
    active: List[Any] = []
    skipped: List[Tuple[Any, Exemption]] = []
    for f in findings:
        code, obj, ev_low = _finding_code_obj(f)
        hit = _match_exemption(code, obj, exemptions, evidence_lower=ev_low)
        if hit is not None:
            skipped.append((f, hit))
        else:
            active.append(f)
    return active, skipped


def render_exemption_template() -> str:
    """共享豁免导入模板(管理员可放到 <kb>/exemptions/<name>.yaml 随知识库下发)。"""
    return (
        "# 共享豁免清单模板(放入 <kb>/exemptions/*.yaml 随知识库下发;冲突时优先于本机临时豁免)\n"
        "exemptions:\n"
        "  - code: autovacuum_dead_tuples\n"
        "    object: public.batch_staging_log\n"
        "    instance: \"*\"                 # '*' 表示全实例,或填具体 instance_key\n"
        "    action: exempt                # exempt=放行豁免; enforce=强制收回并否决本地同项豁免\n"
        "    reason: \"每日定时全量 TRUNCATE 的临时落地表,无需常规清理告警\"\n"
        "    approved_by: \"dba-team\"\n"
        "    expires_at: \"2027-01-01\"      # YYYY-MM-DD,过期后自动失效\n"
    )
