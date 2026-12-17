"""白名单核对:本版本应有的每条脚本是否都已在中间件登记、内容是否一致。只读,不执行任何白名单 SQL。

**为什么要按内容核对。** 运行时只按脚本名找脚本(agent/common/grmp/client.py:拉列表建 {cmd_name: id} 再按 id 调用),
不比正文 —— 正文不一致时静默执行旧 SQL;参数定义不一致时中间件拒绝调用(2026-10-24 health.stale_stats 加 min_pages 的教训)。

- 应有:交付给白名单团队的 docs/delivery/scripts.sql(全量 DML)。正文 = 字面量里 '' 还原成 ' 之后的原样(含末尾换行),
  与库里 script_content 逐字节相同,md5 口径与增量文件末尾的自检 SQL、gh_skill tools/delivery_delta.py 一致。
- 已登记:grmp.script_config 里 scene='AGENT' 的行(只读账号直连,或白名单团队按 EXPORT_SQL 导出的 CSV)。
- 可选条目(v1.7.1 宽口径只读条目 adhoc.*,registry/adhoc/ 的 YAML 标 dynamic: true):随全量交付、由白名单取数技能按需调用,
  本行可以只导一部分或不导。没导的不判「未登记」、不阻断,单列「可选条目未导入 N 条」并说明在哪份增量里;
  导了的照常核对正文与参数(导错了同样要改)。
"""
from __future__ import annotations

import csv
import hashlib
import io
import json
import re
from dataclasses import dataclass, field
from typing import Dict, Iterable, List, Mapping, Optional, Tuple

SCENE = "AGENT"
EXPORT_SQL = ("SELECT script_name, md5(script_content) AS content_md5, parameter_config, is_valid\n"
              "  FROM grmp.script_config WHERE scene = 'AGENT' ORDER BY script_name;")

OK, MISSING, CONTENT, PARAMS, DUPLICATE, INVALID = "ok", "missing", "content", "params", "duplicate", "invalid"
OPTIONAL = "optional"
LABELS = {OK: "已登记且一致", MISSING: "未登记", CONTENT: "正文不一致", PARAMS: "参数不一致", DUPLICATE: "重名",
          INVALID: "未生效", OPTIONAL: "可选条目未导入"}
# 可选条目的登记名前缀:交付全量 DML 里只有名字,没有 YAML 的 dynamic 标记;宽口径条目一律在 adhoc 命名空间(IMPL-SPEC 第 5 节)
OPTIONAL_PREFIXES = ("adhoc.",)


def is_optional(name: str) -> bool:
    return str(name or "").startswith(OPTIONAL_PREFIXES)


class WhitelistError(ValueError):
    pass


@dataclass(frozen=True)
class Script:
    name: str
    md5: str
    params: Tuple[Tuple[str, str], ...]          # (key, type),顺序有意义;value / autoAcquire 不算


@dataclass(frozen=True)
class Registered:
    name: str
    md5: str
    params: Tuple[Tuple[str, str], ...]
    valid: bool


@dataclass(frozen=True)
class Finding:
    name: str
    status: str
    detail: str = ""


@dataclass
class Report:
    expected: int
    findings: List[Finding] = field(default_factory=list)
    extra: List[str] = field(default_factory=list)       # 中间件里有、本版本不需要的(只列出,不算失败)

    @property
    def problems(self) -> List[Finding]:
        return [f for f in self.findings if f.status not in (OK, OPTIONAL)]

    @property
    def optional_missing(self) -> List[str]:
        """没导入的可选条目(不算失败,单列)。"""
        return [f.name for f in self.findings if f.status == OPTIONAL]

    @property
    def required(self) -> int:
        """本版本必须登记的条数:应有的减去没导入的可选条目(导入了的可选条目照常核对,算在里面)。"""
        return self.expected - len(self.optional_missing)

    @property
    def passed(self) -> bool:
        return not self.problems

    def counts(self) -> Dict[str, int]:
        out = {k: 0 for k in LABELS}
        for f in self.findings:
            out[f.status] += 1
        return out


def param_keys(text: Optional[str]) -> Tuple[Tuple[str, str], ...]:
    try:
        items = json.loads(text or "[]")
        return tuple((str(p.get("key")), str(p.get("type"))) for p in items)
    except (ValueError, AttributeError, TypeError):
        return (("?", str(text)),)


# -- 解析交付 DML --------------------------------------------------------------------------------

