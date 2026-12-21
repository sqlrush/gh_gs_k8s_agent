"""Render the health evidence pack — port of internal/probe/health/report.go.

Fixed ## sections so the skill can parse the output deterministically.

sub_results（aggregate.SubSkillResult 列表，已按 --include/--exclude 过滤过
scope）驱动报告顶部两段固定小节：「本次未采集到的维度」「未纳入汇总的能力」。
**两段都判断 `.ok`，绝不判断 `len(.findings)`** —— ok=False 时 findings 必然
是空列表（aggregate.py 的契约），跟"确实没查出风险"的 ok=True 长得一样，
唯一能分辨的字段是 ok。见 tests/test_health_handover_units.py 里专门盯这条的
test_a_clean_sub_skill_is_not_confused_with_a_failed_one_by_list_length。

2026-12-01 v1.5.5 降噪(现场噪音报告 N1 / N3 / N10;一个经中间件全部失败的库,原先输出 17KB,
大半是同一段提示的 20 次重复):
  · 不可用的维度在自己的小节里只写「不可用」,原因统一在正文末「## 无法查询的部分」
    (common/limits.unavailable_section:同一原因只说一次,详情编号汇总在句末);
    Collection Notes 只列名字,不再重复原因;
  · 本地维度全部不可用、且没有一个子 skill 采集成功时,整份报告只剩实例级一句话(不出空的维度小节);
  · 知识库未接入时不出「本行知识库参照」小节(JSON 的 kb_refs 照旧,status.attached=false);
  · 复制、Checkpoint/WAL/归档这类环境维度正常时只在「## 环境说明」里出一行,有发现才展开整张表。
JSON(health_dict)只加字段(unavailable),现有字段不删不改名 —— 大盘读 latest.json。
"""
from __future__ import annotations

if __name__ == "__main__":  # 内部模块,不单独运行:说明该用哪个入口后退出(见 notentry.py)
    import notentry
    raise SystemExit(notentry.refuse(__file__))

import json

import aggregate
import render
from model import (
    DIM_CONCURRENCY, DIM_CONN, DIM_LOCKS, DIM_OVERVIEW, DIM_WIN_COVER, DIM_XACT,
    ENV_DIMS, HealthEvidence, dim_label,
)
from util import HINT_MARK

from common import limits
from common.reports import metric_text
from common.wl import cuthint
from common.grmp.hints import ITEM_SCOPE

UNAVAILABLE_TITLE = "无法查询的部分"
UNAVAILABLE_REF = "（原因见「%s」）" % UNAVAILABLE_TITLE
NOTHING_COLLECTED = "总体状态：无法判断（这次一项都没查到，原因见下）"
ENV_TITLE = "## 环境说明"


def _uncovered_section(*, compact: bool = False) -> str:
    if compact:
        names = "、".join(aggregate.NEEDS_TARGET)
        return (f"## 未纳入汇总的能力\n\n以下需指定目标对象的技能本次未纳入汇总（**不代表无问题**）：{names}。\n\n")
    out = "## 未纳入汇总的能力\n\n"
    out += ("以下 skill 需要用户指定 SQL / sql_id / 存储过程才能运行，health "
           "没有这类输入，本次未纳入汇总 —— **不代表这些方面没有问题，只是没有"
           "被检查**：\n\n")
    for skill in aggregate.NEEDS_TARGET:
        out += f"- {skill}\n"
    out += "\n"
    return out


def _missing_section(sub_results, no_sub_note: str = "") -> str:
    out = "## 本次未采集到的维度\n\n"
    failed = [r for r in sub_results if not r.ok]   # 只看 ok，不看 len(findings)
    if failed:
        for r in failed:
            out += f"- **{r.skill}**：{r.error}\n"
        out += ("\n以上维度**不是没有风险，是没有查到** —— 请单独运行对应 skill "
               "复核，不要把这次报告当成这些维度已经确认健康。\n\n")
    elif sub_results:
        names = "、".join(r.skill for r in sub_results)
        out += f"无：本次纳入的子 skill（{names}）全部采集成功。\n\n"
    elif no_sub_note:
        out += no_sub_note + "\n\n"     # 调用方知道为什么没跑(如时段体检回看过去),说真实原因
    else:
        out += ("本次没有子 skill 纳入范围（--include/--exclude 排除了全部"
               "锁/等待/膨胀相关维度，或调用方未提供 sub_results）。\n\n")
    return out


