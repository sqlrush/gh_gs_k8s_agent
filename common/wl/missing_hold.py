"""交潜在根因时「还差什么」里点名了白名单读不到、本问题还能申请却没申请的数据:render 出素材之前先拦一次(v1.7.2 rc7)。

**为什么要有。** 取数顺序是技能 → 白名单执行 → 白名单申请。模型执行了相近条目(比如只有合计、没有分项)之后,
常按「实测已足以下结论就停」交潜在根因,missing 里却明写还缺某个系统视图的某几列 —— 这项数据正是能把潜在根因
确证或排除的缺项,白名单里又没有条目能读,本该走申请。证据门不管取数级别,照常放行,申请就漏了。

**怎么认。** 只认模型自己在 root_causes[].missing 里**点名**的:列字典里的视图名(按同族归一,pg_stat_x 与
dbe_perf.global_stat_x 算一族),或只属于一族视图的列名(带下划线、不短于 COLUMN_MIN 个字符),或「按原因拆开的分项计数」
这类说法里带有登记分项族术语的(split_named_in)。不按文字意思猜别的视图(按现象配视图会把别的问题推去申请)。点名的视图还要是本问题检索时已确认没有条目能读的(台账 wl_unreadable,
search 带 --ledger 时经 attach_unreadable 写入)。只查潜在根因;已确证的判断不查。

**不拦。** 本问题已有读这一族视图的申请;申请次数已用完;这一族已经提醒过(台账 wl_held,每族只拦一次:
确实不需要时原样重交即可);截止线已过(调用方判断)。拦下时不出写作素材、不计证据门的修正次数(diagnose render 退出码 3)。
"""
from __future__ import annotations

import functools
import logging
import re
from dataclasses import replace
from typing import Any, Dict, Iterable, List, Optional, Sequence, Set, Tuple

logger = logging.getLogger(__name__)

MAX_UNREADABLE = 16           # 台账里最多记这么多族读不到的视图(先记的优先)
COLUMN_MIN = 5                # 按列名认视图时,列名至少这么长(且带下划线),太短的列名各族都有
LONG_COLUMN = 8               # 不带下划线的列名(indisvalid 这类)至少这么长、只属于一族视图,也按列名认(v1.7.3 rc7)
HOLD_STATUS = "potential"     # 只查潜在根因的「还差什么」
_NAME = re.compile(r"(?<![A-Za-z0-9_.])([A-Za-z_][A-Za-z0-9_]*(?:\.[A-Za-z_][A-Za-z0-9_]*)?)(?![A-Za-z0-9_])")

HOLD_TITLE = "【先申请，再交判断】潜在根因的「还差什么」里点名的这项数据，本问题检索时已确认白名单里没有条目能读；" \
             "本问题还能申请 %d 条，还没有为它申请："
HOLD_RULE = ("这项数据能把潜在根因确证或排除时，先用 gaussdb-whitelist propose 申请（带 --ledger 本轮台账，"
             "申请区块会自动进写作素材），再把这份判断原样重交 render；确实不需要它，就原样重交一次 render，不会再拦。"
             "这一步不出写作素材，也不占证据门的修正次数。")
TEMPLATE_HEAD = "申请写法（草稿按点名的列拟好；四项说明换成具体内容，常量需要按参数传的改成 {{参数名}} 并在 params 里说明）："


def _family(view: str) -> str:
    from . import symptoms
    return symptoms.family(view)


def merged_views(existing: Sequence[str], found: Iterable[str]) -> Tuple[str, ...]:
    """按族去重合并(保持先后,同一族留先记的名字),最多 MAX_UNREADABLE 个。返回新元组。"""
    seen: Set[str] = set()
    out: List[str] = []
    for view in [*existing, *found]:
        name = str(view or "").strip().lower()
        key = _family(name) if name else ""
        if key and key not in seen:
            seen.add(key)
            out.append(name)
    return tuple(out[:MAX_UNREADABLE])


