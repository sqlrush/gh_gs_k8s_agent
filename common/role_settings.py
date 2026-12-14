"""库级 / 用户级参数覆盖(白名单 config.db_role_settings,读 pg_db_role_setting)的解析、归类与展示 —— 纯函数,不连库。

参数体检(gaussdb-config)与变更追溯(gaussdb-changes)共用。

**这类覆盖为什么要单独看。** 参数体检读 pg_settings,那是取数会话自己看到的值;`ALTER DATABASE … SET`、
`ALTER ROLE … SET`、`ALTER ROLE … IN DATABASE … SET` 落下的默认值只在对应库 / 用户的新连接上生效,
pg_settings 与 WDR 快照的参数差异都看不到。计划类(`enable_*` 等)被覆盖时同一条 SQL 在那个库上会走不同的计划,
内存类(`work_mem` 等)被覆盖时算子可用内存与实例级不同 —— 这两类要点名。

**查不了的要说清:** 会话里 SET 的值只在那个会话里可见,没有视图能从别的会话读到;函数上 `SET` 的参数不在这里。
优先级(openGauss 源码 guc.h 的 GucSource 顺序):会话 SET > 客户端连接参数 > 用户在某库 > 用户 > 库 > 实例级配置。
"""
from __future__ import annotations

from dataclasses import dataclass
from typing import Callable, Iterable, List, Optional, Sequence, Tuple

from .grmp.values import is_null
from .guc_policy import OBSERVABILITY

SCRIPT = "config.db_role_settings"

PLAN, MEMORY, OTHER = "plan", "memory", ""
KIND_CN = {PLAN: "计划类", MEMORY: "内存类", OTHER: ""}

# 不以 enable_ 开头、但同样左右计划选择的参数(代价常数、连接重排上限、并行度等)
_PLAN_NAMES = frozenset({
    "random_page_cost", "seq_page_cost", "cpu_tuple_cost", "cpu_index_tuple_cost", "cpu_operator_cost",
    "effective_cache_size", "default_statistics_target", "from_collapse_limit", "join_collapse_limit",
    "cursor_tuple_fraction", "constraint_exclusion", "geqo", "geqo_threshold", "query_dop", "plan_cache_mode",
    "sql_beta_feature", "rewrite_rule", "cost_param", "best_agg_plan",
})
_MEMORY_NAMES = frozenset({"work_mem", "maintenance_work_mem", "temp_buffers", "query_mem", "query_max_mem",
                           "max_stack_depth"})
# 取值不展示(与参数体检 --show 同一条规矩:口令类取值不进聊天记录与报告存档)
_REDACT = ("password", "passwd", "secret", "token", "key_file", "ssl_key")
_PRECEDENCE = "会话里 SET > 客户端连接参数 > 用户在某库 > 用户 > 库 > 实例级配置"
SESSION_LIMIT = ("会话里 SET 的值只在那个会话里可见，没有任何视图能从别的会话读到，这里查不了；"
                 "函数定义上带的参数设置也不在这里")
LOGIN_TIMING = "这些默认值在**新建连接**登录时生效，连接池里已经建好的连接要重连后才用上"
EFFECT = {
    PLAN: "同一条 SQL 在这些库 / 用户上可能走与别处不同的执行计划（连接方式、扫描方式跟着变）",
    MEMORY: "排序、哈希等算子在这些库 / 用户上可用的内存与实例级不同：比实例级小更容易落盘变慢，"
            "比实例级大则并发一高有内存超用的风险",
}


@dataclass(frozen=True)
class Override:
    """一条覆盖。db / role 为空串表示「所有库」/「所有用户」;per_db / per_role 才是作用范围的依据。"""
    db: str
    role: str
    per_db: bool
    per_role: bool
    name: str
    value: str
    kind: str = OTHER

    @property
    def redacted(self) -> bool:
        return any(w in self.name for w in _REDACT)

    @property
    def shown_value(self) -> str:
        return "[已隐去]" if self.redacted else (self.value or "(空)")


def kind_of(name: str, category: str = "") -> str:
    """计划类 / 内存类 / 其他。category 是 pg_settings.category(有就优先用),没有时按参数名判断。"""
    low, cat = (name or "").strip().lower(), (category or "").strip().lower()
    if low in OBSERVABILITY:
        return OTHER
    if cat.startswith("query tuning") or (low.startswith("enable_") and not cat) or low in _PLAN_NAMES:
        return PLAN
    if cat.startswith("resource usage / memory") or low in _MEMORY_NAMES or low.endswith("_mem"):
        return MEMORY
    return OTHER


def _flag(value) -> bool:
    return str(value).strip().lower() in ("1", "t", "true", "on", "yes")


def _split(setting: str) -> Optional[Tuple[str, str]]:
    """「参数名=值」按第一个 = 拆(值里可能还有 =)。没有 = 的认不出,返回 None。"""
    text = "" if is_null(setting) else str(setting)
    name, sep, value = text.partition("=")
    name = name.strip().lower()
    return (name, value.strip()) if sep and name else None


def parse(rows: Iterable[dict], category: Callable[[str], str] = lambda _n: "") -> Tuple[Override, ...]:
    """取数结果 → 覆盖清单(按 order 排好)。category(参数名) 给 pg_settings.category,取不到返回空串。"""
    out: List[Override] = []
    for row in rows or ():
        if not isinstance(row, dict):
            continue
        pair = _split(row.get("setting"))
        if pair is None:
            continue
        per_db, per_role = _flag(row.get("per_db")), _flag(row.get("per_role"))
        out.append(Override(
            db=str(row.get("db_name") or "").strip() if per_db else "",
            role=str(row.get("role_name") or "").strip() if per_role else "",
            per_db=per_db, per_role=per_role, name=pair[0], value=pair[1],
            kind=kind_of(pair[0], category(pair[0]))))
    return order(out)