def kb_section(findings) -> tuple:
    """「本行知识库参照」:按每条 finding 查本行知识库 → (markdown 小节, JSON)。

    脚本层接入而不是靠提示词——模型是在已经看到本行先例的前提下作答的,"有没有看到"可以断言。
    知识库不存在 / 没配 / 连不上 / 没装 common/kb(旧安装):markdown 是空串,整节不出(2026-12-01 v1.5.5 N3,
    口径与 common/kbsection.py 一致),JSON 照旧 status.attached=false + 原因。不许让健康检查因为知识库炸掉。
    """
    try:
        from common.kb import query as kbquery
        from common.kbsection import current_alias, report_text
    except ImportError as exc:
        return "", {"status": {"attached": False, "reason": f"common/kb 未安装:{exc}"}, "items": []}
    text, d = kbquery.section_for(list(findings), alias=current_alias())
    return report_text(text, d), d


# ---------------------------------------------------------------- 无法查询的部分(同因合并)

def _merged_reason(note: str) -> str:
    """单个维度的降级说明 → 合并成一句时用的原因:原文与提示接成一句,去掉单项口吻的
    「这一项无法查询,不影响其余部分。」—— 多项合并后说「这一项」不通,全部查不了时说「不影响其余部分」自相矛盾。
    详情编号留着,由 limits.unavailable_section 汇总到句末。"""
    head, sep, hint = (note or "").partition(HINT_MARK)
    if not sep:
        return head
    if hint.startswith(ITEM_SCOPE):
        hint = hint[len(ITEM_SCOPE):]
    return head.rstrip("。") + "。" + hint


def _sub_reason(error: str, local_reasons) -> str:
    """子 skill 的失败原因。子进程只带回 stderr 首行的原文(aggregate 只取首行);与本地维度同一原因时,
    本地那条多了提示与详情编号 —— 认作同一原因,才能合并成一句。"""
    text = (error or "").strip()
    if text.lower().startswith("error:"):
        text = text[len("error:"):].strip()
    lead = text.rstrip("。") + "。"
    same = next((r for r in local_reasons if text and (r == text or r.startswith(lead))), None)
    return same or text


def unavailable_items(ev: HealthEvidence, sub_results=()) -> tuple:
    """([(本地维度中文名, 原因)], [(子 skill 名, 原因)])。"""
    local = [(dim_label(d.dimension), _merged_reason(d.note)) for d in ev.dims if not d.available]
    reasons = [r for _, r in local]
    subs = [(r.skill, _sub_reason(r.error, reasons)) for r in sub_results if not r.ok]
    return local, subs


def nothing_collected(ev: HealthEvidence, sub_results=()) -> bool:
    """本地维度全部不可用,而且没有一个子 skill 采集成功 —— 这次一项都没查到。"""
    return bool(ev.dims) and all(not d.available for d in ev.dims) and not any(r.ok for r in sub_results)


def _block(text: str) -> str:
    """limits 给的小节以空行开头;这里统一成「标题顶格、末尾空一行」,与其余小节接得上。"""
    return (text.lstrip("\n") + "\n") if text else ""


def _unavailable_dict(ev: HealthEvidence, sub_results=()) -> dict:
    local, subs = unavailable_items(ev, sub_results)
    items = ([{"part": p, "kind": "dimension", "reason": r} for p, r in local]
             + [{"part": p, "kind": "sub_skill", "reason": r} for p, r in subs])
    return {"count": len(items), "total": len(ev.dims) + len(list(sub_results)),
            "nothing_collected": nothing_collected(ev, sub_results), "items": items}


# ---------------------------------------------------------------- JSON

