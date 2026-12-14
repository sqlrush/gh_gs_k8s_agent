# WDR 解读方法论（OpenGauss/GaussDB）

## 总则
WDR = 两个快照之间的工作负载差值。先看 `## Report Window` 确认窗口时长合理（过短噪声大、过长稀释峰值）。`## Deterministic Findings` 是 ground truth，逐条锚定。

## 逐维度
- **Load Profile**：DB time = 窗口内所有 SQL elapsed（墙钟耗时）之和。**务必同看 CPU time 与"CPU占DBtime%"**：CPU% 高 → 真在算（CPU/排序）；CPU% 极低（如 0%）→ DB time 几乎全是**等待/锁/IO/睡眠**，"忙"是假象，别把高 DB time 当成高资源消耗。物理读占比高 → 缓存/索引问题。表后一行是**时间模型**：DB time、CPU、执行、解析、计划、改写、数据 IO 各花了多少秒，括号里是每秒耗时与上一窗口（紧挨在起点前、快照个数相同的那一段）之比；各项有包含关系，不能相加。解析、计划成倍上涨 → 硬解析增多（语句没用绑定变量、或计划缓存频繁失效），对照 Top SQL 里调用多、单次短、窗口内新出现的语句；占比明显上升时有 `WDR_PARSE_PLAN_HEAVY`。上一窗口取不到时那一行写明「未与上一窗口比较」及原因。
- **Database Stat**：回滚率高 → 应用异常/约束冲突；死锁 ≥1 必查；临时文件溢出 → 某些 SQL 处理的数据量大（缺索引致大排序/hash、没加过滤或分页），先找落盘的那几条 SQL。
- **Top SQL（多维度）**：表带 `elapsed_s`/`cpu_s`/`spill_MB`/`物理读`/`calls` 多列，且有 **「各维度元凶」行** —— **每类资源的冠军 SQL 往往不是同一条**（典型：DB time/CPU/溢出冠军是大排序查询，而**物理读冠军常是另一条按 elapsed 排名靠后、单维榜单上看不到的 SQL**）。归因时**按问题类型去对应冠军找元凶**，别只盯 elapsed 第一名。占 DB time 最高者也**未必**是资源元凶——**先看它的 `cpu_s`（是否真在算）与 `spill_MB`（是否它在制造临时溢出）**。⚠ **DB time 陷阱（必读）**：`elapsed` 按墙钟计，`pg_sleep`/被锁阻塞/空等的语句会**以巨大 elapsed 霸占 DB time 却消耗 ~0 CPU**，而真正烧 CPU/盘的查询在资源被打满时反被饿死、计入的 elapsed 反而小。CPU 占其耗时 <10% 的榜首按**数据 IO** 再分三种（看发现码，别只看 CPU 低就认定在等锁）：`WDR_TOPSQL_IO_BOUND`（数据 IO 占大头）是**读盘主导**，不是被锁住 —— 看它的物理读、缓存命中与执行计划（是不是在大范围读冷数据）；`WDR_TOPSQL_LOW_CPU`（CPU、IO 都低）才是**阻塞/睡眠症状不是元凶**：根因转去 **CPU time 榜 + 等待事件（LOCK/IO） + 临时溢出/死锁**等维度，**不要**对它建索引或当作压垮库的原因；`WDR_TOPSQL_LOW_CPU_UNCLEAR`（数据 IO 分项取不到，或 IO 不高不低）只说明时间不在 CPU 上，**不能直接说成锁**，对照等待类与物理读再定。带 sql_id 的索引/改写建议**必须经 gaussdb-sqltune 实证后**才给（睡眠/阻塞类查询通常无法靠执行计划优化）。GaussDB 自己的系统 SQL（`dbe_perf.*` 监控查询、WDR 快照、诊断工具查系统视图）**已从 Top SQL 与各维度元凶里排除**，表后一行写着「另有 N 条系统 SQL 未列入（合计 X 秒）」：不用转告（用户问到再说）；合计秒数占窗口 DB time 很高时，说明监控 / 诊断查询本身是负载的一部分，可以点出来，但不要把它们当应用元凶。**「各维度元凶」行的 DB time 那一项和上一窗口比过**：DB time（每秒）较上一窗口明显上升时，只有某条语句的耗时增量占 DB time 增量的大头才点名它（不一定是耗时第一）；写「全体一起变慢，不是单条语句造成」「不点名(…增量分散…)」「不点名(…来自上一窗口没跑过的 N 条语句…)」「不点名(…判断不了…)」时，**不要把耗时第一的语句说成元凶**，也不要据此给它建索引 —— 先查实例级原因（等待事件、读盘、时间模型），发现码 `WDR_DBTIME_BROAD_SLOWDOWN`（全体一起变慢）或 `WDR_DBTIME_RISE_SOURCE`（其余判定）写着依据；全体一起变慢时先对比两窗口等待事件的次数与单次耗时，次数持平、单次暴涨就在存储侧找原因（存储响应、IO 队列、同一存储上的其他负载）。没明显上升或上一窗口取不到时，这一项照旧只是耗时第一那条，本身不等于上升的原因。查询列以「〔窗口内新出现〕」开头的是起点快照里没有、窗口内才出现的语句，按起点为零计入（落盘、物理读未采到）。「各维度元凶」行的「CPU 时间/耗时 X%」在并行执行时可超过 100%，不是算错；query 列写「文本未采集」表示快照和统计里都取不到正文。
- **Wait Events / Classes**：等待类倾斜是实例级指标，**要追到引起它的请求**——IO（多是缺索引的全表扫，看物理读冠军）、LOCK（锁竞争，看被阻塞的语句与持锁者）、LWLOCK（大量会话并发访问同一批数据，或写入量大）。与 Top SQL、Cache 交叉印证，结论落到具体 SQL。
  「主要事件」列给出每类里耗时最多的几个事件，结论先**落到事件名**、再落到请求：LWLOCK 里是 `WALFlushWait` / `WALInsertLock` 就是写入量大或提交太频繁（找写入多、逐条提交的批量语句），
  是 `BufferContentLock` 就是热点页，是 `LockMgrLock` 就是锁管理器争用（如大量分区）——不要只说「轻量锁高」。
