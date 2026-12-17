"""三级申请的检查:只读、结构、四项说明。全部检查都跑完再一起退回(problems 逐条),不在第一条就停。

结构:单条语句、不超过 4000 字符;变量一律写成 {{参数名}} 且与 --param 一一对应(String 参数要带单引号);
输出有界(LIMIT 不超过 1000 / 整体聚合 / 已知的小视图);读 SQL 执行历史、WDR 快照、ASP 采样的必须在 postgres 执行。
说明:用途、现在缺什么、拿到后怎么判断、对结论的影响都要写,不能是空话;「怎么判断」要引用这条 SQL 的输出列名。
"""
from __future__ import annotations

import dataclasses
import json
import re
from typing import Any, Dict, List, Optional, Sequence, Tuple

from ..grmp import routing
from . import readonly, sqlparse
from . import sqltoken as st
from .match import canon
from .params import ParamSpec, convert

MAX_SQL = 4000
LIMIT_MAX = 1000
TYPES = {"integer": "Integer", "string": "String", "boolean": "Boolean", "datetime": "DateTime",
         "timestamp": "Timestamp"}
SMALL_VIEWS = frozenset("""pg_stat_database_conflicts pg_stat_database pg_database pg_roles pg_user pg_settings
pg_stat_bgwriter pg_stat_replication pg_replication_slots pg_prepared_xacts pg_tablespace pg_stat_archiver
pg_stat_get_wal_senders pg_stat_get_wal_receiver pg_stat_wal_receiver pg_extension dbe_perf.instance_time
pg_control_checkpoint pg_control_system gs_instance_time pg_namespace""".split())
_POSTGRES_ONLY = re.compile(r"statement_history|^snapshot\.|gs_asp|gs_wlm_session_history|wdr")
_BUSINESS_HINT = re.compile(r"^(pg_class|pg_namespace|pg_attribute|pg_index|pg_stats|pg_proc|pg_constraint|"
                            r"pg_stat_user_|pg_statio_user_|pg_stat_xact_user_|pg_stat_all_|pg_statio_all_|"
                            r"pg_indexes|pg_tables|pg_views|pg_partition|information_schema\.|adm_|db_|my_)")
_VAGUE = ("为了", "更好地", "更好", "进一步", "排查", "分析", "诊断", "定位", "问题", "原因", "确认", "数据", "信息",
          "需要", "帮助", "提高", "提升", "准确率", "准确", "情况", "相关", "查看", "了解", "结论", "判断", "影响",
          "可以", "能够", "用于", "获取", "拿到", "看看", "一下", "这个", "这条", "SQL", "sql", "结果", "有助于",
          "便于", "方便", "更加", "以便", "从而", "辅助", "支持", "我们", "就能", "能")
_STOCK = frozenset({"无", "略", "暂无", "同上", "待补充", "todo", "n/a", "na", "见上", "不知道", "无影响", "-"})
_PUNCT = re.compile(r"[\s,，。.;；:：、!！?？()（）\"'“”‘’【】\[\]-]+")


@dataclasses.dataclass(frozen=True)
class ProposedParam:
    name: str
    type: str
    description: str
    example: str

    def to_dict(self) -> dict:
        return {"name": self.name, "type": self.type, "description": self.description, "example": self.example}


def parse_param(text: str) -> Tuple[Optional[ProposedParam], Optional[str]]:
    """「名:类型:说明:示例」→ ProposedParam。示例是 DateTime 时它自己带冒号,从末尾认。"""
    parts = (text or "").split(":", 2)
    if len(parts) < 3:
        return None, "--param %r 应写成 名:类型:说明:示例" % text
    name, kind, rest = parts[0].strip(), parts[1].strip(), parts[2]
    canon_type = TYPES.get(kind.lower())
    if canon_type is None:
        return None, "--param %s 的类型 %r 不认识（可选 Integer / String / Boolean / DateTime / Timestamp）" % (name, kind)
    m = re.search(r":\s*(\d{4}-\d{2}-\d{2}[ T]\d{2}:\d{2}(?::\d{2})?)\s*$", rest) if canon_type == "DateTime" else None
    if m:
        desc, example = rest[:m.start()], m.group(1)
    elif ":" in rest:
        desc, example = rest.rsplit(":", 1)
    else:
        return None, "--param %s 缺少示例（名:类型:说明:示例）" % name
    if not re.match(r"^[A-Za-z_][A-Za-z0-9_]*$", name):
        return None, "--param 参数名 %r 不合法（字母、数字、下划线，不以数字开头）" % name
    return ProposedParam(name, canon_type, desc.strip(), example.strip()), None


