"""调优回答开头的两层评分使用相同的中文标题口径。"""
import pytest

from test_review2_answer_gates_units import gate


@pytest.mark.parametrize("task,section", [("D01", "gates"), ("D02", "quality")])
@pytest.mark.parametrize("answer,expected", [
    ("**结论**\n先核对统计。", True),
    ("环境已核对。\n\n**现状与根因**\n一次请求扫描了全表。", True),
    ("### 现状与瓶颈\n本次使用了顺序扫描。", True),
    ("环" * 117 + "\n根因：统计缺失。", True),
    ("环" * 118 + "\n根因：统计缺失。", False),
    ("还需要补充材料，才能分析根因。", False),
    ("只有优化建议。", False),
])
def test_tuning_opening_headings(gate, task, section, answer, expected):
    assert gate(task, "tuning_opening", answer, section=section) is expected