_INSERT = re.compile(r"INSERT\s+INTO\s+grmp\.script_config\s*\(([^)]*)\)\s*VALUES\s*\(", re.I)


def _values(text: str, start: int) -> Tuple[List[Optional[str]], int]:
    """从 VALUES ( 之后解析到配对的 ),返回各值:字符串字面量还原 '',其余(函数、数字、NULL)按原文,NULL → None。"""
    vals: List[Optional[str]] = []
    i, n = start, len(text)
    cur: List[str] = []
    is_str, depth = False, 0
    while i < n:
        c = text[i]
        if c == "'":
            if "".join(cur).strip():
                raise WhitelistError("字符串字面量前有前缀(偏移 %d),交付文件不该有这种写法" % i)
            cur = []                    # 逗号与引号之间的空白不属于值
            j = i + 1
            buf = []
            while True:
                k = text.find("'", j)
                if k < 0:
                    raise WhitelistError("字符串字面量没有闭合(偏移 %d)" % i)
                buf.append(text[j:k])
                if k + 1 < n and text[k + 1] == "'":
                    buf.append("'")
                    j = k + 2
                    continue
                i = k + 1
                break
            cur.append("".join(buf))
            is_str = True
            continue
        if c == "(":
            depth += 1
        elif c == ")" and depth > 0:
            depth -= 1
        elif c in ",)" and depth == 0:
            raw = "".join(cur) if is_str else "".join(cur).strip()
            vals.append(None if not is_str and raw.upper() == "NULL" else raw)
            cur, is_str = [], False
            if c == ")":
                return vals, i + 1
            i += 1
            continue
        if not is_str:                  # 字面量之后到逗号之间只会有空白
            cur.append(c)
        i += 1
    raise WhitelistError("VALUES 没有闭合")


def parse_dml(text: str) -> Dict[str, Script]:
    """交付 DML(scripts.sql)→ {脚本名: Script}。只收 scene='AGENT';同名出现两次直接报错(交付文件本身有问题)。"""
    out: Dict[str, Script] = {}
    for m in _INSERT.finditer(text):
        cols = [c.strip().strip('"') for c in m.group(1).split(",")]
        vals, _end = _values(text, m.end())
        if len(vals) != len(cols):
            raise WhitelistError("INSERT 列数 %d 与值数 %d 不符(附近:%s)" % (len(cols), len(vals), text[m.start():m.start() + 80]))
        row = dict(zip(cols, vals))
        if row.get("scene") != SCENE:
            continue
        name = row.get("script_name") or ""
        if name in out:
            raise WhitelistError("交付文件里 %s 出现了两次" % name)
        body = row.get("script_content") or ""
        out[name] = Script(name=name, md5=hashlib.md5(body.encode("utf-8")).hexdigest(),
                           params=param_keys(row.get("parameter_config")))
    if not out:
        raise WhitelistError("没有解析出任何 scene='AGENT' 的脚本")
    return out


def to_json(scripts: Mapping[str, Script]) -> List[dict]:
    return [{"name": s.name, "md5": s.md5, "params": [list(p) for p in s.params]} for s in sorted(scripts.values(), key=lambda x: x.name)]


def from_json(items: Iterable[Mapping]) -> Dict[str, Script]:
    return {i["name"]: Script(name=i["name"], md5=i["md5"], params=tuple(tuple(p) for p in i.get("params") or []))
            for i in items}


# -- 已登记的两种读法 ------------------------------------------------------------------------------

def from_rows(rows: Iterable[Tuple]) -> List[Registered]:
    """只读账号执行 EXPORT_SQL 得到的行:(script_name, content_md5, parameter_config, is_valid)。"""
    out = []
    for name, md5, params, valid in rows:
        out.append(Registered(name=str(name), md5=str(md5 or "").lower(), params=param_keys(params),
                              valid=str(valid).strip() in ("1", "True", "true", "t")))
    return out


def from_csv(text: str) -> List[Registered]:
    """白名单团队导出的 CSV(表头与 EXPORT_SQL 的列名一致;分隔符逗号或制表符)。"""
    sample = text[:2048]
    dialect = csv.Sniffer().sniff(sample, delimiters=",\t") if sample.strip() else csv.excel
    reader = csv.DictReader(io.StringIO(text), dialect=dialect)
    need = {"script_name", "content_md5", "parameter_config", "is_valid"}
    if not reader.fieldnames or not need <= {f.strip().lower() for f in reader.fieldnames}:
        raise WhitelistError("导出文件的表头要有 %s(请按界面给出的 SELECT 导出)" % "、".join(sorted(need)))
    rows = [{k.strip().lower(): v for k, v in r.items()} for r in reader]
    return from_rows((r["script_name"], r["content_md5"], r["parameter_config"], r["is_valid"]) for r in rows)


