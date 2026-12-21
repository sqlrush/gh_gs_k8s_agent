"""写作素材 · 用户原话点名问到、根因读数没涉及的读数(v1.7.2 rc9)。

确证四条件只认与根因同一对象的读数。用户问的是另一层时(比如问实例级参数够不够,根因却落在库级或账号级上限),
点到这个名字的读数是用来正面回答、排除这一种可能的:不能落进「正文禁提」,单列一节写进正文,只用于回答和排除,
不当确证依据。只看用户原话里的参数名、对象名这类带下划线的标识符;所引读数已经点到这个名字的,问题已由根因读数回答,
别的对象的读数照旧禁提。

(v1.7.3 rc8)用户常用中文说参数(「要不要调大超时」「语句超时」):PARAM_ALIASES 登记超时类配置上限的中文说法,
原话里出现就算问到这个参数;笼统的「超时」只在紧挨调整类动词(调大、放宽、延长……)或写成「超时参数 / 设置」时才算,
问到全部超时类参数。「大面积超时」这类描述现象的说法不算。判断里「已排除」的假设点到用户问到的参数时也不进禁提
(asks_param,renderer 用)。
"""
import re
from typing import FrozenSet, List, Sequence, Set, Tuple

from .. import guc_policy
from .ledger import EvidenceItem, EvidenceLedger

ASKED_SHOWN = 2      # 单列的读数最多几条:写作素材有预算,多出的只是不禁提
_NAME = re.compile(r"(?<![A-Za-z0-9_])[A-Za-z][A-Za-z0-9]*(?:_[A-Za-z0-9]+)+")
ASKED_HEAD = ("### 用户点名问到的读数（用户原话问到了下面读数里的参数或对象，根因的读数没有涉及：用这些读数正面回答，"
              "或据此排除这一种可能，写进正文；只用于回答和排除，不当根因的确证依据）")
# 参数的中文说法(数据):台账里记了现值的超时类配置上限(triage/time_model.py 的 TIMEOUT_METRICS 那几项)
PARAM_ALIASES = {
    "statement_timeout": ("语句超时", "单句超时"),
    "lockwait_timeout": ("锁等待超时", "等锁超时", "锁超时"),
    "idle_in_transaction_session_timeout": ("事务中空闲超时", "空闲事务超时", "事务空闲超时"),
    "session_timeout": ("会话超时", "空闲会话超时"),
}
# 笼统的「超时」:动词在前(「调大超时」),或「超时(时间)」后面接着问要不要调(「超时要不要放宽」);或直接说超时参数 / 设置
_TUNE = r"调大|调小|调高|调低|调长|调短|加大|放宽|延长|缩短|改大|改小|设大|设小|增大|上调|下调"
_GENERIC_TIMEOUT = re.compile(
    r"(?:%s)(?:一下|一点|些)?(?:这个|那个|该|的)?超时"
    r"|超时(?:时间|值)?(?:还)?(?:要不要|是否|能不能|该不该|需不需要|需要|可以|是不是该|应不应该|应该|得)?(?:再|适当)?(?:%s)"
    r"|超时(?:参数|设置|配置|阈值)" % (_TUNE, _TUNE))


def _alias_names(query_text: str) -> Set[str]:
    text = re.sub(r"\s+", "", query_text or "")
    named = {name for name, aliases in PARAM_ALIASES.items() if any(alias in text for alias in aliases)}
    return set(PARAM_ALIASES) if _GENERIC_TIMEOUT.search(text) else named


def asked_names(query_text: str) -> FrozenSet[str]:
    """用户原话里带下划线的标识符(参数名、列名、表名这类),统一小写;再加上原话用中文说法问到的参数。"""
    return frozenset(name.lower() for name in _NAME.findall(query_text or "")) | frozenset(_alias_names(query_text))


def asks_param(text: str, query_text: str) -> bool:
    """这段文字(如「已排除」的假设)点到了用户原话问到的参数:参数名,或登记的中文说法。表名、列名这类不算。"""
    lowered, compact = str(text or "").lower(), re.sub(r"\s+", "", str(text or ""))
    return any(_named(name, lowered) or any(alias in compact for alias in PARAM_ALIASES.get(name, ()))
               for name in asked_names(query_text) if name in guc_policy.KNOWN or name in PARAM_ALIASES)


def _named(name: str, text: str) -> bool:
    return re.search(r"(?<![a-z0-9_])%s(?![a-z0-9_])" % re.escape(name), text) is not None


def _text(items: Sequence[EvidenceItem]) -> str:
    return " ".join(" ".join((it.summary or "", *it.objects)) for it in items).lower()


def asked_items(ledger: EvidenceLedger, cited: Set[str]) -> List[EvidenceItem]:
    """没被引用的实测里,点到用户所问、而所引读数都没点到的名字的那些(按台账顺序)。"""
    names = asked_names(ledger.query_text)
    if not names:
        return []
    covered = _text([it for it in ledger.items if it.id in cited])
    open_names = [name for name in sorted(names) if not _named(name, covered)]
    return [it for it in ledger.items
            if it.id not in cited and it.kind == "measured" and it.confirmed
            and any(_named(name, _text([it])) for name in open_names)]


def asked_lines(ledger: EvidenceLedger, cited: Set[str]) -> Tuple[List[str], Set[str]]:
    """(素材行, 编号):单列最近的几条;编号全部交给调用方算作已引用,不进「正文禁提」。没有就都为空。"""
    items = asked_items(ledger, cited)
    if not items:
        return [], set()
    shown = items[-ASKED_SHOWN:]
    return ["", ASKED_HEAD, *("- [%s] %s" % (it.id, it.summary) for it in shown)], {it.id for it in items}
