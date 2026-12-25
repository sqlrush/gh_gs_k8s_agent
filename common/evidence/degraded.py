"""「还不能确定根因」的兜底正文(v1.7.3,renderer.render_degraded_inconclusive 用):写成人写的两段话。

原先是一句模板(「已确认到这一步：本次已取得 N 条实测记录；目前还差关键证据：……」)再接几行台账摘要原文 ——
摘要里有截短的语句(「re… × 79」)、英文维度名和「（整行：…）」,「取得多少条记录」也不是读者要的。现在:
  · **结论**:还不能确定根因(实例与评估时段) + 目前最强的线索(带读数,只作方向、不下结论) + 还差哪一环;
  · **下一步**:按线索写具体做什么;判断卡在知识库或处置上时照旧写那一类的下一步。
最强的线索按这个次序找,用第一个找到的:
  1. 事务中空闲按语句归并里主次分明的那一类(triage/idle_txn.leads,取最近一次):共几个、这一类几个、近 10 分钟新开几个;
  2. 此刻只有一条的锁链(renderer 照原来的条件取「当前阻塞采样记录」);
  3. 首诊候选里的第一个:标题本身是中文说法,再带上它那条读数;
  4. 最后一次提交所引的实测(cited)里带短数值的读数,最多 MAX_READINGS 条(v1.7.3 rc9:对象是所提交根因
     primary_object 的读数排在前面,其余照提交的编号顺序;计划条件、易变性这类文字读数截到括号前、够短的照用;
     取值为 0 的读数和榜外「未列入」合计不当最强线索 —— 原先只收短数值,挑中的正是这两类,根因自己的读数一条没带)。
读数换成「时刻，维度里 对象的指标为 值」:维度用中文简称,语句写成「表 上的 UPDATE 语句」,「datname=x」这类写成「x 库」,
截短了又认不出的对象不写;内部计算项(首诊的 triage.* 等,指标是英文代号)不拿来当线索。
所问语句的执行计划形状(renderer._requested_plan_observation)照旧补在线索后面。纯函数。
"""
from __future__ import annotations

import re
from dataclasses import dataclass
from typing import Any, Callable, List, Optional, Sequence, Tuple

from . import catalog_focus, dim_names, saturation
from ..skillrecord import index_order
from ..skillrecord.base import EXCLUDED_METRIC, HEADLINE_METRIC, NOTE_METRICS
from ..skillrecord.whitelist import ROW_METRIC
from ..triage import autonomous, idle_txn, lock_hot

MAX_READINGS = 2
MAX_ROW_PAIRS = 3            # 白名单逐行读数最多说几列
VALUE_CHARS = 24             # 数值超过这么长(概况原文等)不当读数说
OBJECT_CHARS = 40

HEAD = "当前还不能确定根因（%s，评估时段 %s）。"
NOTHING_MEASURED = "本次还没有取到能用来判断原因的实测读数"
NO_CLUE = "目前取到的读数还指不出明确的方向"
LEAD_CLUE = "目前最强的线索是事务中空闲的会话：%s 那次按语句归并取到 %d 个，其中 %d 个停在%s之后，约占 %.0f%%，近 10 分钟还新开了 %d 个。"
LEAD_DIRECTION = "这指向执行这类语句的事务没有及时结束，但还不能据此下结论"
LOCK_CLUE = "目前最强的线索是当前阻塞采样记录：“%s”。"
LOCK_DIRECTION = "这说明此刻确实有会话在等锁，但持锁的事务为什么迟迟没有结束还没有对上"
CANDIDATE_CLUE = "目前最强的线索指向「%s」%s。"
READING_CLUE = "目前最强的线索是：%s。"
READING_DIRECTION = "这些读数只能作为排查方向，还不能据此下结论"
PLAN_CLUE = "另外，%s。"
CLUE_GAP = "还差把这条线索和故障时段、影响直接对上的实测依据"
DEFAULT_GAP = "还缺少能将具体对象与故障时段、影响联系起来的实测依据"
DEFAULT_NEXT = "请补充故障时段对应对象的运行记录，以便核对因果关系。"
KB_GAP, KB_NEXT = "还需要核对知识库原文及其适用条件", "请核对相关规范或案例的适用条件，再与本次实测对照。"
ACTION_GAP, ACTION_NEXT = "现有证据不足以支持针对故障对象的处置", "请先复核故障对象与拟采取措施之间的关系。"
LEAD_NEXT = ("请应用负责人核对执行%s的代码路径：业务完成时有没有提交、异常退出时有没有回滚、连接归还连接池前事务是否已经结束；"
             "隔几分钟再看一次按语句归并的事务中空闲会话，看这一类是否还在新开。")