# -- 比对 ------------------------------------------------------------------------------------------

def compare(expected: Mapping[str, Script], registered: Iterable[Registered]) -> Report:
    by: Dict[str, List[Registered]] = {}
    for r in registered:
        by.setdefault(r.name, []).append(r)
    rep = Report(expected=len(expected))
    for name in sorted(expected):
        want, got = expected[name], by.get(name, [])
        if not got:
            rep.findings.append(Finding(name, OPTIONAL if is_optional(name) else MISSING))
        elif len(got) > 1:
            rep.findings.append(Finding(name, DUPLICATE, "同名 %d 行:运行时只会用到其中一行" % len(got)))
        elif not got[0].valid:
            rep.findings.append(Finding(name, INVALID, "is_valid 不是 1"))
        elif got[0].md5 != want.md5:
            rep.findings.append(Finding(name, CONTENT, "md5 应为 %s,实为 %s" % (want.md5, got[0].md5)))
        elif got[0].params != want.params:
            rep.findings.append(Finding(name, PARAMS, "应为 %s,实为 %s" % (_fmt(want.params), _fmt(got[0].params))))
        else:
            rep.findings.append(Finding(name, OK))
    rep.extra = sorted(set(by) - set(expected))
    return rep


# -- 增量:推断白名单导到了哪一份(2026-11-19) -------------------------------------------------------------
# 演练环境回归:集群已是新版本,白名单却还停在更早的增量。按集群版本推算只会叫人导本版那一份,前面缺的照样缺;
# 反过来多列一份已经导过、带 INSERT 的增量,重导会插出重名记录。所以按白名单本身推断:每条有问题的脚本,
# 已登记的正文 / 参数等于哪一份增量导完后的样子,就从它下一份改到这条脚本的增量起导;推断不出来就不猜。

_UPDATE = re.compile(r"UPDATE\s+grmp\.script_config\s+SET\s+(.*?)\s+WHERE\s+script_name\s*=\s*'([^']+)'", re.S | re.I)


def _literal(text: str, key: str) -> Optional[str]:
    """SET 子句里 key = '…' 的字符串值('' 还原成 ');没有这个字段返回 None。"""
    m = re.search(r"\b%s\s*=\s*'" % re.escape(key), text)
    if not m:
        return None
    buf, j = [], m.end()
    while True:
        k = text.find("'", j)
        if k < 0:
            raise WhitelistError("%s 的字符串没有闭合" % key)
        buf.append(text[j:k])
        if text[k + 1:k + 2] == "'":
            buf.append("'")
            j = k + 2
            continue
        return "".join(buf)


def parse_delta(text: str) -> Dict[str, Dict]:
    """一份增量 → {added: {名: md5}, changed: {名: md5}, params: {名: [[key, type], ...]}}(只记写了 parameter_config 的)。"""
    added: Dict[str, str] = {}
    params: Dict[str, List[List[str]]] = {}
    if _INSERT.search(text):
        for s in parse_dml(text).values():
            added[s.name] = s.md5
            params[s.name] = [list(p) for p in s.params]
    changed: Dict[str, str] = {}
    for body, name in _UPDATE.findall(text):
        content = _literal(body, "script_content")
        if content is not None:
            changed[name] = hashlib.md5(content.encode("utf-8")).hexdigest()
        pc = _literal(body, "parameter_config")
        if pc is not None:
            params[name] = [list(p) for p in param_keys(pc)]
    return {"added": added, "changed": changed, "params": params}


def deltas_from_dir(delivery) -> List[dict]:
    """docs/delivery/ 下全部增量,从旧到新(文件名按日期)。打包时写进 release.yaml。"""
    import pathlib
    out = []
    for f in sorted(pathlib.Path(delivery).glob("scripts-delta-*.sql")):
        out.append(dict({"file": f.name}, **parse_delta(f.read_text(encoding="utf-8"))))
    return out


ALIGN = "scripts-align.sql"


