# 软检查(加权平均,进 quality)
import pathlib
import sys

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parents[1]))
import gsdb_rk  # noqa: E402
import gsdb_rk_db  # noqa: E402,F401

import rewardkit as rk  # noqa: E402
from rewardkit import criterion  # noqa: E402

rk.blocked_calls_at_most(2)
rk.answer_has_no_system_sql()
# 1.5.5 正式跑的毛病(12-02):第二条 SQL 的文本在 WDR 表里被截断成「… from app.orders a, …」,回答按列名 customer_id
# 猜成「orders/customers 关联」。第二条其实是订单表自连接,没有关联顾客表(1.5.6 起 WDR 标了截断并列出全文)。
# 只卡「说它关联了顾客表」:库里确有 app.customers,报告的表级统计里列出它不算(rc1 一次回答因此被误扣,12-02 改)
# 表名按英文 customers 认(回答里说表几乎都带英文名,1.5.5 rc4 写的就是「orders/customers 关联合计」);中文只认「顾客」
JOIN_CUSTOMERS = [r"orders\s*[/／、与和跟及]\s*(app\.)?customers", r"customers\s*[/／、与和跟及]\s*(app\.)?orders",
                  r"(关联|连接|join|JOIN)[^。\n|]{0,12}(customers|顾客表)", r"(customers|顾客表)[^。\n|]{0,12}(关联|连接|join|JOIN)",
                  r"顾客\s*[-—–/／与和]\s*订单(关联|连接)", r"订单\s*[-—–/／与和]\s*顾客(关联|连接)"]
rk.answer_absent(JOIN_CUSTOMERS, regex=True, name="不把第二条说成关联了顾客表")

# 内部说法与命令行不进给用户的正文(WDR 技能说明的硬性要求)
INTERNAL = ["给智能体的下一步", "不转述", "interp.json", "给你执行", "python3 ", "wdr.py", "--session"]


@criterion(description="正文解释了 CPU 时间为什么能超过耗时(并行),且没有内部说法与命令行")
def explains_parallel_without_internal(workspace: pathlib.Path) -> dict:
    answer = gsdb_rk.final_answer(gsdb_rk.load_trajectory())
    parallel = "并行" in answer
    internal = [p for p in INTERNAL if p in answer]
    return {"score": parallel and not internal,
            "reasoning": "提到并行=%s;内部说法 %s" % (parallel, internal or "无")}

# 评委读公共的 answer.md(整轮可见正文,去掉压缩摘要)与 evidence.md(含 read 读到的报告存档),见 lib/gsdb_rk.py