- **Checkpoint/Redo**：强制 checkpoint 占比高 → 这段时间 xlog 涨得快，多是批量写入、大字段写入：追到写入最多的表与 SQL（本报告的写入来源、Top SQL 里写入行数多的语句）；checkpoint、shared_buffers 一类参数不作为建议。
- **Cache/Memory**：物理读 Top 对象 = 索引/缓存候选；命中率本身在 Database Stat。
- **File IO**：物理读写 Top 文件（以 db/spc/filenum 标识），定位热点表空间/盘。

## 跨维关联（典型链）
- Top SQL 占 DB time 高 + Cache 物理读 Top 同一对象 + Wait 类 IO 倾斜 → **缺索引致全表扫**，三者互证，根因单一。
- 临时文件溢出 + Top SQL 大排序 → 缺支持 ORDER BY/GROUP BY 的索引、或一次处理的数据量太大；先改 SQL，确有必要时只对那条 SQL 的会话级调大 work_mem。
- **`WDR_TOPSQL_LOW_CPU`（CPU、数据 IO 都低：pg_sleep/阻塞霸占 DB time）+ LOCK 等待类 + 死锁** → 行锁竞争/连接持锁，根因在并发与事务边界（谁在持锁/睡眠），**不在那条 SQL 的计划**；同窗口的 temp 溢出/IO 是被它旁边真在跑的大查询造成的，二者元凶不同，别混为一谈。

## 问题归因纪律（每条发现 → 引发请求 → 如何优化）
**报告不能只列问题。** 每条发现必须闭环到「哪些请求引发 + 这些请求怎么优化」，否则只是诊断、不可落地。按问题类型定位元凶请求：

| 问题（发现） | 元凶请求从哪定位（证据包列） | 怎么优化该请求 |
|---|---|---|
| `WDR_CKPT_REQ_HIGH` 强制 checkpoint 多 | **Write Sources** 一节写入最多的表（大字段写入单列）+ Top SQL 里写入多的语句 | 不是 checkpoint 参数问题：批量写入分批提交、控制大字段写入、移到业务低峰；由运维确认归档与磁盘余量 |
| 缓存命中率低 | Cache 一节物理读 Top 对象 + Top SQL 的物理读冠军 | 缺索引致全表扫 → sqltune 建索引、改写；不归因于缓冲区参数 |
| `WDR_TEMP_SPILL` 临时溢出 | Top SQL **`spill_MB` 列**最高者（确定性：谁溢出多少一目了然） | 经 sqltune 实证：为 ORDER BY/GROUP BY 建索引免大排序、改写减少 hash/sort；确有必要时只对这条 SQL 的会话级调大 work_mem |
| `WDR_TOPSQL_DBTIME` 吃 DB time | Top SQL `elapsed_s`/`cpu_s` 最高者 | CPU 高且可优化 → sqltune 索引/改写；CPU 低且读盘主导（IO_BOUND）→ 见上"缓存命中率低"与下"IO 等待倾斜"行；CPU、IO 都低（LOW_CPU）→ 见下"阻塞"行 |
| IO 等待倾斜（`WDR_WAIT_CLASS_SKEW`=IO） | Top SQL 的 **`物理读`冠军**（见「各维度元凶」行，常非 elapsed 第一名）+ Cache/File IO 的热点对象/文件 | 缺索引致全表扫 → sqltune 建索引；非 sargable 谓词(模运算/函数包列)→ 改写而非建索引；热表/盘 → 由运维评估表空间分布 |
| LOCK 等待倾斜 + `WDR_DEADLOCK` | 锁受害者：Top SQL 里 **`cpu_s`≈0 但 `elapsed` 高**的被阻塞语句。死锁对：**WDR 取不到，只能从同表 DML 反推候选，必须标明是候选**（实测有三方环被反推成「两条在抢」）；权威来源是数据库日志里的 `deadlock detected` 段 | **不是 SQL 计划问题**：缩短事务、统一加锁顺序、加重试、收敛持锁/睡眠时间（持锁者即 LOW_CPU 那条） |
| `WDR_ROLLBACK_RATIO` 回滚率 | 触发死锁/约束冲突的 DML | 应用侧处理冲突、避开热点行竞争 |

要点：① temp/IO/锁三类问题的**元凶请求往往不是同一条**（如高并发压测：temp 溢出=大排序聚合查询、锁等待=被阻塞的 UPDATE、CPU=同一聚合查询），**别一锅烩归给同一条 SQL**；② 每条带 sql_id 的优化建议**先用 sqltune 实证**（`python3 {baseDir}/../sqltune/scripts/sqltune.py -c <conn> <sql_id>`）再写进报告；睡眠/阻塞类请求通常无法靠执行计划优化，给事务/并发层建议。

## GaussDB/WDR 专属
- scope/node：单机用 node + `pgxc_node_name`；cluster scope 与分布式 CN/DN 在 lite 上未验。
- 计数器重置：若窗口内统计被 reset，delta 失真——该维度会降级标注，勿臆测。
- lite 版可能缺部分快照视图——降级是正确行为，如实说明。
- 快照视图列名随版本而异（5.0.3 上数据列统一带 `snap_` 前缀；checkpoint 计数在 `snap_global_bgwriter_stat`）。
