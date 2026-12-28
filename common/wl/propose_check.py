"""三级申请的检查:只读、结构、四项说明。全部检查都跑完再一起退回(problems 逐条),不在第一条就停。

结构:单条语句、不超过 4000 字符;变量一律写成 {{参数名}} 且与 --param 一一对应(String、DateTime 参数要带单引号:
取值原样替换进 SQL,不带引号的时刻会让预检报语法错);输出有界(LIMIT 不超过 1000 / 整体聚合 / 已知的小视图);
读 SQL 执行历史、WDR 快照、ASP 采样的必须在 postgres 执行。不转换成本库内核没有的类型(v1.7.3 rc10,MISSING_TYPES)。
说明:用途、现在缺什么、拿到后怎么判断、对结论的影响都要写,不能是空话;「怎么判断」要逐列写到这条 SQL 的每个输出列
(v1.7.3 rc6:别名或它取自的原列名都算;人工审核登记时要知道每一列怎么看,缺哪几列就列出来退回)。
输出里有同一族的几项累计计数(如几类冲突、几类读写各多少)时,「怎么判断」要写成这几项之间的对比(v1.7.2 rc7):
只判各项有没有、大不大于 0,分不开几个竞争的假设;这时「现在缺什么」也要写清要分清的是哪几种情况(点名至少两项分项)。
带 --ledger 时(propose.ledger_problems):台账里「未取数」的变更类型,四项说明里不能写成「无 / 没有…变更」。
不用 current_database() 这类随执行库变的写法(执行库多为 postgres,不一定是要看的库);四项说明不写台账编号(E7 这类):
说明会原样进回答里的申请区块,区块整块照抄,出口不清理(v1.7.2 rc7)。
列(v1.7.2 rc7):以真实库上的执行计划预检为准,本地列字典(openGauss,版本和现场 GaussDB 可能不同)不单独作退回依据。
预检报「列不存在」时退回,结合字典提示可能写错(column_problems;中间件报的参数、请求字段不存在不算);
预检做不了或因别的原因没过时不按列退回,
由 propose.column_note 在预检说明里写明字典里没找到哪几列、请登记前核对。--columns-checked(JSON 里
"columns_checked": true)只改这句说明的写法(「列名由提交方声明」),不放过预检报的「列不存在」。
例外(v1.7.2 rc8,propose_hold):预检没过、中间件又没回原因(只有「agent诊断脚本执行失败」)时,SQL 读的系统视图样来源
在字典里查不到,就按「本实例多半没有这个视图」退回一次(不占申请次数;--columns-checked 或原样重交放行)。
按对象种类报错的函数(序列权限、索引定义这类)作用在种类不一的目录行上、种类限定没写进 CASE WHEN 的,也退回一次。
"""
from __future__ import annotations

import dataclasses
import json
import re
from typing import Any, Dict, List, Mapping, Optional, Sequence, Tuple

from .. import cumulative
from ..grmp import routing
from . import matchcols, readonly, sqlparse, symptoms, syscols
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


JSON_KEYS = ("sql", "purpose", "gap", "decides", "impact", "params", "exec_db", "columns_checked", "remedy")
_FLAG_KEYS = ("params", "columns_checked")       # 不是文字的键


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
    texts = {k: data.get(k) for k in JSON_KEYS if k not in _FLAG_KEYS}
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
    checked = data.get("columns_checked", False)
    if not isinstance(checked, bool):
        problems.append("columns_checked 应是 true 或 false")
    out = {k: (v if isinstance(v, str) else "") for k, v in texts.items()}
    if out["exec_db"] and out["exec_db"] not in ("postgres", "business"):
        problems.append("exec_db 只能是 postgres 或 business")
    return {**out, "params": tuple(params), "columns_checked": checked is True}, problems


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
    out += ["%s 参数要写成 '{{%s}}'（带单引号）" % (p.type, p.name) for p in params
            if p.type in _QUOTED_TYPES and p.name in used and p.name not in quoted]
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
    if parsed.whole_aggregate or parsed.single_row or parsed.one_row:
        return None
    if parsed.sources and all(canon(s) in SMALL_VIEWS for s in parsed.sources):
        return None
    return "输出要有界：加 LIMIT {{limit}}（上限 %d）、改成整体聚合，或只读小视图" % LIMIT_MAX


