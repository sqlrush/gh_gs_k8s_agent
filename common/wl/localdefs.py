"""本机登记目录与技能代码:哪些条目是我方的(含正文)、哪个技能在用它。

登记目录按 common/grmp/registry.default_dir()(GRMP_REGISTRY 优先)。这里宽松地读 YAML(只取名字、正文、参数、执行库),
不走 script.load_script 的严格校验:那份校验是注册期的事,运行期认「是不是我方的」不该因为一个新键(如宽口径条目的
dynamic)整条认不出。所属技能按「哪个技能目录的代码里出现了这个脚本全名」得出,与 gaussdb-login 自检的 used_names
同一口径(全串出现即算;自检脚本本身、本技能不算)。
"""
from __future__ import annotations

import dataclasses
import functools
import os
import pathlib
from typing import Dict, Optional, Tuple

import yaml

from ..grmp.registry import API_SUBDIR, default_dir

ADHOC_GROUP = "adhoc"
SELF_SKILL = "gaussdb-whitelist"
_SKIP_FILES = frozenset({"selfcheck.py"})
# 汇总类技能排在后面:同一条脚本几个技能都在用时,优先指给专门的那个
_LATE = ("gaussdb-health", "gaussdb-diagnose", "gaussdb-inspect", "gaussdb-login")
# 共用采集器(不在任何技能目录里)→ 归给哪个技能
_SHARED = {"histchain.py": "gaussdb-lockwait"}
_LOADER = getattr(yaml, "CSafeLoader", yaml.SafeLoader)     # 有 libyaml 时快一个数量级(技能每次启动都读一遍)


@dataclasses.dataclass(frozen=True)
class LocalParam:
    name: str
    type: str
    description: str = ""


@dataclasses.dataclass(frozen=True)
class LocalDef:
    name: str
    sql: str
    group: str
    description: str = ""
    params: Tuple[LocalParam, ...] = ()
    database_type: str = "postgres"


def _read(path: pathlib.Path, group: str) -> Optional[LocalDef]:
    try:
        data = yaml.load(path.read_text(encoding="utf-8"), Loader=_LOADER) or {}
    except (OSError, yaml.YAMLError, UnicodeDecodeError):
        return None
    if not isinstance(data, dict) or not data.get("name") or not data.get("sql"):
        return None
    params = tuple(LocalParam(str(p.get("key")), str(p.get("type") or ""), str(p.get("description") or ""))
                   for p in (data.get("params") or []) if isinstance(p, dict) and p.get("key"))
    return LocalDef(name=str(data["name"]), sql=str(data["sql"]), group=group,
                    description=str(data.get("description") or ""), params=params,
                    database_type=str(data.get("database_type") or "postgres"))


@functools.lru_cache(maxsize=4)
def _load(root: str) -> Tuple[LocalDef, ...]:
    base = pathlib.Path(root)
    if not base.is_dir():
        return ()
    out = []
    for path in sorted(base.rglob("*.yaml")):
        group = path.relative_to(base).parts[0]
        if group == API_SUBDIR:
            continue
        found = _read(path, group)
        if found is not None:
            out.append(found)
    return tuple(out)


def local_defs(root: Optional[pathlib.Path] = None) -> Dict[str, LocalDef]:
    """名字 → 本机登记的定义(含宽口径条目)。目录不在(技能包没带登记目录)时为空。"""
    return {d.name: d for d in _load(str(root or default_dir()))}


def skills_root() -> Optional[pathlib.Path]:
    """技能目录:GSDB_SKILLS_DIR 优先;源码布局是 agent/skills,技能包布局是 common 的上一级。"""
    here = pathlib.Path(__file__).resolve().parents[2]
    env = os.environ.get("GSDB_SKILLS_DIR")
    for cand in ([pathlib.Path(env)] if env else []) + [here / "skills", here]:
        if cand.is_dir() and any(cand.glob("gaussdb-*")):
            return cand
    return None


def _skill_texts(root: pathlib.Path) -> Dict[str, str]:
    out: Dict[str, str] = {}
    for skill in sorted(root.glob("gaussdb-*")):
        if not skill.is_dir() or skill.name == SELF_SKILL:
            continue
        files = [p for p in skill.rglob("*.py") if p.name not in _SKIP_FILES]
        out[skill.name] = "\n".join(p.read_text(encoding="utf-8", errors="replace") for p in files)
    common = root / "common" if (root / "common").is_dir() else root.parent / "common"
    for file, skill in _SHARED.items():
        path = common / file
        if path.is_file():
            out[skill] = out.get(skill, "") + "\n" + path.read_text(encoding="utf-8", errors="replace")
    return out


def _rank(skill: str) -> Tuple[int, str]:
    return (_LATE.index(skill) + 1 if skill in _LATE else 0, skill)


@functools.lru_cache(maxsize=4)
def _owners(root: str, names: Tuple[str, ...]) -> Tuple[Tuple[str, str], ...]:
    texts = _skill_texts(pathlib.Path(root))
    out = []
    for name in names:
        users = sorted((s for s, text in texts.items() if name in text), key=_rank)
        if users:
            out.append((name, users[0]))
    return tuple(out)


def owners_of(names: Tuple[str, ...], root: Optional[pathlib.Path] = None) -> Dict[str, str]:
    """脚本名 → 用它的技能(几个技能都用时取专门的那个)。没有技能目录时为空。"""
    base = root or skills_root()
    if base is None:
        return {}
    return dict(_owners(str(base), tuple(names)))


def users_of(name: str, root: Optional[pathlib.Path] = None) -> Tuple[str, ...]:
    """全部在用这条脚本的技能(调试与单测用)。"""
    base = root or skills_root()
    if base is None:
        return ()
    texts = _skill_texts(base)
    return tuple(sorted((s for s, text in texts.items() if name in text), key=_rank))
