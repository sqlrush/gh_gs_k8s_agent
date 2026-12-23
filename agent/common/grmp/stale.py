"""白名单没对齐要一眼看到:哪条脚本没登记、哪条在中间件上还是旧版本、属于哪份增量、最省事怎么对齐(v1.5.9)。

**为什么要有。** 11-30、12-03 两次现场问题都是中间件没导白名单增量:12-03 那次 health.unused_index 还是 11-25 之前的
旧 SQL,M 兼容库上布尔列取回 [B@…,健康检查只报「布尔列转换错误」,要模型去猜「请导入最新增量」。这里把信号认出来
(脚本没登记;取回的值是 Java 对象文字 [B@…,说明这条脚本还没换成输出 1/0 的新正文),写明是哪条、本版在哪份增量里
新增 / 更新过它(common/grmp/deltas.py,与 docs/delivery 的增量文件逐份核对),以及最省事的做法:执行本版交付目录里的
scripts-align.sql —— 第一部分(按脚本名更新正文)整段执行,第二部分只补没登记的那几条。

三处共用:健康检查(Guard 包住取数器,报告开头一节)、部署自检、登录(登录表格一行)。

**管控 API(v1.7.0)不算「没对齐」。** 接口一清单里没有某条 api.* 登记,说明本环境还没开通这条平台接口(现场 GRMP
的 API 转发是新功能,进度不由我们定),不是漏导增量:不进「白名单没对齐」那一节、不按实例记、不给对齐 SQL,
只记成「未开通」(Guard.not_enabled),由巡检写进「查不了的部分」(巡检镜像设计 §3.7 第 10 条、§4.3)。
发现过的旧脚本按实例记在本机状态目录(remember / recall):登录、自检读得到上次健康检查发现的,不用等再跑一遍才知道;
之后某次取数正常了就从记录里删掉。输出里不出现中间件地址、端口与接口路径。
"""
from __future__ import annotations

import json
import re
import time
from typing import Iterable, List, NamedTuple, Optional, Sequence, Tuple

from . import deltas
from .errors import ApiNotEnabled, QueryError
from .values import is_java_object_text

MISSING, STALE = "missing", "stale"
_DIR = "whitelist"
_STAMP = "%Y-%m-%d %H:%M"
_SAFE = re.compile(r"[^A-Za-z0-9_.-]+")
SECTION_TITLE = "## 白名单没对齐"
API_PREFIX = "api."


def is_api(script: str) -> bool:
    """登记名是不是管控 API(api.<gaussdb|tpops>.…)。SQL 脚本名不会以 api. 开头(registry.API_SUBDIR 分开放)。"""
    return str(script or "").startswith(API_PREFIX)


def sql_only(findings: Iterable["Finding"]) -> List["Finding"]:
    """去掉管控 API 的条目:它们没登记是「未开通」,不是没对齐(见模块说明)。"""
    return [f for f in findings if not is_api(f.script)]


class Finding(NamedTuple):
    script: str
    kind: str              # MISSING / STALE
    detail: str = ""       # STALE:哪一列取回了什么
    seen_at: str = ""      # 发现的时刻(本机时间)

    def to_dict(self) -> dict:
        return dict(self._asdict(), delta=delta_of(self), text=describe(self))


# ---------------------------------------------------------------- 认信号

def java_columns(rows) -> List[str]:
    """取回的行里哪些列是 [B@… 这类 Java 对象文字(值已丢失)。"""
    bad: List[str] = []
    for row in rows or []:
        if isinstance(row, dict):
            bad.extend(k for k, v in row.items() if k not in bad and is_java_object_text(v))
    return bad


def stale_finding(script: str, rows, cols: Sequence[str]) -> Finding:
    sample = next((str(r.get(c)) for r in rows or [] if isinstance(r, dict) for c in cols
                   if is_java_object_text(r.get(c))), "[B@…")
    detail = "列 %s 取回来是 %s(Java 对象文字,原值已丢失)" % ("、".join(cols), sample)
    return Finding(script, STALE, detail, time.strftime(_STAMP))


