"""拼字面量的应用:把值直接拼进 SQL 文本、不用绑定变量,同一个功能在统计视图里散成成百上千条「写法」。
世界的 sql_forms 一节写一个模板,这里按种子展开成 count 条普通 sqls 条目(与手写的、长尾生成的一视同仁)。

世界文件写法:
  sql_forms:
    - name: mkt_tag                  # 写法族的名字(报错、种子用;展开的 SQL 带 extra.form_of = 名字)
      app: mkt-svc
      user: mkt_app                  # 可选,默认取 apps 里的用户
      kind: select                   # 可选,默认按正文猜
      count: 600                     # 展开成多少种写法(去掉常量后各不相同)
      skew: 0.3                      # 可选:第 k 种(从 0 数)的权重 ∝ (k+1)^-skew;默认 0 = 均分
      seed: mkt                      # 可选,默认 name
      text: "SELECT ... WHERE t.cust_id IN ({ints:1-50:61000000-61999999}){opt:0.4: AND s.valid_flag = '1'}"
      tables: {mkt.t_cust_tag: {idx_scan: 1, tup_fetched: 6}}
      load: [{from: "D0 10:02:30", rate: 2960, ms: 8.1, cpu_ms: 6.59, parse_ms: 1.48, plan_ms: 4.12, rewrite_ms: 0.47}]
      slow: [...]                    # 可选,per_hour 同样按权重分摊
  load 写的是全部写法合计的速率(rate / per_hour,周期分段 phases 里的也一样),各写法按权重分摊;单次值各写法相同。
模板记号(可以写在 opt 里面,opt 不能套 opt):
  {ints:A-B:LO-HI}   A 到 B 个互不相同的整数(LO–HI),逗号分隔
  {strs:A-B:x|y|z}   A 到 B 个互不相同的取值,各加单引号,逗号分隔
  {pick:x|y|z}       取其中一个(原样)
  {int:LO-HI}        一个整数
  {opt:P:文本}       按概率 P 带上这段文本
编号:核心 sqltext.unique_sql_id(正文)(按归一后的正文求,同只写正文的语句);与已有编号撞了的写法跳过重抽。
"""
from __future__ import annotations

import random
import re
from typing import Any, Dict, List, Mapping, Sequence, Tuple

from .. import noise, sqltext
from ..world import WorldDoc, WorldError

_TOKEN = re.compile(r"\{(ints|strs|pick|int):([^{}]*)\}")
_RANGE = re.compile(r"^\s*(\d+)\s*-\s*(\d+)\s*$")
_FORM_KEYS = frozenset({"name", "app", "user", "kind", "count", "skew", "seed", "text", "tables", "load", "slow", "db",
                        "diurnal", "events", "instance", "quiesce"})
MAX_TRIES_PER_FORM = 60


def _range(raw: str, what: str) -> Tuple[int, int]:
    m = _RANGE.match(raw)
    if not m or int(m.group(1)) > int(m.group(2)):
        raise WorldError("sql_forms 模板的 %s 范围要写成「小-大」:%r" % (what, raw))
    return int(m.group(1)), int(m.group(2))


def _choices(raw: str, what: str) -> List[str]:
    items = [x for x in raw.split("|") if x != ""]
    if not items:
        raise WorldError("sql_forms 模板的 %s 没有可选值" % what)
    return items


def _token(kind: str, arg: str, rng: random.Random) -> str:
    if kind == "int":
        lo, hi = _range(arg, "{int}")
        return str(rng.randint(lo, hi))
    if kind == "pick":
        return rng.choice(_choices(arg, "{pick}"))
    count, _, rest = arg.partition(":")
    a, b = _range(count, "{%s} 个数" % kind)
    n = rng.randint(a, b)
    if kind == "ints":
        lo, hi = _range(rest, "{ints} 取值")
        if hi - lo + 1 < n:
            raise WorldError("sql_forms 模板 {ints:%s}:取值范围放不下 %d 个不同的数" % (arg, n))
        return ", ".join(str(x) for x in rng.sample(range(lo, hi + 1), n))
    items = _choices(rest, "{strs}")
    if len(items) < n:
        raise WorldError("sql_forms 模板 {strs:%s}:可选值不够 %d 个" % (arg, n))
    return ", ".join("'%s'" % x for x in rng.sample(items, n))