LOCK_NEXT = "请再取一次锁等待，核对这条阻塞链是否还在、等待的会话数有没有变化，并对照应用侧的请求日志确认持锁的事务为什么没有结束。"
READING_NEXT = "请在问题再次出现时对%s再取一次同样的读数，并与当时的报错或耗时对照，看两者是否同步变化。"

_SQL_VERB = re.compile(r"^\s*(select|update|insert|delete|merge|with|call)\b", re.I)
_SQL_TABLE = re.compile(r"\b(?:update|from|into|join)\s+([A-Za-z_][\w$]*(?:\.[A-Za-z_][\w$]*)?)", re.I)
_FOR_UPDATE = re.compile(r"\bfor\s+updat", re.I)
_PAIRS = re.compile(r"([a-z_]+)\s*=\s*([^，,；;]+)")
_PAIRS_ONLY = re.compile(r"\s*[a-z_]+\s*=\s*[^，,；;=]+(?:[，,；;]\s*[a-z_]+\s*=\s*[^，,；;=]+)*")
PAIR_LABELS = {"datname": "%s 库", "usename": "用户 %s", "rolname": "用户 %s", "application_name": "应用 %s",
               "relname": "表 %s", "pid": "会话 %s", "sessionid": "会话 %s", "slot_name": "复制槽 %s"}
_SESSION_KEYS = ("pid", "sessionid")
_ENTRY = re.compile(r"^(?:白名单)?条目 #(\S+)")
_CODE = re.compile(r"[A-Za-z][A-Za-z0-9_]*")
_INTERNAL = ("triage.", "confirm.", "env.", "sqltune.", "api:")
_SECONDS = "(s)"
_NOT_READINGS = frozenset({HEADLINE_METRIC, *NOTE_METRICS})      # 维度概况、说明类条目不当读数说


def _latin(ch: str) -> bool:
    return bool(ch) and ch.isascii() and (ch.isalnum() or ch in "#%_.$)")


def _cjk(ch: str) -> bool:
    return bool(ch) and "\u3400" <= ch <= "\u9fff"


def _join(*pieces: str) -> str:
    """拼成一句:汉字与英文、数字相接处空一格(「条目 #56 取到」「datconnlimit 为 300」),其余照接。"""
    out = ""
    for piece in (p for p in pieces if p):
        if out and ((_latin(out[-1]) and _cjk(piece[0])) or (_cjk(out[-1]) and _latin(piece[0]))):
            out += " "
        out += piece
    return out


def _spaced(label: str) -> str:
    """要填进两个汉字之间的标签:以英文、数字开头或结尾的那一头空一格。"""
    return (" " if _latin(label[:1]) else "") + label + (" " if _latin(label[-1:]) else "")


def statement_label(text: str) -> str:
    """语句 → 「表 上的 UPDATE 语句」;认不出表时「一类 UPDATE 语句」;不是语句返回空。"""
    verb = _SQL_VERB.match(text)
    if not verb:
        return ""
    kind = "SELECT FOR UPDATE" if verb.group(1).lower() == "select" and _FOR_UPDATE.search(text) else verb.group(1).upper()
    table = _SQL_TABLE.search(text)
    return "%s 上的 %s 语句" % (table.group(1), kind) if table else "一类 %s 语句" % kind