# 单行查询通过 regclass 或对象号取表、索引容量时可以没有 FROM，函数仍只看当前数据库。
_RELATION_SIZE = {"pg_relation_size", "pg_table_size", "pg_indexes_size", "pg_total_relation_size"}


def infer_exec_db(parsed: sqlparse.Parsed) -> str:
    srcs = [canon(s) for s in parsed.sources]
    if any(_POSTGRES_ONLY.search(s) for s in srcs):
        return "postgres"
    if not srcs and any(f.removeprefix("pg_catalog.") in _RELATION_SIZE for f in parsed.functions):
        return "business"
    return "business" if any(_BUSINESS_HINT.match(s) for s in srcs) else "postgres"


# 本库内核没有的类型(v1.7.3 rc10):openGauss 系内核早于 PG 9.5,没有下面这几个对象标识类型,转成它们执行时报类型不存在;
# 预检没过时中间件又不回数据库原文,只看预检说明找不到原因。按名称过滤改成关联目录表的写法,各版本都能跑
MISSING_TYPES = {"regnamespace": ("pg_namespace", "nspname"), "regrole": ("pg_roles", "rolname")}   # 类型 → (改关联的目录表, 按哪列过滤)
MISSING_TYPE = "SQL 把值转成了 %s 类型：本库内核没有这个类型（执行时报类型不存在）；改成关联 %s、按 %s 过滤的写法"
_TYPE_TOKENS = (st.WORD, st.QIDENT)


def _type_at(toks: Sequence[st.Token], i: int) -> Optional[str]:
    """toks[i] 起的类型名(小写,去掉引号与模式前缀「模式.」);不是名称时 None。"""
    if i >= len(toks) or toks[i].kind not in _TYPE_TOKENS:
        return None
    if i + 2 < len(toks) and toks[i + 1].text == "." and toks[i + 2].kind in _TYPE_TOKENS:
        i += 2
    return toks[i].text.strip('"').lower()


def _cast_as(toks: Sequence[st.Token], i: int) -> Optional[str]:
    """toks[i] 是 CAST、后面紧跟括号时,同一层括号里 AS 后面的类型名;否则 None。"""
    if not (toks[i].is_word("cast") and i + 1 < len(toks) and toks[i + 1].text == "("):
        return None
    depth = 0
    for j in range(i + 1, len(toks)):
        if toks[j].kind == st.PUNCT and toks[j].text in "()":
            depth += 1 if toks[j].text == "(" else -1
            if depth == 0:
                return None
        elif depth == 1 and toks[j].is_word("as"):
            return _type_at(toks, j + 1)
    return None


def cast_types(sql: str) -> List[str]:
    """SQL 里转换成的类型名(小写、去重保序):`值::类型`、`CAST(值 AS 类型)`。按词法认:字符串、注释里出现的不算。"""
    toks = st.tokenize(sql).items
    found = [_type_at(toks, i + 1) if tok.kind == st.OP and tok.text == "::" else _cast_as(toks, i)
             for i, tok in enumerate(toks)]
    return list(dict.fromkeys(t for t in found if t))


def _typed_literals(sql: str, names: Sequence[str]) -> List[str]:
    """`类型 '值'` 这种类型名直接接字符串字面量的写法里,类型名属于 names 的那几个(小写)。"""
    toks = st.tokenize(sql).items
    return [a.text.lower() for a, b in zip(toks, toks[1:]) if a.is_word(*names) and b.kind == st.STRING]


def missing_type_problems(sql: str) -> List[str]:
    """转成了本库内核没有的类型(MISSING_TYPES)时,每个类型一条退回说明。"""
    found = [t for t in cast_types(sql) if t in MISSING_TYPES] + _typed_literals(sql, tuple(MISSING_TYPES))
    return [MISSING_TYPE % (t, *MISSING_TYPES[t]) for t in dict.fromkeys(found)]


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
    if _EXEC_DB_BOUND.search(sql):
        out.append("不要用 current_database() / current_catalog：申请的 SQL 在执行库里跑，执行库不一定是要看的库；"
                   "按库过滤就加 String 参数，写成 datname = '{{db_name}}'")
    out += missing_type_problems(sql)
    out += _variable_problems(sql, params)
    unbounded = _bounded(parsed) if parsed.ok else None
    if unbounded:
        out.append(unbounded)
    if exec_db == "business" and any(_POSTGRES_ONLY.search(canon(s)) for s in parsed.sources):
        out.append("读 SQL 执行历史 / WDR 快照 / ASP 采样的数据只在 postgres 库里有，执行库要写 postgres")
    return out