def _plain(text: str, rng: random.Random) -> str:
    out = _TOKEN.sub(lambda m: _token(m.group(1), m.group(2), rng), text)
    if "{" in out or "}" in out:
        raise WorldError("sql_forms 模板里有认不出的记号:%r" % text)
    return out


def render(template: str, rng: random.Random) -> str:
    """按模板生成一条正文。"""
    out, pos = [], 0
    while True:
        i = template.find("{opt:", pos)
        if i < 0:
            out.append(_plain(template[pos:], rng))
            return "".join(out)
        out.append(_plain(template[pos:i], rng))
        depth, j = 0, i
        while j < len(template):
            depth += {"{": 1, "}": -1}.get(template[j], 0)
            if depth == 0:
                break
            j += 1
        if depth != 0:
            raise WorldError("sql_forms 模板的 {opt:…} 没有收尾:%r" % template[i:i + 40])
        prob, sep, body = template[i + 5:j].partition(":")
        try:
            p = float(prob)
        except ValueError:
            p = -1.0
        if not sep or not 0.0 <= p <= 1.0 or "{opt:" in body:
            raise WorldError("sql_forms 模板的 {opt:P:文本}:P 在 0–1 之间,opt 不能套 opt:%r" % template[i:j + 1])
        keep = rng.random() < p
        text = _plain(body, rng)                   # 不带也照样抽,别的记号的取值不因 opt 的去留错位
        if keep:
            out.append(text)
        pos = j + 1


def _scaled(items: Sequence[Mapping[str, Any]], share: float) -> List[Dict[str, Any]]:
    out = []
    for it in items:
        cur = dict(it)
        for k in ("rate", "per_hour"):
            if k in cur:
                cur[k] = float(cur[k]) * share
        if "phases" in cur:
            cur["phases"] = _scaled(cur["phases"], share)
        out.append(cur)
    return out


def _texts(spec: Mapping[str, Any], name: str, count: int, taken: set) -> List[str]:
    rng = noise.rng("sql_forms", str(spec.get("seed", name)))
    seen, out = set(), []
    for _ in range(count * MAX_TRIES_PER_FORM):
        if len(out) >= count:
            break
        text = render(str(spec["text"]).strip(), rng)
        norm = sqltext.normalize(text)
        sid = sqltext.unique_sql_id(text)
        if norm in seen or sid in taken:
            continue
        seen.add(norm)
        taken.add(sid)
        out.append(text)
    if len(out) < count:
        raise WorldError("sql_forms %s:模板只抽出 %d 种不同的写法,不够 %d 种" % (name, len(out), count))
    return out


def _family(spec: Mapping[str, Any], taken: set) -> List[Dict[str, Any]]:
    name = str(spec.get("name", ""))
    unknown = sorted(set(spec) - _FORM_KEYS)
    if not name or not spec.get("text") or not spec.get("app") or unknown:
        raise WorldError("sql_forms 的每一项要有 name、app、text%s" % ("(不认识的键:%s)" % "、".join(unknown) if unknown else ""))
    count = int(spec.get("count", 0))
    if count <= 0:
        raise WorldError("sql_forms %s:count 要大于 0" % name)
    skew = float(spec.get("skew", 0.0))
    weights = [(k + 1) ** -skew for k in range(count)]
    total = sum(weights)
    common = {k: v for k, v in spec.items() if k in ("app", "user", "kind", "tables", "db", "diurnal", "events",
                                                      "instance", "quiesce")}
    out = []
    for k, text in enumerate(_texts(spec, name, count, taken)):
        share = weights[k] / total
        item = dict(common, id=sqltext.unique_sql_id(text), text=text, form_of=name,
                    load=_scaled(spec.get("load") or [], share))
        if spec.get("slow"):
            item["slow"] = _scaled(spec["slow"], share)
        out.append(item)
    return out


def generate(doc: WorldDoc, existing_ids: Sequence[int]) -> List[Dict[str, Any]]:
    """按 sql_forms 一节生成 sqls 条目(与世界文件里手写的 sqls 写法相同);没有这一节返回空列表。"""
    taken = set(int(x) for x in existing_ids)
    out: List[Dict[str, Any]] = []
    for spec in doc.section("sql_forms") or []:
        out.extend(_family(spec, taken))
    return out