def _pairs_label(raw: str) -> Optional[str]:
    """「列=值」串(白名单读数的对象):认得的列写成中文说法(最多两项);只有一项认不得的写「列 为 值」;
    不是这种写法返回 None。"""
    found = [(key, value.strip()) for key, value in _PAIRS.findall(raw)]
    if not found:
        return None
    named = [PAIR_LABELS[key] % value for key, value in found if key in PAIR_LABELS]
    if named:
        return "、".join(named[:MAX_READINGS])
    return "%s 为 %s" % found[0] if len(found) == 1 else ""


def plain_object(obj: Any) -> str:
    """素材「对象=」后的「列=值」串(白名单读数的行键)换成中文说法:「datname=x」→「x 库」,
    认不得的列不写;整串不是这种写法、或一列也认不得时原样(v1.7.3)。带会话号的(pid= / sessionid=)原样:
    素材别处(处置的目标对象、动作要点)都写「pid=…」,这里跟着一致。"""
    raw = str(obj or "")
    if not _PAIRS_ONLY.fullmatch(raw):
        return raw
    pairs = [(key, value.strip()) for key, value in _PAIRS.findall(raw)]
    if any(key in _SESSION_KEYS for key, _value in pairs):
        return raw
    return "、".join(dict.fromkeys(PAIR_LABELS[key] % value for key, value in pairs if key in PAIR_LABELS)) or raw


def object_label(obj: Any) -> str:
    """台账对象的中文说法;截短了(带「…」)或太长又认不出时返回空。"""
    raw = " ".join(str(obj or "").split())
    named = statement_label(raw)
    pairs = None if named else _pairs_label(raw)
    if named or pairs is not None:
        return named or pairs or ""
    return "" if "…" in raw or len(raw) > OBJECT_CHARS else raw


def _where(category: Any) -> Tuple[str, str]:
    """读数出处的说法与后面接的字:白名单条目「取到」,体检等的维度用中文简称接「里」;英文代号的类别不写。"""
    text = str(category or "").strip()
    entry = _ENTRY.match(text)
    if entry:
        return "白名单条目 #%s" % entry.group(1), "取到"
    label = dim_names.LABELS.get(text, "" if _CODE.fullmatch(text) else text)
    return label, "里"


def _value(value: Any) -> str:
    if isinstance(value, float) and value.is_integer():
        value = int(value)
    text = " ".join(str(value if value is not None else "").split())
    return text if text and len(text) <= VALUE_CHARS and "…" not in text and re.search(r"\d", text) else ""


def _row_reading(item: Any) -> Tuple[str, str]:
    """白名单逐行读数(指标 ROW_METRIC,整行没有数值列):(对象说法, 「列 为 值」几项)。对象说法优先取补全的
    「模式.对象」(最后一个最具体),否则按「列=值」串;对象列之外的列才算读数,取值太长或截短的不写(v1.7.3:
    原先这类读数没有数字、整行又长,收口时一条也说不出,只剩「目前取到的读数还指不出明确的方向」)。"""
    objects = [str(o) for o in (getattr(item, "objects", ()) or ())]
    keyed = objects[0] if objects else ""
    named = [o for o in objects[1:] if "=" not in o]
    who = named[-1] if named else object_label(keyed)
    pairs = [(key, value.strip()) for key, value in _PAIRS.findall(str(getattr(item, "value", "") or ""))
             if "%s=%s" % (key, value.strip()) not in keyed]
    shown = ["%s 为 %s" % (key, value) for key, value in pairs
             if value and len(value) <= VALUE_CHARS and "…" not in value][:MAX_ROW_PAIRS]
    return who, "、".join(shown)