JSON_KEYS = ("sql", "purpose", "gap", "decides", "impact", "params", "exec_db")


def param_from_value(item: Any) -> Tuple[Optional[ProposedParam], Optional[str]]:
    """JSON 里的一个参数:「名:类型:说明:示例」字符串,或 {name, type, description, example} 对象。"""
    if isinstance(item, str):
        return parse_param(item)
    if not isinstance(item, dict):
        return None, "params 的每一项应是「名:类型:说明:示例」或 {name, type, description, example}"
    unknown = sorted(set(item) - {"name", "type", "description", "example"})
    if unknown:
        return None, "params 里的对象有不认识的键：%s" % "、".join(unknown)
    name, kind = str(item.get("name") or "").strip(), str(item.get("type") or "").strip()
    canon_type = TYPES.get(kind.lower())
    if not re.match(r"^[A-Za-z_][A-Za-z0-9_]*$", name):
        return None, "参数名 %r 不合法（字母、数字、下划线，不以数字开头）" % name
    if canon_type is None:
        return None, "参数 %s 的类型 %r 不认识（可选 Integer / String / Boolean / DateTime / Timestamp）" % (name, kind)
    example = item.get("example")
    if example is None or str(example).strip() == "":
        return None, "参数 %s 缺少示例" % name
    return ProposedParam(name, canon_type, str(item.get("description") or "").strip(), str(example).strip()), None


def parse_json_input(text: str) -> Tuple[Dict[str, Any], List[str]]:
    """--json-stdin 的输入 → (字段, 问题)。只认 JSON_KEYS;params 逐项解析成 ProposedParam。"""
    try:
        data = json.loads(text)
    except ValueError as exc:
        return {}, ["输入块不是合法的 JSON（%s）：字符串里的双引号写成 \\\"，换行写成 \\n" % exc]
    if not isinstance(data, dict):
        return {}, ["输入块应是一个 JSON 对象（{...}）"]
    problems = ["不认识的键：%s（可用：%s）" % (k, "、".join(JSON_KEYS)) for k in sorted(set(data) - set(JSON_KEYS))]
    texts = {k: data.get(k) for k in JSON_KEYS if k != "params"}
    problems += ["%s 应是字符串" % k for k, v in texts.items() if v is not None and not isinstance(v, str)]
    raw_params = data.get("params") or []
    if not isinstance(raw_params, list):
        problems.append("params 应是列表")
        raw_params = []
    params: List[ProposedParam] = []
    for item in raw_params:
        p, problem = param_from_value(item)
        if problem:
            problems.append(problem)
        else:
            params.append(p)
    out = {k: (v if isinstance(v, str) else "") for k, v in texts.items()}
    if out["exec_db"] and out["exec_db"] not in ("postgres", "business"):
        problems.append("exec_db 只能是 postgres 或 business")
    return {**out, "params": tuple(params)}, problems


def empty_talk(text: str, min_len: int) -> Optional[str]:
    t = (text or "").strip()
    if not t:
        return "没写"
    if t.lower() in _STOCK:
        return "写的是「%s」，等于没写" % t
    if len(t) < min_len:
        return "太短（至少 %d 个字），要写具体" % min_len
    rest = _PUNCT.sub("", t)
    for word in _VAGUE:
        rest = rest.replace(word, "")
    if len(rest) < 4:
        return "是空话（「%s」没有具体内容：写明哪项数据、哪个列、什么取值）" % t[:30]
    return None