def health_dict(ev: HealthEvidence, sub_results=()) -> dict:
    """JSON 形态。--format json 打它,存档也存它 —— 大盘读的就是这个形状,一份定义。
    只加字段不删:unavailable 是 2026-12-01 v1.5.5 加的(查不了的部分与原因,文字输出里合并成一句的那份明细)。"""
    d = ev.to_dict()
    d["sub_skills"] = [{"skill": r.skill, "ok": r.ok, "error": r.error}
                       for r in sub_results]
    d["uncovered_capabilities"] = list(aggregate.NEEDS_TARGET)
    d["kb_refs"] = kb_section(ev.findings)[1]
    d["unavailable"] = _unavailable_dict(ev, sub_results)
    idle = _idle_transaction_context(ev, sub_results)
    if idle:
        d["idle_transaction_context"] = idle
    return d


def render_health_json(ev: HealthEvidence, sub_results=()) -> str:
    return json.dumps(health_dict(ev, sub_results=sub_results), ensure_ascii=False, indent=2)


# ---------------------------------------------------------------- 文字

def _evidence_with_source(f) -> str:
    """子 skill 产的 finding 带着 skill 来源——混进主表后要让人知道详情去哪查。
    本地 8 个维度产的 finding 没有 skill（空串），不安一个假来源。"""
    if f.skill:
        return f"{f.evidence}（详见 {f.skill}）"
    return f.evidence


def _title(ev: HealthEvidence) -> str:
    out = (f"# Health Evidence — {ev.conn} ({ev.target})\n\n" if ev.target
           else f"# Health Evidence — {ev.conn}\n\n")
    # 检查时间(2026-12-01 v1.5.5):健康的库简短作答时要说清「什么时候查的」(试跑发现)
    if ev.checked_at:
        clock = f"（{ev.checked_clock}）" if getattr(ev, "checked_clock", "") else ""
        out = out.rstrip("\n") + f"\n检查时间：{ev.checked_at}{clock}\n\n"
    # 容器里每个 Pod 一个人(GSDB_USER_ID 由平台注入):报告抬头写明执行人,审计落到人。
    # 单机沙箱没有这个变量,这一行不出现,报告形状不变。
    from common.audit import actor_id
    if actor_id():
        out = out.rstrip("\n") + f"\n执行人：{actor_id()}\n\n"
    return out


def _quiet_env(d) -> bool:
    """环境类维度,取到了、没有发现 —— 文字只出一行(N10)。"""
    return d.dimension in ENV_DIMS and d.available and not d.findings


# 不可用维度的抬头若是这几个短状态词,小节里照写它(时段体检的「回看不了」与「查不了」是两回事);
# 其余一律写「不可用」—— degraded() 的抬头是「不可用:<整段原因>」,原因只在「无法查询的部分」说一次
_UNAVAILABLE_WORDS = ("回看不了",)


def _compact_dim_detail(d) -> str:
    """干净维度在 compact 模式下保留精确数字与关键明细，省去冗余表格框架。"""
    extras: list[str] = []
    if d.dimension == DIM_OVERVIEW and d.headers and d.rows and d.headers[0] == "cache_hit%":
        extras.append(f"精确缓存命中率 {d.rows[0][0]}%")
    elif d.dimension == DIM_CONN:
        for row in d.rows:
            if len(row) >= 2 and str(row[0]).startswith("线程池"):
                extras.append(f"{row[0]}：{row[1]}")
    elif d.dimension == DIM_CONCURRENCY:
        for row in d.rows:
            if len(row) >= 2 and any(k in str(row[0]) for k in ("commit/rollback", "距上次", "判定")):
                extras.append(f"{row[0]} {row[1]}")
    elif d.rows:
        extras.append(f"共 {len(d.rows)} 项均在阈值内")
    head = metric_text(d.headline) if d.headline else "正常"
    return f"{head}（{'；'.join(extras)}）" if extras else head


def _dim_text(d, *, compact: bool = False) -> str:
    if _quiet_env(d):
        return ""                       # 在「环境说明」里一行带过
    out = f"## {d.dimension}\n\n"
    if not d.available:
        word = d.headline if d.headline in _UNAVAILABLE_WORDS else "不可用"
        return out + "> " + word + UNAVAILABLE_REF + "\n\n"
    if compact and not d.findings:
        return out + f"{_compact_dim_detail(d)}\n\n" + _cut_line(d)
    if d.headline:
        out += f"{metric_text(d.headline)}\n\n"
    if d.headers and d.rows:
        out += render.table(d.headers, d.rows) + "\n"
    return out + _cut_line(d)


