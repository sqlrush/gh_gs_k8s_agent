"""写作素材证据行里的英文维度名换成中文简称(common/evidence/dim_names.py,v1.7.2 rc8):

  · 简称与 gaussdb-health model.py 的 DIM_LABELS、gaussdb-vacuum rules.py 的 DIMENSION 一一对上(技能改了名字这里失败);
  · 挨着中文或后面跟「概况」的换,英文句子里的不动;「主机 Host CPU」只换后半;连接概况的标题行换成中文;
  · 只换名字,数字一个不动;
  · 只在 renderer 的证据行里换:台账摘要(技能输出、record 回执)本身一字不动。
"""
import ast
import pathlib
import re
import sys

_ROOT = pathlib.Path(__file__).resolve().parents[1]
sys.path.insert(0, str(_ROOT))

from common.evidence import dim_names, renderer  # noqa: E402
from common.evidence.ledger import EvidenceItem  # noqa: E402

_SKILLS = _ROOT / "skills"
_NUMBER = re.compile(r"\d+(?:\.\d+)?")


def _constants(path):
    """模块顶层的字符串常量与 DIM_LABELS(键是常量名)。"""
    tree = ast.parse(path.read_text(encoding="utf-8"))
    names, labels = {}, {}
    for node in tree.body:
        if not isinstance(node, ast.Assign) or not isinstance(node.targets[0], ast.Name):
            continue
        target = node.targets[0].id
        if isinstance(node.value, ast.Constant) and isinstance(node.value.value, str):
            names[target] = node.value.value
        if target == "DIM_LABELS":
            labels = {k.id: v.value for k, v in zip(node.value.keys, node.value.values)}
    return names, labels


def test_labels_match_the_health_and_vacuum_skills():
    names, labels = _constants(_SKILLS / "gaussdb-health" / "scripts" / "model.py")
    health = {names[key]: label for key, label in labels.items()}
    vacuum, _ = _constants(_SKILLS / "gaussdb-vacuum" / "scripts" / "rules.py")
    assert dim_names.LABELS == {**health, vacuum["DIMENSION"]: "死元组"}
    collectors = (_SKILLS / "gaussdb-health" / "scripts" / "collectors.py").read_text(encoding="utf-8")
    assert "active {active}、idle {idle}、IIT {iit}" in collectors       # 连接概况标题行的写法


def test_dimension_names_next_to_chinese_become_labels_and_numbers_stay():
    cases = [
        ("Overview 概况：命中率 96.8%、连接 410/1000、未在恢复", "概览：命中率 96.8%、连接 410/1000、未在恢复"),
        ("Long & Idle Transactions 概况：最长 95 秒", "长事务与空闲事务概况：最长 95 秒"),
        ("此刻，Idle-in-Transaction by Statement：order-svc 的 会话数 = 12",
         "此刻，事务中空闲（按语句）：order-svc 的 会话数 = 12"),
        ("体检 Dead Tuples 检查：t_order 死元组 2.1 万", "体检死元组检查：t_order 死元组 2.1 万"),
        ("主机 Host CPU 使用率 93%", "主机 CPU 使用率 93%"),
        ("Connections 概况：共 410：active 42、idle 360、IIT 8", "连接概况：共 410：活跃 42、空闲 360、事务中空闲 8"),
        ("其中 active 42、idle 360、IIT 8", "其中活跃 42、空闲 360、事务中空闲 8"),
        ("Checkpoint / WAL / Archiving：归档正常", "Checkpoint/WAL/归档：归档正常"),
    ]
    for text, want in cases:
        got = dim_names.plain(text)
        assert got == want, (text, got)
        assert _NUMBER.findall(got) == _NUMBER.findall(text), text


def test_english_sentences_and_unrelated_words_are_kept():
    for text in ("Checked Overview and Wait Events first.", "Connections pool size 20", "Dead Tuples-like", "", "无维度名的一行"):
        assert dim_names.plain(text) == text


def test_only_the_evidence_lines_in_the_material_change():
    summary = "此刻，Overview 概况：命中率 96.8%、连接 410/1000"
    item = EvidenceItem(id="E3", source="record:gaussdb-health", summary=summary, value=96.8, ts="10:00:00")
    lines = renderer._format_evidence_detail(["E3"], {"E3": item})
    assert lines and lines[0].startswith("  - E3：此刻，概览：命中率 96.8%、连接 410/1000"), lines
    assert "Overview" not in "\n".join(lines)
    assert item.summary == summary                    # 台账摘要本身不动