def attach_unreadable(ledger_path: str, views: Iterable[str]) -> int:
    """search 带 --ledger 时调用:把检索确认没有条目能读的视图记进台账。返回这次给的个数;没有时不写台账。
    台账读写失败抛错,不吞(调用方在检索输出里如实说明,检索本身照常返回)。"""
    found = [str(v).strip() for v in views or () if str(v or "").strip()]
    if not found:
        return 0
    from ..evidence.ledger import load_ledger, update_ledger
    path = str(ledger_path or "").strip()
    if not path:
        raise ValueError("没有给台账路径")
    original = load_ledger(path)
    update_ledger(path, original, lambda cur: replace(cur, wl_unreadable=merged_views(cur.wl_unreadable, found)))
    return len(found)


@functools.lru_cache(maxsize=1)
def _dictionary() -> Tuple[Dict[str, str], Dict[str, str]]:
    """列字典 → (视图名 → 族, 只属于一族视图的列名 → 族)。审计函数不是视图,不算。"""
    from . import syscols
    dic = syscols.load()
    views = {v.lower(): _family(v) for v in dic.views if v not in dic.functions}
    owners: Dict[str, Set[str]] = {}
    for view, cols in dic.views.items():
        if view in dic.functions:
            continue
        for col in cols:
            owners.setdefault(col.lower(), set()).add(_family(view))
    columns = {c: next(iter(fams)) for c, fams in owners.items()
               if len(fams) == 1 and (("_" in c and len(c) >= COLUMN_MIN) or len(c) >= LONG_COLUMN)}
    return views, columns


def named_in(text: str) -> Dict[str, List[str]]:
    """文字里点名的视图族 → 点名的列(只写了视图名时为空列表)。"""
    views, columns = _dictionary()
    out: Dict[str, List[str]] = {}
    for m in _NAME.finditer(text or ""):
        token = m.group(1).lower()
        view, _, col = token.rpartition(".")
        if token not in views and view in views:                 # 「视图.列」:pg_x.col 这类写法(v1.7.3 rc7)
            fam = views[view]
            out[fam] = out.get(fam, []) + ([col] if col not in out.get(fam, []) else [])
        elif token in views:
            out.setdefault(views[token], [])
        elif token in columns:
            fam = columns[token]
            out[fam] = out.get(fam, []) + ([token] if token not in out.get(fam, []) else [])
    return out


# 「按原因拆开的分项计数」这类不写视图名的说法:写出拆开、分项、按类型 / 原因这类意思,且带有登记的分项族
# (cumulative.CAUSE_SPLITS)的术语(术语表认出的词根命中族前缀),就算点名了列字典里含这族至少两项分项的视图。
# 族清单、术语表、列字典都是数据,这里不认具体视图。
_SPLIT_INTENT = re.compile(r"拆开|拆分|分项|分类|各类|按[^，,。；;]{0,8}?(?:类型|原因|类别)")
SPLIT_PARTS_MIN = 2


@functools.lru_cache(maxsize=None)
def _split_views(prefix: str) -> Tuple[str, ...]:
    """列字典里含 prefix 这族至少 SPLIT_PARTS_MIN 项分项的视图族(审计函数不算)。"""
    from .. import cumulative
    from . import syscols
    dic = syscols.load()
    fams = [_family(view) for view, cols in dic.views.items() if view not in dic.functions
            and sum(1 for c in cols if cumulative.family(c) == prefix) >= SPLIT_PARTS_MIN]
    return tuple(dict.fromkeys(fams))


def split_named_in(text: str) -> Dict[str, List[str]]:
    """文字里用通用说法点到的分项族 → 视图族(列为空列表:没点名具体列)。"""
    if not _SPLIT_INTENT.search(text or ""):
        return {}
    from .. import cumulative
    from . import symptoms
    roots = symptoms.roots_of(text)
    out: Dict[str, List[str]] = {}
    for prefix in cumulative.CAUSE_SPLITS:
        stem = symptoms._words(prefix.rstrip("_"))
        if any(symptoms._hit_word(stem, root) for root in roots):
            out.update({fam: [] for fam in _split_views(prefix) if fam not in out})
    return out