def _cut_line(d) -> str:
    """明细只列了前几条、汇总数更大时的一句说明(措辞统一在 common/wl/cuthint.py);没有截断时空串。"""
    text = cuthint.note_of(getattr(d, "cut", None))
    return f"{text}\n\n" if text else ""


def _env_section(dims) -> str:
    """正常的环境维度各一行;再加各维度带出的环境事实(如保留位置无效、不保留 WAL 的复制槽,
    2026-12-01 v1.5.5)—— 后者不论那一维有没有发现都出,它们本身不是风险,不进发现表。"""
    lines = [f"- {dim_label(d.dimension)}：{d.brief or d.headline}" for d in dims if _quiet_env(d)]
    lines += [f"- {n}" for d in dims if d.available for n in d.env_notes]
    return (ENV_TITLE + "\n\n" + "\n".join(lines) + "\n\n") if lines else ""


def _findings_section(findings, exempted=()) -> str:
    out = "## Deterministic Findings\n\n"
    if not findings:
        out += "无（所有维度未越阈值）。\n\n"
    else:
        rows = [[f.severity.label(), f.dimension, metric_text(f.metric), f.value,
                 f.threshold, metric_text(_evidence_with_source(f))] for f in findings]
        out += render.table(["严重度", "维度", "指标", "值", "阈值", "证据"], rows) + "\n"
    if exempted:
        parts = []
        for item in exempted:
            src = "共享豁免" if item.get("source") == "shared" else "本地豁免"
            reason = (" — " + item["reason"]) if item.get("reason") else ""
            parts.append("%s（来源：%s%s）" % (item.get("object", "*"), src, reason))
        out += "> 已按豁免清单静默 %d 项：%s\n\n" % (len(exempted), "；".join(parts))
    return out


def _collection_notes(dims, sub_results) -> str:
    """只列名字,原因不在这里重复(原因在「无法查询的部分」与「本次未采集到的维度」)。"""
    bad_dims = [d.dimension for d in dims if not d.available]
    bad_subs = [r.skill for r in sub_results if not r.ok]
    lines = []
    if bad_dims:
        lines.append("- 降级（不可用）的维度：%s%s" % ("、".join(bad_dims), UNAVAILABLE_REF))
    if bad_subs:
        lines.append("- 采集失败的子 skill：%s（原因见「本次未采集到的维度」）" % "、".join(bad_subs))
    return "## Collection Notes\n\n" + "\n".join(lines or ["- 全部维度采集成功。"]) + "\n"


def _idle_lock_coverage(ev, sub_results):
    live = next((r for r in sub_results if r.skill == "gaussdb-lockwait"), None)
    if live is None:
        lines = ["未纳入同期锁采集，当前阻塞关系未知。"]
    elif not live.ok:
        lines = ["同期锁采集失败，当前阻塞关系未知。"]
    elif not live.findings:
        lines = ["同期锁采集已完成，汇总未报告同期阻塞关系。"]
    else:
        lines = ["同期锁采样的发现按各自会话和对象解释。与空闲事务的关联须核对会话标识。"]
        lines.extend(f"{metric_text(f.metric)} {f.value}：{metric_text(f.evidence)}"
                     for f in live.findings if f in ev.findings)
    window = any(d.dimension == DIM_WIN_COVER for d in ev.dims)
    history = next((d for d in ev.dims if window and d.dimension == DIM_LOCKS), None)
    if history is None:
        lines.append("未提供故障时段的锁样本，此前卡顿的根因尚待核实。请按实际发生时段核对等待方、持锁方和冲突对象。")
    elif history.available:
        lines.append("时段锁采样：" + metric_text(history.headline))
    else:
        lines.append("该时段的阻塞关系尚无法确认。" + (history.note or history.headline))
    return lines


