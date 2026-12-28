"""「待人工确认」里的查不了按本次调用记录核对(v1.7.7 C)。

**为什么。** 见过所有接口与脚本都正常返回,「待人工确认」却写着
「这次没能查到<潜在根因还差的证据>，请权限管理员核对访问范围和授权」的错误:收尾把潜在根因的 missing
追加进状态的未核实项并落盘,再收尾一次(模型自己又跑 finish、写作超时兜底)时,这些推理上的缺口被当成了调用失败。
还见过把只读巡检本就做不了的「执行 ANALYZE 后计划是否恢复」写成没查到。

**怎么核对。** 收尾(closing.with_gaps)按本次的调用记录逐项归类,记进状态的 call_gaps:
  · 报错 / 被拒 / 超时:编排记下的接口登记名、库内脚本与首诊各路,白名单补查失败 / 超时 / 没做完,
    补查权限关着取不到的读数 —— 只有这一类写权限核对;
  · 本次没执行:取证时间内没来得及调的接口与分析(编排记进 not_run)、还在审批的白名单申请、能补查却没取的读数
    —— 写「本次未执行 X，可用 … 补查」;
  · 白名单补查返回空是正常返回,不算查不了;
  · 推理上还差的证据(潜在根因的 missing、还不能确定根因的缺口)不是调用:仍进状态的未核实项和
    「要确认是不是……还需要」那一条,同时记进 reasoning_gaps,下一次收尾不再当成调用记录;
  · 处置执行后才能验证的事(执行 ANALYZE 后计划是否恢复……)只读巡检做不了:从缺口里拿出来,巡检状态里
    放到处置的复验步骤。
一项报错、没执行都没有时,巡检状态写明「本次调用的接口与脚本均正常返回」(v1.7.8:只给写作者看,正文不写这一句)。

**按失败的说明分开写(v1.7.8)。** 编排、record 调平台接口、record 转交的技能失败时把说明行记进状态的 call_errors
(「来源(登记名):原因」或「技能 子命令:报错」),收尾按说明分类:参数不全写补参后重查,调用超时写换时段重查,
被拒 / 未开通写权限核对;说明里认不出类型(或老状态没有说明)的照旧写「调用报错、被拒或超时」与权限核对。
"""
from __future__ import annotations

import dataclasses
import re
from typing import Any, Iterable, List, Mapping, Optional, Sequence, Tuple

FAILED = "failed"
NOT_RUN = "not_run"
STATE_KEY = "call_gaps"          # 收尾归好类的调用缺口(Gap.to_dict 列表)
NOT_RUN_KEY = "not_run"          # 编排记下的本次没执行的接口 / 分析(登记名,也在 unchecked 里)
REASONING_KEY = "reasoning_gaps"  # 收尾追加进未核实项的推理缺口:下一次收尾从调用记录里剔掉
AFTER_KEY = "after_change"       # 处置执行后才能验证的事(复验步骤)
ERRORS_KEY = "call_errors"       # 失败调用的说明行(「来源(登记名):原因」「技能 子命令:报错」),收尾按它分类

ALL_NORMAL = "本次调用的接口与脚本均正常返回"
NORMAL_LINE = "- 调用记录：" + ALL_NORMAL + "（只供核对，正文不写这一句）"
NORMAL_HUMAN = "；下方待人工确认里的是推理上还差的证据，不写成没能查到，也不写成要核对权限"
AFTER_LINE = "- 处置执行后才能验证的事写进处置的复验步骤，只读巡检不做变更，不写成本次没查到：%s"
FAILED_LINE = ("这次没能查到%s（调用报错、被拒或超时），请权限管理员核对访问范围和授权，"
               "DBA 在同一实例、同一业务库复核缺失读数")
NOT_RUN_LINE = "本次未执行%s，可用%s补查"
USAGE_LINE = "这次调用%s时参数不全或不对%s，补齐或改正参数后可重查"
TIMEOUT_LINE = "这次查询%s超时，没取到读数，可稍后或换个时段重查"
DENIED_LINE = ("这次没能查到%s（调用被拒或本环境未开通），请权限管理员核对访问范围和授权，"
               "DBA 在同一实例、同一业务库复核缺失读数")