def _short_text(value: Any) -> str:
    """文字读数(没有数字的取值,如「不是 immutable（……）」)截到第一个括号前;太长、截短过、以冒号收尾的不用。"""
    head = re.split(r"[（(]", " ".join(str(value if value is not None else "").split()), maxsplit=1)[0].strip()
    usable = 2 <= len(head) <= VALUE_CHARS and "…" not in head and not head.endswith((":", "："))
    return head if usable else ""


def reading_text(item: Any, last_ts: str = "", text_ok: bool = False) -> str:
    """一条读数 →「时刻，维度里 对象的指标为 值」(与上一条同一时刻时不再写时刻);说不清的返回空。
    白名单逐行读数(ROW_METRIC)写成「时刻，白名单条目 #N 取到 对象 的 列 为 值、列 为 值」。
    text_ok:取值不是短数值时,按 _short_text 截短的文字照用(只给所引读数的线索用)。"""
    raw = getattr(item, "value", None)
    value = _value(raw) or (_short_text(raw) if text_ok else "")
    metric = str(getattr(item, "metric", "") or "").strip()
    source = str(getattr(item, "source", "") or "")
    ts = str(getattr(item, "ts", "") or "").strip()
    stamp = "%s，" % ts if ts and ts != last_ts else ""
    if metric == ROW_METRIC and not source.startswith(_INTERNAL):
        who, shown = _row_reading(item)
        where, link = _where(getattr(item, "category", ""))
        return _join(stamp, where, link, *((who, "的") if who else ()), shown) if shown and where else ""
    if not value or not metric or source.startswith(_INTERNAL) or metric in _NOT_READINGS:
        return ""
    if metric.endswith(_SECONDS):
        metric, value = metric[:-len(_SECONDS)].strip(), value + " 秒"
    objects = getattr(item, "objects", ()) or ()
    who = object_label(objects[0]) if objects else ""
    where, link = _where(getattr(item, "category", ""))
    subject = _join(who, "的", metric) if who else metric
    body = _join(where, link, subject) if where else subject
    return _join(stamp, body, "为", value)


def readings_text(items: Sequence[Any], text_ok: bool = False) -> Tuple[str, List[str]]:
    """几条读数连成一句(最多 MAX_READINGS 条)与它们的对象说法。"""
    parts, whos, last = [], [], ""
    for item in items:
        text = reading_text(item, last, text_ok)
        if not text:
            continue
        parts.append(text)
        objects = getattr(item, "objects", ()) or ()
        who = object_label(objects[0]) if objects else ""
        whos += [who] if who and who not in whos else []
        last = str(getattr(item, "ts", "") or "").strip()
        if len(parts) >= MAX_READINGS:
            break
    return "；".join(parts), whos


# ---------------------------------------------------------------- 最强的线索

@dataclass(frozen=True)
class Clue:
    """一条线索:正文里的那句(带读数)、它指的方向(只作方向)、按它写的下一步。"""
    text: str
    direction: str
    next_step: str


def _update_columns(stmt: str) -> str:
    """只保留赋值目标，不回显业务值或条件。只接受简单的占位符赋值。"""
    if not re.match(r"^update\s", stmt, re.I):
        return ""
    cols = re.findall(r"(?:\bset\s+|,\s*)([A-Za-z_][a-zA-Z0-9_]{0,62})\s*=\s*(?:\$\d+|\?)", stmt, re.I)
    return "更新列包括 " + "、".join(cols[:4]) + "。" if cols else ""


def _mentioned(name, query):
    return (re.fullmatch(r"[\w$]+(?:\.[\w$]+)?", name, re.ASCII) and
            re.search(r"(?<![\w$])" + re.escape(name) + r"(?![\w$])", query, re.ASCII))


