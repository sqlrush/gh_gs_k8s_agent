"""sqltune 报告里的几个小节:抬头、占位符替换、运行态计划、本行知识库参照。

从 sqltune.py 拆出(v1.6.1:入口文件超过 800 行)。sqltune.py 按原来的名字导回(_substitution_section、kb_section …):
报告由 sqltune.sqltune_report 按它自己模块里的名字调用,测试替换 sqltune 上的名字照样生效。
"""
from __future__ import annotations

if __name__ == "__main__":  # 内部模块,不单独运行:说明该用哪个入口后退出(见 notentry.py)
    import notentry
    raise SystemExit(notentry.refuse(__file__))

import bindcontrast
import render
import samplevals
import sqlidfind
import sqlinflight

SCHEMA_SOURCE_LABEL = {
    "catalog": "按表名在目录里唯一匹配推断",
    "catalog_picked": "同名表在多个 schema 下,按名字顺序选取;不对就加 --schema 指定",
    "statement_history": "statement_history 记录值",
    "user_name": "按执行账号 user_name 推测",
    "--schema": "用户指定",
}


def header(tr) -> str:
    """报告抬头:SQL_ID、来源、按文本找 id 的结果、schema 及其来源。

    search_path 切没切、补没补全表名只在证据包的执行计划后面说一次(evidence_report),这里不再重复。"""
    sb = ["# SQL Tune\n"]
    if tr.sql_id:
        sb.append(f"- SQL_ID: `{tr.sql_id}`")
        if tr.source:
            sb.append(f"- Source: `dbe_perf.{tr.source}`")
        sb += sqlidfind.header_lines(getattr(tr, "id_lookup", None))
    if tr.schema:
        label = SCHEMA_SOURCE_LABEL.get(getattr(tr, "schema_source", ""), "")
        sb.append(f"- Schema: `{tr.schema}`" + (f"（{label}）" if label else ""))
    if len(sb) > 1:
        sb.append("")
    return "\n".join(sb) + "\n"


def is_synthetic(sub) -> bool:
    return any(s.source not in samplevals.REAL_SOURCES for s in (getattr(sub, "substitutions", None) or ()))


def substitution_section(sub) -> str:
    """`## Placeholder Substitution` 小节;没有占位符时空串。"""
    if sub.placeholders <= 0:
        return ""
    # 小节名固定以 "## Placeholder Substitution" 开头(SKILL.md 按它取节),
    # 但**不能无条件自称合成值**:调用方全程用 --bind 传了真实值时,再劝
    # 一句"re-run with --bind"会让模型给真实结论硬加一条合成值免责,
    # 把已经可靠的倍数说弱。降级要说出口,没降级也别装。
    out = _substitution_banner(sub)
    rows = [[str(i + 1), s.token, s.value, s.source, samplevals.how_text(s), render.truncate(s.context, 60)]
            for i, s in enumerate(sub.substitutions)]
    out += render.table(["#", "Token", "Value", "Source", "取值依据", "Context"], rows) + "\n"
    # 换过值(Source = fallback)要说出口:那几个位置的类型是数据库报错告诉我们的,不是推断出来的
    for note in getattr(sub, "notes", ()) or ():
        out += "> " + note + "\n\n"
    return out


def _substitution_banner(sub) -> str:
    if not is_synthetic(sub) and any(s.source == "history" for s in sub.substitutions):
        return ("## Placeholder Substitution (real values from statement history)\n\n"
                "> 每个占位符都用了真实值：语句历史记下的绑定参数（track_stmt_parameter），或 `--bind` 给的值。"
                "**行数与选择率按这次执行的真实参数估**，不需要合成值的免责。\n\n")
    if is_synthetic(sub):
        return ("## Placeholder Substitution (synthetic values)\n\n"
                "> " + samplevals.SYNTHETIC_CAVEAT + "\n>\n"
                "> Placeholders have been replaced with synthetic values to generate "
                "an execution plan. **Plan shape is reliable; row counts and "
                "selectivity estimates are approximate.**\n"
                "> For precise analysis, re-run with `--bind` to supply real values.\n\n")
    return ("## Placeholder Substitution (real values from `--bind`)\n\n"
            "> Every placeholder was replaced with a real value supplied via "
            "`--bind`. **Row counts and selectivity reflect these actual "
            "parameters** — the approximate-value caveat does not apply "
            "to this report.\n\n")