def missing_finding(script: str) -> Finding:
    return Finding(script, MISSING, "", time.strftime(_STAMP))


# ---------------------------------------------------------------- 缺本版新加的列

_ALIAS = re.compile(r'\bAS\s+("?)(\w+)\1$', re.I)
_BARE = re.compile(r'^(?:\w+\.)?("?)(\w+)\1$')
_SELECT = re.compile(r"\bselect\b", re.I)


def _select_items(sql: str) -> Optional[List[str]]:
    """最外层第一个 SELECT 与 FROM 之间的输出项(跳过括号与引号内)。WITH / EXPLAIN 开头的不认(返回 None)。"""
    s = "\n".join(line.split("--", 1)[0] for line in sql.splitlines()).strip().rstrip(";")
    if re.match(r"\s*(with|explain)\b", s, re.I):
        return None
    m = _SELECT.search(s)
    if not m:
        return None
    i, depth, start, items, quote = m.end(), 0, m.end(), [], None
    while i < len(s):
        ch = s[i]
        if quote:
            quote = None if ch == quote else quote
        elif ch in "'\"":
            quote = ch
        elif ch == "(":
            depth += 1
        elif ch == ")":
            depth -= 1
        elif depth == 0 and ch == ",":
            items.append(s[start:i].strip())
            start = i + 1
        elif depth == 0 and not re.match(r"\w", s[i - 1]):
            word = re.match(r"(from|union|intersect|except)\b", s[i:], re.I)
            if word:                              # 第一个 SELECT 没有 FROM 时在 UNION 处收住
                items.append(s[start:i].strip())
                return items
        i += 1
    items.append(s[start:].strip())
    return items


def _column_of(item: str) -> Optional[str]:
    """一个输出项的列名:有别名取别名,裸列取列名;表达式没写别名、带模板占位、select * 一律认不出(None)。"""
    item = re.sub(r"^distinct\s+", "", item.strip(), flags=re.I)
    if "{{" in item or item.endswith("*"):
        return None
    m = _ALIAS.search(item) or _BARE.match(item)
    if not m:
        return None
    quoted, name = m.group(1), m.group(2)
    return name if quoted else name.lower()


_EXPECTED: dict = {}


def expected_columns(script: str) -> Optional[Tuple[str, ...]]:
    """本版定义里这条脚本输出哪些列;有一项认不出就整条不认(返回 None)—— 宁可不查,不能误报「缺列」。"""
    if script not in _EXPECTED:
        try:
            from .registry import Registry
            items = _select_items(Registry().find(script).script_content)
        except Exception:                       # noqa: BLE001 —— 本地定义读不到:不查
            items = None
        cols = [_column_of(x) for x in items] if items else None
        _EXPECTED[script] = tuple(cols) if cols and all(cols) else None
    return _EXPECTED[script]


def missing_columns(script: str, rows) -> List[str]:
    """取回了行、却少了本版定义里的列 —— 中间件上这条还是旧正文。没取回行、定义认不出时不判(空列表)。"""
    first = next((r for r in rows or [] if isinstance(r, dict)), None)
    want = expected_columns(script) if first is not None else None
    if not want:
        return []
    have = {str(k).lower() for k in first}
    return [c for c in want if c.lower() not in have]


# ---------------------------------------------------------------- 登录时认正文新旧(只读一行)

# 11-25 那份增量把业务库脚本的布尔列改成输出 1/0(M 兼容库上布尔列经中间件取回 [B@…)。procinfo.locate_schema 是其中
# 最轻的一条:按名字查 pg_namespace 一行,查 pg_catalog 一定有。新正文 usage 是 1/0;旧正文是布尔 ——
# A 兼容库取回 t / f,M 兼容库取回 [B@…。业务库类脚本,只在切到业务库时跑得了。
BODY_PROBE = ("procinfo.locate_schema", {"schema": "pg_catalog"}, "usage")
_OLD_BOOL = frozenset({"t", "f", "true", "false"})