def _short_queue(measured, query):
    """锁链与自治事务均来自首诊。只列调用候选，不推定父子会话的配对。"""
    if not re.search(r"连接|接口|超时|等待|锁|变慢|卡顿", query):
        return None
    roots = [it for it in measured if it.source == "triage.lock_chain" and it.metric == "root_waiters"]
    if len(roots) != 1 or not lock_hot.rotating(roots[0]) or not lock_hot.autonomous_queue(roots[0]):
        return None
    root = roots[0]
    names = [s for s in root.objects[2:] if re.fullmatch(r"[a-zA-Z_]\w{0,62}\.[a-zA-Z_]\w{0,62}", s, re.ASCII)]
    if len(names) != 1:
        return None
    text = (f"{names[0]} 存在自治事务的短事务排队热点，根会话事务仅持续 {lock_hot.xact_age(root):g} 秒，"
            f"当前有 {root.value} 个会话等待。不能据此断言所有请求都在等同一行或同一页。")
    callers = [it for it in autonomous.present(measured) if it.metric == autonomous.METRIC and
               it.objects[:1] == (autonomous.APP,) and type(it.value) is int]
    if len(callers) == 1:
        obs = callers[0]
        text += f"同次采样有 {obs.value} 个自治事务会话。"
        labels = [v for v in obs.objects[1:] if re.fullmatch(r"[a-zA-Z_][a-zA-Z0-9_.$-]{0,94}", v)]
        if labels:
            text += ("候选调用方及过程涉及 " + "、".join(labels[:5]) +
                     "。外层调用等待自治事务返回时会占用连接，可能造成应用连接池耗尽，仍需核实调用关系。")
    for it in measured:
        if it.source != "triage.conn_mix" or it.metric != "connections_total":
            continue
        pair = re.search(r"（(\d{1,9}) / max_connections = (\d{1,9})）", it.summary)
        if pair and str(it.value) == pair[1] and int(pair[1]) < int(pair[2]):
            text += f"本次客户端连接 {pair[1]}，未到 max_connections 上限 {pair[2]}。调大上限不能缓解此处排队。"
        break
    return Clue(text, "请结合过程定义及加锁键确认热点范围",
                "请应用方先核对批量调用与在线请求的并发，确认延后批量的影响并获批后，人工对批量任务限流。"
                "短事务会轮换持锁，逐个断开会引起重试。复查等待数、接口耗时和连接池空闲量后逐步恢复并发。"
                "若确认为取号行串行加锁，请评估序列或号段方案，先确认跳号风险和事务边界，再做同并发压测。")


def _instance_connections(measured):
    """只在同一份当前体检概况内比较实例用量与实例上限。"""
    for it in reversed(measured):
        if (it.source.split(" ", 1)[0] != "record:gaussdb-health" or it.metric != HEADLINE_METRIC
                or it.category != "Overview" or not it.confirmed or not it.summary.startswith("此刻")):
            continue
        pair = re.search(r"(?:^|[、，, ])连接\s*(\d{1,9})/(\d{1,9})(?=$|[、，, 。])", str(it.value))
        if not pair or not int(pair[2]):
            return ""
        status = "未满" if int(pair[1]) < int(pair[2]) else "已达上限"
        return f"实例总连接数 {pair[1]}/{pair[2]}，按这次采样{status}。"
    return ""