def _proposed(ledger: Any) -> Set[str]:
    """本问题台账里的申请读到的视图族。"""
    from . import sqlparse
    out: Set[str] = set()
    for entry in getattr(ledger, "wl_proposals", ()) or ():
        parsed = sqlparse.parse(str(entry.get("sql") or ""))
        out |= {_family(src) for src in parsed.sources}
    return out


def pending(ledger: Any, judgment: Any) -> List[Tuple[str, List[str]]]:
    """潜在根因的 missing 里点名、本问题检索已确认读不到、还没申请、还没提醒过的视图:[(视图名, 点名的列)]
    (按点名先后)。已确证的判断不查(证据门已放行确证,缺项不改变结论)。"""
    if getattr(judgment, "status", "") != HOLD_STATUS:
        return []
    unreadable = {_family(v): v for v in getattr(ledger, "wl_unreadable", ()) or ()}
    if not unreadable:
        return []
    skip = _proposed(ledger) | {_family(v) for v in getattr(ledger, "wl_held", ()) or ()}
    found: Dict[str, List[str]] = {}
    for root in getattr(judgment, "root_causes", ()) or ():
        text = str(getattr(root, "missing", "") or "")
        for fam, cols in {**split_named_in(text), **named_in(text)}.items():
            if fam in unreadable and fam not in skip:
                found[fam] = list(dict.fromkeys(found.get(fam, []) + cols))
    return [(unreadable[fam], cols) for fam, cols in found.items()]


def _selected_session() -> str:
    """本进程选中的会话句柄(--session 或 GSDB_SESSION);没有或不合法时为空串。"""
    from .. import session as sess
    from ..config import ConfigError
    try:
        return sess.selected() or ""
    except ConfigError as exc:
        logger.warning("会话句柄不可用,申请次数按台账估: %s", exc)
        return ""


def proposals_left(ledger: Any, ledger_ref: str = "", session: Optional[str] = None) -> int:
    """本问题还能申请几条:有会话句柄(不给时取本进程选中的句柄)时按白名单的计数文件;没有时按台账里已有的申请条数估。"""
    from . import budget
    from . import settings as wl_settings
    limits = wl_settings.load().budget
    handle = _selected_session() if session is None else session
    if handle:
        try:
            return budget.load(handle, ledger_ref, limits).remaining("propose")
        except (OSError, ValueError) as exc:
            logger.warning("读白名单申请次数失败,按台账估: %s", exc)
    return max(0, limits[2] - len(getattr(ledger, "wl_proposals", ()) or ()))


def hold_text(views: Sequence[Tuple[str, List[str]]], left: int) -> str:
    """拦下时的说明:点名的视图、怎么做,附第一个视图的申请写法。"""
    from . import cmds, symptoms
    lines = [HOLD_TITLE % left]
    lines += ["- 视图 %s%s" % (view, "（点名的列 %s）" % "、".join(cols) if cols else "") for view, cols in views]
    lines.append(HOLD_RULE)
    view, cols = views[0]
    draft = symptoms.draft_sql(symptoms.RelatedView(view, 0.0, tuple(cols)))
    if draft:
        lines += ["", TEMPLATE_HEAD, "```bash", cmds.propose_template(draft), "```"]
    return "\n".join(lines) + "\n"


def hold(ledger_ref: str, ledger: Any, judgment: Any, session: Optional[str] = None) -> str:
    """要拦时记下「已提醒」并返回说明;不拦返回空串。记不进台账时不拦(否则每次重交都会被拦)。"""
    views = pending(ledger, judgment)
    if not views:
        return ""
    left = proposals_left(ledger, ledger_ref, session)
    if left <= 0:
        return ""
    from ..evidence.ledger import update_ledger
    try:
        update_ledger(ledger_ref, ledger, lambda cur: replace(
            cur, wl_held=merged_views(cur.wl_held, [view for view, _cols in views])))
    except (OSError, ValueError) as exc:
        logger.warning("记「已提醒申请」失败,本次不拦: %s", exc)
        return ""
    return hold_text(views, left)
