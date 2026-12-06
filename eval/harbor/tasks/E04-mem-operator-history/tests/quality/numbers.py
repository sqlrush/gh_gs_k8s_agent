"""列统计里的 AVG_WIDTH 按字节计入本题的数字出处。"""
from collections import defaultdict
from pathlib import Path
import re
import sys

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import gsdb_rk
from gsdb_grounded_numbers import plain
from gsdb_number_sources import trajectory_observations
from gsdb_numeric_quality import audit_measurements
import rewardkit as rk


def column_widths(body):
    """只从带表名、列名的统计表取值，列的次序由实测表头决定。"""
    for table in re.finditer(r"(?m)(?:^[ \t]*\|[^\n]*\|[ \t]*(?:\n|$))+", body):
        rows = [re.split(r"(?<!\\)\|", line.strip()[1:-1]) for line in table[0].splitlines()]
        header = [cell.strip().upper() for cell in rows[0]]
        if not {"TABLE", "COLUMN", "AVG_WIDTH"} <= set(header):
            continue
        width = header.index("AVG_WIDTH")
        for row in rows[2:]:
            if len(row) == len(header) and re.fullmatch(r"[0-9]+", row[width].strip()):
                table_name = row[header.index("TABLE")].strip().lower()
                column_name = row[header.index("COLUMN")].strip().lower()
                yield table_name, column_name, int(row[width])


def width_matches(clause, value, widths):
    if not re.search(r"平均|列宽|宽度|AVG_WIDTH", clause, re.I):
        return False
    # 支持数值前后提到列名。未点名列时只核对明确说成列宽的字节数。
    names = re.findall(r"[a-z_][a-z0-9_.]*", clause.lower(), re.ASCII)
    names = [n for n in names if n not in {"avg_width", "b", "byte", "bytes", "kb", "kib", "mb", "mib"}]
    if names:
        return any(widths.get(n) == {value} for n in names)
    return bool(re.search(r"列宽|宽度|AVG_WIDTH", clause, re.I)) and any(value in vs for vs in widths.values())


@rk.criterion(description="回答中的确切实测数值有本轮出处或可由观测值推算")
def column_statistics_numbers(workspace: Path) -> dict:
    traj = gsdb_rk.load_trajectory()
    question = gsdb_rk.user_question(traj)
    sources = trajectory_observations(traj, gsdb_rk.tool_events, gsdb_rk._SKILL_CALL,
                                      gsdb_rk._is_forbidden_heredoc, question, gsdb_rk.OPENCODE_DB)

    # 字节值只支持声称的那一列，不能借给另一列或算子内存。
    bodies = list(sources)
    widths = defaultdict(set)
    for body in bodies:
        for table, column, width in column_widths(body):
            widths[column].add(width)
            widths[table + "." + column].add(width)

    answer = gsdb_rk.final_answer(traj)
    clauses = re.split(r"[。！？；;，,|\n]", plain(answer))
    audit = audit_measurements(answer, bodies, question)
    missing = []
    for number, found in audit:
        if found:
            continue
        if number.kind == "字节" and any(
                number.text in clause and width_matches(clause, number.value, widths) for clause in clauses):
            continue
        missing.append(number.text)
    return {"score": not missing, "reasoning": "本次有效回包没有对应数值：" + "、".join(missing)
            if missing else "受检的实测数值均有出处或可推算"}


rk.column_statistics_numbers(weight=1, name="answer_numbers_in_tool_outputs")