MAX_NAMED = 5

USAGE, TIMEOUT, DENIED = "usage", "timeout", "denied"     # 失败的类型;认不出的为空(照旧的写法)
_KINDS = (
    (USAGE, re.compile(r"参数不合法|参数不全|缺少参数|只放行子命令|unrecognized arguments|arguments are required|"
                       r"invalid choice", re.I)),
    (TIMEOUT, re.compile(r"超时|timed?\s*out", re.I)),
    (DENIED, re.compile(r"未开通|被拒|拒绝|无权限|没有权限|权限不足|未授权|denied|forbidden|(?<!\d)40[13](?!\d)", re.I)),
)
_DETAIL = re.compile(r"参数不合法\s*[:：]\s*([^；;。（(]{1,40})")

PROBE_HINT = "管控平台上的同一项"
ROUND_HINT = "同一实例上重跑这项分析"
PROPOSAL_HINT = "审批通过后的同一条申请"
READING_HINT = "白名单里对应的查询"
TIME_SHORT = re.compile(r"时间不够|没来得及|没有跑")

_PROPOSAL = re.compile(r"^待核实的白名单申请 (\S+)$")
_READING = re.compile(r"^白名单补查 #(\S+) (\S+)，未取得可用读数$")
NORMAL_READINGS = ("返回数据", "返回空")      # 白名单补查正常返回(返回空也是平台 / 库如实说没有)
# 一句缺口按小句切开:分号、句号,以及「，且 / ，并且 / ，此外……」接出的并列小句
_CLAUSE = re.compile(r"[；;。]|，(?=且|并且|另外|此外|同时|以及)")
_LEAD = re.compile(r"^(?:且|并且|另外|此外|同时|以及)\s*")
_VERIFY_LEAD = re.compile(r"^(?:尚未|还没有?|仍未|未|待|需要?|仍需)(?:验证|核实|确认|观察|复核|复查)\s*")
# 处置执行后才能看到的结果:动作是改库 / 改应用的(执行某条语句、收集统计、重建、调参、上线……),不认「备份结束后」
# 「语句结束后」这类以后只读也看得到的
_AFTER = re.compile(
    r"(?:执行\s*(?:[A-Z]{3,}|`)|实施|上线|发布|调整|修改|改完|收集统计|重新收集|重建|新建|创建|删除|取消|终止|处置|变更|"
    r"整改|修复|启用|禁用|推进|校正|回填|补数)[^，,。；;]{0,30}?(?:之后|以后|后)[^，,。；;]{0,30}?"
    r"(?:是否|能否|有没有|会不会|恢复|回落|消失|改善|下降|释放)"
    r"|(?:变更|处置|整改|修复|上线)后的?(?:复验|验证|效果|结果)")


@dataclasses.dataclass(frozen=True)
class Gap:
    name: str          # 状态未核实项里的那一条(原样)
    kind: str          # FAILED / NOT_RUN
    label: str = ""    # 写进「待人工确认」的称呼
    hint: str = ""     # NOT_RUN:可用什么补查
    reason: str = ""   # FAILED:USAGE / TIMEOUT / DENIED,认不出为空(v1.7.8)
    detail: str = ""   # USAGE:缺的是什么(「没给 sql_id」)

    def to_dict(self) -> dict:
        return dataclasses.asdict(self)

    @classmethod
    def from_dict(cls, raw: Mapping[str, Any]) -> "Gap":
        return cls(str(raw.get("name") or ""), str(raw.get("kind") or FAILED), str(raw.get("label") or ""),
                   str(raw.get("hint") or ""), str(raw.get("reason") or ""), str(raw.get("detail") or ""))