def order(items: Iterable[Override]) -> Tuple[Override, ...]:
    """计划类在前、内存类其次;同类按库、用户、参数名。"""
    rank = {PLAN: 0, MEMORY: 1, OTHER: 2}
    return tuple(sorted(items, key=lambda o: (rank.get(o.kind, 2), o.db, o.role, o.name)))


def scope_text(o: Override) -> str:
    """作用范围的中文。库名 / 用户名取不到(权限或对象已删)时照实写取不到,不能写成「所有」。"""
    db = ("库 `%s`" % o.db) if o.db else "库（名字取不到）"
    role = ("用户 `%s`" % o.role) if o.role else "用户（名字取不到）"
    if o.per_db and o.per_role:
        return "%s 在%s上" % (role, db)
    if o.per_db:
        return "%s的所有用户" % db
    if o.per_role:
        return "%s（所有库）" % role
    return "所有库的所有用户"


def by_kind(items: Sequence[Override], kind: str) -> List[Override]:
    return [o for o in items if o.kind == kind]


def _kind_lines(items: Sequence[Override]) -> List[str]:
    lines = []
    for kind, title in ((PLAN, "计划类参数被覆盖（`enable_*` 等）"), (MEMORY, "内存类参数被覆盖（`work_mem` 等）")):
        hit = by_kind(items, kind)
        if hit:
            where = "；".join("%s：`%s=%s`" % (scope_text(o), o.name, o.shown_value) for o in hit[:5])
            lines.append("**%s**：%s —— %s。\n" % (title, where, EFFECT[kind]))
    return lines


def markdown_section(items: Sequence[Override], note: str = "",
                     instance: Callable[[str], str] = lambda _n: "",
                     self_affected: Sequence[str] = ()) -> str:
    """参数体检报告里的一节。note 非空 = 取不到(原因);instance(参数名) 给实例级值的展示文字。"""
    out = ["## 库级 / 用户级参数覆盖\n\n"]
    if note:
        out.append("> 库级 / 用户级参数覆盖取不到：%s。这部分这次没查，**不等于没有覆盖**。\n> %s。\n"
                   % (note.rstrip("。"), SESSION_LIMIT))
        return "".join(out)
    out.append("> 下面是 `ALTER DATABASE / ALTER ROLE … SET` 落下的默认值：它们会在对应库或用户上**覆盖实例级值**，"
               "上面的体检读的是实例级（本次取数会话）的值，看不到它们。生效顺序：%s；%s。\n> %s。\n\n"
               % (_PRECEDENCE, LOGIN_TIMING, SESSION_LIMIT))
    if not items:
        out.append("没有库级或用户级参数覆盖 —— 各库、各用户新建的连接用的都是实例级值。\n\n")
    else:
        out.extend(_kind_lines(items))
        out.append("\n" + _table(items, instance))
    if self_affected:
        out.append("\n本次取数会话自己也被覆盖了：%s 在上面体检里读到的是覆盖后的值，不是实例级配置。\n"
                   % "、".join("`%s`" % n for n in self_affected))
    return "".join(out)


def _table(items: Sequence[Override], instance: Callable[[str], str]) -> str:
    rows = ["| 作用范围 | 参数 | 覆盖值 | 实例级值 | 类别 |", "|---|---|---|---|---|"]
    for o in items:
        inst = "[已隐去]" if o.redacted else (instance(o.name) or "-")
        rows.append("| %s | `%s` | `%s` | %s | %s |" % (scope_text(o), o.name, o.shown_value, inst,
                                                      KIND_CN.get(o.kind) or "-"))
    return "\n".join(rows) + "\n"


def brief_lines(items: Sequence[Override], cap: int) -> List[str]:
    """变更追溯里的几行:计划类、内存类在前,最多 cap 条,并写明没有设置时间。"""
    if not items:
        return []
    lines = ["### 库级 / 用户级参数覆盖（当前生效，没有设置时间）"]
    for o in items[:max(0, cap)]:
        tag = ("（%s）" % KIND_CN[o.kind]) if o.kind else ""
        lines.append("- %s：`%s=%s`%s" % (scope_text(o), o.name, o.shown_value, tag))
    more = len(items) - max(0, cap)
    lines.append("- 共 %d 条%s。系统表里没有设置时间，只能说明「现在有」，不能说明是这段时间设的；%s。"
                 % (len(items), ("（还有 %d 条见 --detail）" % more) if more > 0 else "", LOGIN_TIMING.replace("**", "")))
    return lines


def to_dicts(items: Sequence[Override]) -> List[dict]:
    """JSON 输出用。"""
    return [{"scope": scope_text(o).replace("`", ""), "db": o.db, "role": o.role, "per_db": o.per_db,
             "per_role": o.per_role, "param": o.name, "value": o.shown_value, "kind": o.kind} for o in items]


__all__ = ["SCRIPT", "PLAN", "MEMORY", "OTHER", "KIND_CN", "EFFECT", "SESSION_LIMIT", "LOGIN_TIMING", "Override",
           "kind_of", "parse", "order", "scope_text", "by_kind", "markdown_section", "brief_lines", "to_dicts"]