def _idle_transaction_context(ev, sub_results):
    idle = [f for f in ev.findings if f.dimension == DIM_XACT and f.code == "XACT_IDLE"]
    if not idle:
        return []
    queries = {f"pid {row[0]} {row[2]}": str(row[4]) for d in ev.dims if d.dimension == DIM_XACT and d.available
               for row in d.rows if len(row) >= 5 and row[2] == "idle in transaction"}
    lines = []
    for finding in idle:
        line = f"{finding.metric}，从进入空闲状态至采样经过 {finding.value}。"
        query = queries.get(finding.metric)
        if query:
            label = "最后语句可见片段（已截断）" if query.endswith("…") else "最后可见语句"
            line += f"{label}：{query}"
        lines.append(line)
    lines.extend(_idle_lock_coverage(ev, sub_results))
    lines.append("最后可见语句未记录执行结果和受影响行数，具体冲突行以同期锁样本为准。")
    lines.append("空闲事务仍未结束，后来的请求若与它持有的锁冲突便会等待。")
    lines.append("登录画像给出了已采到的超时参数，个别会话可能单独设置。")
    lines.append("先请应用负责人核对连接归属和这笔业务事务，决定提交或回滚，再复查空闲事务和阻塞链。只有应用侧无法处理、核实目标仍在阻塞、评估回滚影响并取得本次明确授权后，DBA 才可人工中断。")
    return lines


def _nothing_collected_text(ev: HealthEvidence, sub_results) -> str:
    """一项都没查到:只给实例级一句话,不出空的维度小节、空的发现表。"""
    local, subs = unavailable_items(ev, sub_results)
    items = local + subs
    return (NOTHING_COLLECTED + "\n\n" + _whitelist_section(ev)
            + limits.unavailable_section(items, total=len(items)).strip("\n") + "\n")


def _whitelist_section(ev: HealthEvidence) -> str:
    """白名单没对齐(v1.5.9):哪条脚本没登记 / 还是旧版本、属于哪份增量、最省事怎么对齐 —— 放在报告最前面,一眼看到。
    原先 12-03 现场只看得到「布尔列转换错误」,要模型去猜「请导入最新增量」。"""
    from common.grmp import stale
    section = stale.section(ev.whitelist)
    if section:
        section += "\n以上步骤只涵盖本次巡检命中的白名单项。登录清单如另有未登记项，第二部分还需补登记那些脚本。\n\n"
    return section


def render_health(
    ev: HealthEvidence,
    sub_results=(),
    no_sub_note: str = "",
    *,
    compact: bool = False,
    detail_file: str = "",
) -> str:
    out = _title(ev)
    if nothing_collected(ev, sub_results):
        return out + _nothing_collected_text(ev, sub_results)
    out += f"总体状态：{ev.overall.label()}\n\n"
    out += _whitelist_section(ev)
    # 顶部两段固定小节：先说清楚这次没查到什么、结构性覆盖不到什么，
    # 再进正文——不能让读者先看到一份干净的报告，才在最后发现漏了什么。
    out += _missing_section(sub_results, no_sub_note)
    out += _uncovered_section(compact=compact)
    # 第三段固定小节:本行知识库对每条发现怎么说(条款 / 相似案例 / 本行历史路径)。未接入时不出。
    # 放在维度正文之前——处置建议要以它为首选依据,不能让读者(模型)先看完通用分析再想起它。
    out += kb_section(ev.findings)[0]
    out += "".join(_dim_text(d, compact=compact) for d in ev.dims)
    out += _env_section(ev.dims)
    out += _block(limits.unavailable_section(unavailable_items(ev)[0]))
    out += _findings_section(ev.findings, exempted=getattr(ev, "exempted", ()))
    out += _collection_notes(ev.dims, sub_results)
    idle = _idle_transaction_context(ev, sub_results)
    if idle:
        out += "\n## 空闲事务的实测与处置\n\n" + "\n".join(idle) + "\n"
    if compact and detail_file:
        out += f"\n> 完整体检明细表已落盘：`{detail_file}`（需要查看完整表格可用 read 工具或加 `--full` 重跑）。\n"
    return out