def judge_body(rows) -> Optional[Finding]:
    """探针取回的一行 → 旧正文的发现;新正文或认不出(没取回行、列不在)返回 None,不猜。"""
    script, _values, col = BODY_PROBE
    row = next((r for r in rows or [] if isinstance(r, dict)), None)
    if row is None or col not in row:
        return None
    value = str(row.get(col) or "").strip()
    if is_java_object_text(value):
        return stale_finding(script, rows, [col])
    if value.lower() in _OLD_BOOL:
        return Finding(script, STALE, "列 %s 取回来是 %r(布尔;本版这一列输出 1/0)" % (col, value), time.strftime(_STAMP))
    return None


def siblings(f: Finding) -> int:
    """同一份增量里还更新了几条别的脚本 —— 一条认出是旧正文,同一份里的多半都没导。"""
    d = delta_of(f)
    hit = next((x for x in deltas.DELTAS if x.file == d), None)
    return max(0, len(set(hit.added + hit.changed) - {f.script})) if hit else 0


# ---------------------------------------------------------------- 属于哪份增量、怎么对齐

def delta_of(f: Finding) -> str:
    """没登记的:本版在哪份增量里新增;旧版本的:本版最近一次在哪份增量里更新。认不出返回空串。"""
    hits = [d.file for d in deltas.DELTAS
            if f.script in (d.added if f.kind == MISSING else d.added + d.changed)]
    if not hits:
        return ""
    return hits[0] if f.kind == MISSING else hits[-1]


def describe(f: Finding) -> str:
    """一条:哪条脚本、怎么了、属于哪份增量。"""
    d = delta_of(f)
    if f.kind == MISSING:
        return "%s:中间件白名单里没有登记%s" % (f.script, ("(本版在 %s 里新增)" % d) if d else "")
    return "%s:中间件上还是旧版本 —— %s%s" % (
        f.script, f.detail or "取回的值不对", ("；本版最近一次在 %s 里更新它" % d) if d else "")


def fix(findings: Iterable[Finding]) -> str:
    """最省事的做法:对齐 SQL,第一部分整段执行,第二部分只补没登记的那几条(点名)。"""
    missing = sorted({f.script for f in findings if f.kind == MISSING})
    second = ("第二部分(补登记)只执行这 %d 条:%s" % (len(missing), "、".join(missing))) if missing else "第二部分不用执行"
    return ("最省事的做法:请中间件团队执行本版交付目录里的 %s —— 第一部分(按脚本名更新正文)整段执行;%s。"
            "不用按顺序导各份增量" % (deltas.ALIGN, second))


def section(findings: Sequence[Finding], rerun: str = "健康检查", *, outcomes=None) -> str:
    """报告开头的一节;没有发现返回空串。管控 API 的条目不进这一节(未开通不是没对齐)。"""
    findings = sql_only(findings)
    if not findings:
        return ""
    if outcomes is not None:
        lines = "\n".join("- %s。%s" % (describe(f), outcomes.get(f.script, "该项未核实。")) for f in findings)
        return ("%s\n\n脚本登记问题及最终取数情况\n\n%s\n\n%s。导完再跑一次%s。\n\n"
                % (SECTION_TITLE, lines, fix(findings), rerun))
    lines = "\n".join("- " + describe(f) for f in findings)
    return ("%s\n\n这些脚本取不到可用的数,对应的部分这次查不了(见「无法查询的部分」):\n\n%s\n\n%s。导完再跑一次%s。\n\n"
            % (SECTION_TITLE, lines, fix(findings), rerun))


def one_line(findings: Sequence[Finding], prefix: str = "") -> str:
    """登录表格 / 自检用的一格:几条怎么了 + 怎么对齐。管控 API 的条目不算。"""
    findings = sql_only(findings)
    if not findings:
        return ""
    return "%s%s。%s" % (prefix, ";".join(describe(f) for f in findings), fix(findings))


