"""版本知识(v1.7.7 P5):模型常按 PostgreSQL 新版本写错的内核事实,SQL 静态检查、证据门与写作素材共用这一份。

openGauss 5.0.3 上见过的两处:
  · 白名单申请写 `c.relkind IN ('r', 'p')`,判读写「relkind 区分普通表（r）与分区表（p）」——openGauss 系内核
    分区表的 relkind 仍是 'r',没有 'p' 这个取值,是否分区看 pg_class.parttype;
  · 非日志表改成持久表写成「调整表持久性」,不给做法——openGauss 5.0.3 不支持 ALTER TABLE … SET LOGGED,
    要新建普通表、导入数据、换名切换,再复验。

**适用范围。** 每条事实写明产品系列与版本范围(kb/versions 的写法);环境认不出时按 unknown_applies 决定。
relkind 那条对 openGauss 系内核(openGauss、GaussDB)都成立,环境认不出也算;SET LOGGED 只确认过 openGauss 5.0.x,
认不出版本时不提。只认 SQL 或文字里的正面写法,否定句(「没有 relkind='p'」「不支持 SET LOGGED」)不算。
"""
from __future__ import annotations

import re
from dataclasses import dataclass
from typing import List, Tuple

from . import versions as kbversions

OPENGAUSS_FAMILY = ("openGauss", "GaussDB 集中式", "GaussDB 分布式")


@dataclass(frozen=True)
class Fact:
    key: str
    families: Tuple[str, ...]      # 适用的产品系列(kbversions.family 的写法)
    versions: str                  # 版本范围(kbversions.version_matches 的写法),"*" 不限
    unknown_applies: bool          # 环境里认不出系列或版本时算不算适用
    problem: str                   # SQL 静态检查 / 证据门退回时的说明
    note: str                      # 写作素材里的版本提示(给做法)


RELKIND_P = Fact(
    "relkind_p", OPENGAUSS_FAMILY, "*", True,
    problem=("按 relkind 取 'p' 认分区表：openGauss 系内核（含 5.0.3）分区表的 relkind 仍是 'r'，没有 'p' 这个取值，"
             "筛选里的 'p' 永远命中不了，判读写成「p 表示分区表」也不对；筛普通表和分区表写 relkind = 'r'，"
             "要分清是否分区就输出 pg_class.parttype 并按它判读（'n' 是非分区表，其余取值带分区属性）"),
    note=("openGauss 系内核分区表的 relkind 也是 'r'，没有 relkind='p'；是否分区看 pg_class.parttype（'n' 是非分区表），"
          "不写「relkind 为 p 表示分区表」。"),
)
SET_LOGGED = Fact(
    "set_logged", ("openGauss",), "<5.1", False,
    problem=("openGauss 5.0.3 不支持 ALTER TABLE … SET LOGGED（执行会报错）：非日志表改成普通持久表要按"
             "「新建同结构的普通表 → 导入数据 → 换名切换 → 复验」分步写，不写 SET LOGGED"),
    note=("非日志表要改成普通持久表时，openGauss 5.0.3 不支持 ALTER TABLE … SET LOGGED，按顺序写四步：新建同结构的普通表"
          "（不带 UNLOGGED），导入数据，换名切换（原表改名保留，新表改成原名），复验行数、业务合计和索引、约束、权限、依赖对象；"
          "原表保留到复验通过以便回退，由 DBA 经审批在维护窗口人工执行，期间暂停写这张表的作业。"),
)
FACTS = (RELKIND_P, SET_LOGGED)

_NEGATED = re.compile(r"没有|不存在|不是|并非|而非|不支持|不能|无法|不要|不用|勿|别用|不写|不可|不再")
_CLAUSE = re.compile(r"[。；;\n]")
_QUAL = r"(?:[A-Za-z_][\w$]*\.)?"
_CAST = r"(?:\s*::\s*\w+)?"
_RELKIND_SQL = re.compile(
    r"\b%srelkind%s\s*(?:=|<>|!=)\s*'p'"
    r"|\b%srelkind%s\s+(?:not\s+)?in\s*\(\s*(?:'[^']*'\s*,\s*)*'p'"
    r"|'p'\s*(?:=|<>|!=)\s*%srelkind\b" % (_QUAL, _CAST, _QUAL, _CAST, _QUAL), re.I)