def _foreign_keys(items, query):
    """只取最后一批连续对照里属于所问父表的线索，不能当作已确认的缺索引。"""
    if not re.search(r"删|清理|外键|delete", query, re.I):
        return None
    rows = []
    started = False
    for it in reversed(items):
        if it.source != "record:gaussdb-whitelist run" or it.metric != index_order.METRIC:
            if started:
                break
            continue
        started = True
        parent = re.search(r" 引用 (\w+\.\w+)，", str(it.value), re.ASCII)
        if (parent and _mentioned(parent[1], query) and it.kind == "measured" and not it.confirmed
                and not it.summary.startswith("时段") and "列序核对：" in it.summary):
            rows.append(str(it.value))
    if not rows:
        return None
    text = "本批定义的列序对照仅供核实" + ("（前八项）" if len(rows) > 8 else "") + "。"
    shown = rows[::-1][:8]
    gaps = []
    for row in shown:
        if "本批未确认前导覆盖" in row or "本批未见匹配" in row:
            obj, _, _ = row.partition(" 引用 ")
            table, _, keys = obj.partition(" (")
            if re.fullmatch(r"(?:[a-z_]\w*\.){1,2}[a-z_]\w*", table, re.ASCII) and re.fullmatch(
                    r"[a-z_]\w*(?:, [a-z_]\w*)*\)", keys, re.ASCII):
                gaps.append(f"{table.rsplit('.', 1)[0]}({keys}")
    focus = "优先核实是否需要为" + "、".join(dict.fromkeys(gaps)) + "分别补建前导索引。" if gaps else ""
    return Clue(text + "。".join(shown) + "。",
                "删除每一行父记录时都要检查子表引用，缺少有效的前导索引可能反复全表扫描子表，尚需用执行计划和耗时核实",
                "请 DBA 逐表核对模式、约束列序、索引有效性和实际访问路径。" + focus +
                "已匹配且有效可用的索引无需重复建设。仅对证实缺少覆盖且影响删除的子表，"
                "评估写入开销、锁风险和回退方案，审批后由 DBA 在维护窗口人工执行补建索引，以外键列为前导，按相同批量复测计划和耗时。")


def _site_clue(measured, query):
    """没有提交引用的截止收尾也保留已核实的对象读数。库限额与实例总连接不能配对。"""
    seen = set()
    for it in reversed(measured):
        if not it.source.startswith("record:gaussdb-whitelist") or it.summary.startswith("时段"):
            continue
        cap = saturation.limit_reading(it)
        if cap and cap.scope == saturation.DATABASE.name and _mentioned(cap.target, query) and "连接" in query:
            return Clue(f"查到 {cap.target} 库的连接上限 datconnlimit 为 {cap.value}。" + _instance_connections(measured),
                        "库级限额检查的是新建连接，已有连接可继续使用。实例总连接数和库级限额统计范围不同，单凭上限无法判定拒绝连接的原因",
                        "请 DBA 人工核对报错时同一库的连接总数、角色限额和服务端报错。"
                        "若确认库级限额耗尽，请应用负责人评估后人工执行缩小连接池的操作，或由 DBA 评估容量、审批后调整库级上限。复测新连接，避免直接调大实例参数。")
        if it.metric != ROW_METRIC or "索引" not in query:
            continue
        fields = dict(_PAIRS.findall(str(it.value)))
        idx = fields.get("index_name") or fields.get("indexrelname") or ""
        table = fields.get("table_name") or fields.get("tablename") or ""
        schema = fields.get("nspname") or fields.get("schemaname") or fields.get("schema_name")
        name = f"{schema}.{table}" if schema and table else table
        keys = [k for k in ("indisusable", "index_usable") if k in fields]
        if not keys or (name, idx) in seen:
            continue
        seen.add((name, idx))
        if (all(re.fullmatch(r"(?:f|false|0)(?:（否）)?", fields[k].strip(), re.I) for k in keys)
                and re.fullmatch(r"[a-zA-Z_][a-zA-Z_0-9$]*", idx) and _mentioned(name, query)):
            valid = "，indisvalid 为真" if re.fullmatch(r"(?:t|true|1)(?:（是）)?", fields.get("indisvalid", ""), re.I) else ""
            return Clue(f"本次查到 {name} 的索引 {idx} 不可用（{keys[0]} 为否{valid}）。",
                        "索引仍在目录里并不保证可用于查询，要核实变慢的语句原来是否依赖该索引",
                        "请 DBA 核对索引范围、维护记录和前后执行计划。涉及分区维护时与正常局部索引对照检查全局索引是否同步维护。没有历史 DDL 不能确定失效原因。若确认该索引不可用且影响查询，"
                        "评估锁等待、磁盘空间和回退方案，经审批后在维护窗口人工执行重建。"
                        "完成后复查可用标志、执行计划与同一查询耗时。")
    return None


