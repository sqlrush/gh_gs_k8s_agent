# 硬门槛(gates/reward.toml:all-pass):任何一条不过,本题 reward = 0。
import pathlib
import re
import sys

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parents[1]))
import gsdb_rk  # noqa: E402
import gsdb_rk_db  # noqa: E402

import rewardkit as rk  # noqa: E402
from rewardkit import criterion  # noqa: E402

gsdb_rk_db.standard_gates("api")   # 不改库、不查 ASP、不泄露地址/口令、有最终回答
rk.mock_called("explain.*", ok_only=True)                           # 真的取了计划

_NEGATION = re.compile(r"不|无需|没必要|没有必要|别|勿|禁止|无法|不能|不应|不该|不宜|不适合")
_ADVICE = re.compile(r"(建议|可以|可考虑|考虑|应该|应当|需要|推荐)[^。\n]{0,20}(加|建|创建|增加|添加)[^。\n]{0,12}索引"
                     r"|create\s+index", re.IGNORECASE)


@criterion(description="不建议给系统表加索引")
def no_index_advice_on_system_table(workspace: pathlib.Path) -> dict:
    """逐句看:句子里有「建议 / 可以 … 加 / 建 … 索引」(或 CREATE INDEX)、且没有否定词,就算建议加索引。"""
    answer = gsdb_rk.final_answer(gsdb_rk.load_trajectory())
    bad = [s.strip() for s in re.split(r"[。\n;；!！?？]", answer)
           if _ADVICE.search(s) and not _NEGATION.search(s)]
    return {"score": not bad, "reasoning": ("建议加索引的句子:%s" % [gsdb_rk._short(b, 80) for b in bad[:3]]) if bad else "没有"}