def classify(text: str) -> Tuple[str, str]:
    """(失败类型, 参数不全时缺的是什么):按失败说明认;认不出返回 ("", "")。"""
    raw = str(text or "")
    kind = next((name for name, pattern in _KINDS if pattern.search(raw)), "")
    detail = _DETAIL.search(raw) if kind == USAGE else None
    return kind, (detail.group(1).strip() if detail else "")


def _error_of(name: str, errors: Sequence[str]) -> str:
    """失败说明里属于这一项的那行:「来源(登记名):……」或「名字:……」。"""
    for line in errors:
        text = str(line or "")
        if "(%s)" % name in text or text.startswith((name + ":", name + "：")):
            return text
    return ""


def _failed_gap(name: str, label: str, errors: Sequence[str]) -> Gap:
    reason, detail = classify(_error_of(name, errors))
    return Gap(name, FAILED, label, reason=reason, detail=detail)


@dataclasses.dataclass(frozen=True)
class Records:
    """收尾核对出的调用缺口与处置后复验;gaps 为空即本次调用的接口与脚本均正常返回。"""
    gaps: Tuple[Gap, ...] = ()
    after: Tuple[str, ...] = ()

    @property
    def normal(self) -> bool:
        return not self.gaps


def _label(name: str) -> str:
    from .attention import label
    return label(name)


def split_after_change(text: str) -> Tuple[str, Tuple[str, ...]]:
    """(缺口里剩下的, 处置执行后才能验证的小句)。一句都不是处置后复验时原样返回,不改写。"""
    raw = str(text or "").strip()
    clauses = [c.strip(" ，,") for c in _CLAUSE.split(raw) if c.strip(" ，,")]
    after = tuple(_VERIFY_LEAD.sub("", _LEAD.sub("", c)) for c in clauses if _AFTER.search(c))
    if not after:
        return raw, ()
    rest = [_LEAD.sub("", c) for c in clauses if not _AFTER.search(c)]
    return "；".join(rest), after


def _gap_texts(judgment: Any) -> Tuple[str, ...]:
    """结论里推理上还差的证据原文(潜在根因逐个的 missing 去掉复发条件;还不能确定根因的缺口),空白压成一个。"""
    from .attention import evidence_gap
    kind = getattr(judgment, "status", "")
    if kind == "inconclusive":
        return (" ".join(str(getattr(judgment.inconclusive, "missing_evidence", "") or "").split()),)
    if kind == "potential":
        return tuple(" ".join(evidence_gap(cause.missing).split()) for cause in judgment.confirmed_root_causes())
    return ()


def reasoning(judgment: Any) -> Tuple[Tuple[str, ...], Tuple[str, ...], Tuple[str, ...]]:
    """(追加进未核实项的推理缺口, 处置后复验, 这些缺口以前落盘过的写法)。推理缺口剔掉了处置后复验的小句,
    每条最多 160 字;还不能确定根因而缺口没写时用一句兜底(与之前一致)。"""
    texts = _gap_texts(judgment)
    notes: List[str] = []
    after: List[str] = []
    for text in texts:
        rest, moved = split_after_change(text)
        after.extend(moved)
        if rest:
            notes.append(rest[:160])
    if getattr(judgment, "status", "") == "inconclusive" and not notes:
        notes.append("本次巡检结论缺少必要证据")
    old = tuple(t[:160] for t in texts if t)
    return tuple(dict.fromkeys(notes)), tuple(dict.fromkeys(after)), tuple(dict.fromkeys(old))


