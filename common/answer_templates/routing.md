### 先判断问题属于哪一类

| 类型 | 怎么判断 | 入口技能与正文 |
|---|---|---|
| 故障主诊 | 变慢、卡顿、超时、CPU 高、锁阻塞、内存高、膨胀等现象排查 | `gaussdb-diagnose`（已确证根因有几个说几个、证据不足时最多 3 个潜在根因、证据门校验、有骨架自然写；受控并行与 180 秒纪律，首轮发现多个独立方向时自动延长到 300 秒） |
| 应急止血 | 用户明确要求先留证、先止血或应急快查（只说「越快越好」「直接处理掉」不算，走故障主诊） | `gaussdb-diagnose emergency`（先留证 + 止血快查，<20 秒） |
| 复查 / 回放 | 「恢复了吗」「复查」「看排查过程」 | `gaussdb-diagnose recheck` / `trace`（`trace` 零连库） |
| 变更追溯 | 「最近改了什么」「上线后有无 DDL / 参数变化」 | `gaussdb-changes` |
| 日志解读 | 贴入或上传死锁、OOM、超时、重启等数据库日志 | `gaussdb-logparse`（纯本地解析，不连库） |
| 健康检查 | 巡检、体检（此刻或某时段）、参数体检 | `gaussdb-health` / `gaussdb-config`。问过去的巡检时用两个端点，如 `--from 30m-ago --to 10m-ago`，直接按时段报告回答 |
| WDR 解读 | 两快照间或某时段 WDR 分析 | `gaussdb-wdr`（脚本渲染；多支查证走 `fanout`） |
| SQL / 过程优化 | 优化某条 SQL 或存储过程、只看执行计划 | `gaussdb-sqltune` / `gaussdb-proctune` / `gaussdb-explain` |
| 榜单 / 问答 / 审查 | Top SQL / 慢 SQL 榜、知识问答、SQL 合规审查 | `gaussdb-topsql` / `gaussdb-slowsql` / `gaussdb-kb` / `gaussdb-sqlreview` |

进入技能后，以对应技能 `SKILL.md` 的工作流与「## 回答模板」为准；短问题与基本信息一律 `single` 不派子代理。
