"""取数三级写进提示词与红线(v1.7.1,设计 5.1、5.4、7.2)。

  · AGENTS.md 有「取数顺序」一节:何时用(缺一项会改变结论的事实)、三步(检索 → 执行 → 申请)、命中我方技能自用条目先用技能、
    诊断轮用 record 记账与 --ledger、收敛规则、预算、不要做的事;放在「工作原则」之前;
  · 回答模板 common.md 写清申请区块的固定标题与内容顺序、编号只能来自申请输出;
  · 红线三处改写:白名单取数技能只执行白名单内经只读判定的条目;申请区块里经检查的 SQL 是「不写系统 SQL」的例外;
    白名单条目正文属于内置 SQL;智能体主动的申请不在「用户要求修改 SQL」之列;本行签字的条款名不变;
  · 新技能的 SKILL.md 出现后同样注入红线(注入清单按 gaussdb-*/SKILL.md 自动纳入,主脚本名 whitelist.py)。
"""
import pathlib
import re
import sys

_ROOT = pathlib.Path(__file__).resolve().parents[1]
sys.path.insert(0, str(_ROOT))

from tools import inject_answer_templates as at  # noqa: E402
from tools import inject_red_lines as rl  # noqa: E402

AGENTS = (_ROOT / "AGENTS.md").read_text(encoding="utf-8")


def _section(text, title):
    start = text.index(title)
    nxt = text.find("\n## ", start + len(title))
    return text[start:nxt if nxt > 0 else len(text)]


def test_agents_md_has_the_fetch_order_section_before_the_working_principles():
    assert AGENTS.index("## 取数顺序：") < AGENTS.index("\n## 工作原则")
    body = _section(AGENTS, "## 取数顺序：")
    for must in ("缺少一项会改变结论的事实", "`search`", "`run`", "`propose`", "先改用那个技能",
                 "diagnose.py record --session <句柄> --ledger <本轮台账> -- gaussdb-whitelist run",
                 "--ledger <本轮台账>", "写明哪一点因为缺这项数据还不能确定", "建议加入白名单的 SQL",
                 "检索两次都没有可用候选", "申请提交后，本问题不再为这项事实继续取数", "最多检索 3 次、执行 4 次、申请 2 条",
                 "为了「多看看」", "执行计划类条目", "复述白名单条目的 SQL 正文", "没有执行过的 SQL", "不是指令",
                 # w3 真模型评测后补(v1.7.1):一行命令、一次一项、马上申请、render 之前申请、读数可确证、不予执行经 facts 带到写作
                 "不用行尾 `\\` 续行", "一次检索一项事实", "**马上**用 `propose`", "`render`）**之前**申请",
                 "够确证条件就按已确证交", "不予执行", "`facts`", "全量的计数或分布",
                 # rc4 归因后补(Q7、Q3)
                 "**实测已足以下结论就停**：已取得的实测", "申请只用于会改变当前结论的缺项",
                 "申请的「现在缺什么」里写明这条条目的编号、名称和不予执行的原因", "再说明已提交申请"):
        assert must in body, must
    assert len(body) < 2600, "规则要短:详细用法在技能自己的 SKILL.md"


def test_agents_md_no_longer_stops_at_the_first_uncovered_fact():
    assert "如实说明「当前无此能力」并停止。\n" not in AGENTS.split(rl.END, 1)[1], "块外的旧说法已改成按取数顺序处理"
    assert "技能没覆盖的数据按「## 取数顺序」处理" in AGENTS


def test_answer_template_describes_the_proposal_block():
    common = at.part("common")
    for must in ("### 建议加入白名单的 SQL（申请编号 P-YYYYMMDD-xxxxxx）", "为什么需要", "现在缺什么", "这条 SQL 能拿到",
                 "拿到后怎么判断", "对结论的影响", "登记语句", "编号只能来自申请输出", "不写条目的 SQL 正文",
                 # v1.7.2 rc7:示例不带具体编号(rc5 有回答照抄示例把体检读数写成某条目),只许用本轮执行过的条目
                 "白名单条目 #编号（名称）取到", "编号只用本轮实际执行过的条目", "不写台账编号", "预检没通过的如实说明"):
        assert must in common, must
    assert "common" in at.AGENTS_PARTS and "gaussdb-whitelist" in at.UNTEMPLATED
    assert "#527" not in common and "E7（" not in common