_QUOTED_TYPES = ("String", "DateTime")      # 取值原样替换进 SQL、本身不是数字的类型
_COMPARE = r"(?:远大于|远多于|远少于|大于|多于|高于|超过|少于|小于|低于|>|<|为主)"
_EXEC_DB_BOUND = re.compile(r"(?<![A-Za-z0-9_.])(?:current_database\s*\(\s*\)|current_catalog)(?![A-Za-z0-9_])", re.I)
_LEDGER_ID = re.compile(r"(?<![0-9A-Za-z_./#-])E\d{1,4}(?![0-9A-Za-z_])")


def _col(name: str) -> str:
    return r"(?<![A-Za-z0-9_])%s(?![A-Za-z0-9_])" % re.escape(name.lower())


_RATIO = re.compile(r"/|÷|占比|比例|比值|之比|相比|对比")
# 几项里挑最大的、谁多算谁:「a、b、c 哪一项最大」「a 和 b 哪个多就是哪类」
_RANKING = re.compile(r"最(?:大|多|高|小|少|低)|哪(?:一|个)?(?:项|个|列|类|种)?最?(?:多|大|高|少|小|低)|谁最?(?:多|大|高)"
                      r"|居多|占多数|为主|排(?:第一|最前|前)|排序|比较")
# 一项和同族其余各项比:「a 远大于其余各项」「a 明显多于其他几项」
_AGAINST_REST = re.compile(r"(?:大于|多于|高于|超过|少于|小于|低于)\s*(?:其余|其他|其它|另外|别的)")


def _compared(text: str, cols: Sequence[str]) -> bool:
    """同一分句里有几列之间的比较:「a 远大于 b」「a 为主（多于 b）」「a 与 b 对比」「a/(a+b) 超过 90%」
    「a、b、c 哪一项最大」「a 和 b 哪个多」「a 远大于其余各项」。「a 或 b 大于 0」「a 增加」不算。"""
    for clause in re.split(r"[，,；;。]", text.lower()):
        named = [c for c in cols if re.search(_col(c), clause)]
        if len(named) >= 2 and (_RATIO.search(clause) or _RANKING.search(clause)):
            return True
        if named and _AGAINST_REST.search(clause):
            return True
        for a in named:
            for b in named:
                if a != b and re.search(_col(a) + r"[^或、和及]{0,20}?" + _COMPARE + r"[^或、和及]{0,10}?" + _col(b), clause):
                    return True
    return False


def breakdown_problems(decides: str, columns: Sequence[str]) -> List[str]:
    """输出里有按原因拆开的同一族几项计数(cumulative.CAUSE_SPLITS)时,「怎么判断」要写成这几项之间的对比。
    别的族不查:回滚率、命中率这类比值,「a 很大而 b 接近 0」,单列阈值(temp_bytes 超过 10GB)都是正常判读,
    误退一次就占一步。"""
    out: List[str] = []
    for fam, cols in cumulative.families(columns).items():
        if fam in cumulative.CAUSE_SPLITS and decides and not _compared(decides, cols):
            out.append("--decides 要写成分项对比：用 %s 这几列之间谁比谁多来区分是哪一种情况（如「%s 远大于 %s → 甲；"
                       "反之 → 乙」），只判各列有没有、大不大于 0 分不开几个假设" % ("、".join(cols[:5]), cols[0], cols[1]))
    return out


# 「现在缺什么」写出要分清的几种情况:「是 A 还是 B」「区分 / 分清 / 分不清 / 分开 / 分辨」「哪一类」「A 而非 B」
# 「A 与 B 的对比 / 谁多」
_DISTINGUISH = re.compile(r"还是|区分|分清|分不清|分开|分辨|哪一?(?:类|种|项|个)|而非|而不是|对比|比较|谁多|谁少")
SPLIT_PARTS_MIN = 2


