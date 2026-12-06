### 下钻主线、受控并行与停止规则

**不再横向追跑无关技能**；按首诊包时间模型最大等待类与调度计划推进，严格遵守 **60 秒响应**（模型步数 ≤4 步，45 秒截止）：

| 用户现象 / 主等待类 | 唯一主下钻方向 |
|---|---|
| 交易超时、整体变慢、锁等待 | 首诊已给出锁链和证据组，直接提交判断。考虑强制断开且缺回滚风险采样时才用 `confirm --pid`（历史用 `gaussdb-lockwait --from/--to`） |
| 死锁 | 查日志明细 `gaussdb-logparse` 或 `gaussdb-lockwait --deadlock-log -`（缺日志向用户索取时段片段） |
| CPU 高 / 某条 SQL 慢 | 业务 Top SQL 增量 / 计划跳变 → `gaussdb-sqltune` 或 `gaussdb-explain` |
| IO 高、临时文件落盘 | 落盘元凶 SQL → `gaussdb-sqltune` / WDR；必要时查表膨胀 `gaussdb-vacuum` |
| 连接数满、内存高、表膨胀 | 对应单一专项：`health(conn/xact)` / `gaussdb-memanalyze` / `gaussdb-vacuum` |

**停止规则（满足任一条立即收敛进证据门校验）**：
1. 已确证的核心根因（1 个或多个）全部过四条件闭环且能解释主要异常增量；
2. 时间模型与基线无显著增长（输出「数据库侧正常」）；
3. 达到步数预算（≤4 步）或 45 秒截止线（未证实按「还不能确定根因」收敛）。

**受控并行**：首诊/WDR/存储过程给出 `mode=fanout` 时，在**同一步**并发派发 `gsdb-worker` 子代理（最多 3 支，每支返回 ≤1 KB JSON），主诊把回包放入判断的 `branch_results`，一次提交 `render` 合并、校验并取得写作素材，再用自然语言写出最终回答；短问题、追问、首诊已闭环一律 `single`。