def from_calls(names: Sequence[str], not_run: Iterable[str], pending: Sequence[str],
               missing: Sequence[str], blocked: bool, readings: Sequence[Mapping[str, Any]],
               errors: Sequence[str] = ()) -> Tuple[Gap, ...]:
    """按本次调用记录归类(与 closing.with_gaps 写进未核实项的文字一一对应);errors 是失败说明行(v1.7.8)。"""
    skipped = set(not_run)
    out = [Gap(n, NOT_RUN, _label(n), PROBE_HINT if n.startswith("api.") else ROUND_HINT) if n in skipped
           else _failed_gap(n, _label(n), errors) for n in names if str(n).strip()]
    out += [Gap("待核实的白名单申请 " + pid, NOT_RUN, "白名单申请 %s（还在审批）" % pid, PROPOSAL_HINT)
            for pid in pending]
    out += [Gap(note, FAILED, note) if blocked else Gap(note, NOT_RUN, "这项取数（%s）" % note, READING_HINT)
            for note in missing]
    for rec in readings:
        status = str(rec.get("status") or "")
        if status not in NORMAL_READINGS:
            name = "白名单补查 #%s %s，未取得可用读数" % (rec.get("entry", "未知"), status)
            reason, detail = classify(status)
            out.append(Gap(name, FAILED, "白名单补查 #%s %s" % (rec.get("entry", "未知"), status), reason=reason,
                           detail=detail))
    return tuple(out)


def legacy(names: Iterable[Any]) -> Tuple[Gap, ...]:
    """没有收尾核对记录的老状态:按名字认(接口登记名、编排各路、白名单申请与补查),认不出的按调用失败(原来的写法)。"""
    out: List[Gap] = []
    for raw in names:
        name = str(raw).strip()
        proposal, reading = _PROPOSAL.match(name), _READING.match(name)
        if not name or (reading and reading.group(2) in NORMAL_READINGS):
            continue
        if proposal:
            out.append(Gap(name, NOT_RUN, "白名单申请 %s（还在审批）" % proposal.group(1), PROPOSAL_HINT))
        else:
            out.append(Gap(name, FAILED, _label(name)))
    return tuple(out)


def records(state: Mapping[str, Any]) -> Optional[Records]:
    """state 里收尾核对过的调用缺口;老状态(没核对过)为 None。"""
    raw = state.get(STATE_KEY)
    if not isinstance(raw, list):
        return None
    gaps = tuple(Gap.from_dict(g) for g in raw if isinstance(g, Mapping))
    return Records(gaps, tuple(str(a) for a in state.get(AFTER_KEY) or ()))


def _named(names: Sequence[str]) -> str:
    """几个称呼连成一串(最多 MAX_NAMED 个);以字母数字开头时前面空一格,不和「查到」「执行」粘在一起。"""
    shown = "、".join(names[:MAX_NAMED]) + ("等 %d 项" % len(names) if len(names) > MAX_NAMED else "")
    return " " + shown if shown[:1].isascii() and shown[:1].isalnum() else shown


def _usage_line(gaps: Sequence[Gap]) -> str:
    details = list(dict.fromkeys(g.detail for g in gaps if g.detail))
    return USAGE_LINE % (_named([g.label or g.name for g in gaps]), "（%s）" % "；".join(details) if details else "")


def items(gaps: Sequence[Gap]) -> List[str]:
    """「待人工确认」里的调用缺口:失败按类型各一条(参数不全、超时、被拒 / 未开通,认不出类型的照旧合成一条
    权限核对),没执行的按补查办法各一条。"""
    failed = [g for g in gaps if g.kind == FAILED]
    out: List[str] = []
    for reason in dict.fromkeys(g.reason for g in failed):
        group = [g for g in failed if g.reason == reason]
        names = _named([g.label or g.name for g in group])
        out.append(_usage_line(group) if reason == USAGE else TIMEOUT_LINE % names if reason == TIMEOUT
                   else DENIED_LINE % names if reason == DENIED else FAILED_LINE % names)
    for hint in dict.fromkeys(g.hint for g in gaps if g.kind == NOT_RUN):
        names = [g.label or g.name for g in gaps if g.kind == NOT_RUN and g.hint == hint]
        out.append(NOT_RUN_LINE % (_named(names), hint))
    return out


def status_lines(calls: Optional[Records], human: Sequence[str] = ()) -> List[str]:
    """巡检状态里的调用记录一句与处置后复验一句;没核对过(老调用方)为空。"""
    if calls is None:
        return []
    out = [NORMAL_LINE + (NORMAL_HUMAN if human else "")] if calls.normal else []
    if calls.after:
        out.append(AFTER_LINE % "；".join(calls.after))
    return out