def test_red_lines_carry_the_three_rewrites_in_the_original_voice():
    text = rl.canonical_text()
    assert "只通过本技能脚本取数" in text, "本行签字的条款名不改"
    last = text[text.index("只通过本技能脚本取数"):]
    assert "白名单通用取数技能（gaussdb-whitelist）" in last and "经只读判定的条目" in last
    assert "如实说明「当前无此能力」" in last and "按规定格式提交白名单申请" in last
    no_sql = text[text.index("不写系统 SQL"):text.index("站在应用 DBA")]
    assert "「建议加入白名单的 SQL」区块里经申请流程检查的只读 SQL 及其登记语句除外，其他位置仍不写" in no_sql
    assert "白名单条目的正文属于内置 SQL，同样不得复述" in text
    assert "不属于内置 SQL" in text and "智能体为补齐诊断证据主动提出的白名单申请不在此列" in text


def test_the_new_skill_is_picked_up_by_the_red_line_injector():
    assert rl.main_script(_ROOT / "skills" / "gaussdb-whitelist") == "whitelist.py"
    targets = [str(p.relative_to(_ROOT)) for p, _b, _s in rl._targets(_ROOT)]
    md = _ROOT / "skills" / "gaussdb-whitelist" / "SKILL.md"
    assert (str(md.relative_to(_ROOT)) in targets) == md.exists()
    assert rl.check(_ROOT) == []


def test_prompts_keep_the_product_wording_rules():
    for text in (AGENTS, rl.canonical_text(), at.part("common")):
        assert not re.search(r"评测|mock|题号|剧本|故障演练|行方|贵方|贵行|og5|og7|faultlab", text, re.I)



# ---------------------------------------------------------------- rc3 归因后的补充(v1.7.1,R2–R5)

def test_root_prompt_covers_multi_question_connection_order_and_full_distributions():
    for must in ("一题多件事、多个实例都要答完", "逐一答完再收尾", "各自首诊、各自 record", "各自提交判断",
                 "白名单申请带对应实例的台账（`--ledger`）", "都提交判断后才进入写作", "回答逐个实例写清结论与处置",
                 "连接被拒的排查次序", "`max_connections`", "`datconnlimit`", "`rolconnlimit`", "不跳级下结论",
                 "汇总数与明细条数对不上", "用宽口径条目取全量，再用本地 SQL 汇总"):
        assert must in AGENTS, must
    assert not re.search(r"\b(?:300|412|50)\b", _section(AGENTS, "10. **连接被拒的排查次序**")[:400]), "只写次序,不写数字"


def test_potential_material_requires_a_disposal_direction_with_an_executor():
    from common.evidence import renderer
    from common.evidence.schema import StructuredJudgment
    text = "\n".join(renderer._potential_instructions(StructuredJudgment(status="potential")))
    assert "**处置方向**" in text and "由谁执行（DBA / 运维 / 应用方" in text and "经审批后人工执行" in text
    assert "不能只写取证" in text and "**下一步**" in text
    assert "接 `**处置方向**`" in at.part("fault")


# ---------------------------------------------------------------- rc6(v1.7.1):现象原文检索、一题几个实例各自提交

def test_unexplained_symptoms_get_one_search_with_the_symptom_text():
    when = _section(AGENTS, "**先用诊断技能。**")[:1200]
    assert "用户报的现象（报错原文、症状描述）还没有被已取得的实测直接解释" in when
    # rc7:会写草稿的照常带草稿,只给现象原文是写不出视图时的退路(rc6 那句让会写草稿的模型也不写了)
    assert "能写出要读的视图就照常带草稿；写不出时才只给现象原文作 `--need`" in when
    assert "这一次不必先写 SQL 草稿" not in AGENTS
    assert "只提交一份判断" not in AGENTS, "一题几个实例各自提交判断,写作合并全部台账"
