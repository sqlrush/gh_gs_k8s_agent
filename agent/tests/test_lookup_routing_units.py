"""只问此刻状态、数量、名单或排行的问题不走首诊（v1.7.7 第 16 轮修复）。

现场：第 15 轮 h-v177-quality15-diagnosis/H-V174-08（5Yx9UaP、7jRFXP6、geE7JNZ），B0 通过，1.7.7 回退。
- 题目只问「会话 42 现在还在吗？占了多少内存，能看到跑的是什么 SQL 吗？」，不问原因，也不要处置；
- 「首诊命令自带登录，首轮只加载诊断技能」之后，根提示词只写了「排查故障时第一步只加载 gaussdb-diagnose」，
  没说清查询题不算排查故障，模型就走了首诊 → record → render；
- 写作素材按「潜在根因」组织，只带判断引用的那几条读数，实例动态内存 6.00 / 8.00 GB 丢了；
  回答写成了「已确认高内存集中在会话 42」，还附了结束会话的处置；兜底那次漏了峰值 896 MB，门槛没过。
- B0（1.7.6）同一题加载登录与 gaussdb-memanalyze，登录后跑一次 snapshot 直接作答，两位评委都判过。
  B0 里 V174-01、02、03、07、10、12 这类查询题也都是直接用专项技能，没走首诊。

改法：根提示词与 gaussdb-diagnose 写明，只问此刻的状态、数量、名单或排行、不问原因也不要处置的，
直接登录、用专项技能取数作答；问了原因或处置的才算排查故障；问昨天或某个历史时段的照常首诊（V174-05、06 在 B0 就是这样过的）。
"""
import pathlib

AGENT = pathlib.Path(__file__).resolve().parents[1]
AGENTS = AGENT / "AGENTS.md"
DIAGNOSE = AGENT / "skills" / "gaussdb-diagnose" / "SKILL.md"
LOOKUP = "只问此刻的状态、数量、名单或排行"
NOT_DIAGNOSIS = "不问原因也不要处置时，不走首诊"


def _paragraph(path: pathlib.Path, needle: str) -> str:
    return next(p for p in path.read_text(encoding="utf-8").split("\n\n") if needle in p)


def test_root_prompt_sends_state_lookups_straight_to_the_specialist_skill():
    text = _paragraph(AGENTS, LOOKUP)
    assert NOT_DIAGNOSIS in text, text
    assert "加载 `gaussdb-login` 与对应的专项技能" in text and "用专项技能取数" in text
    assert "问昨天或某个历史时段的照常首诊" in text, "历史时段的长事务题（V174-05、06）照旧交给首诊"
    assert "问了原因或处置的是排查故障" in text


def test_root_prompt_names_fault_triage_by_cause_or_action():
    assert "排查故障（问原因、要处置）时第一步只加载 `gaussdb-diagnose`" in AGENTS.read_text(encoding="utf-8")


def test_diagnose_skill_carries_the_same_exception():
    text = _paragraph(DIAGNOSE, LOOKUP)
    assert NOT_DIAGNOSIS in text and "用对应的专项技能取数直接回答" in text, text
    assert "问昨天或某个历史时段的照常首诊" in text
