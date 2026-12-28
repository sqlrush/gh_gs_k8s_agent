"""巡检里 render 的帮助与最小判断样例(inspect.py render --help 用;技能说明里的样例与这里一致)。

**为什么单独写。** render 转交诊断脚本,诊断的 --help 只讲根因类状态,不讲巡检常用的 healthy / issues_found 与健康问题
的字段。模型看不懂就去读源码反推格式,步数耗尽也走不到收尾。这里用几行说清字段,给三份最小样例,并把模型引回
check 输出末尾预填好的提交块 —— 那份已按台账填好编号、在本地过了证据门,照抄比自己拼可靠。
"""
from __future__ import annotations

import json
from typing import Mapping

SAMPLES: Mapping[str, dict] = {
    "健康（没有要报的问题）": {"status": "healthy"},
    "有问题（日检的健康发现）": {"status": "issues_found", "health_issues": [{
        "severity": "P1", "title": "归档落后量：173.8G",
        "impact": "实例 实测 归档落后量 = 173.8G（健康检查发现 ARCHIVE_LAG，见 E21）",
        "action": "查归档目标端(存储空间、网络、归档命令的报错日志)为什么跟不上",
        "evidence_ids": ["E21"], "exemption_code": "ARCHIVE_LAG"}]},
    "告警核实（有实测、还确证不了）": {"status": "potential", "root_causes": [{
        "title": "自动备份在业务时段运行，主机 CPU 抬升", "primary_object": "自动备份策略",
        "evidence_ids": ["E5", "E17"], "missing": "把备份进程与主机 CPU 冲高直接连起来的实测"}], "actions": [],
        "data_interpretation": "主机 CPU 与库内 CPU：平台主机 CPU 约 96%，库内 CPU 约 33%（E17），多出的部分不在数据库里"},
}

HELP = """inspect.py render —— 提交本次巡检的判断（巡检档）

最省事的做法：照抄 check 输出末尾的提交块执行（判断已按台账预填好、在本地过了证据门，可只改措辞）。
不要读源码、不要先写文件：判断 JSON 直接写在命令后的 <<'JSON' 输入块里，最后一行单独写 JSON。

  python3 "$GSDB_SKILLS_DIR/gaussdb-inspect/scripts/inspect.py" render --session <句柄> --ledger <台账> --judgment=- <<'JSON'
  <判断 JSON，一行>
  JSON

第一次执行返回同行复核清单（退出码 3）：逐项自检后，在同一条命令里加 --peer-reviewed 重交同一份判断；
通过后脚本自动定级（finish）并给出状态注释，正文最后一行原样贴它。证据门退回时按退回项改，别的不动。

status 取值（巡检常用）：
  healthy       没有要报的问题。只写 {"status":"healthy"}；只有可留意、不用处理的发现时加 observations
                （每条 metric / value / note，最多 5 条）。必须有体检实测为证：台账里没有健康检查读数时
                render 拒收，先补 record -- gaussdb-health，补不上就交 inconclusive。
  issues_found  健康发现要报。health_issues 每条：severity（P0/P1/P2，申报；脚本按规则定最终级别）、title、impact、
                action（健康检查给的处置原话，或「复查……」）、evidence_ids（台账编号）、exemption_code（发现代码，如 ARCHIVE_LAG）。
  potential     有实测、还确证不了的根因（1–3 个）：有候选写 candidate_id，没有写 title、primary_object、evidence_ids；
                每个都写 missing（还差什么）。actions 可为 []；自拟处置每条写 text（做法正文）、root_cause_id、
                priority、owner（dba/app/ops/both）、risk_reason、rollback、verify。
  confirmed     已确证的根因：要有库内、库外两类实测来源（check 会提示缺哪类）。
  inconclusive  缺证：写 inconclusive 的 confirmed_so_far、missing_evidence、next_step。
结论涉及容易混淆的原因（锁与 CPU、主机 CPU 与库内 CPU 等）时，在 data_interpretation 里表态是哪一边、依据哪条编号。

最小样例：
"""


def text() -> str:
    lines = [HELP]
    for name, sample in SAMPLES.items():
        lines.append("  %s：\n  %s\n" % (name, json.dumps(sample, ensure_ascii=False, separators=(",", ":"))))
    return "\n".join(lines)


__all__ = ["HELP", "SAMPLES", "text"]