def _named_parts(text: str, prefix: str, cols: Sequence[str]) -> List[str]:
    """文字里点到的分项:写了列名,或写了分项名(列名去掉族前缀)、或按术语表能认成它的词(中文写法也算)。"""
    low = (text or "").lower()
    roots = set(symptoms.roots_of(text or ""))
    out = []
    for col in cols:
        part = col.lower()[len(prefix):]
        if re.search(_col(col), low) or part in roots or (part and re.search(_col(part), low)):
            out.append(col)
    return out


def gap_split_problems(gap: str, columns: Sequence[str]) -> List[str]:
    """输出里有按原因拆开的同一族几项计数(cumulative.CAUSE_SPLITS)时,「现在缺什么」要写清要分清的是哪几种情况
    (点名至少两项分项,并写出「是…还是…」「区分」这类意思):只写「缺这类计数」时,看申请的人不知道它能区分什么。"""
    out: List[str] = []
    for fam, cols in cumulative.families(columns).items():
        if fam not in cumulative.CAUSE_SPLITS or not gap:
            continue
        if _DISTINGUISH.search(gap) and len(_named_parts(gap, fam, cols)) >= SPLIT_PARTS_MIN:
            continue
        a, b = (c[len(fam):] for c in cols[:2])
        out.append("--gap（现在缺什么）要写清要分清哪几种情况：这条 SQL 取的是按原因拆开的分项（%s），写明现在分不清"
                   "是哪几项中的哪一种（如「分不清是 %s 还是 %s」）、为什么分不清就下不了结论；"
                   "只写「缺这类计数」看不出它能区分什么" % ("、".join(cols[:5]), a, b))
    return out


_ABSENT = r"(?:无|没有|没|未见|未发现|未有|不存在)"
_CHANGED = r"(?:变更|变化|改动|修改|调整|更新)"
_NIL = r"(?:为\s*0|=\s*0|0\s*[项次个张表]|无|没有)"
_CLAUSE = re.compile(r"[，,。；;\n]")


def _claims_absent(text: str, kind: str) -> bool:
    """这句话说某类变更「没有」:「无 / 没有 / 未见 … <这类> … 变更」「<这类> 没有 / 无 … 变更」
    「<这类> 变更 … 为 0 / 无」。"""
    patterns = (r"%s[^，,。；;]{0,12}?(?:%s)[^，,。；;]{0,8}?%s" % (_ABSENT, kind, _CHANGED),
                r"(?:%s)[^，,。；;]{0,6}?%s[^，,。；;]{0,4}?%s" % (kind, _ABSENT, _CHANGED),
                r"(?:%s)[^，,。；;]{0,8}?%s[^，,。；;]{0,4}?%s" % (kind, _CHANGED, _NIL))
    return any(re.search(p, clause, re.I) for clause in _CLAUSE.split(text or "") for p in patterns)


def unfetched_change_problems(fields: Sequence[Tuple[str, str]], missing: Sequence[str],
                              kinds: Mapping[str, str]) -> List[str]:
    """台账里没取到的变更类型(missing,如「GUC 参数变化」)在四项说明里写成了「没有变更」时退回:没取到不等于没有。
    fields:(说明项, 文字);kinds:变更类型 → 认这类变更的写法(口径与 common/evidence/corrections.change_coverage 同一份)。"""
    out: List[str] = []
    for label, text in fields:
        hit = [m for m in missing if m in kinds and _claims_absent(text, kinds[m])]
        if hit:
            names = "、".join(hit)
            out.append("%s 写成了没有%s，但本问题台账里%s未取数：没取到不等于没有，改写成「%s本次未核对」或不写"
                       % (label, names, names, names))
    return out


_SQ_STRING = re.compile(r"'(?:[^']|'')*'")
UNMENTIONED = ("--decides 要逐列写到这条 SQL 的每个输出列怎么判读（列名写别名或它取自的原列名都行，不放在单引号里；"
               "派生列顺带写明怎么算出来的，如「max_x：x 的最大值，大于 … 说明 …」），还缺：%s。"
               "人工审核登记时要知道每一列怎么看；用不到的列就从 SQL 里删掉")
