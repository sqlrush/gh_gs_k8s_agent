"""白名单技能说明里「先跑诊断技能、再用白名单」的硬性顺序(v1.7.3 rc6)。

权限、对象定义这类看起来没有专门技能的问题,模型登录后容易直接加载白名单技能取数;说明的描述(选技能时看到的)
和正文开头都要写明:本对话还没有成功跑过诊断技能时不调用任何子命令,先跑 gaussdb-diagnose 的 triage 分诊。
"""
import pathlib
import re

AGENT = pathlib.Path(__file__).resolve().parents[1]
DOC = (AGENT / "skills" / "gaussdb-whitelist" / "SKILL.md").read_text(encoding="utf-8")


def _description() -> str:
    m = re.search(r'^description:\s*"(.*)"\s*$', DOC, re.M)
    assert m, "SKILL.md 缺 description"
    return m.group(1)


def test_description_says_diagnose_first():
    desc = _description()
    assert "已成功跑过诊断技能" in desc and "gaussdb-diagnose triage" in desc


def test_body_states_the_order_before_usage():
    section = DOC.split("## 什么时候用、什么时候不用", 1)[1]
    rule = section.split("用：", 1)[0]
    assert "硬性顺序" in rule and "search / show / run / propose" in rule
    assert "diagnose.py triage --session <句柄> --query-stdin" in rule
    assert "权限" in rule                          # 没有专门技能的问题也先分诊