def short_reason(f: Finding) -> str:
    """取数时抛出去的那句(进各部分的「无法查询」原因):短,指向报告开头那一节(健康检查与子技能都放在开头)。"""
    what = "没有登记" if f.kind == MISSING else "还是旧版本(取回的值不能用)"
    return "脚本 %s 在中间件白名单里%s,见报告开头「白名单没对齐」" % (f.script, what)


# ---------------------------------------------------------------- 取数器包一层

class StaleScriptError(QueryError):
    """脚本没登记 / 还是旧版本。是 QueryError:各技能的降级逻辑照常接住,这一部分查不了。"""

    def __init__(self, finding: Finding):
        super().__init__(short_reason(finding))
        self.finding = finding


class Guard:
    """包住取数器:跑之前看脚本登记了没有,跑完看取回的值像不像旧版本;认出来就记下并抛 StaleScriptError。
    其余属性(client、兼容模式标记等)原样透传。直连取数器没有 client(本地定义就是本版),只看取回的值。"""

    def __init__(self, inner):
        self._inner = inner
        self.found: List[Finding] = []
        self.ok: set = set()
        self.not_enabled: List[str] = []      # 本次想调、本环境未开通的管控 API(按首次出现的顺序)

    def __getattr__(self, name):
        return getattr(self._inner, name)

    def _registered(self, script: str) -> bool:
        client = getattr(self._inner, "client", None)
        check = getattr(client, "registered", None)
        if check is None:
            return True
        try:
            return bool(check(script))
        except Exception:                       # noqa: BLE001 —— 清单取不到:让真正的取数去报真正的错
            return True

    def _note(self, f: Finding) -> Finding:
        if all(x.script != f.script for x in self.found):
            self.found.append(f)
        return f

    def _not_enabled(self, api: str) -> None:
        if api not in self.not_enabled:
            self.not_enabled.append(api)

    def api_enabled(self, api: str) -> bool:
        """这条管控 API 开通了没有;没开通记进 not_enabled。取数器不认 API(直连、测试替身)一律算没开通。"""
        check = getattr(self._inner, "api_enabled", None)
        try:
            enabled = bool(check(api)) if check is not None else False
        except QueryError:                      # 清单取不到:让真正的调用去报真正的错
            return True
        if not enabled:
            self._not_enabled(api)
        return enabled

    def run_api(self, api: str, values=None):
        """调管控 API。没开通:记进 not_enabled、抛 ApiNotEnabled(是 QueryError,降级逻辑照常接住);
        **不进 found** —— 不出现在「白名单没对齐」里,也不按实例记。"""
        call = getattr(self._inner, "run_api", None)
        if call is None:
            self._not_enabled(api)
            raise ApiNotEnabled(api, "管控接口 %s 本环境未开通(当前取数路径不经 GRMP)" % api)
        try:
            data = call(api, values)
        except ApiNotEnabled:
            self._not_enabled(api)
            raise
        self.ok.add(api)
        return data

    def run(self, script: str, values=None):
        if not self._registered(script):
            raise StaleScriptError(self._note(missing_finding(script)))
        try:
            rows = self._inner.run(script, values)
        except StaleScriptError as exc:
            self._note(exc.finding)
            raise
        cols = java_columns(rows)
        if cols:
            raise StaleScriptError(self._note(stale_finding(script, rows, cols)))
        gone = missing_columns(script, rows)
        if gone:
            # 少了本版新加的列:旧正文。**记下但照常返回** —— 各技能对老白名单缺列本来就有兜底(如 health.long_xact
            # 没有 waiting 列时当作没在等锁),抛出去会把能用的一维变成查不了;只在开头那一节点名、给对齐做法
            self._note(Finding(script, STALE, "缺本版新加的列 %s" % "、".join(gone), time.strftime(_STAMP)))
            return rows
        self.ok.add(script)
        return rows