UNNAMED_OUTPUT = "第 %d 个输出列"


def _mentioned(text: str, name: str) -> bool:
    return re.search(r"(?<![a-z0-9_])%s(?![a-z0-9_])" % re.escape(name.lower()), text) is not None


def unmentioned_outputs(decides: str, sql: str, parsed: sqlparse.Parsed) -> List[str]:
    """判读规则(decides)里没写到的输出列(v1.7.3 rc6):写到别名,或它取自的任一原列名,都算写到;单引号里的不算
    (那是取值)。原样输出的定位列(WHERE / HAVING 里筛选的键,或 …name、pid、…oid 这类标识)不要求写判读。
    没有列名的输出项(表达式没起别名)记成「第 N 个输出列(没有列名：加 AS 别名)」。"""
    outputs = sqlparse.select_outputs(sql) if sql else tuple((c, ()) for c in parsed.columns)
    keys = {f.lower() for f in parsed.filters}
    plain = {n.lower() for n, _pairs, is_plain in parsed.origins if is_plain} | \
        {c.lower() for c in parsed.columns if not parsed.origins}
    text = _SQ_STRING.sub(" ", decides or "").lower()
    out: List[str] = []
    for i, (name, refs) in enumerate(outputs, 1):
        if name == sqlparse.UNNAMED:
            out.append(UNNAMED_OUTPUT % i + "（没有列名：加 AS 别名）")
        elif not any(_mentioned(text, n) for n in (name,) + tuple(refs)) and \
                not _label_column(name, refs, keys, plain):
            out.append(name)
    return out


# 聚合算出的输出列:判读里要写出是怎么聚合的(其一即可;英文按词边界,不区分大小写)。v1.7.3 rc7
AGGREGATE_WORDS = {"max": ("max", "最大"), "min": ("min", "最小"), "count": ("count", "行数", "个数", "数量", "条数", "计数"),
                   "sum": ("sum", "合计", "总和", "总量", "累计"), "avg": ("avg", "平均")}
UNEXPLAINED = "%s（由 %s(…) 算出：写明是%s）"


def unexplained_aggregates(decides: str, sql: str) -> List[str]:
    """聚合算出的输出列里,判读没写出聚合含义(最大、最小、行数、合计、平均)的:逐个返回「列（由 f(…) 算出：写明是…）」。
    单引号里的不算。只看 AGGREGATE_WORDS 里的几种聚合;同一列用了几种时每种都要写到。"""
    text = _SQ_STRING.sub(" ", decides or "").lower()
    out: List[str] = []
    for name, calls in sqlparse.select_calls(sql).items():
        for fn in [c for c in calls if c in AGGREGATE_WORDS]:
            words = AGGREGATE_WORDS[fn]
            if not any(_mentioned(text, w) if w.isascii() else w in text for w in words):
                out.append(UNEXPLAINED % (name, fn, "「%s」" % "」或「".join(words[:2])))
    return out


# 标识行的列(库名、表名、会话号、对象 OID 这类):原样输出时是「这一行是谁」,不要求写判读
_IDENTIFIER = re.compile(r"(?:name|pid|relid|oid|sessionid|xid|tid)$")


def _label_column(name: str, refs: Sequence[str], keys: set, plain: set) -> bool:
    """原样输出的定位列:在 WHERE / HAVING 里筛选的键,或名字是标识(…name、pid、…oid 等)。聚合、函数算出的不算。"""
    if name.lower() not in plain:
        return False
    names = {name.lower(), *refs}
    return bool(names & keys) or any(_IDENTIFIER.search(n) for n in names)