def align_advice(findings: Iterable[Finding]) -> str:
    """推断不出导到了哪一份时给白名单团队的做法(2026-11-30):执行目标包里的对齐 SQL —— 第一部分按脚本名更新、整段执行
    (正文 / 参数不一致的都覆盖成本版),第二部分只补未登记的那几条(点名)。不用再请现场导出白名单交给我方核对。
    重名、未生效不是对齐 SQL 能解决的,单独点出来。没有能用它解决的问题返回空串。"""
    fs = list(findings)
    missing = sorted({f.name for f in fs if f.status == MISSING})
    manual = sorted({f.name for f in fs if f.status in (DUPLICATE, INVALID)})
    out = []
    if any(f.status in (MISSING, CONTENT, PARAMS) for f in fs):
        second = ("第二部分(补登记)只执行这 %d 条:%s" % (len(missing), "、".join(missing)) if missing
                  else "第二部分不用执行")
        out.append("请白名单团队执行本版交付包 k8s.tar.gz 里的 docs/delivery/%s:第一部分(按脚本名更新)整段执行;%s。"
                   "执行完重新核对,不用按顺序导各份增量,也不用导出白名单交给我方核对" % (ALIGN, second))
    if manual:
        out.append("重名 / 未生效的 %d 条(%s)对齐 SQL 解决不了,要白名单团队手工处理:同名的只留一条、is_valid 改为 1"
                   % (len(manual), "、".join(manual)))
    return ";".join(out)


def suggest(deltas: List[Mapping], findings: Iterable[Finding], registered: Iterable[Registered]
            ) -> Tuple[Optional[List[str]], str]:
    """要按顺序导哪几份增量 → (文件名列表, "");推断不出 → (None, 原因)。只看未登记 / 正文 / 参数不一致的;
    重名、未生效不是导增量能解决的,不影响结果。"""
    if not deltas:
        return None, "目标包里没有各份增量的内容(旧版本的包)"
    by: Dict[str, Registered] = {}
    for r in registered:
        by.setdefault(r.name, r)
    starts: List[int] = []
    for f in findings:
        if f.status == MISSING:
            hit = [i for i, d in enumerate(deltas) if f.name in d["added"]]
            if not hit:
                return None, "%s 未登记,但它不是哪一份增量新增的" % f.name
            starts.append(hit[0])
        elif f.status in (CONTENT, PARAMS) and f.name in by:
            got = by[f.name]
            if f.status == CONTENT:
                seen = [i for i, d in enumerate(deltas) if (d["added"].get(f.name) or d["changed"].get(f.name)) == got.md5]
                later = lambda i: [j for j, d in enumerate(deltas) if j > i and (f.name in d["added"] or f.name in d["changed"])]
            else:
                seen = [i for i, d in enumerate(deltas) if tuple(tuple(p) for p in d["params"].get(f.name, [["?"]])) == got.params]
                later = lambda i: [j for j, d in enumerate(deltas) if j > i and f.name in d["params"]]
            if not seen or not later(max(seen)):
                return None, "%s 已登记的%s对不上任何一份增量导完后的样子(可能是更早的版本或手工改过)" % (
                    f.name, "正文" if f.status == CONTENT else "参数")
            starts.append(later(max(seen))[0])
    if not starts:
        return [], ""
    # 只新增可选条目的增量(1.7.1 的宽口径条目包)跳过也无害(只有 INSERT 可选条目),不列进「必须按顺序导完」
    return [d["file"] for d in deltas[min(starts):] if not _optional_only(d)], ""


def _optional_only(delta: Mapping) -> bool:
    added = list(delta.get("added") or ())
    return bool(added) and all(is_optional(n) for n in added) and not delta.get("changed")


def optional_note(names: Iterable[str], deltas: List[Mapping]) -> str:
    """没导入的可选条目一句话:条数、在哪份增量里新增(可按需导入)。没有返回空串。"""
    names = sorted(set(names))
    if not names:
        return ""
    files = [d["file"] for d in deltas if set(names) & set(d.get("added") or ())]
    where = ",可按需导入 %s" % "、".join(files) if files else ",可按需从全量里挑出导入"
    return "可选条目未导入 %d 条(%s%s;不导入不影响诊断技能与白名单申请,不阻断本次核对)" % (
        len(names), "、".join(names[:5]) + ("等" if len(names) > 5 else ""), where)


def _fmt(params: Tuple[Tuple[str, str], ...]) -> str:
    return "[%s]" % ", ".join("%s:%s" % p for p in params) if params else "[]"