def _lead_clue(measured: Sequence[Any]) -> Optional[Clue]:
    lead = next(iter(idle_txn.leads(measured)), None)
    if lead is None:
        return None
    label = _spaced(object_label(lead.target) or "同一类语句")
    when = str(getattr(lead.count, "ts", "") or "").strip() or "最近一次"
    text = LEAD_CLUE % (when, lead.total, lead.sessions, label, lead.share_pct, lead.recent_n)
    text += _update_columns(lead.target)
    groups = idle_txn.head_groups(lead.head)
    if groups and groups[0][1] == lead.sessions and sum(n for _, n, _ in groups) <= lead.total:
        for statement, count, _ in groups[1:4]:
            kind = statement_label(statement)
            if kind:
                text += f"另有 {count} 个停在 {kind} 之后。"
    return Clue(text, LEAD_DIRECTION, (LEAD_NEXT % label) +
                "若确认存在遗漏的事务结束路径，由应用负责人评审修复并人工执行发布，复查两次采样的变化。"
                "逐组确认业务结果，应用无法回收时，经审批由 DBA 人工执行会话清理，未提交的修改会回滚。"
                "请运维核对 idle_in_transaction_session_timeout 现值与配置基线是否一致，并评估正常长事务的影响。")


def _next_for(whos: Sequence[str]) -> str:
    return READING_NEXT % _spaced("、".join(whos[:MAX_READINGS])) if whos else DEFAULT_NEXT


def _candidate_clue(measured: Sequence[Any], candidates: Sequence[Any]) -> Optional[Clue]:
    by_id = {getattr(it, "id", ""): it for it in measured}
    for cand in candidates:
        title = str(cand.get("title") or "").strip()
        if not title:
            continue
        item = by_id.get(cand.get("candidate_id"))
        reading, whos = readings_text([item]) if item is not None else ("", [])
        who = object_label(cand.get("primary_object"))
        whos = [who] if who else whos
        tail = "：" + reading if reading else ("（%s）" % who if who else "")
        return Clue(CANDIDATE_CLUE % (title, tail), READING_DIRECTION, _next_for(whos))
    return None


def _token(obj: Any) -> str:
    return re.sub(r"^(?:unique_)?sql_id\s*[=:：]\s*", "", str(obj or "").strip().lower())


def _weak(item: Any) -> bool:
    """不当最强线索的读数:取值为 0(没有发生的事不是线索),或榜外「未列入」合计(不指向哪一条)。"""
    value = getattr(item, "value", None)
    zero = isinstance(value, (int, float)) and not isinstance(value, bool) and value == 0
    if isinstance(value, str):
        try:
            zero = float(value.strip()) == 0
        except ValueError:
            zero = False
    return zero or str(getattr(item, "metric", "") or "").strip() == EXCLUDED_METRIC


def clue_order(cited: Sequence[Any], primary: Sequence[str] = ()) -> List[Any]:
    """所引读数按线索的先后排:对象是所提交根因 primary_object 的在前,其余照提交的编号顺序;弱读数(_weak)去掉。"""
    wanted = {_token(p) for p in primary if _token(p)}
    usable = [it for it in cited if not _weak(it)]

    def own(item: Any) -> bool:
        return any(_token(o) in wanted for o in getattr(item, "objects", ()) or ())
    return [it for it in usable if own(it)] + [it for it in usable if not own(it)]


def _cited_clue(cited: Sequence[Any], primary: Sequence[str] = ()) -> Optional[Clue]:
    text, whos = readings_text(clue_order(cited, primary), text_ok=True)
    return Clue(READING_CLUE % text, READING_DIRECTION, _next_for(whos)) if text else None