# ---------------------------------------------------------------- 子技能接入(vacuum / waitevent / lockwait,v1.5.9)

class PartialGuard(Guard):
    """只有调用方明确可省略的章节允许缺登记。查询失败仍保留原错误。"""

    def __init__(self, inner, optional: Iterable[str]):
        super().__init__(inner)
        self.optional = frozenset(optional)
        self.omitted: set = set()

    def run(self, script: str, values=None):
        try:
            return super().run(script, values)
        except StaleScriptError as exc:
            if script not in self.optional or exc.finding.script != script:
                raise
            self._note(exc.finding)
            self.omitted.add(script)
            return []

    def annotate(self, text: str, fmt: str) -> str:
        if not self.found:
            return text
        if fmt == "json":
            return json_with(text, self.found)
        return prepend(text, self.found) + "\n## 无法查询的部分\n\n" + _next_steps(self.found) + "\n"


def _next_steps(findings: Sequence[Finding]) -> str:
    from ..wl import settings
    cfg = settings.load()
    scripts = "、".join(f.script for f in findings)
    note = "%s 未取得可用数据，对应项目无法判断。不能把空白解释为不存在。" % scripts
    if cfg.allowed("search"):
        note += "已有本轮取证时，可用 gaussdb-whitelist search 检索同库同口径的只读条目。"
        if cfg.inspect:
            note += "执行须通过 inspect.py record 入账。"
    if cfg.allowed("propose"):
        note += "确认未登记且需要新增时，可用 gaussdb-whitelist propose 提交申请。"
    return note


def unavailable(exc: StaleScriptError, fmt: str) -> str:
    """主证据取不到时仍给出结构化原因和本角色可用的补查途径。"""
    found = [exc.finding]
    note = _next_steps(found)
    if fmt == "json":
        return json_with(json.dumps({"available": False, "reason": note}), found)
    return prepend("# 证据不足\n\n## 无法查询的部分\n\n" + note + "\n", found)


def prepend(markdown: str, found: Sequence[Finding], rerun: str = "这项分析", *, outcomes=None) -> str:
    """把「白名单没对齐」一节放在报告标题下面(各技能 markdown 第一段是 # 标题)。没有发现原样返回。"""
    block = section(found, rerun, outcomes=outcomes)
    if not block:
        return markdown
    head, sep, rest = markdown.partition("\n\n")
    if head.startswith("# ") and sep:
        return head + "\n\n" + block + rest
    return block + markdown


def error_line(guard, exc) -> str:
    """子技能取数失败时 stderr 的那一句。失败本身就是白名单没对齐(StaleScriptError)时整句说清(哪条、哪份增量、
    怎么对齐)—— health 汇总只取 stderr 第一行当这个子技能的失败原因,这一句要自己说得清。别的失败照原样,
    不拿顺手记下的「缺列」去盖住真正的原因。"""
    if not isinstance(exc, StaleScriptError):
        return "error: %s" % exc
    found = list(getattr(guard, "found", []) or []) or [exc.finding]
    return "error: 白名单没对齐:" + one_line(found)


def json_with(text: str, found: Sequence[Finding]) -> str:
    """在子技能的 findings JSON 信封里加 whitelist(有才加,只增);health 汇总读它,并进自己的「白名单没对齐」。"""
    if not found:
        return text
    payload = json.loads(text)
    payload["whitelist"] = {"items": [f.to_dict() for f in found], "fix": fix(found)}
    return json.dumps(payload, ensure_ascii=False, indent=2)


def from_json(text: str) -> List[Finding]:
    """子技能 JSON 里的 whitelist → 发现。没有、形状不对一律空列表(这是附加信息,不影响 findings 的解析)。"""
    try:
        items = json.loads(text).get("whitelist", {}).get("items", [])
        return [Finding(**{k: str(x.get(k, "")) for k in Finding._fields}) for x in items if isinstance(x, dict)]
    except (ValueError, AttributeError, TypeError):
        return []