def runtime_section(tr) -> str:
    """运行态计划紧跟估算计划:两者不一致时以运行态为准,这是 gs_get_explain 存在的全部意义。
    带绑定参数占位的计划与估算计划连接方式不同时,后面接一段通用计划与按取值规划之差的说明(bindcontrast.py,v1.7.3 rc8)。"""
    return _runtime_plan(tr) + bindcontrast.markdown(tr)


def _runtime_plan(tr) -> str:
    """getattr:别的测试用 SimpleNamespace 造 TuneResult 的替身,没有这三个字段也不能炸。"""
    plan = getattr(tr, "runtime_plan", "")
    note = getattr(tr, "runtime_note", "")
    if plan and sqlinflight.foreign(tr):
        return (f"\n## Runtime Plan (gs_get_explain, pid={getattr(tr, 'runtime_plan_pid', 0)})\n\n"
                "> **这份运行态计划不是这条语句的**:它扫的表和这条语句记下的计划对不上——按 sql_id 找到会话后,"
                "取计划时它多半已经在执行同一事务里的下一条语句。分析以上面的估算计划与 Plan Changes 为准,"
                "下面只作记录。\n\n" + render.code_block("", plan) + "\n")
    if plan:
        return (f"\n## Runtime Plan (gs_get_explain, pid={getattr(tr, 'runtime_plan_pid', 0)})\n\n"
                "> 内核返回的**运行态计划**:该会话此刻实际在走的计划,未执行该 SQL。"
                "与上面的 EXPLAIN 估算计划不同时,以运行态计划为准分析"
                "(估算计划受绑定值 / 统计信息 / 计划跳变影响)。\n\n" +
                render.code_block("", plan) + "\n")
    if note:
        return "\n## Runtime Plan\n\n> " + note + "\n"
    return ""


def kb_items(tr) -> list:
    """给知识库检索的「发现」:整条 SQL(涉及的表)一项 + 计划里的每条确定性发现各一项(纯函数)。"""
    from common.kb.query import SimpleFinding

    ev = tr.evidence
    tables = ", ".join(f"{t.schema}.{t.name}" if t.schema else t.name for t in ev.tables)
    sql_text = (tr.original_sql or ev.sql or "").strip().replace("\n", " ")
    items = [SimpleFinding(code="SQL", dimension="sqltune", metric="涉及对象", value=tables,
                           evidence=f"{tables} {sql_text[:200]}".strip())]
    for f in ev.findings:
        items.append(SimpleFinding(code=f"PLAN_{f.kind.upper()}", dimension="plan", metric=f.kind,
                                   value="", evidence=f"{f.detail} {tables}".strip(), severity=f.severity))
    return items


def kb_section(tr) -> tuple:
    """「本行知识库参照」小节 + JSON;知识库任何问题都降级,不影响调优报告。

    未接入时整节不出(2026-12-01 v1.5.5 降噪 N3:每份报告都带一句「知识库未接入」是噪音;
    未接入改由登录输出与部署自检各说一次),JSON 照旧给 status.attached=false 与原因。"""
    try:
        from common.kb import query as kbquery
        from common.kbsection import current_alias, report_text
    except ImportError as exc:
        return "", {"status": {"attached": False, "reason": f"common/kb 未安装:{exc}"}, "items": []}
    text, d = kbquery.section_for(kb_items(tr), alias=current_alias())
    return report_text(text, d), d