def _variable_problems(sql: str, params: Sequence[ProposedParam]) -> List[str]:
    toks = st.tokenize(sql).items
    out: List[str] = []
    if any(t.kind == st.PARAM for t in toks) or any(t.kind == st.OP and t.text == "?" for t in toks):
        out.append("变量部分必须写成 {{参数名}}（不用 $1、?）")
    if any(a.kind == st.OP and a.text == ":" and b.kind == st.WORD and b.start == a.end
           for a, b in zip(toks, toks[1:])):
        out.append("变量部分必须写成 {{参数名}}（不用 :name）")
    used = list(sqlparse.placeholders(sql))
    declared = [p.name for p in params]
    if routing.PARAM in used or routing.PARAM in declared:
        out.append("%s 由技能按会话自动带，不要写进 SQL 或 --param" % routing.PARAM)
    out += ["SQL 里的 {{%s}} 没有用 --param 说明" % n for n in used if n not in declared and n != routing.PARAM]
    out += ["--param %s 在 SQL 里没有用到" % n for n in declared if n not in used and n != routing.PARAM]
    quoted = {p for t in toks if t.kind == st.STRING for p in t.placeholders}
    out += ["String 参数要写成 '{{%s}}'（带单引号）" % p.name for p in params
            if p.type == "String" and p.name in used and p.name not in quoted]
    for p in params:
        _value, problem = convert(ParamSpec(p.name, p.type, True, p.description), p.example)
        if problem:
            out.append("--param %s 的示例 %r 不合法：%s" % (p.name, p.example, problem))
        if not p.description:
            out.append("--param %s 缺少说明" % p.name)
    return out


def _bounded(parsed: sqlparse.Parsed) -> Optional[str]:
    limit = parsed.clause("limit").strip()
    if parsed.limited:
        if limit.isdigit() and int(limit) > LIMIT_MAX:
            return "LIMIT %s 超过上限 %d" % (limit, LIMIT_MAX)
        return None
    if parsed.whole_aggregate:
        return None
    if parsed.sources and all(canon(s) in SMALL_VIEWS for s in parsed.sources):
        return None
    return "输出要有界：加 LIMIT {{limit}}（上限 %d）、改成整体聚合，或只读小视图" % LIMIT_MAX


def infer_exec_db(parsed: sqlparse.Parsed) -> str:
    srcs = [canon(s) for s in parsed.sources]
    if any(_POSTGRES_ONLY.search(s) for s in srcs):
        return "postgres"
    return "business" if any(_BUSINESS_HINT.match(s) for s in srcs) else "postgres"


def structure_problems(sql: str, parsed: sqlparse.Parsed, params: Sequence[ProposedParam],
                       exec_db: str) -> List[str]:
    out: List[str] = []
    if len(sql) > MAX_SQL:
        out.append("SQL 长度 %d 超过 %d 字符" % (len(sql), MAX_SQL))
    if parsed.kind not in ("select", "with"):
        out.append("申请的 SQL 只能是 SELECT / WITH 查询（不能是 %s）" % (parsed.kind.upper() or "空语句"))
    elif not parsed.ok:
        out.append("SQL 结构认不出（%s）" % (parsed.note or "解析失败"))
    if parsed.star:
        out.append("要写明输出列，不用 SELECT *")
    out += _variable_problems(sql, params)
    unbounded = _bounded(parsed) if parsed.ok else None
    if unbounded:
        out.append(unbounded)
    if exec_db == "business" and any(_POSTGRES_ONLY.search(canon(s)) for s in parsed.sources):
        out.append("读 SQL 执行历史 / WDR 快照 / ASP 采样的数据只在 postgres 库里有，执行库要写 postgres")
    return out


def explanation_problems(purpose: str, gap: str, decides: str, impact: str, parsed: sqlparse.Parsed) -> List[str]:
    out: List[str] = []
    for label, text, n in (("--purpose（这条 SQL 能拿到什么）", purpose, 6), ("--gap（现在缺什么）", gap, 10),
                           ("--decides（拿到后怎么判断）", decides, 10), ("--impact（对结论的影响）", impact, 8)):
        problem = empty_talk(text, n)
        if problem:
            out.append("%s %s" % (label, problem))
    cols = [c for c in parsed.columns if c and c != sqlparse.UNNAMED]
    low = (decides or "").lower()
    if decides and cols and not any(re.search(r"(?<![a-z0-9_])%s(?![a-z0-9_])" % re.escape(c.lower()), low)
                                    for c in cols):
        out.append("--decides 要引用这条 SQL 的输出列名（如 %s）说明怎么判断" % "、".join(cols[:3]))
    return out


def readonly_problems(sql: str, allow_doubtful: bool) -> List[str]:
    verdict = readonly.judge(sql)
    if verdict.explain:
        return ["申请的 SQL 不能是执行计划（EXPLAIN）"]
    if verdict.level == readonly.WRITE or (verdict.level == readonly.DOUBTFUL and not allow_doubtful):
        return ["只读检查不过（%s）" % verdict.text]
    return []