def explanation_problems(purpose: str, gap: str, decides: str, impact: str, parsed: sqlparse.Parsed,
                         sql: str = "") -> List[str]:
    out: List[str] = []
    for label, text, n in (("--purpose（这条 SQL 能拿到什么）", purpose, 6), ("--gap（现在缺什么）", gap, 10),
                           ("--decides（拿到后怎么判断）", decides, 10), ("--impact（对结论的影响）", impact, 8)):
        problem = empty_talk(text, n)
        if problem:
            out.append("%s %s" % (label, problem))
        if _LEDGER_ID.search(text or ""):
            out.append("%s 不要写台账编号（%s 这类）：这段会原样进回答，直接写数据本身" % (label, _LEDGER_ID.search(text).group()))
    cols = [c for c in parsed.columns if c and c != sqlparse.UNNAMED]
    talk = bool(decides) and not empty_talk(decides, 10)
    missing = unmentioned_outputs(decides, sql, parsed) if talk else []
    missing += [m for m in (unexplained_aggregates(decides, sql) if talk else []) if m.split("（")[0] not in missing]
    if missing:
        out.append(UNMENTIONED % "、".join(missing))
    return out + breakdown_problems(decides, cols) + gap_split_problems(gap, cols)


_QUOTED_NAME = r"[\"“]([^\"”]+)[\"”]"                         # 引号里的列名:可以有中文、空格
_BARE_NAME = r"([^\W\d][\w$]*(?:\.[^\W\d][\w$]*)*)"            # 不带引号的:标识符,可带表别名
_NO_COLUMN = re.compile(
    r"\bcolumn\s+(?:%s|%s)(?:\s+of\s+relation\s+\S+)?\s+does\s+not\s+exist" % (_QUOTED_NAME, _BARE_NAME)
    + r"|(?:列名|字段|(?<![序队])列)\s*(?:%s|%s)\s*不存在" % (_QUOTED_NAME, _BARE_NAME), re.I)
# 中间件报的是接口参数、请求字段不存在(「参数字段 dbName 不存在」「请求字段 sql 不存在」),不是表的列
PARAM_WORDS = ("参数", "入参", "出参", "请求", "报文", "param", "request", "argument")
_CLAUSE_END = re.compile(r"[:：,，。;；!！?？\n]")


def _about_params(before: str) -> bool:
    """「列 / 字段」前面紧挨着的那个词(同一分句里)说的是接口参数、请求。"""
    clause = _CLAUSE_END.split(before)[-1].strip()
    word = clause.split()[-1].lower() if clause else ""
    return any(w in word for w in PARAM_WORDS)


def missing_column(detail: str) -> str:
    """执行计划预检的报错里「列不存在」的那一列;不是这类报错(含中间件的参数、请求字段不存在)返回空串。
    引号里的列名原样返回(可以有中文、空格);不带引号的转小写、去掉表别名。"""
    text = detail or ""
    for found in _NO_COLUMN.finditer(text):
        if _about_params(text[:found.start()]):
            continue
        quoted = found.group(1) or found.group(3)
        return quoted.strip() if quoted else (found.group(2) or found.group(4)).split(".")[-1].lower()
    return ""


def column_problems(detail: str, sql: str, parsed: sqlparse.Parsed) -> List[str]:
    """预检报「列不存在」时的退回说明:先照录预检原话,再按本地列字典逐列提示(属于别的视图的写明属于哪个)。
    不是「列不存在」返回空列表(不退回)。字典只作提示,来源不在字典里、带子查询或 CTE 的不提示(见 matchcols.absent_columns)。"""
    col = missing_column(detail)
    if not col:
        return []
    out = ["执行计划预检报列 %s 不存在（%s），改正后重新申请" % (col, " ".join(detail.split()))]
    where = "、".join(parsed.sources)
    have = syscols.load().columns_of_all(parsed.sources) or ()
    for name, views in matchcols.absent_columns(parsed, sql):
        near = "" if views else matchcols.near_text([name], have)     # 属于别的视图的,指出视图就够,不再猜相近的列
        if views:
            out.append("列 %s 不在 %s 的列里（本地列字典），属于视图 %s，可能写错" % (name, where, "、".join(views[:3])))
        elif near:
            out.append("列 %s 不在 %s 的列里（本地列字典），字典里别的视图也没有%s" % (name, where, near))
    return out


def readonly_problems(sql: str, allow_doubtful: bool) -> List[str]:
    verdict = readonly.judge(sql)
    if verdict.explain:
        return ["申请的 SQL 不能是执行计划（EXPLAIN）"]
    if verdict.level == readonly.WRITE or (verdict.level == readonly.DOUBTFUL and not allow_doubtful):
        return ["只读检查不过（%s）" % verdict.text]
    return []