def target_of(conn_name: str) -> str:
    """按实例记白名单问题的键:api 是实例 IP,直连是 host:port(与登录、自检同一个键)。取不到返回空串。"""
    try:
        from .. import config, session
        return session.target_of(config.resolve(conn_name or None))
    except Exception:                         # noqa: BLE001 —— 记不了就不记,不影响报告
        return ""


def record(guard, conn_name: str) -> None:
    """这次取数认出的记下来、取数正常的从记录里删掉(登录、自检读)。"""
    target = target_of(conn_name)
    if target:
        remember(target, getattr(guard, "found", []) or [], getattr(guard, "ok", ()) or ())


# ---------------------------------------------------------------- 按实例记下来(登录、自检读)

def _path(target: str):
    from ..config import state_dir
    return state_dir() / _DIR / ("%s.json" % (_SAFE.sub("-", target or "default").strip("-") or "default"))


def recall(target: str) -> List[Finding]:
    """这个实例上次发现、还没确认修好的。读不了一律当没有。"""
    try:
        data = json.loads(_path(target).read_text(encoding="utf-8"))
        return [Finding(**{k: str(x.get(k, "")) for k in Finding._fields}) for x in data if isinstance(x, dict)]
    except (OSError, ValueError, TypeError):
        return []


def _writable() -> bool:
    """与诊断日志同一规矩(client._log_raw):设了状态目录、或默认状态目录在,才落文件 —— 开发机与单测上不往别处写。"""
    import os
    from ..config import state_dir
    return bool(os.environ.get("GSDB_HOME") or os.environ.get("GDAA_HOME") or state_dir().is_dir())


def remember(target: str, found: Iterable[Finding], ok: Iterable[str] = ()) -> Optional[List[Finding]]:
    """并进记录:这次发现的加上(同名覆盖),这次取数正常的删掉。写不进去不影响主流程,返回 None。"""
    if not _writable():
        return None
    ok = set(ok)
    merged = {f.script: f for f in sql_only(recall(target)) if f.script not in ok}
    merged.update({f.script: f for f in sql_only(found)})
    items = sorted(merged.values(), key=lambda f: f.script)
    try:
        path = _path(target)
        if not items:
            if path.exists():
                path.unlink()
            return items
        path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
        tmp = path.with_name(path.name + ".tmp")
        tmp.write_text(json.dumps([f._asdict() for f in items], ensure_ascii=False), encoding="utf-8")
        tmp.replace(path)
    except OSError:
        return None
    return items


# ---------------------------------------------------------------- 管控 API 开通情况(登录、自检、巡检用)

def not_enabled_apis(listed: Iterable[str], wanted: Iterable[str]) -> List[str]:
    """本版想用的管控 API 里,接口一清单没列出的(= 本环境未开通),按名字排序。"""
    have = set(listed)
    return sorted({w for w in wanted if is_api(w) and w not in have})


def api_line(apis: Sequence[str]) -> str:
    """一句话:哪些管控 API 未开通、影响是什么。没有返回空串。不给对齐 SQL —— 开通由现场 GRMP 安排。"""
    if not apis:
        return ""
    return ("管控接口本环境未开通 %d 条:%s。巡检照常只用白名单 SQL,缺的平台数据(告警、监控曲线、任务等)"
            "写进「查不了的部分」;开通后无需改动,下次巡检自动用上" % (len(apis), "、".join(apis)))


__all__ = ["MISSING", "STALE", "Finding", "Guard", "StaleScriptError", "SECTION_TITLE", "BODY_PROBE",
           "API_PREFIX", "is_api", "sql_only", "not_enabled_apis", "api_line",
           "java_columns", "stale_finding", "missing_finding", "expected_columns", "missing_columns",
           "judge_body", "siblings", "delta_of", "describe", "fix", "section", "one_line", "short_reason",
           "prepend", "error_line", "json_with", "from_json", "target_of", "record", "recall", "remember"]