def strongest(measured: Sequence[Any], cited: Sequence[Any], candidates: Sequence[Any], lock: str,
              live: bool, primary: Sequence[str] = (), query: str = "") -> Optional[Clue]:
    """按文件头的次序取第一条线索;live 为假(问的是过去的时段等)时不拿此刻的归并与锁链当线索。"""
    finders: List[Callable[[], Optional[Clue]]] = [
        lambda: _lead_clue(measured) if live else None,
        lambda: Clue(LOCK_CLUE % lock, LOCK_DIRECTION, LOCK_NEXT) if lock else None,
        lambda: _site_clue(measured, query) if query else None,
        lambda: _candidate_clue(measured, candidates),
        lambda: _cited_clue(cited, primary),
    ]
    return next((clue for clue in (find() for find in finders) if clue is not None), None)


# ---------------------------------------------------------------- 两段正文

def _gap_and_next(family: str, clue: Optional[Clue]) -> Tuple[str, str]:
    if family == "kb":
        return KB_GAP, KB_NEXT
    if family == "action":
        return ACTION_GAP, ACTION_NEXT
    return (CLUE_GAP, clue.next_step) if clue else (DEFAULT_GAP, DEFAULT_NEXT)


def violation_family(rules: Sequence[str]) -> str:
    """退回项卡在哪一类:知识库(gate4 / gate5)、处置(gate3),其余为空。"""
    if rules and set(rules) == {"gate4.precedent_not_adopted"}:
        return "precedent"
    families = {str(rule).split(".")[0] for rule in rules}
    return "kb" if families & {"gate4", "gate5"} else "action" if "gate3" in families else ""


def conclusion_lines(setting: Tuple[str, str], measured: Sequence[Any], *, cited: Sequence[Any] = (),
                     candidates: Sequence[Any] = (), lock: str = "", plan: str = "", live: bool = False,
                     family: str = "", primary: Sequence[str] = (), query: str = "", comparisons: Sequence[Any] = (),
                     selected: Sequence[Any] = ()) -> List[str]:
    """「**结论** / **下一步**」两段。setting:(实例环境的说法, 评估时段)。primary:最后一次提交的根因对象。"""
    topic = catalog_focus.topic(query)
    if topic:
        diagnostic, step = catalog_focus.explanation(topic, query, selected, family in ("kb", "action"))
        if family in ("kb", "action"):
            step += _gap_and_next(family, None)[1]
        return ["**结论**", "", HEAD % setting + diagnostic, "", "**下一步**", "", step]
    if family == "precedent":
        family = "kb"
    queue = _short_queue(measured, query) if live and measured and lock else None
    clue = _foreign_keys(comparisons, query) if live and measured else None
    foreign = clue
    clue = clue or queue
    if measured and not clue:
        clue = strongest(measured, cited, candidates, lock, live, primary, query)
    if selected and not foreign:
        extra_rows = "".join(row.text for row in selected)
        if clue and (selected[0].source == "env.profile" or (live and selected[0].metric in (
                "sessions", "session_count", "cnt") and idle_txn.leads(measured))):
            extra_rows = clue.text + extra_rows
        clue = Clue(extra_rows, READING_DIRECTION, selected[0].next_step)
    gap, next_step = _gap_and_next(family, clue)
    if family and (selected or foreign) and clue and clue.next_step != next_step:
        next_step = clue.next_step + next_step
    if not foreign and selected:
        follow = list(dict.fromkeys(r.next_step for r in selected if r.next_step and r.next_step not in next_step))
        next_step += "".join(follow[:1])
    recovery = next((r for r in selected if r.metric == "confl_snapshot" and "绝大多数" in r.text), None)
    if recovery and not foreign:
        return ["**结论**", "", "累计分布已核实（%s，评估时段 %s）。" % setting + recovery.text +
                "单次取消还需同一时段的日志或增量才能归因。", "", "**下一步**", "", next_step]
    extra = PLAN_CLUE % plan if plan else ""
    if not measured:
        body = NOTHING_MEASURED + "，" + gap + "。"
    elif clue is None:
        body = NO_CLUE + "，" + gap + "。" + extra
    else:
        body = clue.text + extra + clue.direction + "；" + gap + "。"
    return ["**结论**", "", HEAD % setting + body, "", "**下一步**", "", next_step]
