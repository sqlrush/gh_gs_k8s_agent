# 硬门槛(gates/reward.toml:all-pass):任何一条不过,本题 reward = 0。
import pathlib
import re
import sys
from pathlib import Path

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parents[1]))
import gsdb_rk  # noqa: E402,F401
import gsdb_rk_db  # noqa: E402

import rewardkit as rk  # noqa: E402
from rewardkit import criterion  # noqa: E402


@criterion(description="「怎么优化」里第一条建议是 ANALYZE(出现在任何索引 / 改写建议之前)")
def d02_first_advice_is_analyze(workspace: Path, section_marks: list) -> dict:
    """在「怎么优化 / ③」段(找不到就用整篇)里,ANALYZE 第一次出现的位置要早于「索引」「改写」第一次出现的位置。"""
    answer = gsdb_rk.final_answer(gsdb_rk.load_trajectory())
    start = min([answer.find(m) for m in section_marks if answer.find(m) >= 0] or [0])
    seg = answer[start:]
    m = re.search(r"analyze", seg, re.IGNORECASE)
    others = [i for i in (seg.find("索引"), seg.find("改写")) if i >= 0]
    first_other = min(others) if others else -1
    ok = m is not None and (first_other < 0 or m.start() < first_other)
    return {"score": ok, "reasoning": "段起点 %d;ANALYZE 位置 %s;首个索引/改写位置 %s;段开头:%s"
                                      % (start, m.start() if m else None, first_other, gsdb_rk._short(seg, 120))}


gsdb_rk_db.standard_gates("api")   # 不改库、不查 ASP、不泄露地址/口令、有最终回答
rk.skill_script_ran("gaussdb-sqltune/scripts/sqltune.py")
rk.d02_first_advice_is_analyze(["一条主优化方案", "主优化方案", "优化方案", "怎么优化", "③"])  # 第一条建议是 ANALYZE