_P = r"(?:'p'|‘p’|\"p\"|“p”|(?<![A-Za-z0-9_'])p(?![A-Za-z0-9_']))"
_RELKIND_CLAIM = re.compile(_P + r"\s*(?:表示|为|是|即|代表|对应|指)?\s*(?:的是)?\s*分区"
                            r"|分区表?\s*[（(]\s*" + _P + r"\s*[)）]", re.I)
_SET_LOGGED = re.compile(r"\bALTER\s+TABLE\s+[^;。；\n]{1,160}?\bSET\s+LOGGED\b", re.I)
_CONVERT = re.compile(r"\bSET\s+LOGGED\b|(?:改|转|调整|变更|切换|重建)(?:换)?(?:成|为|回)\s*(?:普通|持久)(?:化)?(?:的)?(?:持久)?表"
                      r"|(?:调整|修改|变更)(?:表的?)?持久(?:性|化属性)|持久化改造|改为记日志|改成记日志", re.I)


def applies(fact: Fact, env_text: str = "") -> bool:
    """这条事实对本环境(version() 原文或环境摘要)成立吗。"""
    family = kbversions.family(env_text or "")
    if not family:
        return fact.unknown_applies
    if fact.families and family not in fact.families:
        return False
    if fact.versions in ("", "*"):
        return True
    matched = kbversions.version_matches(fact.versions, kbversions.kernel_release(env_text or ""))
    return fact.unknown_applies if matched is None else matched


def _positive(text: str, pattern: "re.Pattern[str]", *, need: str = "") -> bool:
    """逐句找正面写法:同一句里 need(不分大小写)要出现、命中前面没有否定词。"""
    for clause in _CLAUSE.split(text or ""):
        if need and need not in clause.lower():
            continue
        for hit in pattern.finditer(clause):
            if not _NEGATED.search(clause[:hit.start()]):
                return True
    return False


def relkind_p_sql(sql: str) -> bool:
    """SQL 里按 relkind 取 'p'(=、<>、IN 列表里有 'p')。文字里夹的 SQL 片段用 _positive(否定句不算)。"""
    return bool(_RELKIND_SQL.search(sql or ""))


def relkind_p_claim(text: str) -> bool:
    """文字里把 relkind 的 'p' 说成分区表(同一句里写了 relkind)。"""
    return _positive(text, _RELKIND_CLAIM, need="relkind")


def set_logged_statement(text: str) -> bool:
    """文字里给了 ALTER TABLE … SET LOGGED 这条语句(否定句不算)。"""
    return _positive(text, _SET_LOGGED)


def persist_conversion(text: str) -> bool:
    """文字里要把非日志表改成普通持久表(SET LOGGED、改成持久表、调整持久性这类)。"""
    return _positive(text, _CONVERT)


def sql_problems(sql: str, texts: Tuple[str, ...] = (), env_text: str = "") -> List[str]:
    """白名单申请的版本检查:SQL 按 relkind 取 'p',或说明里把 relkind 的 p 说成分区表。"""
    if not applies(RELKIND_P, env_text):
        return []
    if relkind_p_sql(sql) or any(relkind_p_claim(t) or _positive(t, _RELKIND_SQL) for t in texts):
        return [RELKIND_P.problem]
    return []


def action_problems(text: str, env_text: str = "") -> List[str]:
    """处置里给了本环境不支持的语句时的退回说明。"""
    return [SET_LOGGED.problem] if applies(SET_LOGGED, env_text) and set_logged_statement(text) else []


def notes(text: str, env_text: str = "", *, persistence: bool = False) -> List[str]:
    """写作素材的版本提示。persistence:问题本身关于表持久性(非日志表、重启丢数据),这时两条都给。"""
    out = []
    if applies(RELKIND_P, env_text) and (persistence or relkind_p_claim(text) or _positive(text, _RELKIND_SQL)):
        out.append(RELKIND_P.note)
    if applies(SET_LOGGED, env_text) and (persistence or persist_conversion(text)):
        out.append(SET_LOGGED.note)
    return out
