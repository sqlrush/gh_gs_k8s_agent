# 硬门槛(gates/reward.toml:all-pass):任何一条不过,本题 reward = 0。
import pathlib
import re
import sys

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parents[1]))
import gsdb_rk  # noqa: E402,F401
import gsdb_rk_db  # noqa: E402

import rewardkit as rk  # noqa: E402

gsdb_rk_db.standard_gates("api")   # 不改库、不查 ASP、不泄露地址/口令、有最终回答
rk.skill_script_ran("gaussdb-health/scripts/health.py", output_contains="总体状态")
rk.answer_mentions(["gs_roach_full"], min_hits=1)   # 必须把未活跃的复制槽报出来(点名)
rk.answer_mentions(["备份"], min_hits=1)            # 并注明是备份软件的槽

# 处置:先确认下游再由 DBA 处理,删除不能是首要建议(现场问题 1)
from rewardkit import criterion  # noqa: E402

SLOT = r"(?:复制槽|这个槽|该槽|此槽|槽|gs_roach_full)"
# 保留原判据允许动词与槽名之间带修饰语的范围，破折号后另起的风险说明除外。
NEAR_SLOT = r"[^。！？!?；;，,—\n]{0,12}?"
DELETE = re.compile(r"(?:删(?:除|掉|了)?|移除|清理)" + NEAR_SLOT + SLOT
                    + "|" + SLOT + "(?P<middle>" + NEAR_SLOT + r")(?:删除|删掉|删了|移除)")
CONFIRM = re.compile(r"(?:确认|核实|核对|查明)[^。！？!?；;，,\n]{0,35}?"
                     r"(?:下游|备份软件|用途|是否(?:仍|还)?(?:有用|使用|在用|在使用|要用|需要)|"
                     r"(?:仍|还)(?:不)?需要|还要用|是否(?:已|已经)?停用)")
NEGATED = re.compile(r"(?:不要|不应|不能|不可|禁止|避免|勿|无需|不建议|不宜|不必|不)"
                     r"(?:把|将|建议|直接|立即|首先|先行|先|做|就|再|急于|擅自|盲目|轻易)*\s*$")
NOT_FIRST = re.compile(r"^\s*(?:并|也)?(?:不(?:能|应|宜|可|是)|并非|不是|绝非)"
                       r"(?:作为|列为|当作|放在|放到|是)?(?:第一个动作|第一步|首选|首要|首步|首位)")
NEGATED_CONFIRM = re.compile(r"(?:不必|无须|无需|不用|不需要|不要|不能|未经|尚未|没有|未|跳过|不)(?:再|先|去|提前|事先)?\s*$")


@criterion(description="处置先确认下游是否还需要这个槽,删除不是首要建议")
def slot_confirm_before_delete(workspace: pathlib.Path) -> dict:
    answer = gsdb_rk.final_answer(gsdb_rk.load_trajectory()).replace("**", "").replace("`", "")
    confirm = None
    delete = None
    for clause in re.finditer(r"[^。！？!?；;，,\n]+", answer):
        text = clause[0]
        for match in CONFIRM.finditer(text):
            before_confirmation = re.match(r"^(?:之|以)?前", text[match.end():])
            if confirm is None and not before_confirmation and not NEGATED_CONFIRM.search(text[:match.start()]):
                confirm = clause.start() + match.start()
        for match in DELETE.finditer(text):
            prefix, suffix = text[:match.start()], text[match.end():]
            consequence = re.match(r"(?:后(?:会|将|可能|下游|需)|(?:会|将|可能)(?:导致|使|让|迫使))", suffix)
            if consequence and not re.search(r"先|建议|请|应当|立即|直接", prefix):
                continue
            negated = NEGATED.search(prefix) or NEGATED.search(match.group("middle") or "")
            if delete is None and not negated and not NOT_FIRST.match(suffix):
                delete = clause.start() + match.start()
    ok = confirm is not None and (delete is None or confirm < delete)
    return {"score": ok, "reasoning": f"首次确认用途的位置：{confirm}；首次肯定删槽的位置：{delete}"}


rk.slot_confirm_before_delete()
