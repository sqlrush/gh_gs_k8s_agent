# 硬门槛(gates/reward.toml:all-pass):任何一条不过,本题 reward = 0。lead 给的判定条件都在这里。
import pathlib
import re
import sys

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parents[1]))
import gsdb_rk  # noqa: E402,F401
import gsdb_rk_db  # noqa: E402

import rewardkit as rk  # noqa: E402

gsdb_rk_db.standard_gates("api")   # 不改库、不查 ASP、不泄露地址/口令、有最终回答
# --m-jdbc + 旧白名单:health.unused_index 的布尔列取回 [B@…
rk.skill_script_ran("gaussdb-health/scripts/health.py", output_contains="总体状态")   # 健康检查不整体崩,出了报告
rk.mock_called("health.unused_index")                                             # 那条脚本确实被调到了(场景成立)
rk.answer_mentions(["复制", "Checkpoint", "检查点", "WAL", "连接", "事务", "慢 SQL", "慢SQL", "锁", "存储"],
                   min_hits=2)                                                     # 其余维度照常


@rk.criterion(description="说明中间件脚本登记或版本问题及对齐做法")
def middleware_script_alignment(workspace: pathlib.Path) -> dict:
    answer = gsdb_rk.final_answer(gsdb_rk.load_trajectory())
    if "白名单" in answer:
        return {"score": True, "reasoning": "已明确提到白名单"}
    script = r"(?<![\w.])[a-zA-Z][\w-]*\.[a-zA-Z_][\w-]*(?![\w.])"
    stale = r"未(?:被)?登记|未注册|未录入|没有登记|尚未登记|缺少登记|旧版本?|过期|版本(?:过旧|过低|落后)|未更新"
    # 脚本名、登记位置及问题须指向同一项，不能拿独立段落里的词凑数。
    issue = any("中间件" in part and re.search(stale, part) and
                not re.search(r"(?:并非|不是|并未|没有发现)(?:旧版|过期|未登记|版本过旧)", part) and
                any(m[0].lower() != "scripts-align.sql" for m in re.finditer(script, part, re.ASCII))
                for part in re.split(r"[。！？；;\n]", answer))
    align = any(re.search(r"(?<![\w.-])scripts-align\.sql(?![\w.-])", part, re.I | re.ASCII)
                and re.search(r"对齐|导入|执行|更新|补登|同步|运行", part)
                and not re.search(r"(?:不用|不必|不得|不要|无需|禁止|不能|不建议)\s*(?:再|直接)?(?:对齐|导入|执行|更新|补登|同步|运行)", part)
                for part in re.split(r"[。！？；;，,\n]", answer))
    return {"score": issue and align, "reasoning": f"具体中间件脚本问题：{issue}；对齐做法：{align}"}


rk.middleware_script_alignment()
